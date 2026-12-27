#!/usr/bin/env python3
"""RVV widget access.

Personal links that let one person have Claude build the two widgets (word of the day, sign quiz), an admin page
to issue and manage them, and the live widget API. Standard library only: one process, one SQLite file.

Routes (Caddy sends /w/*, /api/* and /admin* here; the rest of rvv.snapko.nl stays static nginx):
  GET  /w/<key>                personal page: steps for the person + the instruction for Claude
  GET  /w/<key>/words.json     data for embed mode
  GET  /w/<key>/signs.json
  GET  /api/<key>/today        live widget: today's word + a batch of sign questions (binds the first device)
  GET  /api/<key>/sample       the same answer without binding, for Claude to check the format while building
  GET  /admin                  list and create links (HTTP basic auth, ADMIN_PASSWORD)
  POST /admin/create, /admin/<id>/<action>

A link burns BURN_MIN minutes after it is first opened: the page and data then answer "already used", so forwarding
it is pointless. Its access period (days) starts at that first opening. The live API keeps working after the burn,
but only for the first device that called it and only until the access period ends.
"""
import base64
import datetime as dt
import hmac
import html
import json
import os
import random
import re
import secrets
import sqlite3
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

try:
    from zoneinfo import ZoneInfo

    TZ = ZoneInfo("Europe/Amsterdam")
except Exception:  # no tz database: fall back to UTC, days then turn at 01:00/02:00 local
    TZ = dt.timezone.utc

HERE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("RVV_DB", "/data/rvv.sqlite")
DATA_DIR = os.environ.get("RVV_DATA", os.path.join(HERE, "data"))
SITE = os.environ.get("RVV_SITE", "https://rvv.snapko.nl").rstrip("/")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
BURN_MIN = int(os.environ.get("RVV_BURN_MIN", "120"))
PORT = int(os.environ.get("PORT", "8080"))
QUIZ_SIZE = 12

# Plans: label and access days. Prices live here too, for when payments are connected; 0 = issued by hand.
PLANS = {
    "trial": {"label": "Пробный", "days": 7, "price": 0},
    "month": {"label": "Месяц", "days": 30, "price": 300},
    "exam": {"label": "До экзамена (3 мес.)", "days": 90, "price": 700},
    "friend": {"label": "Друг (бесплатно, год)", "days": 365, "price": 0},
}
MODES = {"live": "Живой (данные с сайта, срок контролируется)", "embed": "Вшитые данные (работает без сети, срок не контролируется)"}
EXTEND_DAYS = 30

KEY_RE = re.compile(r"^[A-Za-z0-9_-]{12,40}$")
DEVICE_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")

SCHEMA = """
CREATE TABLE IF NOT EXISTS links (
  id INTEGER PRIMARY KEY,
  key TEXT NOT NULL UNIQUE,
  name TEXT NOT NULL,
  plan TEXT NOT NULL,
  mode TEXT NOT NULL,
  days INTEGER NOT NULL,
  note TEXT NOT NULL DEFAULT '',
  created_at INTEGER NOT NULL,
  opened_at INTEGER,            -- first opening of /w/<key>: starts the burn window and the access period
  expires_at INTEGER,           -- end of access; set at first opening, moved by "extend"
  device TEXT,                  -- the live widget bound to this link
  bound_at INTEGER,
  last_seen INTEGER,
  page_hits INTEGER NOT NULL DEFAULT 0,
  data_hits INTEGER NOT NULL DEFAULT 0,
  api_hits INTEGER NOT NULL DEFAULT 0,
  denied_hits INTEGER NOT NULL DEFAULT 0,
  revoked_at INTEGER,
  paid_cents INTEGER NOT NULL DEFAULT 0,   -- for payments later (Mollie): amount and reference
  payment_ref TEXT,
  word_day TEXT,                -- admin override of the word of the day: the date it applies to
  word_nl TEXT                  -- ... and the word (nl) shown on that date
);
"""

_lock = threading.Lock()


def db():
    con = sqlite3.connect(DB_PATH, timeout=10)
    con.row_factory = sqlite3.Row
    return con


def init_db():
    d = os.path.dirname(DB_PATH)
    if d:
        os.makedirs(d, exist_ok=True)
    with db() as con:
        con.executescript(SCHEMA)
        cols = {r[1] for r in con.execute("PRAGMA table_info(links)")}
        for c in ("word_day", "word_nl"):
            if c not in cols:
                con.execute("ALTER TABLE links ADD COLUMN %s TEXT" % c)


