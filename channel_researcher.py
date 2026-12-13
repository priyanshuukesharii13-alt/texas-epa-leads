import os
import re
import json
import time
import random
import requests
from bs4 import BeautifulSoup
from urllib.parse import urlparse, urljoin
from urllib.robotparser import RobotFileParser
from typing import Dict, Any, List, Tuple, Optional, Callable, Sequence
import dns.resolver
from google import genai
from google.genai import types

from country_calendar import detect_country_and_timezone, evaluate_outreach_window

try:
    from ddgs import DDGS
except ImportError:
    from duckduckgo_search import DDGS

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GENAI_CLIENT = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None

DISPOSABLE_OR_PLACEHOLDER_DOMAINS = {
    "example.com", "example.org", "example.net", "test.com", "invalid",
    "localhost", "sentry.io", "wixpress.com", "domain.com", "yourdomain.com",
    "company.com", "schema.org",
}


def _get_genai_client() -> Optional[genai.Client]:
    global GENAI_CLIENT
    if GENAI_CLIENT is not None:
        return GENAI_CLIENT
    api_key = os.environ.get("GEMINI_API_KEY", "").strip() or GEMINI_API_KEY
    if not api_key:
        return None
    GENAI_CLIENT = genai.Client(api_key=api_key)
    return GENAI_CLIENT


def validate_email_deliverability(email_addr: str, lifetime: float = 5.0) -> Tuple[bool, str]:
    """
    Validates email syntax and checks domain MX (with RFC 5321 A-record fallback)
    to prevent bounces before queuing or sending.
    """
    addr = (email_addr or "").strip()
    if not addr or ".." in addr or not re.match(r"^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$", addr):
        return False, "Invalid email syntax"

    domain = addr.split("@", 1)[1].lower().strip(".")
    if domain in DISPOSABLE_OR_PLACEHOLDER_DOMAINS or domain.endswith((".invalid", ".local", ".test")):
        return False, f"Blocked placeholder domain: {domain}"

    try:
        mx_answers = dns.resolver.resolve(domain, "MX", lifetime=lifetime)
        valid_mx = [
            str(rdata.exchange).strip()
            for rdata in mx_answers
            if str(rdata.exchange).strip() not in ("", ".")
        ]
        if valid_mx:
            return True, "MX verified"
        return False, f"Null MX record for {domain}"
    except dns.resolver.NoAnswer:
        try:
            a_answers = dns.resolver.resolve(domain, "A", lifetime=lifetime)
            if list(a_answers):
                return True, "A-record fallback verified"
            return False, f"No MX or A records for {domain}"
        except Exception as e:
            return False, f"No MX record and A-record lookup failed for {domain}: {e}"
    except (dns.resolver.NXDOMAIN, dns.resolver.NoNameservers):
        return False, f"Domain does not exist or has no DNS servers: {domain}"
    except Exception as e:
        return False, f"DNS lookup error for {domain}: {e}"


def has_valid_mx_record(email: str) -> bool:
    """Returns True iff the email syntax is valid and its domain resolves valid MX/A mail records."""
    ok, _ = validate_email_deliverability(email, lifetime=5.0)
    return ok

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
    '"spcc" environmental compliance consulting Texas',
]

MARKET_SEARCH_QUERIES: Dict[str, List[str]] = {
    "KW": [
        '"Kuwait City" environmental consulting OR EHS contact',
        '"Shuwaikh" industrial engineering OR contracting company Kuwait contact',
        'site:.com.kw "Kuwait" engineering consulting OR compliance contact',
        'site:.com.kw "Kuwait City" new company services contact',
        '"Ahmadi" oilfield OR environmental services Kuwait contact',
    ],
    "OM": [
        '"Muscat" environmental consulting OR EHS Oman contact',
        '"Sohar" industrial OR engineering services Oman contact',
        '"Duqm" logistics OR industrial engineering Oman contact',
        '"Salalah" engineering OR compliance consulting Oman contact',
        'site:.com.om "Muscat" company services contact',
    ],
    "US": SEARCH_QUERIES,
}

_ROBOTS_CACHE: Dict[str, Optional[RobotFileParser]] = {}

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
    "environeerconsulting.com", "rangerenv.com",
}

