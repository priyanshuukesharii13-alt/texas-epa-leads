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
import google.generativeai as genai

try:
    from ddgs import DDGS
except ImportError:
    from duckduckgo_search import DDGS

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GMAIL_USER = os.environ.get("GMAIL_USER", "").strip()
GMAIL_APP_PASSWORD = os.environ.get("GMAIL_APP_PASSWORD", "").strip()

if not all([GEMINI_API_KEY, GMAIL_USER, GMAIL_APP_PASSWORD]):
    raise ValueError("Missing secrets: GEMINI_API_KEY, GMAIL_USER, or GMAIL_APP_PASSWORD")

genai.configure(api_key=GEMINI_API_KEY)

SENT_LOG_FILE = "sent_clients.csv"
LEADS_FILE = "texas_epa_leads.csv"
MAX_EMAILS_PER_DAY = 6  # Daily 5-7 ke beech safe limit

SEARCH_QUERIES = [
    '"environmental consulting" Houston TX contact',
    '"EHS consulting" Dallas TX contact',
    '"TCEQ" "EPA" environmental consulting Austin TX',
    '"environmental compliance" San Antonio TX contact',
    '"environmental consulting" Fort Worth TX contact',
    '"air permitting" environmental consultant Texas',
    '"stormwater" SWPPP environmental consulting Texas',
    '"environmental consulting" Corpus Christi TX',
    '"environmental consulting" Midland Odessa TX',
    '"environmental engineering" Beaumont TX',
    '"EHS compliance" El Paso TX',
    '"hazardous waste" environmental consultant Texas',
    '"industrial hygiene" EHS consulting Texas',
    '"spcc" environmental compliance consulting Texas'
]

BLACKLIST_DOMAINS = {
    "aecom.com", "jacobs.com", "terracon.com", "swca.com", "trccompanies.com",
    "anteagroup.com", "erm.com", "arcadis.com", "stantec.com", "wsp.com",
    "tetratech.com", "hdrinc.com", "burnsmcd.com", "bv.com", "woodplc.com",
    "linkedin.com", "yelp.com", "yellowpages.com", "bbb.org", "zoominfo.com",
    "dnb.com", "mapquest.com", "expertise.com", "clutch.co", "glassdoor.com",
    "indeed.com", "facebook.com", "instagram.com", "twitter.com", "x.com",
    "wikipedia.org", "google.com", "bing.com", "yahoo.com",
    "brightskyenv.com", "esepartners.com", "rsbenv.com",
    "sscienvironmental.com", "precisionehs.com",
    "environeerconsulting.com", "rangerenv.com"
}

JUNK_EMAIL_PREFIXES = (
    "noreply", "no-reply", "jobs", "careers", "hr", "accommodations",
    "privacy", "legal", "billing", "accounts", "webmaster", "admin",
    "support@wix", "sentry", "example", "sales@"
)


def load_sent_domains():
    sent = set()
    if os.path.exists(SENT_LOG_FILE):
        with open(SENT_LOG_FILE, "r", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                d = row.get("Domain") or row.get("domain") or ""
                if d:
                    sent.add(d.lower().strip())
    return sent


def log_sent_client(firm_name, domain, email, subject):
    file_exists = os.path.exists(SENT_LOG_FILE)
    with open(SENT_LOG_FILE, "a", newline="", encoding="utf-8") as f:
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


def get_domain(url):
    return urlparse(url).netloc.lower().replace("www.", "")


def is_valid_boutique_site(url):
    domain = get_domain(url)
    if not domain or "." not in domain:
        return False
    if domain.endswith((".gov", ".edu", ".org")):
        return False
    return not any(blocked in domain for blocked in BLACKLIST_DOMAINS)


def search_texas_firms(query):
    urls = []
    try:
        with DDGS() as ddgs:
            for r in ddgs.text(query, max_results=10):
                if r.get("href"):
                    urls.append((r["href"], r.get("title", "")))
    except Exception:
        pass

    if not urls:
        try:
            headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
            resp = requests.get("https://www.bing.com/search", params={"q": query}, headers=headers, timeout=10)
            soup = BeautifulSoup(resp.text, "html.parser")
            for li in soup.select("li.b_algo h2 a"):
                href = li.get("href", "")
                if href.startswith("http"):
                    urls.append((href, li.get_text(strip=True)))
        except Exception:
            pass
    return urls


def scrape_firm_email(base_url):
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
    emails_found = set()
    site_summary = ""

    parsed = urlparse(base_url)
    root_url = f"{parsed.scheme}://{parsed.netloc}"
    pages = [base_url, f"{root_url}/contact", f"{root_url}/contact-us", f"{root_url}/about", f"{root_url}/team"]

    for page_url in pages:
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
    domain_root = domain.split(".")[0]
    valid_emails = []
    for e in emails_found:
        e_low = e.lower()
        if e_low.endswith((".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp")):
            continue
        if e_low.startswith(JUNK_EMAIL_PREFIXES):
            continue
        if domain_root in e_low:
            valid_emails.append(e)

    valid_emails.sort(key=lambda x: 1 if x.lower().startswith(("info@", "contact@", "office@", "support@")) else 0)
    return (valid_emails[0] if valid_emails else None), site_summary


def write_email_with_gemini(firm_name, firm_summary, recipient_email, leads_context):
    prefix = recipient_email.split("@")[0].lower()
    is_personal = prefix not in ("info", "contact", "office", "support", "hello", "inquiries", "houstonsupport")
    greeting = f"Hi {prefix.capitalize()}," if is_personal else "Hi Team,"

    prompt = f"""
Write a short, high-reply B2B cold email from Priyanshu to a boutique Texas environmental consulting firm.

Target Firm: {firm_name}
Firm Specialty: {firm_summary}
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


def send_via_gmail(to_email, subject, body):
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

    rows = leads_df.head(6).to_dict(orient="records")
    leads_context = "\n".join([
        " | ".join([str(v).strip() for v in r.values() if str(v).strip() and str(v).lower() != "nan"][:4])
        for r in rows
    ])

    sent_domains = load_sent_domains()
    random.shuffle(SEARCH_QUERIES)
    sent_count = 0

    for query in SEARCH_QUERIES:
        if sent_count >= MAX_EMAILS_PER_DAY:
            break
        results = search_texas_firms(query)
        time.sleep(2)

        for url, raw_title in results:
            if sent_count >= MAX_EMAILS_PER_DAY:
                break
            domain = get_domain(url)
            if not is_valid_boutique_site(url) or domain in sent_domains:
                continue

            email, summary = scrape_firm_email(url)
            if not email:
                continue

            title = raw_title.split("|")[0].split("-")[0].strip()
            firm_name = title if len(title) > 3 else domain.split(".")[0].capitalize()
            subject, body = write_email_with_gemini(firm_name, summary, email, leads_context)
            if not body:
                continue

            try:
                send_via_gmail(email, subject, body)
                log_sent_client(firm_name, domain, email, subject)
                sent_domains.add(domain)
                sent_count += 1
                print(f"[{sent_count}/{MAX_EMAILS_PER_DAY}] Sent via Gmail to {firm_name} ({email})")
                time.sleep(random.randint(50, 80))  # Safe human delay
            except Exception as e:
                print(f"Failed for {email}: {e}")

    print(f"Daily run complete. Total emails sent: {sent_count}")


if __name__ == "__main__":
    main()
