"""Simulated tests: no network, no email, and nothing outside a temporary folder."""

import contextlib
import io
import json
import logging
import os
import smtplib
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import wan_failover_alert as monitor  # noqa: E402

START = datetime(2026, 12, 10, 12, 0).timestamp()
ROUTER = ":".join(["02"] * 6)
PROVIDERS = {"192.0.2.1": (64500, "CityNet"), "192.0.2.2": (64501, "MobileCo"), "192.0.2.3": (64502, "VPN")}
PRIMARY, SECONDARY, VPN = PROVIDERS
LOOKUP_FAILS = "192.0.2.4"
OFFLINE = None
DOWN = "Fiber is down: switched to SIM"
BLIND = "WAN failover alert cannot see your connection"


class MonitorTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.routers = {ROUTER}
        self.sent = []
        self.patch(STATE_DIR=self.folder, CONFIG_FILE=self.folder / "config.ini",
                   STATE_FILE=self.folder / "state.json", OUTAGES_FILE=self.folder / "outages.csv",
                   LOCK_FILE=self.folder / "monitor.lock",
                   router_addresses=lambda: self.routers, get_provider=PROVIDERS.get,
                   send_email=lambda cfg, subject, body: self.sent.append((subject, body)))
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        self.settings = dict(monitor.DEFAULTS, primary_name="Fiber", primary_as="64500",
                             secondary_name="SIM", secondary_as="64501", home_router=ROUTER)
        self.email = {"server": "smtp.example.com", "port": "587", "username": "me@example.com",
                      "password": "100% secret", "recipient": "me@example.com"}
        self.now = START

    def patch(self, **values):
        for name, value in values.items():
            patcher = mock.patch.object(monitor, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def check(self, ip, minutes=1):
        """Run one check per minute. The state goes through the file each time."""
        monitor.write_config(self.settings, self.email)
        self.patch(get_public_ip=lambda: ip)
        for _ in range(minutes):
            self.now += 60
            monitor.run_check(monitor.load_state(), monitor.load_config(), self.now)

    def subjects(self):
        return [subject for subject, _ in self.sent]

    def answer(self, *answers):
        """Reply to the questions in this order."""
        self.patch(input=mock.Mock(side_effect=answers))

    def run_quietly(self, command, **options):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            command(**options)
        return output.getvalue()


class Outages(MonitorTest):
    def test_failover_and_return(self):
        self.check(PRIMARY, 3)
        self.check(OFFLINE)
        self.check(SECONDARY, 10)
        self.check(PRIMARY, 3)
        self.assertEqual(self.subjects(), [DOWN, "Fiber is back after 11 min"])
        rows = monitor.OUTAGES_FILE.read_text().splitlines()
        self.assertEqual(rows[1:], ["2026-12-10 12:04,2026-12-10 12:15,11"])

    def test_single_check_is_not_enough(self):
        self.check(PRIMARY, 3)
        self.check(SECONDARY)
        self.check(PRIMARY, 3)
        self.assertEqual(self.sent, [])

    def test_total_outage(self):
        self.check(PRIMARY, 3)
        self.check(OFFLINE, 3)
        self.check(PRIMARY)
        self.assertEqual(self.sent, [])
        self.check(OFFLINE, 10)
        self.check(PRIMARY)
        self.assertEqual(self.subjects(), ["No internet for 10 min"])

    def test_away_from_home(self):
        self.check(PRIMARY, 3)
        self.routers = set()
        self.check(SECONDARY, 60)
        self.routers = {ROUTER}
        self.check(PRIMARY, 3)
        self.assertEqual(self.sent, [])

    def test_switch_during_sleep_is_marked_approximate(self):
        self.check(PRIMARY, 3)
        self.now += 8 * 3600
        self.check(SECONDARY, 2)
        self.assertEqual(self.subjects(), [DOWN])
        self.assertIn("may have happened earlier", self.sent[0][1])

    def test_unwritable_history_does_not_lose_the_email(self):
        self.check(SECONDARY, 3)
        self.patch(record_outage=mock.Mock(side_effect=OSError("disk full")))
        self.check(PRIMARY, 2)
        self.assertEqual(self.subjects(), [DOWN, "Fiber is back after 3 min"])

    def test_monthly_summary(self):
        self.check(SECONDARY, 3)
        self.check(PRIMARY, 3)
        self.now = datetime(2027, 1, 1).timestamp()
        self.check(PRIMARY)
        subject, body = self.sent[-1]
        self.assertEqual(subject, "Fiber summary for December 2026")
        self.assertIn("ended this month: 1\nTotal duration: 3 min", body)


class Unrecognized(MonitorTest):
    def test_failed_lookup_is_reported_after_30_minutes(self):
        self.check(PRIMARY, 3)
        self.check(LOOKUP_FAILS, 30)
        self.assertEqual(self.sent, [])
        self.check(LOOKUP_FAILS, 60)
        self.assertEqual(self.subjects(), [BLIND])

    def test_new_provider_is_reported_once(self):
        unlisted = "Unlisted connection: VPN (AS64502)"
        self.check(VPN, 60)
        self.assertEqual(self.subjects(), [unlisted])
        self.check(PRIMARY, 3)
        self.check(VPN, 40)
        self.assertEqual(self.subjects(), [unlisted, BLIND])

    def test_secondary_added_during_the_outage(self):
        self.settings["secondary_as"] = ""
        self.check(PRIMARY, 3)
        self.check(SECONDARY, 20)
        self.settings["secondary_as"] = "64501"
        self.check(SECONDARY, 2)
        self.assertEqual(self.subjects(), ["Unlisted connection: MobileCo (AS64501)", DOWN])
        self.assertEqual(monitor.load_state()["outage_since"], START + 4 * 60)


class EmailQueue(MonitorTest):
    def setUp(self):
        super().setUp()
        self.errors = {}
        self.attempts = []
        self.state = {}

        def send(cfg, subject, body):
            self.attempts.append(subject)
            if subject in self.errors:
                raise self.errors[subject]
            self.sent.append((subject, body))

        self.patch(send_email=send)
        for subject in ("first", "second"):
            monitor.queue_email(self.state, subject, "")

    def send(self, after=0):
        self.now += after
        monitor.send_pending_emails(self.state, {"server": "smtp.example.com"}, self.now)

    def waiting(self):
        return [message["subject"] for message in self.state["emails"]]

    def test_refused_email_does_not_block_the_others(self):
        for error in (smtplib.SMTPDataError(550, b"no"), smtplib.SMTPSenderRefused(550, b"no", "me"),
                      smtplib.SMTPRecipientsRefused({"me": (550, b"no")})):
            with self.subTest(type(error).__name__):
                self.sent, self.state = [], {}
                for subject in ("first", "second"):
                    monitor.queue_email(self.state, subject, "")
                self.errors = {"first": error}
                self.send()
                self.assertEqual((self.subjects(), self.waiting()), (["second"], ["first"]))

    def test_refused_email_is_retried_then_set_aside(self):
        self.errors = {"first": smtplib.SMTPDataError(550, b"no")}
        self.send()
        self.send(after=60)
        self.assertEqual(self.attempts.count("first"), 1)
        for delay in monitor.REFUSED_RETRY_DELAYS:
            self.assertEqual(self.waiting(), ["first"])
            self.send(after=delay)
        self.assertEqual(self.waiting(), [])
        self.assertEqual([m["subject"] for m in self.state["refused_emails"]], ["first"])

    def test_refused_email_can_still_succeed(self):
        self.errors = {"first": smtplib.SMTPDataError(550, b"quota")}
        self.send()
        self.errors = {}
        self.send(after=300)
        self.assertEqual((self.subjects(), self.waiting()), (["second", "first"], []))

    def test_temporary_errors_keep_everything_in_order(self):
        for error in (OSError("no route"), smtplib.SMTPServerDisconnected("closed"),
                      smtplib.SMTPDataError(451, b"later"), smtplib.SMTPConnectError(554, b"busy"),
                      smtplib.SMTPRecipientsRefused({"me": (450, b"later")})):
            with self.subTest(type(error).__name__):
                self.errors = {"first": error}
                self.send(after=60)
                self.assertEqual((self.sent, self.waiting()), ([], ["first", "second"]))
        self.errors = {}
        self.send(after=60)
        self.assertEqual(self.subjects(), ["first", "second"])

    def test_rejected_password_waits_an_hour(self):
        self.errors = {"first": smtplib.SMTPAuthenticationError(535, b"no")}
        self.send()
        self.send(after=3500)
        self.assertEqual(self.attempts, ["first"])
        self.errors = {}
        self.send(after=100)
        self.assertEqual(self.waiting(), [])


class Setup(MonitorTest):
    def setUp(self):
        super().setUp()
        self.patch(get_public_ip=lambda: PRIMARY, install_service=mock.Mock())
        self.patch(getpass=mock.Mock(getpass=lambda prompt: "secret"), shutil=mock.Mock())

    CONNECTIONS = ("Fiber", "fiber", "SIM", "7", "1", "abc", "64500", "")
    REST = ("wrong", "someone@" + "hotmail.com", "me@example.com", "smtp.example.com", "", "", "y", "y", "y", "y")

    def test_wrong_answers_are_asked_again(self):
        self.answer(*self.CONNECTIONS, *self.REST)
        self.run_quietly(monitor.setup)
        cfg = monitor.load_config()
        self.assertEqual((cfg["primary_name"], cfg["primary_as"]), ("Fiber", {64500}))
        self.assertEqual((cfg["secondary_name"], cfg["secondary_as"]), ("SIM", set()))
        self.assertEqual((cfg["home_router"], cfg["password"]), (ROUTER, "secret"))
        self.assertEqual(self.subjects(), ["WAN failover alert test"])
        monitor.install_service.assert_called_once_with()

    def test_dry_run_changes_nothing(self):
        self.answer(*self.CONNECTIONS, *self.REST)
        output = self.run_quietly(monitor.setup, dry_run=True)
        self.assertIn("Nothing was changed", output)
        self.assertEqual((self.sent, list(self.folder.iterdir())), ([], []))
        monitor.install_service.assert_not_called()

    def test_connections_keeps_the_email_account(self):
        monitor.write_config(self.settings, self.email)
        self.answer("Cable", "", "")
        self.run_quietly(monitor.change_connections)
        settings, email = monitor.read_config()
        self.assertEqual((settings, email), (dict(self.settings, primary_name="Cable"), self.email))

    def test_settings_file_is_private(self):
        monitor.write_config(self.settings, self.email)
        self.assertEqual(monitor.CONFIG_FILE.stat().st_mode & 0o777, 0o600)


@unittest.skipUnless(monitor.fcntl, "needs fcntl")
class SingleInstance(MonitorTest):
    def test_second_monitor_is_refused(self):
        monitor.write_config(self.settings, self.email)
        self.patch(run_check=mock.Mock())
        first = monitor.acquire_lock()
        with self.assertRaisesRegex(SystemExit, "already running"):
            monitor.monitor()
        monitor.run_check.assert_not_called()
        first.close()
        monitor.acquire_lock().close()


class Lookups(unittest.TestCase):
    def test_public_ip_formats(self):
        for text in ("fl=1\nip=192.0.2.1\nts=2", "192.0.2.1"):
            with mock.patch.object(monitor, "fetch", return_value=text):
                self.assertEqual(monitor.get_public_ip(), "192.0.2.1")
        with mock.patch.object(monitor, "fetch", return_value="<html>"):
            self.assertIsNone(monitor.get_public_ip())

    def test_provider_falls_back_to_the_second_service(self):
        answers = [OSError("down"), json.dumps({"asn": "AS64500", "asn_org": "CityNet"})]
        with mock.patch.object(monitor, "fetch", side_effect=answers):
            self.assertEqual(monitor.get_provider("192.0.2.1"), (64500, "CityNet"))

    def test_standard_folders(self):
        default = Path.home() / ".config"
        for value, expected in (("/custom", Path("/custom")), ("", default), ("relative", default)):
            with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": value}):
                self.assertEqual(monitor.xdg_folder("XDG_CONFIG_HOME", ".config"), expected)

    def test_service_file_escapes_the_path(self):
        with mock.patch.object(monitor, "__file__", "/tmp/my $odd 100% dir/wan_failover_alert.py"):
            self.assertIn('/my $$odd 100%% dir/wan_failover_alert.py"\n', monitor.service_text())


if __name__ == "__main__":
    unittest.main()
