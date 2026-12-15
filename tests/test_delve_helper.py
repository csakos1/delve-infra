"""bin/delve-helper offline tests: request parsing, verbs, parsers on the recorded samples.

No systemd or GPU needed: the module's RUN hook is replaced by a fake that checks the
exact argv and answers from tests/fixtures/system/. Exit 0 = all OK.
"""

from __future__ import annotations

import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from collections.abc import Sequence
from datetime import UTC, datetime

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
FIX = os.path.join(ROOT, "tests", "fixtures", "system")
_loader = importlib.machinery.SourceFileLoader("delve_helper", os.path.join(ROOT, "bin", "delve-helper"))
_spec = importlib.util.spec_from_loader("delve_helper", _loader)
assert _spec is not None
helper = importlib.util.module_from_spec(_spec)
_loader.exec_module(helper)

ENV = {"LLAMA_USER": "operator", "AGENT_USER": "agent"}


def fixture(name: str) -> str:
    with open(os.path.join(FIX, name), encoding="utf-8") as f:
        return f.read()


class FakeRun:
    """Answers argv -> (exit code, stdout, stderr); records every call."""

    def __init__(self, answers: dict[tuple[str, ...], tuple[int, str, str]]) -> None:
        self.answers = answers
        self.calls: list[tuple[list[str], float]] = []

    def __call__(self, argv: Sequence[str], timeout: float) -> subprocess.CompletedProcess[str]:
        self.calls.append((list(argv), timeout))
        key = tuple(argv)
        if key not in self.answers:
            raise AssertionError(f"unexpected command: {argv}")
        code, out, err = self.answers[key]
        if code == -1:
            raise helper.HelperError("timeout", f"{argv[0]} did not finish in {timeout:g} s")
        return subprocess.CompletedProcess(list(argv), code, out, err)


def show_argv(user: str, unit: str) -> tuple[str, ...]:
    return (
        "/usr/bin/systemctl", "--user", "-M", f"{user}@", "show", "--timestamp=unix", unit,
        "-p", "LoadState,ActiveState,SubState,Result,ActiveEnterTimestamp,"
        "InactiveEnterTimestamp,MainPID,NRestarts",
    )


GPU_ARGV = (
    "/usr/bin/nvidia-smi",
    "--query-gpu=index,name,temperature.gpu,memory.used,memory.total,utilization.gpu,"
    "power.draw,power.limit",
    "--format=csv,noheader,nounits",
)


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self._orig = helper.RUN

    def tearDown(self) -> None:
        helper.RUN = self._orig

    def use(self, answers: dict[tuple[str, ...], tuple[int, str, str]]) -> FakeRun:
        fake = FakeRun(answers)
        helper.RUN = fake
        return fake

    def ask(self, raw: bytes | str) -> dict:
        if isinstance(raw, str):
            raw = raw.encode()
        out, _verb = helper.respond(raw, ENV)
        # the response must be one JSON line
        line = json.dumps(out, separators=(",", ":"))
        self.assertNotIn("\n", line)
        return json.loads(line)


class Requests(Base):
    def test_bad_requests(self) -> None:
        self.use({})
        for raw in (b"nope", b"[]", b'{"verb": 1}', b'{"verb": "gpu.status", "x": 1}',
                    b'{"verb": "llama.status", "args": ["--now"]}', b"\xff\xfe", b"{}"):
            with self.subTest(raw=raw):
                r = self.ask(raw)
                self.assertFalse(r["ok"])
                self.assertEqual(r["error"], "bad_request")

    def test_too_long(self) -> None:
        self.use({})
        r = self.ask(b'{"verb": "' + b"x" * 2000 + b'"}')
        self.assertEqual(r["error"], "bad_request")

    def test_unknown_verb_runs_nothing(self) -> None:
        fake = self.use({})
        for verb in ("llama.restart", "shell", "gpu.status ; id", "LLAMA.STOP"):
            with self.subTest(verb=verb):
                r = self.ask(json.dumps({"verb": verb}))
                self.assertEqual(r["error"], "unknown_verb")
        self.assertEqual(fake.calls, [])

    def test_settings_validated(self) -> None:
        self.use({})
        for env in ({}, {"LLAMA_USER": "root; id", "AGENT_USER": "agent"},
                    {"LLAMA_USER": "operator", "AGENT_USER": "../x"},
                    {"LLAMA_USER": "operator", "AGENT_USER": "agent", "LLAMA_UNIT": "a b"}):
            with self.subTest(env=env):
                out, _ = helper.respond(b'{"verb": "llama.status"}', env)
                self.assertEqual(out["error"], "failed")


class Llama(Base):
    def test_status_running(self) -> None:
        fake = self.use({show_argv("operator", "llama-server"): (0, fixture("llama-show-running.txt"), "")})
        r = self.ask('{"verb": "llama.status"}')
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["data"], {
            "active_state": "active", "sub_state": "running", "result": "success",
            "active_since": 1792537434, "inactive_since": 1792535668,
            "main_pid": 1858856, "restarts": 0,
        })
        self.assertEqual(fake.calls[0][1], helper.SHOW_TIMEOUT_S)

    def test_status_stopped(self) -> None:
        self.use({show_argv("operator", "llama-server"): (0, fixture("llama-show-stopped.txt"), "")})
        d = self.ask('{"verb": "llama.status"}')["data"]
        self.assertEqual((d["active_state"], d["sub_state"], d["main_pid"]), ("inactive", "dead", None))
        self.assertEqual(d["inactive_since"], 1792535668)

    def test_stop_then_status(self) -> None:
        stop = ("/usr/bin/systemctl", "--user", "-M", "operator@", "stop", "llama-server")
        fake = self.use({
            stop: (0, "", ""),
            show_argv("operator", "llama-server"): (0, fixture("llama-show-stopped.txt"), ""),
        })
        r = self.ask('{"verb": "llama.stop"}')
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["data"]["active_state"], "inactive")
        self.assertEqual([c[0][4] for c in fake.calls], ["stop", "show"])
        self.assertEqual(fake.calls[0][1], helper.CONTROL_TIMEOUT_S)

    def test_start(self) -> None:
        start = ("/usr/bin/systemctl", "--user", "-M", "operator@", "start", "llama-server")
        self.use({
            start: (0, "", ""),
            show_argv("operator", "llama-server"): (0, fixture("llama-show-running.txt"), ""),
        })
        self.assertEqual(self.ask('{"verb": "llama.start"}')["data"]["active_state"], "active")

    def test_control_failure(self) -> None:
        start = ("/usr/bin/systemctl", "--user", "-M", "operator@", "start", "llama-server")
        self.use({start: (1, "", "Failed to connect to bus: No medium found\n")})
        r = self.ask('{"verb": "llama.start"}')
        self.assertEqual((r["error"], r["message"]), ("failed", "Failed to connect to bus: No medium found"))

    def test_control_timeout(self) -> None:
        stop = ("/usr/bin/systemctl", "--user", "-M", "operator@", "stop", "llama-server")
        self.use({stop: (-1, "", "")})
        self.assertEqual(self.ask('{"verb": "llama.stop"}')["error"], "timeout")

    def test_unit_not_found(self) -> None:
        self.use({show_argv("operator", "llama-server"): (0, "LoadState=not-found\nActiveState=inactive\n", "")})
        self.assertEqual(self.ask('{"verb": "llama.status"}')["error"], "unit_not_found")

    def test_custom_unit_names(self) -> None:
        self.use({show_argv("op2", "llm"): (0, fixture("llama-show-running.txt"), "")})
        out, _ = helper.respond(b'{"verb":"llama.status"}', {"LLAMA_USER": "op2", "LLAMA_UNIT": "llm", "AGENT_USER": "agent"})
        self.assertTrue(out["ok"], out)


class Hermes(Base):
    def test_status(self) -> None:
        self.use({show_argv("agent", "hermes-gateway"): (0, fixture("hermes-show-running.txt"), "")})
        d = self.ask('{"verb": "hermes.status"}')["data"]
        self.assertEqual(d["active_since"], 1792535518)
        self.assertIsNone(d["inactive_since"])  # empty value = never


class Gpus(Base):
    def test_running(self) -> None:
        self.use({GPU_ARGV: (0, fixture("gpu-running.csv"), "")})
        g = self.ask('{"verb": "gpu.status"}')["data"]["gpus"]
        self.assertEqual(len(g), 2)
        self.assertEqual(g[0], {
            "index": 0, "name": "NVIDIA GeForce RTX 4070 SUPER", "temp_c": 51.0,
            "mem_used_mib": 11381, "mem_total_mib": 12282, "util_pct": 6.0,
            "power_w": 40.39, "power_limit_w": 220.0,
        })
        self.assertEqual((g[1]["name"], g[1]["mem_used_mib"], g[1]["mem_total_mib"]),
                         ("NVIDIA GeForce RTX 3050", 6693, 8192))

    def test_stopped(self) -> None:
        self.use({GPU_ARGV: (0, fixture("gpu-stopped.csv"), "")})
        g = self.ask('{"verb": "gpu.status"}')["data"]["gpus"]
        self.assertEqual([x["mem_used_mib"] for x in g], [1266, 15])

    def test_not_available_values(self) -> None:
        self.use({GPU_ARGV: (0, "0, NVIDIA GeForce RTX 3050, [N/A], 15, 8192, [Not Supported], [N/A], 130.00\n", "")})
        g = self.ask('{"verb": "gpu.status"}')["data"]["gpus"][0]
        self.assertEqual((g["temp_c"], g["util_pct"], g["power_w"], g["power_limit_w"]), (None, None, None, 130.0))

    def test_no_devices(self) -> None:
        self.use({GPU_ARGV: (6, "No devices were found\n", "")})
        r = self.ask('{"verb": "gpu.status"}')
        self.assertEqual((r["error"], r["message"]), ("failed", "nvidia-smi: No devices were found"))

    def test_malformed_line(self) -> None:
        self.use({GPU_ARGV: (0, "0, NVIDIA, 51\n", "")})
        self.assertEqual(self.ask('{"verb": "gpu.status"}')["error"], "failed")


class Host(Base):
    def setUp(self) -> None:
        super().setUp()
        self._proc, self._sys = helper.PROC, helper.SYS
        self.tmp = os.path.join(os.environ.get("TMPDIR", "/tmp"), f"delve-proc-{os.getpid()}")
        os.makedirs(os.path.join(self.tmp, "sys", "kernel", "random"), exist_ok=True)
        for src, dst in (("proc-uptime.txt", "uptime"), ("proc-stat-excerpt.txt", "stat"),
                         ("proc-boot-id.txt", "sys/kernel/random/boot_id")):
            with open(os.path.join(self.tmp, dst), "w", encoding="ascii") as f:
                f.write(fixture(src))
        helper.PROC = self.tmp
        self.sysfs = tempfile.mkdtemp(prefix="delve-sysfs-")
        self.addCleanup(shutil.rmtree, self.sysfs, True)
        helper.SYS = self.sysfs

    def tearDown(self) -> None:
        helper.PROC, helper.SYS = self._proc, self._sys
        super().tearDown()

    def hwmon(self, n: int, name: str, temps: dict[int, tuple[str | None, str]]) -> None:
        """/sys/class/hwmon/hwmon<n>: its name, and temp<i>_input (with _label if given)."""
        d = os.path.join(self.sysfs, "class", "hwmon", f"hwmon{n}")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "name"), "w", encoding="ascii") as f:
            f.write(name + "\n")
        for i, (label, value) in temps.items():
            with open(os.path.join(d, f"temp{i}_input"), "w", encoding="ascii") as f:
                f.write(value + "\n")
            if label is not None:
                with open(os.path.join(d, f"temp{i}_label"), "w", encoding="ascii") as f:
                    f.write(label + "\n")

    def cpu(self) -> object:
        r = self.ask('{"verb": "host.status"}')
        self.assertTrue(r["ok"], r)
        return r["data"]["cpu_temp_c"]

    def test_host_status(self) -> None:
        fake = self.use({})
        r = self.ask('{"verb": "host.status"}')
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["data"], {"uptime_s": 135358, "booted_at": 1792443359,
                                     "boot_id": "8ea7721c-4790-4a12-a981-b52a87f45566",
                                     "cpu_temp_c": None})
        self.assertEqual(fake.calls, [])  # files only, no command

    def test_cpu_temp_amd(self) -> None:
        # the disks' and the GPUs' sensors are not the CPU; k10temp's Tctl is, not a CCD
        self.hwmon(0, "nvme", {1: ("Composite", "38850")})
        self.hwmon(2, "k10temp", {1: ("Tctl", "54875"), 3: ("Tccd1", "49250")})
        self.hwmon(4, "amdgpu", {1: ("edge", "41000")})
        self.assertEqual(self.cpu(), 54.9)

    def test_cpu_temp_die_before_control(self) -> None:
        self.hwmon(1, "k10temp", {1: ("Tctl", "74000"), 2: ("Tdie", "64000")})
        self.assertEqual(self.cpu(), 64.0)

    def test_cpu_temp_intel(self) -> None:
        self.hwmon(3, "coretemp", {2: ("Core 0", "58000"), 1: ("Package id 0", "61000")})
        self.assertEqual(self.cpu(), 61.0)

    def test_cpu_temp_unlabelled_and_unreadable(self) -> None:
        self.hwmon(1, "k10temp", {1: (None, "0"), 2: (None, "47125")})
        self.assertEqual(self.cpu(), 47.1)  # 0 is no reading
        self.hwmon(1, "k10temp", {1: (None, "x"), 2: (None, "-5")})
        self.assertIsNone(self.cpu())

    def test_cpu_temp_unknown_sensors(self) -> None:
        self.hwmon(0, "nvme", {1: ("Composite", "38850")})
        self.hwmon(1, "acpitz", {1: (None, "27800")})
        self.assertIsNone(self.cpu())

    def test_host_status_without_btime(self) -> None:
        with open(os.path.join(self.tmp, "stat"), "w", encoding="ascii") as f:
            f.write("cpu  1 2 3\n")
        r = self.ask('{"verb": "host.status"}')
        self.assertEqual((r["ok"], r["error"]), (False, "failed"))
        self.assertIn("btime", r["message"])


