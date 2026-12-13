import re
from datetime import datetime, date, time, timedelta, timezone
from zoneinfo import ZoneInfo
from typing import Tuple, Optional, Dict

try:
    import holidays as pyholidays
except ImportError:
    pyholidays = None

# Country TLD / Name / Phone prefix -> (ISO2, Default Timezone, Weekend Days [0=Mon..6=Sun])
COUNTRY_PROFILES: Dict[str, Tuple[str, str, Tuple[int, ...]]] = {
    "US": ("US", "America/Chicago", (5, 6)),
    "CA": ("CA", "America/Toronto", (5, 6)),
    "GB": ("GB", "Europe/London", (5, 6)),
    "UK": ("GB", "Europe/London", (5, 6)),
    "DE": ("DE", "Europe/Berlin", (5, 6)),
    "FR": ("FR", "Europe/Paris", (5, 6)),
    "NL": ("NL", "Europe/Amsterdam", (5, 6)),
    "AU": ("AU", "Australia/Sydney", (5, 6)),
    "NZ": ("NZ", "Pacific/Auckland", (5, 6)),
    "SG": ("SG", "Asia/Singapore", (5, 6)),
    "IN": ("IN", "Asia/Kolkata", (5, 6)),
    "AE": ("AE", "Asia/Dubai", (5, 6)),
    "SA": ("SA", "Asia/Riyadh", (4, 5)),  # Saudi Arabia: Fri-Sat weekend
    "KW": ("KW", "Asia/Kuwait", (4, 5)),  # Kuwait: Fri-Sat weekend
    "OM": ("OM", "Asia/Muscat", (4, 5)),  # Oman: Fri-Sat weekend
    "BH": ("BH", "Asia/Bahrain", (4, 5)),  # Bahrain: Fri-Sat weekend
    "QA": ("QA", "Asia/Qatar", (4, 5)),   # Qatar: Fri-Sat weekend
    "ZA": ("ZA", "Africa/Johannesburg", (5, 6)),
    "MX": ("MX", "America/Mexico_City", (5, 6)),
    "BR": ("BR", "America/Sao_Paulo", (5, 6)),
}

US_STATE_TIMEZONES = {
    "NY": "America/New_York", "NJ": "America/New_York", "PA": "America/New_York",
    "FL": "America/New_York", "GA": "America/New_York", "NC": "America/New_York",
    "SC": "America/New_York", "VA": "America/New_York", "MA": "America/New_York",
    "OH": "America/New_York", "MI": "America/New_York", "MD": "America/New_York",
    "TX": "America/Chicago", "IL": "America/Chicago", "LA": "America/Chicago",
    "OK": "America/Chicago", "MN": "America/Chicago", "WI": "America/Chicago",
    "MO": "America/Chicago", "AL": "America/Chicago", "TN": "America/Chicago",
    "CO": "America/Denver", "AZ": "America/Phoenix", "UT": "America/Denver",
    "NM": "America/Denver", "WY": "America/Denver", "MT": "America/Denver",
    "CA": "America/Los_Angeles", "WA": "America/Los_Angeles", "OR": "America/Los_Angeles",
    "NV": "America/Los_Angeles",
}

TLD_TO_COUNTRY = {
    ".uk": "GB", ".co.uk": "GB", ".ca": "CA", ".de": "DE", ".fr": "FR",
    ".nl": "NL", ".au": "AU", ".com.au": "AU", ".nz": "NZ", ".sg": "SG",
    ".in": "IN", ".co.in": "IN", ".ae": "AE", ".sa": "SA",
    ".kw": "KW", ".com.kw": "KW", ".om": "OM", ".com.om": "OM",
    ".bh": "BH", ".com.bh": "BH", ".qa": "QA", ".com.qa": "QA",
    ".za": "ZA", ".mx": "MX", ".br": "BR", ".us": "US",
}

# Fallback fixed public holidays (MM-DD) when `holidays` package is unavailable
FALLBACK_HOLIDAYS = {
    "US": {"01-01", "06-19", "07-04", "11-11", "12-25"},
    "GB": {"01-01", "12-25", "12-26"},
    "CA": {"01-01", "07-01", "09-30", "11-11", "12-25", "12-26"},
    "DE": {"01-01", "05-01", "10-03", "12-25", "12-26"},
    "AU": {"01-01", "01-26", "04-25", "12-25", "12-26"},
    "IN": {"01-26", "08-15", "10-02", "12-25"},
    "AE": {"01-01", "12-02", "12-03"},
    "KW": {"01-01", "02-25", "02-26"},
    "OM": {"01-01", "11-18", "11-19"},
    "BH": {"01-01", "05-01", "12-16", "12-17"},
    "QA": {"12-18"},
}


