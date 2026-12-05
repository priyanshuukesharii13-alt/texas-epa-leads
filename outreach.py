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

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
GMAIL_USER = os.environ.get("GMAIL_USER")
GMAIL_APP_PASSWORD = os.environ.get("GMAIL_APP_PASSWORD")

if not all([GEMINI_API_KEY, GMAIL_USER, GMAIL_APP_PASSWORD]):
    raise ValueError("Missing secrets: GEMINI_API_KEY, GMAIL_USER, or GMAIL_APP_PASSWORD")

genai.configure(api_key=GEMINI_API_KEY)

SENT_LOG_FILE = "sent_clients.csv"
LEADS_FILE = "texas_epa_leads.csv"
MAX_EMAILS_PER_RUN = 5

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
    "wikipedia.org", "google.com"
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
            for row in csv.DictReader(f):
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
    return urlparse(url).netloc.lower().replace("www.", "")


def is_valid_boutique_site(url):
    domain = get_domain(url)
    if not domain or "." not in domain:
        return False
    if domain.endswith((".gov", ".edu", ".org")):
        return False
    return not any(blocked in domain for blocked in BLACKLIST_DOMAINS)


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

            for a in soup.find_all("a", href=True):
                if a["href"].startswith("mailto:"):
                    emails_found.add(a["href"].replace("mailto:", "").split("?")[0].strip())

            raw_emails = re.findall(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}", soup.get_text(" "))
            for e in raw_emails:
                emails_found.add(e.strip())
        except Exception:
            continue

    domain = get_domain(base_url)
    valid_emails = []
    for e in emails_found:
        e_low = e.lower()
        if e_low.endswith((".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp")):
            continue
        if e_low.startswith(JUNK_EMAIL_PREFIXES):
            continue
        if domain.split(".")[0] in e_low:
            valid_emails.append(e)

    valid_emails.sort(key=lambda x: 1 if x.lower().startswith(("info@", "contact@", "office@")) else 0)
    return (valid_emails[0] if valid_emails else None), site_summary


def generate_teaser_email(firm_name, firm_summary, recipient_email, leads_df):
    sample_leads = leads_df.head(5).to_dict(orient="records")
    leads_context = "\n".join([
        f"- {row.get('Facility_Name', 'TX Facility')} ({row.get('City', 'TX')}): {row.get('Industry_Risk_Summary', 'Active EPA enforcement')}"
        for row in sample_leads
    ])

    prefix = recipient_email.split("@")[0].lower()
    is_personal = prefix not in ("info", "contact", "office", "support", "hello", "inquiries", "houstonsupport")
    greeting = f"Hi {prefix.capitalize()}," if is_personal else "Hi Team,"

    prompt = f"""
Write a sharp, high-reply B2B cold email from Priyanshu to a boutique Texas environmental consulting firm.

Target Firm: {firm_name}
Firm Specialty: {firm_summary}
Greeting: {greeting}

This week's real Texas EPA formal enforcement targets:
{leads_context}

STRICT RULES:
1. DO NOT include any links, URLs, or attachments. Keep the data gated until they reply.
2. Under 75 words total. Short 1-2 sentence paragraphs.
3. Sound like a sharp regulatory researcher, not a salesperson. Zero buzzwords.
4. Name 2 specific Texas facilities from the list above that fit {firm_name}'s consulting work and briefly note their active EPA enforcement issue.
5. End by asking: "Mind if I send over this week's full list of 15+ TX enforcement targets with contacts?"
6. Sign off ONLY as:
Best,
Priyanshu

Return ONLY in this exact format:
SUBJECT: <curiosity subject line under 50 chars>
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
                return subj.group(1).strip(), body.group(1).strip()
        except Exception:
            continue

    return f"TX EPA enforcement targets for {firm_name}", ""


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
        print("texas_epa_leads.csv not found.")
        return

    leads_df = pd.read_csv(LEADS_FILE)
    if leads_df.empty:
        return

    sent_domains = load_sent_domains()
    random.shuffle(SEARCH_QUERIES)
    emails_sent = 0

    with DDGS() as ddgs:
        for query in SEARCH_QUERIES:
            if emails_sent >= MAX_EMAILS_PER_RUN:
                break
            try:
                results = list(ddgs.text(query, max_results=10))
            except Exception:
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
                subject, body = generate_teaser_email(firm_name, summary, email, leads_df)
                if not body:
                    continue

                try:
                    send_gmail(email, subject, body)
                    log_sent_client(domain, firm_name, email, subject)
                    sent_domains.add(domain)
                    emails_sent += 1
                    print(f"[{emails_sent}/{MAX_EMAILS_PER_RUN}] Teaser sent to {firm_name} ({email})")
                    time.sleep(random.randint(45, 75))
                except Exception as e:
                    print(f"Failed sending to {email}: {e}")

    print(f"Done. Total teaser emails sent: {emails_sent}")


if __name__ == "__main__":
    main()
