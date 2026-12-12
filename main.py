import os
import re
import json
import time
import urllib.parse
import requests
import pandas as pd
from google import genai
from google.genai import types
from ddgs import DDGS

API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()

def _get_client():
    api_key = os.environ.get("GEMINI_API_KEY", "").strip() or API_KEY
    if not api_key:
        raise ValueError("GEMINI_API_KEY environment variable missing hai!")
    return genai.Client(api_key=api_key)

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
}

B2B_KEYWORDS = [
    "INC", "LLC", "CORP", "LTD", "CHEMICAL", "INDUSTRIAL", "ENERGY",
    "MANUFACTURING", "STEEL", "PLASTICS", "PETROLEUM", "REFINING", "COMPANY"
]

IGNORE_KEYWORDS = [
    "CLEANER", "LAUNDRY", "CAR WASH", "VALET", "$", "WATERLINE", "WATER LINE",
    "INCH", "STREET", "PAVING", "RECON", "EASEMENT", "DISTRICT", "CITY OF",
    "COUNTY", "SCHOOL", "ISD", "WASTEWATER", "MGD", "PORTABLE ASPHALT"
]

SKIP_DOMAINS = [
    "bing.com", "google.com", "yelp.com", "yellowpages.com", "mapquest.com",
    "facebook.com", "linkedin.com", "dnb.com", "manta.com", "buzzfile.com",
    "opencorporates.com", "epa.gov", "bloomberg.com", "zoominfo.com",
    "chamberofcommerce.com", "bbb.org", "instagram.com", "wikipedia.org",
    "indeed.com", "glassdoor.com", "zabalist.com", "enr.com", "docsity.com",
    "communityimpact.com", "novusagenda.com", "constructionbidsource.com"
]

JUNK_EMAIL_DOMAINS = [
    "sentry.io", "wixpress.com", "example.com", "domain.com",
    "yourdomain.com", "schema.org", "company.com"
]


def fetch_clean_companies(limit=15):
    print("[1/3] US EPA server se Texas ke active corporate violators fetch ho rahe hain...")
    url1 = "https://echodata.epa.gov/echo/echo_rest_services.get_facilities"
    res1 = requests.get(
        url1,
        params={"output": "JSON", "p_st": "TX", "p_act": "Y", "p_fea": "Y"},
        timeout=30
    )
    res1.raise_for_status()
    qid = res1.json().get("Results", {}).get("QueryID")

    url2 = "https://echodata.epa.gov/echo/echo_rest_services.get_qid"
    res2 = requests.get(
        url2,
        params={"output": "JSON", "qid": qid, "pageno": "1", "responseset": "300"},
        timeout=30
    )
    res2.raise_for_status()
    facilities = res2.json().get("Results", {}).get("Facilities", [])
    df = pd.DataFrame(facilities)

    def is_valid_corp(name):
        n = str(name).upper()
        if any(bad in n for bad in IGNORE_KEYWORDS):
            return False
        return any(good in n for good in B2B_KEYWORDS)

    filtered = df[df["FacName"].apply(is_valid_corp)].copy()
    wanted_cols = [
        "FacName", "FacStreet", "FacCity", "FacState", "FacZip",
        "FacNAICSCodes", "FEACount", "FacLastPenaltyAmt", "DfrUrl"
    ]
    existing_cols = [c for c in wanted_cols if c in filtered.columns]
    clean_df = filtered[existing_cols].head(limit).reset_index(drop=True)
    clean_df = clean_df.fillna("N/A").astype(str)
    print(f"   [+] {len(clean_df)} verified private corporations filter ho gayi hain.")
    return clean_df


