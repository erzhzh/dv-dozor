#!/usr/bin/env python3
"""Telegram-бот мониторинга регистрации DV Lottery. Python 3.9+, только стандартная библиотека.

Бот только наблюдает и напоминает: заявку человек подаёт сам.
Запуск: python3 dv_monitor.py            бот
        python3 dv_monitor.py --once     один проход (GitHub Actions, cron)
        python3 dv_monitor.py --check    разовая проверка в консоль
"""
import difflib
import html
import json
import os
import re
import smtplib
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser

MSK = timezone(timedelta(hours=3))
BASE = os.path.dirname(os.path.abspath(__file__))

# Всё это можно переопределить в config.json без правки кода
CFG = {
    "entry_url": "https://dvprogram.state.gov/",
    "entry_interval": 300,
    "entry_marker": "diversity",
    "closed_phrases": ["not being accepted", "registration is closed", "entry period is closed"],
    "broken_phrases": ["maintenance", "temporarily unavailable", "access denied"],
    "news_pages": [
        "https://travel.state.gov/content/travel/en/News/visas-news.html",
        "https://travel.state.gov/content/travel/en/us-visas/immigrate/diversity-visa-program-entry/diversity-visa-instructions.html",
    ],
    "news_interval": 900,
    "news_regex": r"diversity\s+(visa|immigrant)|\bDV[-\s]?20(27|28)\b",
    "court_feed": "https://www.courtlistener.com/docket/75520086/feed/",  # "" чтобы отключить
    "court_interval": 3600,
    "headlines_rss": "https://news.google.com/rss/search?q=DV-2027+diversity+visa+lottery+when:7d&hl=en-US&gl=US&ceid=US:en",
    "daily_hour": 9,
    # сайты Госдепа отвечают скрипту 403, поэтому по умолчанию они не опрашиваются
    "official": False,
    # справка пишется вручную и сама не обновляется
    "note_date": "22.12.2026",
    "note": "Регистрация DV-2027 не открыта, дата не объявлена. Суд 14.12 обязал открыть её "
            "до 31.12, но 18.12 апелляция приостановила это решение. Документы по приостановке "
            "стороны подают до 12.01.2027.",
    "news_ru": "https://news.google.com/rss/search?q=%D0%B3%D1%80%D0%B8%D0%BD+%D0%BA%D0%B0%D1%80%D1%82+"
               "%D0%BB%D0%BE%D1%82%D0%B5%D1%80%D0%B5%D1%8F+when:14d&hl=ru&gl=RU&ceid=RU:ru",
    "opening_regex": r"(?=.*(\bDV\b|DV-20\d\d|diversity|green card))"
                     r"(?=.*(registration|entry period|lottery|entries|applications?))"
                     r"(?=.*\b(opens?|opened|opening|begins?|began|begun|starts?|started|announc\w+)\b)",
    "alarm_repeat": 10800,
    "day_from": 9,
    "day_to": 23,
    "fail_after": 1800,
}

ENV = os.environ
TOKEN = ENV.get("BOT_TOKEN", "")
CHATS = [c.strip() for c in ENV.get("CHAT_ID", "").split(",") if c.strip()]
STATE_FILE = ENV.get("STATE_FILE", os.path.join(BASE, "dv_state_v2.json"))
CONFIG_FILE = ENV.get("CONFIG_FILE", os.path.join(BASE, "config.json"))
HEALTHCHECK_URL = ENV.get("HEALTHCHECK_URL", "")


def load_config(path=CONFIG_FILE):
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:  # ошибка в конфиге должна быть видна сразу
            CFG.update(json.load(f))


def fmt(ts):
    return datetime.fromtimestamp(ts, MSK).strftime("%d.%m %H:%M") if ts else "ещё ни разу"


def fetch(url, timeout=25):
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) DV-Monitor/2.0",
        "Accept-Language": "en-US,en;q=0.9", "Cache-Control": "no-cache"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", errors="replace")


