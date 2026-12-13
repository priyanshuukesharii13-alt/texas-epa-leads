# Texas EPA Leads & Multi-Channel Acquisition Engine

Production-hardened B2B regulatory intelligence, GCC/US company discovery, and compliant multi-channel client acquisition system with automatic stop thresholds and live Markdown dashboard reporting.

---

## 1. Architecture Overview

The repository contains two decoupled pipelines:

1. **Legacy Weekly Lead Extractor** ([main.py](main.py) + [.github/workflows/weekly_leads.yml](.github/workflows/weekly_leads.yml))
   - Queries US EPA ECHO for active Texas formal enforcement facilities, enriches compliance risk summaries via `google-genai`, discovers company contacts, and updates `texas_epa_leads.csv` (and standardized hub connector JSON).
2. **Low-Volume Multi-Channel Acquisition & Stop System** ([daily_mailer.py](daily_mailer.py) + [.github/workflows/daily_outreach.yml](.github/workflows/daily_outreach.yml))
   - Discovers newly established & active companies across configured `TARGET_MARKETS` (`KW,OM,US`), validates email MX records (`dnspython`), respects local country/timezone/weekend/holiday windows, sends personalized plain-text outreach + Day-4 follow-ups, monitors IMAP replies/opt-outs, enforces strict daily and global client caps, and updates `DASHBOARD.md`.

### Core Modules

| Module | Responsibility |
| --- | --- |
| `main.py` | Weekly Texas EPA formal enforcement extractor (`texas_epa_leads.csv`). Output schema preserved. |
| `crm_engine.py` | Transactional SQLite (`crm_state.db`) + JSON backup (`crm_state_backup.json`) state manager using `BEGIN IMMEDIATE`, idempotent `ALTER TABLE` funnel/MRR/API usage migrations, daily caps, 40/50 client thresholds, authenticated commands, legacy CSV deduplication (`import_legacy_csv_domains`), and `DASHBOARD.md` export. |
| `country_calendar.py` | Detects target country & IANA timezone (`US`, `KW`/`Asia/Kuwait`, `OM`/`Asia/Muscat`, `BH`, `QA`, `SA`, `AE`, `GB`, `CA`, `DE`, `AU`, `IN`, etc.), enforces Fri-Sat GCC vs Sat-Sun Western weekends, public holidays (`holidays` + fallback), and business hours (`08:30–16:30` default). |
| `channel_researcher.py` | Discovers prospects via `MARKET_SEARCH_QUERIES` + lawful `crt.sh` Certificate Transparency logs (`%.com.kw`, `%.com.om`), checks `robots.txt` (`is_url_allowed_by_robots`) with `1.5s` rate limiting, validates email MX records (`has_valid_mx_record`), and generates personalized outreach via `google-genai` (`gemini-3.5-flash-lite` -> `gemma-4-26b-a4b-it` fallback with 3-attempt backoff) and an anti-leak/anti-bracket/anti-link firewall (`is_clean_message`). |
| `reply_monitor.py` | Scans Gmail IMAP (`imap.gmail.com`) for prospect replies (cancels pending follow-ups, updates `reply_status`/`sales_status`), opt-outs (permanent suppression), and existing paying-client support threads (remains active even after `HARD_STOP_50`). |
| `daily_mailer.py` | Orchestrator: legacy CSV sync -> inbox monitor -> 40/50 threshold checks -> due Day-4 follow-ups -> market discovery -> MX check & 3-attempt (`2s -> 4s -> 8s`) SMTP send or human queue (`multichannel_action_queue.csv`) -> CSV exports, `DASHBOARD.md`, and Email + Telegram owner alerts. |
| `control.py` | CLI wrapper for authenticated campaign commands, confirming paying clients (with optional `--mrr`), manual opt-outs, and updating `DASHBOARD.md`. |
| `test_acquisition_system.py` | Comprehensive `unittest` suite covering daily caps, GCC/Western calendars & holidays, 40/50 thresholds, backup restore, AI firewall & backoff, reply/opt-out handling, CLI flags, legacy CSV deduplication, MX checks, SMTP retry, `crt.sh`, `robots.txt`, schema migrations, `DASHBOARD.md`, and Telegram alerts. |

