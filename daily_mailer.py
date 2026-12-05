import os
import re
import csv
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


def write_attractive_email(firm_name, specialty, recipient_email, leads_context):
    prefix = recipient_email.split("@")[0].lower()
    is_personal = prefix not in ("info", "contact", "office", "support", "hello", "inquiries", "houstonsupport")
    greeting = f"Hi {prefix.capitalize()}," if is_personal else "Hi Team,"

    prompt = f"""
Write a short, high-reply B2B cold email from Priyanshu to a boutique Texas environmental consulting firm.

Target Firm: {firm_name}
Firm Specialty: {specialty}
Greeting: {greeting}

Real Texas EPA formal enforcement targets from this week's CSV:
{leads_context}

STRICT RULES:
1. Extract 2 REAL company/facility names from the CSV lines above. NEVER use brackets like [Company #1].
2. DO NOT include any URLs, links, or attachments. Keep the full sheet gated until they reply.
3. Under 75 words total. 3 short paragraphs (1-2 sentences each).
4. Sound like a sharp regulatory researcher, NOT a salesperson. Zero buzzwords.
5. End with: "Mind if I send over this week's full list of 15+ TX enforcement targets with contacts?"
6. Sign off ONLY as:
Best,
Priyanshu

Return ONLY in this exact format:
SUBJECT: <curiosity subject under 50 chars>
BODY:
<email body>
"""
    for model_name in ("gemini-2.5-flash", "gemma-4-26b-a4b-it"):
        try:
            model = genai.GenerativeModel(model_name)
            text = model.generate_content(prompt).text.strip()
            subj = re.search(r"SUBJECT:\s*(.+)", text)
            body = re.search(r"BODY:\s*(.+)", text, re.DOTALL)
            if subj and body:
                clean_body = body.group(1).strip()
                if "[" not in clean_body and "]" not in clean_body:
                    return subj.group(1).strip(), clean_body
        except Exception:
            continue

    return f"TX EPA enforcement targets for {firm_name}", ""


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

    rows = leads_df.head(6).to_dict(orient="records")
    leads_context = "\n".join([
        " | ".join([str(v).strip() for v in r.values() if str(v).strip() and str(v).lower() != "nan"][:4])
        for r in rows
    ])

    # Step 1: Check pending clients in hunted_clients.csv; agar kam hain toh client_hunter chalao
    pending_count = 0
    if os.path.exists(HUNTED_FILE):
        df_check = pd.read_csv(HUNTED_FILE)
        pending_count = len(df_check[df_check["Status"] == "Pending"])

    if pending_count < MAX_EMAILS_PER_DAY:
        print(f"Pending clients ({pending_count}) < {MAX_EMAILS_PER_DAY}. Running client_hunter.py...")
        client_hunter.hunt_new_clients(target_new=8)

    if not os.path.exists(HUNTED_FILE):
        print("No hunted_clients.csv found after hunting.")
        return

    hunted_df = pd.read_csv(HUNTED_FILE)
    sent_today = 0

    # Step 2: Pending clients ko mail bhejo aur status Sent update karo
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
        if not body:
            continue

        try:
            send_email(email, subject, body)
            hunted_df.at[idx, "Status"] = f"Sent ({datetime.utcnow().strftime('%Y-%m-%d')})"
            hunted_df.to_csv(HUNTED_FILE, index=False)  # Har mail ke baad turant save
            log_sent_history(firm_name, domain, email, subject)
            sent_today += 1
            print(f"[{sent_today}/{MAX_EMAILS_PER_DAY}] Sent to {firm_name} ({email})")
            time.sleep(random.randint(50, 80))  # Human delay
        except Exception as e:
            print(f"Failed sending to {email}: {e}")

    print(f"Daily mailer finished. Total emails sent today: {sent_today}")


if __name__ == "__main__":
    main()
