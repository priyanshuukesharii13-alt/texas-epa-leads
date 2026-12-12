"""Lightweight Standardized Lead Schema connector for texas-epa-leads -> govcon-radar."""

import argparse
import csv
import json
import os
import re
import urllib.parse
from typing import Any, Dict, List

import requests

HUB_DISPATCH_URL = "https://api.github.com/repos/priyanshuukesharii13-alt/govcon-radar/dispatches"
SOURCE_REPO = "texas-epa-leads"
LEGAL_RE = re.compile(r"\b(INC|INCORPORATED|LLC|CORP|CORPORATION|LTD|CO|LP|LLP)\b\.?", re.I)


def _normalize_key(company: str, website: str = "", email: str = "") -> str:
    slug = "".join(re.findall(r"[A-Z0-9]+", LEGAL_RE.sub(" ", (company or "").upper())))
    dom = ""
    if website and "." in website and website.lower() != "not found":
        u = website if website.startswith(("http://", "https://")) else f"https://{website}"
        dom = urllib.parse.urlparse(u).netloc.lower().replace("www.", "").split(":")[0]
    elif "@" in email:
        d = email.split("@", 1)[1].lower()
        if d not in ("gmail.com", "yahoo.com", "outlook.com", "hotmail.com"):
            dom = d
    if slug and dom:
        return f"{slug}@{dom}"
    return slug or dom or email.lower()


def _clean(val: Any) -> str:
    s = str(val or "").strip()
    return "" if s.lower() in ("not found", "n/a", "nan", "none") else s


def to_standard_lead(row: Dict[str, Any]) -> Dict[str, Any]:
    company = _clean(row.get("FacName") or row.get("Firm_Name") or row.get("company_name"))
    website = _clean(row.get("Company_Website") or row.get("Domain") or row.get("website"))
    raw_email = _clean(row.get("Public_Email") or row.get("Channel_Value") or row.get("email"))
    email = raw_email.split(",")[0].strip().lower() if "@" in raw_email else ""
    phone = _clean(row.get("Phone_Number") or row.get("phone"))
    val_raw = _clean(row.get("FacLastPenaltyAmt") or row.get("award_or_signal_value") or "0")
    val_clean = re.sub(r"[^0-9.]", "", val_raw)
    return {
        "company_name": company,
        "normalized_key": _normalize_key(company, website=website, email=email),
        "country": _clean(row.get("Country") or "US").upper() or "US",
        "state_region": _clean(row.get("FacState") or row.get("state_region") or "TX"),
        "industry_naics": _clean(row.get("FacNAICSCodes") or row.get("industry_naics") or "562910"),
        "website": website,
        "email": email,
        "phone": phone,
        "contact_form_url": _clean(row.get("contact_form_url") or ""),
        "source_repo": SOURCE_REPO,
        "award_or_signal_value": float(val_clean) if val_clean else 0.0,
        "expiry_or_due_date": _clean(row.get("expiry_or_due_date") or ""),
        "raw_metadata": json.dumps({
            "city": _clean(row.get("FacCity")),
            "fea_count": _clean(row.get("FEACount")),
            "dfr_url": _clean(row.get("DfrUrl")),
            "linkedin_url": _clean(row.get("Decision_Maker_LinkedIn")),
            "risk_summary": _clean(row.get("Industry_Risk_Summary"))[:240],
        }, ensure_ascii=False),
    }


def emit_and_dispatch(
    csv_path: str = "texas_epa_leads.csv",
    output_path: str = "normalized_leads.json",
    dispatch: bool = True,
) -> Dict[str, Any]:
    leads: List[Dict[str, Any]] = []
    if os.path.exists(csv_path):
        with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                lead = to_standard_lead(row)
                if lead["company_name"]:
                    leads.append(lead)

    with open(output_path, "w", encoding="utf-8") as f:
        json.dump({"source_repo": SOURCE_REPO, "leads": leads}, f, indent=2, ensure_ascii=False)

    token = os.environ.get("HUB_DISPATCH_TOKEN", "").strip()
    dispatched = 0
    if dispatch and token and leads:
        batch = leads[:50]
        resp = requests.post(
            HUB_DISPATCH_URL,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            json={"event_type": "ingest-leads", "client_payload": {"source_repo": SOURCE_REPO, "leads": batch}},
            timeout=25,
        )
        resp.raise_for_status()
        dispatched = len(batch)

    return {"emitted": len(leads), "dispatched": dispatched, "output_path": output_path}


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="Emit standardized leads from texas-epa-leads to govcon-radar")
    p.add_argument("--csv", default="texas_epa_leads.csv")
    p.add_argument("--output", default="normalized_leads.json")
    p.add_argument("--no-dispatch", action="store_true")
    args = p.parse_args()
    print(json.dumps(emit_and_dispatch(args.csv, args.output, dispatch=not args.no_dispatch), indent=2))
