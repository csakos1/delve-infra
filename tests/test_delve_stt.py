"""stt/delve-stt offline tests (D-66): the socket protocol, decoding, limits, systemd's socket.

The model is not downloaded: `delve-stt-fake` is the same program built with a stand-in for
libparakeet (stt/fake_parakeet.cpp) whose "text" says how many 16 kHz samples reached it -
so decoding, mixing down and resampling are checked for real. Build it first, then point
DELVE_STT_FAKE at it (the CI's stt job does both); without it every test is skipped:

    cmake -S stt -B /tmp/stt -DWHISPER_DIR=$HOME/src/whisper.cpp -DDELVE_STT_TEST=ON
    cmake --build /tmp/stt -j --target delve-stt-fake
    DELVE_STT_FAKE=/tmp/stt/delve-stt-fake python3 -I tests/test_delve_stt.py

Exit 0 = all OK.
"""

from __future__ import annotations

import io
import json
import math
import os
import shutil
import socket
import stat
import struct
import subprocess
import tempfile
import time
import unittest
import wave

FAKE = os.environ.get("DELVE_STT_FAKE", "")


def wav(seconds: float, rate: int = 16000, channels: int = 1) -> bytes:
    """A 440 Hz tone as 16-bit PCM WAV."""
    n = int(seconds * rate)
    frames = bytearray()
    for i in range(n):
        v = int(8000 * math.sin(2 * math.pi * 440 * i / rate))
        frames += struct.pack("<h", v) * channels
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(bytes(frames))
    return out.getvalue()


