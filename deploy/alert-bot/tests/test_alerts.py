import unittest

from helpers import OWNER, READER, make_manager

from xosting_alert.alerts import Finding, human_duration


def crit(key="nginx", text="nginx down", need=1):
    return Finding(key, "critical", text, need)


def warn(key="disk:/", text="disk 85%", need=1):
    return Finding(key, "warning", text, need)


class AlertRulesTest(unittest.TestCase):
    def setUp(self):
        self.am, self.tg, self.state, self.clock = make_manager()

    def test_warning_is_sent_once_to_both_recipients(self):
        for _ in range(5):
            self.am.process("system", [warn()])
            self.clock.advance(60)
        self.assertEqual(len(self.tg.texts(OWNER)), 1)
        self.assertEqual(len(self.tg.texts(READER)), 1)
        self.assertIn("OGOHLANTIRISH", self.tg.texts(OWNER)[0])
        self.assertIn("disk 85%", self.tg.texts(OWNER)[0])

    def test_critical_repeats_every_30_minutes_not_sooner(self):
        self.am.process("units", [crit()])
        self.assertEqual(len(self.tg.texts(OWNER)), 1)
        for _ in range(29):
            self.clock.advance(60)
            self.am.process("units", [crit()])
        self.assertEqual(len(self.tg.texts(OWNER)), 1)  # 29 min: no repeat yet
        self.clock.advance(60)
        self.am.process("units", [crit()])
        texts = self.tg.texts(OWNER)
        self.assertEqual(len(texts), 2)
        self.assertIn("HALI HAM KRITIK", texts[1])
        self.assertIn("30 daq", texts[1])

    def test_resolved_message_after_sent_alert(self):
        self.am.process("units", [crit()])
        self.clock.advance(300)
        self.am.process("units", [])
        texts = self.tg.texts(OWNER)
        self.assertEqual(len(texts), 2)
        self.assertIn("HAL QILINDI", texts[1])
        self.assertIn("5 daq", texts[1])
        self.assertEqual(self.am.active(), {})

    def test_need_suppresses_single_blips(self):
        self.am.process("https", [crit("u", need=2)])
        self.am.process("https", [])           # blip cleared before it counted
        self.assertEqual(self.tg.sent, [])
        self.am.process("https", [crit("u", need=2)])
        self.am.process("https", [crit("u", need=2)])
        self.assertEqual(len(self.tg.texts(OWNER)), 1)

    def test_checks_do_not_resolve_each_others_alerts(self):
        self.am.process("units", [crit()])
        self.am.process("system", [])
        self.assertIn("units:nginx", self.am.active())
        self.assertEqual(len(self.tg.texts(OWNER)), 1)

    def test_escalation_and_downgrade(self):
        self.am.process("system", [warn()])
        self.am.process("system", [Finding("disk:/", "critical", "disk 92%")])
        self.am.process("system", [warn(text="disk 86%")])
        texts = self.tg.texts(OWNER)
        self.assertEqual(len(texts), 3)
        self.assertIn("KRITIK", texts[1])
        self.assertIn("pasaydi", texts[2])

    def test_mute_holds_alerts_until_it_ends(self):
        self.am.mute(3600)
        self.am.process("units", [crit()])
        self.am.process("system", [warn()])
        self.assertEqual(self.tg.sent, [])
        self.clock.advance(3601)
        self.am.process("units", [crit()])
        self.am.process("system", [warn()])
        self.assertEqual(len(self.tg.texts(OWNER)), 2)

    def test_resolved_still_sent_while_muted_if_alert_was_sent(self):
        self.am.process("units", [crit()])
        self.am.mute(3600)
        self.am.process("units", [])
        self.assertIn("HAL QILINDI", self.tg.texts(OWNER)[-1])

    def test_unsent_alert_clears_silently(self):
        self.am.mute(3600)
        self.am.process("units", [crit()])
        self.am.process("units", [])
        self.assertEqual(self.tg.sent, [])

    def test_events_ignore_mute_and_dedupe_by_key(self):
        self.am.mute(3600)
        self.am.event("SSH login", key="k1")
        self.am.event("SSH login", key="k1")
        self.am.event("other", key=None)
        self.assertEqual(len(self.tg.texts(OWNER)), 2)

    def test_failed_delivery_goes_to_outbox_and_is_retried(self):
        self.tg.fail = True
        self.am.process("units", [crit()])
        self.assertEqual(len(self.state.data["outbox"]), 2)
        self.tg.fail = False
        self.clock.advance(120)
        self.am.sender.flush()
        self.assertEqual(self.state.data["outbox"], [])
        self.assertTrue(self.tg.texts(OWNER)[0].startswith("⏳"))

    def test_outbox_drops_messages_older_than_a_day(self):
        self.tg.fail = True
        self.am.process("units", [crit()])
        self.tg.fail = False
        self.clock.advance(25 * 3600)
        self.am.sender.flush()
        self.assertEqual(self.tg.sent, [])

    def test_state_survives_restart(self):
        self.am.process("units", [crit()])
        self.state.save()
        from xosting_alert.alerts import State
        reloaded = State(self.state.path)
        self.assertEqual(reloaded.data["alerts"]["units:nginx"]["notified"], "critical")

    def test_human_duration(self):
        self.assertEqual(human_duration(30), "1 daq dan kam")
        self.assertEqual(human_duration(5 * 60), "5 daq")
        self.assertEqual(human_duration(2 * 3600 + 600), "2 soat 10 daq")
        self.assertEqual(human_duration(26 * 3600 + 120), "1 kun 2 soat")


if __name__ == "__main__":
    unittest.main()