---

## 2. Strict Safety & Compliance Invariants

- **Unified Daily Cap**: Default **10** unique companies per local business day across **all channels combined** (hard ceiling **15** — cannot be exceeded via CLI or DB).
- **Paying-Client Stop Thresholds**:
  - **40 confirmed paying clients** -> automatic pause (`PAUSED_TARGET_40`), preserving CRM records and awaiting explicit `--authorize`.
  - **50 confirmed paying clients** -> permanent hard stop (`HARD_STOP_50`, `TARGET REACHED`), cancelling pending new-prospect outreach while keeping existing paying-client support monitoring active.
  - Only verified paying agreements (`confirm_paying_client`) increment the global counter — never scraped leads, unanswered emails, or replies.
- **Compliant Multi-Channel Queue**: Only MX-verified business emails are sent automatically; Contact Form, LinkedIn, and Phone outreach are queued in `multichannel_action_queue.csv` for human execution.
- **Message Firewall**: Strips `thought` parts and rejects draft labels, markdown asterisks (`*`), brackets (`[...]`, `<...>`), and URLs; enforces `Reply STOP to opt out.`.
- **Lawful Discovery & Privacy**: Respects `robots.txt`, rate-limits HTTP/search queries (`1.5s`), and masks recipient PII/passwords in exception logs.

---

## 3. Required GitHub Secrets & Environment Variables

Configure under **GitHub -> Settings -> Secrets and variables -> Actions**:

| Secret | Required | Used By | Purpose |
| --- | --- | --- | --- |
| `GEMINI_API_KEY` | Yes | `main.py`, `channel_researcher.py` | Official `google-genai` API key for lead risk enrichment and prospect research. |
| `GMAIL_USER` | Yes | `daily_mailer.py` | Gmail address or Brevo SMTP relay login (`*@smtp-relay.brevo.com`). |
| `GMAIL_APP_PASSWORD` | Yes | `daily_mailer.py` | Gmail App Password or Brevo SMTP relay key. |
| `IMAP_APP_PASSWORD` | Yes | `reply_monitor.py` | Gmail App Password for `imap.gmail.com` reply and opt-out monitoring. |
| `COMMAND_AUTH_TOKEN` | Yes | `control.py`, `crm_engine.py` | Shared secret token authenticating manual campaign control commands. |
| `TELEGRAM_BOT_TOKEN` | Optional | `daily_mailer.py` | Telegram Bot token for instant threshold/failure alerts. |
| `TELEGRAM_CHAT_ID` | Optional | `daily_mailer.py` | Telegram chat/channel ID receiving owner alerts. |
| `OWNER_NOTIFY_EMAIL` | Optional | `daily_mailer.py` | Override recipient email for owner alerts (defaults to configured owner email). |
| `HUB_DISPATCH_TOKEN` | Optional | `connectors/push_to_hub.py` | GitHub PAT for dispatching standardized leads to `govcon-radar`. |

Optional runtime environment variables: `TARGET_MARKETS` (default `KW,OM,US`), `IMAP_USER`, `IMAP_HOST`, `CRM_DB_FILE`, `CRM_BACKUP_FILE`.

---

## 4. CI/CD Workflow & Concurrency (`.github/workflows/daily_outreach.yml`)