@unittest.skipUnless(FAKE and os.access(FAKE, os.X_OK), "DELVE_STT_FAKE: build delve-stt-fake")
class SttTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="delve-stt-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.model = os.path.join(self.tmp, "ggml-parakeet-test.bin")
        with open(self.model, "wb") as f:
            f.write(b"fake")
        self.sock = os.path.join(self.tmp, "stt.sock")

    def start(self, *args: str) -> subprocess.Popen[bytes]:
        proc = subprocess.Popen(  # fixed argv, test-only
            [FAKE, "--model", self.model, "--socket", self.sock, "--threads", "2", *args],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        self.addCleanup(self.stop, proc)
        for _ in range(200):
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

    def ask(self, head: bytes, body: bytes = b"", *, pieces: int = 1) -> dict:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(10)
            s.connect(self.sock)
            data = head + body
            step = max(1, len(data) // pieces)
            for i in range(0, len(data), step):
                s.sendall(data[i : i + step])
                if pieces > 1:
                    time.sleep(0.01)
            s.shutdown(socket.SHUT_WR)
            out = b""
            while chunk := s.recv(65536):
                out += chunk
        self.assertTrue(out.endswith(b"\n"), out)
        self.assertEqual(out.count(b"\n"), 1, out)
        return json.loads(out)

    def transcribe(self, audio: bytes, **extra: object) -> dict:
        head = json.dumps({"op": "transcribe", "bytes": len(audio), **extra}).encode() + b"\n"
        return self.ask(head, audio)

    def test_health(self) -> None:
        self.start()
        got = self.ask(b'{"op": "health"}\n')
        self.assertTrue(got["ok"])
        self.assertEqual(got["data"]["model"], "ggml-parakeet-test.bin")
        self.assertEqual(got["data"]["threads"], 2)
        self.assertEqual(got["data"]["parakeet"], "fake")
        self.assertEqual(stat.S_IMODE(os.stat(self.sock).st_mode), 0o660)

    def test_decoding_resamples_and_mixes_down(self) -> None:
        self.start()
        for rate, channels in ((16000, 1), (48000, 2), (44100, 1), (8000, 1)):
            got = self.transcribe(wav(1.0, rate, channels))
            self.assertTrue(got["ok"], got)
            samples = int(got["data"]["text"].split()[0])
            self.assertLessEqual(abs(samples - 16000), 32, (rate, channels, got))
            self.assertAlmostEqual(got["data"]["seconds"], 1.0, delta=0.01)
            self.assertIsInstance(got["data"]["ms"], int)

    def test_text_is_tidied_and_comes_back_as_utf8(self) -> None:
        self.start()
        got = self.transcribe(wav(3.0))
        self.assertEqual(got["data"]["text"], "Nézd meg, mennyi most a Balaton vízállása")
        # header and body sent in many small pieces arrive the same
        head = json.dumps({"op": "transcribe", "bytes": len(wav(3.0))}).encode() + b"\n"
        slow = self.ask(head, wav(3.0), pieces=40)
        self.assertEqual(slow["data"]["text"], got["data"]["text"])

    def test_silence_is_empty_text(self) -> None:
        self.start()
        got = self.transcribe(wav(0.1))
        self.assertEqual(got["data"]["text"], "")
        self.assertTrue(got["ok"])

    def test_limits(self) -> None:
        self.start("--max-seconds", "2", "--max-bytes", "200000")
        self.assertEqual(self.transcribe(wav(3.0))["error"], "too_long")  # 96 kB, 3 s
        self.assertEqual(self.transcribe(wav(1.5), max_s=1)["error"], "too_long")
        self.assertTrue(self.transcribe(wav(1.5), max_s=10)["ok"])  # the server's 2 s still rules
        big = self.ask(b'{"op": "transcribe", "bytes": 200001}\n')
        self.assertEqual(big["error"], "too_large")
        self.assertEqual(self.transcribe(wav(1.0, 48000, 2) * 3)["error"], "too_large")

    def test_bad_requests(self) -> None:
        self.start()
        self.assertEqual(self.ask(b"not json\n")["error"], "bad_request")
        self.assertEqual(self.ask(b"[1, 2]\n")["error"], "bad_request")
        self.assertEqual(self.ask(b'{"op": "rm"}\n')["error"], "bad_request")
        self.assertEqual(self.ask(b'{"op": "transcribe"}\n')["error"], "bad_request")
        self.assertEqual(self.ask(b'{"op": "transcribe", "bytes": -5}\n')["error"], "bad_request")
        self.assertEqual(self.ask(b'{"op": "transcribe", "bytes": 0}\n')["error"], "too_large")
        self.assertEqual(self.ask(b"x" * 5000)["error"], "bad_request")  # no line end
        short = self.ask(b'{"op": "transcribe", "bytes": 1000}\n', b"\0" * 500)
        self.assertEqual(short["error"], "bad_request")
        longer = self.ask(b'{"op": "transcribe", "bytes": 10}\n', b"RIFF" + b"\0" * 100)
        self.assertEqual(longer["error"], "bad_request")
        garbage = self.transcribe(os.urandom(4000))
        self.assertEqual(garbage["error"], "bad_audio")
        # still answering after all that
        self.assertTrue(self.ask(b'{"op": "health"}\n')["ok"])

    def test_a_client_that_stops_does_not_hold_the_others(self) -> None:
        self.start()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as idle:
            idle.connect(self.sock)
            idle.sendall(b'{"op": "transcribe", "bytes": 1000}\n')
            # the server waits for this one up to its I/O timeout; the next is answered after
            t0 = time.monotonic()
            idle.close()
            self.assertTrue(self.transcribe(wav(1.0))["ok"])
            self.assertLess(time.monotonic() - t0, 5)

    def test_nothing_of_the_text_in_the_log(self) -> None:
        proc = self.start()
        self.transcribe(wav(3.0))
        proc.terminate()
        _, err = proc.communicate(timeout=5)
        log = err.decode()
        self.assertIn("ready: model ggml-parakeet-test.bin", log)
        self.assertIn("transcribe seconds=3.00", log)
        self.assertNotIn("Balaton", log)

    def test_idle_exit(self) -> None:
        proc = self.start("--idle-exit", "1")
        self.assertTrue(self.ask(b'{"op": "health"}\n')["ok"])
        self.assertEqual(proc.wait(5), 0)

    def test_socket_from_systemd(self) -> None:
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(self.sock)
        listener.listen(4)
        # what systemd does: the socket as fd 3, LISTEN_PID = the program's own pid
        proc = subprocess.Popen(  # fixed argv, test-only
            ["sh", "-c", 'exec 3<&0; LISTEN_PID=$$ LISTEN_FDS=1 exec "$0" "$@" 0</dev/null',
             FAKE, "--model", self.model],
            stdin=listener.fileno(),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        self.addCleanup(self.stop, proc)
        listener.close()
        self.assertTrue(self.transcribe(wav(1.0))["ok"])
        self.assertTrue(self.ask(b'{"op": "health"}\n')["ok"])

    def test_refuses_to_start_wrong(self) -> None:
        def run(*args: str) -> subprocess.CompletedProcess[bytes]:
            return subprocess.run([FAKE, *args], capture_output=True, timeout=10, check=False)

        self.assertEqual(run("--model", self.model).returncode, 2)  # no socket at all
        self.assertEqual(run("--socket", self.sock).returncode, 2)  # no model
        self.assertEqual(run("--model", self.model, "--threads", "x").returncode, 2)
        missing = run("--model", os.path.join(self.tmp, "nope.bin"), "--socket", self.sock)
        self.assertEqual(missing.returncode, 1)
        with open(os.path.join(self.tmp, "a.wav"), "wb") as f:
            f.write(wav(3.0))
        once = run("--model", self.model, "--file", os.path.join(self.tmp, "a.wav"))
        self.assertEqual(once.returncode, 0)
        self.assertEqual(json.loads(once.stdout)["data"]["text"][:9], "Nézd meg,")
        plain = os.path.join(self.tmp, "plain")
        with open(plain, "w") as f:
            f.write("x")
        self.assertEqual(run("--model", self.model, "--socket", plain).returncode, 2)


if __name__ == "__main__":
    unittest.main(verbosity=1)