INC_ENV = dict(ENV, HERMES_BIN="/home/agent/.local/bin/hermes")
INC_ARGV = (
    "/usr/bin/systemd-run", "--user", "-M", "agent@", "--pipe", "--wait", "--quiet",
    "--collect", "--", "/home/agent/.local/bin/hermes", "cron", "incidents",
)


class Incidents(Base):
    def ask_inc(self, env: dict[str, str] = INC_ENV) -> dict:
        out, _ = helper.respond(b'{"verb": "agent.incidents"}', env)
        return json.loads(json.dumps(out))

    def test_closed_incident(self) -> None:
        fake = self.use({INC_ARGV: (0, fixture("incidents-closed.txt"), "")})
        r = self.ask_inc()
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["data"]["incidents"], [{
            "id": "98de85_009110dce5cf", "state": "closed", "job": "98de85fe6a1f",
            "type": "script", "first_seen": "2026-10-16T21:35:16.146881+02:00",
            "last_seen": "2026-10-16T21:35:16.146881+02:00",
            "error": "Script exited with code 2 stderr: cron_failtest: szimulált parse_failed",
        }])
        self.assertNotIn("/home/agent/.hermes/cron/output", json.dumps(r))
        self.assertEqual(fake.calls[0][1], helper.AGENT_TIMEOUT_S)

    def test_open_incident(self) -> None:
        self.use({INC_ARGV: (0, fixture("incidents-detected-synthetic.txt"), "")})
        r = self.ask_inc()
        self.assertEqual([i["state"] for i in r["data"]["incidents"]], ["detected"])

    def test_none(self) -> None:
        self.use({INC_ARGV: (0, fixture("incidents-none-detected.txt"), "")})
        self.assertEqual(self.ask_inc()["data"], {"incidents": []})

    def test_layout_change_fails_loudly(self) -> None:
        broken = fixture("incidents-closed.txt").replace("1 incident(s)", "2 incident(s)")
        self.use({INC_ARGV: (0, broken, "")})
        r = self.ask_inc()
        self.assertEqual((r["ok"], r["error"]), (False, "failed"))
        self.use({INC_ARGV: (0, "something else\n", "")})
        self.assertEqual(self.ask_inc()["error"], "failed")

    def test_command_fails(self) -> None:
        self.use({INC_ARGV: (1, "", "Failed to connect to bus: No medium found\n")})
        r = self.ask_inc()
        self.assertEqual(r["error"], "failed")
        self.assertIn("No medium found", r["message"])

    def test_hermes_bin_required_and_checked(self) -> None:
        self.use({})
        for value in ("", "hermes", "/home/agent/../root/x", "/usr/bin/hermes;id", "/a b"):
            with self.subTest(value=value):
                r = self.ask_inc(dict(ENV, HERMES_BIN=value))
                self.assertEqual(r["error"], "failed")
                self.assertIn("HERMES_BIN", r["message"])


PRESET_DIR = "/home/operator/.config/delve/llama"
MODELS_ARGV = (
    "/usr/bin/systemd-run", "--user", "-M", "operator@", "--pipe", "--wait", "--quiet",
    "--collect", "--", "/usr/bin/python3", "-I", "/usr/local/lib/delve/delve-helper",
    "--presets", PRESET_DIR,
)


def select_argv(name: str, directory: str = PRESET_DIR) -> tuple[str, ...]:
    return MODELS_ARGV[:9] + ("/usr/bin/ln", "-sfn", "--", f"{name}.env", f"{directory}/active.env")


def scan_json(active: str | None = "qwen-a") -> str:
    row = {"file": "Qwen3.8-27B-UD-IQ4_XS.gguf", "label": None, "note": None, "ctx": 98304,
           "vision": True, "thinking": "toggle", "size_bytes": 14252845984, "usable": True,
           "reason": None}
    return json.dumps({"active": active, "models": [
        dict(row, name="qwen-a"),
        dict(row, name="qwen-b", ctx=65536, label="Qwen 64K"),
        dict(row, name="small", ctx=32768, usable=False, reason="context_below_64k"),
    ]})


class Presets(Base):
    """`llama.models`, `llama.select` and the scan the llama user runs (`--presets`)."""

    def test_models(self) -> None:
        fake = self.use({MODELS_ARGV: (0, scan_json(), "")})
        r = self.ask('{"verb": "llama.models"}')
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["data"]["active"], "qwen-a")
        self.assertEqual([m["name"] for m in r["data"]["models"]], ["qwen-a", "qwen-b", "small"])
        self.assertEqual(r["data"]["models"][2]["reason"], "context_below_64k")
        self.assertEqual(len(fake.calls), 1)

    def test_models_output_is_not_trusted(self) -> None:
        rows = [
            {"name": "../x", "usable": True},
            {"name": "ok", "usable": "yes", "vision": 1, "ctx": "big", "size_bytes": True,
             "thinking": "sometimes", "label": "L" * 200, "file": "f.gguf", "extra": "dropped"},
            "junk",
        ]
        self.use({MODELS_ARGV: (0, json.dumps({"active": "gone", "models": rows}), "")})
        d = self.ask('{"verb": "llama.models"}')["data"]
        self.assertIsNone(d["active"])
        self.assertEqual(len(d["models"]), 1)
        m = d["models"][0]
        self.assertEqual((m["usable"], m["vision"], m["ctx"], m["size_bytes"], m["thinking"]),
                         (False, False, None, None, "toggle"))
        self.assertEqual(len(m["label"]), 60)
        self.assertNotIn("extra", m)

    def test_models_failures(self) -> None:
        self.use({MODELS_ARGV: (1, "", "Failed to connect to bus: No medium found\n")})
        r = self.ask('{"verb": "llama.models"}')
        self.assertEqual(r["error"], "failed")
        self.assertIn("No medium found", r["message"])
        self.use({MODELS_ARGV: (0, "not json", "")})
        self.assertEqual(self.ask('{"verb": "llama.models"}')["error"], "failed")

    def test_preset_dir_setting(self) -> None:
        argv = MODELS_ARGV[:-1] + ("/srv/llama/presets",)
        self.use({argv: (0, scan_json(None), "")})
        out, _ = helper.respond(b'{"verb": "llama.models"}', dict(ENV, LLAMA_PRESET_DIR="/srv/llama/presets"))
        self.assertTrue(out["ok"], out)
        out, _ = helper.respond(b'{"verb": "llama.models"}', dict(ENV, LLAMA_PRESET_DIR="/srv/../etc"))
        self.assertEqual(out["error"], "failed")

    def test_select(self) -> None:
        fake = self.use({MODELS_ARGV: (0, scan_json(), ""), select_argv("qwen-b"): (0, "", "")})
        r = self.ask('{"verb": "llama.select", "arg": "qwen-b"}')
        self.assertTrue(r["ok"], r)
        self.assertEqual((r["data"]["active"], r["data"]["previous"]), ("qwen-b", "qwen-a"))
        self.assertEqual(r["data"]["model"]["ctx"], 65536)
        # the listing first, then the link; the unit is never touched
        self.assertEqual([c[0][9] for c in fake.calls], ["/usr/bin/python3", "/usr/bin/ln"])

    def test_select_active_is_a_no_op(self) -> None:
        fake = self.use({MODELS_ARGV: (0, scan_json(), "")})
        r = self.ask('{"verb": "llama.select", "arg": "qwen-a"}')
        self.assertTrue(r["ok"], r)
        self.assertEqual(len(fake.calls), 1)

    def test_select_refused(self) -> None:
        fake = self.use({MODELS_ARGV: (0, scan_json(), "")})
        r = self.ask('{"verb": "llama.select", "arg": "nope"}')
        self.assertEqual(r["error"], "unknown_model")
        r = self.ask('{"verb": "llama.select", "arg": "small"}')
        self.assertEqual(r["error"], "model_not_usable")
        self.assertIn("context_below_64k", r["message"])
        self.assertEqual(len(fake.calls), 2)  # two listings, no link

    def test_select_bad_names_run_nothing(self) -> None:
        fake = self.use({})
        for arg in ("", "A", "../x", "a/b", "a b", "-x", "x" * 41, "a;id", "active.env/.."):
            with self.subTest(arg=arg):
                r = self.ask(json.dumps({"verb": "llama.select", "arg": arg}))
                self.assertEqual(r["error"], "bad_request")
        for raw in ('{"verb": "llama.select"}', '{"verb": "llama.select", "arg": 1}',
                    '{"verb": "llama.models", "arg": "x"}'):
            self.assertEqual(self.ask(raw)["error"], "bad_request")
        self.assertEqual(fake.calls, [])

    def test_select_link_failure(self) -> None:
        self.use({MODELS_ARGV: (0, scan_json(), ""),
                  select_argv("qwen-b"): (1, "", "/usr/bin/ln: failed to create symbolic link\n")})
        r = self.ask('{"verb": "llama.select", "arg": "qwen-b"}')
        self.assertEqual(r["error"], "failed")

    def test_env_file_parsing(self) -> None:
        env = helper.parse_env_file(
            "# comment\n; other\n\nLLAMA_ARG_MODEL=/m/a.gguf\n LLAMA_ARG_CTX_SIZE = 98304 \n"
            'DELVE_LABEL="Qwen  Q6"\nDELVE_NOTE=\'after the 3060\'\nLLAMA_EXTRA_ARGS=\n'
            "bad line\n1X=2\nLLAMA_ARG_TENSOR_SPLIT=38,26\n"
        )
        self.assertEqual(env, {
            "LLAMA_ARG_MODEL": "/m/a.gguf", "LLAMA_ARG_CTX_SIZE": "98304",
            "DELVE_LABEL": "Qwen  Q6", "DELVE_NOTE": "after the 3060", "LLAMA_EXTRA_ARGS": "",
            "LLAMA_ARG_TENSOR_SPLIT": "38,26",
        })

    def test_preset_rows(self) -> None:
        sizes = {"/m/a.gguf": 14_000_000_000, "/m/mmproj.gguf": 900_000_000}
        base = {"LLAMA_ARG_MODEL": "/m/a.gguf", "LLAMA_ARG_CTX_SIZE": "98304"}
        cases = [
            (base, True, None, False),
            (dict(base, LLAMA_ARG_MMPROJ="/m/mmproj.gguf"), True, None, True),
            (dict(base, LLAMA_ARG_MMPROJ="/m/gone.gguf"), False, "mmproj_missing", False),
            (dict(base, LLAMA_ARG_CTX_SIZE="65536"), True, None, False),
            (dict(base, LLAMA_ARG_CTX_SIZE="65535"), False, "context_below_64k", False),
            (dict(base, LLAMA_ARG_CTX_SIZE="lots"), False, "no_context", False),
            ({"LLAMA_ARG_MODEL": "/m/a.gguf"}, False, "no_context", False),
            (dict(base, LLAMA_ARG_MODEL="/m/gone.gguf"), False, "model_missing", False),
            (dict(base, LLAMA_ARG_MODEL="a.gguf"), False, "no_model", False),
            ({}, False, "no_model", False),
        ]
        for env, usable, reason, vision in cases:
            with self.subTest(env=env):
                row = helper.preset_row("p", env, sizes.get)
                self.assertEqual((row["usable"], row["reason"], row["vision"]), (usable, reason, vision))
        row = helper.preset_row("p", dict(base, DELVE_THINKING="Always", DELVE_LABEL=" Qwen   Q6 ",
                                          DELVE_NOTE="x" * 200), sizes.get)
        self.assertEqual((row["thinking"], row["label"], len(row["note"])), ("always", "Qwen Q6", 80))
        self.assertEqual((row["file"], row["size_bytes"], row["ctx"]), ("a.gguf", 14_000_000_000, 98304))
        self.assertEqual(helper.preset_row("p", dict(base, DELVE_THINKING="maybe"), sizes.get)["thinking"], "toggle")
        self.assertNotIn("/m/", json.dumps(row))  # the path stays on the host

    def test_scan_directory(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            model = os.path.join(d, "Model-Q4_K_M.gguf")
            with open(model, "wb") as f:
                f.write(b"x" * 10)

            def preset(name: str, ctx: int, path: str = model) -> None:
                with open(os.path.join(d, name), "w", encoding="utf-8") as f:
                    f.write(f"LLAMA_ARG_MODEL={path}\nLLAMA_ARG_CTX_SIZE={ctx}\n")

            preset("b.env", 65536)
            preset("a.env", 98304)
            preset("gone.env", 98304, os.path.join(d, "missing.gguf"))
            preset("Upper.env", 98304)       # not a preset name
            preset("notes.txt", 98304)       # not a preset file
            os.symlink("a.env", os.path.join(d, "alias.env"))  # a link is not a preset
            self.assertIsNone(helper.scan_presets(d)["active"])
            os.symlink("b.env", os.path.join(d, "active.env"))
            out = helper.scan_presets(d)
            self.assertEqual([m["name"] for m in out["models"]], ["a", "b", "gone"])
            self.assertEqual(out["active"], "b")
            self.assertEqual(out["models"][0]["size_bytes"], 10)
            self.assertEqual(out["models"][2]["reason"], "model_missing")
            os.remove(os.path.join(d, "active.env"))
            os.symlink("/etc/passwd", os.path.join(d, "active.env"))
            self.assertIsNone(helper.scan_presets(d)["active"])
            # what the scan prints is what llama.models accepts
            self.assertEqual(helper.parse_presets(json.dumps(out))["models"], out["models"])
        self.assertEqual(helper.scan_presets(os.path.join(d, "nowhere")), {"active": None, "models": []})

    def test_min_ctx_setting(self) -> None:
        # unset or 65536: the scan command is unchanged; above it, the bar is passed on
        fake = self.use({MODELS_ARGV: (0, scan_json(), ""), MODELS_ARGV + ("131072",): (0, scan_json(), "")})
        for value, argv in (("", MODELS_ARGV), ("65536", MODELS_ARGV), ("131072", MODELS_ARGV + ("131072",))):
            with self.subTest(value=value):
                r, _ = helper.respond(b'{"verb": "llama.models"}', dict(ENV, LLAMA_MIN_CTX=value))
                self.assertTrue(r["ok"], r)
                self.assertEqual(tuple(fake.calls[-1][0]), argv)
        for value in ("65535", "0", "128k", "-131072", "131072.0", "99999999", "１３１０７２"):
            with self.subTest(value=value):
                r, _ = helper.respond(b'{"verb": "llama.models"}', dict(ENV, LLAMA_MIN_CTX=value))
                self.assertEqual(r["error"], "failed")
                self.assertIn("LLAMA_MIN_CTX", r["message"])
        self.assertEqual(helper.llama_min_ctx({}), 65536)
        self.assertEqual(helper.llama_min_ctx({"LLAMA_MIN_CTX": " 131072 "}), 131072)

    def test_min_ctx_raises_the_bar(self) -> None:
        sizes = {"/m/a.gguf": 1}
        base = {"LLAMA_ARG_MODEL": "/m/a.gguf"}
        for ctx, bar, usable in ((98304, 65536, True), (98304, 131072, False), (131072, 131072, True),
                                 (163840, 131072, True), (65536, 1, True), (65535, 1, False)):
            with self.subTest(ctx=ctx, bar=bar):
                row = helper.preset_row("p", dict(base, LLAMA_ARG_CTX_SIZE=str(ctx)), sizes.get, bar)
                self.assertEqual((row["usable"], row["reason"]),
                                 (usable, None if usable else "context_below_64k"))

    def test_scan_mode_takes_the_bar(self) -> None:
        import tempfile

        script = os.path.join(ROOT, "bin", "delve-helper")
        with tempfile.TemporaryDirectory() as d:
            model = os.path.join(d, "Model-Q4_K_M.gguf")
            with open(model, "wb") as f:
                f.write(b"x")
            with open(os.path.join(d, "a.env"), "w", encoding="utf-8") as f:
                f.write(f"LLAMA_ARG_MODEL={model}\nLLAMA_ARG_CTX_SIZE=98304\n")

            def scan(*extra: str) -> subprocess.CompletedProcess[str]:
                return subprocess.run([sys.executable, "-I", script, "--presets", d, *extra],
                                      capture_output=True, text=True, timeout=30, check=False,
                                      stdin=subprocess.DEVNULL)

            self.assertTrue(json.loads(scan().stdout)["models"][0]["usable"])
            row = json.loads(scan("131072").stdout)["models"][0]
            self.assertEqual((row["usable"], row["reason"]), (False, "context_below_64k"))
            for bad in ("lots", "1", "99999999"):
                with self.subTest(bad=bad):
                    p = scan(bad)
                    self.assertEqual((p.returncode, p.stdout), (2, ""))

    def test_scan_mode_of_the_script(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            p = subprocess.run(
                [sys.executable, "-I", os.path.join(ROOT, "bin", "delve-helper"), "--presets", d],
                capture_output=True, text=True, timeout=30, check=False, stdin=subprocess.DEVNULL,
            )
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout), {"active": None, "models": []})

    def test_shipped_preset_is_usable(self) -> None:
        with open(os.path.join(ROOT, "llama", "presets", "qwen38-27b-iq4xs.env.example"), encoding="utf-8") as f:
            env = helper.parse_env_file(f.read())
        row = helper.preset_row("qwen38-27b-iq4xs", env, lambda _path: 1)
        self.assertEqual((row["usable"], row["ctx"], row["vision"], row["thinking"]),
                         (True, 98304, True, "toggle"))
        self.assertIn("LLAMA_EXTRA_ARGS", env)
        self.assertTrue(helper.PRESET_RE.fullmatch("qwen38-27b-iq4xs"))
        with open(os.path.join(ROOT, "systemd", "llama-server.service"), encoding="utf-8") as f:
            unit = f.read()
        for needed in ("EnvironmentFile=%h/.config/delve/llama/active.env",
                       "ExecStart=%h/.local/bin/delve-model-server %h/src/llama.cpp/build/bin/llama-server",
                       "Restart=on-failure"):
            self.assertIn(needed, unit)
        # what must not vary with the model is on delve-model-server's command line (D-72)
        with open(os.path.join(ROOT, "bin", "delve-model-server"), encoding="utf-8") as f:
            server = f.read()
        for needed in ("$LLAMA_EXTRA_ARGS --host 127.0.0.1 --port \"$PORT\" -np 1 --jinja --metrics",
                       "PORT=8080", "--port \"$PORT\" --access local"):
            self.assertIn(needed, server)

    def test_shipped_strata_preset_is_usable(self) -> None:
        with open(os.path.join(ROOT, "llama", "presets", "flashnext-strata-128k.env.example"), encoding="utf-8") as f:
            env = helper.parse_env_file(f.read())
        self.assertTrue(helper.PRESET_RE.fullmatch("flashnext-strata-128k"))
        saved = {"schema": "strata.launch/1", "context": 131072, "vision": "off",
                 "model_path": "/home/operator/models/flashnext/IQ3_XXS", "model": "IQ3_XXS"}
        fake = FakeStrata({env["STRATA_PRESET"]: saved},
                          {saved["model_path"]: ("Qwen3.8-Flash-Next-GSQ-RCO-IQ3_XXS-00001-of-00002.gguf", 1)})
        row = helper.preset_row("flashnext-strata-128k", env, lambda _path: None, 131072, fake)
        self.assertEqual((row["usable"], row["engine"], row["ctx"], row["vision"], row["thinking"]),
                         (True, "strata", 131072, False, "toggle"))
        self.assertNotIn("LLAMA_ARG_MODEL", env)


