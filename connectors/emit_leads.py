import argparse
import csv
import json
import os
import re
import urllib.parse
from typing import Any, Dict, List, Set

LEGAL_SUFFIX_RE = re.compile(r"\b(INC|INCORPORATED|LLC|CORP|CORPORATION|LTD|CO|LP|LLP)\b\.?", re.I)
DIRECTORY_DOMAINS = (
    "f6s.com", "loopnet.com", "findglocal.com", "shalexp.com", "texasally.com",
    "constructionreviewonline.com", "realmo.com", "epa.gov", "linkedin.com",
    "facebook.com", "yelp.com", "yellowpages.com", "dnb.com", "manta.com",
    "buzzfile.com", "opencorporates.com", "bloomberg.com", "zoominfo.com",
)
JUNK_EMAIL_PREFIXES = ("noreply", "no-reply", "donotreply", "privacy", "legal", "abuse", "postmaster")
GENERIC_DOMAINS = frozenset({"gmail.com", "yahoo.com", "outlook.com", "hotmail.com"})


def _clean_field(val: Any) -> str:
    s = str(val or "").strip()
    return "" if s.lower() in ("not found", "n/a", "none", "nan") else s


def _clean_website(raw: str) -> str:
    w = _clean_field(raw)
    if not w:
        return ""
    host = urllib.parse.urlparse(w if w.startswith(("http://", "https://")) else f"https://{w}").netloc.lower()
    if not host or any(d in host for d in DIRECTORY_DOMAINS):
        return ""
    return w


def _clean_email(raw: str) -> str:
    em = _clean_field(raw).lower()
    if "," in em:
        em = em.split(",", 1)[0].strip()
    if not em or not re.match(r"^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$", em):
        return ""
    local, _, dom = em.partition("@")
    if any(local.startswith(p) for p in JUNK_EMAIL_PREFIXES):
        return ""
    if any(d in dom for d in DIRECTORY_DOMAINS):
        return ""
    return em


def _slug_key(company: str, website: str = "", email: str = "") -> str:
    dom = ""
    if website:
        host = urllib.parse.urlparse(website if website.startswith(("http://", "https://")) else f"https://{website}").netloc.lower()
        dom = host[4:] if host.startswith("www.") else host
    elif "@" in email:
        d = email.split("@", 1)[1].lower()
        if d not in GENERIC_DOMAINS:
            dom = d
    slug = "".join(re.findall(r"[A-Z0-9]+", LEGAL_SUFFIX_RE.sub(" ", company.upper())))
    if dom and slug:
        return f"{slug}@{dom}"
    return slug or dom or email.lower()


def _load_sent_clients(path: str = "sent_clients.csv") -> Set[str]:
    if not os.path.exists(path):
        return set()
    sent: Set[str] = set()
    with open(path, "r", encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            for k in ("Firm_Name", "Company", "Email", "Channel_Value"):
                v = str(row.get(k) or "").strip().lower()
                if v:
                    sent.add(v)
    return sent


def emit_texas_epa_leads(
    leads_csv: str = "texas_epa_leads.csv",
    sent_csv: str = "sent_clients.csv",
    limit: int = 50,
) -> List[Dict[str, Any]]:
    already_sent = _load_sent_clients(sent_csv)
    leads: List[Dict[str, Any]] = []
    seen_keys: Set[str] = set()

    if not os.path.exists(leads_csv):
        return leads

    with open(leads_csv, "r", encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            company = _clean_field(row.get("FacName"))
            if not company or company.lower() in already_sent:
                continue

            website = _clean_website(row.get("Company_Website") or "")
            email = _clean_email(row.get("Public_Email") or "")
            if email and email in already_sent:
                continue
            phone = _clean_field(row.get("Phone_Number"))
            linkedin_url = _clean_field(row.get("Decision_Maker_LinkedIn"))
            naics = _clean_field(row.get("FacNAICSCodes")).split()[0] if _clean_field(row.get("FacNAICSCodes")) else "562910"
            state = _clean_field(row.get("FacState")) or "TX"

            nkey = _slug_key(company, website=website, email=email)
            if nkey in seen_keys:
                continue
            seen_keys.add(nkey)

            leads.append({
                "company_name": company,
                "normalized_key": nkey,
                "country": "US",
                "state_region": state,
                "industry_naics": naics,
                "website": website,
                "email": email,
                "phone": phone,
                "contact_form_url": "",
                "source_repo": "texas-epa-leads",
                "award_or_signal_value": 175000.0,
                "expiry_or_due_date": "",
                "raw_metadata": json.dumps({
                    "city": _clean_field(row.get("FacCity")),
                    "address": _clean_field(row.get("FacStreet")),
                    "linkedin_url": linkedin_url,
                    "risk_summary": _clean_field(row.get("Industry_Risk_Summary"))[:220],
                }, ensure_ascii=False),
            })
            if len(leads) >= limit:
                break

    return leads


def main() -> None:
    parser = argparse.ArgumentParser(description="Emit standardized leads from Texas EPA Leads")
    parser.add_argument("--output", default="connectors/standardized_leads.json")
    args = parser.parse_args()

    leads = emit_texas_epa_leads()
    os.makedirs(os.path.dirname(args.output) or ".", exist_ok=True)
    with open(args.output, "w", encoding="utf-8") as f:
        json.dump({"source_repo": "texas-epa-leads", "leads": leads}, f, indent=2, ensure_ascii=False)
    print(f"Emitted {len(leads)} standardized leads to {args.output}")


if __name__ == "__main__":
    main()
