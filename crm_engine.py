import os
import re
import csv
import json
import hmac
import sqlite3
from datetime import datetime, timezone
from typing import Optional, Dict, Any, List, Tuple

DB_FILE = os.environ.get("CRM_DB_FILE", "crm_state.db")
BACKUP_FILE = os.environ.get("CRM_BACKUP_FILE", "crm_state_backup.json")
AUTH_TOKEN = os.environ.get("COMMAND_AUTH_TOKEN", "").strip()

DEFAULT_DAILY_LIMIT = 10
HARD_MAX_DAILY_LIMIT = 15
DEFAULT_PAUSE_THRESHOLD = 40
DEFAULT_HARD_TARGET = 50

VALID_STATES = {
    "ACTIVE",
    "PAUSED_MANUAL",
    "PAUSED_TARGET_40",
    "STOPPED_ALL",
    "HARD_STOP_50",
}


class CRMEngine:
    def __init__(
        self,
        db_path: Optional[str] = None,
        backup_path: Optional[str] = None,
        sent_csv_path: Optional[str] = None,
        hunted_csv_path: Optional[str] = None,
    ):
        self.db_path = db_path if db_path is not None else (os.environ.get("CRM_DB_FILE", "").strip() or DB_FILE)
        self.backup_path = (
            backup_path if backup_path is not None else (os.environ.get("CRM_BACKUP_FILE", "").strip() or BACKUP_FILE)
        )
        base_dir = os.path.dirname(os.path.abspath(self.db_path))
        self.sent_csv_path = (
            sent_csv_path if sent_csv_path is not None else os.path.join(base_dir, "sent_clients.csv")
        )
        self.hunted_csv_path = (
            hunted_csv_path if hunted_csv_path is not None else os.path.join(base_dir, "hunted_clients.csv")
        )
        self.dashboard_path = os.path.join(base_dir, "DASHBOARD.md")
        self._init_db()
        self._restore_if_empty()
        self.migrate_legacy_csvs()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_db(self) -> None:
        conn = self._connect()
        try:
            # executescript manages its own implicit commit in Python sqlite3
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS system_state (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    campaign_state TEXT NOT NULL DEFAULT 'ACTIVE',
                    daily_limit INTEGER NOT NULL DEFAULT 10,
                    pause_threshold INTEGER NOT NULL DEFAULT 40,
                    hard_target INTEGER NOT NULL DEFAULT 50,
                    last_reason TEXT DEFAULT '',
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS companies (
                    company_uid TEXT PRIMARY KEY,
                    firm_name TEXT NOT NULL,
                    domain TEXT NOT NULL UNIQUE,
                    country_code TEXT DEFAULT 'US',
                    timezone TEXT DEFAULT 'America/Chicago',
                    business_hours TEXT DEFAULT '08:30-16:30',
                    quality_score INTEGER DEFAULT 50,
                    suitability_explanation TEXT DEFAULT '',
                    operations_summary TEXT DEFAULT '',
                    identified_problem TEXT DEFAULT '',
                    service_match TEXT DEFAULT '',
                    contact_person TEXT DEFAULT '',
                    contact_role TEXT DEFAULT '',
                    primary_channel TEXT DEFAULT 'email',
                    channel_value TEXT DEFAULT '',
                    available_channels_json TEXT DEFAULT '{}',
                    outreach_strategy_json TEXT DEFAULT '{}',
                    personalized_subject TEXT DEFAULT '',
                    personalized_message TEXT DEFAULT '',
                    followup_message TEXT DEFAULT '',
                    alt_channel_script TEXT DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'QUALIFIED',
                    next_eligible_utc TEXT DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS daily_prospect_log (
                    local_date TEXT NOT NULL,
                    company_uid TEXT NOT NULL,
                    channel_used TEXT NOT NULL,
                    recorded_at_utc TEXT NOT NULL,
                    PRIMARY KEY (local_date, company_uid)
                );

                CREATE TABLE IF NOT EXISTS outreach_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    company_uid TEXT NOT NULL,
                    step_number INTEGER NOT NULL,
                    channel TEXT NOT NULL,
                    subject TEXT DEFAULT '',
                    message_body TEXT NOT NULL,
                    delivery_status TEXT NOT NULL,
                    sent_at_utc TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS channel_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    company_uid TEXT NOT NULL,
                    channel TEXT NOT NULL,
                    action_type TEXT NOT NULL,
                    details TEXT DEFAULT '',
                    created_at_utc TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS followup_schedule (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    company_uid TEXT NOT NULL,
                    step_number INTEGER NOT NULL,
                    channel TEXT NOT NULL,
                    scheduled_for_utc TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'PENDING',
                    created_at_utc TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS replies (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    company_uid TEXT DEFAULT '',
                    sender_email TEXT NOT NULL,
                    subject TEXT DEFAULT '',
                    snippet TEXT DEFAULT '',
                    classification TEXT NOT NULL,
                    is_existing_client INTEGER NOT NULL DEFAULT 0,
                    received_at_utc TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS opt_outs (
                    identifier TEXT PRIMARY KEY,
                    company_uid TEXT DEFAULT '',
                    reason TEXT DEFAULT '',
                    recorded_at_utc TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS confirmed_clients (
                    company_uid TEXT PRIMARY KEY,
                    firm_name TEXT NOT NULL,
                    domain TEXT NOT NULL UNIQUE,
                    agreement_reference TEXT NOT NULL,
                    monthly_revenue REAL NOT NULL DEFAULT 0.0,
                    confirmed_at_utc TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS daily_api_usage (
                    usage_date TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    calls_count INTEGER NOT NULL DEFAULT 0,
                    errors_count INTEGER NOT NULL DEFAULT 0,
                    updated_at_utc TEXT NOT NULL,
                    PRIMARY KEY (usage_date, provider)
                );

                CREATE TABLE IF NOT EXISTS command_audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    command_text TEXT NOT NULL,
                    authorized INTEGER NOT NULL,
                    result_message TEXT NOT NULL,
                    executed_at_utc TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS schema_migrations (
                    migration_name TEXT PRIMARY KEY,
                    applied_at_utc TEXT NOT NULL
                );
                """
            )
            # Idempotent ALTER TABLE migrations for existing SQLite databases
            existing_company_cols = {
                r["name"] for r in conn.execute("PRAGMA table_info(companies);").fetchall()
            }
            company_migrations = [
                ("country_code", "TEXT DEFAULT 'US'"),
                ("timezone", "TEXT DEFAULT 'America/Chicago'"),
                ("business_hours", "TEXT DEFAULT '08:30-16:30'"),
                ("quality_score", "INTEGER DEFAULT 50"),
                ("primary_channel", "TEXT DEFAULT 'email'"),
                ("channel_value", "TEXT DEFAULT ''"),
                ("personalized_subject", "TEXT DEFAULT ''"),
                ("personalized_message", "TEXT DEFAULT ''"),
                ("followup_message", "TEXT DEFAULT ''"),
                ("alt_channel_script", "TEXT DEFAULT ''"),
                ("industry", "TEXT DEFAULT ''"),
                ("contact_source", "TEXT DEFAULT ''"),
                ("last_contact_date", "TEXT DEFAULT ''"),
                ("reply_status", "TEXT DEFAULT 'NONE'"),
                ("sales_status", "TEXT DEFAULT 'PROSPECT'"),
                ("revenue_generated", "REAL NOT NULL DEFAULT 0.0"),
            ]
            for col_name, col_def in company_migrations:
                if col_name not in existing_company_cols:
                    conn.execute(f"ALTER TABLE companies ADD COLUMN {col_name} {col_def};")

            existing_confirmed_cols = {
                r["name"] for r in conn.execute("PRAGMA table_info(confirmed_clients);").fetchall()
            }
            if "monthly_revenue" not in existing_confirmed_cols:
                conn.execute("ALTER TABLE confirmed_clients ADD COLUMN monthly_revenue REAL NOT NULL DEFAULT 0.0;")

            now = self._now_utc()
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                INSERT OR IGNORE INTO system_state
                (id, campaign_state, daily_limit, pause_threshold, hard_target, last_reason, updated_at)
                VALUES (1, 'ACTIVE', ?, ?, ?, 'Initialized', ?);
                """,
                (DEFAULT_DAILY_LIMIT, DEFAULT_PAUSE_THRESHOLD, DEFAULT_HARD_TARGET, now),
            )
            if conn.in_transaction:
                conn.execute("COMMIT;")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    @staticmethod
    def _now_utc() -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    @staticmethod
    def canonical_uid(domain_or_url: str) -> str:
        clean = domain_or_url.strip().lower()
        clean = re.sub(r"^https?://", "", clean)
        clean = clean.split("/")[0].split("?")[0]
        clean = re.sub(r"^www\.", "", clean)
        return clean

    def export_backup(self) -> None:
        conn = self._connect()
        try:
            state = dict(conn.execute("SELECT * FROM system_state WHERE id = 1").fetchone())
            confirmed = [dict(r) for r in conn.execute("SELECT * FROM confirmed_clients").fetchall()]
            opt_outs = [dict(r) for r in conn.execute("SELECT * FROM opt_outs").fetchall()]
            companies = [dict(r) for r in conn.execute("SELECT * FROM companies").fetchall()]
            daily_log = [dict(r) for r in conn.execute("SELECT * FROM daily_prospect_log").fetchall()]
            outreach = [dict(r) for r in conn.execute("SELECT * FROM outreach_history").fetchall()]
            followups = [dict(r) for r in conn.execute("SELECT * FROM followup_schedule").fetchall()]
            replies = [dict(r) for r in conn.execute("SELECT * FROM replies").fetchall()]
            api_usage = [dict(r) for r in conn.execute("SELECT * FROM daily_api_usage").fetchall()]
            migrations = [dict(r) for r in conn.execute("SELECT * FROM schema_migrations").fetchall()]

            payload = {
                "exported_at_utc": self._now_utc(),
                "system_state": state,
                "confirmed_clients": confirmed,
                "opt_outs": opt_outs,
                "companies": companies,
                "daily_prospect_log": daily_log,
                "outreach_history": outreach,
                "followup_schedule": followups,
                "replies": replies,
                "daily_api_usage": api_usage,
                "schema_migrations": migrations,
            }
            tmp_file = f"{self.backup_path}.tmp"
            with open(tmp_file, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2, ensure_ascii=False)
            os.replace(tmp_file, self.backup_path)
        finally:
            conn.close()

    def _restore_if_empty(self) -> None:
        if not os.path.exists(self.backup_path):
            return
        conn = self._connect()
        try:
            company_count = conn.execute("SELECT COUNT(*) FROM companies").fetchone()[0]
            confirmed_count = conn.execute("SELECT COUNT(*) FROM confirmed_clients").fetchone()[0]
            state_row = conn.execute("SELECT * FROM system_state WHERE id = 1").fetchone()
            if company_count > 0 or confirmed_count > 0 or state_row["campaign_state"] != "ACTIVE":
                return

            with open(self.backup_path, "r", encoding="utf-8") as f:
                data = json.load(f)

            conn.execute("BEGIN IMMEDIATE;")
            st = data.get("system_state", {})
            if st:
                conn.execute(
                    """
                    UPDATE system_state
                    SET campaign_state = ?, daily_limit = ?, pause_threshold = ?,
                        hard_target = ?, last_reason = ?, updated_at = ?
                    WHERE id = 1;
                    """,
                    (
                        st.get("campaign_state", "ACTIVE"),
                        min(int(st.get("daily_limit", DEFAULT_DAILY_LIMIT)), HARD_MAX_DAILY_LIMIT),
                        int(st.get("pause_threshold", DEFAULT_PAUSE_THRESHOLD)),
                        int(st.get("hard_target", DEFAULT_HARD_TARGET)),
                        st.get("last_reason", "Restored from backup"),
                        st.get("updated_at", self._now_utc()),
                    ),
                )
            for c in data.get("confirmed_clients", []):
                conn.execute(
                    """
                    INSERT OR IGNORE INTO confirmed_clients
                    (company_uid, firm_name, domain, agreement_reference, monthly_revenue, confirmed_at_utc)
                    VALUES (?, ?, ?, ?, ?, ?);
                    """,
                    (
                        c["company_uid"],
                        c["firm_name"],
                        c["domain"],
                        c["agreement_reference"],
                        float(c.get("monthly_revenue", 0.0)),
                        c["confirmed_at_utc"],
                    ),
                )
            for o in data.get("opt_outs", []):
                conn.execute(
                    """
                    INSERT OR IGNORE INTO opt_outs (identifier, company_uid, reason, recorded_at_utc)
                    VALUES (?, ?, ?, ?);
                    """,
                    (o["identifier"], o.get("company_uid", ""), o.get("reason", ""), o["recorded_at_utc"]),
                )
            for comp in data.get("companies", []):
                cols = list(comp.keys())
                placeholders = ", ".join(["?"] * len(cols))
                conn.execute(
                    f"INSERT OR IGNORE INTO companies ({', '.join(cols)}) VALUES ({placeholders});",
                    [comp[k] for k in cols],
                )
            for d in data.get("daily_prospect_log", []):
                conn.execute(
                    """
                    INSERT OR IGNORE INTO daily_prospect_log
                    (local_date, company_uid, channel_used, recorded_at_utc)
                    VALUES (?, ?, ?, ?);
                    """,
                    (d["local_date"], d["company_uid"], d["channel_used"], d["recorded_at_utc"]),
                )
            for fu in data.get("followup_schedule", []):
                conn.execute(
                    """
                    INSERT OR IGNORE INTO followup_schedule
                    (id, company_uid, step_number, channel, scheduled_for_utc, status, created_at_utc)
                    VALUES (?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        fu["id"],
                        fu["company_uid"],
                        fu["step_number"],
                        fu["channel"],
                        fu["scheduled_for_utc"],
                        fu["status"],
                        fu["created_at_utc"],
                    ),
                )
            for oh in data.get("outreach_history", []):
                conn.execute(
                    """
                    INSERT OR IGNORE INTO outreach_history
                    (id, company_uid, step_number, channel, subject, message_body, delivery_status, sent_at_utc)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        oh["id"],
                        oh["company_uid"],
                        oh["step_number"],
                        oh["channel"],
                        oh.get("subject", ""),
                        oh["message_body"],
                        oh["delivery_status"],
                        oh["sent_at_utc"],
                    ),
                )
            for rp in data.get("replies", []):
                conn.execute(
                    """
                    INSERT OR IGNORE INTO replies
                    (id, company_uid, sender_email, subject, snippet, classification, is_existing_client, received_at_utc)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        rp["id"],
                        rp.get("company_uid", ""),
                        rp["sender_email"],
                        rp.get("subject", ""),
                        rp.get("snippet", ""),
                        rp["classification"],
                        rp.get("is_existing_client", 0),
                        rp["received_at_utc"],
                    ),
                )
            for mig in data.get("schema_migrations", []):
                conn.execute(
                    "INSERT OR IGNORE INTO schema_migrations (migration_name, applied_at_utc) VALUES (?, ?);",
                    (mig["migration_name"], mig["applied_at_utc"]),
                )
            for api_row in data.get("daily_api_usage", []):
                conn.execute(
                    """
                    INSERT OR IGNORE INTO daily_api_usage
                    (usage_date, provider, calls_count, errors_count, updated_at_utc)
                    VALUES (?, ?, ?, ?, ?);
                    """,
                    (
                        api_row["usage_date"],
                        api_row["provider"],
                        int(api_row.get("calls_count", 0)),
                        int(api_row.get("errors_count", 0)),
                        api_row["updated_at_utc"],
                    ),
                )
            if conn.in_transaction:
                conn.execute("COMMIT;")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def _extract_csv_domain(self, row: Dict[str, str]) -> str:
        for key in ("Company_UID", "company_uid", "Domain", "domain", "Website", "website", "Email", "email"):
            raw = (row.get(key) or "").strip()
            if not raw:
                continue
            if "@" in raw:
                raw = raw.split("@")[-1]
            uid = self.canonical_uid(raw)
            if uid and "." in uid:
                return uid
        return ""

    def _ingest_csv_files(
        self,
        conn: sqlite3.Connection,
        sent_path: Optional[str],
        hunted_path: Optional[str],
        now: str,
    ) -> int:
        imported = 0
        if sent_path and os.path.exists(sent_path):
            with open(sent_path, "r", encoding="utf-8", errors="replace", newline="") as f:
                for row in csv.DictReader(f):
                    uid = self._extract_csv_domain(row)
                    if not uid:
                        continue
                    channel = (row.get("Channel") or row.get("channel") or "email").strip().lower() or "email"
                    sent_at = (row.get("Sent_At_UTC") or row.get("sent_at_utc") or now).strip() or now
                    cur = conn.execute(
                        """
                        INSERT OR IGNORE INTO companies (
                            company_uid, firm_name, domain, primary_channel,
                            status, next_eligible_utc, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, 'CONTACTED', ?, ?, ?);
                        """,
                        (uid, uid, uid, channel, sent_at, sent_at, now),
                    )
                    if cur.rowcount > 0:
                        imported += 1
                    else:
                        upd = conn.execute(
                            """
                            UPDATE companies
                            SET status = 'CONTACTED', updated_at = ?
                            WHERE company_uid = ? AND status IN ('QUALIFIED', 'SCHEDULED', 'SKIPPED');
                            """,
                            (now, uid),
                        )
                        if upd.rowcount > 0:
                            imported += 1

        if hunted_path and os.path.exists(hunted_path):
            with open(hunted_path, "r", encoding="utf-8", errors="replace", newline="") as f:
                for row in csv.DictReader(f):
                    uid = self._extract_csv_domain(row)
                    if not uid:
                        continue
                    raw_status = (row.get("Status") or row.get("status") or "").strip().upper()
                    if raw_status in ("CONTACTED", "SENT"):
                        mapped_status = "CONTACTED"
                    elif raw_status == "OPTED_OUT":
                        mapped_status = "OPTED_OUT"
                    elif raw_status == "CONFIRMED_CLIENT":
                        mapped_status = "CONFIRMED_CLIENT"
                    else:
                        mapped_status = "SKIPPED"

                    firm_name = (row.get("Firm_Name") or row.get("firm_name") or uid).strip() or uid
                    country = (row.get("Country") or row.get("country_code") or "US").strip() or "US"
                    tz = (row.get("Timezone") or row.get("timezone") or "America/Chicago").strip() or "America/Chicago"
                    try:
                        q_score = int(float(row.get("Quality_Score") or row.get("quality_score") or 60))
                    except ValueError:
                        q_score = 60
                    p_channel = (row.get("Primary_Channel") or row.get("primary_channel") or "email").strip() or "email"
                    c_val = (row.get("Channel_Value") or row.get("channel_value") or "").strip()
                    c_person = (row.get("Contact_Person") or row.get("contact_person") or "").strip()
                    next_elig = (row.get("Next_Eligible_UTC") or row.get("next_eligible_utc") or now).strip() or now

                    cur = conn.execute(
                        """
                        INSERT OR IGNORE INTO companies (
                            company_uid, firm_name, domain, country_code, timezone,
                            quality_score, primary_channel, channel_value, contact_person,
                            status, next_eligible_utc, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                        """,
                        (
                            uid, firm_name, uid, country, tz, q_score,
                            p_channel, c_val, c_person, mapped_status, next_elig, now, now,
                        ),
                    )
                    if cur.rowcount > 0:
                        imported += 1

        return imported

    def import_legacy_csv_domains(
        self,
        sent_csv: Optional[str] = None,
        hunted_csv: Optional[str] = None,
    ) -> int:
        """
        Idempotently imports historical domains from sent_clients.csv and hunted_clients.csv
        into crm_state.db so previously contacted/hunted domains are never re-inserted or emailed.
        """
        sent_path = sent_csv if sent_csv is not None else self.sent_csv_path
        hunted_path = hunted_csv if hunted_csv is not None else self.hunted_csv_path
        conn = self._connect()
        now = self._now_utc()
        imported = 0
        try:
            conn.execute("BEGIN IMMEDIATE;")
            imported = self._ingest_csv_files(conn, sent_path, hunted_path, now)
            if conn.in_transaction:
                conn.execute("COMMIT;")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

        if imported > 0:
            self.export_backup()
        return imported

    def migrate_legacy_csvs(self) -> int:
        """
        One-time migration guard: imports historical domains from sent_clients.csv
        and hunted_clients.csv into crm_state.db so previously contacted/hunted
        companies are never emailed again.
        """
        migration_key = "legacy_csv_v1"
        conn = self._connect()
        imported = 0
        now = self._now_utc()
        try:
            already = conn.execute(
                "SELECT 1 FROM schema_migrations WHERE migration_name = ?",
                (migration_key,),
            ).fetchone()
            if already:
                return 0

            conn.execute("BEGIN IMMEDIATE;")
            imported = self._ingest_csv_files(conn, self.sent_csv_path, self.hunted_csv_path, now)
            conn.execute(
                "INSERT OR IGNORE INTO schema_migrations (migration_name, applied_at_utc) VALUES (?, ?);",
                (migration_key, now),
            )
            if conn.in_transaction:
                conn.execute("COMMIT;")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

        if imported > 0:
            self.export_backup()
        return imported

    def mark_followup_status(self, fu_id: int, status: str) -> None:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute("UPDATE followup_schedule SET status = ? WHERE id = ?;", (status, fu_id))
            if conn.in_transaction:
                conn.execute("COMMIT;")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()
        self.export_backup()

    def update_company_status(
        self, company_uid: str, status: str, next_eligible_utc: Optional[str] = None
    ) -> None:
        uid = self.canonical_uid(company_uid)
        now = self._now_utc()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            if next_eligible_utc is not None:
                conn.execute(
                    "UPDATE companies SET status = ?, next_eligible_utc = ?, updated_at = ? WHERE company_uid = ?;",
                    (status, next_eligible_utc, now, uid),
                )
            else:
                conn.execute(
                    "UPDATE companies SET status = ?, updated_at = ? WHERE company_uid = ?;",
                    (status, now, uid),
                )
            if conn.in_transaction:
                conn.execute("COMMIT;")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()
        self.export_backup()

    def get_state(self) -> Dict[str, Any]:
        conn = self._connect()
        try:
            st = dict(conn.execute("SELECT * FROM system_state WHERE id = 1").fetchone())
            st["confirmed_clients_count"] = conn.execute("SELECT COUNT(*) FROM confirmed_clients").fetchone()[0]
            st["total_companies_tracked"] = conn.execute("SELECT COUNT(*) FROM companies").fetchone()[0]
            st["pending_prospects"] = conn.execute(
                "SELECT COUNT(*) FROM companies WHERE status IN ('QUALIFIED', 'SCHEDULED')"
            ).fetchone()[0]
            st["contacted_prospects"] = conn.execute(
                "SELECT COUNT(*) FROM companies WHERE status = 'CONTACTED'"
            ).fetchone()[0]
            st["pending_followups"] = conn.execute(
                "SELECT COUNT(*) FROM followup_schedule WHERE status = 'PENDING'"
            ).fetchone()[0]
            st["opt_out_count"] = conn.execute("SELECT COUNT(*) FROM opt_outs").fetchone()[0]
            st["replied_prospects"] = conn.execute(
                "SELECT COUNT(*) FROM companies WHERE status = 'REPLIED' OR reply_status = 'REPLIED'"
            ).fetchone()[0]
            cc_mrr = float(
                conn.execute("SELECT COALESCE(SUM(monthly_revenue), 0.0) FROM confirmed_clients").fetchone()[0]
            )
            comp_mrr = float(
                conn.execute("SELECT COALESCE(SUM(revenue_generated), 0.0) FROM companies WHERE status = 'CONFIRMED_CLIENT'").fetchone()[0]
            )
            st["mrr_total"] = max(cc_mrr, comp_mrr)
            return st
        finally:
            conn.close()

    def get_confirmed_count(self) -> int:
        conn = self._connect()
        try:
            return conn.execute("SELECT COUNT(*) FROM confirmed_clients").fetchone()[0]
        finally:
            conn.close()

    def is_confirmed_client(self, domain_or_email: str) -> bool:
        uid = self.canonical_uid(domain_or_email.split("@")[-1])
        conn = self._connect()
        try:
            row = conn.execute("SELECT 1 FROM confirmed_clients WHERE company_uid = ?", (uid,)).fetchone()
            return row is not None
        finally:
            conn.close()

    def is_opted_out(self, domain_or_email: str) -> bool:
        val = domain_or_email.strip().lower()
        uid = self.canonical_uid(val.split("@")[-1])
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT 1 FROM opt_outs WHERE identifier = ? OR identifier = ? OR company_uid = ?",
                (val, uid, uid),
            ).fetchone()
            return row is not None
        finally:
            conn.close()

    def record_opt_out(self, identifier: str, reason: str = "Opt-out requested") -> None:
        clean_id = identifier.strip().lower()
        uid = self.canonical_uid(clean_id.split("@")[-1])
        now = self._now_utc()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                INSERT OR REPLACE INTO opt_outs (identifier, company_uid, reason, recorded_at_utc)
                VALUES (?, ?, ?, ?);
                """,
                (clean_id, uid, reason, now),
            )
            conn.execute(
                """
                UPDATE companies
                SET status = 'OPTED_OUT', reply_status = 'OPT_OUT', sales_status = 'OPTED_OUT', updated_at = ?
                WHERE company_uid = ?;
                """,
                (now, uid),
            )
            conn.execute(
                "UPDATE followup_schedule SET status = 'CANCELLED_OPT_OUT' WHERE company_uid = ? AND status = 'PENDING';",
                (uid,),
            )
            if conn.in_transaction:
                conn.execute("COMMIT;")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()
        self.export_backup()

    def get_daily_company_count(self, local_date: str) -> int:
        conn = self._connect()
        try:
            return conn.execute(
                "SELECT COUNT(DISTINCT company_uid) FROM daily_prospect_log WHERE local_date = ?",
                (local_date,),
            ).fetchone()[0]
        finally:
            conn.close()

    def can_acquire_new_prospects(self) -> Tuple[bool, str]:
        self.evaluate_client_thresholds()
        st = self.get_state()
        c_state = st["campaign_state"]
        confirmed = st["confirmed_clients_count"]
        hard_target = st["hard_target"]
        pause_threshold = st["pause_threshold"]

        if confirmed >= hard_target or c_state == "HARD_STOP_50":
            return False, f"TARGET REACHED ({confirmed}/{hard_target} confirmed clients). Acquisition hard-stopped."
        if confirmed >= pause_threshold or c_state == "PAUSED_TARGET_40":
            return False, f"AUTOMATIC PAUSE ({confirmed}/{pause_threshold} confirmed clients). Awaiting manual instruction."
        if c_state == "PAUSED_MANUAL":
            return False, "Acquisition manually paused. Send START ACQUISITION to resume."
        if c_state == "STOPPED_ALL":
            return False, "All campaigns stopped. Send START ACQUISITION or RESUME ACQUISITION."
        return True, "ACTIVE"

    def evaluate_client_thresholds(self) -> Optional[str]:
        """Enforces automatic pause at 40 and hard stop at 50 confirmed clients."""
        conn = self._connect()
        triggered_event = None
        try:
            conn.execute("BEGIN IMMEDIATE;")
            st = conn.execute("SELECT * FROM system_state WHERE id = 1").fetchone()
            confirmed = conn.execute("SELECT COUNT(*) FROM confirmed_clients").fetchone()[0]
            now = self._now_utc()

            if confirmed >= st["hard_target"] and st["campaign_state"] != "HARD_STOP_50":
                conn.execute(
                    """
                    UPDATE system_state
                    SET campaign_state = 'HARD_STOP_50',
                        last_reason = 'TARGET REACHED: 50 confirmed clients achieved',
                        updated_at = ?
                    WHERE id = 1;
                    """,
                    (now,),
                )
                conn.execute(
                    """
                    UPDATE companies
                    SET status = 'CANCELLED_TARGET_REACHED', updated_at = ?
                    WHERE status IN ('QUALIFIED', 'SCHEDULED');
                    """,
                    (now,),
                )
                conn.execute(
                    """
                    UPDATE followup_schedule
                    SET status = 'CANCELLED_TARGET_REACHED'
                    WHERE status = 'PENDING';
                    """
                )
                triggered_event = "TARGET REACHED"
            elif (
                confirmed >= st["pause_threshold"]
                and confirmed < st["hard_target"]
                and st["campaign_state"] == "ACTIVE"
            ):
                conn.execute(
                    """
                    UPDATE system_state
                    SET campaign_state = 'PAUSED_TARGET_40',
                        last_reason = 'Automatic pause at 40 confirmed clients threshold',
                        updated_at = ?
                    WHERE id = 1;
                    """,
                    (now,),
                )
                triggered_event = "PAUSED_AT_40"

            if conn.in_transaction:
                conn.execute("COMMIT;")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

        if triggered_event:
            self.export_backup()
        return triggered_event

    def confirm_paying_client(
        self,
        domain_or_url: str,
        firm_name: str,
        agreement_reference: str,
        monthly_revenue: float = 0.0,
    ) -> Tuple[bool, str, Optional[str]]:
        """
        Counts a company ONLY when an explicit purchase/paying-client agreement is verified.
        Never counts scraped leads, unanswered emails, interested replies, or meetings.
        """
        if not agreement_reference or len(agreement_reference.strip()) < 3:
            return False, "Verification rejected: explicit purchase/contract reference required.", None

        uid = self.canonical_uid(domain_or_url)
        now = self._now_utc()
        mrr_val = max(0.0, float(monthly_revenue or 0.0))
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            existing = conn.execute(
                "SELECT 1 FROM confirmed_clients WHERE company_uid = ?", (uid,)
            ).fetchone()
            if existing:
                if conn.in_transaction:
                    conn.execute("COMMIT;")
                return False, f"Company {uid} is already counted as a confirmed client.", None

            conn.execute(
                """
                INSERT INTO confirmed_clients
                (company_uid, firm_name, domain, agreement_reference, monthly_revenue, confirmed_at_utc)
                VALUES (?, ?, ?, ?, ?, ?);
                """,
                (uid, firm_name.strip() or uid, uid, agreement_reference.strip(), mrr_val, now),
            )
            conn.execute(
                """
                UPDATE companies
                SET status = 'CONFIRMED_CLIENT', sales_status = 'PAYING_CLIENT',
                    revenue_generated = ?, updated_at = ?
                WHERE company_uid = ?;
                """,
                (mrr_val, now, uid),
            )
            conn.execute(
                "UPDATE followup_schedule SET status = 'COMPLETED_CONVERTED' WHERE company_uid = ? AND status = 'PENDING';",
                (uid,),
            )
            if conn.in_transaction:
                conn.execute("COMMIT;")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

        event = self.evaluate_client_thresholds()
        self.export_backup()
        total = self.get_confirmed_count()
        msg = f"Confirmed paying client recorded: {firm_name} ({uid}). Global confirmed count: {total}."
        if event == "TARGET REACHED":
            msg += " TARGET REACHED — Hard stop engaged."
        elif event == "PAUSED_AT_40":
            msg += " Automatic pause triggered at threshold."
        return True, msg, event

    def upsert_qualified_company(self, record: Dict[str, Any]) -> bool:
        uid = self.canonical_uid(record["domain"])
        if self.is_opted_out(uid) or self.is_confirmed_client(uid):
            return False

        now = self._now_utc()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            existing = conn.execute("SELECT status FROM companies WHERE company_uid = ?", (uid,)).fetchone()
            if existing:
                if conn.in_transaction:
                    conn.execute("COMMIT;")
                return False

            conn.execute(
                """
                INSERT INTO companies (
                    company_uid, firm_name, domain, country_code, timezone, business_hours,
                    quality_score, suitability_explanation, operations_summary, identified_problem,
                    service_match, contact_person, contact_role, primary_channel, channel_value,
                    available_channels_json, outreach_strategy_json, personalized_subject,
                    personalized_message, followup_message, alt_channel_script,
                    industry, contact_source, last_contact_date, reply_status, sales_status,
                    revenue_generated, status, next_eligible_utc, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    uid,
                    record["firm_name"],
                    uid,
                    record.get("country_code", "US"),
                    record.get("timezone", "America/Chicago"),
                    record.get("business_hours", "08:30-16:30"),
                    int(record.get("quality_score", 60)),
                    record.get("suitability_explanation", ""),
                    record.get("operations_summary", ""),
                    record.get("identified_problem", ""),
                    record.get("service_match", ""),
                    record.get("contact_person", ""),
                    record.get("contact_role", ""),
                    record.get("primary_channel", "email"),
                    record.get("channel_value", ""),
                    json.dumps(record.get("available_channels", {})),
                    json.dumps(record.get("outreach_strategy", {})),
                    record.get("personalized_subject", ""),
                    record.get("personalized_message", ""),
                    record.get("followup_message", ""),
                    record.get("alt_channel_script", ""),
                    record.get("industry", "Environmental / EHS"),
                    record.get("contact_source", record.get("primary_channel", "web_discovery")),
                    record.get("last_contact_date", ""),
                    record.get("reply_status", "NONE"),
                    record.get("sales_status", "PROSPECT"),
                    float(record.get("revenue_generated", 0.0)),
                    record.get("status", "QUALIFIED"),
                    record.get("next_eligible_utc", now),
                    now,
                    now,
                ),
            )
            if conn.in_transaction:
                conn.execute("COMMIT;")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()
        self.export_backup()
        return True

    def record_outreach_attempt(
        self,
        company_uid: str,
        local_date: str,
        step_number: int,
        channel: str,
        subject: str,
        message_body: str,
        delivery_status: str,
        followup_schedules: Optional[List[Tuple[int, str, str]]] = None,
    ) -> Tuple[bool, str]:
        """
        Atomically enforces the daily unique-company cap across ALL channels combined
        before recording outreach.
        """
        uid = self.canonical_uid(company_uid)
        now = self._now_utc()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            st = conn.execute("SELECT * FROM system_state WHERE id = 1").fetchone()
            effective_limit = min(int(st["daily_limit"]), HARD_MAX_DAILY_LIMIT)

            already_today = conn.execute(
                "SELECT 1 FROM daily_prospect_log WHERE local_date = ? AND company_uid = ?",
                (local_date, uid),
            ).fetchone()

            if step_number == 1 and not already_today:
                today_count = conn.execute(
                    "SELECT COUNT(DISTINCT company_uid) FROM daily_prospect_log WHERE local_date = ?",
                    (local_date,),
                ).fetchone()[0]
                if today_count >= effective_limit:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK;")
                    return False, f"Daily unique company limit ({effective_limit}) reached for {local_date}."

                conn.execute(
                    """
                    INSERT INTO daily_prospect_log (local_date, company_uid, channel_used, recorded_at_utc)
                    VALUES (?, ?, ?, ?);
                    """,
                    (local_date, uid, channel, now),
                )

            conn.execute(
                """
                INSERT INTO outreach_history
                (company_uid, step_number, channel, subject, message_body, delivery_status, sent_at_utc)
                VALUES (?, ?, ?, ?, ?, ?, ?);
                """,
                (uid, step_number, channel, subject, message_body, delivery_status, now),
            )
            conn.execute(
                """
                INSERT INTO channel_history (company_uid, channel, action_type, details, created_at_utc)
                VALUES (?, ?, ?, ?, ?);
                """,
                (uid, channel, f"STEP_{step_number}", delivery_status, now),
            )
            conn.execute(
                """
                UPDATE companies
                SET status = 'CONTACTED',
                    last_contact_date = ?,
                    sales_status = CASE WHEN sales_status = 'PROSPECT' THEN 'CONTACTED' ELSE sales_status END,
                    updated_at = ?
                WHERE company_uid = ?;
                """,
                (local_date, now, uid),
            )

            if followup_schedules:
                for f_step, f_channel, f_utc in followup_schedules:
                    conn.execute(
                        """
                        INSERT INTO followup_schedule
                        (company_uid, step_number, channel, scheduled_for_utc, status, created_at_utc)
                        VALUES (?, ?, ?, ?, 'PENDING', ?);
                        """,
                        (uid, f_step, f_channel, f_utc, now),
                    )

            if conn.in_transaction:
                conn.execute("COMMIT;")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

        self.export_backup()
        return True, "Recorded"

    def execute_command(
        self, raw_command: str, provided_token: str, explicit_authorization: bool = False
    ) -> Tuple[bool, str]:
        """Authenticated manual command control system."""
        cmd = " ".join(raw_command.strip().split()).upper()
        now = self._now_utc()

        expected = os.environ.get("COMMAND_AUTH_TOKEN", "").strip() or AUTH_TOKEN
        if not expected:
            self._log_command(cmd, False, "Rejected: COMMAND_AUTH_TOKEN not configured on server.", now)
            return False, "Authentication failed: COMMAND_AUTH_TOKEN is not configured."

        if not provided_token or not hmac.compare_digest(provided_token.strip(), expected):
            self._log_command(cmd, False, "Rejected: Invalid authentication token.", now)
            return False, "Authentication failed: Invalid token."

        st = self.get_state()
        confirmed = st["confirmed_clients_count"]
        hard_target = st["hard_target"]
        pause_threshold = st["pause_threshold"]

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")

            if cmd == "STATUS":
                if conn.in_transaction:
                    conn.execute("COMMIT;")
                banner = "TARGET REACHED | " if confirmed >= hard_target or st["campaign_state"] == "HARD_STOP_50" else ""
                msg = (
                    f"{banner}State: {st['campaign_state']} | "
                    f"Confirmed Clients: {confirmed}/{hard_target} (Pause at {pause_threshold}) | "
                    f"Daily Limit: {st['daily_limit']}/{HARD_MAX_DAILY_LIMIT} | "
                    f"Pending Prospects: {st['pending_prospects']} | "
                    f"Pending Follow-ups: {st['pending_followups']} | "
                    f"Opt-Outs: {st['opt_out_count']}"
                )
                self._log_command(cmd, True, msg, now)
                return True, msg

            if cmd == "PAUSE ACQUISITION":
                conn.execute(
                    """
                    UPDATE system_state
                    SET campaign_state = 'PAUSED_MANUAL', last_reason = 'Manual PAUSE ACQUISITION command', updated_at = ?
                    WHERE id = 1;
                    """,
                    (now,),
                )
                if conn.in_transaction:
                    conn.execute("COMMIT;")
                self.export_backup()
                msg = "Acquisition paused immediately. Existing CRM records preserved."
                self._log_command(cmd, True, msg, now)
                return True, msg

            if cmd == "STOP ALL CAMPAIGNS":
                conn.execute(
                    """
                    UPDATE system_state
                    SET campaign_state = 'STOPPED_ALL', last_reason = 'Manual STOP ALL CAMPAIGNS command', updated_at = ?
                    WHERE id = 1;
                    """,
                    (now,),
                )
                conn.execute(
                    "UPDATE followup_schedule SET status = 'CANCELLED_MANUAL' WHERE status = 'PENDING';"
                )
                conn.execute(
                    "UPDATE companies SET status = 'CANCELLED_MANUAL', updated_at = ? WHERE status IN ('QUALIFIED', 'SCHEDULED');",
                    (now,),
                )
                if conn.in_transaction:
                    conn.execute("COMMIT;")
                self.export_backup()
                msg = "All pending acquisition campaigns and follow-ups stopped."
                self._log_command(cmd, True, msg, now)
                return True, msg

            if cmd in ("START ACQUISITION", "RESUME ACQUISITION"):
                if confirmed >= hard_target and not explicit_authorization:
                    if conn.in_transaction:
                        conn.execute("COMMIT;")
                    msg = (
                        f"TARGET REACHED ({confirmed}/{hard_target}). "
                        "Explicit authorization required (pass authorize=True or increase target)."
                    )
                    self._log_command(cmd, True, msg, now)
                    return False, msg

                if confirmed >= pause_threshold and confirmed < hard_target and not explicit_authorization:
                    if conn.in_transaction:
                        conn.execute("COMMIT;")
                    msg = (
                        f"Safety hold at {confirmed}/{pause_threshold} confirmed clients. "
                        "Explicit authorization required to resume past pause threshold."
                    )
                    self._log_command(cmd, True, msg, now)
                    return False, msg

                conn.execute(
                    """
                    UPDATE system_state
                    SET campaign_state = 'ACTIVE', last_reason = ?, updated_at = ?
                    WHERE id = 1;
                    """,
                    (f"Authorized {cmd}", now),
                )
                if conn.in_transaction:
                    conn.execute("COMMIT;")
                self.export_backup()
                msg = f"Acquisition resumed (State: ACTIVE, Confirmed: {confirmed}/{hard_target})."
                self._log_command(cmd, True, msg, now)
                return True, msg

            m_limit = re.match(r"^SET DAILY LIMIT (\d+)$", cmd)
            if m_limit:
                requested = int(m_limit.group(1))
                if requested < 1 or requested > HARD_MAX_DAILY_LIMIT:
                    if conn.in_transaction:
                        conn.execute("COMMIT;")
                    msg = f"Rejected: Daily limit must be between 1 and {HARD_MAX_DAILY_LIMIT} (requested {requested})."
                    self._log_command(cmd, True, msg, now)
                    return False, msg

                conn.execute(
                    """
                    UPDATE system_state
                    SET daily_limit = ?, last_reason = ?, updated_at = ?
                    WHERE id = 1;
                    """,
                    (requested, f"Daily limit set to {requested}", now),
                )
                if conn.in_transaction:
                    conn.execute("COMMIT;")
                self.export_backup()
                msg = f"Daily unique-company limit updated to {requested} (Hard max: {HARD_MAX_DAILY_LIMIT})."
                self._log_command(cmd, True, msg, now)
                return True, msg

            m_target = re.match(r"^SET CLIENT TARGET (\d+)$", cmd)
            if m_target:
                new_target = int(m_target.group(1))
                if new_target < 1:
                    if conn.in_transaction:
                        conn.execute("COMMIT;")
                    msg = "Rejected: Client target must be at least 1."
                    self._log_command(cmd, True, msg, now)
                    return False, msg

                new_pause = max(1, int(round(new_target * 0.8))) if new_target != 50 else 40
                conn.execute(
                    """
                    UPDATE system_state
                    SET hard_target = ?, pause_threshold = ?, last_reason = ?, updated_at = ?
                    WHERE id = 1;
                    """,
                    (new_target, new_pause, f"Client target set to {new_target}", now),
                )
                if conn.in_transaction:
                    conn.execute("COMMIT;")
                self.evaluate_client_thresholds()
                self.export_backup()
                msg = f"Confirmed-client target updated to {new_target} (Auto-pause at {new_pause})."
                self._log_command(cmd, True, msg, now)
                return True, msg

            if conn.in_transaction:
                conn.execute("COMMIT;")
            msg = f"Unknown command: {cmd}"
            self._log_command(cmd, True, msg, now)
            return False, msg
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def record_api_usage(
        self,
        provider: str,
        calls: int = 1,
        errors: int = 0,
        usage_date: Optional[str] = None,
    ) -> None:
        dt = usage_date or datetime.now(timezone.utc).strftime("%Y-%m-%d")
        now = self._now_utc()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                INSERT INTO daily_api_usage (usage_date, provider, calls_count, errors_count, updated_at_utc)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(usage_date, provider) DO UPDATE SET
                    calls_count = calls_count + excluded.calls_count,
                    errors_count = errors_count + excluded.errors_count,
                    updated_at_utc = excluded.updated_at_utc;
                """,
                (dt, provider.strip(), int(calls), int(errors), now),
            )
            if conn.in_transaction:
                conn.execute("COMMIT;")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def get_api_usage_summary(self, limit: int = 10) -> List[Dict[str, Any]]:
        conn = self._connect()
        try:
            return [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT usage_date, provider, calls_count, errors_count, updated_at_utc
                    FROM daily_api_usage
                    ORDER BY usage_date DESC, provider ASC
                    LIMIT ?;
                    """,
                    (limit,),
                ).fetchall()
            ]
        finally:
            conn.close()

    def get_recent_prospects(self, limit: int = 15) -> List[Dict[str, Any]]:
        conn = self._connect()
        try:
            return [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT firm_name, domain, country_code, industry, primary_channel,
                           status, reply_status, sales_status, last_contact_date, revenue_generated
                    FROM companies
                    ORDER BY updated_at DESC, quality_score DESC
                    LIMIT ?;
                    """,
                    (limit,),
                ).fetchall()
            ]
        finally:
            conn.close()

    def export_dashboard(
        self,
        dashboard_path: Optional[str] = None,
        run_summary: Optional[Dict[str, Any]] = None,
    ) -> str:
        """Writes a live Markdown status dashboard (DASHBOARD.md) from SQLite state."""
        target_path = dashboard_path or self.dashboard_path
        st = self.get_state()
        api_rows = self.get_api_usage_summary(limit=10)
        recent_rows = self.get_recent_prospects(limit=15)
        now = self._now_utc()

        lines = [
            "# Texas EPA Leads — Acquisition, Funnel & Revenue Dashboard",
            "",
            f"_Last Updated (UTC): `{now}`_",
            "",
            "## Executive KPIs",
            "",
            "| Metric | Value |",
            "| --- | --- |",
            f"| Campaign State | `{st['campaign_state']}` |",
            f"| Confirmed Paying Clients | `{st['confirmed_clients_count']} / {st['hard_target']}` (Auto-pause at `{st['pause_threshold']}`) |",
            f"| Monthly Recurring Revenue (MRR) | `${st['mrr_total']:,.2f}` |",
            f"| Daily Unique-Company Limit | `{st['daily_limit']} / {HARD_MAX_DAILY_LIMIT}` |",
            f"| Tracked Companies | `{st['total_companies_tracked']}` |",
            f"| Pending Prospects | `{st['pending_prospects']}` |",
            f"| Contacted Prospects | `{st['contacted_prospects']}` |",
            f"| Replied Prospects | `{st['replied_prospects']}` |",
            f"| Pending Follow-ups | `{st['pending_followups']}` |",
            f"| Opt-Outs Recorded | `{st['opt_out_count']}` |",
            f"| Last Reason | {st.get('last_reason', '')} |",
        ]

        if run_summary:
            lines.extend([
                "",
                "## Latest Run Summary",
                "",
                "| Field | Value |",
                "| --- | --- |",
            ])
            for k, v in run_summary.items():
                lines.append(f"| {k} | `{v}` |")

        lines.extend([
            "",
            "## Daily API Usage",
            "",
            "| Date | Provider | Calls | Errors | Updated (UTC) |",
            "| --- | --- | ---: | ---: | --- |",
        ])
        if api_rows:
            for r in api_rows:
                lines.append(
                    f"| {r['usage_date']} | {r['provider']} | {r['calls_count']} | {r['errors_count']} | `{r['updated_at_utc']}` |"
                )
        else:
            lines.append("| — | None recorded | 0 | 0 | — |")

        lines.extend([
            "",
            "## Recent 15 Prospects",
            "",
            "| Firm | Domain | Country | Industry | Channel | Status | Reply | Sales Stage | Last Contact | Revenue |",
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- | ---: |",
        ])
        if recent_rows:
            for p in recent_rows:
                firm = str(p.get("firm_name") or "").replace("|", "/")[:40]
                ind = str(p.get("industry") or "").replace("|", "/")[:25]
                lines.append(
                    f"| {firm} | {p.get('domain', '')} | {p.get('country_code', '')} | {ind} | "
                    f"{p.get('primary_channel', '')} | {p.get('status', '')} | {p.get('reply_status', 'NONE')} | "
                    f"{p.get('sales_status', 'PROSPECT')} | {p.get('last_contact_date') or '—'} | "
                    f"${float(p.get('revenue_generated') or 0.0):,.2f} |"
                )
        else:
            lines.append("| — | No prospects tracked yet | — | — | — | — | — | — | — | $0.00 |")

        lines.append("")
        tmp_file = f"{target_path}.tmp"
        with open(tmp_file, "w", encoding="utf-8") as f:
            f.write("\n".join(lines))
        os.replace(tmp_file, target_path)
        return target_path

    def _log_command(self, cmd: str, authorized: bool, result: str, timestamp: str) -> None:
        conn = self._connect()
        try:
            conn.execute(
                """
                INSERT INTO command_audit_log (command_text, authorized, result_message, executed_at_utc)
                VALUES (?, ?, ?, ?);
                """,
                (cmd, 1 if authorized else 0, result, timestamp),
            )
        finally:
            conn.close()
