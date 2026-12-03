#!/usr/bin/env python3
"""delve-tts: speech for the Delve backend (D-67).

OmniVoice (k2-fsa, 0.6B) reads a text aloud in one voice, cloned from a short sample in
this repository (tts/voices/d06.wav and its text - a designed voice, nobody's recording).
The setup measured next to the llama-server presets (V3c-0, "B16"): the language model on
the GPU in fp16, the audio tokenizer (encoder and decoder) on the CPU, 16 decoding steps -
about 1.4 GB on the card, 4.6 GB of RAM, a 5 s sentence in about 0.7 s.

systemd holds the socket (delve-tts.socket, root:delve 0660) and starts this program on
the first connection; it answers one request per connection, one at a time:

  -> {"op":"speak","text":"..."}\n
  <- {"ok":true,"data":{"rate":24000,"bytes":N,"ms":512,"seconds":4.8}}\n  then N bytes
     of WAV (PCM16, mono)
  -> {"op":"load"}\n      load the model now (the backend warms it up); answers when ready
  -> {"op":"health"}\n    whether it is loaded, the device, the voice; loads nothing
  -> {"op":"unload"}\n    answers, then exits: the card and the RAM are free again
  <- {"ok":false,"error":"bad_request|too_long|busy|failed","message":"..."}\n

The model is loaded by the first `load` or `speak`, not at start. Before that the free
memory of the card is checked: the card drives the desktop too and keeps at least
--reserve-mib for it, so when the model does not fit next to what runs there (a large
llama-server preset) the answer is `busy` and nothing is loaded; once loaded, the process
may not grow past what was free then minus that reserve. After --idle-exit seconds
without a request the program exits; the next request starts it again through the socket.

Nothing is written to disk and the text is never logged - the journal gets its length,
the audio's length and the time.

Without systemd: --socket PATH binds the socket itself; --say TEXT --out FILE speaks once
into a WAV file (no socket at all). DELVE_TTS_FAKE=1 replaces the model with a tone whose
length follows the text, for tests/test_delve_tts.py (no torch, no GPU).
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import math
import os
import select
import socket
import stat
import struct
import sys
import time
import warnings
import wave
from pathlib import Path
from typing import Any

VERSION = "1"
LISTEN_FDS_START = 3  # sd_listen_fds(3): the first passed descriptor
MAX_HEADER = 8192  # one request line: a 400-character text, escaped
IO_TIMEOUT_S = 15.0  # a client that stops sending or reading
DRAIN_TIMEOUT_S = 2.0
DRAIN_MAX = 1 << 20
LANGUAGE = "hu"
WARMUP_TEXT = "Rendben."

# Run by hand too, it behaves as under systemd: the cards in PCI bus order (the 4070 SUPER
# is cuda:0, the presets' CUDA0), nothing fetched from Hugging Face - transformers would
# fetch "hub kernels" while loading, which the measured setup never used (it loads on the
# CPU first, where none apply).
for _key, _value in (("CUDA_DEVICE_ORDER", "PCI_BUS_ID"), ("USE_HUB_KERNELS", "NO"),
                     ("HF_HUB_OFFLINE", "1"), ("TRANSFORMERS_OFFLINE", "1"),
                     ("HF_HUB_DISABLE_PROGRESS_BARS", "1")):  # fmt: skip
    os.environ.setdefault(_key, _value)


def say(msg: str) -> None:
    sys.stderr.write(f"delve-tts: {msg}\n")
    sys.stderr.flush()


class Refusal(Exception):
    """An answer with an error code: bad_request, too_long, busy, failed."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def wav_bytes(pcm: bytes, rate: int) -> bytes:
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return out.getvalue()


def read_voice(path: Path) -> str:
    """The text spoken in the voice sample: the file next to it with .txt."""
    text = " ".join(path.with_suffix(".txt").read_text(encoding="utf-8").split())
    if not text:
        raise ValueError(f"{path.with_suffix('.txt')} is empty")
    return text


# --- engines ---------------------------------------------------------------------------


