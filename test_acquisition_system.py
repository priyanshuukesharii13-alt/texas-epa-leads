import csv
import email
import json
import os
import smtplib
import tempfile
import unittest
from datetime import datetime, timezone
from email.message import EmailMessage
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import dns.resolver

import channel_researcher
import control
import daily_mailer
import reply_monitor
from country_calendar import detect_country_and_timezone, evaluate_outreach_window
from crm_engine import CRMEngine, HARD_MAX_DAILY_LIMIT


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
        self.assertEqual(self.crm.get_state()["daily_limit"], 10)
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
        self.crm.confirm_paying_client("persistco.com", "Persist Co", "CONTRACT-99", monthly_revenue=500.0)
        self.crm.record_api_usage("gemini_research", calls=4, errors=0, usage_date="2026-12-13")
        self.crm.execute_command("PAUSE ACQUISITION", "test-secret-token-2026")
        # Delete SQLite DB to simulate fresh container restart; must restore from backup JSON
        os.remove(self.db_path)
        restarted_crm = CRMEngine(db_path=self.db_path, backup_path=self.backup_path)
        st = restarted_crm.get_state()
        self.assertEqual(st["confirmed_clients_count"], 1)
        self.assertEqual(st["mrr_total"], 500.0)
        self.assertEqual(st["campaign_state"], "PAUSED_MANUAL")
        api_rows = restarted_crm.get_api_usage_summary()
        self.assertEqual(len(api_rows), 1)
        self.assertEqual(api_rows[0]["calls_count"], 4)

    def test_json_and_thinking_leak_firewall(self):
        # 1. Strip thought parts even when candidates exist
        thought_part = SimpleNamespace(thought=True, text="Internal reasoning: Draft 1 thinking...")
        json_part = SimpleNamespace(thought=False, text='{"ok": true}')
        resp = SimpleNamespace(
            candidates=[SimpleNamespace(content=SimpleNamespace(parts=[thought_part, json_part]))],
            text="LEAKED THOUGHT",
        )
        self.assertEqual(channel_researcher.extract_text_without_thoughts(resp), '{"ok": true}')

        # If all parts are thoughts, never fall back to response.text
        all_thought_resp = SimpleNamespace(
            candidates=[SimpleNamespace(content=SimpleNamespace(parts=[thought_part]))],
            text="LEAKED THOUGHT",
        )
        self.assertEqual(channel_researcher.extract_text_without_thoughts(all_thought_resp), "")

        # 2. Firewall rejects links, brackets, asterisks, and reasoning leaks
        clean_body = (
            "Hi Alex, I noticed your team supports industrial air permitting and stormwater compliance "
            "for Texas operators. We track active TCEQ enforcement actions weekly, including recent "
            "cases at Gulf Coast Refining and Lone Star Plastics. Mind if I send over this week's "
            "full list of 15+ TX enforcement targets with contacts? Best, Priyanshu. Reply STOP to opt out."
        )
        self.assertTrue(channel_researcher.is_clean_message("Texas TCEQ enforcement leads", clean_body, require_opt_out=True))
        self.assertFalse(channel_researcher.is_clean_message("Texas [Leads]", clean_body))
        self.assertFalse(channel_researcher.is_clean_message("Texas Leads", clean_body + " https://evil.com"))
        self.assertFalse(channel_researcher.is_clean_message("Texas Leads", "**Bold** " + clean_body))
        self.assertFalse(channel_researcher.is_clean_message("Texas Leads", "Draft 1: " + clean_body))

        # 3. Model fallback: primary fails firewall -> secondary gemma-4-26b-a4b-it succeeds cleanly
        bad_payload = json.dumps({
            "quality_score": 88,
            "personalized_subject": "[Draft 1] Leads",
            "personalized_message": clean_body,
        })
        good_payload = json.dumps({
            "quality_score": 90,
            "suitability_explanation": "Boutique TX EHS consultancy.",
            "operations_summary": "Permitting and compliance audits.",
            "identified_problem": "Needs timely enforcement leads.",
            "service_match": "Weekly TX EPA intelligence feed.",
            "contact_person": "Alex Rivera",
            "contact_role": "Principal Consultant",
            "personalized_subject": "Texas TCEQ enforcement intelligence",
            "personalized_message": clean_body.replace(" Reply STOP to opt out.", ""),
            "followup_message": (
                "Hi Alex, following up on my note regarding TCEQ actions at Gulf Coast Refining "
                "and Lone Star Plastics. Happy to share this week's contact list if helpful. Best, Priyanshu"
            ),
            "alt_channel_script": "Hi Alex, sharing this week's TX enforcement list. Best, Priyanshu",
        })

        fake_client = MagicMock()
        fake_client.models.generate_content.side_effect = [
            SimpleNamespace(candidates=[SimpleNamespace(content=SimpleNamespace(parts=[SimpleNamespace(thought=False, text=bad_payload)]))]),
            SimpleNamespace(candidates=[SimpleNamespace(content=SimpleNamespace(parts=[SimpleNamespace(thought=False, text=good_payload)]))]),
        ]
        channel_profile = {
            "domain": "texasenviro.com",
            "country_code": "US",
            "timezone": "America/Chicago",
            "channels": {"email": "alex@texasenviro.com"},
            "primary_channel": "email",
            "channel_value": "alex@texasenviro.com",
            "site_text": "Texas environmental consulting and air permitting.",
        }
        with patch.object(channel_researcher, "_get_genai_client", return_value=fake_client):
            result = channel_researcher.research_and_personalize("Texas Enviro", channel_profile, "Sample lead")

        self.assertEqual(result["quality_score"], 90)
        self.assertIn("Reply STOP to opt out.", result["personalized_message"])
        self.assertIn("Reply STOP to opt out.", result["followup_message"])
        self.assertEqual(fake_client.models.generate_content.call_count, 2)

        # 4. 3-attempt exponential backoff on transient API errors -> fallback to gemma-4-26b-a4b-it
        backoff_client = MagicMock()
        backoff_client.models.generate_content.side_effect = [
            RuntimeError("429 Resource Exhausted"),
            RuntimeError("503 Unavailable"),
            RuntimeError("503 Unavailable"),
            SimpleNamespace(candidates=[SimpleNamespace(content=SimpleNamespace(parts=[SimpleNamespace(thought=False, text=good_payload)]))]),
        ]
        backoff_sleeps = []
        with patch.object(channel_researcher, "_get_genai_client", return_value=backoff_client):
            fallback_res = channel_researcher.research_and_personalize(
                "Texas Enviro",
                channel_profile,
                "Sample lead",
                max_attempts=3,
                base_delay=1.5,
                sleep_fn=backoff_sleeps.append,
            )
        self.assertEqual(fallback_res["quality_score"], 90)
        self.assertEqual(backoff_sleeps, [1.5, 3.0])
        self.assertEqual(backoff_client.models.generate_content.call_count, 4)
        self.assertEqual(
            backoff_client.models.generate_content.call_args_list[-1].kwargs["model"],
            "gemma-4-26b-a4b-it",
        )
        self.assertIsNone(
            backoff_client.models.generate_content.call_args_list[-1].kwargs["config"].response_mime_type
        )

    def test_reply_monitor_opt_out_and_followup_cancellation(self):
        # Seed two prospects with pending Day-4 follow-ups
        for domain in ("alphaenv.com", "betaehs.com"):
            self.crm.upsert_qualified_company({"firm_name": domain, "domain": domain})
            self.crm.record_outreach_attempt(
                company_uid=domain,
                local_date="2026-12-11",
                step_number=1,
                channel="email",
                subject="TX Leads",
                message_body="Body text " * 10 + "Priyanshu",
                delivery_status="SENT",
                followup_schedules=[(2, "email", "2026-12-15T14:30:00Z")],
            )

        # Opt-out email from alphaenv.com
        opt_msg = EmailMessage()
        opt_msg["From"] = "Jordan <jordan@alphaenv.com>"
        opt_msg["Subject"] = "Re: TX Leads"
        opt_msg.set_content("Please STOP emailing me and remove me from your list.")

        # Normal reply containing "nonstop" (must NOT trigger opt-out false positive)
        reply_msg = EmailMessage()
        reply_msg["From"] = "Sam <sam@betaehs.com>"
        reply_msg["Subject"] = "Re: TX Leads"
        reply_msg.set_content("Thanks, our team has been working nonstop this week. Please send the list.")

        domain_map = {"alphaenv.com": {"domain": "alphaenv.com"}, "betaehs.com": {"domain": "betaehs.com"}}
        self.assertEqual(reply_monitor.process_inbox_message(self.crm, opt_msg, domain_map), "OPT_OUT")
        self.assertEqual(reply_monitor.process_inbox_message(self.crm, reply_msg, domain_map), "PROSPECT_REPLY")
        # Duplicate unseen message should be deduplicated
        self.assertIsNone(reply_monitor.process_inbox_message(self.crm, reply_msg, domain_map))

        self.assertTrue(self.crm.is_opted_out("jordan@alphaenv.com"))
        self.assertFalse(self.crm.is_opted_out("sam@betaehs.com"))

        conn = self.crm._connect()
        try:
            fu_alpha = conn.execute(
                "SELECT status FROM followup_schedule WHERE company_uid = 'alphaenv.com'"
            ).fetchone()["status"]
            fu_beta = conn.execute(
                "SELECT status FROM followup_schedule WHERE company_uid = 'betaehs.com'"
            ).fetchone()["status"]
            comp_beta = conn.execute(
                "SELECT status FROM companies WHERE company_uid = 'betaehs.com'"
            ).fetchone()["status"]
        finally:
            conn.close()

        self.assertEqual(fu_alpha, "CANCELLED_OPT_OUT")
        self.assertEqual(fu_beta, "CANCELLED_REPLIED")
        self.assertEqual(comp_beta, "REPLIED")

    def test_existing_client_support_routing_after_50_hard_stop(self):
        # Confirm 50 paying clients -> triggers HARD_STOP_50
        for i in range(1, 51):
            ok, _, _ = self.crm.confirm_paying_client(f"vip{i}.com", f"VIP {i}", f"CTR-{i:03d}")
            self.assertTrue(ok)

        allowed, _ = self.crm.can_acquire_new_prospects()
        self.assertFalse(allowed)
        self.assertEqual(self.crm.get_state()["campaign_state"], "HARD_STOP_50")

        # Construct raw email from confirmed client vip1.com (not even in companies table!)
        support_msg = EmailMessage()
        support_msg["From"] = "Director <director@vip1.com>"
        support_msg["Subject"] = "Need Q1 TCEQ permit update"
        support_msg.set_content("Hi Priyanshu, can you add Harris County facilities to our weekly feed?")

        fake_imap = MagicMock()
        fake_imap.search.return_value = ("OK", [b"1"])
        fake_imap.fetch.return_value = ("OK", [(b"1 (BODY[] {200})", support_msg.as_bytes())])

        with patch.dict(os.environ, {"IMAP_USER": "bot@gmail.com", "IMAP_APP_PASSWORD": "app-pw"}):
            with patch("reply_monitor.imaplib.IMAP4_SSL", return_value=fake_imap):
                stats = reply_monitor.monitor_inbox(self.crm)

        self.assertEqual(stats["checked"], 1)
        self.assertEqual(stats["existing_client_support"], 1)
        self.assertEqual(stats["prospect_replies"], 0)

    def test_control_cli_argument_handling(self):
        with patch("control.CRMEngine", return_value=self.crm):
            # Confirm paying client WITHOUT passing dummy positional command
            rc_confirm = control.main([
                "--confirm-domain", "acme-ehs.com",
                "--confirm-name", "Acme EHS",
                "--confirm-ref", "INV-2026-888",
            ])
            self.assertEqual(rc_confirm, 0)
            self.assertTrue(self.crm.is_confirmed_client("acme-ehs.com"))

            # Opt-out WITHOUT positional command
            rc_optout = control.main(["--opt-out", "noemail@spamfree.com"])
            self.assertEqual(rc_optout, 0)
            self.assertTrue(self.crm.is_opted_out("noemail@spamfree.com"))

            # Authenticated STATUS & PAUSE commands
            rc_status = control.main(["STATUS", "--token", "test-secret-token-2026"])
            self.assertEqual(rc_status, 0)
            dash_path = os.path.join(self.tmp_dir.name, "DASHBOARD.md")
            self.assertTrue(os.path.exists(dash_path))
            with open(dash_path, "r", encoding="utf-8") as df:
                dash_text = df.read()
            self.assertIn("Campaign State", dash_text)
            self.assertIn("Confirmed Paying Clients", dash_text)
            self.assertIn("Monthly Recurring Revenue (MRR)", dash_text)

            rc_bad_tok = control.main(["PAUSE ACQUISITION", "--token", "wrong-token"])
            self.assertEqual(rc_bad_tok, 1)

            # Confirm --authorize flag works end-to-end via control.py CLI
            self.crm.execute_command("PAUSE ACQUISITION", "test-secret-token-2026")
            rc_resume = control.main(["RESUME ACQUISITION", "--token", "test-secret-token-2026", "--authorize"])
            self.assertEqual(rc_resume, 0)
            self.assertEqual(self.crm.get_state()["campaign_state"], "ACTIVE")

            rc_missing = control.main([])
            self.assertEqual(rc_missing, 2)

    def test_legacy_csv_deduplication_import(self):
        legacy_dir = tempfile.TemporaryDirectory()
        try:
            db_p = os.path.join(legacy_dir.name, "legacy_crm.db")
            bak_p = os.path.join(legacy_dir.name, "legacy_backup.json")
            sent_p = os.path.join(legacy_dir.name, "sent_clients.csv")
            hunted_p = os.path.join(legacy_dir.name, "hunted_clients.csv")

            with open(sent_p, "w", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=["Sent_At_UTC", "Company_UID", "Step", "Channel", "Subject", "Delivery_Status"])
                w.writeheader()
                w.writerow({
                    "Sent_At_UTC": "2026-12-01T15:00:00Z",
                    "Company_UID": "already-sent.com",
                    "Step": "1",
                    "Channel": "email",
                    "Subject": "Old Subj",
                    "Delivery_Status": "SENT",
                })

            with open(hunted_p, "w", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=["Firm_Name", "Domain", "Status"])
                w.writeheader()
                w.writerow({"Firm_Name": "Already Sent Co", "Domain": "already-sent.com", "Status": "CONTACTED"})
                w.writerow({"Firm_Name": "Legacy Hunted Co", "Domain": "legacy-hunted.com", "Status": "QUALIFIED"})

            legacy_crm = CRMEngine(db_path=db_p, backup_path=bak_p)
            # Both historical domains must be imported and never eligible for re-outreach
            self.assertFalse(legacy_crm.upsert_qualified_company({"firm_name": "Retry", "domain": "already-sent.com"}))
            self.assertFalse(legacy_crm.upsert_qualified_company({"firm_name": "Retry 2", "domain": "legacy-hunted.com"}))

            conn = legacy_crm._connect()
            try:
                s1 = conn.execute("SELECT status FROM companies WHERE company_uid = 'already-sent.com'").fetchone()["status"]
                s2 = conn.execute("SELECT status FROM companies WHERE company_uid = 'legacy-hunted.com'").fetchone()["status"]
                mig = conn.execute("SELECT 1 FROM schema_migrations WHERE migration_name = 'legacy_csv_v1'").fetchone()
            finally:
                conn.close()

            self.assertEqual(s1, "CONTACTED")
            self.assertEqual(s2, "SKIPPED")
            self.assertIsNotNone(mig)
            # Second initialization skips migration (runs once)
            self.assertEqual(legacy_crm.migrate_legacy_csvs(), 0)

            # import_legacy_csv_domains() imports newly appended CSV domains & prevents re-insertion
            with open(sent_p, "a", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=["Sent_At_UTC", "Company_UID", "Step", "Channel", "Subject", "Delivery_Status"])
                w.writerow({
                    "Sent_At_UTC": "2026-12-02T15:00:00Z",
                    "Company_UID": "extra-legacy.com",
                    "Step": "1",
                    "Channel": "email",
                    "Subject": "Old Subj 2",
                    "Delivery_Status": "SENT",
                })
            self.assertEqual(legacy_crm.import_legacy_csv_domains(), 1)
            self.assertEqual(legacy_crm.import_legacy_csv_domains(), 0)
            self.assertFalse(legacy_crm.upsert_qualified_company({"firm_name": "Extra", "domain": "extra-legacy.com"}))
        finally:
            legacy_dir.cleanup()

    def test_email_mx_validation_and_smtp_backoff(self):
        # 1. Invalid syntax, placeholder domains & nonexistent invalid domain rejected
        ok_syn, _ = channel_researcher.validate_email_deliverability("bad-email")
        self.assertFalse(ok_syn)
        ok_ph, _ = channel_researcher.validate_email_deliverability("user@example.com")
        self.assertFalse(ok_ph)
        self.assertFalse(channel_researcher.has_valid_mx_record("test@nonexistent-invalid-domain-99999.xyz"))

        # 2. Valid MX record accepted via has_valid_mx_record
        mx_rec = [SimpleNamespace(exchange="mx1.validfirm.com.")]
        with patch("channel_researcher.dns.resolver.resolve", return_value=mx_rec):
            self.assertTrue(channel_researcher.has_valid_mx_record("info@validfirm.com"))

        # 3. NXDOMAIN rejected
        with patch("channel_researcher.dns.resolver.resolve", side_effect=dns.resolver.NXDOMAIN()):
            self.assertFalse(channel_researcher.has_valid_mx_record("info@nonexistent-domain-xyz.com"))

        # 4. SMTP exponential backoff retries 421/450/451 (2s -> 4s -> 8s) and never logs password or full PII
        sleep_calls = []
        mock_server = MagicMock()
        mock_server.__enter__.return_value = mock_server
        mock_server.sendmail.side_effect = [
            smtplib.SMTPResponseException(421, b"Rate limit exceeded"),
            smtplib.SMTPResponseException(450, b"Try again later"),
            smtplib.SMTPResponseException(451, b"Temporary error"),
            smtplib.SMTPResponseException(421, b"Still busy"),
        ]
        with patch.dict(os.environ, {"GMAIL_USER": "sender@gmail.com", "GMAIL_APP_PASSWORD": "super-secret-password"}):
            with patch("daily_mailer.smtplib.SMTP_SSL", return_value=mock_server):
                with self.assertRaises(smtplib.SMTPResponseException):
                    daily_mailer.send_email_smtp(
                        "private-prospect@validfirm.com",
                        "Test Subject",
                        "Test Body",
                        max_retries=3,
                        base_delay=2.0,
                        sleep_fn=sleep_calls.append,
                    )
        self.assertEqual(sleep_calls, [2.0, 4.0, 8.0])

        # 5. Permanent 535 auth error fails fast without retries
        mock_auth_fail = MagicMock()
        mock_auth_fail.__enter__.return_value = mock_auth_fail
        mock_auth_fail.login.side_effect = smtplib.SMTPAuthenticationError(535, b"Bad credentials")
        auth_sleeps = []
        with patch.dict(os.environ, {"GMAIL_USER": "sender@gmail.com", "GMAIL_APP_PASSWORD": "bad"}):
            with patch("daily_mailer.smtplib.SMTP_SSL", return_value=mock_auth_fail):
                with self.assertRaises(smtplib.SMTPAuthenticationError):
                    daily_mailer.send_email_smtp(
                        "prospect@validfirm.com",
                        "Test Subject",
                        "Test Body",
                        max_retries=3,
                        base_delay=2.0,
                        sleep_fn=auth_sleeps.append,
                    )
        self.assertEqual(auth_sleeps, [])

    def test_kuwait_oman_gcc_calendar_and_crtsh_discovery(self):
        # 1. TLD detection for Kuwait & Oman (+ BH, QA, phone, cities)
        self.assertEqual(detect_country_and_timezone("example.com.kw"), ("KW", "Asia/Kuwait"))
        self.assertEqual(detect_country_and_timezone("example.com.om"), ("OM", "Asia/Muscat"))
        self.assertEqual(detect_country_and_timezone("example.com.bh"), ("BH", "Asia/Bahrain"))
        self.assertEqual(detect_country_and_timezone("example.com.qa"), ("QA", "Asia/Qatar"))
        self.assertEqual(detect_country_and_timezone("gulfco.com", phone="+965 2222 1111"), ("KW", "Asia/Kuwait"))
        self.assertEqual(detect_country_and_timezone("omanbiz.com", phone="+968 2400 1111"), ("OM", "Asia/Muscat"))
        self.assertEqual(detect_country_and_timezone("biz.com", site_text="Located in Shuwaikh Industrial"), ("KW", "Asia/Kuwait"))
        self.assertEqual(detect_country_and_timezone("biz.com", site_text="Port of Duqm Operations"), ("OM", "Asia/Muscat"))

        # 2. Friday 10:00 UTC (2026-12-11) -> Local weekend for KW & OM
        fri_utc = datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc)
        res_kw_fri = evaluate_outreach_window("KW", "Asia/Kuwait", now_utc=fri_utc)
        res_om_fri = evaluate_outreach_window("OM", "Asia/Muscat", now_utc=fri_utc)
        self.assertFalse(res_kw_fri["eligible_now"])
        self.assertEqual(res_kw_fri["reason"], "Local weekend")
        self.assertFalse(res_om_fri["eligible_now"])
        self.assertEqual(res_om_fri["reason"], "Local weekend")

        # 3. Sunday 07:00 UTC (2026-12-13 -> 10:00 Kuwait / 11:00 Muscat) -> Eligible business hours
        sun_utc = datetime(2026, 12, 13, 7, 0, tzinfo=timezone.utc)
        res_kw_sun = evaluate_outreach_window("KW", "Asia/Kuwait", now_utc=sun_utc)
        res_om_sun = evaluate_outreach_window("OM", "Asia/Muscat", now_utc=sun_utc)
        self.assertTrue(res_kw_sun["eligible_now"])
        self.assertTrue(res_om_sun["eligible_now"])

        # 3b. Kuwait Liberation Day (2026-02-26) & Oman National Day (2026-11-25) -> Public holiday closed
        kw_hol_utc = datetime(2026, 2, 26, 8, 0, tzinfo=timezone.utc)
        om_hol_utc = datetime(2026, 11, 25, 7, 0, tzinfo=timezone.utc)
        res_kw_hol = evaluate_outreach_window("KW", "Asia/Kuwait", now_utc=kw_hol_utc)
        res_om_hol = evaluate_outreach_window("OM", "Asia/Muscat", now_utc=om_hol_utc)
        self.assertFalse(res_kw_hol["eligible_now"])
        self.assertIn("Public holiday", res_kw_hol["reason"])
        self.assertFalse(res_om_hol["eligible_now"])
        self.assertIn("Public holiday", res_om_hol["reason"])

        # 4. TARGET_MARKETS parsing
        with patch.dict(os.environ, {"TARGET_MARKETS": "KW, OM, US, INVALID"}):
            self.assertEqual(channel_researcher.get_target_markets(), ["KW", "OM", "US"])
        self.assertIn("KW", channel_researcher.MARKET_SEARCH_QUERIES)
        self.assertIn("OM", channel_researcher.MARKET_SEARCH_QUERIES)

        # 5. Lawful crt.sh domain discovery + 1.5s rate limiting
        kw_resp = MagicMock(status_code=200)
        kw_resp.json.return_value = [
            {"entry_timestamp": "2026-12-12T08:00:00", "common_name": "*.newtech.com.kw", "name_value": "newtech.com.kw\nwww.newtech.com.kw"},
            {"entry_timestamp": "2026-12-11T08:00:00", "common_name": "ministry.gov.kw", "name_value": "ministry.gov.kw"},
        ]
        om_resp = MagicMock(status_code=200)
        om_resp.json.return_value = [
            {"entry_timestamp": "2026-12-12T09:00:00", "common_name": "mail.sohareng.com.om", "name_value": "sohareng.com.om"},
        ]
        crt_sleeps = []
        with patch("channel_researcher.requests.get", side_effect=[kw_resp, om_resp]):
            crt_domains = channel_researcher.discover_recent_crtsh_domains(
                tlds=(".com.kw", ".com.om"),
                max_domains=10,
                sleep_fn=crt_sleeps.append,
            )
        self.assertEqual(crt_sleeps, [1.5])
        urls = [u for u, _ in crt_domains]
        self.assertIn("https://newtech.com.kw", urls)
        self.assertIn("https://sohareng.com.om", urls)
        self.assertFalse(any("gov.kw" in u for u in urls))

        # 6. robots.txt respect
        channel_researcher._ROBOTS_CACHE.clear()
        robots_resp = MagicMock(status_code=200, text="User-agent: *\nDisallow: /private\n")
        with patch("channel_researcher.requests.get", return_value=robots_resp):
            self.assertTrue(channel_researcher.is_url_allowed_by_robots("https://newtech.com.kw/contact"))
            self.assertFalse(channel_researcher.is_url_allowed_by_robots("https://newtech.com.kw/private/admin"))

    def test_schema_alter_migration_dashboard_mrr_and_telegram(self):
        # 1. Verify idempotent ALTER TABLE migrations on a legacy schema without funnel/MRR columns
        import sqlite3
        mig_dir = tempfile.TemporaryDirectory()
        orig_cwd = os.getcwd()
        try:
            legacy_db = os.path.join(mig_dir.name, "crm_state.db")
            legacy_bak = os.path.join(mig_dir.name, "crm_state_backup.json")
            conn = sqlite3.connect(legacy_db)
            conn.executescript(
                """
                CREATE TABLE system_state (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    campaign_state TEXT NOT NULL DEFAULT 'ACTIVE',
                    daily_limit INTEGER NOT NULL DEFAULT 10,
                    pause_threshold INTEGER NOT NULL DEFAULT 40,
                    hard_target INTEGER NOT NULL DEFAULT 50,
                    last_reason TEXT DEFAULT '',
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE companies (
                    company_uid TEXT PRIMARY KEY,
                    firm_name TEXT NOT NULL,
                    domain TEXT NOT NULL UNIQUE,
                    status TEXT NOT NULL DEFAULT 'QUALIFIED',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            conn.commit()
            conn.close()

            migrated_crm = CRMEngine(db_path=legacy_db, backup_path=legacy_bak)
            c2 = migrated_crm._connect()
            try:
                cols = {r["name"] for r in c2.execute("PRAGMA table_info(companies);").fetchall()}
                tables = {r["name"] for r in c2.execute("SELECT name FROM sqlite_master WHERE type='table';").fetchall()}
            finally:
                c2.close()

            for expected_col in ("industry", "contact_source", "last_contact_date", "reply_status", "sales_status", "revenue_generated"):
                self.assertIn(expected_col, cols)
            self.assertIn("daily_api_usage", tables)

            # 2. Confirm client with MRR & record API usage
            ok, _, _ = migrated_crm.confirm_paying_client(
                "mrrclient.com", "MRR Client LLC", "INV-MRR-001", monthly_revenue=750.0
            )
            self.assertTrue(ok)
            migrated_crm.record_api_usage("gemini_research", calls=3, errors=1, usage_date="2026-12-13")

            # 3. Run daily_mailer.main() in temp directory and verify DASHBOARD.md
            os.chdir(mig_dir.name)
            with patch.dict(os.environ, {"CRM_DB_FILE": legacy_db, "CRM_BACKUP_FILE": legacy_bak, "TARGET_MARKETS": "KW"}):
                with patch("daily_mailer.monitor_inbox", return_value={"checked": 0, "opt_outs": 0, "prospect_replies": 0, "existing_client_support": 0}):
                    with patch("daily_mailer.discover_qualified_prospects", return_value=[]):
                        daily_mailer.main()

            dash_file = os.path.join(mig_dir.name, "DASHBOARD.md")
            self.assertTrue(os.path.exists(dash_file))
            with open(dash_file, "r", encoding="utf-8") as df:
                dash_content = df.read()
            self.assertIn("Confirmed Paying Clients", dash_content)
            self.assertIn("Monthly Recurring Revenue (MRR)", dash_content)
            self.assertIn("$750.00", dash_content)
            self.assertIn("gemini_research", dash_content)

            # 4. Telegram alert formatting & secret handling
            self.assertFalse(daily_mailer.send_telegram_alert("No creds"))
            tg_resp = MagicMock()
            with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "123:abc-secret", "TELEGRAM_CHAT_ID": "99999"}):
                with patch("daily_mailer.requests.post", return_value=tg_resp) as mock_post:
                    self.assertTrue(daily_mailer.send_telegram_alert("Test Alert"))
                    mock_post.assert_called_once()
                    self.assertEqual(mock_post.call_args.kwargs["json"]["chat_id"], "99999")
        finally:
            os.chdir(orig_cwd)
            mig_dir.cleanup()


if __name__ == "__main__":
    unittest.main()
