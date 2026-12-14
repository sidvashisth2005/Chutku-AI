"""W6 (2026-10-29, HERMES_PLAN P1-P9): phone access through the owner's tailnet. The gates fail closed: wrong host,
wrong Tailscale login, no pairing, a revoked phone, a missing CSRF header, a missing PIN or a replayed approval are
all refused; control needs arming at the laptop; Funnel stops everything; nothing secret is logged."""
import http.client
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from chutku.remote import auth, control, server as remote_server, tailscale
from chutku.remote.auth import RemoteDenied, RemoteStore

HOST, LOGIN = "laptop.tail1234.ts.net", "owner@example.com"


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class AuthTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.clock = Clock()
        self.store = RemoteStore(Path(self.temp.name), clock=self.clock)
        self.addCleanup(self.temp.cleanup)

    def test_pairing_code_is_single_use_and_expires(self):
        code = self.store.new_pairing_code()
        paired = self.store.pair(code, "Pixel", "4321")
        self.assertTrue(paired["credential"].startswith(paired["device_id"] + "."))
        with self.assertRaises(RemoteDenied):
            self.store.pair(code, "Second", "1111")                # used
        code = self.store.new_pairing_code()
        self.clock.now += auth.PAIR_SECONDS + 1
        with self.assertRaises(RemoteDenied):
            self.store.pair(code, "Late", "1111")                  # expired

    def test_five_wrong_codes_lock_pairing(self):
        code = self.store.new_pairing_code()
        for _ in range(auth.PAIR_ATTEMPTS):
            with self.assertRaises(RemoteDenied):
                self.store.pair("WRONG000", "x", "1234")
        with self.assertRaises(RemoteDenied):
            self.store.pair(code, "x", "1234")                     # even the right code is now refused

    def test_only_hashes_are_stored(self):
        paired = self.store.pair(self.store.new_pairing_code(), "Pixel", "4321")
        text = self.store.path.read_text(encoding="utf-8")
        self.assertNotIn(paired["credential"].split(".")[1], text)
        self.assertNotIn("4321", text)

    def test_five_wrong_pins_remove_the_phone(self):
        paired = self.store.pair(self.store.new_pairing_code(), "Pixel", "4321")
        for _ in range(auth.PIN_TRIES - 1):
            with self.assertRaises(RemoteDenied):
                self.store.login(paired["credential"], "0000")
        with self.assertRaises(RemoteDenied) as caught:
            self.store.login(paired["credential"], "0000")
        self.assertIn("removed", str(caught.exception))
        with self.assertRaises(RemoteDenied):
            self.store.login(paired["credential"], "4321")         # revoked: the right PIN no longer helps

    def test_sessions_expire_and_nonces_are_single_use_and_bound(self):
        paired = self.store.pair(self.store.new_pairing_code(), "Pixel", "4321")
        login = self.store.login(paired["credential"], "4321")
        self.assertEqual(self.store.session(login["token"])["device"], paired["device_id"])
        nonce = self.store.approval_nonce("s1", "step-a")
        with self.assertRaises(RemoteDenied):
            self.store.use_nonce(nonce, "s1", "step-b")            # another step
        nonce = self.store.approval_nonce("s1", "step-a")
        self.store.use_nonce(nonce, "s1", "step-a")
        with self.assertRaises(RemoteDenied):
            self.store.use_nonce(nonce, "s1", "step-a")            # replayed
        self.clock.now += auth.SESSION_SECONDS + 1
        with self.assertRaises(RemoteDenied):
            self.store.session(login["token"])

    def test_at_most_three_phones_and_rate_limit(self):
        for number in range(auth.MAX_DEVICES):
            self.store.pair(self.store.new_pairing_code(), f"p{number}", "1234")
        with self.assertRaises(RemoteDenied):
            self.store.pair(self.store.new_pairing_code(), "fourth", "1234")
        for _ in range(auth.RATE_PER_MINUTE):
            self.store.rate("d")
        with self.assertRaises(RemoteDenied):
            self.store.rate("d")
        # owner 2026-11-07: a live screen (3 frames/s) must not use up the general budget, and vice versa
        for _ in range(auth.RATES["frame"][0]):
            self.store.rate("d", "frame")
        with self.assertRaises(RemoteDenied):
            self.store.rate("d", "frame")
        self.store.rate("d", "input")
        self.store.rate("d", "poll")