class FakeEngine:
    """A 220 Hz tone, 60 ms per character (at least 0.3 s), at 24 kHz.

    DELVE_TTS_FAKE_FREE_MIB: the card's free memory it pretends to see (6000);
    DELVE_TTS_FAKE_LOAD_S: how long loading takes (0.05);
    DELVE_TTS_FAKE_FAIL_ON: a text containing this fails like a broken generation."""

    name = "fake"
    rate = 24000

    def __init__(self, opts: argparse.Namespace) -> None:
        self.opts = opts
        self.loaded = False
        self.load_ms = 0
        self.free_mib = int(os.environ.get("DELVE_TTS_FAKE_FREE_MIB", "6000"))
        self.load_s = float(os.environ.get("DELVE_TTS_FAKE_LOAD_S", "0.05"))
        self.fail_on = os.environ.get("DELVE_TTS_FAKE_FAIL_ON", "")

    def load(self) -> None:
        if self.free_mib < self.opts.need_mib + self.opts.reserve_mib:
            raise Refusal(
                "busy",
                f"{self.free_mib} MiB free on the card, {self.opts.need_mib} MiB needed "
                f"and {self.opts.reserve_mib} MiB kept for the desktop",
            )
        time.sleep(self.load_s)
        self.loaded = True

    def speak(self, text: str) -> bytes:
        if self.fail_on and self.fail_on in text:
            raise RuntimeError("the fake generation failed")
        n = int(max(0.3, 0.06 * len(text)) * self.rate)
        return b"".join(
            struct.pack("<h", int(8000 * math.sin(2 * math.pi * 220 * i / self.rate)))
            for i in range(n)
        )

    def info(self) -> dict[str, Any]:
        return {"engine": self.name, "gpu": "fake", "vram_mib": 1400 if self.loaded else 0}


class OmniEngine:
    """OmniVoice as measured in V3c-0 (B16). torch and omnivoice are imported on load."""

    name = "omnivoice"

    def __init__(self, opts: argparse.Namespace) -> None:
        self.opts = opts
        self.loaded = False
        self.load_ms = 0
        self.rate = 24000
        self._torch: Any = None
        self._model: Any = None
        self._prompt: Any = None
        self._device: Any = None
        self._gpu = ""

    def load(self) -> None:
        import torch  # the venv's; heavy, so only here

        if not torch.cuda.is_available():
            raise Refusal("failed", "no CUDA device is visible")
        device = torch.device(self.opts.device)
        free, total = torch.cuda.mem_get_info(device)  # also creates the CUDA context
        mib = 1 << 20
        if free < (self.opts.need_mib + self.opts.reserve_mib) * mib:
            raise Refusal(
                "busy",
                f"{free // mib} MiB free on the card, {self.opts.need_mib} MiB needed and "
                f"{self.opts.reserve_mib} MiB kept for the desktop",
            )
        # never past what is free now minus the desktop's part: a long sentence that does
        # not fit fails alone, the llama-server and the monitors keep theirs
        torch.cuda.set_per_process_memory_fraction(
            (free - self.opts.reserve_mib * mib) / total, device
        )
        torch.set_num_threads(self.opts.threads)
        # the journal gets warnings, not progress bars (pydub misses ffmpeg: not needed here)
        warnings.filterwarnings("ignore", category=RuntimeWarning, module="pydub")
        from transformers.utils import logging as transformers_logging

        transformers_logging.set_verbosity_error()
        transformers_logging.disable_progress_bar()
        from omnivoice import OmniVoice

        model = OmniVoice.from_pretrained(str(self.opts.model), dtype=torch.float16)
        # loaded on the CPU, the audio tokenizer with it; only the language model goes to
        # the card - the tokenizer runs on its own device (OmniVoice asks it for it)
        tokenizer = model.audio_tokenizer
        model.audio_tokenizer = None
        model.to(device)
        model.audio_tokenizer = tokenizer
        model.eval()
        self.rate = int(model.sampling_rate)
        self._prompt = model.create_voice_clone_prompt(
            ref_audio=str(self.opts.voice), ref_text=read_voice(self.opts.voice)
        )
        self._torch, self._model, self._device = torch, model, device
        self._gpu = torch.cuda.get_device_name(device)
        self._generate(WARMUP_TEXT)  # the first generation sets up the CUDA kernels
        self.loaded = True

    def _generate(self, text: str) -> Any:
        torch = self._torch
        torch.manual_seed(self.opts.seed)  # the same text sounds the same every time
        try:
            with torch.inference_mode():
                audio = self._model.generate(
                    text=text,
                    language=LANGUAGE,
                    voice_clone_prompt=self._prompt,
                    num_step=self.opts.steps,
                )[0]
        except torch.cuda.OutOfMemoryError as exc:
            raise Refusal("busy", "out of memory on the card for this text") from exc
        finally:
            torch.cuda.empty_cache()  # back to the model's own ~1.4 GB between requests
        return audio

    def speak(self, text: str) -> bytes:
        import numpy as np

        audio = self._generate(text)
        pcm = np.clip(np.asarray(audio, dtype=np.float32), -1.0, 1.0)
        return (pcm * 32767.0).astype("<i2").tobytes()

    def info(self) -> dict[str, Any]:
        if not self.loaded:
            return {"engine": self.name}
        reserved = self._torch.cuda.memory_reserved(self._device) >> 20
        return {"engine": self.name, "gpu": self._gpu, "vram_mib": reserved}


