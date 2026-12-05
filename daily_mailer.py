import os
import re
import csv
import json
import time
import random
import smtplib
import pandas as pd
from datetime import datetime
from email.mime.text import MIMEText
import google.generativeai as genai

# Direct connection with client_hunter.py
import client_hunter

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GMAIL_USER = os.environ.get("GMAIL_USER", "").strip()
GMAIL_APP_PASSWORD = os.environ.get("GMAIL_APP_PASSWORD", "").strip()

if not all([GEMINI_API_KEY, GMAIL_USER, GMAIL_APP_PASSWORD]):
    raise ValueError("Missing secrets: GEMINI_API_KEY, GMAIL_USER, or GMAIL_APP_PASSWORD")

genai.configure(api_key=GEMINI_API_KEY)

HUNTED_FILE = "hunted_clients.csv"
SENT_FILE = "sent_clients.csv"
LEADS_FILE = "texas_epa_leads.csv"
MAX_EMAILS_PER_DAY = 6


def log_sent_history(firm_name, domain, email, subject):
    file_exists = os.path.exists(SENT_FILE)
    with open(SENT_FILE, "a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=["Date", "Firm_Name", "Domain", "Email", "Subject"])
        if not file_exists:
            writer.writeheader()
        writer.writerow({
            "Date": datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC"),
            "Firm_Name": firm_name,
            "Domain": domain,
            "Email": email,
            "Subject": subject
        })


def is_clean_email(subject, body):
    """Firewall: Kisi bhi AI rough-work, markdown ya broken text ko bhejne se rokega."""
    if not subject or not body:
        return False

    forbidden = [
        "draft 1", "draft 2", "word count", "final polish", "selection 1",
        "subject:", "body:", "reviewing", "self-correction", "checklist",
        "double-checking", "thinking", "[", "]", "<", ">", "*"
    ]
    combined = (subject + " " + body).lower()
    if any(bad in combined for bad in forbidden):
        return False

    words = body.split()
    if len(words) < 25 or len(words) > 85:
        return False

    if "priyanshu" not in body.lower():
        return False

    return True


def write_attractive_email(firm_name, specialty, recipient_email, leads_context):
    prefix = recipient_email.split("@")[0].lower()
    is_personal = prefix not in ("info", "contact", "office", "support", "hello", "inquiries", "houstonsupport")
    greeting = f"Hi {prefix.capitalize()}," if is_personal else "Hi Team,"

    prompt = f"""
Write a short, peer-to-peer B2B cold email from Priyanshu to a boutique Texas environmental consulting firm.

Target Firm: {firm_name}
Firm Focus: {specialty}
Greeting: {greeting}

This week's real Texas EPA enforcement targets:
{leads_context}

Rules:
1. Pick 2 real Texas facilities/companies from the list above and name them clearly.
2. Mention {firm_name} naturally in the first sentence.
3. No links, no URLs, no markdown asterisks, no buzzwords.
4. Keep the email body between 45 and 70 words (3 short paragraphs).
5. End with: "Mind if I send over this week's full list of 15+ TX enforcement targets with contacts?"
6. Sign off exactly as:
Best,
Priyanshu

Return ONLY valid JSON with two keys: "subject" and "body".
"""
    try:
        model = genai.GenerativeModel(
            "gemini-2.5-flash",
            generation_config={
                "response_mime_type": "application/json",
                "temperature": 0.3
            }
        )
        response = model.generate_content(prompt)

        # Strip out any internal Gemini thinking parts
        clean_parts = []
        for candidate in response.candidates:
            for part in candidate.content.parts:
                if getattr(part, "thought", False):
                    continue
                if getattr(part, "text", None):
                    clean_parts.append(part.text)

        raw_text = "".join(clean_parts).strip()
        json_match = re.search(r"\{.*\}", raw_text, re.DOTALL)
        if not json_match:
            return "", ""

        data = json.loads(json_match.group(0))
        subject = str(data.get("subject", "")).strip()
        body = str(data.get("body", "")).strip()

        if is_clean_email(subject, body):
            return subject, body
        else:
            print(f"Firewall blocked imperfect draft for {firm_name}.")
            return "", ""
    except Exception as e:
        print(f"Generation error for {firm_name}: {e}")
        return "", ""


def send_email(to_email, subject, body):
    if "brevosend.com" in GMAIL_USER.lower():
        sender_email = "kesharimrpriyanshu@gmail.com"
        msg = MIMEText(body, "plain", "utf-8")
        msg["Subject"] = subject
        msg["From"] = f"Priyanshu <{sender_email}>"
        msg["To"] = to_email

        with smtplib.SMTP("smtp-relay.brevo.com", 587) as server:
            server.starttls()
            server.login(GMAIL_USER, GMAIL_APP_PASSWORD)
            server.sendmail(sender_email, [to_email], msg.as_string())
    else:
        msg = MIMEText(body, "plain", "utf-8")
        msg["Subject"] = subject
        msg["From"] = f"Priyanshu <{GMAIL_USER}>"
        msg["To"] = to_email

        with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
            server.login(GMAIL_USER, GMAIL_APP_PASSWORD)
            server.sendmail(GMAIL_USER, [to_email], msg.as_string())


def main():
    if not os.path.exists(LEADS_FILE):
        print("texas_epa_leads.csv not found.")
        return

    leads_df = pd.read_csv(LEADS_FILE)
    if leads_df.empty:
        print("texas_epa_leads.csv is empty.")
        return

    rows = leads_df.head(8).to_dict(orient="records")
    leads_context = "\n".join([
        " | ".join([str(v).strip() for v in r.values() if str(v).strip() and str(v).lower() != "nan"][:4])
        for r in rows
    ])

    pending_count = 0
    if os.path.exists(HUNTED_FILE):
        df_check = pd.read_csv(HUNTED_FILE)
        pending_count = len(df_check[df_check["Status"] == "Pending"])

    if pending_count < MAX_EMAILS_PER_DAY:
        print(f"Pending clients ({pending_count}) < {MAX_EMAILS_PER_DAY}. Running client_hunter.py...")
        client_hunter.hunt_new_clients(target_new=8)

    if not os.path.exists(HUNTED_FILE):
        print("No hunted_clients.csv found.")
        return

    hunted_df = pd.read_csv(HUNTED_FILE)
    sent_today = 0

    for idx, row in hunted_df.iterrows():
        if sent_today >= MAX_EMAILS_PER_DAY:
            break
        if str(row.get("Status", "")).strip() != "Pending":
            continue

        firm_name = str(row["Firm_Name"])
        domain = str(row["Domain"])
        email = str(row["Email"])
        specialty = str(row.get("Specialty", ""))

        subject, body = write_attractive_email(firm_name, specialty, email, leads_context)
        if not subject or not body:
            continue

        try:
            send_email(email, subject, body)
            hunted_df.at[idx, "Status"] = f"Sent ({datetime.utcnow().strftime('%Y-%m-%d')})"
            hunted_df.to_csv(HUNTED_FILE, index=False)
            log_sent_history(firm_name, domain, email, subject)
            sent_today += 1
            print(f"[{sent_today}/{MAX_EMAILS_PER_DAY}] Clean email sent to {firm_name} ({email})")
            time.sleep(random.randint(50, 80))
        except Exception as e:
            print(f"Failed sending to {email}: {e}")

    print(f"Daily mailer finished. Total clean emails sent today: {sent_today}")


if __name__ == "__main__":
    main()
