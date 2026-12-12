# Texas EPA Leads & Multi-Channel Acquisition Engine

Automated environmental regulatory intelligence and compliant B2B acquisition system consisting of two decoupled pipelines:

1. **Legacy Weekly Lead Extractor** (`main.py` + `.github/workflows/weekly_leads.yml`): Scrapes active Texas EPA formal enforcement facilities via US EPA ECHO, enriches compliance risk summaries via Gemini, discovers company contacts, and updates `texas_epa_leads.csv` weekly.
2. **Low-Volume Multi-Channel Acquisition & Stop System** (`daily_mailer.py` + `.github/workflows/daily_outreach.yml`): Researches boutique environmental/EHS firms, verifies email deliverability, respects each prospect's local country/timezone/holidays/business hours, sends personalized plain-text outreach + Day-4 follow-ups, monitors inbox replies/opt-outs, and enforces strict daily and global client caps.

---

## Architecture Overview

| Module | Responsibility |
| --- | --- |
| `main.py` | Weekly Texas EPA formal enforcement extractor (`texas_epa_leads.csv`). Schema preserved. |
| `crm_engine.py` | Transactional SQLite (`crm_state.db`) + JSON backup (`crm_state_backup.json`) state manager using `BEGIN IMMEDIATE`, daily caps, 40/50 client thresholds, authenticated commands, and one-time legacy CSV migration (`legacy_csv_v1`). |
| `country_calendar.py` | Detects target country, IANA timezone, local weekends, public holidays (`holidays` + fallback), and business hours (`08:30–16:30` default). |
| `channel_researcher.py` | Discovers boutique firms, validates MX/A DNS records (`dnspython`), scores suitability, and generates outreach via `google-genai` (`gemini-3.5-flash-lite` -> `gemma-4-26b-a4b-it` fallback) with a strict JSON + anti-leak/anti-bracket/anti-link firewall. |
| `reply_monitor.py` | Scans Gmail IMAP (`imap.gmail.com`) for prospect replies (cancels follow-ups), opt-outs (permanent suppression), and existing paying-client support threads (active even after `HARD_STOP_50`). |
| `daily_mailer.py` | Orchestrator: inbox monitor -> threshold check -> due Day-4 follow-ups -> prospect discovery -> local-hours email send (with MX check + exponential backoff SMTP retry) or human queue (`multichannel_action_queue.csv`) -> CSV exports. |
| `control.py` | CLI wrapper for authenticated campaign commands, confirming paying clients, and manual opt-outs. |
| `test_acquisition_system.py` | Unit and integration test suite covering limits, calendars, thresholds, disaster recovery, AI firewall, reply monitoring, CLI, legacy CSV migration, MX validation, and SMTP retry. |

---

## Strict Safety & Compliance Invariants

- **Unified Daily Cap**: Default **10** unique companies per local business day across **all channels combined** (hard ceiling **15**).
- **Paying-Client Stop Thresholds**:
  - **40 confirmed paying clients** -> automatic pause (`PAUSED_TARGET_40`), preserving CRM records and awaiting explicit authorization.
  - **50 confirmed paying clients** -> permanent hard stop (`HARD_STOP_50`, `TARGET REACHED`), cancelling pending new-prospect outreach while keeping existing client support active.
  - Only verified paying agreements (`confirm_paying_client`) increment the global counter.
- **Compliant Multi-Channel Queue**: Only verified business emails are sent automatically; Contact Form, LinkedIn, and Phone outreach are queued in `multichannel_action_queue.csv` for human execution.
- **Message Firewall**: Rejects AI `thought` parts, draft labels, markdown asterisks, brackets `[...]`, `<...>`, and URLs; appends `Reply STOP to opt out.`.

---

## Required GitHub Secrets

Configure these secrets under **Settings -> Secrets and variables -> Actions**:

| Secret | Used By | Purpose |
| --- | --- | --- |
| `GEMINI_API_KEY` | `main.py`, `channel_researcher.py` | Google GenAI (`google-genai`) API key for lead risk enrichment and prospect research. |
| `GMAIL_USER` | `daily_mailer.py` | Gmail address or Brevo SMTP login (`*@smtp-relay.brevo.com`). |
| `GMAIL_APP_PASSWORD` | `daily_mailer.py` | Gmail App Password or Brevo SMTP relay key. |
| `IMAP_APP_PASSWORD` | `reply_monitor.py` | Gmail App Password for scanning `imap.gmail.com` inbox replies and opt-outs. |
| `COMMAND_AUTH_TOKEN` | `control.py`, `crm_engine.py` | Shared secret token required for manual campaign control commands. |

Optional environment overrides: `IMAP_USER`, `IMAP_HOST`, `OWNER_NOTIFY_EMAIL`, `CRM_DB_FILE`, `CRM_BACKUP_FILE`.

---

## Manual Commands & CLI Usage

Manual commands can be triggered via **GitHub Actions -> `Low-Volume Multi-Channel Acquisition & Stop System` -> Run workflow** or locally via `control.py`:

```bash
# Check status
python control.py "STATUS" --token "$COMMAND_AUTH_TOKEN"

# Pause or stop
python control.py "PAUSE ACQUISITION" --token "$COMMAND_AUTH_TOKEN"
python control.py "STOP ALL CAMPAIGNS" --token "$COMMAND_AUTH_TOKEN"

# Start / resume (add --authorize if resuming past 40-client pause or 50-client hard stop)
python control.py "START ACQUISITION" --token "$COMMAND_AUTH_TOKEN"
python control.py "RESUME ACQUISITION" --token "$COMMAND_AUTH_TOKEN" --authorize

# Adjust limits / target (daily limit is capped at 15)
python control.py "SET DAILY LIMIT 10" --token "$COMMAND_AUTH_TOKEN"
python control.py "SET DAILY LIMIT 15" --token "$COMMAND_AUTH_TOKEN"
python control.py "SET CLIENT TARGET 50" --token "$COMMAND_AUTH_TOKEN"

# Confirm a verified paying client
python control.py --confirm-domain acme-ehs.com --confirm-name "Acme EHS" --confirm-ref "INV-2026-101"

# Manually record a permanent opt-out
python control.py --opt-out contact@example.com
```

---

## Running Tests Locally

```bash
pip install -r requirements.txt
python -m unittest discover -v -p "test_*.py"
```

---

## Disaster Recovery (`crm_state_backup.json`)

Every state-changing operation atomically exports `crm_state_backup.json` alongside `crm_state.db`.

- **Automatic Recovery**: If `crm_state.db` is missing or empty on startup, `CRMEngine` automatically restores `system_state` (including `PAUSED_TARGET_40`, `HARD_STOP_50`, and `daily_limit`), `confirmed_clients`, `opt_outs`, `companies`, `daily_prospect_log`, `followup_schedule`, `outreach_history`, `replies`, and `schema_migrations` from `crm_state_backup.json`.
- **Manual Recovery**:
  ```bash
  rm -f crm_state.db crm_state.db-wal crm_state.db-shm
  python -c "from crm_engine import CRMEngine; print(CRMEngine().get_state())"
  ```