JUNK_EMAIL_PREFIXES = (
    "noreply", "no-reply", "jobs", "careers", "hr", "accommodations",
    "privacy", "legal", "billing", "accounts", "webmaster", "admin",
    "support@wix", "sentry", "example", "sales@",
)

SKIP_TITLE_WORDS = (
    "internship", "internships", "job", "career", "conference",
    "magazine", "university", "college", "directory",
)


def get_domain(url: str) -> str:
    return urlparse(url).netloc.lower().replace("www.", "")


def is_valid_boutique_site(url: str, title: str = "") -> bool:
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


def get_target_markets(target_markets: Optional[Sequence[str]] = None) -> List[str]:
    if target_markets is not None:
        raw_items = [str(m).strip().upper() for m in target_markets if str(m).strip()]
    else:
        raw_env = os.environ.get("TARGET_MARKETS", "KW,OM,US")
        raw_items = [m.strip().upper() for m in raw_env.split(",") if m.strip()]
    supported = [m for m in raw_items if m in MARKET_SEARCH_QUERIES]
    return supported or ["KW", "OM", "US"]


def is_url_allowed_by_robots(url: str, user_agent: str = "*") -> bool:
    """Checks target domain's robots.txt (cached per host) before crawling public pages."""
    parsed = urlparse(url)
    if not parsed.scheme or not parsed.netloc:
        return False
    root_url = f"{parsed.scheme}://{parsed.netloc}"
    if root_url not in _ROBOTS_CACHE:
        robots_url = f"{root_url}/robots.txt"
        try:
            resp = requests.get(
                robots_url,
                headers={"User-Agent": "Mozilla/5.0 (compatible; ComplianceResearchBot/1.0)"},
                timeout=5,
            )
            if resp.status_code in (401, 403):
                rp = RobotFileParser()
                rp.parse(["User-agent: *", "Disallow: /"])
                _ROBOTS_CACHE[root_url] = rp
            elif resp.status_code == 200:
                rp = RobotFileParser()
                rp.parse(resp.text.splitlines())
                _ROBOTS_CACHE[root_url] = rp
            else:
                _ROBOTS_CACHE[root_url] = None
        except Exception:
            _ROBOTS_CACHE[root_url] = None

    cached_rp = _ROBOTS_CACHE.get(root_url)
    if cached_rp is None:
        return True
    return cached_rp.can_fetch(user_agent, url)


