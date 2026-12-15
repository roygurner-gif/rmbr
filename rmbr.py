#!/usr/bin/env python3
"""
RMBR — Remember Everything You Forget
Single-screen life dashboard: email + calendar + finances + ask-an-LLM.

MIT licensed.
"""
import os
import sys
import json
import time
import imaplib
import email
import subprocess
import re
import urllib.request
from datetime import datetime
from http.server import HTTPServer, BaseHTTPRequestHandler
import hmac
import ipaddress
from pathlib import Path
from email.header import decode_header

PORT = int(os.environ.get("RMBR_PORT", "8889"))
# Loopback by default. Binding anything else requires RMBR_TOKEN (checked at startup).
HOST = os.environ.get("RMBR_HOST", "127.0.0.1")
TOKEN = os.environ.get("RMBR_TOKEN", "")
# Extra Host-header names to accept (e.g. "rmbr.lan,192.168.0.10"); loopback names always pass.
ALLOWED_HOSTS = {h.strip().lower() for h in os.environ.get("RMBR_ALLOWED_HOSTS", "").split(",") if h.strip()}
MAX_BODY = 64 * 1024
# Only files under this Maildir layout can ever be deleted by /api/nuke.
#
# Each component must start with a letter/digit: no "." or ".." traversal and no
# leading "-". Filenames allow "=" because Dovecot writes names like
# "1700000000.M1P2.host,S=1234,W=1260" (every file in new/ has one); ":" is
# excluded because it only appears in cur/. Used with fullmatch, never match/$,
# since "$" also matches before a trailing newline.
_MAILDIR_FILE = re.compile(
    r"/var/mail/vhosts/"
    r"[A-Za-z0-9][A-Za-z0-9.-]*/"      # domain
    r"[A-Za-z0-9][A-Za-z0-9._+-]*/"    # user
    r"Maildir/new/"
    r"[A-Za-z0-9][A-Za-z0-9._,=-]*"    # message file
)
# The remote command is a constant. Paths go over stdin NUL-separated and xargs
# hands them to rm as argv, so no shell ever parses a filename.
_REMOTE_DELETE = "xargs -0 -r rm -f --"
_SSH_USER = re.compile(r"[a-z_][a-z0-9_-]*")
_SSH_HOST = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]*")
REFRESH_INTERVAL = 300  # 5 minutes

CONFIG_PATH = Path(os.environ.get("RMBR_CONFIG", str(Path.home() / ".rmbr" / "config.json")))

DEFAULT_CONFIG = {
    "vps_host": "",
    "vps_ssh_user": "root",
    "mail_accounts": [],
    "mail_passwords_file": "",
    "local_llm_url": "http://localhost:8003/v1/chat/completions",
    "local_llm_model": "mlx-community/Qwen2.5-14B-Instruct-4bit",
}

def load_config():
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        try:
            with open(CONFIG_PATH) as f:
                cfg.update(json.load(f))
        except Exception as e:
            print(f"  [RMBR] config load error: {e}", file=sys.stderr)
    if os.environ.get("RMBR_VPS_HOST"):
        cfg["vps_host"] = os.environ["RMBR_VPS_HOST"]
    return cfg

CONFIG = load_config()

STATE = {
    "emails": [],
    "email_count": 0,
    "last_check": None,
    "bank_balance": None,
    "next_bill": None,
    "calendar": [],
    "status": "ok",
}

# ============================================================
# STORAGE — SQLite (stdlib). Everything that touches the database lives in
# Store, so moving to Postgres later means rewriting this class only.
# ============================================================
DB_PATH = Path(os.environ.get("RMBR_DB", str(Path.home() / ".rmbr" / "rmbr.db")))
COLUMNS = ("todo", "doing", "done")
CARD_FIELDS = ("title", "detail", "notes", "tag", "due")
MAX_BOARD_BODY = 1024 * 1024  # boards with long notes outgrow the 64 KB API limit


