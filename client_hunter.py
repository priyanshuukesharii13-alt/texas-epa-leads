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

# ==========================================
# SETTING: True = Client dhundh kar khud mail bhejega
#          False = Sirf client + ready email CSV mein save karega (tum khud bhejoge)
AUTO_SEND = True
MAX_CLIENTS_PER_RUN = 5
# ==========================================

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GMAIL_USER = os.environ.get("GMAIL_USER", "").strip()
GMAIL_APP_PASSWORD = os.environ.get("GMAIL_APP_PASSWORD", "").strip()

if not GEMINI_API_KEY:
    raise ValueError("Missing GEMINI_API_KEY secret")

genai.configure(api_key=GEMINI_API_KEY)

HUNTED_LOG_FILE = "hunted_clients.csv"
LEADS_FILE = "texas_epa_leads.csv"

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


def load_hunted_domains():
    seen = set()
    for fname in (HUNTED_LOG_FILE, "sent_clients.csv"):
        if os.path.exists(fname):
            with open(fname, "r", encoding="utf-8") as f:
                for row in csv.DictReader(f):
                    d = row.get("Domain") or row.get("domain") or ""
                    if d:
                        seen.add(d.lower().strip())
    return seen


def save_hunted_client(firm_name, domain, email, subject, body, status):
    file_exists = os.path.exists(HUNTED_LOG_FILE)
    fieldnames = ["Date", "Firm_Name", "Domain", "Email", "Subject", "Ready_Email_Body", "Status"]
    with open(HUNTED_LOG_FILE, "a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        if not file_exists:
            writer.writeheader()
        writer.writerow({
            "Date": datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC"),
            "Firm_Name": firm_name,
            "Domain": domain,
            "Email": email,
            "Subject": subject,
            "Ready_Email_Body": body,
            "Status": status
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


def search_web_urls(query):
    urls = []
    # 1. Try DuckDuckGo first
    try:
        with DDGS() as ddgs:
            for r in ddgs.text(query, max_results=10):
                if r.get("href"):
                    urls.append((r["href"], r.get("title", "")))
    except Exception as e:
        print(f"DDGS fallback triggered: {e}")

    # 2. Backup Bing search agar DDGS rate-limit ho jaye
    if not urls:
        try:
            headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
            resp = requests.get("https://www.bing.com/search", params={"q": query}, headers=headers, timeout=10)
            soup = BeautifulSoup(resp.text, "html.parser")
            for li in soup.select("li.b_algo h2 a"):
                href = li.get("href", "")
                if href.startswith("http"):
                    urls.append((href, li.get_text(strip=True)))
        except Exception as e:
            print(f"Backup search error: {e}")

    return urls


def scrape_firm_info(base_url):
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
    emails_found = set()
    site_summary = ""

    parsed = urlparse(base_url)
    root_url = f"{parsed.scheme}://{parsed.netloc}"
    pages_to_check = [
        base_url,
        f"{root_url}/contact",
        f"{root_url}/contact-us",
        f"{root_url}/about",
        f"{root_url}/team"
    ]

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

    # Personal email ko info@/contact@ se pehle rakhega
    valid_emails.sort(key=lambda x: 1 if x.lower().startswith(("info@", "contact@", "office@", "support@")) else 0)
    return (valid_emails[0] if valid_emails else None), site_summary


def get_real_leads_context(leads_df):
    rows = leads_df.head(6).to_dict(orient="records")
    lines = []
    for row in rows:
        # Dynamically picks the facility/company name column so placeholders NEVER happen
        vals = [str(v).strip() for v in row.values() if str(v).strip() and str(v).lower() != "nan"]
        lines.append(" | ".join(vals[:4]))
    return "\n".join(lines)


def generate_personalized_email(firm_name, firm_summary, recipient_email, leads_context):
    prefix = recipient_email.split("@")[0].lower()
    is_personal = prefix not in ("info", "contact", "office", "support", "hello", "inquiries", "houstonsupport")
    greeting = f"Hi {prefix.capitalize()}," if is_personal else "Hi Team,"

    prompt = f"""
Write a sharp, high-reply B2B cold email from Priyanshu to a boutique Texas environmental consulting firm.

Target Firm: {firm_name}
Firm Specialty: {firm_summary}
Greeting: {greeting}

Real Texas EPA enforcement targets from this week's CSV:
{leads_context}

STRICT RULES:
1. NEVER use placeholders like [Company #1] or [Name]. Extract 2 REAL company/facility names from the CSV lines above.
2. DO NOT include any links, URLs, or attachments. Keep the full sheet gated until they reply.
3. Under 75 words total. 3 short paragraphs (1-2 sentences each).
4. Sound like a sharp regulatory researcher, NOT a salesperson. Zero buzzwords.
5. End by asking: "Mind if I send over this week's full list of 15+ TX enforcement targets with contacts?"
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


def send_email_smart(to_email, subject, body):
    if not GMAIL_USER or not GMAIL_APP_PASSWORD:
        raise ValueError("GMAIL_USER or GMAIL_APP_PASSWORD secret is missing")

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
        print("Leads CSV is empty.")
        return

    leads_context = get_real_leads_context(leads_df)
    hunted_domains = load_hunted_domains()
    random.shuffle(SEARCH_QUERIES)
    hunted_count = 0

    for query in SEARCH_QUERIES:
        if hunted_count >= MAX_CLIENTS_PER_RUN:
            break
        print(f"Hunting clients for: {query}")
        results = search_web_urls(query)
        time.sleep(2)

        for url, raw_title in results:
            if hunted_count >= MAX_CLIENTS_PER_RUN:
                break
            domain = get_domain(url)
            if not is_valid_boutique_site(url) or domain in hunted_domains:
                continue

            email, summary = scrape_firm_info(url)
            if not email:
                continue

            title = raw_title.split("|")[0].split("-")[0].strip()
            firm_name = title if len(title) > 3 else domain.split(".")[0].capitalize()
            subject, body = generate_personalized_email(firm_name, summary, email, leads_context)
            if not body:
                continue

            status = "Ready to Send"
            if AUTO_SEND:
                try:
                    send_email_smart(email, subject, body)
                    status = "Sent Automatically"
                    print(f"[{hunted_count + 1}/{MAX_CLIENTS_PER_RUN}] Hunted & Sent to {firm_name} ({email})")
                    time.sleep(random.randint(45, 75))
                except Exception as e:
                    status = f"Send Failed: {e}"
                    print(f"Error sending to {email}: {e}")
            else:
                print(f"[{hunted_count + 1}/{MAX_CLIENTS_PER_RUN}] Hunted & Saved: {firm_name} ({email})")

            save_hunted_client(firm_name, domain, email, subject, body, status)
            hunted_domains.add(domain)
            hunted_count += 1

    print(f"Client hunting complete. Total new clients processed: {hunted_count}")


if __name__ == "__main__":
    main()
