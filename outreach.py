import os
import re
import csv
import time
import random
import smtplib
import pandas as pd
import requests
from bs4 import BeautifulSoup
from urllib.parse import urlparse
from datetime import datetime
from email.mime.text import MIMEText
from ddgs import DDGS
import google.generativeai as genai

# Setup Gemini
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
GMAIL_USER = os.environ.get("GMAIL_USER")
GMAIL_APP_PASSWORD = os.environ.get("GMAIL_APP_PASSWORD")
SHEET_URL = os.environ.get("GOOGLE_SHEET_URL", "")

if not all([GEMINI_API_KEY, GMAIL_USER, GMAIL_APP_PASSWORD]):
    raise ValueError("Missing required secrets: GEMINI_API_KEY, GMAIL_USER, or GMAIL_APP_PASSWORD")

genai.configure(api_key=GEMINI_API_KEY)
model = genai.GenerativeModel("gemini-2.5-flash")

SENT_LOG_FILE = "sent_clients.csv"
LEADS_FILE = "texas_epa_leads.csv"
MAX_EMAILS_PER_RUN = 5  # Safe limit taaki Gmail spam na maane

SEARCH_QUERIES = [
    '"environmental consulting" Houston TX contact email',
    '"EHS consulting" Dallas TX contact',
    '"TCEQ" "EPA" environmental consulting Austin TX',
    '"environmental compliance" San Antonio TX contact',
    '"air permitting" environmental consultant Texas',
    '"stormwater" SWPPP environmental consulting Texas'
]

BLACKLIST_DOMAINS = {
    "aecom.com", "jacobs.com", "terracon.com", "swca.com", "trccompanies.com",
    "anteagroup.com", "erm.com", "arcadis.com", "stantec.com", "wsp.com",
    "tetratech.com", "hdrinc.com", "burnsmcd.com", "bv.com", "woodplc.com",
    "linkedin.com", "yelp.com", "yellowpages.com", "bbb.org", "zoominfo.com",
    "dnb.com", "mapquest.com", "expertise.com", "clutch.co", "glassdoor.com",
    "indeed.com", "facebook.com", "instagram.com", "twitter.com", "x.com",
    "wikipedia.org", "google.com", "gov", "edu"
}

JUNK_EMAIL_PREFIXES = (
    "noreply", "no-reply", "jobs", "careers", "hr", "accommodations",
    "privacy", "legal", "billing", "accounts", "webmaster", "admin",
    "support@wix", "sentry", "example"
)


