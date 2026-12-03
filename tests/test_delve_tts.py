"""tts/delve_tts.py offline tests (D-67): the socket protocol, loading, limits, systemd's socket.

The model is not needed: with DELVE_TTS_FAKE=1 the program speaks a tone whose length
follows the text (60 ms a character), and the card's free memory and a failing generation
come from the environment - so everything around the model is tested for real, with the
plain Python of CI (no torch, no GPU). Exit 0 = all OK:

    python3 -I tests/test_delve_tts.py
"""

from __future__ import annotations

import io
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import wave
from pathlib import Path

PROGRAM = str(Path(__file__).resolve().parent.parent / "tts" / "delve_tts.py")
VOICE_TEXT = "Jó estét! Átnéztem a mai napot."


class TtsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="delve-tts-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.model = os.path.join(self.tmp, "omnivoice")
        os.mkdir(self.model)
        with open(os.path.join(self.model, "config.json"), "w") as f:
            f.write("{}")
        self.voice = os.path.join(self.tmp, "d06.wav")
        with open(self.voice, "wb") as f:
            f.write(b"RIFF")
        with open(os.path.join(self.tmp, "d06.txt"), "w", encoding="utf-8") as f:
            f.write(VOICE_TEXT + "\n")
        self.sock = os.path.join(self.tmp, "tts.sock")
        self.env = {
            **os.environ,
            "DELVE_TTS_FAKE": "1",
            "DELVE_TTS_FAKE_LOAD_S": "0.2",
            "PYTHONIOENCODING": "utf-8",
        }

    def argv(self, *args: str) -> list[str]:
        return [sys.executable, "-I", PROGRAM, "--model", self.model, "--voice", self.voice,
                "--threads", "2", *args]  # fmt: skip

    def start(self, *args: str, **env: str) -> subprocess.Popen[bytes]:
        proc = subprocess.Popen(  # fixed argv, test-only
            self.argv("--socket", self.sock, *args),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            env=self.env | env,
        )
        self.addCleanup(self.stop, proc)
        for _ in range(250):
            if os.path.exists(self.sock):
                return proc
            time.sleep(0.02)
        self.fail("the socket did not appear")

    @staticmethod
    def stop(proc: subprocess.Popen[bytes]) -> None:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(5)
        if proc.stderr:
            proc.stderr.close()

    def call(self, raw: bytes) -> tuple[dict, bytes]:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(10)
            s.connect(self.sock)
            s.sendall(raw)
            s.shutdown(socket.SHUT_WR)
            out = b""
            while chunk := s.recv(65536):
                out += chunk
        line, sep, rest = out.partition(b"\n")
        self.assertEqual(sep, b"\n", out[:200])
        return json.loads(line), rest

    def ask(self, req: dict) -> tuple[dict, bytes]:
        return self.call(json.dumps(req).encode() + b"\n")

    def test_health_loads_nothing(self) -> None:
        self.start()
        got, rest = self.ask({"op": "health"})
        self.assertTrue(got["ok"])
        self.assertEqual(rest, b"")
        data = got["data"]
        self.assertFalse(data["loaded"])
        self.assertEqual((data["voice"], data["steps"], data["threads"]), ("d06", 16, 2))
        self.assertEqual((data["max_chars"], data["engine"], data["version"]), (400, "fake", "1"))
        self.assertEqual(stat.S_IMODE(os.stat(self.sock).st_mode), 0o660)

    def test_speak_answers_a_wav(self) -> None:
        self.start()
        text = "A vízállás most nyolcvanhat centiméter."
        got, audio = self.ask({"op": "speak", "text": text})
        self.assertTrue(got["ok"], got)
        data = got["data"]
        self.assertEqual(data["bytes"], len(audio))
        self.assertEqual(data["rate"], 24000)
        self.assertIsInstance(data["ms"], int)
        with wave.open(io.BytesIO(audio)) as w:
            self.assertEqual((w.getnchannels(), w.getsampwidth(), w.getframerate()), (1, 2, 24000))
            seconds = w.getnframes() / w.getframerate()
        self.assertAlmostEqual(seconds, 0.06 * len(text), delta=0.01)
        self.assertAlmostEqual(data["seconds"], seconds, delta=0.01)
        # the first speak loaded the model; white space is tidied before speaking
        health, _ = self.ask({"op": "health"})
        self.assertTrue(health["data"]["loaded"])
        self.assertIsInstance(health["data"]["load_ms"], int)
        again, audio2 = self.ask({"op": "speak", "text": f"  {text}\n"})
        self.assertEqual(len(audio2), len(audio))

    def test_load_warms_up(self) -> None:
        self.start()
        got, _ = self.ask({"op": "load"})
        self.assertTrue(got["ok"] and got["data"]["loaded"], got)
        self.assertGreaterEqual(got["data"]["load_ms"], 150)
        t0 = time.monotonic()
        again, _ = self.ask({"op": "load"})
        self.assertTrue(again["data"]["loaded"])
        self.assertLess(time.monotonic() - t0, 0.15)  # loaded once

    def test_busy_when_the_card_is_full(self) -> None:
        self.start(DELVE_TTS_FAKE_FREE_MIB="3000")  # 1600 + 1536 needed
        for op in ({"op": "load"}, {"op": "speak", "text": "Szia!"}):
            got, rest = self.ask(op)
            self.assertEqual(got["error"], "busy", got)
            self.assertIn("3000 MiB free", got["message"])
            self.assertEqual(rest, b"")
        health, _ = self.ask({"op": "health"})
        self.assertFalse(health["data"]["loaded"])

    def test_reserve_and_need_are_options(self) -> None:
        self.start("--need-mib", "1000", "--reserve-mib", "1000", DELVE_TTS_FAKE_FREE_MIB="2100")
        self.assertTrue(self.ask({"op": "load"})[0]["ok"])

    def test_bad_requests(self) -> None:
        self.start()
        self.assertEqual(self.call(b"not json\n")[0]["error"], "bad_request")
        self.assertEqual(self.call(b"[1, 2]\n")[0]["error"], "bad_request")
        self.assertEqual(self.ask({"op": "rm"})[0]["error"], "bad_request")
        self.assertEqual(self.ask({"op": "speak"})[0]["error"], "bad_request")
        self.assertEqual(self.ask({"op": "speak", "text": 5})[0]["error"], "bad_request")
        self.assertEqual(self.ask({"op": "speak", "text": " \n "})[0]["error"], "bad_request")
        self.assertEqual(self.ask({"op": "speak", "text": "x" * 401})[0]["error"], "too_long")
        self.assertTrue(self.ask({"op": "speak", "text": "x" * 400})[0]["ok"])
        self.assertEqual(self.call(b"x" * 9000)[0]["error"], "bad_request")  # no line end
        self.assertEqual(self.call(b"")[0]["error"], "bad_request")
        # still answering after all that
        self.assertTrue(self.ask({"op": "health"})[0]["ok"])

    def test_a_failed_generation_is_one_answer(self) -> None:
        proc = self.start(DELVE_TTS_FAKE_FAIL_ON="Hiba")
        got, rest = self.ask({"op": "speak", "text": "Hiba lesz ebből."})
        self.assertEqual((got["error"], rest), ("failed", b""))
        self.assertTrue(self.ask({"op": "speak", "text": "Ez már jó."})[0]["ok"])
        self.assertIsNone(proc.poll())

    def test_a_client_that_stops_does_not_hold_the_others(self) -> None:
        self.start()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as idle:
            idle.connect(self.sock)
            idle.sendall(b'{"op": "spe')
            t0 = time.monotonic()
            idle.close()
            self.assertTrue(self.ask({"op": "health"})[0]["ok"])
            self.assertLess(time.monotonic() - t0, 5)

    def test_nothing_of_the_text_in_the_log(self) -> None:
        proc = self.start()
        self.ask({"op": "speak", "text": "Siófoknál a vízállás 86 centiméter."})
        proc.terminate()
        _, err = proc.communicate(timeout=5)
        log = err.decode()
        self.assertIn("ready: fake loaded in", log)
        self.assertIn("speak chars=35 seconds=2.10", log)
        self.assertNotIn("Siófok", log)
        self.assertNotIn("vízállás", log)
        self.assertNotIn(VOICE_TEXT[:10], log)

    def test_idle_exit(self) -> None:
        proc = self.start("--idle-exit", "1")
        self.assertTrue(self.ask({"op": "health"})[0]["ok"])
        self.assertEqual(proc.wait(5), 0)
        self.assertIn(b"idle for 1 s", proc.stderr.read())

    def test_unload_answers_then_exits(self) -> None:
        proc = self.start()
        self.assertTrue(self.ask({"op": "load"})[0]["ok"])
        got, _ = self.ask({"op": "unload"})
        self.assertEqual(got, {"ok": True, "data": {"loaded": True}})
        self.assertEqual(proc.wait(5), 0)

    def test_socket_from_systemd(self) -> None:
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(self.sock)
        listener.listen(4)
        # what systemd does: the socket as fd 3, LISTEN_PID = the program's own pid
        proc = subprocess.Popen(  # fixed argv, test-only
            ["sh", "-c", 'exec 3<&0; LISTEN_PID=$$ LISTEN_FDS=1 exec "$0" "$@" 0</dev/null',
             *self.argv()],  # fmt: skip
            stdin=listener.fileno(),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            env=self.env,
        )
        self.addCleanup(self.stop, proc)
        listener.close()
        got, audio = self.ask({"op": "speak", "text": "Szia!"})
        self.assertTrue(got["ok"], got)
        self.assertEqual(len(audio), got["data"]["bytes"])
        self.assertTrue(self.ask({"op": "health"})[0]["ok"])

    def test_requests_wait_for_each_other(self) -> None:
        self.start(DELVE_TTS_FAKE_LOAD_S="0.5")
        first = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        first.connect(self.sock)
        first.sendall(b'{"op": "load"}\n')  # loading: the next one waits in the backlog
        t0 = time.monotonic()
        got, audio = self.ask({"op": "speak", "text": "Szia!"})
        self.assertTrue(got["ok"])
        self.assertGreater(time.monotonic() - t0, 0.3)
        first.settimeout(5)
        self.assertIn(b'"loaded": true', first.recv(65536))
        first.close()

    def test_refuses_to_start_wrong(self) -> None:
        def run(*args: str, **env: str) -> subprocess.CompletedProcess[bytes]:
            return subprocess.run(  # fixed argv, test-only
                [sys.executable, "-I", PROGRAM, *args],
                capture_output=True, timeout=20, check=False, env=self.env | env,
            )  # fmt: skip

        base = ("--model", self.model, "--voice", self.voice)
        self.assertEqual(run(*base).returncode, 2)  # no socket at all
        self.assertEqual(run("--voice", self.voice, "--socket", self.sock).returncode, 2)
        self.assertEqual(run(*base, "--threads", "x").returncode, 2)
        self.assertEqual(run(*base, "--steps", "2", "--socket", self.sock).returncode, 2)
        self.assertEqual(run(*base, "--say", "Szia").returncode, 2)  # no --out
        missing = run("--model", os.path.join(self.tmp, "nope"), "--voice", self.voice,
                      "--socket", self.sock)  # fmt: skip
        self.assertEqual(missing.returncode, 1)
        os.unlink(os.path.join(self.tmp, "d06.txt"))
        self.assertEqual(run(*base, "--socket", self.sock).returncode, 1)  # the voice's text
        with open(os.path.join(self.tmp, "d06.txt"), "w", encoding="utf-8") as f:
            f.write(VOICE_TEXT)
        plain = os.path.join(self.tmp, "plain")
        with open(plain, "w") as f:
            f.write("x")
        self.assertEqual(run(*base, "--socket", plain).returncode, 2)

    def test_say_once_into_a_file(self) -> None:
        out = os.path.join(self.tmp, "once.wav")
        done = subprocess.run(  # fixed argv, test-only
            self.argv("--say", "Jó reggelt!", "--out", out),
            capture_output=True, timeout=20, check=False, env=self.env,
        )  # fmt: skip
        self.assertEqual(done.returncode, 0, done.stderr)
        info = json.loads(done.stdout)
        self.assertTrue(info["ok"])
        with wave.open(out) as w:
            self.assertEqual(w.getframerate(), 24000)
        self.assertEqual(os.path.getsize(out), info["data"]["bytes"])
        busy = subprocess.run(  # fixed argv, test-only
            self.argv("--say", "Szia", "--out", out),
            capture_output=True, timeout=20, check=False,
            env=self.env | {"DELVE_TTS_FAKE_FREE_MIB": "100"},
        )  # fmt: skip
        self.assertEqual(busy.returncode, 1)
        self.assertEqual(json.loads(busy.stdout)["error"], "busy")


if __name__ == "__main__":
    unittest.main(verbosity=1)