# --- the protocol ----------------------------------------------------------------------


class Server:
    def __init__(self, opts: argparse.Namespace, engine: Any) -> None:
        self.opts = opts
        self.engine = engine
        self.exit_after = False

    def ensure_loaded(self) -> None:
        if self.engine.loaded:
            return
        t0 = time.monotonic()
        try:
            self.engine.load()
        except Refusal as exc:
            say(f"load error={exc.code}: {exc.message}")
            raise
        except Exception as exc:  # a broken install: say what, keep answering
            say(f"load error=failed: {type(exc).__name__}: {exc}")
            raise Refusal("failed", f"the model could not be loaded: {type(exc).__name__}") from exc
        self.engine.load_ms = round((time.monotonic() - t0) * 1000)
        info = self.engine.info()
        say(
            f"ready: {self.engine.name} loaded in {self.engine.load_ms} ms, "
            f"{info.get('gpu')}, vram {info.get('vram_mib')} MiB, voice {self.opts.voice.stem}, "
            f"{self.opts.steps} steps, {self.opts.threads} threads"
        )

    def health(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "loaded": self.engine.loaded,
            "device": self.opts.device,
            "voice": self.opts.voice.stem,
            "steps": self.opts.steps,
            "threads": self.opts.threads,
            "max_chars": self.opts.max_chars,
            "idle_exit_s": self.opts.idle_exit,
            "version": VERSION,
            "omnivoice": _package_version("omnivoice"),
        }
        out.update(self.engine.info())
        if self.engine.loaded:
            out["load_ms"] = self.engine.load_ms
        return out

    def speak(self, req: dict[str, Any]) -> tuple[dict[str, Any], bytes]:
        text = req.get("text")
        if not isinstance(text, str):
            raise Refusal("bad_request", "text: the text to speak")
        text = " ".join(text.split())
        if not text:
            raise Refusal("bad_request", "the text is empty")
        if len(text) > self.opts.max_chars:
            raise Refusal("too_long", f"at most {self.opts.max_chars} characters")
        self.ensure_loaded()
        t0 = time.monotonic()
        try:
            pcm = self.engine.speak(text)
        except Refusal as exc:
            say(f"speak error={exc.code} chars={len(text)}")
            raise
        except Exception as exc:
            say(f"speak error=failed chars={len(text)}: {type(exc).__name__}")
            raise Refusal("failed", "the speech could not be generated") from exc
        ms = round((time.monotonic() - t0) * 1000)
        audio = wav_bytes(pcm, self.engine.rate)
        seconds = round(len(pcm) / 2 / self.engine.rate, 2)
        say(f"speak chars={len(text)} seconds={seconds:.2f} ms={ms}")
        data = {"rate": self.engine.rate, "bytes": len(audio), "ms": ms, "seconds": seconds}
        return data, audio

    def answer(self, line: bytes) -> tuple[dict[str, Any], bytes]:
        """The answer line's object and the bytes after it."""
        try:
            req = json.loads(line)
        except ValueError:
            req = None
        if not isinstance(req, dict) or not isinstance(req.get("op"), str):
            say("request: not a JSON object with an op")
            raise Refusal("bad_request", 'expected {"op": ...}')
        op = req["op"]
        if op == "health":
            return {"ok": True, "data": self.health()}, b""
        if op == "load":
            self.ensure_loaded()
            return {"ok": True, "data": self.health()}, b""
        if op == "speak":
            data, audio = self.speak(req)
            return {"ok": True, "data": data}, audio
        if op == "unload":
            self.exit_after = True
            say("unload: exiting (the socket starts it again)")
            return {"ok": True, "data": {"loaded": self.engine.loaded}}, b""
        say("request: unknown op")
        raise Refusal("bad_request", "unknown op")

    def handle(self, conn: socket.socket) -> None:
        conn.settimeout(IO_TIMEOUT_S)
        consumed = False
        try:
            line, consumed = read_line(conn)
        except OSError:
            line = None
        try:
            if line is None:
                say("request: no request line")
                raise Refusal("bad_request", "expected one JSON line")
            head, body = self.answer(line)
        except Refusal as exc:
            head, body = {"ok": False, "error": exc.code, "message": exc.message}, b""
        try:
            conn.sendall(json.dumps(head, ensure_ascii=False).encode() + b"\n" + body)
        except OSError:
            say("the client left before the answer")
            return
        if not consumed:
            with contextlib.suppress(OSError):
                conn.shutdown(socket.SHUT_WR)
                drain(conn)