def detect_country_and_timezone(
    domain: str,
    site_text: str = "",
    phone: str = "",
    explicit_country: str = "",
) -> Tuple[str, str]:
    """Identifies target company's country and local IANA timezone."""
    if explicit_country and explicit_country.upper() in COUNTRY_PROFILES:
        iso, tz, _ = COUNTRY_PROFILES[explicit_country.upper()]
        return iso, tz

    dom_low = domain.lower()
    for suffix, iso in sorted(TLD_TO_COUNTRY.items(), key=lambda x: -len(x[0])):
        if dom_low.endswith(suffix):
            _, tz, _ = COUNTRY_PROFILES[iso]
            return iso, tz

    clean_phone = re.sub(r"[^\d+]", "", phone or "")
    phone_prefixes = [
        ("+44", "GB"), ("+49", "DE"), ("+33", "FR"), ("+31", "NL"),
        ("+61", "AU"), ("+64", "NZ"), ("+65", "SG"), ("+91", "IN"),
        ("+971", "AE"), ("+966", "SA"), ("+965", "KW"), ("+968", "OM"),
        ("+973", "BH"), ("+974", "QA"), ("+27", "ZA"), ("+52", "MX"), ("+55", "BR"),
    ]
    for pref, iso in phone_prefixes:
        if clean_phone.startswith(pref):
            _, tz, _ = COUNTRY_PROFILES[iso]
            return iso, tz

    text_up = f" {site_text} "
    # Check US state abbreviations + ZIP code patterns (e.g., "Houston, TX 77002")
    m_us = re.search(r",\s*([A-Z]{2})\s+\d{5}\b", text_up)
    if m_us and m_us.group(1) in US_STATE_TIMEZONES:
        return "US", US_STATE_TIMEZONES[m_us.group(1)]

    country_keywords = [
        ("UNITED KINGDOM", "GB"), ("LONDON, UK", "GB"), ("MANCHESTER", "GB"),
        ("TORONTO", "CA"), ("VANCOUVER", "CA"), ("CALGARY", "CA"), ("ONTARIO", "CA"),
        ("GERMANY", "DE"), ("BERLIN", "DE"), ("MUNICH", "DE"), ("FRANKFURT", "DE"),
        ("SYDNEY", "AU"), ("MELBOURNE", "AU"), ("BRISBANE", "AU"), ("PERTH", "AU"),
        ("DUBAI", "AE"), ("ABU DHABI", "AE"), ("SINGAPORE", "SG"),
        ("KUWAIT CITY", "KW"), ("SHUWAIKH", "KW"), ("KUWAIT", "KW"),
        ("MUSCAT", "OM"), ("SOHAR", "OM"), ("DUQM", "OM"), ("SALALAH", "OM"), ("OMAN", "OM"),
        ("MANAMA", "BH"), ("BAHRAIN", "BH"),
        ("DOHA", "QA"), ("QATAR", "QA"),
        ("BENGALURU", "IN"), ("MUMBAI", "IN"), ("NEW DELHI", "IN"), ("HYDERABAD", "IN"),
    ]
    upper_full = text_up.upper()
    for kw, iso in country_keywords:
        if kw in upper_full:
            _, tz, _ = COUNTRY_PROFILES[iso]
            return iso, tz

    # Default to US Central (Texas / North America)
    return "US", "America/Chicago"


def parse_business_hours(site_text: str) -> Tuple[time, time, str]:
    """
    Extracts company-specific operating hours from website text if stated,
    otherwise returns conservative B2B hours (08:30 - 16:30).
    """
    m = re.search(
        r"(\d{1,2})(?::(\d{2}))?\s*(am|a\.m\.)\s*(?:-|to|–)\s*(\d{1,2})(?::(\d{2}))?\s*(pm|p\.m\.)",
        site_text,
        re.IGNORECASE,
    )
    if m:
        start_h = int(m.group(1))
        start_m = int(m.group(2) or 0)
        end_h = int(m.group(4))
        end_m = int(m.group(5) or 0)
        if start_h == 12:
            start_h = 0
        if end_h < 12:
            end_h += 12
        # Add 15-minute buffer inside their window
        open_t = time(max(7, min(11, start_h)), start_m)
        close_t = time(max(14, min(19, end_h)), end_m)
        label = f"{open_t.strftime('%H:%M')}-{close_t.strftime('%H:%M')}"
        return open_t, close_t, label

    return time(8, 30), time(16, 30), "08:30-16:30"


def is_public_holiday(country_code: str, local_d: date) -> Tuple[bool, str]:
    iso = country_code.upper()
    if pyholidays is not None:
        try:
            country_hols = pyholidays.country_holidays(iso, years=[local_d.year])
            if local_d in country_hols:
                return True, str(country_hols.get(local_d))
            return False, ""
        except Exception:
            pass

    mm_dd = local_d.strftime("%m-%d")
    if mm_dd in FALLBACK_HOLIDAYS.get(iso, set()):
        return True, f"Public Holiday ({mm_dd})"
    return False, ""