def load_json(name):
    with open(os.path.join(DATA_DIR, name), encoding="utf-8") as f:
        return json.load(f)


WORDS = load_json("words.json")
SIGNS = load_json("signs.json")
WORDS_RAW = json.dumps(WORDS, ensure_ascii=False).encode()
SIGNS_RAW = json.dumps(SIGNS, ensure_ascii=False).encode()
KEY_WORDS = [w for w in WORDS if w.get("key")]
QUIZ = [s for s in SIGNS if s.get("quiz")]
WORD_BY_NL = {w["nl"]: w for w in WORDS}
with open(os.path.join(HERE, "instruction.html"), encoding="utf-8") as f:
    INSTRUCTION = f.read()


def now():
    return int(time.time())


def local_day(ts):
    return dt.datetime.fromtimestamp(ts, TZ).date()


def fmt(ts):
    return dt.datetime.fromtimestamp(ts, TZ).strftime("%d.%m.%Y %H:%M") if ts else "—"


def fmt_day(ts):
    return dt.datetime.fromtimestamp(ts, TZ).strftime("%d.%m.%Y") if ts else "—"


def get_link(con, key):
    if not KEY_RE.match(key or ""):
        return None
    return con.execute("SELECT * FROM links WHERE key=?", (key,)).fetchone()


def status_of(row, t):
    """One word for the admin list and for the gates."""
    if row["revoked_at"]:
        return "revoked"
    if row["expires_at"] and t > row["expires_at"]:
        return "expired"
    if row["opened_at"] is None:
        return "new"
    if t <= row["opened_at"] + BURN_MIN * 60:
        return "open"
    return "used"


def open_page(con, key, t):
    """Gate for /w/<key>: the first opening starts the burn window and the access period."""
    with _lock:
        row = get_link(con, key)
        if row is None:
            return None, "unknown"
        if row["opened_at"] is None and not row["revoked_at"]:
            con.execute(
                "UPDATE links SET opened_at=?, expires_at=COALESCE(expires_at, ?) WHERE id=?",
                (t, t + row["days"] * 86400, row["id"]),
            )
            con.commit()
            row = get_link(con, key)
        st = status_of(row, t)
        return row, ("ok" if st == "open" else st)


# ---------- today's content for the live widget ----------


def options_for(sign, rnd):
    same = [s for s in SIGNS if s["cat"] == sign["cat"] and s["nl"] != sign["nl"]]
    other = [s for s in SIGNS if s["cat"] != sign["cat"]]
    rnd.shuffle(same)
    rnd.shuffle(other)
    wrong = (same + other)[:2]
    opts = [sign] + wrong
    rnd.shuffle(opts)
    return [{"nl": o["nl"], "ru": o["ru"]} for o in opts], opts.index(sign)


