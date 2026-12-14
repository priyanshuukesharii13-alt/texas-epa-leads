import os
import csv
import time
import random
import smtplib
import requests
import pandas as pd
from datetime import datetime, timezone
from email.mime.text import MIMEText
from typing import Callable, Optional, Dict, Any

from crm_engine import CRMEngine, HARD_MAX_DAILY_LIMIT
from country_calendar import evaluate_outreach_window, next_business_days_utc
from channel_researcher import (
    discover_qualified_prospects,
    get_target_markets,
    is_clean_message,
    validate_email_deliverability,
)
from reply_monitor import monitor_inbox

GMAIL_USER = os.environ.get("GMAIL_USER", "").strip()
GMAIL_APP_PASSWORD = os.environ.get("GMAIL_APP_PASSWORD", "").strip()
OWNER_NOTIFY_EMAIL = os.environ.get("OWNER_NOTIFY_EMAIL", "kesharimrpriyanshu@gmail.com").strip()

LEADS_FILE = "texas_epa_leads.csv"
HUNTED_CSV = "hunted_clients.csv"
SENT_CSV = "sent_clients.csv"
MULTICHANNEL_QUEUE_CSV = "multichannel_action_queue.csv"


def _is_transient_smtp_error(exc: Exception) -> bool:
    if isinstance(exc, smtplib.SMTPAuthenticationError):
        return False
    if isinstance(exc, smtplib.SMTPResponseException):
        return 400 <= exc.smtp_code < 500
    if isinstance(exc, (smtplib.SMTPServerDisconnected, smtplib.SMTPConnectError, TimeoutError, OSError)):
        return True
    return False


def _sanitize_error(exc: Exception, secret: str = "") -> str:
    msg = f"{type(exc).__name__}"
    if isinstance(exc, smtplib.SMTPResponseException):
        msg = f"{msg}(code={exc.smtp_code})"
    if secret and secret in msg:
        msg = msg.replace(secret, "***")
    return msg