- **Schedule**: `15 */3 * * 0-5` (covers both Gulf Sun–Thu and Western Mon–Fri workweeks under 600 Actions min/month).
- **Concurrency Lock**: `group: texas-epa-leads-crm-lock`, `cancel-in-progress: false` prevents overlapping cron and manual `workflow_dispatch` runs from racing on `crm_state.db`.
- **Python 3.12 + Test Gate**: Runs `python -m unittest discover -v -p "test_*.py"` prior to any `control.py` or `daily_mailer.py` execution.
- **Safe State Persistence**: Stages `crm_state.db`, `crm_state_backup.json`, `DASHBOARD.md`, `hunted_clients.csv`, `sent_clients.csv`, and `multichannel_action_queue.csv`, commits only on non-empty diff, runs `git pull --rebase origin main` (with conflict-safe fallback), and pushes to `origin main`.
- **Failure Alerting**: Final `if: failure()` step invokes `daily_mailer.notify_owner(...)` to send immediate Email + Telegram failure alerts without logging any secrets.

---

## 5. Operator CLI Runbook (`control.py`)

Manual commands can be run via **GitHub Actions -> Low-Volume Multi-Channel Acquisition & Stop System -> Run workflow** or locally:

```bash
# Inspect live status & refresh DASHBOARD.md
python control.py "STATUS" --token "$COMMAND_AUTH_TOKEN"

# Pause or stop campaigns
python control.py "PAUSE ACQUISITION" --token "$COMMAND_AUTH_TOKEN"
python control.py "STOP ALL CAMPAIGNS" --token "$COMMAND_AUTH_TOKEN"

# Start or resume (use --authorize when resuming past 40-client pause or 50-client hard stop)
python control.py "START ACQUISITION" --token "$COMMAND_AUTH_TOKEN"
python control.py "RESUME ACQUISITION" --token "$COMMAND_AUTH_TOKEN" --authorize

# Adjust daily unique-company cap (1..15) or client target
python control.py "SET DAILY LIMIT 10" --token "$COMMAND_AUTH_TOKEN"
python control.py "SET DAILY LIMIT 15" --token "$COMMAND_AUTH_TOKEN"
python control.py "SET CLIENT TARGET 50" --token "$COMMAND_AUTH_TOKEN"

# Confirm a verified paying client (with optional MRR in USD)
python control.py --confirm-domain acme-ehs.com --confirm-name "Acme EHS" --confirm-ref "INV-2026-101" --mrr 750

# Manually record a permanent opt-out
python control.py --opt-out contact@example.com
```

---

## 6. Testing Procedures

```bash
pip install -r requirements.txt
python -m unittest discover -v -p "test_*.py"
```

All tests use isolated temporary directories and dummy tokens (`test-secret-token-2026`) — never production credentials.

---

## 7. Disaster Recovery & Backup Runbook (`crm_state_backup.json`)

Every state-changing CRM operation atomically writes `crm_state_backup.json` alongside `crm_state.db`.

### Automatic Recovery
If `crm_state.db` is missing or empty on startup, `CRMEngine.__init__()` automatically:
1. Initializes the SQLite schema and idempotent `ALTER TABLE` columns.
2. Restores `system_state` (including `PAUSED_TARGET_40`, `HARD_STOP_50`, and `daily_limit`), `confirmed_clients`, `opt_outs`, `companies`, `daily_prospect_log`, `followup_schedule`, `outreach_history`, `replies`, `daily_api_usage`, and `schema_migrations` from `crm_state_backup.json`.
3. Runs `import_legacy_csv_domains()` / `migrate_legacy_csvs()` against `sent_clients.csv` and `hunted_clients.csv` so previously contacted companies are never emailed twice.

### Manual Recovery Procedure (Corrupted or Lost `crm_state.db`)
```bash
# 1. Remove corrupted SQLite database and WAL files (keep crm_state_backup.json intact!)
rm -f crm_state.db crm_state.db-wal crm_state.db-shm

# 2. Rebuild crm_state.db from crm_state_backup.json and verify restored counts
python -c "from crm_engine import CRMEngine; crm = CRMEngine(); print(crm.get_state()); crm.export_dashboard()"

# 3. Verify legacy CSV deduplication is intact
python -c "from crm_engine import CRMEngine; print('Legacy synced:', CRMEngine().import_legacy_csv_domains())"
```
