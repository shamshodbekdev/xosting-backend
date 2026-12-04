import json
import unittest
from datetime import date

import helpers  # noqa: F401  (sets sys.path)

from xosting_alert import checks

KEY = ("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEWfza0/QJmdPoraIoN2/pxcygcitmdrtIBxV47S+C3m "
       "test@example")
KEY_FP = "SHA256:WdBxHWimp9Jss/4tSbOyepu9KTIzOcqgHuLamIN9LUg"  # from ssh-keygen -lf


class ParserTest(unittest.TestCase):
    def test_mounts_skip_cagefs_and_duplicates(self):
        text = (
            "/dev/vda4 / xfs rw,usrquota 0 0\n"
            "proc /proc proc rw 0 0\n"
            "/dev/vda3 /boot xfs rw 0 0\n"
            "/dev/vda4 /usr/share/cagefs-skeleton/var/lib/mysql xfs rw 0 0\n"
            "/dev/vda4 /var/lib/docker/overlay2/x/merged xfs rw 0 0\n"
            "overlay /var/lib/docker/overlay2/y/merged overlay rw 0 0\n"
        )
        self.assertEqual(checks.parse_mounts(text),
                         [("/dev/vda4", "/", "xfs"), ("/dev/vda3", "/boot", "xfs")])

    def test_meminfo(self):
        text = "MemTotal: 1000 kB\nMemFree: 100 kB\nMemAvailable: 250 kB\n"
        self.assertAlmostEqual(checks.parse_meminfo(text), 75.0)

    def test_ssh_accepted(self):
        msg = ("Accepted publickey for root from 203.0.113.7 port 39339 ssh2: ED25519 "
               "SHA256:abc")
        self.assertEqual(checks.parse_ssh_accepted(msg), ("root", "203.0.113.7", "publickey"))
        self.assertIsNone(checks.parse_ssh_accepted("Failed password for root from 1.2.3.4"))
        self.assertIsNone(checks.parse_ssh_accepted(""))

    def test_uid0(self):
        text = ("root:x:0:0:root:/root:/bin/bash\nbin:x:1:1::/bin:/sbin/nologin\n"
                "xostingapi:x:0:0::/root:/sbin/nologin\n")
        self.assertEqual(checks.parse_uid0(text), ["root", "xostingapi"])

    def test_key_fingerprint_matches_ssh_keygen(self):
        text = f"# comment\n\n{KEY}\nfrom=\"10.0.0.1\",no-pty {KEY.replace('test@example', 'x')}\n"
        fps = checks.key_fingerprints(text)
        self.assertEqual(list(fps), [KEY_FP])  # same key twice -> one entry
        self.assertTrue(fps[KEY_FP].startswith("ssh-ed25519"))
        self.assertEqual(checks.key_fingerprints("ssh-rsa !!!notbase64 x"), {})

    def test_dbctl_restricted(self):
        text = (" USER             REASON  PERIOD  LEVEL   TIME LEFT(s)\n"
                " utest0126        cpu     current 4       59\n")
        self.assertEqual(checks.parse_dbctl_restricted(text),
                         [{"user": "utest0126", "reason": "cpu", "level": "4", "left": "59"}])
        self.assertEqual(checks.parse_dbctl_restricted(text.splitlines()[0]), [])

    def test_xfs_quota_report(self):
        text = ("root         18910444          0          0     00 [--------]\n"
                "#42                 0          0          0     00 [--------]\n"
                "xosting       4800000    5000000    5242880     00 [--------]\n")
        rows = checks.parse_xfs_quota(text)
        self.assertEqual(rows[2], {"name": "xosting", "used": 4800000, "soft": 5000000,
                                   "hard": 5242880})

    def test_lve_faults(self):
        data = {"data": [{"ID": 3, "EPf": 0, "PMemF": 0, "lEP": 20},
                         {"ID": 1013, "EPf": 40, "PMemF": 70, "NprocF": 0, "lIOPS": 1024,
                          "mIOPS": 3}]}
        self.assertEqual(checks.lve_faults(data), {1013: {"EPf": 40, "PMemF": 70}})

    def test_licctl_expire(self):
        text = "OS: CloudLinux 9.9 (x86_64)\nManager: ispmgr\nExpire: 2027-01-01\n"
        self.assertEqual(checks.parse_licctl_expire(text), date(2027, 1, 1))
        self.assertIsNone(checks.parse_licctl_expire("garbage"))

    def test_rdap_expiration(self):
        data = {"events": [{"eventAction": "registration", "eventDate": "2026-10-23T16:54:19Z"},
                           {"eventAction": "expiration", "eventDate": "2027-10-23T16:54:19Z"}]}
        self.assertEqual(checks.rdap_expiration(data).isoformat(), "2027-10-23T16:54:19+00:00")
        self.assertIsNone(checks.rdap_expiration({"events": []}))

    def test_dnsbl_answer(self):
        self.assertEqual(checks.dnsbl_answer(""), "clean")
        self.assertEqual(checks.dnsbl_answer("127.0.0.2\n"), "listed")
        self.assertEqual(checks.dnsbl_answer("127.255.255.254\n"), "error")  # Spamhaus refusal
        self.assertEqual(checks.dnsbl_answer("8.8.8.8\n"), "error")

    def test_cert_severity_under_10_days_is_critical(self):
        day = 86400
        self.assertIsNone(checks.cert_severity(30 * day, 14, 10))
        self.assertIsNone(checks.cert_severity(14 * day, 14, 10))
        self.assertEqual(checks.cert_severity(13.9 * day, 14, 10), "warning")
        self.assertEqual(checks.cert_severity(10 * day, 14, 10), "warning")
        self.assertEqual(checks.cert_severity(9.9 * day, 14, 10), "critical")
        self.assertEqual(checks.cert_severity(-1, 14, 10), "critical")  # expired

    def test_docker_ps(self):
        lines = [json.dumps({"Names": "xosting-api-1", "State": "running",
                             "Status": "Up 3 hours (healthy)"}),
                 "garbage"]
        self.assertEqual(checks.parse_docker_ps("\n".join(lines)),
                         {"xosting-api-1": {"state": "running", "status": "Up 3 hours (healthy)"}})

    def test_backup_stamp(self):
        self.assertEqual(checks.parse_backup_stamp("20261202T154615Z"), 1796226375.0)
        self.assertIsNone(checks.parse_backup_stamp("latest"))

    def test_duration(self):
        cases = {"30m": 1800, "30": 1800, "2h": 7200, "1d": 86400, "45daq": 2700,
                 "3soat": 10800, "2kun": 172800, "2 h": 7200}
        for text, seconds in cases.items():
            self.assertEqual(checks.parse_duration(text), seconds, text)
        for bad in ("", "abc", "-5m", "5w"):
            self.assertIsNone(checks.parse_duration(bad), bad)


if __name__ == "__main__":
    unittest.main()


def test_malware_news_reports_only_new_findings():
    from xosting_alert.checks import malware_news

    report = {"infected": [
        {"path": "/var/www/u1/data/www/a.php", "signature": "Php.Webshell-1", "account": "u1"},
        {"path": "/var/www/u2/data/www/b.php", "signature": "Php.Malware-2", "account": "u2"},
    ]}
    assert len(malware_news(report, [])) == 2
    seen = ["/var/www/u1/data/www/a.php|Php.Webshell-1"]
    assert [f["account"] for f in malware_news(report, seen)] == ["u2"]
