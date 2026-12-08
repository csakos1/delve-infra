"""wake/delve-wake offline tests (D-69): the MAC and the magic packet, the settings and
their refusals, the follow-ups after a wake (sent, stopped by the next wake, a failed one),
and the HTTP side on the loopback - the token, a wake, a repeated one, a failed send, who
asked, bad requests - with a recording sender instead of the network.

No Raspberry Pi, Tailscale or LAN needed. Exit 0 = all OK.
"""

from __future__ import annotations

import http.client
import importlib.machinery
import importlib.util
import io
import json
import os
import socket
import sys
import threading
import unittest
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
_PATH = os.path.join(ROOT, "wake", "delve-wake")
_loader = importlib.machinery.SourceFileLoader("delve_wake", _PATH)
_spec = importlib.util.spec_from_loader("delve_wake", _loader)
assert _spec is not None
wake = importlib.util.module_from_spec(_spec)
sys.modules["delve_wake"] = wake  # dataclasses look the module up while it loads
_loader.exec_module(wake)

TOKEN = "t" * 20 + "0123456789abcdef"  # 36 characters
MAC = "02:11:22:33:44:55"
ENV = {
    "DELVE_WAKE_TOKEN": TOKEN,
    "DELVE_WAKE_MAC": MAC,
    "DELVE_WAKE_BROADCAST": "192.0.2.255, 255.255.255.255",
    "DELVE_WAKE_BIND": "127.0.0.1:0",
    "DELVE_WAKE_NAME": "the computer",
    "DELVE_WAKE_FOLLOW_UPS": "",  # none here; FollowUpTest has its own
}


class Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple[bytes, tuple[str, ...], int]] = []
        self.fail: OSError | None = None

    def __call__(self, packet: bytes, addresses: Sequence[str], port: int) -> None:
        if self.fail is not None:
            raise self.fail
        self.calls.append((packet, tuple(addresses), port))


class Clock:
    def __init__(self) -> None:
        self.now = 1_765_000_000.0

    def __call__(self) -> float:
        return self.now


class PacketTest(unittest.TestCase):
    def test_mac_forms(self) -> None:
        raw = bytes.fromhex("021122334455")
        self.assertEqual(wake.parse_mac(MAC), raw)
        self.assertEqual(wake.parse_mac("02-11-22-33-44-55"), raw)
        self.assertEqual(wake.parse_mac(" 02:11:22:33:44:55\n"), raw)
        self.assertEqual(wake.parse_mac("02:AA:bb:33:44:55"), bytes.fromhex("02aabb334455"))

    def test_mac_refused(self) -> None:
        for bad in (
            "",
            "02:11:22:33:44",
            "02:11:22:33:44:55:66",
            "02:11-22:33:44:55",  # mixed separators
            "021122334455",
            "02:11:22:33:44:5g",
            "00:00:00:00:00:00",
            "ff:ff:ff:ff:ff:ff",
            "01:00:5e:00:00:01",  # multicast
        ):
            with self.subTest(bad=bad), self.assertRaises(wake.ConfigError):
                wake.parse_mac(bad)

    def test_magic_packet(self) -> None:
        mac = bytes.fromhex("021122334455")
        packet = wake.magic_packet(mac)
        self.assertEqual(len(packet), 102)
        self.assertEqual(packet[:6], b"\xff" * 6)
        self.assertEqual(packet[6:], mac * 16)
        with self.assertRaises(ValueError):
            wake.magic_packet(b"\x02\x11")


