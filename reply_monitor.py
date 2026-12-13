import os
import re
import imaplib
import email
from email.header import decode_header
from typing import Dict, Any, Optional
from bs4 import BeautifulSoup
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

_OPT_OUT_PATTERN = re.compile(
    r"(?:" + "|".join(rf"\b{re.escape(p)}\b" for p in OPT_OUT_PHRASES) + r")",
    re.IGNORECASE,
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


def _extract_body_text(msg: email.message.Message) -> str:
    plain_parts = []
    html_parts = []
    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            disp = str(part.get("Content-Disposition", "")).lower()
            if "attachment" in disp:
                continue
            payload = part.get_payload(decode=True)
            if not payload:
                continue
            charset = part.get_content_charset() or "utf-8"
            decoded = payload.decode(charset, errors="replace")
            if ctype == "text/plain":
                plain_parts.append(decoded)
            elif ctype == "text/html":
                html_parts.append(decoded)
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            charset = msg.get_content_charset() or "utf-8"
            decoded = payload.decode(charset, errors="replace")
            if msg.get_content_type() == "text/html":
                html_parts.append(decoded)
            else:
                plain_parts.append(decoded)

    if plain_parts:
        return "\n".join(plain_parts)
    if html_parts:
        soup = BeautifulSoup("\n".join(html_parts), "html.parser")
        return soup.get_text(" ")
    return ""


def is_opt_out_message(subject: str, snippet: str) -> bool:
    combined = f"{subject} {snippet}"
    return bool(_OPT_OUT_PATTERN.search(combined))


def process_inbox_message(
    crm: CRMEngine,
    msg: email.message.Message,
    domain_map: Dict[str, Any],
) -> Optional[str]:
    """
    Classifies and records a single email message for an active prospect or confirmed client.
    Returns classification ('OPT_OUT', 'EXISTING_CLIENT_SUPPORT', 'PROSPECT_REPLY') or None if ignored.
    """
    sender_raw = _decode_str(msg.get("From", ""))
    m_email = re.search(r"[\w.+-]+@[\w-]+\.[\w.-]+", sender_raw)
    if not m_email:
        return None

    sender_email = m_email.group(0).lower()
    sender_domain = crm.canonical_uid(sender_email.split("@")[-1])
    is_existing = 1 if crm.is_confirmed_client(sender_domain) else 0

    if sender_domain not in domain_map and not is_existing:
        return None

    subject = _decode_str(msg.get("Subject", ""))
    body_text = _extract_body_text(msg)
    snippet = " ".join(body_text.split())[:300]

    if is_opt_out_message(subject, snippet):
        crm.record_opt_out(sender_email, reason=f"Inbox opt-out: {snippet[:120]}")
        classification = "OPT_OUT"
    elif is_existing:
        classification = "EXISTING_CLIENT_SUPPORT"
    else:
        classification = "PROSPECT_REPLY"

    now = crm._now_utc()
    db = crm._connect()
    try:
        already = db.execute(
            """
            SELECT 1 FROM replies
            WHERE company_uid = ? AND sender_email = ? AND subject = ? AND snippet = ?
            LIMIT 1;
            """,
            (sender_domain, sender_email, subject, snippet),
        ).fetchone()
        if already:
            return None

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
                """
                UPDATE companies
                SET status = 'REPLIED',
                    reply_status = 'REPLIED',
                    sales_status = CASE WHEN sales_status IN ('PROSPECT', 'CONTACTED') THEN 'ENGAGED' ELSE sales_status END,
                    updated_at = ?
                WHERE company_uid = ?;
                """,
                (now, sender_domain),
            )
            db.execute(
                "UPDATE followup_schedule SET status = 'CANCELLED_REPLIED' WHERE company_uid = ? AND status = 'PENDING';",
                (sender_domain,),
            )
        if db.in_transaction:
            db.execute("COMMIT;")
    except Exception:
        if db.in_transaction:
            db.execute("ROLLBACK;")
        raise
    finally:
        db.close()

    return classification


def monitor_inbox(crm: CRMEngine) -> dict:
    """
    Monitors inbox replies and opt-outs.
    Continues running for existing paying clients even when new acquisition is paused/stopped.
    """
    summary = {"checked": 0, "opt_outs": 0, "prospect_replies": 0, "existing_client_support": 0}
    imap_host = os.environ.get("IMAP_HOST", IMAP_HOST).strip() or IMAP_HOST
    imap_user = os.environ.get("IMAP_USER", IMAP_USER).strip() or IMAP_USER
    imap_password = os.environ.get("IMAP_APP_PASSWORD", IMAP_PASSWORD).strip() or IMAP_PASSWORD

    if not imap_user or not imap_password:
        return summary

    conn = crm._connect()
    try:
        known_rows = conn.execute("SELECT company_uid, domain, channel_value, status FROM companies").fetchall()
    finally:
        conn.close()

    domain_map = {r["domain"].lower(): dict(r) for r in known_rows}
    if not domain_map and crm.get_confirmed_count() == 0:
        return summary

    try:
        mail = imaplib.IMAP4_SSL(imap_host)
        mail.login(imap_user, imap_password)
        mail.select("INBOX")
        status, messages = mail.search(None, "UNSEEN")
        if status != "OK":
            mail.logout()
            return summary

        raw_ids = messages[0] or b""
        for msg_id in raw_ids.split()[-40:]:
            _, msg_data = mail.fetch(msg_id, "(BODY.PEEK[])")
            if not msg_data or not isinstance(msg_data[0], tuple):
                continue
            raw_email = msg_data[0][1]
            msg = email.message_from_bytes(raw_email)

            classification = process_inbox_message(crm, msg, domain_map)
            if classification is None:
                continue

            summary["checked"] += 1
            if classification == "OPT_OUT":
                summary["opt_outs"] += 1
            elif classification == "EXISTING_CLIENT_SUPPORT":
                summary["existing_client_support"] += 1
            elif classification == "PROSPECT_REPLY":
                summary["prospect_replies"] += 1

        mail.logout()
        if summary["checked"] > 0:
            crm.export_backup()
    except Exception as e:
        print(f"[Reply Monitor] IMAP check skipped/error: {e}")

    return summary
