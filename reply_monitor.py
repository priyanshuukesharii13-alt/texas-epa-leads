import os
import re
import imaplib
import email
from email.header import decode_header
from crm_engine import CRMEngine

IMAP_HOST = os.environ.get("IMAP_HOST", "imap.gmail.com")
IMAP_USER = os.environ.get("IMAP_USER", "kesharimrpriyanshu@gmail.com").strip()
IMAP_PASSWORD = os.environ.get("IMAP_APP_PASSWORD", "").strip()

OPT_OUT_PHRASES = (
    "unsubscribe",
    "stop",
    "remove me",
    "opt out",
    "opt-out",
    "take me off",
    "do not contact",
    "don't email",
    "not interested",
)


def _decode_str(val: str) -> str:
    if not val:
        return ""
    parts = decode_header(val)
    decoded = []
    for text, enc in parts:
        if isinstance(text, bytes):
            decoded.append(text.decode(enc or "utf-8", errors="replace"))
        else:
            decoded.append(str(text))
    return "".join(decoded)


def monitor_inbox(crm: CRMEngine) -> dict:
    """
    Monitors inbox replies and opt-outs.
    Continues running for existing paying clients even when new acquisition is paused/stopped.
    """
    summary = {"checked": 0, "opt_outs": 0, "prospect_replies": 0, "existing_client_support": 0}
    if not IMAP_USER or not IMAP_PASSWORD:
        return summary

    conn = crm._connect()
    try:
        known_rows = conn.execute("SELECT company_uid, domain, channel_value, status FROM companies").fetchall()
    finally:
        conn.close()

    domain_map = {r["domain"].lower(): dict(r) for r in known_rows}
    if not domain_map:
        return summary

    try:
        mail = imaplib.IMAP4_SSL(IMAP_HOST)
        mail.login(IMAP_USER, IMAP_PASSWORD)
        mail.select("INBOX")
        status, messages = mail.search(None, "UNSEEN")
        if status != "OK":
            mail.logout()
            return summary

        for msg_id in messages[0].split()[-40:]:
            _, msg_data = mail.fetch(msg_id, "(BODY.PEEK[])")
            raw_email = msg_data[0][1]
            msg = email.message_from_bytes(raw_email)

            sender_raw = _decode_str(msg.get("From", ""))
            m_email = re.search(r"[\w.+-]+@[\w-]+\.[\w.-]+", sender_raw)
            if not m_email:
                continue
            sender_email = m_email.group(0).lower()
            sender_domain = crm.canonical_uid(sender_email.split("@")[-1])

            if sender_domain not in domain_map and not crm.is_confirmed_client(sender_domain):
                continue

            summary["checked"] += 1
            subject = _decode_str(msg.get("Subject", ""))
            body_text = ""
            if msg.is_multipart():
                for part in msg.walk():
                    if part.get_content_type() == "text/plain":
                        payload = part.get_payload(decode=True)
                        if payload:
                            body_text = payload.decode("utf-8", errors="replace")
                            break
            else:
                payload = msg.get_payload(decode=True)
                if payload:
                    body_text = payload.decode("utf-8", errors="replace")

            snippet = " ".join(body_text.split())[:300]
            combined_low = f"{subject} {snippet}".lower()
            is_existing = 1 if crm.is_confirmed_client(sender_domain) else 0

            if any(phrase in combined_low for phrase in OPT_OUT_PHRASES):
                crm.record_opt_out(sender_email, reason=f"Inbox opt-out: {snippet[:120]}")
                classification = "OPT_OUT"
                summary["opt_outs"] += 1
            elif is_existing:
                classification = "EXISTING_CLIENT_SUPPORT"
                summary["existing_client_support"] += 1
            else:
                classification = "PROSPECT_REPLY"
                summary["prospect_replies"] += 1

            now = crm._now_utc()
            db = crm._connect()
            try:
                db.execute("BEGIN IMMEDIATE;")
                db.execute(
                    """
                    INSERT INTO replies
                    (company_uid, sender_email, subject, snippet, classification, is_existing_client, received_at_utc)
                    VALUES (?, ?, ?, ?, ?, ?, ?);
                    """,
                    (sender_domain, sender_email, subject, snippet, classification, is_existing, now),
                )
                if classification == "PROSPECT_REPLY":
                    db.execute(
                        "UPDATE companies SET status = 'REPLIED', updated_at = ? WHERE company_uid = ?;",
                        (now, sender_domain),
                    )
                    db.execute(
                        "UPDATE followup_schedule SET status = 'CANCELLED_REPLIED' WHERE company_uid = ? AND status = 'PENDING';",
                        (sender_domain,),
                    )
                db.execute("COMMIT;")
            except Exception:
                db.execute("ROLLBACK;")
                raise
            finally:
                db.close()

        mail.logout()
        crm.export_backup()
    except Exception as e:
        print(f"[Reply Monitor] IMAP check skipped/error: {e}")

    return summary