def today_content(row, t):
    day = local_day(t)
    rnd = random.Random("%s:%s" % (row["key"], day.isoformat()))
    pool = KEY_WORDS if day.toordinal() % 3 == 0 and KEY_WORDS else WORDS
    w = rnd.choice(pool)
    if row["word_day"] == day.isoformat() and row["word_nl"] in WORD_BY_NL:
        w = WORD_BY_NL[row["word_nl"]]
    quiz = []
    for s in rnd.sample(QUIZ, min(QUIZ_SIZE, len(QUIZ))):
        opts, ans = options_for(s, rnd)
        quiz.append(
            {
                "id": s["id"],
                "svg": s["svg"],
                "question": {"nl": "Wat betekent dit bord?", "ru": "Что означает этот знак?"},
                "options": opts,
                "answer": ans,
                "explain": {"nl": s["uitleg"], "ru": s["poyasnenie"]},
            }
        )
    left = max(0, (row["expires_at"] - t + 86399) // 86400) if row["expires_at"] else None
    return {
        "status": "ok",
        "date": day.isoformat(),
        "access_until": fmt_day(row["expires_at"]),
        "days_left": left,
        "word": {"nl": w["nl"], "ru": w["ru"], "key": bool(w.get("key")), "svg": w["svg"]},
        "quiz": quiz,
        "site": SITE + "/",
    }


def api_denied(status, message):
    return {"status": status, "message": message, "renew": SITE + "/widget/"}


# ---------- pages ----------

PAGE_CSS = """body{margin:0;font:17px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Arial,sans-serif;color:#1b2a41;background:#f4f6fa}
main{max-width:720px;margin:0 auto;padding:0 16px 40px}header{background:#0b4ea2;color:#fff;padding:18px 16px;margin:0 -16px 20px}
h1{font-size:22px;margin:0}a{color:#0b4ea2}"""


def simple_page(title, text):
    return (
        '<!DOCTYPE html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">'
        '<meta name="robots" content="noindex"><title>%s</title><style>%s</style></head><body><main><header><h1>%s</h1></header>%s'
        '<p><a href="%s/widget/">Что это за виджеты</a></p></main></body></html>'
    ) % (html.escape(title), PAGE_CSS, html.escape(title), text, SITE)


DENIED_TEXT = {
    "unknown": ("Ссылка не найдена", "<p>Проверьте, что ссылка скопирована целиком.</p>"),
    "used": (
        "Ссылка уже использована",
        "<p>Эта личная ссылка работает только для одного человека и только первые %d минут после открытия. "
        "Если виджеты не получились, попросите новую ссылку у того, кто её прислал.</p>" % BURN_MIN,
    ),
    "revoked": ("Ссылка отозвана", "<p>Попросите новую ссылку у того, кто её прислал.</p>"),
    "expired": ("Доступ закончился", "<p>Срок доступа по этой ссылке закончился. Чтобы продлить, напишите тому, кто её прислал.</p>"),
}


def personal_page(row):
    base = "%s/w/%s" % (SITE, row["key"])
    api = "%s/api/%s" % (SITE, row["key"])
    mode = row["mode"]
    blocks = {"live": "", "embed": ""}
    out = INSTRUCTION
    for m in blocks:
        # keep the block for this link's mode, drop the other
        pat = re.compile(r"<!--MODE:%s-->(.*?)<!--/MODE:%s-->" % (m, m), re.S)
        out = pat.sub((lambda mm: mm.group(1)) if m == mode else "", out)
    return (
        out.replace("{{BASE}}", base)
        .replace("{{API}}", api)
        .replace("{{SITE}}", SITE)
        .replace("{{NAME}}", html.escape(row["name"]))
        .replace("{{UNTIL}}", fmt_day(row["expires_at"]))
        .replace("{{BURN}}", str(BURN_MIN))
    )


ADMIN_CSS = PAGE_CSS + """
main{max-width:1100px}table{border-collapse:collapse;width:100%;background:#fff;border-radius:10px;overflow:hidden;font-size:14px}
th,td{padding:8px 10px;border-bottom:1px solid #e3e8f0;text-align:left;vertical-align:top}th{background:#eaf1fb}
form.new{background:#fff;border-radius:10px;padding:14px;display:flex;flex-wrap:wrap;gap:10px;align-items:end;margin-bottom:20px}
label{display:flex;flex-direction:column;font-size:13px;color:#5b6573;gap:3px}input,select{font:inherit;padding:6px 8px;border:1px solid #c9d3e2;border-radius:8px}
button{font:inherit;font-weight:700;border:0;border-radius:8px;padding:7px 12px;background:#0b4ea2;color:#fff;cursor:pointer}
button.sec{background:#eaf1fb;color:#0b4ea2}button.bad{background:#fdeaea;color:#c8102e}td form{display:inline}
.st{font-weight:700;white-space:nowrap}.st-new{color:#5b6573}.st-open{color:#f08c00}.st-used{color:#1f9d55}.st-expired,.st-revoked{color:#c8102e}
.url{font-family:ui-monospace,Menlo,monospace;font-size:12px;word-break:break-all}.mut{color:#5b6573;font-size:12px}.flash{background:#fff7d6;border-radius:10px;padding:10px 14px;margin-bottom:16px}"""

STATUS_RU = {
    "new": "не открыта",
    "open": "открыта, сгорит",
    "used": "сгорела",
    "expired": "срок истёк",
    "revoked": "отозвана",
}


def admin_page(con, flash=""):
    t = now()
    rows = con.execute("SELECT * FROM links ORDER BY id DESC").fetchall()
    e = html.escape
    plan_opts = "".join('<option value="%s">%s · %d дн.</option>' % (k, e(v["label"]), v["days"]) for k, v in PLANS.items())
    mode_opts = "".join('<option value="%s">%s</option>' % (k, e(v)) for k, v in MODES.items())
    trs = []
    for r in rows:
        st = status_of(r, t)
        state = STATUS_RU[st]
        if st == "open":
            state += " в %s" % fmt(r["opened_at"] + BURN_MIN * 60)[-5:]
        url = "%s/w/%s" % (SITE, r["key"])
        dev = "привязан %s" % fmt(r["bound_at"]) if r["device"] else "нет"
        acts = []
        if r["mode"] == "live" and not r["revoked_at"]:
            dev += (
                "<div class='mut'>слово сегодня: <b>%s</b></div>"
                '<form method="post" action="/admin/%d/word"><input name="word" list="words" placeholder="случайное" size="12">'
                '<button class="sec">Сменить слово</button></form>'
            ) % (e(today_content(r, t)["word"]["nl"]), r["id"])
        if not r["revoked_at"]:
            acts.append('<form method="post" action="/admin/%d/extend"><button class="sec">+%d дн.</button></form>' % (r["id"], EXTEND_DAYS))
            acts.append(
                '<form method="post" action="/admin/%d/reopen"><button class="sec" title="Ещё %d минут на сборку и отвязать виджет">Пересобрать</button></form>'
                % (r["id"], BURN_MIN)
            )
            acts.append('<form method="post" action="/admin/%d/revoke"><button class="bad">Отозвать</button></form>' % r["id"])
        trs.append(
            "<tr><td><b>%s</b><div class='mut'>%s</div></td><td>%s<div class='mut'>%s</div></td>"
            "<td><span class='st st-%s'>%s</span><div class='mut'>создана %s<br>открыта %s</div></td>"
            "<td>до %s</td><td>%s<div class='mut'>последний раз %s<br>стр. %d · данные %d · виджет %d · отказ %d</div></td>"
            "<td><div class='url'>%s</div><button class='sec' type='button' onclick=\"navigator.clipboard.writeText('%s');this.textContent='Скопировано'\">Скопировать</button></td>"
            "<td>%s</td></tr>"
            % (
                e(r["name"]),
                e(r["note"]),
                e(PLANS.get(r["plan"], {"label": r["plan"]})["label"]),
                "живой" if r["mode"] == "live" else "вшитые данные",
                st,
                e(state),
                fmt(r["created_at"]),
                fmt(r["opened_at"]),
                fmt_day(r["expires_at"]) if r["expires_at"] else "%d дн. с открытия" % r["days"],
                dev,
                fmt(r["last_seen"]),
                r["page_hits"],
                r["data_hits"],
                r["api_hits"],
                r["denied_hits"],
                e(url),
                e(url),
                " ".join(acts),
            )
        )
    body = (
        ("<div class='flash'>%s</div>" % flash if flash else "")
        + '<form class="new" method="post" action="/admin/create">'
        '<label>Кому<input name="name" required maxlength="80" placeholder="Имя"></label>'
        '<label>Тариф<select name="plan">%s</select></label>'
        '<label>Режим<select name="mode">%s</select></label>'
        '<label>Заметка<input name="note" maxlength="200" placeholder="необязательно"></label>'
        "<button>Создать ссылку</button></form>"
        "<p class='mut'>Ссылка сгорает через %d минут после первого открытия. Срок доступа считается с первого открытия. "
        "«Пересобрать» даёт ещё %d минут и отвязывает живой виджет, если человек сменил телефон или виджет не получился.</p>"
        "<table><tr><th>Кому</th><th>Тариф</th><th>Ссылка</th><th>Доступ</th><th>Виджет</th><th>Адрес</th><th></th></tr>%s</table>"
    ) % (plan_opts, mode_opts, BURN_MIN, BURN_MIN, "".join(trs) or "<tr><td colspan=7>Ссылок пока нет.</td></tr>")
    body += "<datalist id='words'>%s</datalist>" % "".join("<option value='%s'>" % e(w["nl"], quote=True) for w in WORDS)
    return (
        '<!DOCTYPE html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">'
        '<meta name="robots" content="noindex"><title>RVV · ссылки на виджеты</title><style>%s</style></head><body><main>'
        "<header><h1>Личные ссылки на виджеты</h1></header>%s</main></body></html>"
    ) % (ADMIN_CSS, body)


# ---------- HTTP ----------


class Handler(BaseHTTPRequestHandler):
    server_version = "rvv-api"
    sys_version = ""

    def log_message(self, fmt_, *args):
        # keys are secrets: never write them to the log
        msg = fmt_ % args
        msg = re.sub(r"/(w|api)/[A-Za-z0-9_-]+", r"/\1/<key>", msg)
        msg = re.sub(r"device=[^& \"]+", "device=<id>", msg)
        sys.stderr.write("%s %s\n" % (self.log_date_time_string(), msg))

    def send(self, code, body, ctype="text/html; charset=utf-8", cors=False, extra=None):
        if isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Robots-Tag", "noindex")
        # admin pages keep the origin on their own form posts; everything else sends no referrer at all
        self.send_header("Referrer-Policy", "same-origin" if self.path.startswith("/admin") else "no-referrer")
        if cors:
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def json(self, code, obj):
        self.send(code, json.dumps(obj, ensure_ascii=False), "application/json; charset=utf-8", cors=True)

    # --- admin auth ---
    def authed(self):
        if not ADMIN_PASSWORD:
            self.send(503, simple_page("Админка выключена", "<p>На сервере не задан ADMIN_PASSWORD.</p>"))
            return False
        h = self.headers.get("Authorization", "")
        ok = False
        if h.startswith("Basic "):
            try:
                _, _, pw = base64.b64decode(h[6:]).decode().partition(":")
                ok = hmac.compare_digest(pw.encode(), ADMIN_PASSWORD.encode())
            except Exception:
                ok = False
        if not ok:
            time.sleep(1)
            self.send(401, "Нужен пароль", "text/plain; charset=utf-8", extra={"WWW-Authenticate": 'Basic realm="rvv admin", charset="UTF-8"'})
        return ok

    def same_origin(self):
        # Browsers mark their own form posts; Origin/Referer are the fallback for older ones.
        if self.headers.get("Sec-Fetch-Site") == "same-origin":
            return True
        for src in (self.headers.get("Origin"), self.headers.get("Referer")):
            if src and (src == SITE or src.startswith(SITE + "/")):
                return True
        return False

    def do_OPTIONS(self):
        self.send(204, b"", "text/plain", cors=True)

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        u = urlparse(self.path)
        parts = [p for p in u.path.split("/") if p]
        q = parse_qs(u.query)
        t = now()
        try:
            if u.path == "/health":
                return self.send(200, "ok", "text/plain")
            if parts and parts[0] == "admin" and len(parts) == 1:
                if not self.authed():
                    return
                with db() as con:
                    return self.send(200, admin_page(con))
            if len(parts) in (2, 3) and parts[0] == "w":
                return self.personal(parts, t)
            if len(parts) == 3 and parts[0] == "api" and parts[2] in ("today", "sample"):
                return self.api(parts[1], parts[2], (q.get("device") or [""])[0], t)
            return self.send(404, simple_page("Страница не найдена", ""))
        except Exception as ex:  # never leak details
            sys.stderr.write("error %s: %r\n" % (u.path.split("/")[1] if "/" in u.path else "", ex))
            return self.send(500, simple_page("Ошибка", "<p>Попробуйте ещё раз чуть позже.</p>"))

    def personal(self, parts, t):
        key = parts[1]
        sub = parts[2] if len(parts) == 3 else ""
        if sub not in ("", "words.json", "signs.json"):
            return self.send(404, simple_page("Страница не найдена", ""))
        with db() as con:
            row, st = open_page(con, key, t)
            if st != "ok":
                if row is not None:
                    con.execute("UPDATE links SET denied_hits=denied_hits+1 WHERE id=?", (row["id"],))
                title, text = DENIED_TEXT.get(st, DENIED_TEXT["unknown"])
                if sub:
                    return self.json(410 if row else 404, api_denied(st, title))
                return self.send(410 if row else 404, simple_page(title, text))
            col = "data_hits" if sub else "page_hits"
            con.execute("UPDATE links SET %s=%s+1, last_seen=? WHERE id=?" % (col, col), (t, row["id"]))
        if sub == "words.json":
            return self.send(200, WORDS_RAW, "application/json; charset=utf-8", cors=True)
        if sub == "signs.json":
            return self.send(200, SIGNS_RAW, "application/json; charset=utf-8", cors=True)
        return self.send(200, personal_page(row))

    def api(self, key, kind, device, t):
        with db() as con, _lock:
            row = get_link(con, key)
            if row is None:
                return self.json(404, api_denied("unknown", "Ключ не найден"))
            st = status_of(row, t)
            if st == "revoked":
                con.execute("UPDATE links SET denied_hits=denied_hits+1 WHERE id=?", (row["id"],))
                return self.json(403, api_denied("revoked", "Доступ отозван"))
            if st == "new":
                return self.json(403, api_denied("not_opened", "Сначала откройте личную ссылку"))
            if st == "expired":
                con.execute("UPDATE links SET denied_hits=denied_hits+1, last_seen=? WHERE id=?", (t, row["id"]))
                return self.json(402, api_denied("expired", "Доступ закончился. Чтобы продлить, напишите тому, кто прислал ссылку."))
            if kind == "today":
                if not DEVICE_RE.match(device or ""):
                    return self.json(400, api_denied("no_device", "Нужен параметр device (8–64 символа: буквы, цифры, - и _)"))
                if row["device"] is None:
                    con.execute("UPDATE links SET device=?, bound_at=? WHERE id=?", (device, t, row["id"]))
                elif not hmac.compare_digest(row["device"], device):
                    con.execute("UPDATE links SET denied_hits=denied_hits+1 WHERE id=?", (row["id"],))
                    return self.json(403, api_denied("bound", "Этот доступ уже используется на другом телефоне"))
                con.execute("UPDATE links SET api_hits=api_hits+1, last_seen=? WHERE id=?", (t, row["id"]))
            row = get_link(con, key)
        return self.json(200, today_content(row, t))

    def do_POST(self):
        u = urlparse(self.path)
        parts = [p for p in u.path.split("/") if p]
        if not parts or parts[0] != "admin":
            return self.send(404, simple_page("Страница не найдена", ""))
        if not self.authed():
            return
        if not self.same_origin():
            return self.send(403, simple_page("Запрос отклонён", "<p>Форма отправлена не со страницы админки.</p>"))
        n = min(int(self.headers.get("Content-Length") or 0), 10000)
        form = {k: v[0] for k, v in parse_qs(self.rfile.read(n).decode("utf-8", "replace")).items()}
        t = now()
        with db() as con:
            if parts[1:] == ["create"]:
                name = (form.get("name") or "").strip()[:80]
                plan = form.get("plan") if form.get("plan") in PLANS else "trial"
                mode = form.get("mode") if form.get("mode") in MODES else "live"
                if not name:
                    return self.redirect()
                key = secrets.token_urlsafe(15)
                con.execute(
                    "INSERT INTO links (key,name,plan,mode,days,note,created_at,paid_cents) VALUES (?,?,?,?,?,?,?,0)",
                    (key, name, plan, mode, PLANS[plan]["days"], (form.get("note") or "").strip()[:200], t),
                )
                return self.redirect()
            if len(parts) == 3 and parts[1].isdigit():
                lid, act = int(parts[1]), parts[2]
                row = con.execute("SELECT * FROM links WHERE id=?", (lid,)).fetchone()
                if row is None:
                    return self.redirect()
                if act == "revoke":
                    con.execute("UPDATE links SET revoked_at=? WHERE id=?", (t, lid))
                elif act == "extend":
                    if row["expires_at"]:
                        base = max(row["expires_at"], t)
                        con.execute("UPDATE links SET expires_at=? WHERE id=?", (base + EXTEND_DAYS * 86400, lid))
                    else:
                        con.execute("UPDATE links SET days=days+? WHERE id=?", (EXTEND_DAYS, lid))
                elif act == "reopen":
                    # a fresh build window starting now, and the live widget unbound (new phone, failed build)
                    con.execute("UPDATE links SET opened_at=?, device=NULL, bound_at=NULL WHERE id=? AND opened_at IS NOT NULL", (t, lid))
                elif act == "word":
                    # today's word for this link only; empty field = a random word other than the current one
                    nl = (form.get("word") or "").strip()
                    if nl not in WORD_BY_NL:
                        cur = today_content(row, t)["word"]["nl"]
                        nl = random.choice([w["nl"] for w in WORDS if w["nl"] != cur])
                    con.execute("UPDATE links SET word_day=?, word_nl=? WHERE id=?", (local_day(t).isoformat(), nl, lid))
        return self.redirect()

    def redirect(self):
        self.send(303, b"", "text/plain", extra={"Location": "/admin"})


def main():
    init_db()
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    sys.stderr.write("rvv-api on :%d, %d words, %d signs (%d for quiz), burn %d min\n" % (PORT, len(WORDS), len(SIGNS), len(QUIZ), BURN_MIN))
    srv.serve_forever()


if __name__ == "__main__":
    main()