def read_line(conn: socket.socket) -> tuple[bytes | None, bool]:
    """The request line (None: none came), and whether nothing was left unread."""
    acc = b""
    while True:
        chunk = conn.recv(4096)
        if not chunk:
            return None, True
        acc += chunk
        pos = acc.find(b"\n")
        if pos >= 0:
            return (acc[:pos], True) if pos <= MAX_HEADER else (None, False)
        if len(acc) > MAX_HEADER:
            return None, False


def drain(conn: socket.socket) -> None:
    """What is left of a request answered early, read and dropped (bounded)."""
    conn.settimeout(DRAIN_TIMEOUT_S)
    total = 0
    while total < DRAIN_MAX:
        try:
            chunk = conn.recv(65536)
        except OSError:
            return
        if not chunk:
            return
        total += len(chunk)


def _package_version(name: str) -> str | None:
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version(name)
    except PackageNotFoundError:
        return None


# --- sockets and the loop --------------------------------------------------------------


def systemd_socket() -> socket.socket | None:
    """The socket systemd passed (LISTEN_PID/LISTEN_FDS), or None."""
    pid, fds = os.environ.get("LISTEN_PID"), os.environ.get("LISTEN_FDS")
    if not pid or not fds or not pid.isdigit() or not fds.isdigit():
        return None
    if int(pid) != os.getpid() or int(fds) != 1:
        say(f"expected exactly one socket from systemd, got {fds}")
        return None
    for key in ("LISTEN_PID", "LISTEN_FDS", "LISTEN_FDNAMES"):
        os.environ.pop(key, None)
    os.set_inheritable(LISTEN_FDS_START, False)
    return socket.socket(fileno=LISTEN_FDS_START)


def bind_socket(path: str) -> socket.socket | None:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISSOCK(st.st_mode):
            say(f"{path} exists and is not a socket")
            return None
        os.unlink(path)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.bind(path)
        sock.listen(16)
    except OSError as exc:
        say(f"bind {path}: {exc.strerror}")
        sock.close()
        return None
    os.chmod(path, 0o660)
    return sock