class Page(HTMLParser):
    """Видимый текст построчно, поля формы (без значений) и ссылки."""

    def __init__(self, url, body):
        super().__init__()
        self.url, self.lines, self.links = url, [], []
        self.skip, self.href, self.anchor = 0, None, []
        self.feed(body)

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in ("script", "style"):
            self.skip += 1
        elif tag == "a":
            self.href, self.anchor = a.get("href"), []
        elif tag in ("form", "input", "select", "button") and a.get("type") != "hidden":
            self.lines.append(f"[поле] {tag} {a.get('name') or a.get('id') or ''}".strip())

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.skip = max(0, self.skip - 1)
        elif tag == "a" and self.href:
            title = " ".join(" ".join(self.anchor).split())
            self.links.append((title, urllib.parse.urljoin(self.url, self.href)))
            self.href = None

    def handle_data(self, data):
        line = " ".join(data.split())
        if line and not self.skip:
            self.lines.append(re.sub(r"\b\d{1,2}:\d{2}(:\d{2})?\b", "чч:мм", line))
            if self.href:
                self.anchor.append(line)


def classify(text):
    low = text.lower()
    if CFG["entry_marker"] not in low:
        return "unknown"
    if any(p in low for p in CFG["closed_phrases"]):
        return "closed"
    if any(p in low for p in CFG["broken_phrases"]):
        return "unknown"
    return "open"


def feed_items(body):
    """[(id, заголовок, ссылка)] из RSS или Atom."""
    out = []
    for el in ET.fromstring(body).iter():
        if el.tag.split("}")[-1] not in ("item", "entry"):
            continue
        f = {}
        for child in el:
            name = child.tag.split("}")[-1]
            f[name] = (child.text or "").strip() or child.get("href", "")
        link = f.get("link", "")
        out.append((f.get("id") or f.get("guid") or link, f.get("title") or "Новая запись", link))
    return out


def latest_news(url, limit=5):
    """[(дд.мм, заголовок, ссылка)], сначала самые новые."""
    try:
        rows = []
        for item in ET.fromstring(fetch(url)).iter("item"):
            when = parsedate_to_datetime(item.findtext("pubDate"))
            rows.append((when, item.findtext("title", ""), item.findtext("link", "")))
        rows.sort(key=lambda r: r[0], reverse=True)
        return [(f"{w.astimezone(MSK):%d.%m}", t, u) for w, t, u in rows[:limit]]
    except Exception as e:
        print("новости:", type(e).__name__, file=sys.stderr)
        return []


def anchor(title, url):
    return f'<a href="{html.escape(url)}">{html.escape(title[:150])}</a>'