def load_sent_domains():
    sent = set()
    if os.path.exists(SENT_LOG_FILE):
        with open(SENT_LOG_FILE, "r", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            for row in reader:
                sent.add(row.get("domain", "").lower())
    return sent


def log_sent_client(domain, firm_name, email, subject):
    file_exists = os.path.exists(SENT_LOG_FILE)
    with open(SENT_LOG_FILE, "a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=["date", "domain", "firm_name", "email", "subject"])
        if not file_exists:
            writer.writeheader()
        writer.writerow({
            "date": datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC"),
            "domain": domain,
            "firm_name": firm_name,
            "email": email,
            "subject": subject
        })


def get_domain(url):
    netloc = urlparse(url).netloc.lower()
    return netloc.replace("www.", "")


def is_valid_boutique_site(url):
    domain = get_domain(url)
    if not domain or "." not in domain:
        return False
    if domain.endswith(".gov") or domain.endswith(".edu") or domain.endswith(".org"):
        return False
    for blocked in BLACKLIST_DOMAINS:
        if blocked in domain:
            return False
    return True


def scrape_firm_info(base_url):
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
    emails_found = set()
    site_summary = ""

    parsed = urlparse(base_url)
    root_url = f"{parsed.scheme}://{parsed.netloc}"
    pages_to_check = [base_url, f"{root_url}/contact", f"{root_url}/contact-us", f"{root_url}/about"]

    for page_url in pages_to_check:
        try:
            resp = requests.get(page_url, headers=headers, timeout=8)
            if resp.status_code != 200:
                continue
            soup = BeautifulSoup(resp.text, "html.parser")

            if not site_summary:
                title = soup.title.string.strip() if soup.title and soup.title.string else ""
                meta = soup.find("meta", attrs={"name": "description"})
                desc = meta["content"].strip() if meta and meta.get("content") else ""
                site_summary = f"{title} - {desc}"[:300]

            # Extract mailto links and regex emails
            for a in soup.find_all("a", href=True):
                if a["href"].startswith("mailto:"):
                    clean_e = a["href"].replace("mailto:", "").split("?")[0].strip()
                    emails_found.add(clean_e)

            raw_emails = re.findall(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}", soup.get_text(" "))
            for e in raw_emails:
                emails_found.add(e.strip())
        except Exception:
            continue

    # Filter clean email
    domain = get_domain(base_url)
    valid_emails = []
    for e in emails_found:
        e_low = e.lower()
        if any(e_low.endswith(ext) for ext in (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp")):
            continue
        if e_low.startswith(JUNK_EMAIL_PREFIXES):
            continue
        if domain.split(".")[0] in e_low:
            valid_emails.append(e)

    # Prefer personal/partner email over generic info@
    valid_emails.sort(key=lambda x: 1 if x.lower().startswith(("info@", "contact@", "office@")) else 0)
    best_email = valid_emails[0] if valid_emails else None
    return best_email, site_summary


def generate_upgraded_email(firm_name, firm_summary, recipient_email, leads_df):
    sample_leads = leads_df.head(4).to_dict(orient="records")
    leads_context = "\n".join([
        f"- {row.get('Facility_Name', 'TX Industrial Facility')} ({row.get('City', 'TX')}): {row.get('Industry_Risk_Summary', 'Active EPA enforcement')}"
        for row in sample_leads
    ])

    recipient_prefix = recipient_email.split("@")[0].lower()
    is_personal = recipient_prefix not in ("info", "contact", "office", "support", "hello", "inquiries")
    greeting_hint = f"Hi {recipient_prefix.capitalize()}," if is_personal else "Hi Team,"

    prompt = f"""
You are writing a high-converting, peer-to-peer B2B cold email from Priyanshu to a boutique Texas environmental consulting firm.

Target Firm: {firm_name}
Firm Website Info: {firm_summary}
Greeting to use: {greeting_hint}
Live Google Sheet Sample Link: {SHEET_URL}

This week's real Texas EPA formal enforcement targets:
{leads_context}

Rules:
1. Keep the email body under 85 words. Short paragraphs (1-2 sentences max).
2. Sound like a sharp regulatory data researcher, NOT a marketer. Zero buzzwords (no "AI-powered", "synergy", "game-changer", "streamline").
3. Pick the 2 most relevant Texas companies from the list above that match {firm_name}'s specialty and name them specifically.
4. Include the live Google Sheet link naturally so they can inspect the data immediately.
5. End with a low-friction question: ask if they want this fresh TX enforcement feed in their inbox every Monday morning.
6. Sign off simply as:
Best,
Priyanshu

Return ONLY in this exact format:
SUBJECT: <subject line under 55 chars>
BODY:
<email body>
"""
    response = model.generate_content(prompt)
    text = response.text.strip()
    subject_match = re.search(r"SUBJECT:\s*(.+)", text)
    body_match = re.search(r"BODY:\s*(.+)", text, re.DOTALL)

    subject = subject_match.group(1).strip() if subject_match else f"TX EPA active enforcement leads for {firm_name}"
    body = body_match.group(1).strip() if body_match else ""
    return subject, body


def send_gmail(to_email, subject, body):
    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = subject
    msg["From"] = f"Priyanshu <{GMAIL_USER}>"
    msg["To"] = to_email

    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
        server.login(GMAIL_USER, GMAIL_APP_PASSWORD)
        server.sendmail(GMAIL_USER, [to_email], msg.as_string())


def main():
    if not os.path.exists(LEADS_FILE):
        print("texas_epa_leads.csv not found. Skipping outreach.")
        return

    leads_df = pd.read_csv(LEADS_FILE)
    if leads_df.empty:
        print("Leads CSV is empty.")
        return

    sent_domains = load_sent_domains()
    random.shuffle(SEARCH_QUERIES)
    emails_sent = 0

    with DDGS() as ddgs:
        for query in SEARCH_QUERIES:
            if emails_sent >= MAX_EMAILS_PER_RUN:
                break
            print(f"Searching: {query}")
            try:
                results = list(ddgs.text(query, max_results=10))
            except Exception as e:
                print(f"Search error: {e}")
                continue

            for res in results:
                if emails_sent >= MAX_EMAILS_PER_RUN:
                    break
                url = res.get("href", "")
                title = res.get("title", "").split("|")[0].split("-")[0].strip()
                domain = get_domain(url)

                if not is_valid_boutique_site(url) or domain in sent_domains:
                    continue

                email, summary = scrape_firm_info(url)
                if not email:
                    continue

                firm_name = title if len(title) > 3 else domain.split(".")[0].capitalize()
                subject, body = generate_upgraded_email(firm_name, summary, email, leads_df)

                if not body:
                    continue

                try:
                    send_gmail(email, subject, body)
                    log_sent_client(domain, firm_name, email, subject)
                    sent_domains.add(domain)
                    emails_sent += 1
                    print(f"[{emails_sent}/{MAX_EMAILS_PER_RUN}] Sent to {firm_name} ({email})")
                    time.sleep(random.randint(45, 75))  # Natural human delay
                except Exception as e:
                    print(f"Failed sending to {email}: {e}")

    print(f"Outreach run finished. Total emails sent: {emails_sent}")


if __name__ == "__main__":
    main()