class TailscaleTests(unittest.TestCase):
    def runner(self, funnel=False, logged_in=True, missing=False):
        def run(args):
            if missing:
                return 127, ""
            if args[:2] == ["status", "--json"]:
                return 0, json.dumps({"BackendState": "Running" if logged_in else "NeedsLogin",
                                      "Self": {"DNSName": HOST + ".", "UserID": 7},
                                      "User": {"7": {"LoginName": LOGIN}}})
            if args[:2] == ["funnel", "status"]:
                return 0, json.dumps({"AllowFunnel": {HOST + ":443": True}, "Web": {"8766": {}}} if funnel else {})
            return 0, ""
        return run

    def test_status_and_funnel(self):
        state = tailscale.status(runner=self.runner())
        self.assertEqual((state["host"], state["login"], state["logged_in"]), (HOST, LOGIN, True))
        self.assertFalse(tailscale.status(runner=self.runner(missing=True))["installed"])
        self.assertFalse(tailscale.status(runner=self.runner(logged_in=False))["logged_in"])
        self.assertTrue(tailscale.funnel_exposes(8766, runner=self.runner(funnel=True)))
        self.assertFalse(tailscale.funnel_exposes(8766, runner=self.runner()))
        self.assertTrue(tailscale.funnel_exposes(8766, runner=lambda args: (0, "not json")))   # unreadable: closed

    def test_one_button_connect_does_each_missing_step_in_order(self):
        # owner 2026-11-08: "a cakewalk": install Tailscale, sign in, turn phone access on, show the code
        from chutku.remote.manager import RemoteManager, DOWNLOAD
        state, launched, opened = {"installed": False, "logged_in": False}, [], []

        class Job:
            def __init__(self, lines=()):
                self.code, self.stdout = None, iter(lines)

            def poll(self):
                return self.code

            def wait(self):
                return 0

        def runner(args):
            if not state["installed"]:
                return 127, ""
            if args[:2] == ["status", "--json"]:
                return 0, json.dumps({"BackendState": "Running" if state["logged_in"] else "NeedsLogin",
                                      "Self": {"DNSName": HOST + ".", "UserID": 7}, "User": {"7": {"LoginName": LOGIN}}})
            return 0, "{}" if args[:2] == ["funnel", "status"] else ""
        jobs = []

        def launch(args, output=False):
            launched.append("login" if output else "winget")
            job = Job(["To authenticate, visit:\n", "\n", "\thttps://login.tailscale.com/a/abc123\n"] if output else ())
            jobs.append(job)
            return job
        fake_server = SimpleNamespace(serve_forever=lambda **k: None, stopped=threading.Event(), viewing=lambda: False,
                                      controlling=lambda: False)
        fake_server.stopped.set()
        with TemporaryDirectory() as temp, patch.object(tailscale, "executable", lambda: "tailscale.exe"):
            manager = RemoteManager(SimpleNamespace(base=Path(temp)), runner=runner, server_factory=lambda c, p: fake_server,
                                    launch=launch, browse=opened.append)
            self.assertEqual(manager.connect()["stage"], "installing")
            self.assertEqual(manager.connect()["stage"], "installing")          # pressed again: still one install
            self.assertEqual(launched, ["winget"])
            jobs[0].code = 1                                                       # winget failed
            failed = manager.connect()
            self.assertEqual((failed["stage"], failed["url"]), ("problem", DOWNLOAD))
            self.assertEqual(manager.connect()["stage"], "installing")          # the next press tries again
            self.assertEqual(launched, ["winget", "winget"])
            state["installed"] = True
            self.assertEqual(manager.connect()["stage"], "sign_in")
            for _ in range(50):
                if opened:
                    break
                time.sleep(0.02)
            self.assertEqual(opened, ["https://login.tailscale.com/a/abc123"])    # the sign-in page opened for the owner
            state["logged_in"] = True
            ready = manager.connect()
            self.assertEqual(ready["stage"], "ready")
            self.assertTrue(ready["code"] and "<svg" in ready["qr_svg"] and len(ready["phone_steps"]) == 3)
            self.assertTrue(manager.store.settings()["enabled"])
            self.assertEqual(manager.connect()["stage"], "ready")               # pressing again is harmless

    def test_manager_refuses_without_tailscale_or_with_funnel(self):
        from chutku.remote.manager import RemoteManager
        with TemporaryDirectory() as temp:
            core = type("Core", (), {"base": Path(temp)})()
            manager = RemoteManager(core, runner=self.runner(missing=True), server_factory=lambda c, p: None)
            self.assertFalse(manager.enable()["enabled"])
            manager = RemoteManager(core, runner=self.runner(funnel=True), server_factory=lambda c, p: None)
            self.assertIn("Funnel", manager.enable()["steps"])
            # always on (owner 2026-12-14): the switch stays on, but Funnel is refused and the running server's
            # watchdog stops a public exposure at once (test_funnel_stops_the_server_at_once)
            self.assertTrue(manager.store.settings()["enabled"])


class FakeInjector:
    def __init__(self):
        self.calls = []

    def pointer(self, kind, x, y, dy=0):
        self.calls.append(("pointer", kind, x, y))

    def text(self, text):
        self.calls.append(("text", text))

    def keys(self, parts):
        self.calls.append(("keys", tuple(parts)))