def enrich_with_ai(df):
    print("[2/3] AI se compliance risk summary aur cold email pitch banayi ja rahi hai...")
    companies_list = [
        {
            "id": int(idx),
            "facility_name": row.get("FacName", "Unknown"),
            "city": row.get("FacCity", "TX"),
            "state": row.get("FacState", "TX"),
            "naics": row.get("FacNAICSCodes", "N/A")
        }
        for idx, row in df.iterrows()
    ]

    prompt = f"""
You are a US Environmental Compliance (EPA) B2B sales analyst.
Analyze these Texas corporate facilities currently under active EPA formal enforcement:
{json.dumps(companies_list, indent=2)}

Return ONLY a valid JSON array of objects in the exact same order. No intro text or markdown.
Each object must have these 3 keys:
- "id": integer matching input id
- "risk_summary": Plain-English summary (max 2 sentences) explaining what business/industry this company operates in and what specific EPA compliance risks (air permits, RCRA hazardous waste, NPDES wastewater, or Clean Water Act) apply to them.
- "cold_email": A 3-sentence personalized cold email that a Texas environmental consultant can send to the EHS Manager or Operations Director of that company offering a compliance audit.
"""

    client = _get_client()
    all_models = [
        m.name.replace("models/", "")
        for m in client.models.list()
        if "generateContent" in (getattr(m, "supported_actions", None) or [])
    ]
    preferred = ["gemma-4-26b-a4b-it"]
    others = [
        m for m in all_models
        if m not in preferred
        and m != "gemini-3.8-flash"
        and any(k in m for k in ["gemma", "flash", "gemini"])
        and not any(bad in m for bad in ["image", "tts", "audio", "vision", "embedding", "aqa", "2.5"])
    ]
    candidates = [m for m in preferred if m in all_models] + others

    results_map = {}
    for model_name in candidates:
        try:
            print(f"   -> Trying {model_name}...")
            response = client.models.generate_content(model=model_name, contents=prompt)
            clean_parts = []
            if getattr(response, "candidates", None):
                for candidate in response.candidates:
                    content = getattr(candidate, "content", None)
                    for part in getattr(content, "parts", None) or []:
                        if getattr(part, "thought", False):
                            continue
                        text_val = getattr(part, "text", None)
                        if text_val:
                            clean_parts.append(text_val)
                raw_text = "".join(clean_parts).strip()
            else:
                raw_text = (getattr(response, "text", None) or "").strip()
            match = re.search(r"\[\s*\{", raw_text)
            start = match.start() if match else raw_text.find("[")
            end = raw_text.rfind("]") + 1
            parsed = json.loads(raw_text[start:end], strict=False)
            results_map = {int(item["id"]): item for item in parsed}
            print(f"   [+] AI analysis complete with {model_name}!")
            break
        except Exception as e:
            print(f"   [-] {model_name} skipped: {str(e)[:80]}")

    df["Industry_Risk_Summary"] = [
        results_map.get(int(idx), {}).get("risk_summary", "N/A") for idx in df.index
    ]
    df["Ready_Pitch_Email"] = [
        results_map.get(int(idx), {}).get("cold_email", "N/A") for idx in df.index
    ]
    return df


def find_company_info(name, city, state):
    query = f'"{name}" {city} {state}'
    website = "Not Found"
    phone = "Not Found"

    try:
        results = DDGS().text(query, max_results=6)
        for r in results:
            href = r.get("href", "")
            text_blob = f"{r.get('title', '')} {r.get('body', '')}"

            if phone == "Not Found":
                phone_match = re.search(r"\(?\b[2-9][0-9]{2}\)?[-.\s]?[2-9][0-9]{2}[-.\s]?[0-9]{4}\b", text_blob)
                if phone_match:
                    phone = phone_match.group(0)

            domain = urllib.parse.urlparse(href).netloc.lower()
            is_doc = href.lower().endswith((".pdf", ".ashx", ".doc", ".docx"))
            if website == "Not Found" and domain and not is_doc and not any(skip in domain for skip in SKIP_DOMAINS):
                website = href
    except Exception:
        pass

    return website, phone


def scrape_email_from_site(website):
    if not website or website == "Not Found":
        return "Not Found"

    emails_found = set()
    parsed = urllib.parse.urlparse(website)
    base_url = f"{parsed.scheme}://{parsed.netloc}"
    pages_to_check = [website, base_url, base_url + "/contact", base_url + "/contact-us"]

    for page_url in pages_to_check:
        try:
            res = requests.get(page_url, headers=HEADERS, timeout=8)
            if res.status_code == 200:
                matches = re.findall(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}", res.text)
                for m in matches:
                    ml = m.lower()
                    if not ml.endswith((".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".css", ".js")) and not any(j in ml for j in JUNK_EMAIL_DOMAINS):
                        emails_found.add(ml)
            if emails_found:
                break
        except Exception:
            continue

    return ", ".join(list(emails_found)[:2]) if emails_found else "Not Found"


def enrich_contacts(df):
    print("[3/3] Har corporation ki website, phone, email aur LinkedIn search link nikala ja raha hai...")
    websites, phones, emails, linkedin_links = [], [], [], []

    for idx, row in df.iterrows():
        name = row.get("FacName", "")
        city = row.get("FacCity", "")
        state = row.get("FacState", "TX")

        site, ph = find_company_info(name, city, state)
        em = scrape_email_from_site(site)
        q = urllib.parse.quote_plus(f'site:linkedin.com/in "{name}" (EHS OR Environmental OR "Plant Manager" OR Safety OR Director)')
        li_url = f"https://www.google.com/search?q={q}"

        websites.append(site)
        phones.append(ph)
        emails.append(em)
        linkedin_links.append(li_url)
        print(f"   ({idx+1}/{len(df)}) {name} -> {site} | {em}")
        time.sleep(1.5)

    df["Company_Website"] = websites
    df["Phone_Number"] = phones
    df["Public_Email"] = emails
    df["Decision_Maker_LinkedIn"] = linkedin_links
    return df


if __name__ == "__main__":
    _get_client()
    leads_df = fetch_clean_companies(limit=15)
    leads_df = enrich_with_ai(leads_df)
    leads_df = enrich_contacts(leads_df)
    leads_df.to_csv("texas_epa_leads.csv", index=False)
    print("\nSUCCESS: 'texas_epa_leads.csv' update ho gayi hai!")