def send_email_smtp(
    to_email: str,
    subject: str,
    body: str,
    max_retries: int = 3,
    base_delay: float = 2.0,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> None:
    smtp_user = os.environ.get("GMAIL_USER", GMAIL_USER).strip() or GMAIL_USER
    smtp_password = os.environ.get("GMAIL_APP_PASSWORD", GMAIL_APP_PASSWORD).strip() or GMAIL_APP_PASSWORD
    owner_email = os.environ.get("OWNER_NOTIFY_EMAIL", OWNER_NOTIFY_EMAIL).strip() or OWNER_NOTIFY_EMAIL

    if not smtp_user or not smtp_password:
        raise ValueError("Missing GMAIL_USER or GMAIL_APP_PASSWORD secret")

    use_brevo = "brevosend.com" in smtp_user.lower()
    sender_email = owner_email if use_brevo else smtp_user
    recipient_domain = to_email.split("@")[-1].lower() if "@" in to_email else "unknown"

    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = subject
    msg["From"] = f"Priyanshu <{sender_email}>"
    msg["To"] = to_email

    last_exc: Exception = RuntimeError("SMTP send failed")
    for attempt in range(max_retries + 1):
        try:
            if use_brevo:
                with smtplib.SMTP("smtp-relay.brevo.com", 587, timeout=30) as server:
                    server.starttls()
                    server.login(smtp_user, smtp_password)
                    server.sendmail(sender_email, [to_email], msg.as_string())
            else:
                with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as server:
                    server.login(smtp_user, smtp_password)
                    server.sendmail(sender_email, [to_email], msg.as_string())
            return
        except Exception as exc:
            last_exc = exc
            if attempt >= max_retries or not _is_transient_smtp_error(exc):
                raise
            delay = base_delay * (2 ** attempt)
            safe_err = _sanitize_error(exc, smtp_password)
            print(
                f"[SMTP Retry {attempt + 1}/{max_retries}] Transient error for domain {recipient_domain}: "
                f"{safe_err}. Backing off {delay:.1f}s..."
            )
            sleep_fn(delay)

    raise last_exc


def send_telegram_alert(message: str) -> bool:
    """Sends an operational alert via Telegram Bot API using secrets from os.environ."""
    bot_token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not bot_token or not chat_id:
        return False

    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    try:
        resp = requests.post(
            url,
            json={"chat_id": chat_id, "text": message[:4000]},
            timeout=15,
        )
        resp.raise_for_status()
        return True
    except Exception as e:
        print(f"[ALERT] Telegram notification failed: {_sanitize_error(e, bot_token)}")
        return False


def notify_owner(subject: str, message: str) -> None:
    print(f"[ALERT] {subject}: {message}")
    send_telegram_alert(f"{subject}\n\n{message}")
    smtp_user = os.environ.get("GMAIL_USER", GMAIL_USER).strip() or GMAIL_USER
    smtp_password = os.environ.get("GMAIL_APP_PASSWORD", GMAIL_APP_PASSWORD).strip() or GMAIL_APP_PASSWORD
    owner_email = os.environ.get("OWNER_NOTIFY_EMAIL", OWNER_NOTIFY_EMAIL).strip() or OWNER_NOTIFY_EMAIL
    if smtp_user and smtp_password and owner_email:
        try:
            send_email_smtp(owner_email, subject, message)
        except Exception as e:
            print(f"[ALERT] Owner email notification failed: {_sanitize_error(e, smtp_password)}")


def generate_dashboard(crm: CRMEngine, run_summary: Optional[Dict[str, Any]] = None) -> str:
    """Generates DASHBOARD.md with executive KPIs, API usage, and recent prospects."""
    return crm.export_dashboard(run_summary=run_summary)


def export_csv_views(crm: CRMEngine) -> None:
    """Exports clean CSV views from SQLite so GitHub UI stays easy to inspect."""
    conn = crm._connect()
    try:
        companies = [dict(r) for r in conn.execute("SELECT * FROM companies ORDER BY quality_score DESC").fetchall()]
        outreach = [dict(r) for r in conn.execute("SELECT * FROM outreach_history ORDER BY id DESC").fetchall()]
    finally:
        conn.close()

    if companies:
        with open(HUNTED_CSV, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(
                f,
                fieldnames=[
                    "Firm_Name", "Domain", "Country", "Timezone", "Quality_Score",
                    "Primary_Channel", "Channel_Value", "Contact_Person", "Status", "Next_Eligible_UTC",
                ],
            )
            writer.writeheader()
            for c in companies:
                writer.writerow(
                    {
                        "Firm_Name": c["firm_name"],
                        "Domain": c["domain"],
                        "Country": c["country_code"],
                        "Timezone": c["timezone"],
                        "Quality_Score": c["quality_score"],
                        "Primary_Channel": c["primary_channel"],
                        "Channel_Value": c["channel_value"],
                        "Contact_Person": c["contact_person"],
                        "Status": c["status"],
                        "Next_Eligible_UTC": c["next_eligible_utc"],
                    }
                )

        # Human-review queue for non-email channels (Contact Form, LinkedIn, Phone)
        non_email = [
            c for c in companies if c["primary_channel"] in ("contact_form", "linkedin", "phone", "other_public")
        ]
        if non_email:
            with open(MULTICHANNEL_QUEUE_CSV, "w", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(
                    f,
                    fieldnames=[
                        "Firm_Name", "Domain", "Country", "Channel", "Target_URL_Or_Phone",
                        "Contact_Person", "Suitability_Rationale", "Prepared_Message", "Alt_Script", "Status",
                    ],
                )
                writer.writeheader()
                for c in non_email:
                    writer.writerow(
                        {
                            "Firm_Name": c["firm_name"],
                            "Domain": c["domain"],
                            "Country": c["country_code"],
                            "Channel": c["primary_channel"],
                            "Target_URL_Or_Phone": c["channel_value"],
                            "Contact_Person": c["contact_person"],
                            "Suitability_Rationale": c["suitability_explanation"],
                            "Prepared_Message": c["personalized_message"],
                            "Alt_Script": c["alt_channel_script"],
                            "Status": c["status"],
                        }
                    )

    if outreach:
        with open(SENT_CSV, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(
                f,
                fieldnames=["Sent_At_UTC", "Company_UID", "Step", "Channel", "Subject", "Delivery_Status"],
            )
            writer.writeheader()
            for o in outreach:
                writer.writerow(
                    {
                        "Sent_At_UTC": o["sent_at_utc"],
                        "Company_UID": o["company_uid"],
                        "Step": o["step_number"],
                        "Channel": o["channel"],
                        "Subject": o["subject"],
                        "Delivery_Status": o["delivery_status"],
                    }
                )


def process_due_followups(crm: CRMEngine) -> int:
    """Executes same-channel Day-4 follow-ups when due and within local business hours."""
    now_utc = datetime.now(timezone.utc)
    now_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    conn = crm._connect()
    try:
        due = [
            dict(r)
            for r in conn.execute(
                """
                SELECT fs.id AS fu_id, fs.company_uid, fs.step_number, fs.channel,
                       c.firm_name, c.country_code, c.timezone, c.channel_value,
                       c.personalized_subject, c.followup_message, c.alt_channel_script, c.status
                FROM followup_schedule fs
                JOIN companies c ON fs.company_uid = c.company_uid
                WHERE fs.status = 'PENDING' AND fs.scheduled_for_utc <= ?;
                """,
                (now_iso,),
            ).fetchall()
        ]
    finally:
        conn.close()

    sent_followups = 0
    for item in due:
        uid = item["company_uid"]
        if crm.is_opted_out(uid) or item["status"] in ("REPLIED", "OPTED_OUT", "CONFIRMED_CLIENT", "INVALID_EMAIL"):
            continue

        window = evaluate_outreach_window(item["country_code"], item["timezone"], now_utc=now_utc)
        if not window["eligible_now"]:
            continue

        channel = item["channel"]
        if channel == "email" and item["followup_message"]:
            subj = f"Re: {item['personalized_subject']}"
            body = item["followup_message"]
            if not is_clean_message(subj, body, min_words=20):
                continue

            is_valid_email, reason = validate_email_deliverability(item["channel_value"])
            if not is_valid_email:
                print(f"[Bounce Protection] Skipping follow-up for {uid}: {reason}")
                crm.mark_followup_status(item["fu_id"], "CANCELLED_INVALID_EMAIL")
                crm.update_company_status(uid, "INVALID_EMAIL")
                continue

            try:
                send_email_smtp(item["channel_value"], subj, body)
                crm.record_api_usage("smtp_email", calls=1, errors=0)
                crm.record_outreach_attempt(
                    company_uid=uid,
                    local_date=window["local_date"],
                    step_number=item["step_number"],
                    channel="email",
                    subject=subj,
                    message_body=body,
                    delivery_status="SENT_FOLLOWUP_EMAIL",
                )
                crm.mark_followup_status(item["fu_id"], "SENT")
                sent_followups += 1
                time.sleep(random.randint(45, 70))
            except Exception as e:
                crm.record_api_usage("smtp_email", calls=1, errors=1)
                print(f"[Follow-up] Failed for {uid}: {_sanitize_error(e)}")
        else:
            # Non-email follow-ups are queued for human execution (never unauthorized automation)
            crm.mark_followup_status(item["fu_id"], "QUEUED_HUMAN_ACTION")

    return sent_followups


def main() -> None:
    crm = CRMEngine()
    imported_legacy = crm.import_legacy_csv_domains()
    if imported_legacy:
        print(f"[Legacy Sync] Imported/updated {imported_legacy} historical domain(s) from CSV.")

    # 1. Always monitor replies, opt-outs & existing client support threads first
    inbox_stats = monitor_inbox(crm)
    print(f"[Reply Monitor] {inbox_stats}")

    # 2. Check global client thresholds (40-client auto-pause & 50-client hard stop)
    threshold_event = crm.evaluate_client_thresholds()
    if threshold_event == "TARGET REACHED":
        notify_owner(
            "TARGET REACHED: 50 Confirmed Clients",
            "TARGET REACHED. New client acquisition and pending outreach are permanently stopped until explicit authorization.",
        )
    elif threshold_event == "PAUSED_AT_40":
        notify_owner(
            "AUTOMATIC PAUSE: 40 Confirmed Clients Reached",
            "Acquisition paused at 40 confirmed clients. All CRM records preserved. Waiting for manual instruction.",
        )

    allowed, status_reason = crm.can_acquire_new_prospects()
    if not allowed:
        print(f"[Acquisition Halted] {status_reason}")
        export_csv_views(crm)
        generate_dashboard(
            crm,
            {
                "Status": "HALTED",
                "Reason": status_reason,
                "Inbox Checked": inbox_stats.get("checked", 0),
                "Opt-Outs Detected": inbox_stats.get("opt_outs", 0),
            },
        )
        return

    # 3. Process due follow-ups for already-contacted prospects
    followups_sent = process_due_followups(crm)
    print(f"[Follow-ups] Sent {followups_sent} due follow-up(s).")

    # 4. Load regulatory intelligence leads context & active target markets
    target_markets = get_target_markets()
    print(f"[Markets] Target markets: {', '.join(target_markets)}")

    leads_context = ""
    if os.path.exists(LEADS_FILE):
        leads_df = pd.read_csv(LEADS_FILE)
        if not leads_df.empty:
            rows = leads_df.head(8).to_dict(orient="records")
            leads_context = "\n".join(
                [
                    " | ".join([str(v).strip() for v in r.values() if str(v).strip() and str(v).lower() != "nan"][:4])
                    for r in rows
                ]
            )

    if not leads_context:
        if any(m in target_markets for m in ("KW", "OM")):
            leads_context = "Active GCC/Texas industrial, EHS, and regulatory compliance expansion intelligence."
        else:
            print(f"{LEADS_FILE} not found or empty.")
            export_csv_views(crm)
            generate_dashboard(
                crm,
                {
                    "Status": "SKIPPED_NO_LEADS",
                    "Target Markets": ", ".join(target_markets),
                    "Follow-ups Sent": followups_sent,
                    "Inbox Checked": inbox_stats.get("checked", 0),
                },
            )
            return

    state = crm.get_state()
    effective_daily_limit = min(int(state["daily_limit"]), HARD_MAX_DAILY_LIMIT)

    # 5. Discover new high-quality prospects if qualified backlog is low
    conn = crm._connect()
    try:
        known_domains = {r["domain"] for r in conn.execute("SELECT domain FROM companies").fetchall()}
        placeholders = ",".join("?" for _ in target_markets)
        queued_count = conn.execute(
            f"SELECT COUNT(*) FROM companies WHERE status IN ('QUALIFIED', 'SCHEDULED') AND country_code IN ({placeholders})",
            tuple(target_markets),
        ).fetchone()[0]
    finally:
        conn.close()

    discovered_count = 0
    if queued_count < effective_daily_limit:
        new_prospects = discover_qualified_prospects(
            known_domains=known_domains,
            leads_context=leads_context,
            target_pool_size=effective_daily_limit + 4,
            target_markets=target_markets,
        )
        crm.record_api_usage("prospect_discovery", calls=1, errors=0)
        for p in new_prospects:
            if crm.upsert_qualified_company(p):
                discovered_count += 1

    # 6. Execute today's multi-channel outreach strictly within local business hours & daily limit
    conn = crm._connect()
    try:
        placeholders = ",".join("?" for _ in target_markets)
        candidates = [
            dict(r)
            for r in conn.execute(
                f"""
                SELECT * FROM companies
                WHERE status IN ('QUALIFIED', 'SCHEDULED')
                  AND country_code IN ({placeholders})
                ORDER BY quality_score DESC, created_at ASC;
                """,
                tuple(target_markets),
            ).fetchall()
        ]
    finally:
        conn.close()

    now_utc = datetime.now(timezone.utc)
    engaged_today = 0

    for comp in candidates:
        uid = comp["company_uid"]
        if crm.is_opted_out(uid) or crm.is_confirmed_client(uid):
            continue

        window = evaluate_outreach_window(comp["country_code"], comp["timezone"], now_utc=now_utc)
        local_date = window["local_date"]

        # Enforce unique-company daily limit across ALL channels combined
        if crm.get_daily_company_count(local_date) >= effective_daily_limit:
            print(f"[Daily Limit] Reached {effective_daily_limit} unique companies for local date {local_date}.")
            break

        if not window["eligible_now"]:
            crm.update_company_status(uid, "SCHEDULED", next_eligible_utc=str(window["next_eligible_utc"]))
            print(f"[Postponed] {comp['firm_name']} ({comp['country_code']}) -> {window['reason']}")
            continue

        channel = comp["primary_channel"]
        fu_day4_utc = next_business_days_utc(comp["country_code"], comp["timezone"], 4, now_utc)

        if channel == "email":
            subj = comp["personalized_subject"]
            body = comp["personalized_message"]
            if not is_clean_message(subj, body):
                continue

            is_valid_email, reason = validate_email_deliverability(comp["channel_value"])
            if not is_valid_email:
                print(f"[Bounce Protection] Skipping {comp['firm_name']} ({uid}): {reason}")
                crm.update_company_status(uid, "INVALID_EMAIL")
                continue

            try:
                send_email_smtp(comp["channel_value"], subj, body)
                crm.record_api_usage("smtp_email", calls=1, errors=0)
                ok, _ = crm.record_outreach_attempt(
                    company_uid=uid,
                    local_date=local_date,
                    step_number=1,
                    channel="email",
                    subject=subj,
                    message_body=body,
                    delivery_status=f"SENT_EMAIL_TO_{comp['channel_value']}",
                    followup_schedules=[(2, "email", fu_day4_utc)],
                )
                if ok:
                    engaged_today += 1
                    print(f"[{engaged_today}/{effective_daily_limit}] Email sent to {comp['firm_name']} ({uid})")
                    time.sleep(random.randint(50, 80))
            except Exception as e:
                crm.record_api_usage("smtp_email", calls=1, errors=1)
                print(f"[Email Failed] {comp['firm_name']} ({uid}): {_sanitize_error(e)}")
        else:
            # Compliant multi-channel handling: never automate unauthorized LinkedIn/form/phone blasts;
            # count toward the unified daily prospect cap and queue for human execution.
            ok, _ = crm.record_outreach_attempt(
                company_uid=uid,
                local_date=local_date,
                step_number=1,
                channel=channel,
                subject=comp["personalized_subject"],
                message_body=comp["personalized_message"],
                delivery_status=f"QUEUED_HUMAN_{channel.upper()}",
                followup_schedules=[(2, channel, fu_day4_utc)],
            )
            if ok:
                engaged_today += 1
                print(f"[{engaged_today}/{effective_daily_limit}] Queued {channel} outreach for {comp['firm_name']}")

    export_csv_views(crm)
    generate_dashboard(
        crm,
        {
            "Status": "COMPLETED",
            "Target Markets": ", ".join(target_markets),
            "New Prospects Added": discovered_count,
            "Engaged This Run": engaged_today,
            "Follow-ups Sent": followups_sent,
            "Inbox Checked": inbox_stats.get("checked", 0),
        },
    )
    print(f"[Run Complete] Unique companies engaged this run: {engaged_today}")

    if (
        discovered_count > 0
        or engaged_today > 0
        or followups_sent > 0
        or inbox_stats.get("opt_outs", 0) > 0
        or inbox_stats.get("prospect_replies", 0) > 0
    ):
        summary_msg = (
            f"Acquisition Run Update ({', '.join(target_markets)})\n"
            f"? New Prospects Added: {discovered_count}\n"
            f"? Engaged This Run: {engaged_today}/{effective_daily_limit}\n"
            f"? Follow-ups Sent: {followups_sent}\n"
            f"? Replies: {inbox_stats.get('prospect_replies', 0)} | Opt-outs: {inbox_stats.get('opt_outs', 0)}\n"
            f"? Confirmed Clients: {crm.get_confirmed_count()}/50"
        )
        sent_tg = send_telegram_alert(summary_msg)
        print(f"[Telegram] Summary alert sent: {sent_tg}")


if __name__ == "__main__":
    main()