class ConfigTest(unittest.TestCase):
    def test_defaults(self) -> None:
        cfg = wake.load_config({"DELVE_WAKE_TOKEN": TOKEN, "DELVE_WAKE_MAC": MAC})
        self.assertEqual(cfg.broadcasts, ("255.255.255.255",))
        self.assertEqual(cfg.port, 9)
        self.assertEqual((cfg.host, cfg.bind_port), ("127.0.0.1", 8790))
        self.assertEqual(cfg.name, "the computer")
        self.assertEqual(cfg.follow_ups, (20.0, 60.0, 120.0))
        self.assertIn("follow_ups=20,60,120", cfg.describe())

    def test_follow_ups(self) -> None:
        env = {**ENV, "DELVE_WAKE_BIND": "127.0.0.1:8790"}
        for given, kept in (("", ()), (" ", ()), ("5, 30", (5.0, 30.0)), ("0.5", (0.5,))):
            with self.subTest(given=given):
                cfg = wake.load_config({**env, "DELVE_WAKE_FOLLOW_UPS": given})
                self.assertEqual(cfg.follow_ups, kept)
        self.assertIn("follow_ups=none", wake.load_config(env).describe())

    def test_values(self) -> None:
        env = {**ENV, "DELVE_WAKE_PORT": "7", "DELVE_WAKE_BIND": "127.0.0.2:8791"}
        cfg = wake.load_config(env)
        self.assertEqual(cfg.broadcasts, ("192.0.2.255", "255.255.255.255"))
        self.assertEqual(cfg.port, 7)
        self.assertEqual((cfg.host, cfg.bind_port), ("127.0.0.2", 8791))
        self.assertNotIn(TOKEN, cfg.describe())
        self.assertIn("mac=02:11:22:33:44:55", cfg.describe())

    def test_duplicates_dropped(self) -> None:
        env = {**ENV, "DELVE_WAKE_BROADCAST": "192.0.2.255,192.0.2.255,,"}
        cfg = wake.load_config(env, allow_any_port=True)
        self.assertEqual(cfg.broadcasts, ("192.0.2.255",))

    def test_refused(self) -> None:
        cases = {
            "no token": {"DELVE_WAKE_TOKEN": ""},
            "short token": {"DELVE_WAKE_TOKEN": "x" * 31},
            "token with a space": {"DELVE_WAKE_TOKEN": "x" * 20 + " " + "y" * 20},
            "no MAC": {"DELVE_WAKE_MAC": ""},
            "broadcast not an address": {"DELVE_WAKE_BROADCAST": "lan.example"},
            "broadcast IPv6": {"DELVE_WAKE_BROADCAST": "ff02::1"},
            "broadcast loopback": {"DELVE_WAKE_BROADCAST": "127.255.255.255"},
            "broadcast multicast": {"DELVE_WAKE_BROADCAST": "224.0.0.1"},
            "broadcast empty": {"DELVE_WAKE_BROADCAST": " , "},
            "five broadcasts": {
                "DELVE_WAKE_BROADCAST": "10.0.0.255,10.0.1.255,10.0.2.255,10.0.3.255,10.0.4.255"
            },
            "UDP port 0": {"DELVE_WAKE_PORT": "0"},
            "UDP port text": {"DELVE_WAKE_PORT": "nine"},
            "bind without port": {"DELVE_WAKE_BIND": "127.0.0.1"},
            "bind on the LAN": {"DELVE_WAKE_BIND": "0.0.0.0:8790"},
            "bind on a tailnet address": {"DELVE_WAKE_BIND": "100.64.0.1:8790"},
            "bind IPv6": {"DELVE_WAKE_BIND": "::1:8790"},
            "bind a name": {"DELVE_WAKE_BIND": "localhost:8790"},
            "bind port 70000": {"DELVE_WAKE_BIND": "127.0.0.1:70000"},
            "name too long": {"DELVE_WAKE_NAME": "x" * 61},
            "name with a newline": {"DELVE_WAKE_NAME": "a\nb"},
            "follow-up text": {"DELVE_WAKE_FOLLOW_UPS": "soon"},
            "follow-up zero": {"DELVE_WAKE_FOLLOW_UPS": "0"},
            "follow-up negative": {"DELVE_WAKE_FOLLOW_UPS": "-5"},
            "follow-up too late": {"DELVE_WAKE_FOLLOW_UPS": "601"},
            "follow-ups not growing": {"DELVE_WAKE_FOLLOW_UPS": "60,20"},
            "follow-ups twice the same": {"DELVE_WAKE_FOLLOW_UPS": "20,20"},
            "six follow-ups": {"DELVE_WAKE_FOLLOW_UPS": "1,2,3,4,5,6"},
        }
        for what, change in cases.items():
            with self.subTest(what), self.assertRaises(wake.ConfigError):
                wake.load_config({**ENV, "DELVE_WAKE_BIND": "127.0.0.1:8790", **change})

    def test_port_zero_only_for_tests(self) -> None:
        with self.assertRaises(wake.ConfigError):
            wake.load_config(ENV)
        self.assertEqual(wake.load_config(ENV, allow_any_port=True).bind_port, 0)


class WakerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.sent = Recorder()
        self.clock = Clock()
        self.sleeps: list[float] = []
        self.cfg = wake.load_config(ENV, allow_any_port=True)
        self.waker = wake.Waker(self.cfg, self.sent, self.clock, self.sleeps.append)

    def test_rounds(self) -> None:
        with redirect_stderr(io.StringIO()) as err:
            body = self.waker.wake("operator@example.com")
        self.assertEqual(len(self.sent.calls), 3)
        packet = wake.magic_packet(self.cfg.mac)
        for call in self.sent.calls:
            self.assertEqual(call, (packet, ("192.0.2.255", "255.255.255.255"), 9))
        self.assertEqual(self.sleeps, [0.2, 0.2])
        self.assertEqual(body["packets"], 6)
        self.assertFalse(body["repeated"])
        self.assertTrue(body["sent_at"].endswith("Z"))
        self.assertIn("by operator@example.com", err.getvalue())
        self.assertNotIn(TOKEN, err.getvalue())
        state = self.waker.state()
        self.assertEqual(state["last_wake_at"], body["sent_at"])
        self.assertEqual(state["by"], "operator@example.com")

    def test_repeat_window(self) -> None:
        with redirect_stderr(io.StringIO()):
            first = self.waker.wake(None)
            self.clock.now += 9.5
            again = self.waker.wake(None)
            self.assertEqual(len(self.sent.calls), 3)
            self.assertTrue(again["repeated"])
            self.assertEqual(again["packets"], 0)
            self.assertEqual(again["sent_at"], first["sent_at"])
            self.clock.now += 1.0
            later = self.waker.wake(None)
        self.assertFalse(later["repeated"])
        self.assertEqual(len(self.sent.calls), 6)

    def test_clock_going_back_sends(self) -> None:
        with redirect_stderr(io.StringIO()):
            self.waker.wake(None)
            self.clock.now -= 3600
            self.assertFalse(self.waker.wake(None)["repeated"])

    def test_failed_send_keeps_state(self) -> None:
        self.sent.fail = OSError(101, "Network is unreachable")
        with self.assertRaises(OSError):
            self.waker.wake(None)
        self.assertIsNone(self.waker.state()["last_wake_at"])
        self.sent.fail = None
        with redirect_stderr(io.StringIO()):
            self.assertFalse(self.waker.wake(None)["repeated"])

    def test_clean_by(self) -> None:
        self.assertIsNone(wake.clean_by(None))
        self.assertIsNone(wake.clean_by(""))
        self.assertEqual(wake.clean_by('a\x1b[31m"b\\c\nd'), "a[31mbcd")
        self.assertEqual(len(wake.clean_by("x" * 500) or ""), 100)


class FollowUpTest(unittest.TestCase):
    def setUp(self) -> None:
        self.sent = Recorder()
        self.clock = Clock()
        self.cfg = wake.load_config(
            {**ENV, "DELVE_WAKE_FOLLOW_UPS": "0.05,0.1"}, allow_any_port=True
        )
        self.waker = wake.Waker(self.cfg, self.sent, self.clock, lambda _s: None)
        self._err = redirect_stderr(io.StringIO())
        self.log = self._err.__enter__()

    def tearDown(self) -> None:
        self.waker.stop()
        self._err.__exit__(None, None, None)

    def join(self, thread: threading.Thread | None) -> None:
        assert thread is not None
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive())

    def test_sent_after_the_wake(self) -> None:
        body = self.waker.wake("operator@example.com")
        self.assertEqual(body["follow_ups"], [0.05, 0.1])
        self.assertEqual(len(self.sent.calls), 3)  # the answer does not wait for them
        self.join(self.waker.follow_thread)
        self.assertEqual(len(self.sent.calls), 5)
        packet = wake.magic_packet(self.cfg.mac)
        self.assertEqual(self.sent.calls[-1], (packet, ("192.0.2.255", "255.255.255.255"), 9))
        self.assertIn("follow-up 1/2 after 0.05 s", self.log.getvalue())
        self.assertIn("follow-up 2/2 after 0.1 s", self.log.getvalue())

    def test_a_new_wake_stops_the_old_ones(self) -> None:
        slow = wake.load_config({**ENV, "DELVE_WAKE_FOLLOW_UPS": "0.3,0.6"}, allow_any_port=True)
        waker = wake.Waker(slow, self.sent, self.clock, lambda _s: None)
        try:
            waker.wake(None)
            first = waker.follow_thread
            self.clock.now += 11  # past the repeat window
            waker.wake(None)
            second = waker.follow_thread
            self.assertIsNot(first, second)
            self.join(first)
            self.join(second)
        finally:
            waker.stop()
        self.assertEqual(len(self.sent.calls), 3 + 3 + 2)  # only the second wake's

    def test_a_repeat_starts_none(self) -> None:
        self.waker.wake(None)
        first = self.waker.follow_thread
        self.clock.now += 2
        self.assertTrue(self.waker.wake(None)["repeated"])
        self.assertIs(self.waker.follow_thread, first)
        self.join(first)
        self.assertEqual(len(self.sent.calls), 5)

    def test_a_failed_one_is_logged_and_the_next_still_goes(self) -> None:
        calls = 0

        def flaky(packet: bytes, addresses: Sequence[str], port: int) -> None:
            nonlocal calls
            calls += 1
            if calls == 4:
                raise OSError(101, "Network is unreachable")

        waker = wake.Waker(self.cfg, flaky, self.clock, lambda _s: None)
        waker.wake(None)
        self.join(waker.follow_thread)
        self.assertEqual(calls, 5)
        self.assertIn("follow-up 1/2 failed: Network is unreachable", self.log.getvalue())
        self.assertIn("follow-up 2/2 after 0.1 s", self.log.getvalue())

    def test_stop(self) -> None:
        slow = wake.load_config({**ENV, "DELVE_WAKE_FOLLOW_UPS": "0.5"}, allow_any_port=True)
        waker = wake.Waker(slow, self.sent, self.clock, lambda _s: None)
        waker.wake(None)
        waker.stop()
        self.join(waker.follow_thread)
        self.assertEqual(len(self.sent.calls), 3)

    def test_none_configured(self) -> None:
        cfg = wake.load_config(ENV, allow_any_port=True)
        waker = wake.Waker(cfg, self.sent, self.clock, lambda _s: None)
        self.assertEqual(waker.wake(None)["follow_ups"], [])
        self.assertIsNone(waker.follow_thread)


