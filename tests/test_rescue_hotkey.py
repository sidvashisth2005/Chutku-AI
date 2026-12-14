"""Rescue slice 1 (2026-12-14): Ctrl+Alt+Space always answers, and the presence poll never touches the disk path code.

The owner: "neither hot keys respond properly". Found: a failed hotkey registration ended its thread silently, every
offline press spoke a full sentence before listening, and each presence poll built a new ActionControl (Path.resolve),
where HTTP workers were caught in the hang dumps."""
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch

from chutku.dashboard import DashboardServer
from chutku.voice import handsfree


class FakeUser32:
    """user32 with plain functions (ctypes sets .argtypes on them)."""

    def __init__(self, results):
        results = list(results)

        def register(hwnd, ident, modifiers, key):
            return results.pop(0) if ident == 7 and results else True

        def get_message(*args):
            return 0   # WM_QUIT at once: the listener's message loop ends

        def unregister(*args):
            return True
        self.RegisterHotKey, self.GetMessageW, self.UnregisterHotKey = register, get_message, unregister


class FakeKernel32:
    GetCurrentThreadId = staticmethod(lambda: 1)


class HotkeyRetryTests(unittest.TestCase):
    def run_listener(self, results):
        user = FakeUser32(results)
        failures = []
        listener = handsfree.HotkeyListener(lambda: None, on_failed=failures.append)
        listener.RETRY_SECONDS = 0.01
        with patch.object(handsfree.ctypes, "WinDLL", side_effect=lambda name, **kw: user if name == "user32"
                          else FakeKernel32()), \
                patch.object(handsfree.ctypes, "get_last_error", return_value=1409), \
                patch.object(handsfree.sys, "platform", "win32"):
            listener.run()
        return listener, failures

    def test_a_taken_hotkey_is_reported_once_and_retried_until_it_works(self):
        listener, failures = self.run_listener([False, False, False, True])
        self.assertEqual(len(failures), 1)                 # one notification, not one every 30 s
        self.assertIn("1409", failures[0])                 # ERROR_HOTKEY_ALREADY_REGISTERED is named
        self.assertTrue(listener.registered.is_set())      # ... and it works once the old owner lets go
        self.assertFalse(listener.failed.is_set())
        self.assertIsNone(listener.error)

    def test_stop_ends_the_retry_wait(self):
        user = FakeUser32([False] * 1000)
        listener = handsfree.HotkeyListener(lambda: None)
        listener.RETRY_SECONDS = 30
        with patch.object(handsfree.ctypes, "WinDLL", side_effect=lambda name, **kw: user if name == "user32"
                          else FakeKernel32()), patch.object(handsfree.sys, "platform", "win32"):
            thread = threading.Thread(target=listener.run)
            thread.start()
            time.sleep(0.1)
            listener.stopping.set()
            thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertFalse(listener.registered.is_set())


class PressTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.server = DashboardServer(Path(self.temp.name), port=0)
        self.spoken = []
        self.server._speak = self.spoken.append
        self.server.voice_replies = True
        self.server.preferences.update({"conversation": True})   # the owner's setting: Gemini Live first

    def tearDown(self):
        self.server.server_close()
        self.temp.cleanup()

    def test_offline_the_reason_is_said_once_not_before_every_press(self):
        def no_live(command=None):
            self.server.live_error = "internet nahi mil raha"
            return False
        with patch.object(self.server, "start_live", side_effect=no_live), \
                patch.object(self.server, "voice_request", return_value=(None, "", "nothing heard")), \
                patch.object(handsfree, "chime"), patch("chutku.vision.remember_moment"):
            for _ in range(3):
                self.server.handsfree_request()
        reasons = [s for s in self.spoken if "internet nahi mil raha" in s]
        self.assertEqual(len(reasons), 1, self.spoken)

    def test_the_presence_poll_builds_no_new_action_control(self):
        import chutku.dashboard_presence as presence
        self.server.presence_state()   # the first poll makes the one it keeps
        with patch.object(presence, "ActionControl", side_effect=AssertionError("built again")):
            for _ in range(5):
                state = self.server.presence_state()
        self.assertIn("phase", state)

    def test_an_aborted_poll_is_not_an_error(self):
        # WinError 10053: the presence watcher gave up before the reply was written (724 tracebacks in the log)
        from chutku.dashboard import DashboardHandler
        handler = DashboardHandler.__new__(DashboardHandler)
        handler.server = self.server
        sent = []
        handler.send_response = lambda code: sent.append(code)
        handler.send_header = lambda *args: None
        handler.end_headers = lambda: None

        class Aborting:
            def write(self, data):
                raise ConnectionAbortedError(10053, "aborted")
        handler.wfile = Aborting()
        handler._reply(200, {"phase": "idle"})   # must not raise
        self.assertEqual(sent, [200])


class StartupLoadTests(unittest.TestCase):
    def test_a_folder_inside_another_root_is_walked_once(self):
        from chutku import know_me
        with TemporaryDirectory() as temp:
            home = Path(temp)
            (home / "Downloads" / "Telegram Desktop").mkdir(parents=True)
            with patch.dict("os.environ", {"USERPROFILE": str(home)}),                     patch.object(know_me, "vlc_recent_paths", return_value=[]):
                roots = know_me.media_roots(base=temp)
        self.assertEqual([r.name for r in roots], ["Downloads"])

    def test_know_me_does_not_scan_during_start_up(self):
        from chutku import know_me
        stop = threading.Event()
        with TemporaryDirectory() as temp, patch.object(know_me, "refresh") as refresh:
            thread = threading.Thread(target=know_me.watch, args=(temp, stop), kwargs={"startup_delay": 60})
            thread.start()
            time.sleep(0.2)
            stop.set()
            thread.join(2)
        refresh.assert_not_called()


if __name__ == "__main__":
    unittest.main()