class Bot:
    def __init__(self, state_file=None, chats=None):
        self.file = state_file or STATE_FILE
        self.chats = CHATS if chats is None else chats
        self.lock = threading.RLock()
        try:
            with open(self.file, encoding="utf-8") as f:
                self.s = json.load(f)
        except FileNotFoundError:
            self.s = {}
        except ValueError:
            os.replace(self.file, self.file + ".broken")
            self.s = {}
        for key, default in (("outbox", []), ("log", []), ("health", {}), ("seen", {}),
                             ("submitted", {}), ("alarm_sent", {}), ("reminded", [])):
            self.s.setdefault(key, default)

    def save(self):
        with self.lock:
            tmp = self.file + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.s, f, ensure_ascii=False)
            os.replace(tmp, self.file)

    # ---------- очередь сообщений ----------
    def queue(self, text, critical=False, button=False, chats=None, log=None, now=None):
        chats = list(self.chats if chats is None else chats)
        if chats:
            self.s["outbox"].append({"text": text, "critical": critical, "button": button,
                                     "chats": chats, "mailed": False})
        if log:
            self.s["log"].append([now or time.time(), log])

    # ---------- источники ----------
    def health(self, key, ok, interval, now):
        h = self.s["health"].setdefault(key, {"ok": None, "since": now, "bad": False})
        if ok:
            if h["bad"]:
                self.queue(f"✅ Снова читается: {html.escape(key)}", now=now)
            h.update(ok=now, since=now, bad=False)
        elif not h["bad"] and now - h["since"] >= max(CFG["fail_after"], 2 * interval):
            h["bad"] = True
            self.queue("🔧 <b>Скрипт пора править или проверить сервер.</b> Источник не читается "
                       f"с {fmt(h['since'])}:\n{html.escape(key)}",
                       critical=True, log="перестал читаться источник", now=now)

    def on_entry(self, body, now):
        url = CFG["entry_url"]
        page = Page(url, body) if body is not None else None
        text = " ".join(page.lines) if page else ""
        status = classify(text) if page else "unknown"
        self.health(url, status != "unknown", CFG["entry_interval"], now)
        if status == "unknown":
            return
        if status == "open" and self.s.get("entry") != "open":
            self.s["alarm_sent"] = {}  # тревогу поставит remind()
            self.s["log"].append([now, "страница подачи: регистрация, похоже, открыта"])
        elif status == "closed" and self.s.get("entry") == "open":
            self.queue("⛔ Страница подачи снова пишет, что регистрация закрыта.",
                       log="регистрация закрыта", now=now)
        self.s["entry"] = status
        self.track_changes(page.lines, body, now)

    def track_changes(self, cur, body, now):
        base = self.s.get("snap")
        if base is None or cur == base:
            self.s["snap"], self.s["snap_pending"] = cur, None
            return
        if cur != self.s.get("snap_pending"):
            self.s["snap_pending"] = cur
            return
        diff = [d for d in difflib.unified_diff(base, cur, lineterm="", n=0)
                if d[:1] in "+-" and d[:3] not in ("+++", "---")]
        self.s["snap"], self.s["snap_pending"] = cur, None
        folder = os.path.join(os.path.dirname(os.path.abspath(self.file)), "snapshots")
        path = os.path.join(folder, f"entry_{datetime.fromtimestamp(now, MSK):%Y%m%d_%H%M%S}.html")
        try:
            os.makedirs(folder, exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write(body)
        except OSError:
            path = "не удалось сохранить"
        shown = html.escape("\n".join(d[:200] for d in diff[:15])[:2000])
        self.queue(f"🔧 <b>Страница подачи изменилась</b>\n<pre>{shown}</pre>\nКопия: {html.escape(path)}",
                   log="изменился текст или поля страницы подачи", now=now)

    def on_items(self, key, items, interval, label, now):
        """items: [(id, заголовок, ссылка)] или None при ошибке."""
        self.health(key, bool(items), interval, now)
        if not items:
            return
        first = key not in self.s["seen"]
        seen = self.s["seen"].setdefault(key, [])
        for uid, title, url in items:
            if uid in seen:
                continue
            seen.append(uid)
            # одна публикация может лежать на двух страницах
            dup = any(uid in v for k, v in self.s["seen"].items() if k != key)
            if not first and not dup:
                self.queue(f"{label}\n{anchor(title, url)}", log=html.escape(title[:100]), now=now)
        del seen[:-500]

    # ---------- напоминания ----------
    def remind(self, now):
        local = datetime.fromtimestamp(now, MSK)
        today = local.date()
        waiting = [c for c in self.chats if c not in self.s["submitted"]]
        daytime = CFG["day_from"] <= local.hour < CFG["day_to"]
        if self.s.get("entry") == "open":
            for chat in waiting:
                last = self.s["alarm_sent"].get(chat)
                if last is None or (daytime and now - last >= CFG["alarm_repeat"]):
                    if any(m["button"] and chat in m["chats"] for m in self.s["outbox"]):
                        continue
                    self.queue("🚨🚨🚨 <b>ПОХОЖЕ, РЕГИСТРАЦИЯ DV ОТКРЫТА!</b>\n"
                               "Проверьте и подайте заявку сами (бесплатно, одна на человека):\n"
                               f"{CFG['entry_url']}", critical=True, button=True, chats=[chat])
                    self.s["alarm_sent"][chat] = now
        for kind, chats, days, text in (
                ("deadline", waiting, (7, 3, 1), "⏳ До закрытия регистрации {n} дн. ({d}). Заявка не отмечена."),
                ("results", list(self.s["submitted"]), (0,), "🔎 Дата результатов ({d}). Проверьте статус по номеру подтверждения: " + CFG["entry_url"])):
            if not self.s.get(kind) or not chats or not daytime:
                continue
            left = (date.fromisoformat(self.s[kind]) - today).days
            due = [n for n in days if left <= n and f"{kind}:{self.s[kind]}:{n}" not in self.s["reminded"]]
            if due and left >= (1 if kind == "deadline" else -30):
                self.s["reminded"] += [f"{kind}:{self.s[kind]}:{n}" for n in due]
                self.queue(text.format(n=left, d=self.s[kind]), critical=True, chats=chats)

    def digest(self, now, headlines=None):
        if headlines is None:
            headlines = latest_news(CFG["news_ru"])
        lines = [f"<b>DV-2027: сводка на {fmt(now)} МСК</b>", ""]
        if CFG["official"] and self.s.get("entry"):
            lines.append("Форма подачи: " + ("🔴 закрыта" if self.s["entry"] == "closed" else "🟢 похоже, открыта"))
        if CFG["note"]:
            lines.append(f"<b>Положение на {CFG['note_date']}</b> (справка, сама не обновляется):\n{html.escape(CFG['note'])}")
        lines += ["", f"Проверить самому: {CFG['entry_url']}"]
        if self.s.get("deadline"):
            left = (date.fromisoformat(self.s["deadline"]) - datetime.fromtimestamp(now, MSK).date()).days
            lines.append(f"⏳ Окно закрывается {self.s['deadline']} (осталось {left} дн.)")
        recent = [t for ts, t in self.s["log"] if now - ts <= 86400]
        if recent:
            lines += ["", "<b>Новое за сутки:</b>"] + [f"• {t}" for t in recent[-5:]]
        if headlines:
            lines += ["", "<b>Свежие новости</b> (СМИ, не официально):"]
            for day, title, url in headlines[:5]:
                item = f"• {day} " + anchor(title, url)
                if len("\n".join(lines + [item])) < 3800:
                    lines.append(item)
        else:
            lines += ["", "Новости сейчас не загрузились."]
        skip = [] if CFG["official"] else [CFG["entry_url"], *CFG["news_pages"]]
        broken = [urllib.parse.urlparse(k).netloc for k, h in self.s["health"].items()
                  if k not in skip and h["ok"] != h["since"]]
        if broken:
            lines += ["", "⚠️ Бот не читает: " + html.escape(", ".join(sorted(set(broken))))]
        return "\n".join(lines)

    # ---------- цикл ----------
    def tick(self, now=None):
        now = now or time.time()
        nxt = self.s.setdefault("next", {})

        def safe(fn, *a):
            try:
                return fn(*a)
            except Exception as e:
                print("fetch:", a[0], type(e).__name__, getattr(e, "code", ""), file=sys.stderr)
                return None

        def due(key, interval):
            if now < nxt.get(key, 0):
                return False
            nxt[key] = now + interval
            return True

        entry_due = CFG["official"] and due("entry", CFG["entry_interval"])
        body = safe(fetch, CFG["entry_url"]) if entry_due else None
        results = []
        if not CFG["official"]:
            for url in [CFG["entry_url"], *CFG["news_pages"]]:
                self.s["health"].pop(url, None)
        signals = None
        if not CFG["official"] and due("signals", CFG["news_interval"]):
            raw = safe(fetch, CFG["headlines_rss"])
            signals = (safe(feed_items, raw) if raw is not None else None) or []
        if CFG["official"] and due("news", CFG["news_interval"]):
            for url in CFG["news_pages"]:
                raw = safe(fetch, url)
                rx = re.compile(CFG["news_regex"], re.I)
                items = None
                if raw is not None:
                    links = Page(url, raw).links
                    if links:  # без ссылок считаем разметку сломанной
                        items = [(u, t, u) for t, u in links if t and rx.search(t)] or [("-", "", "")]
                results.append((url, items, CFG["news_interval"], "📢 <b>Госдеп: новая публикация о DV</b>"))
        if CFG["court_feed"] and due("court", CFG["court_interval"]):
            raw = safe(fetch, CFG["court_feed"])
            items = safe(feed_items, raw) if raw is not None else None
            results.append((CFG["court_feed"], items, CFG["court_interval"], "⚖️ <b>Новое в апелляционном деле</b>"))
        local = datetime.fromtimestamp(now, MSK)
        daily = local.hour >= CFG["daily_hour"] and self.s.get("daily") != local.date().isoformat()
        news = latest_news(CFG["news_ru"]) if daily else []

        with self.lock:
            if entry_due:
                self.on_entry(body, now)
            for key, items, interval, label in results:
                if items and items[0][0] == "-":
                    self.health(key, True, interval, now)
                    self.s["seen"].setdefault(key, [])
                else:
                    self.on_items(key, items, interval, label, now)
            if signals is not None:
                rx = re.compile(CFG["opening_regex"], re.I)
                hits = [(t, t, u) for _, t, u in signals if rx.search(t)] or [("-", "", "")]
                if signals and hits[0][0] == "-":
                    self.health(CFG["headlines_rss"], True, CFG["news_interval"], now)
                    self.s["seen"].setdefault(CFG["headlines_rss"], [])
                else:
                    self.on_items(CFG["headlines_rss"], hits if signals else None, CFG["news_interval"],
                                  "🚨 <b>СМИ пишут о старте регистрации DV</b> (не подтверждено). "
                                  f"Проверьте сами: {CFG['entry_url']}", now)
            self.remind(now)
            if daily:
                self.queue(self.digest(now, news))
                self.s["daily"] = local.date().isoformat()
            self.s["log"] = [x for x in self.s["log"] if now - x[0] <= 2 * 86400]
            self.save()

    # ---------- Telegram и почта ----------
    def tg(self, method, **params):
        url = f"https://api.telegram.org/bot{TOKEN}/{method}"
        data = urllib.parse.urlencode(params).encode()
        wait = 30 + int(params.get("timeout", 0))
        with urllib.request.urlopen(url, data=data, timeout=wait) as r:
            return json.load(r)["result"]

    def send_one(self, chat, text, button=False):
        params = {"chat_id": chat, "text": text, "parse_mode": "HTML", "disable_web_page_preview": "true"}
        if button:
            params["reply_markup"] = json.dumps(
                {"inline_keyboard": [[{"text": "✅ Подал заявку", "callback_data": "submitted"}]]})
        try:
            try:
                self.tg("sendMessage", **params)
            except urllib.error.HTTPError as e:
                if e.code != 400:
                    raise
                params.pop("parse_mode")  # битая разметка не должна блокировать тревогу
                self.tg("sendMessage", **params)
            return True
        except Exception as e:
            # URL не печатаем: в нём токен
            print("Telegram:", type(e).__name__, getattr(e, "code", ""), file=sys.stderr)
            return False

    def mail(self, text):
        if not (ENV.get("SMTP_HOST") and ENV.get("MAIL_TO")):
            return False
        try:
            msg = EmailMessage()
            msg["Subject"] = "DV Monitor: срочно"
            msg["From"] = ENV.get("SMTP_USER") or ENV["MAIL_TO"]
            msg["To"] = ENV["MAIL_TO"]
            msg.set_content(re.sub(r"<[^>]+>", "", html.unescape(text)))
            with smtplib.SMTP_SSL(ENV["SMTP_HOST"], int(ENV.get("SMTP_PORT") or "465"), timeout=30) as s:
                if ENV.get("SMTP_USER"):
                    s.login(ENV["SMTP_USER"], ENV.get("SMTP_PASS", ""))
                s.send_message(msg)
            return True
        except Exception as e:
            print("SMTP:", type(e).__name__, file=sys.stderr)
            return False

    def flush(self):
        with self.lock:
            batch = list(self.s["outbox"])
        for m in batch:
            # получатели, которых уже нет в CHAT_ID (например, исправленная опечатка), отбрасываются
            failed = [c for c in m["chats"] if c in self.chats
                      and not self.send_one(c, m["text"], m["button"])]
            if failed and m["critical"] and not m["mailed"]:
                m["mailed"] = self.mail(m["text"])
            with self.lock:
                m["chats"] = failed
                if not failed:
                    self.s["outbox"].remove(m)
                self.save()

    def command(self, chat, text):
        """Ответ на команду; None, если отвечать не нужно."""
        parts = text.split()
        if not parts:
            return None
        cmd, args = parts[0].split("@")[0], parts[1:]
        if cmd == "/start" and chat not in self.chats:
            return f"Ваш CHAT_ID: <code>{html.escape(chat)}</code>"
        if chat not in self.chats:
            return None
        with self.lock:
            if cmd in ("/submitted", "submitted"):
                self.s["submitted"][chat] = time.time()
                self.save()
                return ("✅ Отмечено. Сохраните номер подтверждения: без него не проверить результат.\n"
                        "Когда объявят дату результатов: /results ГГГГ-ММ-ДД\nОтменить отметку: /reset")
            if cmd == "/reset":
                self.s["submitted"].pop(chat, None)
                self.s["alarm_sent"].pop(chat, None)
                self.save()
                return "Отметка о подаче снята."
            if cmd in ("/deadline", "/results"):
                try:
                    value = date.fromisoformat(args[0]).isoformat()
                except (IndexError, ValueError):
                    return f"Формат: {cmd} ГГГГ-ММ-ДД"
                self.s[cmd[1:]] = value
                self.save()
                return f"Сохранено: {value}"
            if cmd == "/status":
                return self.digest(time.time())
        return "Команды: /status /deadline /submitted /results /reset"

    def handle(self, u):
        """Одно входящее сообщение или нажатие кнопки."""
        cb = u.get("callback_query")
        msg = (cb or {}).get("message") or u.get("message") or {}
        chat = str(msg.get("chat", {}).get("id", ""))
        if cb:
            try:
                self.tg("answerCallbackQuery", callback_query_id=cb["id"])
            except Exception:
                pass  # при запуске по расписанию нажатие уже может устареть
        reply = self.command(chat, cb["data"] if cb else msg.get("text", ""))
        if reply:
            self.send_one(chat, reply)

    def poll(self, offset, timeout):
        for u in self.tg("getUpdates", offset=offset, timeout=timeout):
            offset = u["update_id"] + 1
            self.handle(u)
        return offset

    def listen(self):
        offset = 0
        while True:
            try:
                offset = self.poll(offset, 40)
            except Exception as e:
                print("getUpdates:", type(e).__name__, file=sys.stderr)
                time.sleep(5)
            time.sleep(1)

    def once(self):
        """Один проход для запуска по расписанию. False, если Telegram недоступен."""
        ok = True
        # запуски приходят неровно: уменьшаем интервалы, чтобы не пропускать очередь
        for key in ("entry_interval", "news_interval", "court_interval"):
            CFG[key] = max(0, CFG[key] - 120)
        try:
            self.s["offset"] = self.poll(self.s.get("offset", 0), 0)
        except Exception as e:
            print("getUpdates:", type(e).__name__, getattr(e, "code", ""), file=sys.stderr)
            ok = False
        if self.chats:
            self.tick()
            self.flush()
            self.ping()
        else:
            print("CHAT_ID не задан: отправьте боту /start и запустите ещё раз")
        self.save()
        # в журнал не пишем ID чатов: в публичном репозитории он виден всем
        print("Регистрация:", self.s.get("entry", "неизвестно"))
        for key, h in self.s["health"].items():
            print("OK  " if h["ok"] == h["since"] else "FAIL", key)
        print("Неотправленных сообщений:", len(self.s["outbox"]))
        return ok and not self.s["outbox"]

    def ping(self):
        """Внешний сторож. /fail, если сообщения не уходят."""
        if not HEALTHCHECK_URL:
            return
        try:
            stuck = bool(self.s["outbox"])
            fetch(HEALTHCHECK_URL.rstrip("/") + ("/fail" if stuck else ""), timeout=10)
        except Exception as e:
            print("healthcheck:", type(e).__name__, file=sys.stderr)


def main():
    load_config()
    bot = Bot()
    if "--check" in sys.argv:
        bot = Bot(state_file=os.path.join(BASE, "dv_check.json"), chats=["console"])
        bot.tick()
        print(bot.digest(time.time()))
        return
    if not TOKEN:
        sys.exit("Задайте BOT_TOKEN")
    if "--once" in sys.argv:
        sys.exit(0 if bot.once() else 1)
    threading.Thread(target=bot.listen, daemon=True).start()
    if not bot.chats:
        print("CHAT_ID не задан: отправьте боту /start, впишите ID и перезапустите")
        while True:
            time.sleep(3600)
    while True:
        bot.tick()
        bot.flush()
        bot.ping()
        time.sleep(30)


if __name__ == "__main__":
    main()