class HttpTest(unittest.TestCase):
    def setUp(self) -> None:
        self.sent = Recorder()
        self.clock = Clock()
        cfg = wake.load_config(ENV, allow_any_port=True)
        self.waker = wake.Waker(cfg, self.sent, self.clock, lambda _s: None)
        self.server = wake.make_server(self.waker)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True)
        self.thread.start()
        self._err = redirect_stderr(io.StringIO())
        self.log = self._err.__enter__()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._err.__exit__(None, None, None)

    def request(
        self,
        method: str,
        path: str,
        token: str | None = TOKEN,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, object], http.client.HTTPResponse]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        h = dict(headers or {})
        if token is not None:
            h["Authorization"] = f"Bearer {token}"
        conn.request(method, path, body=body, headers=h)
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        return resp.status, (json.loads(data) if data else {}), resp

    def test_health_without_token(self) -> None:
        status, body, resp = self.request("GET", "/health", token=None)
        self.assertEqual((status, body), (200, {"ok": True}))
        self.assertEqual(resp.getheader("Cache-Control"), "no-store")
        self.assertEqual(resp.getheader("Server"), "delve-wake")

    def test_token_needed(self) -> None:
        for token in (None, "", "x" * 36, TOKEN + "x", TOKEN[:-1]):
            for method in ("GET", "POST"):
                with self.subTest(token=token, method=method):
                    status, body, resp = self.request(method, "/api/v1/wake", token=token)
                    self.assertEqual(status, 401)
                    self.assertEqual(body["code"], "unauthorized")
                    self.assertEqual(resp.getheader("WWW-Authenticate"), "Bearer")
        basic = {"Authorization": f"Basic {TOKEN}"}
        status, _, _ = self.request("GET", "/api/v1/wake", token=None, headers=basic)
        self.assertEqual(status, 401)
        self.assertEqual(self.sent.calls, [])

    def test_state_then_wake(self) -> None:
        status, body, _ = self.request("GET", "/api/v1/wake")
        self.assertEqual(status, 200)
        self.assertEqual(body, {"name": "the computer", "last_wake_at": None, "by": None})
        status, body, _ = self.request(
            "POST",
            "/api/v1/wake",
            body=b"{}",
            headers={
                "Content-Type": "application/json",
                "Tailscale-User-Login": "operator@example.com",
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["packets"], 6)
        self.assertFalse(body["repeated"])
        self.assertEqual(body["follow_ups"], [])
        self.assertEqual(len(self.sent.calls), 3)
        status, state, _ = self.request("GET", "/api/v1/wake?x=1")
        self.assertEqual(state["last_wake_at"], body["sent_at"])
        self.assertEqual(state["by"], "operator@example.com")
        self.assertIn("by operator@example.com", self.log.getvalue())

    def test_wake_without_body_and_repeat(self) -> None:
        status, first, _ = self.request("POST", "/api/v1/wake")
        self.assertEqual(status, 200)
        self.clock.now += 2
        status, again, _ = self.request("POST", "/api/v1/wake")
        self.assertEqual(status, 200)
        self.assertTrue(again["repeated"])
        self.assertEqual(again["sent_at"], first["sent_at"])
        self.assertEqual(len(self.sent.calls), 3)

    def test_send_failed(self) -> None:
        self.sent.fail = OSError(101, "Network is unreachable")
        status, body, _ = self.request("POST", "/api/v1/wake")
        self.assertEqual((status, body["code"]), (502, "send_failed"))
        self.assertIn("Network is unreachable", self.log.getvalue())
        _, state, _ = self.request("GET", "/api/v1/wake")
        self.assertIsNone(state["last_wake_at"])

    def test_bad_requests(self) -> None:
        status, body, _ = self.request("GET", "/api/v1/wakeup")
        self.assertEqual((status, body["code"]), (404, "not_found"))
        status, body, _ = self.request("POST", "/api/v1/other")
        self.assertEqual((status, body["code"]), (404, "not_found"))
        for method in ("PUT", "DELETE", "PATCH"):
            status, body, resp = self.request(method, "/api/v1/wake", body=b"{}")
            self.assertEqual((status, body["code"]), (405, "method_not_allowed"))
            self.assertEqual(resp.getheader("Allow"), "GET, POST")
        status, body, _ = self.request("POST", "/api/v1/wake", body=b"x" * 2000)
        self.assertEqual((status, body["code"]), (413, "too_large"))
        self.assertEqual(self.sent.calls, [])

    def test_chunked_body_refused(self) -> None:
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        sock.sendall(
            b"POST /api/v1/wake HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer "
            + TOKEN.encode()
            + b"\r\nTransfer-Encoding: chunked\r\n\r\n2\r\n{}\r\n0\r\n\r\n"
        )
        data = sock.recv(4096)
        sock.close()
        self.assertIn(b" 411 ", data.split(b"\r\n", 1)[0])
        self.assertEqual(self.sent.calls, [])

    def test_keep_alive(self) -> None:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        for _ in range(3):
            conn.request("GET", "/api/v1/wake", headers={"Authorization": f"Bearer {TOKEN}"})
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            resp.read()
        conn.close()


class MainTest(unittest.TestCase):
    def test_check(self) -> None:
        env = {**ENV, "DELVE_WAKE_BIND": "127.0.0.1:8790"}
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(wake.main(["--check"], env), 0)
        self.assertIn("mac=02:11:22:33:44:55", out.getvalue())
        self.assertNotIn(TOKEN, out.getvalue())

    def test_bad_config(self) -> None:
        with redirect_stderr(io.StringIO()) as err:
            self.assertEqual(wake.main(["--check"], {**ENV, "DELVE_WAKE_TOKEN": "short"}), 2)
        self.assertIn("DELVE_WAKE_TOKEN", err.getvalue())

    def test_send_once(self) -> None:
        sent = Recorder()
        # the default follow-ups are dropped: the command line ends at once
        env = {**ENV, "DELVE_WAKE_BIND": "127.0.0.1:8790", "DELVE_WAKE_FOLLOW_UPS": "1"}
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            self.assertEqual(wake.main(["--send"], env, sent), 0)
        self.assertEqual(len(sent.calls), 3)
        self.assertIn("sent 6 packets", out.getvalue())
        self.assertIn("by command line", err.getvalue())

    def test_send_fails(self) -> None:
        sent = Recorder()
        sent.fail = OSError(101, "Network is unreachable")
        env = {**ENV, "DELVE_WAKE_BIND": "127.0.0.1:8790"}
        with redirect_stderr(io.StringIO()) as err:
            self.assertEqual(wake.main(["--send"], env, sent), 1)
        self.assertIn("Network is unreachable", err.getvalue())

    def test_real_socket_broadcast_to_loopback(self) -> None:
        # the real sender, aimed at a UDP socket on the loopback instead of the LAN
        rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        rx.bind(("127.0.0.1", 0))
        rx.settimeout(2)
        port = rx.getsockname()[1]
        packet = wake.magic_packet(bytes.fromhex("021122334455"))
        wake.send_udp(packet, ["127.0.0.1"], port)
        data, _ = rx.recvfrom(200)
        rx.close()
        self.assertEqual(data, packet)


if __name__ == "__main__":
    unittest.main(verbosity=1)
