import unittest
from unittest import mock

from helpers import OWNER, READER, STRANGER, make_manager

from xosting_alert.commands import Commands


def message(user_id, text, chat_id=None, chat_type="private", date=None):
    return {"update_id": 1, "message": {
        "message_id": 10, "date": date, "text": text,
        "from": {"id": user_id}, "chat": {"id": chat_id or user_id, "type": chat_type}}}


def button(user_id, data):
    return {"update_id": 2, "callback_query": {
        "id": "cb1", "data": data, "from": {"id": user_id},
        "message": {"message_id": 55, "chat": {"id": user_id}}}}


class CommandsTest(unittest.TestCase):
    def setUp(self):
        self.am, self.tg, self.state, self.clock = make_manager()
        self.calls = []

        def runner(cmd, timeout=30, input_bytes=None):
            self.calls.append(cmd)
            if cmd[:2] == ["systemctl", "is-active"]:
                return 0, "active\n"
            return 0, ""

        self.cmd = Commands(self.am.cfg, self.tg, self.am, self.state, runner=runner,
                            clock=self.clock)
        self.cmd.status_text = lambda: "STATUS"  # reads /proc; tested live

    def send(self, user_id, text, **kw):
        self.cmd.handle(message(user_id, text, date=self.clock() - 1, **kw))

    def test_strangers_are_ignored_silently(self):
        self.send(STRANGER, "/status")
        self.send(STRANGER, "/restart nginx")
        self.assertEqual(self.tg.sent, [])
        self.cmd.handle(button(STRANGER, "rs:anything"))
        self.assertEqual(self.tg.answers, [])

    def test_group_chats_are_ignored_even_for_owner(self):
        self.send(OWNER, "/status", chat_id=-100123, chat_type="supergroup")
        self.assertEqual(self.tg.sent, [])

    def test_stale_commands_are_ignored(self):
        self.cmd.handle(message(OWNER, "/status", date=self.clock() - 3600))
        self.assertEqual(self.tg.sent, [])

    def test_readonly_user_gets_read_commands(self):
        self.send(READER, "/status")
        self.assertEqual(self.tg.texts(READER), ["STATUS"])

    def test_readonly_user_cannot_restart_or_mute(self):
        self.send(READER, "/restart nginx")
        self.send(READER, "/mute 1h")
        self.assertEqual(len(self.tg.texts(READER)), 2)
        self.assertTrue(all("faqat server egasi" in t for t in self.tg.texts(READER)))
        self.assertFalse(self.am.is_muted())
        self.assertNotIn(["systemctl", "restart", "nginx"], self.calls)

    def test_help_differs_by_role(self):
        self.send(OWNER, "/help")
        self.send(READER, "/help")
        self.assertIn("/restart", self.tg.texts(OWNER)[0])
        self.assertNotIn("/restart", self.tg.texts(READER)[0])

    def test_restart_outside_whitelist_is_refused(self):
        self.send(OWNER, "/restart sshd")
        self.assertIn("Ruxsat etilganlar", self.tg.texts(OWNER)[0])
        self.assertIsNone(self.tg.sent[0][2])  # no buttons
        self.assertEqual(self.calls, [])

    def _request_restart(self):
        self.send(OWNER, "/restart nginx")
        buttons = self.tg.sent[-1][2]
        return buttons[0][0]["callback_data"], buttons[0][1]["callback_data"]

    @mock.patch("xosting_alert.commands.time.sleep")
    def test_restart_needs_confirmation_and_runs_once(self, _sleep):
        confirm, _cancel = self._request_restart()
        self.assertEqual(self.calls, [])  # nothing happens before the button
        self.cmd.handle(button(OWNER, confirm))
        self.assertIn(["systemctl", "restart", "nginx"], self.calls)
        self.assertIn("active", self.tg.edits[-1][2])
        # audit message to every recipient
        self.assertTrue(any("nginx" in t for t in self.tg.texts(READER)))
        self.calls.clear()
        self.cmd.handle(button(OWNER, confirm))  # second press: nonce already used
        self.assertEqual(self.calls, [])

    def test_restart_button_pressed_by_readonly_user_is_ignored(self):
        confirm, _ = self._request_restart()
        self.cmd.handle(button(READER, confirm))
        self.assertEqual(self.calls, [])
        self.assertEqual(self.tg.answers, [])

    def test_restart_cancel_and_expiry(self):
        confirm, cancel = self._request_restart()
        self.cmd.handle(button(OWNER, cancel))
        self.assertIn("bekor", self.tg.edits[-1][2])
        confirm, _ = self._request_restart()
        self.clock.advance(121)
        self.cmd.handle(button(OWNER, confirm))
        self.assertIn("muddati", self.tg.edits[-1][2])
        self.assertNotIn(["systemctl", "restart", "nginx"], self.calls)

    def test_owner_mute_and_unmute(self):
        self.send(OWNER, "/mute 30m")
        self.assertTrue(self.am.is_muted())
        self.assertTrue(any("o'chirildi" in t for t in self.tg.texts(READER)))
        self.send(OWNER, "/mute off")
        self.assertFalse(self.am.is_muted())
        self.send(OWNER, "/mute 8d")
        self.assertFalse(self.am.is_muted())
        self.assertIn("noto'g'ri", self.tg.texts(OWNER)[-1])


if __name__ == "__main__":
    unittest.main()
