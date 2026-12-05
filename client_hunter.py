import os
import re
import csv
import time
import random
import requests
from bs4 import BeautifulSoup
from urllib.parse import urlparse
from datetime import datetime

try:
    from ddgs import DDGS
except ImportError:
    from duckduckgo_search import DDGS

HUNTED_FILE = "hunted_clients.csv"
SENT_FILE = "sent_clients.csv"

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


def get_domain(url):
    return urlparse(url).netloc.lower().replace("www.", "")


def is_valid_boutique_site(url):
    domain = get_domain(url)
    if not domain or "." not in domain:
        return False
    if domain.endswith((".gov", ".edu", ".org")):
        return False
    return not any(blocked in domain for blocked in BLACKLIST_DOMAINS)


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

    # Personal email ko info@/contact@ se pehle priority milegi
    valid_emails.sort(key=lambda x: 1 if x.lower().startswith(("info@", "contact@", "office@", "support@")) else 0)
    return (valid_emails[0] if valid_emails else None), specialty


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
            if not is_valid_boutique_site(url) or domain in known_domains:
                continue

            email, specialty = extract_email_and_info(url)
            if not email:
                continue

            title = raw_title.split("|")[0].split("-")[0].strip()
            firm_name = title if len(title) > 3 else domain.split(".")[0].capitalize()

            save_new_client(firm_name, domain, email, specialty)
            known_domains.add(domain)
            found_count += 1
            print(f"[Client Hunter] Saved ({found_count}/{target_new}): {firm_name} -> {email}")

    print(f"[Client Hunter] Total new clients added to {HUNTED_FILE}: {found_count}")
    return found_count


if __name__ == "__main__":
    hunt_new_clients(target_new=8)
