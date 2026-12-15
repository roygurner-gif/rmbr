# RMBR — Life Board

**One screen. All signals.**
A self-hosted life dashboard: kanban + email + calendar + finances + ask-an-LLM, in one tab.

Built for operators who don't want Trello + Notion + Todoist + Gmail + Calendar + their bank app open at the same time. RMBR pulls it all to one URL.

```
┌─────────────────────────────────────────────────────────────┐
│  RMBR   Life Board                            14:32  ◉ OK   │
├─────────────────────────────────────────────────────────────┤
│  TODO (3)        │  DOING (1)       │  DONE (12)            │
│  ─────────────   │  ─────────────   │  ─────────────        │
│  • Renew passport│  • Refactor auth │  ✓ Pay rent           │
│  • Call dentist  │                  │  ✓ Submit timesheet   │
│  • Book flight   │                  │  ✓ Inbox zero         │
├─────────────────────────────────────────────────────────────┤
│  Ask RMBR ▸ "what bills are coming up this week?"           │
├─────────────────────────────────────────────────────────────┤
│  $4,217  ◉ ok   │  📧 3 real / 28 spam  │  🐙 2 commits     │
└─────────────────────────────────────────────────────────────┘
```

## Who it's for

- Technical founders running multiple projects
- Operators who want **one terminal-aesthetic screen**, not a cloud SaaS dashboard
- People who run their own VPS, their own mail, their own everything
- Anyone who's tired of context-switching between five apps to know what's going on

## What it does

| Pane | Source |
|---|---|
| **Kanban board** (TODO / DOING / DONE) | SQLite on your machine (`~/.rmbr/rmbr.db`) |
| **Wallet dock** (insurance, IDs, Rx, emergency contacts) | Same SQLite file |
| **Email** (real vs spam, multi-account) | IMAP, or SSH to your VPS Dovecot maildirs |
| **Calendar** (next 7 days) | macOS Calendar via `icalBuddy` |
| **Bank balance + next bill** | Manual (POST `/api/balance`) — no scraping |
| **Ask RMBR** (chat with your dashboard state) | Local OpenAI-compatible LLM endpoint (MLX / Ollama / vLLM / llama.cpp) |

## Runs air-gapped

RMBR is two files and the Python standard library. The page loads nothing from the internet: no CDN, no web fonts, no analytics, no telemetry. That makes it a fit for offline and sneakernet machines:

- **Install by copying.** Put `rmbr.py` and `kanban.html` on removable media, copy them over, run `python3 rmbr.py`. No `pip`, no package mirror.
- **Works offline:** board, wallet dock, balance, and Ask RMBR (against a model running on the same machine).
- **Needs a network or a Mac:** the email pane (IMAP / SSH) and calendar pane (`icalBuddy`). Leave them unconfigured and they stay empty.
- **Back up or move your data** by copying one file, `~/.rmbr/rmbr.db`.
- **Loopback-only by default**, so nothing listens on the network unless you set `RMBR_HOST` and a token.

If the machine sits on a controlled network, follow that network's software approval process before installing; small and dependency-free makes the review easier, not optional.

## Install

```bash
git clone <this-repo>
cd rmbr
mkdir -p ~/.rmbr && cp config.example.json ~/.rmbr/config.json   # then edit
python3 rmbr.py
```

Open <http://localhost:8889>.

Your board lives in `~/.rmbr/rmbr.db` (owner-only permissions). Upgrading from a version that kept the board in the browser? Open the new version once in that same browser and it imports the old board automatically; the browser copy is left in place as a backup.

### Requirements
- Python 3.9+ (stdlib only — no pip install)
- macOS for calendar pane (uses `icalBuddy`); optional otherwise
- A VPS running Dovecot with vhosts at `/var/mail/vhosts/<domain>/<user>/Maildir/` (optional)
- A local OpenAI-compatible LLM endpoint for "Ask RMBR" (optional — works without it, just disables that pane)

### Config

`~/.rmbr/config.json` — see `config.example.json` for the full schema.

```json
{
  "vps_host": "your.vps.example.com",
  "vps_ssh_user": "root",
  "mail_accounts": [
    {"user": "you@yourdomain.com", "server": "your.vps.example.com", "port": 993}
  ],
  "local_llm_url": "http://localhost:8003/v1/chat/completions",
  "local_llm_model": "mlx-community/Qwen2.5-14B-Instruct-4bit"
}
```

Env overrides: `RMBR_PORT`, `RMBR_CONFIG`, `RMBR_DB` (database path), `RMBR_VPS_HOST`, `RMBR_HOST`, `RMBR_TOKEN`, `RMBR_ALLOWED_HOSTS` (see Security).

## API

| Endpoint | Method | What |
|---|---|---|
| `/` | GET | Kanban UI |
| `/old` | GET | Legacy dashboard UI |
| `/health` | GET | `{"status": "OK"}` |
| `/api/status` | GET | Full state JSON |
| `/api/board` | GET | Board + dock + `version` |
| `/api/board` | POST | `{"board": {"todo": [], "doing": [], "done": []}, "dock": [], "version": 3}` → saves; `409` with the current board if `version` is stale |
| `/api/emails` | GET | Email list |
| `/api/calendar` | GET | Re-pull calendar |
| `/api/refresh` | GET | Re-pull email + calendar |
| `/api/balance` | POST | `{"balance": 4217, "next_bill": "AT&T $89 Jun 15"}` |
| `/api/ask` | POST | `{"question": "what bills this week?"}` → LLM answer with full RMBR state as context |
| `/api/nuke` | POST | Delete the unread messages RMBR classified as spam (only those Maildir files) via SSH |

### Security

RMBR holds your mail, calendar and balance, so it is locked to your machine by default:

- Binds `127.0.0.1`. To reach it from the LAN set `RMBR_HOST=0.0.0.0` **and** `RMBR_TOKEN=<long random>` (it refuses to start without the token), then open `http://<host>:8889/#token=<token>` once; the page keeps it for the session. Add the name you browse to in `RMBR_ALLOWED_HOSTS` (e.g. `rmbr.lan,192.168.0.10`).
- Every `/api/*` call needs the `X-RMBR: 1` header (the dashboard sends it). Other websites can't add it without a CORS preflight RMBR never approves, so a page you visit can't read your data or press Nuke. No `Access-Control-Allow-Origin` is sent.
- The `Host` header must be this machine (loopback, `RMBR_HOST`, or `RMBR_ALLOWED_HOSTS`), which blocks DNS-rebinding.
- Nuke deletes only files it listed and classified as spam, validated against the Maildir layout and shell-quoted.

## Why not Trello / Notion / Todoist?

- **Self-hosted.** Your life data on your hardware. No cloud, no subscription, no exfil.
- **One screen.** Not a kanban app you also have to keep open alongside email + calendar.
- **Ask anything.** "What's on the board, what bills are due, what emails matter — pick one." That query works because the LLM has the full state as context.
- **Terminal aesthetic.** If `htop` is more comforting than Notion, this is for you.
- **Runs offline.** Two files, stdlib only, nothing fetched from the internet. Works on an air-gapped box.
- **Hackable.** ~800 lines of Python, no framework, no ORM, no build step.

## License

MIT — see [LICENSE](LICENSE).