class FakeStrata:
    """StrataFiles from dicts; records which presets were asked for."""

    def __init__(self, presets: dict, models: dict) -> None:
        self.presets, self.models, self.asked = presets, models, []

    def preset(self, name: str) -> dict | None:
        self.asked.append(name)
        return self.presets.get(name)

    def model(self, path: str) -> tuple[str, int] | None:
        return self.models.get(path)


class StrataPresets(unittest.TestCase):
    """A preset that `delve-model-server` serves with `strata launch` (D-72)."""

    SHARD = "Qwen3.8-Flash-Next-GSQ-RCO-IQ3_XXS-00001-of-00002.gguf"
    GOOD = {"schema": "strata.launch/1", "context": 131072, "model_path": "/m/IQ3_XXS",
            "vision": "off", "model": "IQ3_XXS", "port": 8091}

    def fake(self) -> FakeStrata:
        g = self.GOOD
        return FakeStrata(
            {"fn": g, "pics": dict(g, vision="gpu"), "small": dict(g, context=32768),
             "noctx": dict(g, context=None), "strctx": dict(g, context="128k"),
             "boolctx": dict(g, context=True), "gone": dict(g, model_path="/m/gone"),
             "rel": dict(g, model_path="m/IQ3_XXS"), "official": dict(g, model_path=None),
             "nothing": dict(g, model_path=None, model=None)},
            {"/m/IQ3_XXS": (self.SHARD, 75_840_000_000)},
        )

    def test_rows(self) -> None:
        cases = [
            ("fn", True, None, False), ("pics", True, None, True),
            ("small", False, "context_below_64k", False), ("noctx", False, "no_context", False),
            ("strctx", False, "no_context", False), ("boolctx", False, "no_context", False),
            ("gone", False, "model_missing", False), ("rel", False, "model_missing", False),
            ("official", True, None, False), ("nothing", False, "no_model", False),
            ("missing", False, "no_model", False),
        ]
        for preset, usable, reason, vision in cases:
            with self.subTest(preset=preset):
                row = helper.preset_row("p", {"DELVE_ENGINE": "strata", "STRATA_PRESET": preset},
                                        {}.get, strata=self.fake())
                self.assertEqual((row["usable"], row["reason"], row["vision"], row["engine"]),
                                 (usable, reason, vision, "strata"))
        row = helper.preset_row("fn", {"DELVE_ENGINE": " Strata ", "STRATA_PRESET": "fn",
                                       "DELVE_LABEL": "Flash-Next (Strata)", "DELVE_THINKING": "none"},
                                {}.get, strata=self.fake())
        self.assertEqual((row["file"], row["size_bytes"], row["ctx"], row["label"], row["thinking"]),
                         (self.SHARD, 75_840_000_000, 131072, "Flash-Next (Strata)", "none"))
        self.assertEqual(helper.preset_row("o", {"DELVE_ENGINE": "strata", "STRATA_PRESET": "official"},
                                           {}.get, strata=self.fake())["file"], "IQ3_XXS")
        self.assertNotIn("/m/", json.dumps(row))  # the path stays on the host
        # the bar of LLAMA_MIN_CTX holds for Strata too
        row = helper.preset_row("p", {"DELVE_ENGINE": "strata", "STRATA_PRESET": "fn"}, {}.get,
                                262144, self.fake())
        self.assertEqual(row["reason"], "context_below_64k")
        # what the scan prints is what llama.models accepts
        self.assertEqual(helper.parse_presets(json.dumps({"active": None, "models": [row]}))["models"], [row])

    def test_bad_names_read_nothing(self) -> None:
        fake = self.fake()
        for preset in ("", "../fn", "fn/x", "-fn", ".fn", "a b", "x" * 65, "fn\nx"):
            with self.subTest(preset=preset):
                row = helper.preset_row("p", {"DELVE_ENGINE": "strata", "STRATA_PRESET": preset},
                                        {}.get, strata=fake)
                self.assertEqual(row["reason"], "no_model")
        self.assertEqual(fake.asked, [])
        helper.preset_row("p", {"DELVE_ENGINE": "strata", "STRATA_PRESET": "x" * 64}, {}.get, strata=fake)
        self.assertEqual(fake.asked, ["x" * 64])  # 64 characters is still a name

    def test_engines(self) -> None:
        sizes = {"/m/a.gguf": 1}
        base = {"LLAMA_ARG_MODEL": "/m/a.gguf", "LLAMA_ARG_CTX_SIZE": "98304"}
        for engine, usable in (("", True), ("llama", True), ("LLAMA", True), ("docker", False)):
            with self.subTest(engine=engine):
                row = helper.preset_row("p", dict(base, DELVE_ENGINE=engine), sizes.get)
                self.assertEqual((row["usable"], row["engine"]), (usable, "llama"))
        self.assertEqual(helper.preset_row("p", dict(base, DELVE_ENGINE="docker"), sizes.get)["reason"], "no_model")
        rows = [{"name": "a", "engine": "strata"}, {"name": "b", "engine": "docker"}, {"name": "c"}]
        out = helper.parse_presets(json.dumps({"active": "a", "models": rows}))["models"]
        self.assertEqual([m["engine"] for m in out], ["strata", "llama", "llama"])

    def test_files(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as home:
            pdir = os.path.join(home, ".config", "strata", "launch-presets")
            os.makedirs(pdir)
            models = os.path.join(home, "models", "IQ3_XXS")
            os.makedirs(models)
            for name, size in ((self.SHARD.replace("00001", "00002"), 7), (self.SHARD, 5),
                               ("README.md", 100), ("x.gguf.part", 100)):
                with open(os.path.join(models, name), "wb") as f:
                    f.write(b"x" * size)
            single = os.path.join(home, "models", "One-Q4_K_M.gguf")
            with open(single, "wb") as f:
                f.write(b"x" * 3)

            def write(name: str, text: str) -> None:
                with open(os.path.join(pdir, name + ".json"), "w", encoding="utf-8") as f:
                    f.write(text)

            write("fn", json.dumps(dict(self.GOOD, model_path=models)))
            write("schema", json.dumps(dict(self.GOOD, schema="strata.launch/2")))
            write("list", "[1, 2]")
            write("broken", "{")
            write("big", json.dumps(dict(self.GOOD, pad="x" * (64 * 1024))))
            files = helper.StrataFiles(home)
            self.assertEqual(files.preset("fn")["context"], 131072)
            for name in ("schema", "list", "broken", "big", "missing"):
                with self.subTest(name=name):
                    self.assertIsNone(files.preset(name))
            self.assertEqual(files.model(models), (self.SHARD, 12))
            self.assertEqual(files.model(single), ("One-Q4_K_M.gguf", 3))
            os.makedirs(os.path.join(home, "empty"))
            for path in (os.path.join(home, "empty"), os.path.join(home, "nowhere")):
                self.assertIsNone(files.model(path))

            # the scan reads the Strata preset of a `.env` that names one
            presets = os.path.join(home, ".config", "delve", "llama")
            os.makedirs(presets)
            with open(os.path.join(presets, "fn-strata.env"), "w", encoding="utf-8") as f:
                f.write("DELVE_ENGINE=strata\nSTRATA_PRESET=fn\nDELVE_LABEL=Flash-Next (Strata)\n")
            os.symlink("fn-strata.env", os.path.join(presets, "active.env"))
            out = helper.scan_presets(presets, 131072, files)
            self.assertEqual(out["active"], "fn-strata")
            m = out["models"][0]
            self.assertEqual((m["engine"], m["usable"], m["file"], m["size_bytes"], m["label"]),
                             ("strata", True, self.SHARD, 12, "Flash-Next (Strata)"))


class MayaPresets(unittest.TestCase):
    """A preset that `delve-model-server` serves with Project Maya, and the list's order
    (D-73)."""

    SHARDS = ("DeepSeek-V4.1-Flash-1017-Maya-XS-v2-IQ1_S-00001-of-00003.gguf",
              "DeepSeek-V4.1-Flash-1017-Maya-XS-v2-IQ1_S-00002-of-00003.gguf")

    def home(self) -> str:
        import shutil
        import tempfile

        home = tempfile.mkdtemp(prefix="maya-")
        self.addCleanup(shutil.rmtree, home, True)
        self.maya = os.path.join(home, "src", "project-maya")
        self.models = os.path.join(home, "models", "Maya-XS")
        os.makedirs(self.maya)
        os.makedirs(os.path.join(self.models, "maya-ds4"))  # the pack: a folder, not a model
        for name, size in zip(self.SHARDS, (5, 7), strict=True):
            with open(os.path.join(self.models, name), "wb") as f:
                f.write(b"x" * size)
        return home

    def config(self, name: str, **change: object) -> None:
        data: dict[str, object] = {
            "exe": os.path.join(self.maya, "build", "maya-ds4"),
            "args": ["--pack", os.path.join(self.models, "maya-ds4"), "--max-context", "131072",
                     "--tp", "1"],
            "port": 8092,
            "installer": {"family": "deepseek", "model_dir": self.models},
        }
        data.update(change)
        with open(os.path.join(self.maya, name), "w", encoding="utf-8") as f:
            json.dump(data, f)

    def row(self, config: str, min_ctx: int = helper.MIN_CTX, **env: str) -> dict:
        base = {"DELVE_ENGINE": "maya", "MAYA_DIR": self.maya, "MAYA_CONFIG": config}
        return helper.preset_row("ds", dict(base, **env), {}.get, min_ctx, helper.StrataFiles(self.home_dir))

    def test_rows(self) -> None:
        self.home_dir = self.home()
        self.config("maya-ds4.json")
        row = self.row("maya-ds4.json", 131072, DELVE_LABEL="DeepSeek v4.1 Flash", MAYA_VISION="on")
        self.assertEqual((row["usable"], row["engine"], row["file"], row["size_bytes"], row["ctx"],
                          row["vision"], row["label"], row["thinking"]),
                         (True, "maya", self.SHARDS[0], 12, 131072, True, "DeepSeek v4.1 Flash", "toggle"))
        self.assertFalse(self.row("maya-ds4.json")["vision"])  # the config does not say
        self.config("small.json", args=["--max-context", "65536"])
        self.assertEqual(self.row("small.json")["reason"], None)
        self.assertEqual(self.row("small.json", 131072)["reason"], "context_below_64k")
        self.config("noctx.json", args=["--tp", "1", "--max-context"])
        self.assertEqual(self.row("noctx.json")["reason"], "no_context")
        self.config("gone.json", installer={"model_dir": os.path.join(self.home_dir, "nowhere")})
        self.assertEqual(self.row("gone.json")["reason"], "model_missing")
        self.config("bare.json", installer=None)
        self.assertEqual(self.row("bare.json")["reason"], "model_missing")
        self.config("noargs.json", args="--max-context 131072")
        with open(os.path.join(self.maya, "broken.json"), "w", encoding="utf-8") as f:
            f.write("{")
        for config in ("noargs.json", "broken.json", "missing.json", "", "../x.json", "a b.json",
                       "maya-ds4.yaml", "-x.json", "x" * 65 + ".json"):
            with self.subTest(config=config):
                row = self.row(config)
                self.assertEqual((row["usable"], row["reason"], row["engine"]), (False, "no_model", "maya"))
        for directory in ("", "src/project-maya", self.maya + "/../project-maya", "/a b"):
            with self.subTest(directory=directory):
                self.assertEqual(self.row("maya-ds4.json", MAYA_DIR=directory)["reason"], "no_model")
        out = helper.parse_presets(json.dumps({"active": None, "models": [{"name": "a", "engine": "maya"}]}))
        self.assertEqual(out["models"][0]["engine"], "maya")

    def test_shipped_maya_preset(self) -> None:
        with open(os.path.join(ROOT, "llama", "presets", "deepseek-maya-128k.env.example"), encoding="utf-8") as f:
            env = helper.parse_env_file(f.read())
        self.assertTrue(helper.PRESET_RE.fullmatch("deepseek-maya-128k"))
        self.assertEqual((env["DELVE_ENGINE"], env["MAYA_CONFIG"], env["MAYA_VISION"]),
                         ("maya", "maya-ds4.json", "on"))
        self.assertTrue(helper.MAYA_CONFIG_RE.fullmatch(env["MAYA_CONFIG"]))
        self.assertEqual(helper.preset_order(env), 90)
        self.assertNotIn("LLAMA_ARG_MODEL", env)
        with open(os.path.join(ROOT, "bin", "delve-model-server"), encoding="utf-8") as f:
            self.assertIn('exec ./maya.sh --config "$dir/$config" --port "$PORT" --host 127.0.0.1', f.read())

    def test_order(self) -> None:
        for raw, want in (("3", 3), (" 07 ", 7), ("0", 0), ("9999", 9999), ("", None), ("10000", None),
                          ("-1", None), ("1.5", None), ("x", None), ("٣", None)):
            with self.subTest(raw=raw):
                self.assertEqual(helper.preset_order({"DELVE_ORDER": raw}), want)
        self.assertIsNone(helper.preset_order({}))
        self.home_dir = self.home()
        self.config("maya-ds4.json")
        presets = os.path.join(self.home_dir, "presets")
        os.makedirs(presets)
        gguf = os.path.join(self.models, self.SHARDS[0])
        llama = f"LLAMA_ARG_MODEL={gguf}\nLLAMA_ARG_CTX_SIZE=131072\n"
        for name, text in (("a", llama), ("b", llama + "DELVE_ORDER=20\n"), ("c", llama + "DELVE_ORDER=x\n"),
                           ("d", llama + "DELVE_ORDER=1\n"), ("e", llama + "DELVE_ORDER=20\n"),
                           ("ds", f"DELVE_ENGINE=maya\nMAYA_DIR={self.maya}\nMAYA_CONFIG=maya-ds4.json\n"
                                  "DELVE_ORDER=9\n")):
            with open(os.path.join(presets, name + ".env"), "w", encoding="utf-8") as f:
                f.write(text)
        os.symlink("ds.env", os.path.join(presets, "active.env"))
        out = helper.scan_presets(presets, 131072, helper.StrataFiles(self.home_dir))
        self.assertEqual([m["name"] for m in out["models"]], ["d", "ds", "b", "e", "a", "c"])
        self.assertEqual(out["active"], "ds")
        self.assertTrue(all(m["usable"] for m in out["models"]), out["models"])
        self.assertNotIn("order", out["models"][0])  # the place is the list's, not a field


CRON_LIST_ARGV = (
    "/usr/bin/systemd-run", "--user", "-M", "agent@", "--pipe", "--wait", "--quiet",
    "--collect", "--", "/usr/bin/cat", "--", "/home/agent/.hermes/cron/jobs.json",
)


def cron_argv(action: str, job: str, wait: bool = True) -> tuple[str, ...]:
    head = ("/usr/bin/systemd-run", "--user", "-M", "agent@")
    mid = ("--pipe", "--wait", "--quiet", "--collect", "--") if wait else ("--quiet", "--collect", "--")
    return head + mid + ("/home/agent/.local/bin/hermes", "cron", action, job)


class Cron(Base):
    def ask_env(self, raw: str, env: dict[str, str] = INC_ENV) -> dict:
        out, _ = helper.respond(raw.encode(), env)
        return json.loads(json.dumps(out))

    def test_list(self) -> None:
        self.use({CRON_LIST_ARGV: (0, fixture("cron-jobs.json"), "")})
        r = self.ask_env('{"verb": "agent.cron.list"}')
        self.assertTrue(r["ok"], r)
        jobs = {j["name"]: j for j in r["data"]["jobs"]}
        self.assertEqual(set(jobs), {"balaton-water", "arch-updates", "watch:rtx-4070-super",
                                     "agent-mode-sample"})
        w = jobs["watch:rtx-4070-super"]
        self.assertEqual((w["id"], w["state"], w["enabled"], w["no_agent"], w["schedule"]),
                         ("5a1f0c2e9b44", "paused", False, True, "15 8,13,19 * * *"))
        a = jobs["agent-mode-sample"]
        self.assertFalse(a["no_agent"])
        self.assertEqual(len(a["last_error"]), 200)
        self.assertNotIn("SECRET-LOOKING", json.dumps(r))
        self.assertNotIn("prompt", a)

    def test_list_missing_file_and_bad_content(self) -> None:
        self.use({CRON_LIST_ARGV: (1, "", "/usr/bin/cat: /home/agent/.hermes/cron/jobs.json: No such file or directory\n")})
        self.assertEqual(self.ask_env('{"verb": "agent.cron.list"}')["data"], {"jobs": []})
        self.use({CRON_LIST_ARGV: (0, "not json", "")})
        self.assertEqual(self.ask_env('{"verb": "agent.cron.list"}')["error"], "failed")

    def test_list_home_setting(self) -> None:
        argv = CRON_LIST_ARGV[:-1] + ("/srv/agent/.hermes/cron/jobs.json",)
        self.use({argv: (0, '{"jobs": []}', "")})
        r = self.ask_env('{"verb": "agent.cron.list"}', dict(INC_ENV, AGENT_HERMES_HOME="/srv/agent/.hermes"))
        self.assertEqual(r["data"], {"jobs": []})
        r = self.ask_env('{"verb": "agent.cron.list"}', dict(INC_ENV, AGENT_HERMES_HOME="/srv/../etc"))
        self.assertEqual(r["error"], "failed")

    def test_pause_resume_run(self) -> None:
        fake = self.use({
            cron_argv("pause", "5a1f0c2e9b44"): (0, "Paused job: watch:rtx (5a1f0c2e9b44)\n", ""),
            cron_argv("resume", "5a1f0c2e9b44"): (0, "Resumed job\n", ""),
            cron_argv("run", "5a1f0c2e9b44", wait=False): (0, "", "Running as unit: run-u12.service\n"),
        })
        for verb, started in (("pause", False), ("resume", False), ("run", True)):
            with self.subTest(verb=verb):
                r = self.ask_env(json.dumps({"verb": f"agent.cron.{verb}", "arg": "5a1f0c2e9b44"}))
                self.assertTrue(r["ok"], r)
                self.assertEqual(r["data"], {"job_id": "5a1f0c2e9b44", "action": verb, "started": started})
        self.assertEqual(len(fake.calls), 3)

    def test_not_found(self) -> None:
        self.use({cron_argv("pause", "abcdef"): (1, "", "Job not found: abcdef\n")})
        r = self.ask_env('{"verb": "agent.cron.pause", "arg": "abcdef"}')
        self.assertEqual(r["error"], "unit_not_found")

    def test_arg_rules(self) -> None:
        fake = self.use({})
        for raw in ('{"verb": "agent.cron.pause"}',
                    '{"verb": "agent.cron.pause", "arg": "--all"}',
                    '{"verb": "agent.cron.run", "arg": "5A1F0C2E9B44"}',
                    '{"verb": "agent.cron.run", "arg": "abc"}',
                    '{"verb": "agent.cron.run", "arg": ["5a1f0c2e9b44"]}',
                    '{"verb": "agent.cron.run", "arg": "5a1f0c2e9b44", "x": 1}',
                    '{"verb": "agent.cron.list", "arg": "5a1f0c2e9b44"}',
                    '{"verb": "gpu.status", "arg": "5a1f0c2e9b44"}'):
            with self.subTest(raw=raw):
                self.assertEqual(self.ask_env(raw)["error"], "bad_request")
        self.assertEqual(fake.calls, [])


class Process(unittest.TestCase):
    """The script itself over stdin/stdout, as systemd runs it (no verb that executes)."""

    def run_script(self, stdin: bytes) -> tuple[dict, str]:
        p = subprocess.run(
            [sys.executable, "-I", os.path.join(ROOT, "bin", "delve-helper")],
            input=stdin, capture_output=True, timeout=20, env={"PATH": "/usr/bin:/bin"},
        )
        self.assertEqual(p.returncode, 0, p.stderr)
        lines = p.stdout.decode().splitlines()
        self.assertEqual(len(lines), 1)
        return json.loads(lines[0]), p.stderr.decode()

    def test_unknown_verb(self) -> None:
        out, log = self.run_script(b'{"verb": "reboot"}\n')
        self.assertEqual(out["error"], "unknown_verb")
        self.assertIn("result=unknown_verb", log)

    def test_empty(self) -> None:
        out, _ = self.run_script(b"")
        self.assertEqual(out["error"], "bad_request")

    def test_settings_missing(self) -> None:
        out, _ = self.run_script(b'{"verb": "llama.status"}\n')
        self.assertEqual(out["error"], "failed")
        self.assertIn("LLAMA_USER", out["message"])


class Bridge(Base):
    """The user side (D-62): the request rules, the command run as that user, and the
    helper's verbs through a real unix socket - with the `-M` route when it is not there."""

    def setUp(self) -> None:
        super().setUp()
        self._saved = (helper.USER_SOCKET_DIR, helper.BRIDGE_PROGRAMS, helper.BRIDGE_PEERS,
                       helper.SYSTEMCTL, helper.SYSTEMD_RUN)
        self.tmp = tempfile.mkdtemp(prefix="delve-bridge-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        # stands in for systemctl / systemd-run: says what it was given, or plays a sample
        self.tool = os.path.join(self.tmp, "tool")
        with open(self.tool, "w", encoding="utf-8") as f:
            f.write(
                "#!/bin/sh\n"
                'case "$2" in\n'
                f'  show) cat "{FIX}/llama-show-running.txt" ;;\n'
                "  slow) sleep 5 ;;\n"
                "  fail) echo 'Failed to connect to bus' >&2; exit 1 ;;\n"
                '  *) echo "$XDG_RUNTIME_DIR|$DBUS_SESSION_BUS_ADDRESS|$*" ;;\n'
                "esac\n"
            )
        os.chmod(self.tool, 0o755)
        helper.BRIDGE_PROGRAMS = (self.tool,)
        helper.BRIDGE_PEERS = (os.getuid(),)

    def tearDown(self) -> None:
        (helper.USER_SOCKET_DIR, helper.BRIDGE_PROGRAMS, helper.BRIDGE_PEERS,
         helper.SYSTEMCTL, helper.SYSTEMD_RUN) = self._saved
        super().tearDown()

    def request(self, argv: list, timeout: object = 5) -> bytes:
        return json.dumps({"argv": argv, "timeout": timeout}).encode()

    def serve(self, user: str) -> None:
        """A user side for <user> in the temporary directory, as its socket unit would."""
        helper.USER_SOCKET_DIR = os.path.join(self.tmp, "sockets")
        os.makedirs(helper.USER_SOCKET_DIR, exist_ok=True)
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(os.path.join(helper.USER_SOCKET_DIR, user + ".sock"))
        server.listen(8)
        self.addCleanup(server.close)

        def loop() -> None:
            while True:
                try:
                    conn, _ = server.accept()
                except OSError:
                    return
                threading.Thread(target=helper.bridge_serve, args=(conn,), daemon=True).start()

        threading.Thread(target=loop, daemon=True).start()

    def test_request_rules(self) -> None:
        argv, timeout = helper.bridge_request(self.request([self.tool, "--user", "show", "x"], 10))
        self.assertEqual((argv, timeout), ([self.tool, "--user", "show", "x"], 10.0))
        # after `--` the words are the command's own
        helper.bridge_request(self.request([self.tool, "--user", "--pipe", "--", "/usr/bin/ln", "-M"]))
        bad = [
            b"not json",
            b'["argv"]',
            json.dumps({"argv": [self.tool, "--user", "show"]}).encode(),
            json.dumps({"argv": [self.tool, "--user", "show"], "timeout": 5, "env": {}}).encode(),
            self.request([self.tool, "--user"]),
            self.request([self.tool, "show", "x"]),
            self.request(["/usr/bin/sh", "--user", "-c", "id"]),
            self.request([self.tool, "--user", "show", 5]),
            self.request([self.tool, "--user", "show", ""]),
            self.request([self.tool, "--user", "-M", "root@", "show"]),
            self.request([self.tool, "--user", "-Mroot@", "show"]),
            self.request([self.tool, "--user", "--machine=root@", "show"]),
            self.request([self.tool, "--user", "-H", "host", "show"]),
            self.request([self.tool, "--user", "--system", "show"]),
            self.request([self.tool, "--user", "show"] + ["x"] * 62),
            self.request([self.tool, "--user", "show", "x"], 0),
            self.request([self.tool, "--user", "show", "x"], 41),
            self.request([self.tool, "--user", "show", "x"], True),
            self.request([self.tool, "--user", "show", "x"], "5"),
            self.request([self.tool, "--user", "show", "x" * helper.BRIDGE_MAX_REQUEST]),
        ]
        for raw in bad:
            with self.subTest(raw=raw[:60]):
                with self.assertRaises(helper.HelperError) as ctx:
                    helper.bridge_request(raw)
                self.assertEqual(ctx.exception.code, "bad_request")
                self.assertEqual(helper.bridge_answer(raw)["error"], "bad_request")

    def test_answer_runs_in_that_users_manager(self) -> None:
        out = helper.bridge_answer(self.request([self.tool, "--user", "status", "a b"]), uid=1234)
        self.assertEqual(out, {
            "rc": 0, "err": "",
            "out": "/run/user/1234|unix:path=/run/user/1234/bus|--user status a b\n",
        })
        out = helper.bridge_answer(self.request([self.tool, "--user", "fail"]))
        self.assertEqual((out["rc"], out["out"], out["err"]), (1, "", "Failed to connect to bus\n"))
        out = helper.bridge_answer(self.request([self.tool, "--user", "slow"], 1))
        self.assertEqual(out["error"], "timeout")
        helper.BRIDGE_PROGRAMS = (os.path.join(self.tmp, "missing"),)
        out = helper.bridge_answer(self.request([helper.BRIDGE_PROGRAMS[0], "--user", "show"]))
        self.assertEqual(out["error"], "failed")

    def test_verbs_go_through_the_socket(self) -> None:
        helper.SYSTEMCTL = self.tool
        self.serve("operator")
        fake = self.use({})  # the system manager is not asked at all
        r = self.ask('{"verb": "llama.status"}')
        self.assertTrue(r["ok"], r)
        self.assertEqual((r["data"]["active_state"], r["data"]["main_pid"]), ("active", 1858856))
        self.assertEqual(fake.calls, [])

    def test_failure_and_timeout_through_the_socket(self) -> None:
        helper.SYSTEMD_RUN = self.tool
        self.serve("agent")
        self.use({})
        p = helper._as_user("agent", [self.tool, "--user", "fail"], 5)
        self.assertEqual((p.returncode, p.stderr), (1, "Failed to connect to bus\n"))
        with self.assertRaises(helper.HelperError) as ctx:
            helper._as_user("agent", [self.tool, "--user", "slow"], 1)
        self.assertEqual(ctx.exception.code, "timeout")
        with self.assertRaises(helper.HelperError) as ctx:  # refused there, not run
            helper._as_user("agent", [self.tool, "--user", "--system", "show"], 5)
        self.assertEqual(ctx.exception.code, "failed")

    def test_other_callers_are_refused(self) -> None:
        self.serve("agent")
        helper.BRIDGE_PEERS = (os.getuid() + 1,)
        with self.assertRaises(helper.HelperError) as ctx:
            helper._as_user("agent", [self.tool, "--user", "status"], 5)
        self.assertIn("not for this caller", ctx.exception.message)

    def test_without_the_socket_the_system_manager_is_asked(self) -> None:
        # not installed at all, and installed with this user's side missing: both use -M
        helper.BRIDGE_PROGRAMS = self._saved[1]
        for directory in (os.path.join(self.tmp, "absent"), self.tmp):
            helper.USER_SOCKET_DIR = directory
            fake = self.use({show_argv("operator", "llama-server"): (0, fixture("llama-show-running.txt"), "")})
            with contextlib.redirect_stderr(io.StringIO()) as log:
                self.assertTrue(self.ask('{"verb": "llama.status"}')["ok"])
            self.assertEqual(len(fake.calls), 1)
            self.assertEqual("using -M" in log.getvalue(), directory == self.tmp)

    def test_only_user_manager_commands(self) -> None:
        self.use({})
        for argv in (["/usr/bin/cat", "--user", "x"], [self.tool, "show", "x"], [self.tool]):
            with self.assertRaises(helper.HelperError):
                helper._as_user("agent", argv, 5)

    def test_main_needs_its_socket_unit(self) -> None:
        p = subprocess.run(
            [sys.executable, "-I", os.path.join(ROOT, "bin", "delve-helper"), "--user-bridge"],
            capture_output=True, timeout=20, env={"PATH": "/usr/bin:/bin"},
        )
        self.assertEqual((p.returncode, p.stdout), (2, b""))


WATCH_ENV = {
    **ENV,
    "WATCH_UNITS": "delve-backend.service delve-helper.socket gone.service",
    "WATCH_UNITS_OPERATOR": "llama-server.service",
}
FAILED = ("list-units", "--failed", "--output=json", "--no-pager")
SHOW_MANY = ("show", "--timestamp=unix", "-p",
             "Id,LoadState,ActiveState,SubState,Result,ActiveEnterTimestamp,"
             "InactiveEnterTimestamp,NRestarts")
FAILTEST = json.dumps([{"unit": "delve-c1-failtest.service", "load": "loaded", "active": "failed",
                        "sub": "failed", "description": "[systemd-run] /usr/bin/false"}])
SHOW_SYSTEM = (
    "Id=delve-backend.service\nLoadState=loaded\nActiveState=active\nSubState=running\n"
    "Result=success\nActiveEnterTimestamp=@1795819072\nInactiveEnterTimestamp=\nNRestarts=0\n"
    "\n"
    "Id=delve-helper.socket\nLoadState=loaded\nActiveState=active\nSubState=listening\n"
    "Result=success\nActiveEnterTimestamp=@1795504805\nInactiveEnterTimestamp=\n"
)
SHOW_LLAMA = (
    "Id=llama-server.service\nLoadState=loaded\nActiveState=failed\nSubState=failed\n"
    "Result=exit-code\nActiveEnterTimestamp=@1795952960\nInactiveEnterTimestamp=@1795990180\n"
    "NRestarts=3\n"
)


def sysctl(*args: str) -> tuple[str, ...]:
    return ("/usr/bin/systemctl", *args)


def userctl(user: str, *args: str) -> tuple[str, ...]:
    return ("/usr/bin/systemctl", "--user", "-M", f"{user}@", *args)


def journal_argv(*match: str) -> tuple[str, ...]:
    return ("/usr/bin/journalctl", *match, "-o", "json", "--no-pager")


ERRORS_ARGV = journal_argv(
    "-p", "err", "-S", "-24h", "-n", "20000",
    "--output-fields=MESSAGE,PRIORITY,_SYSTEMD_UNIT,_SYSTEMD_USER_UNIT,SYSLOG_IDENTIFIER,"
    "_TRANSPORT,_UID,_COMM,UNIT,USER_UNIT",
)


def entry(sec: int, message: object, priority: str = "3", **fields: str) -> str:
    return json.dumps({"__REALTIME_TIMESTAMP": str(sec * 1_000_000), "PRIORITY": priority,
                       "MESSAGE": message, **fields})


class Machine(Base):
    """units.status, journal.errors, journal.tail (D-63): exact commands, the grouping, and
    which unit's journal may be read."""

    def setUp(self) -> None:
        super().setUp()
        self._saved = (helper.UID_OF, helper.USER_SOCKET_DIR)
        helper.UID_OF = {"operator": 1000, "agent": 1001}.get
        helper.USER_SOCKET_DIR = "/nonexistent/delve-helper-user"  # the -M route: exact argv

    def tearDown(self) -> None:
        helper.UID_OF, helper.USER_SOCKET_DIR = self._saved
        super().tearDown()

    def ask_watch(self, raw: str) -> dict:
        out, _verb = helper.respond(raw.encode(), WATCH_ENV)
        return json.loads(json.dumps(out))

    def test_units_status(self) -> None:
        names = ("delve-backend.service", "delve-helper.socket", "gone.service")
        fake = self.use({
            sysctl(*FAILED): (0, FAILTEST, ""),
            sysctl(*SHOW_MANY, *names): (0, SHOW_SYSTEM, ""),
            userctl("operator", *FAILED): (0, "[]\n", ""),
            userctl("operator", *SHOW_MANY, "llama-server.service"): (0, SHOW_LLAMA, ""),
            userctl("agent", *FAILED): (1, "", "Failed to connect to bus: No such file or directory\n"),
        })
        r = self.ask_watch('{"verb": "units.status"}')
        self.assertTrue(r["ok"], r)
        system, operator, agent = r["data"]["scopes"]
        self.assertEqual(system["failed"], [{"unit": "delve-c1-failtest.service", "sub": "failed",
                                             "description": "[systemd-run] /usr/bin/false"}])
        self.assertEqual([w["unit"] for w in system["watched"]], list(names))
        self.assertEqual(system["watched"][0], {
            "unit": "delve-backend.service", "load": "loaded", "active": "active",
            "sub": "running", "result": "success", "active_since": 1795819072,
            "inactive_since": None, "restarts": 0,
        })
        self.assertEqual((system["watched"][1]["sub"], system["watched"][1]["restarts"]), ("listening", None))
        self.assertEqual((system["watched"][2]["load"], system["watched"][2]["active"]), ("unknown", None))
        self.assertEqual((operator["error"], operator["failed"]), (None, []))
        self.assertEqual((operator["watched"][0]["active"], operator["watched"][0]["restarts"]), ("failed", 3))
        # the agent's manager does not answer: said for that scope, the rest still stands
        self.assertEqual((agent["scope"], agent["failed"], agent["watched"]), ("agent", [], []))
        self.assertIn("Failed to connect to bus", agent["error"])
        self.assertEqual({t for _, t in fake.calls}, {helper.LIST_TIMEOUT_S})

    def test_units_status_without_a_watch_list(self) -> None:
        fake = self.use({
            sysctl(*FAILED): (0, "", ""),
            userctl("operator", *FAILED): (0, "[]", ""),
            userctl("agent", *FAILED): (0, "[]", ""),
        })
        r = self.ask('{"verb": "units.status"}')
        self.assertEqual([(s["failed"], s["watched"], s["error"]) for s in r["data"]["scopes"]],
                         [([], [], None)] * 3)
        self.assertEqual(len(fake.calls), 3)

    def test_watch_list_rules(self) -> None:
        self.use({})
        for value in ("delve-backend", "a.service;b.service", "x.service " * 25, "../x.service"):
            with self.subTest(value=value[:30]):
                out, _ = helper.respond(b'{"verb": "units.status"}', {**ENV, "WATCH_UNITS": value})
                self.assertEqual(out["error"], "failed")
                self.assertIn("WATCH_UNITS", out["message"])

    def test_journal_errors(self) -> None:
        lines = [
            entry(100, "gkr-pam: couldn't unlock the login keyring.", _UID="0",
                  _SYSTEMD_UNIT="run-p412696-i12994308.service", SYSLOG_IDENTIFIER="systemd-stdio-bridge"),
            entry(160, "gkr-pam: couldn't unlock the login keyring.", _UID="0",
                  _SYSTEMD_UNIT="run-p3059225-i11450239.service", SYSLOG_IDENTIFIER="systemd-stdio-bridge"),
            entry(150, "src/profile.c:ext_io_disconnected() Unable to get io data", _UID="0",
                  _SYSTEMD_UNIT="bluetooth.service", SYSLOG_IDENTIFIER="bluetoothd"),
            entry(140, "older line", _UID="0", _SYSTEMD_UNIT="bluetooth.service"),
            entry(130, "agent : command not allowed ; COMMAND=/usr/bin/docker ps", _UID="1001",
                  _SYSTEMD_UNIT="user@1001.service", _SYSTEMD_USER_UNIT="hermes-gateway.service"),
            entry(120, "Failed to start foo.service - Foo.", _UID="0", UNIT="foo.service",
                  _SYSTEMD_UNIT="init.scope", SYSLOG_IDENTIFIER="systemd"),
            entry(110, [104, 105, 255], "2", _TRANSPORT="kernel", SYSLOG_IDENTIFIER="kernel"),
            entry(105, "x", _UID="1234", _SYSTEMD_USER_UNIT="app.service"),
            entry(104, "key " + "A1b2" * 12 + " refused " + "y " * 200, _UID="0", _SYSTEMD_UNIT="api.service"),
            "not json",
        ]
        fake = self.use({ERRORS_ARGV: (0, "\n".join(lines) + "\n", "")})
        d = self.ask('{"verb": "journal.errors"}')["data"]
        self.assertEqual((d["hours"], d["entries"], d["truncated"], d["sources"]), (24, 9, False, 7))
        by = {(g["scope"], g["source"]): g for g in d["groups"]}
        # every transient unit is its own unit: grouped by the program instead
        self.assertEqual(by["system", "systemd-stdio-bridge"]["count"], 2)
        self.assertEqual(by["system", "systemd-stdio-bridge"]["last_at"], 160)
        self.assertEqual(by["system", "bluetooth.service"]["count"], 2)
        self.assertTrue(by["system", "bluetooth.service"]["last_message"].startswith("src/profile.c"))
        self.assertEqual(by["agent", "hermes-gateway.service"]["count"], 1)
        self.assertEqual(by["system", "foo.service"]["last_message"], "Failed to start foo.service - Foo.")
        self.assertEqual((by["system", "kernel"]["priority"], by["system", "kernel"]["last_message"]),
                         (2, "hi�"))
        self.assertIn(("uid 1234", "app.service"), by)
        masked = by["system", "api.service"]["last_message"]
        self.assertTrue(masked.startswith("key […] refused y y"), masked)
        self.assertEqual(len(masked), helper.MESSAGE_MAX)
        self.assertEqual([g["source"] for g in d["groups"]][:2], ["systemd-stdio-bridge", "bluetooth.service"])
        self.assertEqual(fake.calls[0][1], helper.JOURNAL_TIMEOUT_S)

    def test_journal_errors_none_and_failure(self) -> None:
        self.use({ERRORS_ARGV: (0, "", "")})
        d = self.ask('{"verb": "journal.errors"}')["data"]
        self.assertEqual((d["entries"], d["groups"]), (0, []))
        self.use({ERRORS_ARGV: (1, "", "No journal files were opened due to insufficient permissions.\n")})
        r = self.ask('{"verb": "journal.errors"}')
        self.assertEqual(r["error"], "failed")
        self.assertIn("insufficient permissions", r["message"])

    def test_journal_tail_of_a_watched_unit(self) -> None:
        tail = journal_argv("-u", "delve-backend.service", "-n", "50", "--output-fields=MESSAGE,PRIORITY")
        fake = self.use({tail: (0, entry(10, '{"msg": "startup"}', "6") + "\n" + entry(11, "x " * 400, "4") + "\n", "")})
        r = self.ask_watch('{"verb": "journal.tail", "arg": "system:delve-backend.service"}')
        self.assertTrue(r["ok"], r)
        self.assertEqual((r["data"]["scope"], r["data"]["unit"]), ("system", "delve-backend.service"))
        self.assertEqual(r["data"]["lines"][0], {"at": 10, "priority": 6, "message": '{"msg": "startup"}'})
        self.assertEqual(len(r["data"]["lines"][1]["message"]), helper.TAIL_MESSAGE_MAX)
        self.assertEqual(len(fake.calls), 1)  # watched: the failed list is not even asked

    def test_journal_tail_of_a_users_unit(self) -> None:
        tail = journal_argv("_SYSTEMD_USER_UNIT=llama-server.service", "_UID=1000", "-n", "50",
                            "--output-fields=MESSAGE,PRIORITY")
        self.use({tail: (0, entry(5, "model loaded", "6") + "\n", "")})
        r = self.ask_watch('{"verb": "journal.tail", "arg": "operator:llama-server.service"}')
        self.assertEqual(r["data"]["lines"], [{"at": 5, "priority": 6, "message": "model loaded"}])

    def test_journal_tail_only_watched_or_failed(self) -> None:
        tail = journal_argv("-u", "delve-c1-failtest.service", "-n", "50", "--output-fields=MESSAGE,PRIORITY")
        fake = self.use({sysctl(*FAILED): (0, FAILTEST, ""), tail: (0, "", "")})
        r = self.ask_watch('{"verb": "journal.tail", "arg": "system:delve-c1-failtest.service"}')
        self.assertEqual(r["data"]["lines"], [])
        r = self.ask_watch('{"verb": "journal.tail", "arg": "system:sshd.service"}')
        self.assertEqual(r["error"], "unit_not_found")
        self.assertEqual([c[0][1] for c in fake.calls], ["list-units", "-u", "list-units"])
        # a unit watched in one scope is not readable in another
        self.use({userctl("agent", *FAILED): (0, "[]", "")})
        r = self.ask_watch('{"verb": "journal.tail", "arg": "agent:llama-server.service"}')
        self.assertEqual(r["error"], "unit_not_found")

    def test_journal_tail_argument_rules(self) -> None:
        fake = self.use({})
        for raw in ('{"verb": "journal.tail"}',
                    '{"verb": "journal.tail", "arg": "delve-backend.service"}',
                    '{"verb": "journal.tail", "arg": "root:delve-backend.service"}',
                    '{"verb": "journal.tail", "arg": "system:a b"}',
                    '{"verb": "journal.tail", "arg": "system:-u"}' + " " * 0,
                    '{"verb": "journal.tail", "arg": "system:x/../y"}',
                    '{"verb": "journal.tail", "arg": "system:_UID=0 x"}',
                    '{"verb": "units.status", "arg": "system:x.service"}',
                    '{"verb": "disk.status", "arg": "x"}'):
            with self.subTest(raw=raw):
                r = self.ask_watch(raw)
                self.assertIn(r["error"], ("bad_request", "unit_not_found"), r)
        self.assertEqual([c[0][1] for c in fake.calls], [])


class Disks(Base):
    """disk.status on a made-up /proc and /sys shaped like the host's (C1 fixture)."""

    def setUp(self) -> None:
        super().setUp()
        self._saved = (helper.PROC, helper.SYS, helper.SMART_FILE, helper.STATVFS)
        self.tmp = tempfile.mkdtemp(prefix="delve-disks-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        helper.PROC = os.path.join(self.tmp, "proc")
        helper.SYS = os.path.join(self.tmp, "sys")
        helper.SMART_FILE = os.path.join(self.tmp, "smart.json")
        self.put("proc/self/mounts", "\n".join([
            "proc /proc proc rw 0 0",
            "/dev/nvme2n1p2 / btrfs rw,subvol=/@ 0 0",
            "/dev/nvme2n1p2 /home btrfs rw,subvol=/@home 0 0",
            "/dev/nvme2n1p2 /var/tmp btrfs rw 0 0",
            "/dev/nvme2n1p2 /root btrfs ro 0 0",
            "/dev/nvme2n1p1 /boot vfat rw 0 0",
            "/dev/zram1 /mnt/zram1 ext2 rw 0 0",
            "/dev/sdb5 /mnt/Játék\\040lemez ntfs3 rw 0 0",
            "tmpfs /run tmpfs rw 0 0",
        ]) + "\n")
        uuid = "a743a5cb-5515-46a6-b698-6c457617fed2"
        fs = f"sys/fs/btrfs/{uuid}"
        self.put(f"{fs}/label", "\n")
        self.put(f"{fs}/devices/nvme2n1p2/size", "1951425928\n")
        for kind, used, total, disk in (("data", 925107171328, 986227343360, 986227343360),
                                        ("metadata", 3967729664, 5368709120, 10737418240),
                                        ("system", 131072, 8388608, 16777216)):
            self.put(f"{fs}/allocation/{kind}/bytes_used", f"{used}\n")
            self.put(f"{fs}/allocation/{kind}/total_bytes", f"{total}\n")
            self.put(f"{fs}/allocation/{kind}/disk_total", f"{disk}\n")
        self.put(f"{fs}/devinfo/1/error_stats",
                 "write_errs 0\nread_errs 2\nflush_errs 0\ncorruption_errs 1\ngeneration_errs 0\n")
        self.put("sys/fs/btrfs/features/x", "1\n")
        # two NVMe disks (one the kernel gave up on), a SATA disk, things that are not disks
        for ctrl, ns, sectors, state, temp in (("nvme2", "nvme2n1", 1953525168, "live", "44850"),
                                               ("nvme1", "nvme1n1", 0, "dead", None)):
            self.put(f"sys/devices/pci/{ctrl}/model", "KINGSTON SNV3S1000G                     \n")
            self.put(f"sys/devices/pci/{ctrl}/state", state + "\n")
            if temp:
                self.put(f"sys/devices/pci/{ctrl}/hwmon1/temp1_input", temp + "\n")
            self.put(f"sys/devices/pci/{ctrl}/{ns}/size", f"{sectors}\n")
            self.put(f"sys/devices/pci/{ctrl}/{ns}/queue/rotational", "0\n")
            self.put(f"sys/devices/pci/{ctrl}/{ns}/{ns}p1/size", "1\n")
            self.put(f"sys/devices/pci/{ctrl}/{ns}/{ns}p2/size", "1\n")
            os.symlink(os.path.join(helper.SYS, f"devices/pci/{ctrl}"),
                       os.path.join(helper.SYS, f"devices/pci/{ctrl}/{ns}/device"))
            self.link(f"sys/block/{ns}", f"devices/pci/{ctrl}/{ns}")
        self.put("sys/devices/pci/ata1/host0/target/0:0:0:0/model", "ST4000VN006-3CW1\n")
        self.put("sys/devices/pci/ata1/host0/target/0:0:0:0/block/sda/size", "7814037168\n")
        self.put("sys/devices/pci/ata1/host0/target/0:0:0:0/block/sda/queue/rotational", "1\n")
        self.put("sys/devices/pci/ata1/host0/target/0:0:0:0/block/sda/sda1/size", "1\n")
        os.symlink(os.path.join(helper.SYS, "devices/pci/ata1/host0/target/0:0:0:0"),
                   os.path.join(helper.SYS, "devices/pci/ata1/host0/target/0:0:0:0/block/sda/device"))
        self.link("sys/block/sda", "devices/pci/ata1/host0/target/0:0:0:0/block/sda")
        for name in ("zram0", "loop0", "sr0", "md127", "dm-0"):
            self.put(f"sys/block/{name}/size", "8\n")

        def statvfs(path: str) -> os.statvfs_result:
            if path == "/":
                return os.statvfs_result((4096, 4096, 243928241, 16003000, 15447000, 0, 0, 0, 0, 255))
            if path == "/boot":
                return os.statvfs_result((4096, 4096, 268000, 204000, 204000, 0, 0, 0, 0, 255))
            raise PermissionError(13, "Permission denied")

        helper.STATVFS = statvfs

    def tearDown(self) -> None:
        helper.PROC, helper.SYS, helper.SMART_FILE, helper.STATVFS = self._saved
        super().tearDown()

    def put(self, rel: str, text: str) -> None:
        path = os.path.join(self.tmp, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)

    def link(self, rel: str, target: str) -> None:
        path = os.path.join(self.tmp, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        os.symlink(os.path.join(helper.SYS, target), path)

    def test_disk_status(self) -> None:
        self.put("smart.json", json.dumps({"checked_at": 1795990000, "devices": [
            {"name": "nvme2", "type": "nvme", "passed": True, "percent_used": 1, "temp_c": 45,
             "media_errors": 0, "serial_number": "must not pass", "checked_at": 1795990000},
            {"name": "sda", "type": "sat", "passed": True, "reallocated": 1208, "pending": 376,
             "exit_status": 192, "model": {"not": "a string"}},
            {"name": "nvme1", "error": "Smartctl open device: /dev/nvme1 failed: Resource temporarily unavailable"},
            "junk",
        ]}))
        fake = self.use({})
        r = self.ask('{"verb": "disk.status"}')
        self.assertTrue(r["ok"], r)
        d = r["data"]
        self.assertEqual(fake.calls, [])  # files only
        self.assertEqual(d["smart_at"], 1795990000)

        root, boot, other = d["filesystems"]
        self.assertEqual((root["mount"], root["source"], root["fstype"]), ("/", "/dev/nvme2n1p2", "btrfs"))
        self.assertEqual(root["mounts"], ["/", "/home"])  # not what the sandbox mounts
        self.assertEqual((root["size_bytes"], root["avail_bytes"]), (243928241 * 4096, 15447000 * 4096))
        self.assertEqual(root["used_pct"], 93.7)
        self.assertEqual(boot["mount"], "/boot")
        self.assertEqual((other["mount"], other["size_bytes"], other["used_pct"]), ("/mnt/Játék lemez", None, None))

        (bt,) = d["btrfs"]
        self.assertEqual((bt["label"], bt["devices"]), (None, ["nvme2n1p2"]))
        self.assertEqual(bt["data"], {"used_bytes": 925107171328, "total_bytes": 986227343360})
        self.assertEqual(bt["size_bytes"], 1951425928 * 512)
        self.assertEqual(bt["unallocated_bytes"], 1951425928 * 512 - 986227343360 - 10737418240 - 16777216)
        self.assertEqual(bt["errors"], {"write_errs": 0, "read_errs": 2, "flush_errs": 0,
                                        "corruption_errs": 1, "generation_errs": 0})

        disks = {x["name"]: x for x in d["disks"]}
        self.assertEqual(sorted(disks), ["nvme1n1", "nvme2n1", "sda"])
        live, dead, hdd = disks["nvme2n1"], disks["nvme1n1"], disks["sda"]
        self.assertEqual((live["model"], live["transport"], live["rotational"], live["state"]),
                         ("KINGSTON SNV3S1000G", "nvme", False, "live"))
        self.assertEqual((live["temp_c"], live["partitions"], live["mounted"]), (44.9, 2, True))
        self.assertEqual((live["smart"]["percent_used"], live["smart"]["passed"]), (1, True))
        self.assertNotIn("serial_number", live["smart"])
        self.assertEqual((dead["state"], dead["size_bytes"], dead["temp_c"], dead["mounted"]),
                         ("dead", 0, None, False))
        self.assertIn("failed", dead["smart"]["error"])
        self.assertEqual((hdd["transport"], hdd["rotational"], hdd["state"], hdd["size_bytes"]),
                         ("sata", True, None, 7814037168 * 512))
        self.assertEqual((hdd["smart"]["reallocated"], hdd["smart"]["pending"], hdd["smart"]["model"]),
                         (1208, 376, None))

    def test_without_a_smart_summary(self) -> None:
        self.use({})
        d = self.ask('{"verb": "disk.status"}')["data"]
        self.assertIsNone(d["smart_at"])
        self.assertEqual([x["smart"] for x in d["disks"]], [None, None, None])
        self.put("smart.json", "{broken")
        self.assertIsNone(self.ask('{"verb": "disk.status"}')["data"]["smart_at"])


def at(text: str) -> int:
    return int(datetime.strptime(text, "%Y-%m-%dT%H:%M:%S%z").timestamp())


class Pacman(Base):
    """pacman.log (D-65): the transactions after a time, from libalpm's own lines only."""

    def setUp(self) -> None:
        super().setUp()
        self._saved = (helper.PACMAN_LOG, helper.NOW)
        self.dir = tempfile.mkdtemp(prefix="delve-pacman-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        helper.PACMAN_LOG = os.path.join(self.dir, "pacman.log")
        shutil.copy(os.path.join(FIX, "pacman.log"), helper.PACMAN_LOG)
        self.now = at("2026-11-30T10:00:00+0100")
        helper.NOW = lambda: self.now
        self.use({})  # nothing is run

    def tearDown(self) -> None:
        helper.PACMAN_LOG, helper.NOW = self._saved
        super().tearDown()

    def log(self, since: int = 0) -> dict:
        r = self.ask(json.dumps({"verb": "pacman.log", "arg": str(since)}))
        self.assertTrue(r["ok"], r)
        return r["data"]

    def test_transactions(self) -> None:
        d = self.log()
        self.assertEqual((d["since"], d["running"], d["truncated"]), (0, False, False))
        up, rm, failed, cut, open_ = d["transactions"]
        self.assertEqual(
            (up["started_at"], up["ended_at"], up["result"], up["command"]),
            (at("2026-11-20T08:00:31+0100"), at("2026-11-20T08:00:40+0100"), "completed",
             "pacman -Syu"))
        self.assertEqual([up[k] for k in helper.PACMAN_ACTIONS], [1, 3, 0, 0, 0])
        self.assertEqual((up["warnings"], up["pacnew"], up["packages_truncated"]), (2, 1, False))
        self.assertEqual(up["packages"][0], {"action": "upgraded", "name": "linux",
                                             "old": "6.17.8.arch1-1", "new": "6.17.9.arch1-1"})
        self.assertEqual(up["packages"][3], {"action": "installed", "name": "libfoo",
                                             "old": None, "new": "1:2.0-1"})
        self.assertEqual((rm["command"], rm["removed"]), ("pacman -Rns opencode-bin", 1))
        self.assertEqual(rm["packages"], [{"action": "removed", "name": "opencode-bin",
                                           "old": "2.2.7-1", "new": None}])
        self.assertEqual((failed["result"], failed["packages"]), ("failed", []))
        self.assertEqual(failed["command"],
                         "pacman -S --config /etc/pacman.conf -- extra/smartmontools")
        # no `Running` line before it (pamac, or a library user): no command
        self.assertEqual((cut["result"], cut["command"]), ("interrupted", None))
        self.assertEqual((cut["reinstalled"], cut["downgraded"]), (1, 1))
        self.assertEqual(cut["packages"][1], {"action": "downgraded", "name": "libbar",
                                              "old": "2.1-1", "new": "2.0-3"})
        # the last one never said how it ended, and its last line is days old
        self.assertEqual((open_["result"], open_["ended_at"], open_["installed"]),
                         ("unfinished", None, 1))

    def test_nothing_of_a_scriptlet_or_a_hook_leaves(self) -> None:
        text = json.dumps(self.log())
        for word in ("anything it likes", "mkinitcpio", "Building image", "synchronizing", "hook"):
            self.assertNotIn(word, text)

    def test_since(self) -> None:
        first = at("2026-11-20T08:00:31+0100")
        self.assertEqual(len(self.log(first - 1)["transactions"]), 5)
        d = self.log(first)  # after it: the transaction that started then is not told again
        self.assertEqual([t["result"] for t in d["transactions"]],
                         ["completed", "failed", "interrupted", "unfinished"])
        self.assertEqual(self.log(self.now)["transactions"], [])

    def test_a_running_transaction_waits_for_its_end(self) -> None:
        self.now = at("2026-11-25T22:15:30+0100")
        d = self.log()
        self.assertTrue(d["running"])
        self.assertEqual(len(d["transactions"]), 4)
        with open(helper.PACMAN_LOG, "a", encoding="utf-8") as f:
            f.write("[2026-11-25T22:15:40+0100] [ALPM] transaction completed\n")
        d = self.log(d["transactions"][-1]["started_at"])
        self.assertFalse(d["running"])
        self.assertEqual([(t["result"], t["installed"]) for t in d["transactions"]],
                         [("completed", 1)])

    def test_a_start_without_an_end_before_it(self) -> None:
        with open(helper.PACMAN_LOG, "a", encoding="utf-8") as f:
            f.write("[2026-11-26T08:00:00+0100] [ALPM] transaction started\n"
                    "[2026-11-26T08:00:01+0100] [ALPM] transaction completed\n")
        results = [t["result"] for t in self.log()["transactions"]]
        self.assertEqual(results[-2:], ["unfinished", "completed"])

    def test_old_timestamps(self) -> None:
        with open(helper.PACMAN_LOG, "w", encoding="utf-8") as f:
            f.write("[2019-05-01 12:00] [ALPM] transaction started\n"
                    "[2019-05-01 12:00] [ALPM] installed zsh (5.7.1-1)\n"
                    "[2019-05-01 12:01] [ALPM] transaction completed\n")
        (t,) = self.log()["transactions"]
        self.assertEqual((t["ended_at"] - t["started_at"], t["installed"]), (60, 1))

    def test_bounds(self) -> None:
        lines = []
        for n in range(helper.PACMAN_MAX_TRANSACTIONS + 5):
            stamp = datetime.fromtimestamp(1_790_000_000 + n * 60, UTC).strftime("%Y-%m-%dT%H:%M:%S+0000")
            lines.append(f"[{stamp}] [PACMAN] Running 'pacman -Syu {'x' * 400}'")
            lines.append(f"[{stamp}] [ALPM] transaction started")
            lines += [f"[{stamp}] [ALPM] upgraded some-quite-long-package-name-{i:04d} "
                      f"(1:10.20.30.r1234.gabcdef0-1 -> 1:10.20.31.r1250.g0123456-1)"
                      for i in range(helper.PACMAN_MAX_PACKAGES + 20 if n % 40 == 0 else 3)]
            lines.append(f"[{stamp}] [ALPM] transaction completed")
        with open(helper.PACMAN_LOG, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        r = self.ask('{"verb": "pacman.log", "arg": "0"}')
        d = r["data"]
        self.assertTrue(d["truncated"])
        rows = d["transactions"]
        self.assertEqual(len(rows), helper.PACMAN_MAX_TRANSACTIONS)
        self.assertEqual(rows[-1]["started_at"], 1_790_000_000 + (helper.PACMAN_MAX_TRANSACTIONS + 4) * 60)
        big = next(t for t in reversed(rows) if t["upgraded"] > 3)
        self.assertEqual((big["upgraded"], len(big["packages"]), big["packages_truncated"]),
                         (helper.PACMAN_MAX_PACKAGES + 20, helper.PACMAN_MAX_PACKAGES, True))
        self.assertLessEqual(len(rows[-1]["command"]), helper.PACMAN_COMMAND_MAX)
        named = sum(len(t["packages"]) for t in rows)
        self.assertLessEqual(named, helper.PACMAN_MAX_ROWS)
        # the oldest ones give their names up first; the counts stay whole
        self.assertEqual((rows[0]["upgraded"], rows[0]["packages"], rows[0]["packages_truncated"]),
                         (3, [], True))
        self.assertEqual(len(rows[-1]["packages"]), 3)
        # the backend reads one line of at most 512 KiB
        self.assertLess(len(json.dumps(r, separators=(",", ":"))), 400 * 1024)

    def test_only_the_end_of_a_long_file(self) -> None:
        saved, helper.PACMAN_MAX_BYTES = helper.PACMAN_MAX_BYTES, 400
        self.addCleanup(setattr, helper, "PACMAN_MAX_BYTES", saved)
        d = self.log()
        # the cut falls into a line: that line is dropped, what follows is read
        self.assertEqual([t["result"] for t in d["transactions"]][-1], "unfinished")
        self.assertLess(len(d["transactions"]), 5)

    def test_no_log(self) -> None:
        os.unlink(helper.PACMAN_LOG)
        r = self.ask('{"verb": "pacman.log", "arg": "0"}')
        self.assertEqual((r["ok"], r["error"]), (False, "failed"))
        self.assertIn("pacman.log", r["message"])
        self.assertNotIn(self.dir, r["message"])

    def test_argument_rules(self) -> None:
        for raw in ('{"verb": "pacman.log"}',
                    '{"verb": "pacman.log", "arg": ""}',
                    '{"verb": "pacman.log", "arg": "-1"}',
                    '{"verb": "pacman.log", "arg": "01"}',
                    '{"verb": "pacman.log", "arg": "1.5"}',
                    '{"verb": "pacman.log", "arg": "123456789012"}',
                    '{"verb": "pacman.log", "arg": "/var/log/pacman.log"}',
                    '{"verb": "pacman.log", "arg": 5}',
                    '{"verb": "pacman.log", "arg": "5", "file": "/etc/shadow"}'):
            r = self.ask(raw)
            self.assertEqual((r["ok"], r["error"]), (False, "bad_request"), raw)


class SeqRun(FakeRun):
    """FakeRun whose answer for an argv may be a list: one per call, in order."""

    def __call__(self, argv: Sequence[str], timeout: float) -> subprocess.CompletedProcess[str]:
        key = tuple(argv)
        if isinstance(self.answers.get(key), list):
            queue = self.answers[key]
            if not queue:
                raise AssertionError(f"called once too often: {argv}")
            self.calls.append((list(argv), timeout))
            code, out, err = queue.pop(0)
            return subprocess.CompletedProcess(list(argv), code, out, err)
        return super().__call__(argv, timeout)


DRY = ("/usr/bin/paccache", "-d", "-k2", "--nocolor")
CLEAN = ("/usr/bin/systemctl", "start", "delve-paccache.service")
SMART_START = ("/usr/bin/systemctl", "start", "--no-block", "delve-smart.service")
REBOOT = (
    "/usr/bin/systemd-run", "--unit=delve-reboot", "--on-active=10s",
    "--timer-property=AccuracySec=1s", "--description=Delve: reboot asked from the app",
    "--", "/usr/bin/systemctl", "reboot",
)
POWEROFF = (
    "/usr/bin/systemd-run", "--unit=delve-poweroff", "--on-active=10s",
    "--timer-property=AccuracySec=1s", "--description=Delve: power-off asked from the app",
    "--", "/usr/bin/systemctl", "poweroff",
)
RESTART = ("/usr/bin/systemctl", "--user", "-M", "agent@", "restart", "--no-block", "hermes-gateway")
# paccache's summary lines (pacman-contrib 1.10), on stderr after an empty line
DRY_SOME = "\n==> finished dry run: 143 candidates (disk space saved: 2.11 GiB)\n"
DRY_NONE = "==> no candidate packages found for pruning\n"
GIB_2_11 = int(2.11 * (1 << 30))


class Actions(Base):
    """The actions (D-68): exact commands, the dry run's numbers, refusals while pacman runs."""

    def setUp(self) -> None:
        super().setUp()
        self._saved = (helper.USER_SOCKET_DIR, helper.PACMAN_LOCK, helper.SMART_FILE,
                       helper.TRANSIENT_DIR)
        self.tmp = tempfile.mkdtemp(prefix="delve-actions-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        helper.USER_SOCKET_DIR = "/nonexistent/delve-helper-user"  # the -M route: exact argv
        helper.PACMAN_LOCK = os.path.join(self.tmp, "db.lck")
        helper.SMART_FILE = os.path.join(self.tmp, "smart.json")
        helper.TRANSIENT_DIR = os.path.join(self.tmp, "transient")
        os.mkdir(helper.TRANSIENT_DIR)

    def tearDown(self) -> None:
        (helper.USER_SOCKET_DIR, helper.PACMAN_LOCK, helper.SMART_FILE,
         helper.TRANSIENT_DIR) = self._saved
        super().tearDown()

    def timer_waits(self, unit: str) -> None:
        with open(os.path.join(helper.TRANSIENT_DIR, f"{unit}.timer"), "w", encoding="ascii"):
            pass

    def use_seq(self, answers: dict) -> SeqRun:
        fake = SeqRun(answers)
        helper.RUN = fake
        return fake

    def pacman_runs(self) -> None:
        with open(helper.PACMAN_LOCK, "w", encoding="ascii"):
            pass

    def test_hermes_restart(self) -> None:
        fake = self.use({
            RESTART: (0, "", ""),
            show_argv("agent", "hermes-gateway"): (0, fixture("hermes-show-running.txt"), ""),
        })
        r = self.ask('{"verb": "hermes.restart"}')
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["data"]["active_since"], 1792535518)
        self.assertEqual([c[0][4] for c in fake.calls], ["restart", "show"])
        self.assertEqual(fake.calls[0][1], helper.CONTROL_TIMEOUT_S)

    def test_hermes_restart_failure(self) -> None:
        self.use({RESTART: (5, "", "Failed to restart hermes-gateway.service: Unit hermes-gateway.service not found.\n")})
        r = self.ask('{"verb": "hermes.restart"}')
        self.assertEqual((r["error"], r["message"]),
                         ("failed", "Failed to restart hermes-gateway.service: Unit hermes-gateway.service not found."))

    def test_smart_refresh(self) -> None:
        fake = self.use({SMART_START: (0, "", "")})
        self.assertEqual(self.ask('{"verb": "smart.refresh"}')["data"], {"started": True, "smart_at": None})
        with open(helper.SMART_FILE, "w", encoding="utf-8") as f:
            json.dump({"checked_at": 1796000000, "devices": []}, f)
        self.assertEqual(self.ask('{"verb": "smart.refresh"}')["data"]["smart_at"], 1796000000)
        self.assertEqual([c[1] for c in fake.calls], [helper.CONTROL_TIMEOUT_S] * 2)

    def test_smart_refresh_not_installed(self) -> None:
        self.use({SMART_START: (5, "", "Failed to start delve-smart.service: Unit delve-smart.service not found.\n")})
        self.assertEqual(self.ask('{"verb": "smart.refresh"}')["error"], "unit_not_found")

    def test_cache_status(self) -> None:
        for out, err in ((DRY_SOME, ""), ("", DRY_SOME)):  # whichever stream it writes to
            with self.subTest(out=out, err=err):
                fake = self.use({DRY: (0, out, err)})
                r = self.ask('{"verb": "pacman.cache_status"}')
                self.assertTrue(r["ok"], r)
                self.assertEqual(r["data"], {"packages": 143, "bytes": GIB_2_11, "keep": 2, "busy": False})
                self.assertEqual(fake.calls[0][1], helper.PACCACHE_DRY_TIMEOUT_S)
        self.pacman_runs()
        self.use({DRY: (0, "", DRY_NONE)})
        self.assertEqual(self.ask('{"verb": "pacman.cache_status"}')["data"],
                         {"packages": 0, "bytes": 0, "keep": 2, "busy": True})

    def test_cache_status_nothing_even_with_an_exit_code(self) -> None:
        self.use({DRY: (1, "", DRY_NONE)})
        self.assertEqual(self.ask('{"verb": "pacman.cache_status"}')["data"]["packages"], 0)

    def test_paccache_sizes(self) -> None:
        for text, n, size in (("finished dry run: 1 candidates (disk space saved: 512 KiB)", 1, 512 << 10),
                              ("finished: 3 packages removed (disk space saved: 0 B)", 3, 0),
                              ("finished dry run: 9 candidates (disk space saved: 1.5 TiB)", 9, 3 << 39),
                              ("finished dry run: 2 candidates (disk space saved: 20.25 MiB)", 2, int(20.25 * (1 << 20)))):
            with self.subTest(text=text):
                self.assertEqual(helper.parse_paccache(text), {"packages": n, "bytes": size})

    def test_cache_status_errors(self) -> None:
        self.use({DRY: (0, "==> something new\n", "")})
        r = self.ask('{"verb": "pacman.cache_status"}')
        self.assertEqual((r["error"], r["message"]), ("failed", "paccache: unexpected output"))
        self.use({DRY: (1, "", "==> ERROR: cache directory not readable\n")})
        r = self.ask('{"verb": "pacman.cache_status"}')
        self.assertEqual((r["error"], r["message"]), ("failed", "paccache: ==> ERROR: cache directory not readable"))

    def test_cache_clean(self) -> None:
        fake = self.use_seq({DRY: [(0, "", DRY_SOME), (0, "", DRY_NONE)], CLEAN: (0, "", "")})
        r = self.ask('{"verb": "pacman.cache_clean"}')
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["data"], {"removed": 143, "bytes": GIB_2_11, "left": 0})
        self.assertEqual([c[0] for c in fake.calls], [list(DRY), list(CLEAN), list(DRY)])
        self.assertEqual(fake.calls[1][1], helper.PACCACHE_TIMEOUT_S)

    def test_cache_clean_nothing_to_remove(self) -> None:
        fake = self.use({DRY: (0, "", DRY_NONE)})
        self.assertEqual(self.ask('{"verb": "pacman.cache_clean"}')["data"], {"removed": 0, "bytes": 0, "left": 0})
        self.assertEqual(len(fake.calls), 1)  # the unit is not started

    def test_cache_clean_not_installed(self) -> None:
        self.use_seq({DRY: [(0, "", DRY_SOME)],
                      CLEAN: (5, "", "Failed to start delve-paccache.service: Unit delve-paccache.service not found.\n")})
        self.assertEqual(self.ask('{"verb": "pacman.cache_clean"}')["error"], "unit_not_found")

    def test_reboot(self) -> None:
        fake = self.use({REBOOT: (0, "", "Running timer as unit: delve-reboot.timer\nWill run service as unit: delve-reboot.service\n")})
        r = self.ask('{"verb": "host.reboot"}')
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["data"], {"in_s": 10, "already": False})
        self.assertEqual(fake.calls[0][1], helper.CONTROL_TIMEOUT_S)

    def test_reboot_asked_twice(self) -> None:
        self.use({REBOOT: (1, "", "Failed to start transient timer unit: Unit delve-reboot.timer was already loaded or has a fragment file.\n")})
        self.assertEqual(self.ask('{"verb": "host.reboot"}')["data"], {"in_s": None, "already": True})

    def test_reboot_failure(self) -> None:
        self.use({REBOOT: (1, "", "Failed to connect to bus: Permission denied\n")})
        r = self.ask('{"verb": "host.reboot"}')
        self.assertEqual((r["error"], r["message"]), ("failed", "Failed to connect to bus: Permission denied"))

    def test_poweroff(self) -> None:
        fake = self.use({POWEROFF: (0, "", "Running timer as unit: delve-poweroff.timer\nWill run service as unit: delve-poweroff.service\n")})
        r = self.ask('{"verb": "host.poweroff"}')
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["data"], {"in_s": 10, "already": False})
        self.assertEqual(fake.calls[0][1], helper.CONTROL_TIMEOUT_S)

    def test_poweroff_asked_twice(self) -> None:
        self.use({POWEROFF: (1, "", "Failed to start transient timer unit: Unit delve-poweroff.timer was already loaded or has a fragment file.\n")})
        self.assertEqual(self.ask('{"verb": "host.poweroff"}')["data"], {"in_s": None, "already": True})

    def test_poweroff_failure(self) -> None:
        self.use({POWEROFF: (1, "", "Failed to connect to bus: Permission denied\n")})
        r = self.ask('{"verb": "host.poweroff"}')
        self.assertEqual((r["error"], r["message"]), ("failed", "Failed to connect to bus: Permission denied"))

    def test_reboot_and_poweroff_refuse_each_other(self) -> None:
        fake = self.use({})
        self.timer_waits("delve-reboot")
        r = self.ask('{"verb": "host.poweroff"}')
        self.assertEqual((r["error"], r["message"]), ("busy", "a reboot is on its way"))
        os.remove(os.path.join(helper.TRANSIENT_DIR, "delve-reboot.timer"))
        self.timer_waits("delve-poweroff")
        r = self.ask('{"verb": "host.reboot"}')
        self.assertEqual((r["error"], r["message"]), ("busy", "a power-off is on its way"))
        self.assertEqual(fake.calls, [])
        # its own waiting timer is not a refusal: systemd-run answers "already"
        self.use({POWEROFF: (1, "", "Unit delve-poweroff.timer was already loaded or has a fragment file.\n")})
        self.assertEqual(self.ask('{"verb": "host.poweroff"}')["data"]["already"], True)

    def test_nothing_while_pacman_runs(self) -> None:
        self.pacman_runs()
        fake = self.use({})
        for verb in ("host.reboot", "host.poweroff", "pacman.cache_clean"):
            with self.subTest(verb=verb):
                r = self.ask(json.dumps({"verb": verb}))
                self.assertEqual((r["ok"], r["error"]), (False, "busy"))
        self.assertEqual(fake.calls, [])

    def test_no_arguments(self) -> None:
        fake = self.use({})
        for verb in ("hermes.restart", "smart.refresh", "pacman.cache_status", "pacman.cache_clean", "host.reboot", "host.poweroff"):
            for raw in (json.dumps({"verb": verb, "arg": "now"}), json.dumps({"verb": verb, "force": True})):
                with self.subTest(raw=raw):
                    r = self.ask(raw)
                    self.assertEqual((r["ok"], r["error"]), (False, "bad_request"))
        self.assertEqual(fake.calls, [])


if __name__ == "__main__":
    unittest.main(verbosity=1)