def discover_recent_crtsh_domains(
    tlds: Sequence[str] = (".com.kw", ".com.om"),
    max_domains: int = 20,
    timeout: int = 12,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> List[Tuple[str, str]]:
    """
    Lawfully queries public Certificate Transparency logs (crt.sh) for recently
    SSL-certified business domains in target markets (e.g. .com.kw, .com.om).
    """
    discovered: List[Tuple[str, str]] = []
    seen_domains = set()
    headers = {"User-Agent": "Mozilla/5.0 (compatible; ComplianceResearchBot/1.0)"}

    for idx, tld in enumerate(tlds):
        clean_tld = tld.strip().lower()
        if not clean_tld.startswith("."):
            clean_tld = f".{clean_tld}"
        if idx > 0:
            sleep_fn(1.5)

        try:
            url = f"https://crt.sh/?q=%{clean_tld}&output=json"
            resp = requests.get(url, headers=headers, timeout=timeout)
            if resp.status_code != 200:
                continue
            entries = resp.json()
            if not isinstance(entries, list):
                continue

            entries.sort(
                key=lambda e: str(e.get("entry_timestamp") or e.get("not_before") or ""),
                reverse=True,
            )

            for entry in entries:
                if len(discovered) >= max_domains:
                    break
                raw_names = []
                if entry.get("common_name"):
                    raw_names.append(str(entry["common_name"]))
                if entry.get("name_value"):
                    raw_names.extend(str(entry["name_value"]).splitlines())

                for candidate in raw_names:
                    dom = candidate.strip().lower().lstrip("*.")
                    if dom.startswith("www."):
                        dom = dom[4:]
                    if not dom or not dom.endswith(clean_tld) or " " in dom:
                        continue
                    # Prefer root business domain (label.com.kw / label.com.om)
                    parts = dom.split(".")
                    if len(parts) > 3:
                        dom = ".".join(parts[-3:])
                    if dom in seen_domains:
                        continue
                    candidate_url = f"https://{dom}"
                    if not is_valid_boutique_site(candidate_url, dom):
                        continue
                    seen_domains.add(dom)
                    firm_label = dom.split(".")[0].replace("-", " ").title()
                    discovered.append((candidate_url, firm_label))
                    if len(discovered) >= max_domains:
                        break
        except Exception as e:
            print(f"[crt.sh] Lookup error for {clean_tld}: {e}")
            continue

    return discovered


def clean_firm_name(raw_title: str, domain: str) -> str:
    title = raw_title.split("|")[0].split("-")[0].strip()
    if len(title) <= 4 or title.lower() in ("home", "contact", "contact us", "about", "about us"):
        return domain.split(".")[0].replace("-", " ").title()
    return title


def search_candidate_urls(query: str) -> List[Tuple[str, str]]:
    urls: List[Tuple[str, str]] = []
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


def investigate_company_channels(base_url: str) -> Dict[str, Any]:
    """
    Researches publicly visible company pages and discovers legitimate contact channels:
    1. Business email
    2. Website contact form
    3. LinkedIn company & decision-maker profiles
    4. Publicly listed business phone
    5. Other public business enquiry portals
    """
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
    parsed = urlparse(base_url)
    root_url = f"{parsed.scheme}://{parsed.netloc}"
    domain = get_domain(base_url)
    domain_root = domain.split(".")[0]

    pages = [
        base_url,
        f"{root_url}/contact",
        f"{root_url}/contact-us",
        f"{root_url}/about",
        f"{root_url}/about-us",
        f"{root_url}/services",
        f"{root_url}/team",
    ]

    emails_found = set()
    linkedin_company = ""
    linkedin_people: List[str] = []
    contact_forms: List[Dict[str, Any]] = []
    phones_found = set()
    other_enquiries: List[str] = []
    text_snippets: List[str] = []

    for page_url in pages:
        try:
            if not is_url_allowed_by_robots(page_url):
                continue
            resp = requests.get(page_url, headers=headers, timeout=8)
            if resp.status_code != 200:
                continue
            time.sleep(0.25)
            soup = BeautifulSoup(resp.text, "html.parser")

            # Remove script/style noise
            for tag in soup(["script", "style", "noscript"]):
                tag.decompose()

            page_text = " ".join(soup.get_text(" ").split())
            if page_text:
                text_snippets.append(page_text[:1200])

            # 1. Business Emails
            for a in soup.find_all("a", href=True):
                href = a["href"].strip()
                if href.startswith("mailto:"):
                    emails_found.add(href.replace("mailto:", "").split("?")[0].strip())
                elif "linkedin.com/company/" in href.lower() and not linkedin_company:
                    linkedin_company = href.split("?")[0]
                elif "linkedin.com/in/" in href.lower():
                    clean_li = href.split("?")[0]
                    if clean_li not in linkedin_people:
                        linkedin_people.append(clean_li)
                elif any(k in href.lower() for k in ("rfp", "quote", "consultation", "book-call", "inquiry")):
                    full_link = urljoin(page_url, href)
                    if full_link not in other_enquiries:
                        other_enquiries.append(full_link)

            raw_emails = re.findall(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}", page_text)
            for e in raw_emails:
                emails_found.add(e.strip())

            # 2. Website Contact Forms
            for form in soup.find_all("form"):
                inputs = [
                    inp.get("name") or inp.get("placeholder") or inp.get("type")
                    for inp in form.find_all(["input", "textarea"])
                    if (inp.get("type") or "").lower() not in ("hidden", "submit", "button")
                ]
                inputs = [i for i in inputs if i]
                if len(inputs) >= 2:
                    contact_forms.append({"page_url": page_url, "fields": inputs[:8]})

            # 3. Public Business Phone Numbers (avoid capturing leading 5-digit ZIP codes)
            for m in re.findall(r"(?:(?:\+\d{1,3}[\s.-])?(?:\(\d{3}\)|\b\d{3})[\s.-]\d{3}[\s.-]\d{4}\b|\+\d{1,3}[\s.-]\d[\d\s().-]{7,13}\d)", page_text):
                digits = re.sub(r"\D", "", m)
                if 10 <= len(digits) <= 13:
                    phones_found.add(m.strip())
        except Exception:
            continue

    # Filter & rank emails (named person > role > info@), verifying MX/domain deliverability
    valid_emails = []
    for e in emails_found:
        e_low = e.lower()
        if e_low.endswith((".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp")):
            continue
        if e_low.startswith(JUNK_EMAIL_PREFIXES):
            continue
        if domain_root in e_low and has_valid_mx_record(e):
            valid_emails.append(e)

    valid_emails.sort(
        key=lambda x: 1 if x.lower().startswith(("info@", "contact@", "office@", "support@", "inquiries@")) else 0
    )

    combined_text = " ".join(text_snippets)[:4000]
    best_phone = sorted(phones_found)[0] if phones_found else ""
    country_code, tz_name = detect_country_and_timezone(domain, combined_text, best_phone)
    window_info = evaluate_outreach_window(country_code, tz_name, combined_text)

    channels: Dict[str, Any] = {}
    if valid_emails:
        channels["email"] = valid_emails[0]
    if contact_forms:
        channels["contact_form"] = contact_forms[0]["page_url"]
    if linkedin_people:
        channels["linkedin"] = linkedin_people[0]
    elif linkedin_company:
        channels["linkedin"] = linkedin_company
    if best_phone:
        channels["phone"] = best_phone
    if other_enquiries:
        channels["other_public"] = other_enquiries[0]

    # Coordinated strategy: select best primary channel + non-simultaneous follow-up path
    if "email" in channels:
        primary_channel = "email"
        primary_value = channels["email"]
        alt_channel = "linkedin" if "linkedin" in channels else ("phone" if "phone" in channels else "contact_form")
    elif "contact_form" in channels:
        primary_channel = "contact_form"
        primary_value = channels["contact_form"]
        alt_channel = "linkedin" if "linkedin" in channels else "phone"
    elif "linkedin" in channels:
        primary_channel = "linkedin"
        primary_value = channels["linkedin"]
        alt_channel = "phone" if "phone" in channels else "none"
    elif "phone" in channels:
        primary_channel = "phone"
        primary_value = channels["phone"]
        alt_channel = "none"
    else:
        primary_channel = "none"
        primary_value = ""
        alt_channel = "none"

    strategy = {
        "step_1_primary": {"channel": primary_channel, "day_offset": 0, "mode": "auto_if_email_else_human_queue"},
        "step_2_followup": {"channel": primary_channel, "day_offset": 4, "rule": "Same thread only if no reply"},
        "step_3_escalation": {
            "channel": alt_channel,
            "day_offset": 9,
            "rule": "Alternative channel only if justified and permitted; never simultaneous",
        },
    }

    return {
        "domain": domain,
        "country_code": country_code,
        "timezone": tz_name,
        "business_hours": window_info["business_hours"],
        "window_info": window_info,
        "site_text": combined_text,
        "channels": channels,
        "primary_channel": primary_channel,
        "channel_value": primary_value,
        "outreach_strategy": strategy,
        "linkedin_people": linkedin_people,
        "linkedin_company": linkedin_company,
    }


def extract_text_without_thoughts(response: Any) -> str:
    """Extracts text parts from a GenAI response while stripping any internal thought parts."""
    candidates = getattr(response, "candidates", None)
    if candidates:
        clean_parts: List[str] = []
        for candidate in candidates:
            content = getattr(candidate, "content", None)
            for part in getattr(content, "parts", None) or []:
                if getattr(part, "thought", False):
                    continue
                text_val = getattr(part, "text", None)
                if text_val:
                    clean_parts.append(text_val)
        return "".join(clean_parts).strip()
    return (getattr(response, "text", None) or "").strip()


def ensure_opt_out_footer(text: str) -> str:
    clean = (text or "").strip()
    if not clean:
        return ""
    if "reply stop to opt out" not in clean.lower():
        clean = f"{clean}\n\nReply STOP to opt out."
    return clean


def is_clean_message(
    subject: str,
    body: str,
    min_words: int = 15,
    max_words: int = 105,
    require_opt_out: bool = False,
) -> bool:
    if not subject or not body:
        return False
    forbidden = [
        "draft 1", "draft 2", "word count", "final polish", "selection 1",
        "subject:", "body:", "reviewing", "self-correction", "checklist",
        "double-checking", "thinking", "thought process", "internal reasoning",
        "here is the json", "```", "http://", "https://", "www.",
        "[", "]", "<", ">", "*",
    ]
    combined = f"{subject} {body}".lower()
    if any(bad in combined for bad in forbidden):
        return False
    words = body.split()
    if len(words) < min_words or len(words) > max_words:
        return False
    if "priyanshu" not in body.lower():
        return False
    if require_opt_out and "reply stop to opt out" not in body.lower():
        return False
    return True


def parse_clean_research_json(raw_text: str) -> Dict[str, Any]:
    """Parses JSON from model output and enforces the anti-leak/anti-bracket/anti-link firewall."""
    json_match = re.search(r"\{.*\}", raw_text or "", re.DOTALL)
    if not json_match:
        return {}

    data = json.loads(json_match.group(0))
    subj = str(data.get("personalized_subject", "")).strip()
    body = ensure_opt_out_footer(str(data.get("personalized_message", "")))
    followup = ensure_opt_out_footer(str(data.get("followup_message", "")))
    alt_script = str(data.get("alt_channel_script", "")).strip()

    if not is_clean_message(subj, body, require_opt_out=True):
        return {}
    if followup and not is_clean_message(f"Re: {subj}", followup, min_words=20, max_words=90, require_opt_out=True):
        return {}

    return {
        "quality_score": int(data.get("quality_score", 60)),
        "suitability_explanation": str(data.get("suitability_explanation", "")).strip(),
        "operations_summary": str(data.get("operations_summary", "")).strip(),
        "identified_problem": str(data.get("identified_problem", "")).strip(),
        "service_match": str(data.get("service_match", "")).strip(),
        "contact_person": str(data.get("contact_person", "Managing Partner")).strip(),
        "contact_role": str(data.get("contact_role", "Practice Lead")).strip(),
        "personalized_subject": subj,
        "personalized_message": body,
        "followup_message": followup,
        "alt_channel_script": alt_script,
    }


def research_and_personalize(
    firm_name: str,
    channel_profile: Dict[str, Any],
    leads_context: str,
    max_attempts: int = 3,
    base_delay: float = 1.5,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Dict[str, Any]:
    """
    Performs deep company research & generates problem-matched, compliant outreach
    plus quality score and suitability rationale.
    """
    client = _get_genai_client()
    if client is None:
        return {}

    primary_channel = channel_profile["primary_channel"]
    channel_val = channel_profile["channel_value"]
    site_text = channel_profile["site_text"][:2200]

    greeting = "Hi Team,"
    if primary_channel == "email" and "@" in channel_val:
        prefix = channel_val.split("@")[0].lower()
        if prefix not in ("info", "contact", "office", "support", "hello", "inquiries", "houstonsupport"):
            greeting = f"Hi {prefix.capitalize()},"

    prompt = f"""
You are a B2B regulatory research analyst preparing a deeply researched, compliant outreach brief for Priyanshu.

Target Company: {firm_name}
Domain: {channel_profile['domain']}
Country / Timezone: {channel_profile['country_code']} ({channel_profile['timezone']})
Available Channels: {json.dumps(channel_profile['channels'])}
Selected Primary Channel: {primary_channel} ({channel_val})
Greeting to use: {greeting}

Public Website Research Excerpt:
{site_text}

Current Verified Regulatory Enforcement Leads:
{leads_context}

Return ONLY valid JSON with these exact keys:
- "quality_score": integer 1-100 (score high 75-95 if boutique consulting firm matching environmental/EHS/regulatory compliance; below 50 if irrelevant directory/university/megacorp)
- "suitability_explanation": 1-2 sentences explaining why this company is a strong prospect
- "operations_summary": 1-2 sentences describing their publicly visible services/operations
- "identified_problem": 1 sentence identifying a specific business/prospecting problem they face
- "service_match": 1 sentence matching Priyanshu's weekly verified regulatory enforcement intelligence feed to that problem
- "contact_person": named decision-maker if found in excerpt, otherwise "Managing Partner / Practice Lead"
- "contact_role": role title (e.g., "Principal Consultant" or "EHS Practice Lead")
- "personalized_subject": curiosity-driven subject under 52 chars, no brackets/asterisks
- "personalized_message": crisp 50-75 word plain-text outreach message (3 short paragraphs, name 2 real companies from the leads above, zero URLs/links, zero buzzwords, ask: "Mind if I send over this week's full list of 15+ TX enforcement targets with contacts?", sign off "Best,\\nPriyanshu", followed by a final single line: "Reply STOP to opt out.")
- "followup_message": 35-50 word polite Day-4 same-channel follow-up referencing the 2 facilities, signed "Best,\\nPriyanshu" + "Reply STOP to opt out."
- "alt_channel_script": 35-50 word compliant LinkedIn note or phone/contact-form opener if primary channel goes unanswered.
"""

    for model_name in ("gemini-3.5-flash-lite", "gemma-4-26b-a4b-it"):
        config_kwargs: Dict[str, Any] = {"temperature": 0.25}
        if "gemini" in model_name:
            config_kwargs["response_mime_type"] = "application/json"
        config = types.GenerateContentConfig(**config_kwargs)

        for attempt in range(max_attempts):
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=config,
                )
                raw_text = extract_text_without_thoughts(response)
                parsed = parse_clean_research_json(raw_text)
                if parsed:
                    return parsed
                break
            except Exception as e:
                print(f"[Researcher] {model_name} attempt {attempt + 1}/{max_attempts} error for {firm_name}: {e}")
                if attempt + 1 < max_attempts:
                    sleep_fn(base_delay * (2 ** attempt))

    return {}


def discover_qualified_prospects(
    known_domains: set,
    leads_context: str,
    target_pool_size: int = 12,
    target_markets: Optional[Sequence[str]] = None,
) -> List[Dict[str, Any]]:
    """Discovers, researches, scores, and sorts prospects by quality score descending."""
    active_markets = get_target_markets(target_markets)
    queries: List[str] = []
    for market in active_markets:
        queries.extend(MARKET_SEARCH_QUERIES.get(market, []))
    random.shuffle(queries)

    candidates: List[Dict[str, Any]] = []
    seen_this_run = set(known_domains)

    # Seed newly SSL-certified GCC business domains lawfully via crt.sh
    gcc_tlds: List[str] = []
    if "KW" in active_markets:
        gcc_tlds.append(".com.kw")
    if "OM" in active_markets:
        gcc_tlds.append(".com.om")

    seed_batches: List[List[Tuple[str, str]]] = []
    if gcc_tlds:
        seed_batches.append(discover_recent_crtsh_domains(tlds=gcc_tlds, max_domains=target_pool_size * 2))

    def _process_candidate_batch(results: List[Tuple[str, str]]) -> None:
        for url, raw_title in results:
            if len(candidates) >= target_pool_size:
                break
            domain = get_domain(url)
            if not is_valid_boutique_site(url, raw_title) or domain in seen_this_run:
                continue
            seen_this_run.add(domain)

            channel_profile = investigate_company_channels(url)
            if channel_profile["primary_channel"] == "none":
                continue

            firm_name = clean_firm_name(raw_title, domain)
            research = research_and_personalize(firm_name, channel_profile, leads_context)
            if not research or research.get("quality_score", 0) < 55:
                continue

            window = channel_profile["window_info"]
            candidates.append(
                {
                    "firm_name": firm_name,
                    "domain": domain,
                    "country_code": channel_profile["country_code"],
                    "timezone": channel_profile["timezone"],
                    "business_hours": channel_profile["business_hours"],
                    "quality_score": research["quality_score"],
                    "suitability_explanation": research["suitability_explanation"],
                    "operations_summary": research["operations_summary"],
                    "identified_problem": research["identified_problem"],
                    "service_match": research["service_match"],
                    "contact_person": research["contact_person"],
                    "contact_role": research["contact_role"],
                    "primary_channel": channel_profile["primary_channel"],
                    "channel_value": channel_profile["channel_value"],
                    "available_channels": channel_profile["channels"],
                    "outreach_strategy": channel_profile["outreach_strategy"],
                    "personalized_subject": research["personalized_subject"],
                    "personalized_message": research["personalized_message"],
                    "followup_message": research["followup_message"],
                    "alt_channel_script": research["alt_channel_script"],
                    "status": "QUALIFIED" if window["eligible_now"] else "SCHEDULED",
                    "next_eligible_utc": window["next_eligible_utc"],
                }
            )

    for batch in seed_batches:
        if len(candidates) >= target_pool_size:
            break
        _process_candidate_batch(batch)

    for query in queries:
        if len(candidates) >= target_pool_size:
            break
        results = search_candidate_urls(query)
        time.sleep(1.5)
        _process_candidate_batch(results)

    # Prioritize highest quality prospects first
    candidates.sort(key=lambda x: x["quality_score"], reverse=True)
    return candidates