def serve(server: Server, listener: socket.socket) -> int:
    say(
        f"listening: voice {server.opts.voice.stem}, the model loads with the first request"
        + (f", exits after {server.opts.idle_exit} s idle" if server.opts.idle_exit else "")
    )
    timeout = server.opts.idle_exit if server.opts.idle_exit > 0 else None
    while True:
        ready, _, _ = select.select([listener], [], [], timeout)
        if not ready:
            say(f"idle for {server.opts.idle_exit} s: exiting (the socket starts it again)")
            return 0
        try:
            conn, _ = listener.accept()
        except InterruptedError:
            continue
        except OSError as exc:
            say(f"accept: {exc.strerror}")
            time.sleep(0.1)
            continue
        with conn:
            server.handle(conn)
        if server.exit_after:
            return 0


def parse_args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="delve-tts",
        description="Speech for the Delve backend: started by delve-tts.socket it takes the "
        "socket from systemd; --socket binds one itself, --say speaks once into --out.",
    )
    p.add_argument("--model", type=Path, required=True, help="the OmniVoice model directory")
    p.add_argument("--voice", type=Path, required=True, help="the voice sample (WAV); its text in .txt")
    p.add_argument("--device", default="cuda:0")
    p.add_argument("--threads", type=int, default=8, help="CPU threads (the audio tokenizer)")
    p.add_argument("--steps", type=int, default=16, help="decoding steps (B16)")
    p.add_argument("--seed", type=int, default=1234)
    p.add_argument("--max-chars", type=int, default=400, help="the longest text of one request")
    p.add_argument("--need-mib", type=int, default=1600, help="the card memory the model needs")
    p.add_argument("--reserve-mib", type=int, default=1536, help="kept free on the card")
    p.add_argument("--idle-exit", type=int, default=0, help="exit after this many idle seconds")
    p.add_argument("--socket", help="bind this socket instead of systemd's")
    p.add_argument("--say", help="speak this once and exit")
    p.add_argument("--out", help="with --say: the WAV file (- for stdout)")
    p.add_argument("--version", action="version", version=f"delve-tts {VERSION}")
    opts = p.parse_args(argv)
    limits = (("threads", 1, 64), ("steps", 4, 64), ("max_chars", 20, 2000),
              ("need_mib", 0, 65536), ("reserve_mib", 0, 65536), ("idle_exit", 0, 86400))  # fmt: skip
    for name, lo, hi in limits:
        if not lo <= getattr(opts, name) <= hi:
            p.error(f"--{name.replace('_', '-')} must be {lo}..{hi}")
    if opts.say is not None and not opts.out:
        p.error("--say needs --out")
    return opts


def main(argv: list[str] | None = None) -> int:
    try:
        opts = parse_args(sys.argv[1:] if argv is None else argv)
    except SystemExit as exc:
        return int(exc.code or 0)
    if not (opts.model / "config.json").is_file():
        say(f"no model at {opts.model} (config.json missing)")
        return 1
    try:
        read_voice(opts.voice)
        if not opts.voice.is_file():
            raise FileNotFoundError(str(opts.voice))
    except (OSError, ValueError) as exc:
        say(f"no voice sample: {exc}")
        return 1
    engine = FakeEngine(opts) if os.environ.get("DELVE_TTS_FAKE") == "1" else OmniEngine(opts)
    server = Server(opts, engine)

    if opts.say is not None:
        try:
            data, audio = server.speak({"text": opts.say})
        except Refusal as exc:
            print(json.dumps({"ok": False, "error": exc.code, "message": exc.message}))
            return 1
        if opts.out == "-":
            sys.stdout.buffer.write(audio)
        else:
            Path(opts.out).write_bytes(audio)
            print(json.dumps({"ok": True, "data": data | {"load_ms": engine.load_ms}}))
        return 0

    listener = systemd_socket()
    if listener is None and opts.socket:
        listener = bind_socket(opts.socket)
    if listener is None:
        say("no socket: start it through delve-tts.socket, or give --socket or --say")
        return 2
    with listener:
        return serve(server, listener)


if __name__ == "__main__":
    sys.exit(main())