def is_company_closed_notice(site_text: str) -> bool:
    low = site_text.lower()
    closed_markers = (
        "temporarily closed",
        "permanently closed",
        "office is closed for the holidays",
        "closed until further notice",
    )
    return any(marker in low for marker in closed_markers)


def evaluate_outreach_window(
    country_code: str,
    tz_name: str,
    site_text: str = "",
    now_utc: Optional[datetime] = None,
) -> Dict[str, object]:
    """
    Checks whether the company is open right now in its local timezone,
    accounting for weekends, public holidays, closed notices, and business hours.
    """
    if now_utc is None:
        now_utc = datetime.now(timezone.utc)
    elif now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)

    tz = ZoneInfo(tz_name)
    local_dt = now_utc.astimezone(tz)
    local_d = local_dt.date()
    local_t = local_dt.time()

    _, _, weekend_days = COUNTRY_PROFILES.get(country_code.upper(), ("US", tz_name, (5, 6)))
    open_t, close_t, hours_label = parse_business_hours(site_text)

    if is_company_closed_notice(site_text):
        next_dt = _next_business_open(local_dt + timedelta(days=1), country_code, weekend_days, open_t)
        return {
            "eligible_now": False,
            "reason": "Company website displays a closed notice",
            "local_date": local_d.isoformat(),
            "local_time": local_dt.strftime("%Y-%m-%d %H:%M %Z"),
            "business_hours": hours_label,
            "next_eligible_utc": next_dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }

    is_hol, hol_name = is_public_holiday(country_code, local_d)
    if local_d.weekday() in weekend_days or is_hol:
        reason = f"Public holiday ({hol_name})" if is_hol else "Local weekend"
        next_dt = _next_business_open(local_dt + timedelta(days=1), country_code, weekend_days, open_t)
        return {
            "eligible_now": False,
            "reason": reason,
            "local_date": local_d.isoformat(),
            "local_time": local_dt.strftime("%Y-%m-%d %H:%M %Z"),
            "business_hours": hours_label,
            "next_eligible_utc": next_dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }

    if local_t < open_t:
        same_day_open = datetime.combine(local_d, open_t, tzinfo=tz)
        return {
            "eligible_now": False,
            "reason": f"Before local business hours ({hours_label})",
            "local_date": local_d.isoformat(),
            "local_time": local_dt.strftime("%Y-%m-%d %H:%M %Z"),
            "business_hours": hours_label,
            "next_eligible_utc": same_day_open.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }

    if local_t > close_t:
        next_dt = _next_business_open(local_dt + timedelta(days=1), country_code, weekend_days, open_t)
        return {
            "eligible_now": False,
            "reason": f"After local business hours ({hours_label})",
            "local_date": local_d.isoformat(),
            "local_time": local_dt.strftime("%Y-%m-%d %H:%M %Z"),
            "business_hours": hours_label,
            "next_eligible_utc": next_dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }

    return {
        "eligible_now": True,
        "reason": "Within local business hours on active working day",
        "local_date": local_d.isoformat(),
        "local_time": local_dt.strftime("%Y-%m-%d %H:%M %Z"),
        "business_hours": hours_label,
        "next_eligible_utc": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def _next_business_open(
    candidate_dt: datetime, country_code: str, weekend_days: Tuple[int, ...], open_t: time
) -> datetime:
    tz = candidate_dt.tzinfo
    d = candidate_dt.date()
    for _ in range(14):
        is_hol, _ = is_public_holiday(country_code, d)
        if d.weekday() not in weekend_days and not is_hol:
            return datetime.combine(d, open_t, tzinfo=tz)
        d += timedelta(days=1)
    return datetime.combine(d, open_t, tzinfo=tz)


def next_business_days_utc(
    country_code: str, tz_name: str, business_days_ahead: int, base_utc: Optional[datetime] = None
) -> str:
    """Computes an exact future local business-day timestamp in UTC for follow-ups."""
    if base_utc is None:
        base_utc = datetime.now(timezone.utc)
    tz = ZoneInfo(tz_name)
    local_dt = base_utc.astimezone(tz)
    _, _, weekend_days = COUNTRY_PROFILES.get(country_code.upper(), ("US", tz_name, (5, 6)))

    d = local_dt.date()
    counted = 0
    while counted < business_days_ahead:
        d += timedelta(days=1)
        is_hol, _ = is_public_holiday(country_code, d)
        if d.weekday() not in weekend_days and not is_hol:
            counted += 1

    target_local = datetime.combine(d, time(9, 30), tzinfo=tz)
    return target_local.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
