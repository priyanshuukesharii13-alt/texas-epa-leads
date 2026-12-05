import os
import re
import csv
import json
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

HUNTED_FILE = "hunted_clients.csv"
SENT_FILE = "sent_clients.csv"
LEADS_FILE = "texas_epa_leads.csv"
MAX_EMAILS_PER_DAY = 6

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
    "wikipedia.org", "google.com", "bing.com", "yahoo.com", "stormcon.com",
    "brightskyenv.com", "esepartners.com", "rsbenv.com",
    "sscienvironmental.com", "precisionehs.com",
    "environeerconsulting.com", "rangerenv.com"
}

JUNK_EMAIL_PREFIXES = (
    "noreply", "no-reply", "jobs", "careers", "hr", "accommodations",
    "privacy", "legal", "billing", "accounts", "webmaster", "admin",
    "support@wix", "sentry", "example", "sales@"
)

SKIP_TITLE_WORDS = ("internship", "internships", "job", "career", "conference", "magazine", "university", "college")


def get_known_domains():
    known = set()
    for fname in (HUNTED_FILE, SENT_FILE):
        if os.path.exists(fname):
            with open(fname, "r", encoding="utf-8") as f:
                for row in csv.DictReader(f):
                    d = row.get("Domain") or row.get("domain") or ""
                    if d:
                        known.add(d.lower().strip())
    return known


def save_new_client(firm_name, domain, email, specialty):
    file_exists = os.path.exists(HUNTED_FILE)
    fieldnames = ["Date", "Firm_Name", "Domain", "Email", "Specialty", "Status"]
    with open(HUNTED_FILE, "a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        if not file_exists:
            writer.writeheader()
        writer.writerow({
            "Date": datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC"),
            "Firm_Name": firm_name,
            "Domain": domain,
            "Email": email,
            "Specialty": specialty,
            "Status": "Pending"
        })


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


def get_domain(url):
    return urlparse(url).netloc.lower().replace("www.", "")


def is_valid_boutique_site(url, title=""):
    domain = get_domain(url)
    if not domain or "." not in domain:
        return False
    if domain.endswith((".gov", ".edu", ".org")):
        return False
    if any(blocked in domain for blocked in BLACKLIST_DOMAINS):
        return False
    if any(bad_word in title.lower() for bad_word in SKIP_TITLE_WORDS):
        return False
    return True


def search_web(query):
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


def extract_email_and_info(base_url):
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
    emails_found = set()
    specialty = ""

    parsed = urlparse(base_url)
    root_url = f"{parsed.scheme}://{parsed.netloc}"
    pages = [base_url, f"{root_url}/contact", f"{root_url}/contact-us", f"{root_url}/about", f"{root_url}/team"]

    for page_url in pages:
        try:
            resp = requests.get(page_url, headers=headers, timeout=8)
            if resp.status_code != 200:
                continue
            soup = BeautifulSoup(resp.text, "html.parser")

            if not specialty:
                title = soup.title.string.strip() if soup.title and soup.title.string else ""
                meta = soup.find("meta", attrs={"name": "description"})
                desc = meta["content"].strip() if meta and meta.get("content") else ""
                specialty = f"{title} - {desc}"[:250]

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
    return (valid_emails[0] if valid_emails else None), specialty


def clean_firm_name(raw_title, domain):
    title = raw_title.split("|")[0].split("-")[0].strip()
    if len(title) <= 4 or title.lower() in ("home", "contact", "contact us", "about", "about us"):
        return domain.split(".")[0].replace("-", " ").title()
    return title


def hunt_new_clients(target_new=8):
    known_domains = get_known_domains()
    random.shuffle(SEARCH_QUERIES)
    found_count = 0

    for query in SEARCH_QUERIES:
        if found_count >= target_new:
            break
        print(f"[Client Hunter] Searching: {query}")
        results = search_web(query)
        time.sleep(2)

        for url, raw_title in results:
            if found_count >= target_new:
                break
            domain = get_domain(url)
            if not is_valid_boutique_site(url, raw_title) or domain in known_domains:
                continue

            email, specialty = extract_email_and_info(url)
            if not email:
                continue

            firm_name = clean_firm_name(raw_title, domain)
            save_new_client(firm_name, domain, email, specialty)
            known_domains.add(domain)
            found_count += 1
            print(f"[Client Hunter] Saved ({found_count}/{target_new}): {firm_name} -> {email}")

    print(f"[Client Hunter] Total new clients added: {found_count}")
    return found_count


def is_clean_email(subject, body):
    """Firewall: AI rough-work, links, markdown ya broken text ko bhejne se rokega."""
    if not subject or not body:
        return False

    forbidden = [
        "draft 1", "draft 2", "word count", "final polish", "selection 1",
        "subject:", "body:", "reviewing", "self-correction", "checklist",
        "double-checking", "thinking", "http://", "https://", "www.",
        "[", "]", "<", ">", "*"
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
    for model_name in ("gemini-3.5-flash-lite", "gemma-4-26b-a4b-it"):
        try:
            gen_config = {"temperature": 0.3}
            if "gemini" in model_name:
                gen_config["response_mime_type"] = "application/json"

            model = genai.GenerativeModel(model_name, generation_config=gen_config)
            response = model.generate_content(prompt)

            clean_parts = []
            if getattr(response, "candidates", None):
                for candidate in response.candidates:
                    content = getattr(candidate, "content", None)
                    for part in getattr(content, "parts", []):
                        if getattr(part, "thought", False):
                            continue
                        text_val = getattr(part, "text", None)
                        if text_val:
                            clean_parts.append(text_val)

            raw_text = "".join(clean_parts).strip() if clean_parts else getattr(response, "text", "").strip()
            json_match = re.search(r"\{.*\}", raw_text, re.DOTALL)
            if not json_match:
                continue

            data = json.loads(json_match.group(0))
            subject = str(data.get("subject", "")).strip()
            body = str(data.get("body", "")).strip()

            if is_clean_email(subject, body):
                return subject, body
            else:
                print(f"Firewall blocked imperfect draft from {model_name} for {firm_name}.")
        except Exception as e:
            print(f"Model {model_name} error for {firm_name}: {e}")
            continue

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
        print(f"Pending clients ({pending_count}) less than {MAX_EMAILS_PER_DAY}. Hunting new clients...")
        hunt_new_clients(target_new=8)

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

        domain = str(row["Domain"]).lower().strip()
        raw_firm = str(row["Firm_Name"])
        email = str(row["Email"]).strip()
        specialty = str(row.get("Specialty", ""))

        if any(blocked in domain for blocked in BLACKLIST_DOMAINS) or any(w in raw_firm.lower() for w in SKIP_TITLE_WORDS):
            hunted_df.at[idx, "Status"] = "Skipped"
            hunted_df.to_csv(HUNTED_FILE, index=False)
            continue

        firm_name = clean_firm_name(raw_firm, domain)
        subject, body = write_attractive_email(firm_name, specialty, email, leads_context)
        if not subject or not body:
            continue

        try:
            send_email(email, subject, body)
            hunted_df.at[idx, "Firm_Name"] = firm_name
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
