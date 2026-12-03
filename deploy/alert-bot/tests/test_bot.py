import json
import logging
import os
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

from helpers import OWNER, TOKEN, Clock, FakeTelegram, make_config

from xosting_alert import checks
from xosting_alert.alerts import Finding, SkipCheck, State
from xosting_alert.main import Bot
from xosting_alert.telegram import RedactFilter


def make_bot(clock=None, **cfg):
    clock = clock or Clock()
    state = State(os.path.join(tempfile.mkdtemp(), "state.json"))
    tg = FakeTelegram()
    return Bot(make_config(**cfg), state, tg, clock), tg, clock


def fake_run(responses):
    """responses: {first two argv words joined: (rc, output) or callable}."""
    calls = []

    def run(cmd, timeout=30, input_bytes=None):
        calls.append(cmd)
        for prefix, answer in responses.items():
            if " ".join(cmd).startswith(prefix):
                return answer(cmd) if callable(answer) else answer
        return 0, ""
    run.calls = calls
    return run


class BotLoopTest(unittest.TestCase):
    def test_failing_check_alerts_after_three_errors_and_keeps_state(self):
        bot, tg, clock = make_bot()
        calls = {"n": 0}

        def flaky(ctx):
            calls["n"] += 1
            if calls["n"] == 1:
                return [Finding("nginx", "critical", "nginx down")]
            raise checks.CheckError("systemctl timed out")

        with mock.patch.dict(checks.CHECKS, {"units": (flaky, 60)}, clear=True):
            for _ in range(4):
                bot.run_checks()
                clock.advance(60)
        texts = tg.texts(OWNER)
        self.assertIn("nginx down", texts[0])
        self.assertTrue(any("Tekshiruv ishlamayapti" in t for t in texts))
        # the nginx alert is neither resolved nor forgotten while the check is broken
        self.assertFalse(any("HAL QILINDI" in t for t in texts))
        self.assertIn("units:nginx", bot.alerts.active())

    def test_skipcheck_keeps_alerts(self):
        bot, tg, clock = make_bot()
        results = [[Finding("api", "critical", "api down")], SkipCheck("docker down")]

        def check(ctx):
            r = results.pop(0)
            if isinstance(r, Exception):
                raise r
            return r

        with mock.patch.dict(checks.CHECKS, {"containers": (check, 60)}, clear=True):
            bot.run_checks()
            clock.advance(60)
            bot.run_checks()
        self.assertIn("containers:api", bot.alerts.active())
        self.assertEqual(len(tg.texts(OWNER)), 1)

    def test_intervals_are_respected(self):
        bot, _tg, clock = make_bot()
        runs = []
        with mock.patch.dict(checks.CHECKS, {"tls": (lambda c: runs.append(1) or [], 3600)},
                             clear=True):
            bot.run_checks()
            clock.advance(60)
            bot.run_checks()
            clock.advance(3600)
            bot.run_checks()
        self.assertEqual(len(runs), 2)

    @mock.patch("xosting_alert.main.checks.run", return_value=(0, "rw,usrquota,grpquota"))
    def test_reboot_detection(self, _run):
        bot, tg, _ = make_bot()
        bot.startup("boot-1")                      # first start ever: baseline only
        self.assertEqual(tg.sent, [])
        bot.startup("boot-1")                      # service restart, same boot
        self.assertEqual(tg.sent, [])
        bot.startup("boot-2")                      # no clean-shutdown marker
        self.assertIn("KUTILMAGAN", tg.texts(OWNER)[-1])
        self.assertIn("yoqilgan", tg.texts(OWNER)[-1])
        bot.state.data["clean_shutdown"] = "boot-2"
        bot.startup("boot-3")
        self.assertIn("rejali", tg.texts(OWNER)[-1])

    @mock.patch("xosting_alert.main.checks.run", return_value=(0, "stopping\n"))
    def test_sigterm_during_shutdown_marks_clean(self, _run):
        bot, _tg, _ = make_bot()
        bot.state.data["boot_id"] = "boot-1"
        bot.on_sigterm()
        self.assertEqual(bot.state.data["clean_shutdown"], "boot-1")
        self.assertTrue(bot.stop.is_set())

    @mock.patch("xosting_alert.main.checks.run", return_value=(0, "running\n"))
    def test_sigterm_of_service_only_is_not_clean_reboot(self, _run):
        bot, _tg, _ = make_bot()
        bot.state.data["boot_id"] = "boot-1"
        bot.on_sigterm()
        self.assertNotIn("clean_shutdown", bot.state.data)

    def test_first_start_waits_for_next_summary_time(self):
        at = datetime(2026, 12, 2, 16, 29, tzinfo=timezone.utc).timestamp()  # 21:29 Tashkent
        bot, _tg, clock = make_bot(Clock(at))
        self.assertFalse(bot.summary_due())
        clock.advance(11 * 3600 + 31 * 60)                                  # next day 09:00
        self.assertTrue(bot.summary_due())

    def test_first_start_before_summary_time_reports_same_day(self):
        at = datetime(2026, 12, 3, 2, 0, tzinfo=timezone.utc).timestamp()   # 07:00 Tashkent
        bot, _tg, clock = make_bot(Clock(at))
        self.assertFalse(bot.summary_due())
        clock.advance(2 * 3600)                                             # 09:00
        self.assertTrue(bot.summary_due())

    def test_daily_summary_at_0900_tashkent(self):
        at = datetime(2026, 12, 3, 3, 59, tzinfo=timezone.utc).timestamp()  # 08:59 Tashkent
        bot, _tg, clock = make_bot(Clock(at))
        bot.state.data["last_summary"] = "2026-12-02"
        self.assertFalse(bot.summary_due())
        clock.advance(60)                                                   # 09:00
        self.assertTrue(bot.summary_due())
        bot.state.data["last_summary"] = "2026-12-03"
        self.assertFalse(bot.summary_due())
        clock.advance(86400)
        self.assertTrue(bot.summary_due())

    def test_redact_filter_hides_token_in_messages_and_tracebacks(self):
        record = logging.LogRecord("x", logging.ERROR, __file__, 1, "url %s", (f"/bot{TOKEN}/x",),
                                   None)
        try:
            raise ValueError(f"boom {TOKEN}")
        except ValueError:
            import sys
            record.exc_info = sys.exc_info()
        RedactFilter(TOKEN).filter(record)
        self.assertNotIn(TOKEN, record.getMessage())
        self.assertNotIn(TOKEN, record.exc_text)