class Store:
    SCHEMA = """
    CREATE TABLE IF NOT EXISTS cards (
        id TEXT PRIMARY KEY, col TEXT NOT NULL, position INTEGER NOT NULL,
        title TEXT NOT NULL DEFAULT '', detail TEXT NOT NULL DEFAULT '',
        notes TEXT NOT NULL DEFAULT '', tag TEXT NOT NULL DEFAULT '',
        due TEXT NOT NULL DEFAULT '', updated TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS dock (
        position INTEGER PRIMARY KEY, data TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
    """

    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self._conn() as c:
            c.executescript(self.SCHEMA)
        try:
            os.chmod(self.path, 0o600)  # board holds personal data
        except OSError:
            pass

    def _conn(self):
        import sqlite3
        conn = sqlite3.connect(self.path, timeout=5)
        conn.row_factory = sqlite3.Row
        return conn

    # --- key/value (balance, next bill, board version, init flag) ---
    def get(self, key, default=None):
        with self._conn() as c:
            row = c.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return json.loads(row["value"]) if row else default

    def put(self, key, value):
        with self._conn() as c:
            c.execute("INSERT INTO kv(key,value) VALUES(?,?) "
                      "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                      (key, json.dumps(value)))

    # --- board ---
    def board(self):
        out = {col: [] for col in COLUMNS}
        with self._conn() as c:
            for r in c.execute("SELECT * FROM cards ORDER BY col, position"):
                if r["col"] in out:
                    out[r["col"]].append({"id": r["id"], **{f: r[f] for f in CARD_FIELDS}})
            dock = [json.loads(r["data"]) for r in c.execute("SELECT data FROM dock ORDER BY position")]
        return {"board": out, "dock": dock,
                "version": self.get("board_version", 0),
                "initialized": self.get("board_initialized", False)}

    def save_board(self, board, dock, expected_version=None):
        """Replace the whole board atomically. Returns the new version, or None
        if expected_version is stale (another tab saved first)."""
        now = datetime.now().isoformat(timespec="seconds")
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute("SELECT value FROM kv WHERE key='board_version'").fetchone()
            current = json.loads(row["value"]) if row else 0
            if expected_version is not None and expected_version != current:
                c.execute("ROLLBACK")
                return None
            c.execute("DELETE FROM cards")
            for col in COLUMNS:
                for pos, card in enumerate(board.get(col) or []):
                    c.execute(
                        "INSERT INTO cards(id,col,position,title,detail,notes,tag,due,updated) "
                        "VALUES(?,?,?,?,?,?,?,?,?)",
                        (str(card.get("id") or f"c{time.time_ns()}{pos}"), col, pos,
                         *[str(card.get(f) or "") for f in CARD_FIELDS], now))
            c.execute("DELETE FROM dock")
            for pos, item in enumerate(dock or []):
                c.execute("INSERT INTO dock(position,data) VALUES(?,?)", (pos, json.dumps(item)))
            new = current + 1
            for k, v in (("board_version", new), ("board_initialized", True)):
                c.execute("INSERT INTO kv(key,value) VALUES(?,?) "
                          "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (k, json.dumps(v)))
        return new


def valid_board(data):
    """Shape check for POST /api/board: {board:{todo:[...],...}, dock:[...]}."""
    board, dock = data.get("board"), data.get("dock", [])
    if not isinstance(board, dict) or not isinstance(dock, list):
        return False
    for col in COLUMNS:
        cards = board.get(col, [])
        if not isinstance(cards, list) or not all(isinstance(c, dict) for c in cards):
            return False
    return all(isinstance(d, dict) for d in dock)


STORE = None


def store():
    global STORE
    if STORE is None:
        STORE = Store(DB_PATH)
        STATE["bank_balance"] = STORE.get("bank_balance")
        STATE["next_bill"] = STORE.get("next_bill")
    return STORE

def check_calendar():
    """Pull upcoming events from macOS Calendar via icalBuddy."""
    try:
        result = subprocess.run(
            ["icalBuddy", "-n", "eventsToday+7"],
            capture_output=True, text=True, timeout=10
        )
        events = []
        current_title = None
        for line in result.stdout.strip().split('\n'):
            if not line.strip():
                continue
            if line.startswith('•') or line.startswith('* '):
                current_title = line.lstrip('•* ').strip()
            elif line.startswith('    ') and current_title:
                when = line.strip()
                events.append({"title": current_title, "when": when})
                current_title = None
            elif current_title and not line.startswith(' '):
                events.append({"title": current_title, "when": ""})
                current_title = line.lstrip('•* ').strip()
        if current_title:
            events.append({"title": current_title, "when": ""})
        STATE["calendar"] = events
    except Exception as e:
        STATE["calendar"] = [{"title": f"Calendar error: {e}", "when": ""}]

SPAM_KEYWORDS = [
    "cloud storage", "urology", "wellness insider", "weight loss",
    "gelatin", "prostate", "storage renewal", "account locked",
    "payment failed", "seo expert", "web presence", "build your app",
    "data entry", "virtual assistant"
]

def decode_mime_header(header):
    if not header:
        return ""
    parts = decode_header(header)
    result = []
    for part, encoding in parts:
        if isinstance(part, bytes):
            try:
                result.append(part.decode(encoding or 'utf-8', errors='replace'))
            except:
                result.append(part.decode('utf-8', errors='replace'))
        else:
            result.append(part)
    return ' '.join(result)

def is_spam(from_addr, subject):
    combined = (from_addr + " " + subject).lower()
    return any(kw in combined for kw in SPAM_KEYWORDS)

def check_emails():
    """Pull emails from all configured IMAP accounts."""
    all_emails = []

    for account in CONFIG["mail_accounts"]:
        try:
            mail = imaplib.IMAP4_SSL(account["server"], account.get("port", 993))
            mail.login(account["user"], get_password(account["user"]))
            mail.select("INBOX")

            status, messages = mail.search(None, "UNSEEN")
            if status == "OK" and messages[0]:
                msg_ids = messages[0].split()
                for msg_id in msg_ids[-20:]:
                    status, data = mail.fetch(msg_id, "(RFC822)")
                    if status == "OK":
                        msg = email.message_from_bytes(data[0][1])
                        from_addr = decode_mime_header(msg["From"])
                        subject = decode_mime_header(msg["Subject"])
                        date = msg["Date"]
                        spam = is_spam(from_addr, subject)

                        all_emails.append({
                            "account": account["user"],
                            "from": from_addr[:60],
                            "subject": subject[:80],
                            "date": date,
                            "spam": spam,
                            "msg_id": msg_id.decode(),
                        })

            mail.logout()
        except Exception as e:
            all_emails.append({
                "account": account["user"],
                "from": "ERROR",
                "subject": str(e)[:80],
                "date": datetime.now().isoformat(),
                "spam": False,
                "msg_id": "",
            })

    all_emails.sort(key=lambda x: (x["spam"], x["date"]), reverse=False)
    STATE["emails"] = all_emails
    STATE["email_count"] = len([e for e in all_emails if not e["spam"]])
    STATE["last_check"] = datetime.now().isoformat()

def check_emails_ssh():
    """Fallback: check emails by SSH'ing to a VPS running Dovecot+vhosts.
    Walks /var/mail/vhosts/<domain>/<user>/Maildir/new/* on the remote side.
    Requires SSH key auth (no password prompt)."""
    if not CONFIG["vps_host"]:
        STATE["emails"] = []
        STATE["email_count"] = 0
        STATE["last_check"] = datetime.now().isoformat()
        return
    try:
        result = subprocess.run(
            ["ssh", "-o", "ConnectTimeout=10",
             ssh_target(),
             """
             for box in /var/mail/vhosts/*/; do
                 domain=$(basename "$box")
                 for user in "$box"*/; do
                     uname=$(basename "$user")
                     for f in "${user}Maildir/new/"*; do
                         [ -f "$f" ] || continue
                         from=$(grep -m1 "^From:" "$f" 2>/dev/null | head -c 80)
                         subj=$(grep -m1 "^Subject:" "$f" 2>/dev/null | head -c 80)
                         echo "${uname}@${domain}|${f}|${from}|${subj}"
                     done
                 done
             done
             """],
            capture_output=True, text=True, timeout=30
        )

        all_emails = []
        for line in result.stdout.strip().split('\n'):
            if '|' not in line:
                continue
            parts = line.split('|', 3)
            if len(parts) < 4:
                continue
            account, path = parts[0], parts[1]
            from_addr = parts[2].replace("From: ", "")[:60]
            subject = parts[3].replace("Subject: ", "")[:80]
            spam = is_spam(from_addr, subject)

            all_emails.append({
                "account": account,
                "from": from_addr,
                "subject": subject,
                "date": "",
                "spam": spam,
                "msg_id": "",
                "_path": path,   # server-side only; stripped from API responses
            })

        all_emails.sort(key=lambda x: x["spam"])
        STATE["emails"] = all_emails
        STATE["email_count"] = len([e for e in all_emails if not e["spam"]])
        STATE["last_check"] = datetime.now().isoformat()

    except Exception as e:
        STATE["emails"] = [{"account": "error", "from": "SSH Error", "subject": str(e), "date": "", "spam": False, "msg_id": ""}]

def get_password(user):
    """Get email password from passwords file."""
    candidates = []
    if CONFIG.get("mail_passwords_file"):
        candidates.append(Path(CONFIG["mail_passwords_file"]))
    candidates.append(Path.home() / ".rmbr" / "mail_passwords.json")
    for config_file in candidates:
        if config_file.exists():
            with open(config_file) as f:
                passwords = json.load(f)
            return passwords.get(user, "")
    return ""

def set_balance(balance, next_bill=None):
    STATE["bank_balance"] = balance
    store().put("bank_balance", balance)
    if next_bill:
        STATE["next_bill"] = next_bill
        store().put("next_bill", next_bill)

def _kanban_html():
    """Locate kanban.html — same dir as this script, or ./web/, or ../web/."""
    here = Path(__file__).parent
    for candidate in (here / "kanban.html", here / "web" / "kanban.html",
                      here.parent / "web" / "kanban.html"):
        if candidate.exists():
            return candidate.read_text()
    return DASHBOARD

def spam_paths(emails):
    """Maildir files of messages classified as spam — the only thing /api/nuke deletes."""
    return [e["_path"] for e in emails
            if e.get("spam") and _MAILDIR_FILE.fullmatch(e.get("_path") or "")]


def ssh_target():
    """user@host from config, validated so neither can be read by ssh as an option."""
    user, host = CONFIG["vps_ssh_user"], CONFIG["vps_host"]
    if not (_SSH_USER.fullmatch(user or "") and _SSH_HOST.fullmatch(host or "")):
        raise ValueError(f"invalid vps_ssh_user/vps_host: {user!r}@{host!r}")
    return f"{user}@{host}"


def delete_remote(paths):
    """Delete validated Maildir files on the VPS. Returns ssh's exit code."""
    paths = [p for p in paths if _MAILDIR_FILE.fullmatch(p)]  # re-check at the boundary
    if not paths:
        return 0
    payload = b"".join(p.encode() + b"\0" for p in paths)
    r = subprocess.run(
        ["ssh", "-o", "ConnectTimeout=10", "-o", "BatchMode=yes", ssh_target(), _REMOTE_DELETE],
        input=payload, capture_output=True, timeout=15)
    return r.returncode


def public_emails(emails):
    return [{k: v for k, v in e.items() if not k.startswith("_")} for e in emails]


def public_state():
    return {**STATE, "emails": public_emails(STATE["emails"])}


def host_allowed(host_header, bind_host=None):
    """Reject DNS-rebinding: the Host header must name this machine, not some attacker domain."""
    if not host_header:
        return False
    h = host_header.strip().lower()
    if h.startswith("["):
        h = h[1:h.find("]")] if "]" in h else h
    elif h.count(":") == 1:
        h = h.rsplit(":", 1)[0]
    if h in ("localhost", "127.0.0.1", "::1") or h in ALLOWED_HOSTS:
        return True
    if bind_host and h == bind_host.lower():
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def is_loopback_bind(host):
    if host in ("localhost",):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class RmbrHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def _guard(self):
        """
        Every request: Host must be ours (blocks DNS rebinding).
        Every /api call: must carry X-RMBR (a custom header, so other origins
        can't send it without a CORS preflight we never approve — blocks CSRF
        and cross-site reads), plus the token when RMBR_TOKEN is set.
        """
        if not host_allowed(self.headers.get("Host"), HOST):
            self.send_error(403, "Host not allowed")
            return False
        if self.path.startswith("/api/"):
            if self.headers.get("X-RMBR") != "1":
                self.send_error(403, "Missing X-RMBR header")
                return False
            if TOKEN and not hmac.compare_digest(self.headers.get("X-RMBR-Token", ""), TOKEN):
                self.send_error(401, "Bad or missing token")
                return False
        return True

    def _body_json(self, limit=MAX_BODY):
        try:
            n = int(self.headers.get("Content-Length", 0))
        except ValueError:
            n = -1
        if n < 0 or n > limit:
            self._json({"error": "body too large"}, 413)
            return None
        try:
            data = json.loads(self.rfile.read(n) or b"{}")
        except json.JSONDecodeError:
            self._json({"error": "invalid JSON"}, 400)
            return None
        if not isinstance(data, dict):
            self._json({"error": "expected a JSON object"}, 400)
            return None
        return data

    def do_GET(self):
        if not self._guard():
            return
        if self.path == "/api/emails":
            self._json({"emails": public_emails(STATE["emails"]), "count": STATE["email_count"], "last_check": STATE["last_check"]})
        elif self.path == "/api/calendar":
            check_calendar()
            self._json({"events": STATE["calendar"]})
        elif self.path == "/api/status":
            self._json(public_state())
        elif self.path == "/api/board":
            self._json(store().board())
        elif self.path == "/api/refresh":
            check_emails_ssh()
            check_calendar()
            self._json({"refreshed": True, "count": STATE["email_count"]})
        elif self.path == "/health":
            self._json({"status": "OK", "service": "rmbr"})
        elif self.path == "/old":
            self._html(DASHBOARD)
        elif self.path == "/":
            self._html(_kanban_html())
        else:
            self.send_error(404)

    def do_POST(self):
        if not self._guard():
            return
        if self.path not in ("/api/balance", "/api/ask", "/api/nuke", "/api/board"):
            self.send_error(404)
            return
        data = self._body_json(MAX_BOARD_BODY if self.path == "/api/board" else MAX_BODY)
        if data is None:
            return

        if self.path == "/api/board":
            if not valid_board(data):
                self._json({"error": "expected {board:{todo,doing,done}, dock:[]}"}, 400)
                return
            version = store().save_board(data["board"], data.get("dock", []),
                                         data.get("version"))
            if version is None:
                self._json({"error": "stale board — reload", **store().board()}, 409)
            else:
                self._json({"saved": True, "version": version})
        elif self.path == "/api/balance":
            set_balance(data.get("balance"), data.get("next_bill"))
            self._json({"updated": True})
        elif self.path == "/api/ask":
            question = str(data.get("question", ""))[:2000]

            context_parts = []
            if STATE["bank_balance"] is not None:
                context_parts.append(f"Bank balance: ${STATE['bank_balance']:,}")
            if STATE["next_bill"]:
                context_parts.append(f"Next bill: {STATE['next_bill']}")
            if STATE["calendar"]:
                cal_lines = [f"- {e['title']}: {e['when']}" for e in STATE["calendar"]]
                context_parts.append("Upcoming calendar:\n" + "\n".join(cal_lines))
            if STATE["emails"]:
                real = [e for e in STATE["emails"] if not e["spam"]]
                spam_count = len(STATE["emails"]) - len(real)
                context_parts.append(f"Emails: {len(real)} real, {spam_count} spam")
                if real:
                    email_lines = [f"- From: {e['from']} | Subject: {e['subject']}" for e in real[:5]]
                    context_parts.append("Real emails:\n" + "\n".join(email_lines))
            else:
                context_parts.append("Emails: Inbox zero")
            board = store().board()["board"]
            for col in ("doing", "todo"):
                cards = board.get(col, [])[:15]
                if cards:
                    lines = [f"- {c['title']}" + (f" (due {c['due']})" if c["due"] else "")
                             + (f": {c['detail'][:80]}" if c["detail"] else "") for c in cards]
                    context_parts.append(f"Board {col.upper()}:\n" + "\n".join(lines))

            context = "\n".join(context_parts)
            today = datetime.now().strftime("%A, %B %d, %Y at %I:%M %p")

            system_prompt = f"You are RMBR, a personal life dashboard assistant. You have access to the user's real data. Today is {today}. Be concise and direct. Answer from the data below.\n\nCURRENT STATE:\n{context}"

            try:
                llm_body = json.dumps({
                    "model": CONFIG["local_llm_model"],
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": question}
                    ],
                    "max_tokens": 200
                }).encode()
                req = urllib.request.Request(
                    CONFIG["local_llm_url"],
                    data=llm_body,
                    headers={"Content-Type": "application/json"}
                )
                resp = urllib.request.urlopen(req, timeout=30)
                result = json.loads(resp.read())
                answer = result["choices"][0]["message"]["content"]
                self._json({"answer": answer})
            except Exception as e:
                self._json({"answer": f"LLM offline: {e}"})
        elif self.path == "/api/nuke":
            if not CONFIG["vps_host"]:
                self._json({"error": "vps_host not configured"}, 400)
                return
            targets = spam_paths(STATE["emails"])
            if not targets:
                self._json({"nuked": 0, "remaining": STATE["email_count"]})
                return
            try:
                rc = delete_remote(targets)
                if rc != 0:
                    self._json({"error": f"remote delete failed (ssh exit {rc})"}, 502)
                    return
                check_emails_ssh()
                self._json({"nuked": len(targets), "remaining": STATE["email_count"]})
            except Exception as e:
                self._json({"error": str(e)}, 500)
        else:
            self.send_error(404)

    def _json(self, data, status=200):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _html(self, html):
        body = html.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(body)

DASHBOARD = r"""<!DOCTYPE html>
<html>
<head>
<title>RMBR — Remember Everything</title>
<style>
* { margin:0; padding:0; box-sizing:border-box; }
body { background:#0a0a0f; color:#e0e0e0; font-family:'SF Mono',Menlo,monospace; }

.header { background:#0d0d14; border-bottom:1px solid #1a1a2e; padding:16px 24px; display:flex; justify-content:space-between; align-items:center; }
.logo { font-size:20px; font-weight:700; color:#f59e0b; letter-spacing:3px; }
.logo span { color:#666; font-size:12px; font-weight:300; }
.tagline { color:#555; font-size:11px; }

.container { max-width:900px; margin:0 auto; padding:20px; }

.balance-card { background:linear-gradient(135deg, #111118, #1a1a2e); border:1px solid #f59e0b; border-radius:16px; padding:40px; text-align:center; margin-bottom:20px; }
.balance-amount { font-size:48px; font-weight:700; color:#0f6; }
.balance-label { font-size:12px; color:#666; text-transform:uppercase; letter-spacing:2px; margin-top:8px; }
.balance-ok { font-size:14px; color:#0f6; margin-top:12px; }
.next-bill { color:#888; font-size:13px; margin-top:8px; }

.section { background:#111118; border:1px solid #1a1a2e; border-radius:12px; margin-bottom:16px; overflow:hidden; }
.section-header { padding:14px 20px; border-bottom:1px solid #1a1a2e; display:flex; justify-content:space-between; align-items:center; }
.section-title { font-size:13px; font-weight:600; color:#fff; text-transform:uppercase; letter-spacing:1px; }
.badge { background:rgba(245,158,11,0.2); color:#f59e0b; padding:3px 10px; border-radius:10px; font-size:11px; font-weight:600; }
.badge.spam { background:rgba(255,68,68,0.2); color:#f44; }

.email-row { display:grid; grid-template-columns:1fr 2fr 60px; padding:12px 20px; border-bottom:1px solid #0d0d14; align-items:center; }
.email-row.spam { opacity:0.4; }
.email-from { color:#ccc; font-size:12px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
.email-subject { color:#888; font-size:12px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
.email-tag { font-size:10px; text-align:right; }
.email-tag.real { color:#0f6; }
.email-tag.junk { color:#f44; }

.btn { background:none; border:1px solid #333; color:#666; padding:6px 14px; border-radius:6px; font-size:11px; cursor:pointer; font-family:inherit; }
.btn:hover { border-color:#f59e0b; color:#f59e0b; }
.btn.danger { border-color:#f44; color:#f44; }
.btn.danger:hover { background:rgba(255,68,68,0.1); }

.footer { text-align:center; padding:20px; color:#333; font-size:10px; }
</style>
</head>
<body>

<div class="header">
    <div><div class="logo">RMBR <span>Life Dashboard</span></div></div>
    <div class="tagline">remembers everything you forget</div>
</div>

<div class="container">
    <div class="balance-card">
        <div class="balance-label">Checking</div>
        <div class="balance-amount" id="balance">—</div>
        <div class="balance-ok" id="balanceOk"></div>
        <div class="next-bill" id="nextBill"></div>
    </div>

    <div class="section">
        <div class="section-header">
            <span class="section-title">Emails</span>
            <div style="display:flex;gap:8px">
                <span class="badge" id="emailCount">0</span>
                <button class="btn" onclick="refreshEmails()">Refresh</button>
                <button class="btn danger" onclick="nukeSpam()">Nuke Spam</button>
            </div>
        </div>
        <div id="emails"></div>
    </div>
</div>

    <div class="section">
        <div class="section-header">
            <span class="section-title">Calendar</span>
            <span class="badge" id="calCount">0</span>
        </div>
        <div id="calendar"></div>
    </div>

    <div class="section">
        <div class="section-header">
            <span class="section-title">Ask RMBR</span>
            <span class="badge" id="llmStatus">14B</span>
        </div>
        <div style="padding:16px 20px">
            <div style="display:flex;gap:8px">
                <input type="text" id="askInput" placeholder="RMBR, what's my..." style="flex:1;padding:10px;background:#0a0a0f;border:1px solid #333;color:#e0e0e0;font-family:inherit;font-size:13px;border-radius:6px" onkeypress="if(event.key==='Enter')askRmbr()">
                <button class="btn" onclick="askRmbr()" style="background:#f59e0b;color:#0a0a0f;border:none;font-weight:600">Ask</button>
            </div>
            <div id="answer" style="margin-top:12px;color:#ccc;font-size:13px;line-height:1.6;min-height:20px"></div>
        </div>
    </div>

<div class="footer">RMBR — because you forgot again</div>

<script>
// RMBR API: same-origin, custom header (CSRF guard) + optional token from #token=...
const RMBR_TOKEN = (() => {
    const m = location.hash.match(/token=([^&]+)/);
    try {
        if (m) { sessionStorage.setItem('rmbr_token', decodeURIComponent(m[1])); history.replaceState(null, '', location.pathname); }
        return sessionStorage.getItem('rmbr_token') || '';
    } catch (e) { return m ? decodeURIComponent(m[1]) : ''; }
})();
function api(path, opts = {}) {
    const headers = Object.assign({'X-RMBR': '1'}, opts.headers || {});
    if (RMBR_TOKEN) headers['X-RMBR-Token'] = RMBR_TOKEN;
    return fetch(path, Object.assign({}, opts, {headers}));
}

async function loadStatus() {
    try {
        const r = await api('/api/status');
        const d = await r.json();

        if (d.bank_balance !== null) {
            document.getElementById('balance').textContent = '$' + d.bank_balance.toLocaleString();
            document.getElementById('balanceOk').textContent = '✓ you\\'re fine';
        } else {
            document.getElementById('balance').textContent = '—';
            document.getElementById('balanceOk').textContent = 'POST /api/balance to set';
        }

        if (d.next_bill) {
            document.getElementById('nextBill').textContent = 'Next bill: ' + d.next_bill;
        }

        const cal = d.calendar || [];
        document.getElementById('calCount').textContent = cal.length + ' upcoming';
        let chtml = '';
        for (const ev of cal) {
            chtml += '<div style="display:flex;justify-content:space-between;padding:10px 20px;border-bottom:1px solid #0d0d14">' +
                '<span style="color:#ccc;font-size:13px">' + ev.title + '</span>' +
                '<span style="color:#f59e0b;font-size:12px">' + ev.when + '</span>' +
                '</div>';
        }
        document.getElementById('calendar').innerHTML = chtml || '<div style="padding:20px;color:#555;text-align:center">No upcoming events.</div>';

        const real = d.emails.filter(e => !e.spam);
        const spam = d.emails.filter(e => e.spam);
        document.getElementById('emailCount').textContent = real.length + ' real / ' + spam.length + ' spam';

        let html = '';
        for (const e of d.emails) {
            html += '<div class="email-row' + (e.spam ? ' spam' : '') + '">' +
                '<div class="email-from">' + e.from + '</div>' +
                '<div class="email-subject">' + e.subject + '</div>' +
                '<div class="email-tag ' + (e.spam ? 'junk' : 'real') + '">' + (e.spam ? 'SPAM' : 'REAL') + '</div>' +
                '</div>';
        }
        document.getElementById('emails').innerHTML = html || '<div style="padding:20px;color:#555;text-align:center">No emails. Inbox zero.</div>';

    } catch(e) {
        document.getElementById('balance').textContent = 'OFFLINE';
    }
}

async function refreshEmails() {
    document.getElementById('emailCount').textContent = 'checking...';
    await api('/api/refresh');
    loadStatus();
}

async function nukeSpam() {
    if (confirm('Nuke all emails?')) {
        await api('/api/nuke', {method: 'POST'});
        loadStatus();
    }
}

async function askRmbr() {
    const input = document.getElementById('askInput');
    const answer = document.getElementById('answer');
    const q = input.value.trim();
    if (!q) return;
    answer.textContent = 'thinking...';
    answer.style.color = '#f59e0b';
    try {
        const r = await api('/api/ask', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({question: q})
        });
        const d = await r.json();
        answer.textContent = d.answer;
        answer.style.color = '#ccc';
    } catch(e) {
        answer.textContent = 'LLM offline';
        answer.style.color = '#f44';
    }
    input.value = '';
}

loadStatus();
setInterval(loadStatus, 60000);
</script>
</body>
</html>"""

if __name__ == "__main__":
    if not is_loopback_bind(HOST) and not TOKEN:
        sys.exit(f"  [RMBR] refusing to bind {HOST} without RMBR_TOKEN — your mail, calendar "
                 "and balance would be open to the network. Set RMBR_TOKEN or use 127.0.0.1.")
    print(f"  [RMBR] Dashboard on http://{HOST}:{PORT}" + ("  (token required: open /#token=...)" if TOKEN else ""))
    print(f"  [RMBR] Local LLM: {CONFIG['local_llm_model']} @ {CONFIG['local_llm_url']}")
    print(f"  [RMBR] Board DB: {store().path}")
    if CONFIG["vps_host"]:
        print(f"  [RMBR] Mail check via SSH to {CONFIG['vps_host']}")
    else:
        print(f"  [RMBR] No vps_host configured — mail check disabled")

    check_emails_ssh()
    check_calendar()
    print(f"  [RMBR] Found {STATE['email_count']} real emails, {len(STATE['emails']) - STATE['email_count']} spam")
    print(f"  [RMBR] Found {len(STATE['calendar'])} calendar events")

    server = HTTPServer((HOST, PORT), RmbrHandler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()