class ControlTests(unittest.TestCase):
    def session(self, window=None, locked=False, local=None):
        self.injector, self.logged = FakeInjector(), []
        return control.ControlSession(
            "base", inject=self.injector, log=self.logged.append, locked=lambda: locked,
            window=lambda: window or {"executable": "notepad.exe", "title": "Untitled - Notepad"},
            local_seen=lambda: local)

    def test_points_map_to_the_monitor_and_are_logged(self):
        session = self.session()
        session.pointer([{"kind": "tap", "x": 0.5, "y": 0.5}], (1920, 0, 1280, 720))   # second monitor
        self.assertEqual(self.injector.calls, [("pointer", "tap", 1920 + 640, 360)])
        self.assertEqual(self.logged[0]["origin"], "phone_control")
        with self.assertRaises(control.ControlRefused):
            session.pointer([{"kind": "tap", "x": 1.5, "y": 0}], (0, 0, 100, 100))

    def test_typed_text_is_never_logged(self):
        session = self.session()
        session.text("नमस्ते Chutku 123")
        self.assertEqual(self.injector.calls, [("text", "नमस्ते Chutku 123")])
        self.assertNotIn("नमस्ते", json.dumps(self.logged, ensure_ascii=False))
        self.assertEqual(self.logged[0]["script"], "Devanagari")

    def test_enter_in_a_command_window_needs_the_pin(self):
        session = self.session(window={"executable": "powershell.exe", "title": "Windows PowerShell"})
        with self.assertRaises(control.ControlRefused):
            session.text("dir", enter=True)
        with self.assertRaises(control.ControlRefused):
            session.keys("enter")
        self.assertEqual(self.injector.calls, [])                     # nothing reached PowerShell
        session.text("dir", enter=True, pin_ok=True)
        self.assertEqual(self.injector.calls[-1], ("keys", ("enter",)))

    def test_ctrl_alt_del_and_lock_are_impossible(self):
        session = self.session()
        for combo in ("ctrl+alt+del", "ctrl+alt+delete", "win+l"):
            with self.assertRaises(control.ControlRefused):
                session.keys(combo)
        with self.assertRaises(control.ControlRefused):
            self.session(locked=True).text("password")

    def test_the_laptop_always_wins(self):
        session = self.session(local=time.monotonic() - 2)              # someone touched the laptop 2 s ago
        with self.assertRaises(control.ControlRefused) as caught:
            session.pointer([{"kind": "tap", "x": 0.1, "y": 0.1}], (0, 0, 100, 100))
        self.assertIn("using the laptop", str(caught.exception))

    def test_only_a_real_click_key_or_big_move_is_someone_at_the_laptop(self):
        # owner 2026-11-08: "someone is using comes out of nowhere; until a click is registered from the PC or the mouse
        # moves too much, don't". Raw Input: injected input (the phone, Chutku) has no device and never counts.
        watcher = object.__new__(control.LocalInput)
        watcher.seen, watcher.moves, watcher.failed, watcher.ignored = None, [], False, 0
        watcher.note(True, click=True, now=10.0)                                       # injected click: not a person
        watcher.note(True, move=900, now=10.1)
        watcher.note(False, move=40, now=10.2)                                          # touchpad / mouse jitter
        watcher.note(False, move=40, now=10.6)
        watcher.note(False, move=40, now=11.5)                                          # 120 in 1.3 s: still jitter
        self.assertIsNone(watcher.seen)
        self.assertEqual(watcher.ignored, 2)
        watcher.note(False, move=120, now=11.7)                                         # 40 + 120 within 1 s: a real move
        self.assertEqual(watcher.seen, 11.7)
        watcher.note(False, click=True, now=20.0)
        watcher.note(False, key=True, now=21.0)
        self.assertEqual(watcher.seen, 21.0)
        clock = Clock()
        session = control.ControlSession("b", inject=FakeInjector(), log=lambda r: None, locked=lambda: False,
                                         window=lambda: {}, local_seen=lambda: 995.0, clock=clock)
        with self.assertRaises(control.ControlRefused) as caught:                       # seen 5 s ago: 5 s left
            session.pointer([{"kind": "tap", "x": 0.5, "y": 0.5}], (0, 0, 100, 100))
        self.assertIn("resumes in 5 s", str(caught.exception))
        clock.now += 5
        session.pointer([{"kind": "tap", "x": 0.5, "y": 0.5}], (0, 0, 100, 100))      # 10 s after: the phone again

    def test_smart_tap_lands_on_the_target_it_meant(self):
        asked = []

        def snap(x, y, radius, monitor):
            asked.append((x, y, radius))
            return (60, 40, {"kind": "button", "name": "OK", "rect": (50, 30, 20, 20)})
        self.injector, logged = FakeInjector(), []
        session = control.ControlSession("b", inject=self.injector, log=logged.append, locked=lambda: False,
                                         window=lambda: {"executable": "notepad.exe", "title": "x"},
                                         local_seen=lambda: None, snap=snap)
        answer = session.pointer([{"kind": "tap", "x": 0.4, "y": 0.2, "snap": 0.1}], (0, 0, 100, 100))
        self.assertEqual(self.injector.calls[-1], ("pointer", "tap", 60, 40))           # clicked the button's middle
        self.assertEqual(answer["target"], {"kind": "button", "name": "OK", "rect": [0.5, 0.3, 0.2, 0.2]})
        self.assertEqual(asked[-1], (40, 20, 10.0))                                    # reach: 0.1 of 100 px
        session.pointer([{"kind": "tap", "x": 0.4, "y": 0.2, "snap": 5}], (0, 0, 1000, 100))
        self.assertEqual(asked[-1][2], 80.0)                                           # never more than 80 px
        self.assertEqual(logged[-1]["target"], "button")
        before = len(asked)
        answer = session.pointer([{"kind": "tap", "x": 0.4, "y": 0.2}, {"kind": "down", "x": 0.1, "y": 0.1, "snap": 0.1}],
                                 (0, 0, 100, 100))
        self.assertEqual(len(asked), before)                                           # no reach, or a drag: as is
        self.assertNotIn("target", answer)
        self.assertEqual(self.injector.calls[-2], ("pointer", "tap", 40, 20))

    def test_moves_sent_three_at_a_time_are_all_applied(self):
        position = {"x": 500}

        def cursor():
            x = position["x"]
            time.sleep(0.002)          # another batch would read the same position here without the lock
            return x, 50
        injector = FakeInjector()
        injector.pointer = lambda kind, x, y, dy=0: position.update(x=x)
        session = control.ControlSession("b", inject=injector, log=lambda r: None, locked=lambda: False,
                                         window=lambda: {}, local_seen=lambda: None, cursor=cursor)
        threads = [threading.Thread(target=session.pointer, args=([{"kind": "nudge", "dx": 1, "dy": 0}] * 20,
                                                                   (0, 0, 1000, 100))) for _ in range(3)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(position["x"], 560)

    def test_gpu_capture_reuses_an_unchanged_frame_and_gives_up_to_gdi_when_lost(self):
        import sys
        from chutku import vision
        frames, released = [np.ones((4, 6, 4), np.uint8), None, RuntimeError("duplication lost")], []

        class Camera:
            width, height = 6, 4

            def grab(self):
                frame = frames.pop(0)
                if isinstance(frame, Exception):
                    raise frame
                return frame

            def release(self):
                released.append(True)
        with patch.dict(sys.modules, {"dxcam": SimpleNamespace(create=lambda output_color: Camera())}), \
                patch.object(vision, "_GPU", None):
            capturer = vision.Capturer()
            first = capturer._from_gpu(6, 4)
            self.assertTrue(first.window["gpu"])                                         # no checksum needed
            self.assertIs(capturer._from_gpu(6, 4), first)                               # nothing new: the same Shot
            self.assertIsNone(capturer._from_gpu(6, 4))                                  # lost: GDI takes over
            self.assertEqual(released, [True])
            self.assertGreater(capturer.gpu_retry, time.monotonic() + 4)                 # the GPU again in 5 s

    def test_phone_clicks_are_quick_and_exact(self):
        sent, slept = [], []
        with patch("chutku.vision._send", side_effect=lambda *events: sent.append(events)), \
                patch("chutku.vision.dpi_aware"), patch.object(control.time, "sleep", side_effect=slept.append):
            injector = control.Injector()
            injector.pointer("tap", 10, 10)
            injector.pointer("double", 10, 10)
            injector.pointer("right", 10, 10)
        self.assertEqual(sent, [((2, 0), (4, 0)), ((2, 0), (4, 0)), ((2, 0), (4, 0)), ((8, 0), (16, 0))])
        self.assertLessEqual(sum(slept), 0.1)                                            # was 0.11 s for one click

    def test_spoken_clicks_and_names(self):
        from chutku.remote import targets
        for said, name in (("Save pe click karo.", "save"), ("click on the Save button", "save"), ("OK dabao", "ok"),
                           ("सेव पे क्लिक करो", "sev"), ("Send button par click kar do", "send"), ("tap cancel", "cancel"),
                           ("hello how are you", None), ("मैं घर आ रहा हूँ", None)):
            self.assertEqual(control.spoken_click(said), name, said)
        self.assertEqual(targets.best_name("sev", ["Save as", "Save", "Cancel"]), 1)       # Hindi script read back
        self.assertEqual(targets.best_name("save", ["Save as", "Save"]), 1)                # exact beats a longer one
        self.assertEqual(targets.best_name("ok", ["Book", "OK"]), 1)
        self.assertIsNone(targets.best_name("delete everything", ["Save", "Cancel"]))       # nothing close: no click

    def test_switching_windows_needs_a_listed_window(self):
        fronted, logged = [], []
        session = control.ControlSession("b", inject=FakeInjector(), log=logged.append, locked=lambda: False,
                                         window=lambda: {}, local_seen=lambda: None,
                                         windows=lambda monitor: [{"id": 7, "title": "Notes", "app": "notepad.exe",
                                                                   "minimized": True, "rect": None}],
                                         front=fronted.append, rect=lambda hwnd, monitor: [0.1, 0.2, 0.5, 0.5])
        answer = session.focus(7, (0, 0, 100, 100))
        self.assertEqual((fronted, answer["window"]["rect"], answer["window"]["minimized"]), ([7], [0.1, 0.2, 0.5, 0.5], False))
        self.assertEqual(logged[-1]["kind"], "window")
        with self.assertRaises(control.ControlRefused):
            session.focus(99, (0, 0, 100, 100))                                         # not an open window
        self.assertEqual(fronted, [7])
        session.keys("win+tab")                                                         # three-finger swipe up

    def test_target_helpers(self):
        from chutku.remote import targets
        button = {"kind": "button", "name": "OK", "rect": (100, 100, 40, 20)}
        field = {"kind": "field", "name": "", "rect": (100, 200, 200, 20)}
        self.assertEqual(targets._aim(110, 105, button), (110, 105))                    # on it: exactly there
        self.assertEqual(targets._aim(150, 110, button), (120, 110))                    # off it: its middle
        self.assertEqual(targets._aim(180, 230, field), (180, 216))                     # a field: under the finger
        self.assertEqual(targets._distance(150, 110, button["rect"]), 11)
        self.assertEqual(targets.on_monitor(button, (0, 0, 200, 400))["rect"], [0.5, 0.25, 0.2, 0.05])

    def test_a_session_ends_after_its_time(self):
        clock = Clock()
        session = control.ControlSession("b", inject=FakeInjector(), log=lambda r: None, clock=clock,
                                         locked=lambda: False, window=lambda: {}, local_seen=lambda: None)
        clock.now += control.IDLE_MAX + 1
        with self.assertRaises(control.ControlRefused):
            session.keys("tab")


class ServerTests(unittest.TestCase):
    """The real phone server on 127.0.0.1 with a real (temporary) Chutku core behind it."""

    def setUp(self):
        from chutku.dashboard import DashboardServer
        self.temp = TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.core = DashboardServer(self.base, port=0)
        self.store = RemoteStore(self.base)
        self.store.configure(host=HOST, login=LOGIN, enabled=True)
        self.inbox = self.base / "inbox"
        self.server = remote_server.RemoteServer(self.core, 0, store=self.store, inbox=self.inbox,
                                                 monitor=(0, 0, 1000, 500))
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()
        self.cookie = self.csrf = ""

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        if self.core.action_lock.acquire(timeout=10):
            self.core.action_lock.release()
        time.sleep(0.2)
        self.core.server_close()
        self.temp.cleanup()

    def request(self, path, data=None, *, host=HOST, login=LOGIN, raw=None, csrf=True, extra=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        headers = {"Host": host, "Tailscale-User-Login": login, "Origin": "https://" + HOST}
        if self.cookie:
            headers["Cookie"] = "chutku_phone=" + self.cookie
        if csrf and self.csrf:
            headers["X-Chutku-CSRF"] = self.csrf
        headers.update(extra or {})
        body = raw if raw is not None else (json.dumps(data) if data is not None else None)
        if body is not None and raw is None:
            headers["Content-Type"] = "application/json"
        connection.request("POST" if body is not None else "GET", path, body, headers)
        response = connection.getresponse()
        payload = response.read()
        result = (response.status, json.loads(payload) if response.getheader("Content-Type", "").startswith(
            "application/json") else payload, dict(response.getheaders()))
        connection.close()
        return result

    def pair_and_login(self, pin="4321"):
        status, body, _ = self.request("/api/pair", {"code": self.store.new_pairing_code(), "name": "Pixel", "pin": pin})
        self.assertEqual(status, 200, body)
        status, login, headers = self.request("/api/login", {"credential": body["credential"], "pin": pin})
        self.assertEqual(status, 200, login)
        self.assertIn("HttpOnly", headers["Set-Cookie"])
        self.assertIn("Secure", headers["Set-Cookie"])
        self.cookie = headers["Set-Cookie"].split(";")[0].split("=", 1)[1]
        self.csrf = login["csrf"]
        return body["credential"]

    def test_only_the_tailnet_host_and_owner_login_get_in(self):
        self.assertEqual(self.request("/", host="evil.example")[0], 403)
        self.assertEqual(self.request("/", login="someone@else.com")[0], 403)
        status, body, headers = self.request("/")
        self.assertEqual(status, 200)
        self.assertIn("script-src 'self'", headers["Content-Security-Policy"])
        self.assertEqual(self.request("/api/whoami")[0], 401)               # not paired / not logged in

    def test_phone_chat_runs_as_a_phone_session_and_needs_csrf(self):
        self.pair_and_login()
        self.assertEqual(self.request("/api/chat", {"message": "time batao"}, csrf=False)[0], 403)
        status, body, _ = self.request("/api/chat", {"message": "time batao"})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["session"]["origin"], "phone")
        self.assertEqual(self.request("/api/session?id=" + body["session"]["id"])[0], 200)

    def test_a_revoked_phone_is_out_at_once(self):
        credential = self.pair_and_login()
        self.store.revoke(credential.split(".")[0])
        self.assertEqual(self.request("/api/whoami")[0], 401)

    def test_approval_needs_pin_and_a_fresh_nonce_and_laptop_only_steps_stay_on_the_laptop(self):
        self.pair_and_login()
        from chutku.agent_loop import AgentSession
        session = self.core.agent_sessions.add(AgentSession("move my file", mode="owner", origin="phone"))
        pending = {"step": {"tool": "filesystem.move", "arguments": {}, "purpose": "move"},
                   "approval": {"tool": "filesystem.move", "risk": 2, "consequence": "Move a.txt"}}
        with session.lock:
            session.status, session.pending = "waiting_confirmation", pending
        view = self.request("/api/session?id=" + session.id)[1]["session"]
        nonce = view["pending"]["nonce"]
        self.assertFalse(view["pending"]["laptop_only"])
        decided = []
        self.core.confirm_session = lambda sid, approve: decided.append(approve) or session.snapshot()
        status, body, _ = self.request("/api/approve", {"id": session.id, "approve": True, "pin": "9999", "nonce": nonce})
        self.assertEqual(status, 403)                                    # wrong PIN
        status, body, _ = self.request("/api/approve", {"id": session.id, "approve": True, "pin": "4321", "nonce": nonce})
        self.assertEqual(status, 403)                                    # the nonce was spent by the failed try
        nonce = self.request("/api/session?id=" + session.id)[1]["session"]["pending"]["nonce"]
        status, body, _ = self.request("/api/approve", {"id": session.id, "approve": True, "pin": "4321", "nonce": nonce})
        self.assertEqual(status, 200, body)
        self.assertEqual(decided, [True])
        status, body, _ = self.request("/api/approve", {"id": session.id, "approve": True, "pin": "4321", "nonce": nonce})
        self.assertEqual(status, 403)                                    # replayed
        with session.lock:
            session.pending = {"step": {"tool": "power.schedule", "arguments": {}, "purpose": "x"},
                               "approval": {"tool": "power.schedule", "risk": 4, "consequence": "Shut down"}}
        view = self.request("/api/session?id=" + session.id)[1]["session"]
        self.assertTrue(view["pending"]["laptop_only"])
        self.assertNotIn("nonce", view["pending"])
        status, body, _ = self.request("/api/approve", {"id": session.id, "approve": True, "pin": "4321", "nonce": "x"})
        self.assertEqual(status, 409)
        self.assertIn("laptop", body["error"])

    def test_the_pin_once_per_session_and_risky_steps_still_ask(self):
        # owner 2026-11-07: the login PIN unlocks screen, clipboard and files for PIN_SESSION; risky approvals ask
        self.pair_and_login()
        with patch.object(remote_server, "_keep_awake"):
            self.assertEqual(self.request("/api/screen/start", {})[0], 200)            # no PIN: the login counted
        self.assertTrue(self.request("/api/whoami")[1]["pin_ok"])
        self.assertEqual(self.request("/api/screen/start", {"pin": "0000"})[0], 403)  # a wrong PIN is still wrong
        device = next(iter(self.server.pin_ok))
        self.server.pin_ok[device] = 0                                              # the session ran out
        self.assertFalse(self.request("/api/whoami")[1]["pin_ok"])
        self.assertEqual(self.request("/api/screen/start", {})[0], 403)
        self.assertEqual(self.request("/api/screen/start", {"pin": "4321"})[0], 200)   # and a PIN renews it
        self.assertTrue(self.request("/api/whoami")[1]["pin_ok"])

    def test_risky_approvals_need_the_pin_even_inside_a_session(self):
        self.pair_and_login()
        handler = remote_server.PhoneHandler.__new__(remote_server.PhoneHandler)
        handler.server = self.server
        record = {"device": next(iter(self.server.pin_ok))}
        handler._pin(record, None)                                                  # in session: fine
        with self.assertRaises(RemoteDenied):
            handler._pin(record, None, strict=True)
        handler._pin(record, "4321", strict=True)

    def test_a_laptop_video_streams_with_seeking_and_protected_files_do_not(self):
        # owner 2026-11-07: "an anime episode on my laptop" plays in the phone's own player (HTTP Range)
        self.pair_and_login()
        movie = self.base / "episode.mp4"
        movie.write_bytes(bytes(range(256)) * 40)
        with patch("chutku.core.paths.protected_zones", return_value=[]):
            status, body, headers = self.request("/api/files/stream?path=" + str(movie), extra={"Range": "bytes=10-19"})
            self.assertEqual(status, 206)
            self.assertEqual(body, bytes(range(10, 20)))
            self.assertEqual(headers["Content-Range"], "bytes 10-19/10240")
            self.assertEqual(headers["Content-Type"], "video/mp4")
            status, body, _ = self.request("/api/files/stream?path=" + str(movie))
            self.assertEqual((status, len(body)), (200, 10240))
            self.assertEqual(self.request("/api/files/stream?path=" + str(movie), extra={"Range": "bytes=99999-"})[0], 416)
        with patch("chutku.core.paths.protected_zones", return_value=[str(self.base.resolve()).casefold()]):
            self.assertEqual(self.request("/api/files/stream?path=" + str(movie))[0], 403)

    def test_the_streams_need_a_screen_view_and_the_phone_draws_the_pointer(self):
        self.pair_and_login()
        self.assertEqual(self.request("/api/screen/stream")[0], 403)                    # no view started
        self.assertEqual(self.request("/api/cursor/stream")[0], 403)
        from chutku.vision import Shot
        shot = Shot(np.zeros((500, 1000, 3), np.uint8), 0, 0, 1000, 500, {})
        with patch("chutku.vision.capture", return_value=shot), patch.object(remote_server, "_keep_awake"), \
                patch("chutku.remote.control.cursor_pos", return_value=(250, 125)):
            self.assertEqual(self.request("/api/screen/start", {"pin": "4321"})[0], 200)
            self.server.screen["until"] = time.monotonic() + 0.3                       # both streams end by themselves
            start = time.perf_counter()
            status, body, headers = self.request("/api/cursor/stream")
            self.assertEqual((status, headers["Content-Type"]), (200, "text/event-stream"))
            self.assertEqual(body.split(b"\n\n")[0], b"data: [0.25, 0.25]")             # sent once: it did not move
            self.assertLess(time.perf_counter() - start, 2)
            self.server.screen["until"] = time.monotonic() + 0.3
            status, body, _ = self.request("/api/screen/stream")
            self.assertEqual(status, 200)
            jpeg = body[body.index(b"\r\n\r\n") + 4:]
            frame = remote_server._jpeg(shot.pixels, 9, width=1280)[0]                 # the stream's own settings
            self.assertEqual(jpeg[:len(frame)], frame)                                  # the picture has no pointer in it

    def test_the_sound_player_is_a_served_file_under_the_csp(self):
        # owner 2026-11-08, live: "it said Chutku can't play the laptop's sound". The page's CSP allows scripts only from
        # this laptop, so the AudioWorklet loaded from a blob: URL was refused; it is now /jitter.js
        status, body, headers = self.request("/jitter.js")
        self.assertEqual(status, 200)
        self.assertTrue(headers["Content-Type"].startswith("text/javascript"))
        self.assertIn(b'registerProcessor("chutku-jitter"', body)
        self.assertIn("script-src 'self'", headers["Content-Security-Policy"])
        page = (remote_server.WEB / "phone.js").read_text(encoding="utf-8")
        self.assertIn('audioWorklet.addModule("/jitter.js")', page)
        self.assertNotIn("new Blob([JITTER", page)

    def test_the_h264_stream_decodes_and_a_one_pixel_change_counts(self):
        import av
        import struct
        self.pair_and_login()
        self.assertEqual(self.request("/api/screen/h264")[0], 403)                      # no view started
        from chutku.vision import Shot
        count = {"n": 0}

        class Capturer:   # a BGRA screen where one pixel changes every frame
            def grab(self):
                count["n"] += 1
                pixels = np.full((360, 640, 4), 80, np.uint8)
                pixels[10, count["n"] % 600] = 255
                return Shot(pixels, 0, 0, 640, 360, {})

            def close(self):
                count["closed"] = True
        with patch("chutku.vision.Capturer", Capturer), patch.object(remote_server, "_keep_awake"):
            self.assertEqual(self.request("/api/screen/start", {"pin": "4321"})[0], 200)
            # 2 s: under a loaded full-suite run the encoder start took most of 0.5 s (3 frames; 2026-11-08) and 1 s
            # was still short once (2026-11-12)
            self.server.screen["until"] = time.monotonic() + 2.0
            status, body, headers = self.request("/api/screen/h264?w=640")
        self.assertEqual(status, 200)
        self.assertIn(headers["X-Encoder"], {name for name, _ in remote_server.H264_ENCODERS})
        decoder, frames, packets, offset = av.CodecContext.create("h264", "r"), [], [], 0
        stamps = []
        while offset < len(body):   # [length][keyframe][capture ms, the shared clock][H.264]
            length, key, stamp = struct.unpack(">IBI", body[offset:offset + 9])
            packets.append((key, body[offset + 9:offset + 9 + length]))
            stamps.append(stamp)
            offset += 9 + length
        self.assertEqual(offset, len(body))                                             # nothing left over
        self.assertTrue(packets[0][0])                                                  # starts with a keyframe
        for _, data in packets:
            frames += decoder.decode(av.Packet(data))
        self.assertGreaterEqual(len(frames), 5)                                         # every change was sent
        self.assertEqual((frames[0].width, frames[0].height), (640, 360))
        self.assertTrue(all(0 <= b - a < 500 for a, b in zip(stamps, stamps[1:])))     # capture times, in order
        self.assertLess(abs(stamps[-1] - remote_server._clock_ms(time.monotonic())), 2000)
        deadline = time.monotonic() + 2
        while not count.get("closed") and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(count.get("closed"))                                            # the capturer let go of GDI
        self.assertNotEqual(remote_server._changed(np.zeros((4, 4, 3), np.uint8)),
                            remote_server._changed(np.pad(np.ones((1, 1, 3), np.uint8), ((0, 3), (0, 3), (0, 0)))))

    def test_speed_test_sound_read_aloud_windows_and_voice(self):
        import struct
        self.pair_and_login()
        status, body, _ = self.request("/api/speedtest?mb=2")
        self.assertEqual((status, len(body)), (200, 2 * 1024 * 1024))
        self.assertEqual(self.request("/api/screen/audio")[0], 403)                      # no screen view
        self.assertEqual(self.request("/api/control/read", {"x": 0.5, "y": 0.5})[0], 403)
        from chutku.vision import Shot
        shot = Shot(np.zeros((500, 1000, 3), np.uint8), 0, 0, 1000, 500, {})

        class Loopback:
            rate = 48000

            def __init__(self):
                self.calls = 0

            def read(self):
                self.calls += 1
                return np.zeros((960, 2), np.float32) if self.calls < 4 else None

            def close(self):
                pass

        class Opus:
            def __init__(self, rate):
                pass

            def encode(self, samples):
                return [b"opus-packet"]
        with patch("chutku.vision.capture", return_value=shot), patch.object(remote_server, "_keep_awake"):
            self.assertEqual(self.request("/api/screen/start", {"pin": "4321"})[0], 200)
            with patch("chutku.remote.audio.Loopback", Loopback), patch("chutku.remote.audio.Opus", Opus):
                self.server.screen["until"] = time.monotonic() + 0.3
                status, body, _ = self.request("/api/screen/audio")
            self.assertEqual(status, 200)
            parts, offset = [], 0
            while offset < len(body):   # [length][capture ms][Opus]
                length, stamp = struct.unpack(">II", body[offset:offset + 8])
                parts.append((body[offset + 8:offset + 8 + length], stamp))
                offset += 8 + length
            self.assertEqual([data for data, _ in parts], [b"opus-packet"] * 3)
            self.assertLess(abs(parts[-1][1] - remote_server._clock_ms(time.monotonic())), 2000)
            self.server.screen["until"] = time.monotonic() + 60
            with patch("chutku.remote.audio.Loopback", side_effect=OSError("no device")):
                self.assertEqual(self.request("/api/screen/audio")[0], 409)
            with patch("chutku.remote.targets.text_at", return_value="Second paragraph.") as text_at:
                status, body, _ = self.request("/api/control/read", {"x": 0.5, "y": 0.2})
            self.assertEqual((status, body), (200, {"text": "Second paragraph."}))
            self.assertEqual(text_at.call_args[0], (500, 100))                           # 0..1 -> pixels
        # the window switcher and voice need control
        self.assertEqual(self.request("/api/control/windows")[0], 409)
        done = []
        fake = SimpleNamespace(alive=lambda: True, end=lambda reason: None,
                               windows=lambda monitor: [{"id": 7, "title": "Notes", "app": "notepad.exe"}],
                               focus=lambda wid, monitor: {"window": {"id": wid, "rect": [0.1, 0.1, 0.5, 0.5]}},
                               pointer=lambda events, monitor: done.append(("pointer", events)),
                               text=lambda text: done.append(("text", text)), keys=lambda combo: done.append(("keys", combo)))
        self.server.control = fake
        self.assertEqual(self.request("/api/control/windows")[1]["windows"][0]["title"], "Notes")
        self.assertEqual(self.request("/api/control/window", {"id": 7})[1]["window"]["id"], 7)
        button = {"kind": "button", "name": "Save", "rect": (400, 200, 100, 50)}
        for heard, found, expect in (("Save pe click karo.", button, ("pointer", [{"kind": "tap", "x": 0.45, "y": 0.45}])),
                                     ("hello how are you", None, ("text", "hello how are you")),
                                     ("press Enter", None, ("keys", "enter"))):
            with patch.object(remote_server, "decode_audio", return_value=b"\0" * 32000), \
                    patch("chutku.voice.whisper_stt.transcribe_pcm", return_value={"text": heard, "confidence": 0.9}), \
                    patch("chutku.remote.targets.find_by_name", return_value=found):
                status, body, _ = self.request("/api/control/voice", raw=b"audio", extra={"Content-Type": "audio/webm"})
            self.assertEqual(status, 200, body)
            self.assertEqual(done[-1], expect)
        self.assertEqual(body["did"], "key")
        self.server.control = None

    def test_the_pointer_stream_says_what_is_under_the_pointer_while_controlling(self):
        self.pair_and_login()
        from chutku.vision import Shot
        shot = Shot(np.zeros((500, 1000, 3), np.uint8), 0, 0, 1000, 500, {})
        target = {"kind": "button", "name": "OK", "rect": (200, 100, 100, 50)}
        with patch("chutku.vision.capture", return_value=shot), patch.object(remote_server, "_keep_awake"), \
                patch("chutku.remote.control.cursor_pos", return_value=(250, 125)), \
                patch("chutku.remote.targets.hover", return_value=target) as hover:
            self.assertEqual(self.request("/api/screen/start", {"pin": "4321"})[0], 200)
            self.server.screen["until"] = time.monotonic() + 0.3
            body = self.request("/api/cursor/stream")[1]
            self.assertNotIn(b"event: hover", body)                                      # only while controlling
            hover.assert_not_called()
            self.server.control = SimpleNamespace(alive=lambda: True, end=lambda reason: None)
            self.server.screen["until"] = time.monotonic() + 0.3
            body = self.request("/api/cursor/stream")[1]
            self.assertIn(b'event: hover\ndata: {"kind": "button", "name": "OK", "rect": [0.2, 0.2, 0.1, 0.1]}\n\n', body)
            self.assertEqual(hover.call_count, 1)                                       # a still pointer: looked once
            self.server.control = None

    def test_screen_view_needs_the_pin_and_sends_only_changes(self):
        self.pair_and_login()
        self.assertEqual(self.request("/api/screen/frame")[0], 403)
        from chutku.vision import Shot
        shot = Shot(np.full((500, 1000, 3), 40, np.uint8), 0, 0, 1000, 500, {})
        with patch("chutku.vision.capture", return_value=shot), patch.object(remote_server, "_keep_awake"), \
                patch("chutku.remote.control.cursor_pos", return_value=(250, 125)):
            self.assertEqual(self.request("/api/screen/start", {"pin": "0000"})[0], 403)
            self.assertEqual(self.request("/api/screen/start", {"pin": "4321"})[0], 200)
            status, image, headers = self.request("/api/screen/frame")
            self.assertEqual(status, 200)
            self.assertTrue(image[:3] == b"\xff\xd8\xff" or image[:8] == b"\x89PNG\r\n\x1a\n")   # JPEG, PNG fallback
            self.assertEqual(json.loads(headers["X-Cursor"]), [0.25, 0.25])               # the phone draws it
            for _ in range(10):   # 10 frames in a row no longer hit the old 30/min limit (they died after ~10 s)
                self.assertEqual(self.request("/api/screen/frame?h=" + headers["X-Frame-Hash"])[0], 204)
            self.assertEqual(self.request("/api/whoami")[0], 200)
            self.server.screen["beat"] -= remote_server.SCREEN_BEAT + 1                  # the phone went quiet
            self.assertEqual(self.request("/api/screen/frame")[0], 403)
        with patch("chutku.vision.capture", side_effect=OSError("secure desktop")), \
                patch.object(remote_server, "_keep_awake"):   # locked laptop: a clear 503, not a dropped connection
            self.assertEqual(self.request("/api/screen/start", {"pin": "4321"})[0], 200)
            status, body, _ = self.request("/api/screen/frame")
            self.assertEqual(status, 503)
            self.assertIn("locked", body["error"])

    def test_control_is_on_by_default_needs_the_pin_and_only_the_laptop_turns_it_off(self):
        # owner 2026-11-08: "set phone control on by default; if I want to stop it I'll do that myself on the laptop"
        self.pair_and_login()
        self.assertTrue(self.store.settings()["control_allowed"])                      # never set: on
        self.store.configure(control_allowed=False)
        self.assertEqual(self.request("/api/control/start", {"pin": "4321"})[0], 409)      # turned off at the laptop
        self.store.configure(control_allowed=True)
        injector = FakeInjector()
        with patch.object(control, "Injector", lambda: injector), \
                patch.object(control, "session_locked", lambda: False), \
                patch.object(control, "foreground", lambda: {"executable": "notepad.exe", "title": "x"}), \
                patch.object(control, "person_seen", lambda: None), \
                patch.object(control, "_action_log", lambda base: (lambda record: None)):
            self.assertEqual(self.request("/api/control/start", {"pin": "1111"})[0], 403)
            self.assertEqual(self.request("/api/control/start", {"pin": "4321"})[0], 200)
            status, body, _ = self.request("/api/control/input", {"events": [{"kind": "tap", "x": 0.5, "y": 0.5}]})
            self.assertEqual((status, body), (200, {"done": 1}))
            self.assertEqual(injector.calls, [("pointer", "tap", 500, 250)])
            self.server.end_all("server stopped", keep_allowed=True)                        # a restart or reboot
            self.assertEqual(self.request("/api/control/input", {"events": [{"kind": "tap", "x": 0, "y": 0}]})[0], 401)
            self.assertTrue(self.store.settings()["control_allowed"])                      # ...keeps it on
            self.pair_and_login()
            self.assertEqual(self.request("/api/control/start", {"pin": "4321"})[0], 200)   # the PIN again, then control
            self.server.disarm("Ctrl+Alt+Shift+P")                                          # the laptop kill hotkey
            self.assertEqual(self.request("/api/control/input", {"events": [{"kind": "tap", "x": 0, "y": 0}]})[0], 409)
            # owner 2026-12-14: "always keep remote control on": the hotkey ends this session, control stays on, and
            # the phone must give its PIN again before it controls anything
            self.assertTrue(self.store.settings()["control_allowed"])
            self.assertEqual(self.server.pin_ok, {})
            self.assertEqual(self.request("/api/control/start", {"pin": "1111"})[0], 403)  # negative: a wrong PIN
            self.assertEqual(self.request("/api/control/start", {"pin": "4321"})[0], 200)

    def test_uploads_are_create_only_and_programs_blocked(self):
        self.pair_and_login()
        status, body, _ = self.request("/api/files/upload?name=photo.jpg", raw=b"abc",
                                       extra={"Content-Type": "application/octet-stream"})
        self.assertEqual(status, 200, body)
        status, again, _ = self.request("/api/files/upload?name=photo.jpg", raw=b"xyz")
        self.assertNotEqual(body["saved"], again["saved"])                                    # never overwritten
        self.assertEqual(Path(body["saved"]).read_bytes(), b"abc")
        status, program, _ = self.request("/api/files/upload?name=setup.exe", raw=b"MZ")
        self.assertTrue(program["saved"].endswith("setup.exe.blocked"))

    def test_secret_and_system_files_never_go_to_the_phone(self):
        self.pair_and_login()
        secret = self.base / ".ssh" / "id_rsa"
        secret.parent.mkdir()
        secret.write_text("KEY")
        status, body, _ = self.request("/api/files/get", {"path": str(secret), "pin": "4321"})
        self.assertEqual(status, 403)
        # The test folder lives under AppData, a protected zone: it is refused too, as it should be.
        ok = self.base / "notes.txt"
        ok.write_bytes(b"hello")
        status, body, _ = self.request("/api/files/get", {"path": str(ok), "pin": "4321"})
        self.assertIn("protected", body["error"])
        with patch("chutku.core.paths.protected_zones", return_value=[]):
            self.assertEqual(self.request("/api/files/get", {"path": str(ok), "pin": "0000"})[0], 403)
            status, blob, _ = self.request("/api/files/get", {"path": str(ok), "pin": "4321"})
            self.assertEqual((status, blob), (200, b"hello"))
            self.assertEqual(self.request("/api/files/get", {"path": str(secret), "pin": "4321"})[0], 403)

    def test_service_worker_never_caches_answers(self):
        text = (remote_server.WEB / "sw.js").read_text(encoding="utf-8")
        self.assertIn('url.pathname.startsWith("/api/")', text)
        self.assertNotIn("/api/", text.split("const STATIC")[1].split(";")[0])

    def test_nothing_secret_reaches_the_logs(self):
        credential = self.pair_and_login("8642")
        log = self.base / "data" / "actions.log.jsonl"
        text = (log.read_text(encoding="utf-8") if log.exists() else "") + \
            (self.base / "data" / "remote.json").read_text(encoding="utf-8")
        self.assertNotIn("8642", text)
        self.assertNotIn(credential.split(".")[1], text)
        self.assertNotIn(self.cookie, text)

    def test_funnel_stops_the_server(self):
        self.server.tailscale_runner = lambda args: (0, json.dumps({"AllowFunnel": {HOST + ":443": True},
                                                                    "Web": {str(self.server.server_port): {}}}))
        self.pair_and_login()
        self.server.watch_funnel(every=0.05)
        deadline = time.monotonic() + 3
        while self.store.sessions and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(self.store.sessions, {})

    def test_funnel_stops_the_server_at_once(self):
        # always on: the phone server starts with Chutku, so a public exposure is caught at start, not 5 minutes in
        self.server.tailscale_runner = lambda args: (0, json.dumps({"AllowFunnel": {HOST + ":443": True},
                                                                    "Web": {str(self.server.server_port): {}}}))
        self.pair_and_login()
        self.server.watch_funnel()   # the real 300 s period
        deadline = time.monotonic() + 3
        while self.store.sessions and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(self.store.sessions, {})


class PhraseTests(unittest.TestCase):
    def test_owner_phrases(self):
        from chutku.quick_intents import quick_proposal
        cases = {"phone connect karo": "remote.enable", "phone pair karo": "remote.pair",
                 "remote band karo": "remote.disable", "phone hatao": "remote.revoke",
                 "phone control on karo": "remote.arm", "phone status": "remote.status"}
        for said, tool in cases.items():
            self.assertEqual(quick_proposal(said)["next_steps"][0]["tool"], tool, said)

    def test_the_main_dashboard_stays_local_only(self):
        from chutku.dashboard import DashboardServer
        with TemporaryDirectory() as temp:
            server = DashboardServer(Path(temp), port=0)
            try:
                self.assertEqual(server.server_address[0], "127.0.0.1")
            finally:
                server.server_close()


class KeepAwakeTests(unittest.TestCase):
    """Owner 2026-11-07: while phone access runs and the laptop is on mains power, it must not sleep."""

    def test_on_mains_only_and_released_when_phone_access_stops(self):
        from chutku.remote.manager import RemoteManager
        calls = []
        manager = RemoteManager.__new__(RemoteManager)
        server = SimpleNamespace(stopped=threading.Event())
        manager.server = server
        power = iter([True, False])

        def fake_keep(on):
            calls.append(on)
            if len(calls) == 2:
                manager.server = None   # phone access turned off
        with patch("chutku.nightshift.keep_awake", fake_keep):
            manager._keep_awake(server, every=0, check=lambda: next(power))
        self.assertEqual(calls, [True, False, False])   # mains, then battery, then released



class AlwaysOnTests(unittest.TestCase):
    """Owner 2026-12-14: "always keep the remote control from phone on ... even if the PC restarts or Chutku is
    reinstalled ... on my PC and anyone who installs it"."""

    def test_a_new_install_starts_with_phone_access_and_control_on(self):
        with TemporaryDirectory() as temp:
            settings = RemoteStore(Path(temp)).settings()
        self.assertEqual((settings["enabled"], settings["control_allowed"]), (True, True))

    def test_every_start_turns_it_back_on(self):
        from chutku import dashboard_presence
        with TemporaryDirectory() as temp:
            RemoteStore(Path(temp)).configure(enabled=False, control_allowed=False)   # switched off last time
            core = type("Core", (dashboard_presence.DashboardPresence,), {"base": Path(temp)})()
            started = []
            with patch.object(dashboard_presence, "PROJECT_ROOT", Path(temp)), \
                    patch("chutku.remote.manager.RemoteManager.start", lambda self, for_relay=False: started.append(1)), \
                    patch("chutku.relay.client.start", return_value=None), \
                    patch("chutku.remote.tailscale.status", return_value={"installed": False}):
                core.start_remote()
            settings = RemoteStore(Path(temp)).settings()
        self.assertEqual((settings["enabled"], settings["control_allowed"], started), (True, True, [1]))


if __name__ == "__main__":
    unittest.main()
