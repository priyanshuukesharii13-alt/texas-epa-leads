import os
import tempfile
import unittest
from datetime import datetime, timezone

from crm_engine import CRMEngine, HARD_MAX_DAILY_LIMIT
from country_calendar import detect_country_and_timezone, evaluate_outreach_window


class TestAcquisitionSystem(unittest.TestCase):
    def setUp(self):
        os.environ["COMMAND_AUTH_TOKEN"] = "test-secret-token-2026"
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp_dir.name, "test_crm.db")
        self.backup_path = os.path.join(self.tmp_dir.name, "test_backup.json")
        self.crm = CRMEngine(db_path=self.db_path, backup_path=self.backup_path)

    def tearDown(self):
        self.tmp_dir.cleanup()

    def test_daily_limit_and_hard_cap(self):
        ok, _ = self.crm.execute_command("SET DAILY LIMIT 10", "test-secret-token-2026")
        self.assertTrue(ok)
        ok_max, _ = self.crm.execute_command("SET DAILY LIMIT 15", "test-secret-token-2026")
        self.assertTrue(ok_max)
        # Hard limit 15 cannot be bypassed
        ok_over, _ = self.crm.execute_command("SET DAILY LIMIT 16", "test-secret-token-2026")
        self.assertFalse(ok_over)
        self.assertEqual(self.crm.get_state()["daily_limit"], HARD_MAX_DAILY_LIMIT)

        # Unique company counting across multiple channels combined
        for i in range(15):
            channel = "email" if i % 2 == 0 else "linkedin"
            recorded, _ = self.crm.record_outreach_attempt(
                company_uid=f"company{i}.com",
                local_date="2026-12-11",
                step_number=1,
                channel=channel,
                subject="Subj",
                message_body="Body text " * 10 + "Priyanshu",
                delivery_status="SENT",
            )
            self.assertTrue(recorded)

        # 16th unique company on same local day must be blocked
        blocked, _ = self.crm.record_outreach_attempt(
            company_uid="company16.com",
            local_date="2026-12-11",
            step_number=1,
            channel="phone",
            subject="Subj",
            message_body="Body text " * 10 + "Priyanshu",
            delivery_status="QUEUED",
        )
        self.assertFalse(blocked)

    def test_country_working_days_and_holidays(self):
        iso, tz = detect_country_and_timezone("acme-enviro.co.uk", "London, UK")
        self.assertEqual(iso, "GB")
        self.assertEqual(tz, "Europe/London")

        # Christmas Day 2026 (Friday Dec 25, 2026) -> closed holiday
        xmas_utc = datetime(2026, 12, 25, 11, 0, tzinfo=timezone.utc)
        res_hol = evaluate_outreach_window("GB", "Europe/London", now_utc=xmas_utc)
        self.assertFalse(res_hol["eligible_now"])

        # Saturday Dec 12, 2026 -> closed weekend
        sat_utc = datetime(2026, 12, 12, 11, 0, tzinfo=timezone.utc)
        res_wknd = evaluate_outreach_window("GB", "Europe/London", now_utc=sat_utc)
        self.assertFalse(res_wknd["eligible_now"])

        # Friday Dec 11, 2026 11:00 UTC (11:00 London) -> open business hours
        fri_utc = datetime(2026, 12, 11, 11, 0, tzinfo=timezone.utc)
        res_open = evaluate_outreach_window("GB", "Europe/London", now_utc=fri_utc)
        self.assertTrue(res_open["eligible_now"])

    def test_global_counter_and_40_50_stops(self):
        # Scraped leads do NOT increment confirmed count
        self.crm.upsert_qualified_company({"firm_name": "Lead One", "domain": "lead1.com"})
        self.assertEqual(self.crm.get_confirmed_count(), 0)

        # Confirm 40 paying clients -> triggers automatic pause
        for i in range(1, 41):
            ok, _, event = self.crm.confirm_paying_client(f"client{i}.com", f"Client {i}", f"INV-2026-{i:03d}")
            self.assertTrue(ok)
            if i == 40:
                self.assertEqual(event, "PAUSED_AT_40")

        allowed_40, _ = self.crm.can_acquire_new_prospects()
        self.assertFalse(allowed_40)
        self.assertEqual(self.crm.get_state()["campaign_state"], "PAUSED_TARGET_40")

        # Unauthorized resume fails; authorized resume succeeds
        ok_unauth, _ = self.crm.execute_command("RESUME ACQUISITION", "wrong-token", explicit_authorization=True)
        self.assertFalse(ok_unauth)
        ok_no_auth_flag, _ = self.crm.execute_command("RESUME ACQUISITION", "test-secret-token-2026", explicit_authorization=False)
        self.assertFalse(ok_no_auth_flag)
        ok_auth, _ = self.crm.execute_command("RESUME ACQUISITION", "test-secret-token-2026", explicit_authorization=True)
        self.assertTrue(ok_auth)

        # Confirm clients 41..50 -> triggers hard stop & TARGET REACHED
        for i in range(41, 51):
            ok, _, event = self.crm.confirm_paying_client(f"client{i}.com", f"Client {i}", f"INV-2026-{i:03d}")
            self.assertTrue(ok)
            if i == 50:
                self.assertEqual(event, "TARGET REACHED")

        allowed_50, reason_50 = self.crm.can_acquire_new_prospects()
        self.assertFalse(allowed_50)
        self.assertIn("TARGET REACHED", reason_50)
        # Existing paying client check stays active for support
        self.assertTrue(self.crm.is_confirmed_client("client1.com"))

    def test_persistent_state_across_restart(self):
        self.crm.confirm_paying_client("persistco.com", "Persist Co", "CONTRACT-99")
        self.crm.execute_command("PAUSE ACQUISITION", "test-secret-token-2026")
        # Delete SQLite DB to simulate fresh container restart; must restore from backup JSON
        os.remove(self.db_path)
        restarted_crm = CRMEngine(db_path=self.db_path, backup_path=self.backup_path)
        self.assertEqual(restarted_crm.get_confirmed_count(), 1)
        self.assertEqual(restarted_crm.get_state()["campaign_state"], "PAUSED_MANUAL")


if __name__ == "__main__":
    unittest.main()