class CheckFunctionsTest(unittest.TestCase):
    def ctx(self, run, state=None, **cfg):
        return checks.Context(make_config(**cfg), state if state is not None else {},
                              now=1_800_000_000.0, run=run)

    PAY_URL = "https://admin.example/dashboard/payments"

    def pay_run(self, data, listener="running"):
        row = {"waiting": [], "checkout_failed": 0,
               "humo_auto": False, **data}
        return fake_run({"docker exec": (0, json.dumps(row) + "\n"),
                         "docker inspect": (0 if listener else 1, (listener or "No such object") + "\n")})

    def test_payments_skip_without_url(self):
        with self.assertRaises(SkipCheck):
            checks.check_payments(self.ctx(self.pay_run({})))

    def test_payments_items_are_left_to_the_notice_bot(self):
        state = {"seen": ["DEP-1"]}
        waiting = [{"n": "DEP-2", "a": "120000.00", "m": "humo", "t": 1_800_000_000.0 - 30}]
        ctx = self.ctx(self.pay_run({"waiting": waiting}), state, payments_url=self.PAY_URL)
        self.assertEqual(checks.check_payments(ctx), [])
        self.assertEqual(ctx.events, [])  # billing-service sends these via @Xosting_Notice_bot
        self.assertNotIn("seen", state)

    def test_payments_alerts(self):
        old = [{"n": "DEP-9", "a": "1000.00", "m": "humo", "t": 1_800_000_000.0 - 2 * 3600}]
        run = self.pay_run({"waiting": old, "checkout_failed": 3, "humo_auto": True}, listener="exited")
        findings = {f.key: f for f in checks.check_payments(self.ctx(run, {"seen": []}, payments_url=self.PAY_URL))}
        self.assertEqual(findings["payments-waiting"].severity, "warning")
        self.assertEqual(findings["checkout-failing"].severity, "critical")
        self.assertIn("3 ta", findings["checkout-failing"].text)
        self.assertEqual(findings["humo-listener"].severity, "critical")

    def test_payments_listener_only_matters_when_humo_auto_is_on(self):
        run = self.pay_run({"humo_auto": False}, listener=None)
        self.assertEqual(checks.check_payments(self.ctx(run, {"seen": []}, payments_url=self.PAY_URL)), [])
        run = self.pay_run({"humo_auto": True}, listener=None)
        keys = [f.key for f in checks.check_payments(self.ctx(run, {"seen": []}, payments_url=self.PAY_URL))]
        self.assertEqual(keys, ["humo-listener"])

    CHAT_URL = "https://admin.example/dashboard/chat"
    NOW = 1_800_000_000.0

    def chat_run(self, rows, rc=0):
        return fake_run({"docker exec": (rc, json.dumps(rows) + "\n")})

    def test_chat_skip_without_url(self):
        with self.assertRaises(SkipCheck):
            checks.check_chat(self.ctx(self.chat_run([])))

    def test_chat_skip_when_db_down(self):
        with self.assertRaises(SkipCheck):
            checks.check_chat(self.ctx(self.chat_run([], rc=1), chat_url=self.CHAT_URL))

    def test_chat_quiet_while_waiting_is_short(self):
        rows = [{"n": "Ali", "p": "+998901234567", "t": self.NOW - 60}]
        self.assertEqual(checks.check_chat(self.ctx(self.chat_run(rows), chat_url=self.CHAT_URL)), [])

    def test_chat_reports_visitors_waiting_too_long(self):
        rows = [{"n": "Ali <b>", "p": "+998901234567", "t": self.NOW - 5 * 60},
                {"n": "Vali", "p": "+998911112233", "t": self.NOW - 30}]
        [finding] = checks.check_chat(self.ctx(self.chat_run(rows), chat_url=self.CHAT_URL))
        self.assertEqual((finding.key, finding.severity), ("chat-waiting", "warning"))
        self.assertIn("1 ta mijoz", finding.text)
        self.assertIn("Ali &lt;b&gt; (+998901234567, 5 daq.)", finding.text)
        self.assertNotIn("Vali", finding.text)
        self.assertIn(self.CHAT_URL, finding.text)

    def test_chat_lists_at_most_five(self):
        rows = [{"n": f"V{i}", "p": "+998900000000", "t": self.NOW - 600 - i} for i in range(7)]
        [finding] = checks.check_chat(self.ctx(self.chat_run(rows), chat_url=self.CHAT_URL))
        self.assertIn("7 ta mijoz", finding.text)
        self.assertIn("yana 2 ta", finding.text)

    def test_units(self):
        run = fake_run({"systemctl is-active": (3, "active\nfailed\n")})
        findings = checks.check_units(self.ctx(run))
        self.assertEqual([(f.key, f.severity) for f in findings], [("mysqld", "critical")])

    def test_containers_skip_when_docker_down(self):
        run = fake_run({"systemctl is-active docker": (3, "inactive\n")})
        with self.assertRaises(SkipCheck):
            checks.check_containers(self.ctx(run))

    def test_containers_missing_stopped_unhealthy(self):
        ps = "\n".join(json.dumps(r) for r in [
            {"Names": "xosting-api-1", "State": "running", "Status": "Up 1 hour (unhealthy)"},
            {"Names": "xosting-other-1", "State": "exited", "Status": "Exited (1)"}])
        run = fake_run({"systemctl is-active docker": (0, "active\n"), "docker ps": (0, ps)})
        findings = {f.key: f.text for f in checks.check_containers(self.ctx(run))}
        self.assertIn("nosog'lom", findings["xosting-api-1"])
        self.assertIn("yo'q", findings["xosting-db-1"])
        self.assertNotIn("xosting-other-1", findings)  # only expected containers count

    def test_ssh_logins_emit_events_once(self):
        state = {"last_us": 1_000}
        entry = {"__REALTIME_TIMESTAMP": "2000",
                 "MESSAGE": "Accepted publickey for root from 203.0.113.9 port 22 ssh2: X"}
        other = {"__REALTIME_TIMESTAMP": "3000", "MESSAGE": "Connection closed by 1.2.3.4"}
        old = {"__REALTIME_TIMESTAMP": "500", "MESSAGE": entry["MESSAGE"]}
        out = "\n".join(json.dumps(e) for e in (old, entry, other))
        ctx = self.ctx(fake_run({"journalctl": (0, out)}), state)
        checks.check_ssh_logins(ctx)
        self.assertEqual(len(ctx.events), 1)
        self.assertIn("203.0.113.9", ctx.events[0][1])
        self.assertEqual(state["last_us"], 3000)
        ctx2 = self.ctx(fake_run({"journalctl": (0, out)}), state)
        checks.check_ssh_logins(ctx2)
        self.assertEqual(ctx2.events, [])

    @mock.patch("xosting_alert.checks.time.sleep")
    def test_fail2ban_chain_missing_restarts_and_reports(self, _sleep):
        answers = iter([(1, "No chain"), (1, "No chain"), (0, "Chain f2b-sshd")])
        run = fake_run({"iptables": lambda cmd: next(answers),
                        "systemctl restart fail2ban": (0, "")})
        state = {}
        ctx = self.ctx(run, state)
        self.assertEqual(checks.check_fail2ban(ctx), [])
        self.assertIn(["systemctl", "restart", "fail2ban"], run.calls)
        self.assertIn("tiklandi", ctx.events[0][1])
        # within 10 minutes: no second restart, a critical finding instead
        run2 = fake_run({"iptables": (1, "No chain")})
        findings = checks.check_fail2ban(self.ctx(run2, state))
        self.assertEqual(findings[0].severity, "critical")
        self.assertNotIn(["systemctl", "restart", "fail2ban"], run2.calls)

    def test_fail2ban_chain_present(self):
        run = fake_run({"iptables": (0, "Chain f2b-sshd")})
        self.assertEqual(checks.check_fail2ban(self.ctx(run)), [])
        self.assertEqual(len(run.calls), 1)

    def test_exim_thresholds_and_spike(self):
        state = {}
        checks.check_exim(self.ctx(fake_run({"exim -bpc": (0, "3\n")}), state))
        findings = checks.check_exim(self.ctx(fake_run({"exim -bpc": (0, "120\n")}), state))
        keys = {f.key: f.severity for f in findings}
        self.assertEqual(keys, {"size": "warning", "spike": "warning"})

    def test_backup_age(self):
        d = tempfile.mkdtemp()
        os.mkdir(os.path.join(d, "20260101T000000Z"))
        run = fake_run({"systemctl show": (0, "success\n")})
        findings = checks.check_backup(self.ctx(run, backup_dir=d))
        self.assertEqual([f.key for f in findings], ["age"])
        os.mkdir(os.path.join(d, datetime.fromtimestamp(1_800_000_000 - 3600, timezone.utc)
                              .strftime("%Y%m%dT%H%M%SZ")))
        self.assertEqual(checks.check_backup(self.ctx(run, backup_dir=d)), [])
        failed = fake_run({"systemctl show": (0, "exit-code\n")})
        self.assertEqual([f.key for f in checks.check_backup(self.ctx(failed, backup_dir=d))],
                         ["failed"])

    def offsite_files(self, bucket="b", finished=None):
        d = tempfile.mkdtemp()
        env, status = os.path.join(d, "offsite.env"), os.path.join(d, "last.json")
        with open(env, "w") as fh:
            fh.write(f"S3_SECRET_ACCESS_KEY=secret\nS3_BUCKET={bucket}\n")
        if finished is not None:
            with open(status, "w") as fh:
                json.dump({"finished": finished}, fh)
        return {"offsite_env": env, "offsite_status": status}

    def test_offsite_unconfigured_is_a_warning(self):
        ok = fake_run({"systemctl show": (0, "\n")})
        [f] = checks.check_offsite(self.ctx(ok, **self.offsite_files(bucket="")))
        self.assertEqual((f.key, f.severity), ("offsite-unconfigured", "warning"))
        [f] = checks.check_offsite(self.ctx(ok, offsite_env="/nonexistent/offsite.env"))
        self.assertEqual(f.key, "offsite-unconfigured")
        self.assertNotIn("secret", f.text)

    def test_offsite_age_and_failure(self):
        ok = fake_run({"systemctl show": (0, "success\n")})
        now = 1_800_000_000.0
        self.assertEqual(checks.check_offsite(self.ctx(ok, **self.offsite_files(finished=now - 3600))), [])
        [f] = checks.check_offsite(self.ctx(ok, **self.offsite_files(finished=now - 40 * 3600)))
        self.assertEqual((f.key, f.severity), ("offsite-age", "critical"))
        [f] = checks.check_offsite(self.ctx(ok, **self.offsite_files()))
        self.assertIn("bir marta ham", f.text)
        failed = fake_run({"systemctl show": (0, "exit-code\n")})
        keys = [f.key for f in checks.check_offsite(self.ctx(failed, **self.offsite_files(finished=now)))]
        self.assertEqual(keys, ["offsite-failed"])

    def test_quota_off_and_not_permanent(self):
        run = fake_run({"findmnt": (0, "rw,noquota\n")})
        self.assertEqual([f.key for f in checks.check_quota(self.ctx(run))], ["off"])
        run = fake_run({"findmnt": (0, "rw,usrquota,grpquota\n"),
                        "grubby": (0, 'args="ro console=tty0"\n'),
                        "xfs_quota": (0, "alice 950 0 1000 00 [--]\nbob 10 0 1000 00 [--]\n")})
        keys = [f.key for f in checks.check_quota(self.ctx(run))]
        self.assertEqual(keys, ["not-permanent", "user:alice"])

    def test_tls_any_endpoint_under_10_days_is_critical(self):
        now, day = 1_800_000_000.0, 86400
        left = {"web:443": 9 * day, "isp:1500": 12 * day, "isp:993": 60 * day,
                "isp:587:smtp": 5 * day}
        probes = {ep: {"not_before": now - 80 * day, "not_after": now + secs,
                       "verify_error": None} for ep, secs in left.items()}
        probes["isp:993"]["verify_error"] = "self-signed certificate"
        with mock.patch.object(checks, "tls_probe", lambda ep, run: probes[ep]):
            findings = checks.check_tls(self.ctx(fake_run({}), tls_endpoints=list(left)))
        got = {f.key: f.severity for f in findings}
        self.assertEqual(got, {"web:443:expiry": "critical", "isp:1500:expiry": "warning",
                               "isp:587:smtp:expiry": "critical", "isp:993:trust": "warning"})

    def test_dnsbl_skips_unusable_lists(self):
        def dig(cmd):
            name = cmd[-2]
            if name.startswith("2.0.0.127.zen"):
                return 0, ""                      # refuses public resolvers
            if name.startswith("2.0.0.127."):
                return 0, "127.0.0.2\n"
            return (0, "127.0.0.2\n") if name.endswith("bad.example") else (0, "")
        ctx = self.ctx(fake_run({"dig": dig}), public_ip="82.23.250.213",
                       dnsbl_zones=["zen.spamhaus.org", "good.example", "bad.example"])
        findings = checks.check_dnsbl(ctx)
        self.assertEqual([f.key for f in findings], ["bad.example"])
        self.assertEqual(ctx.state["last"]["zen.spamhaus.org"], "unusable")


if __name__ == "__main__":
    unittest.main()


class HttpProbeTest(unittest.TestCase):
    def _serve(self, code):
        import http.server
        import threading

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(code)
                self.end_headers()

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_address[1]}/"

    def test_status_below_500_is_up(self):
        from xosting_alert.checks import http_probe
        self.assertIsNone(http_probe(self._serve(404)))

    def test_locked_panel_is_down(self):
        from xosting_alert.checks import http_probe
        self.assertEqual(http_probe(self._serve(423)), "HTTP 423")

    def test_server_error_is_down(self):
        from xosting_alert.checks import http_probe
        self.assertEqual(http_probe(self._serve(502)), "HTTP 502")
