import argparse
import json
import os
import requests

HUB_REPO = os.environ.get("CENTRAL_HUB_REPO", "priyanshuukesharii13-alt/govcon-radar").strip()
HUB_URL = f"https://api.github.com/repos/{HUB_REPO}/dispatches"
REQUIRED_FIELDS = (
    "company_name", "normalized_key", "country", "state_region",
    "industry_naics", "website", "email", "phone", "contact_form_url",
    "source_repo", "award_or_signal_value", "expiry_or_due_date", "raw_metadata",
)


def push_to_hub(leads: list, source_repo: str = "texas-epa-leads", token: str = "") -> int:
    tok = (token or os.environ.get("HUB_DISPATCH_TOKEN", "")).strip()
    if not tok:
        raise RuntimeError("Missing HUB_DISPATCH_TOKEN environment variable.")
    valid = [l for l in leads if isinstance(l, dict) and all(k in l for k in REQUIRED_FIELDS)][:50]
    if not valid:
        return 0
    headers = {
        "Authorization": f"Bearer {tok}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    payload = {"event_type": "ingest-leads", "client_payload": {"source_repo": source_repo, "leads": valid}}
    resp = requests.post(HUB_URL, headers=headers, json=payload, timeout=30)
    resp.raise_for_status()
    return len(valid)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="Forward Texas EPA leads to central govcon-radar hub")
    p.add_argument("--input", default="connectors/standardized_leads.json")
    p.add_argument("--source-repo", default="texas-epa-leads")
    args = p.parse_args()
    with open(args.input, "r", encoding="utf-8") as f:
        data = json.load(f)
    leads = data if isinstance(data, list) else data.get("leads", [])
    count = push_to_hub(leads, source_repo=args.source_repo)
    print(f"Dispatched {count} leads to {HUB_REPO} hub.")
