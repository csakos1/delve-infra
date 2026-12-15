"""bin/delve-model-server offline tests: the llama-server command line of a llama.cpp
preset, for a Strata preset the launch, the refusal next to another engine and the
exit once the engine or the process in front of it is gone (D-72), and for a Project Maya
preset its command line (D-73).

No GPU, no Strata: a fake `strata` starts a front process with a stand-in `strata-host`
(a copy of `sleep` under that name). The Strata cases are skipped while a real strata-host
runs on this machine (it would be "another engine"). Exit 0 = all OK.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import tempfile
import time
import unittest

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
SERVER = os.path.join(ROOT, "bin", "delve-model-server")

FAKE_LLAMA = """#!/bin/sh
echo "pid=$$" > "$OUT"
for a in "$@"; do echo "$a" >> "$OUT"; done
"""

# what `strata launch` leaves behind: a front process (here sh) whose child is the engine
FAKE_STRATA = """#!/bin/sh
echo "$@" > "$FAKE_DIR/strata.argv"
case "$FAKE_MODE" in
fail) exit 3 ;;
nohost) exit 0 ;;
esac
sh -c 'echo $$ > "$FAKE_DIR/front.pid"; "$FAKE_DIR/strata-host" 60 & echo $! > "$FAKE_DIR/host.pid"; wait' \\
    </dev/null >/dev/null 2>&1 &
i=0
while [ ! -s "$FAKE_DIR/host.pid" ] && [ $i -lt 50 ]; do sleep 0.1; i=$((i + 1)); done
exit 0
"""


def real_engine_runs() -> bool:
    p = subprocess.run(["pgrep", "-x", "strata-host"], capture_output=True, text=True, check=False)
    for pid in p.stdout.split():
        try:
            with open(f"/proc/{pid}/stat", encoding="utf-8") as f:
                if f.read().rsplit(") ", 1)[1].split()[0] not in ("Z", "X"):
                    return True
        except (OSError, IndexError):
            continue
    return False


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp(prefix="dms-")
        self.env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": self.dir,
                    "FAKE_DIR": self.dir}

    def tearDown(self) -> None:
        subprocess.run(["pkill", "-f", os.path.join(self.dir, "strata-host")], check=False)
        for name in ("front.pid",):
            path = os.path.join(self.dir, name)
            if os.path.exists(path):
                with open(path, encoding="utf-8") as f:
                    pid = f.read().strip()
                if pid.isdigit():
                    try:
                        os.kill(int(pid), signal.SIGKILL)
                    except ProcessLookupError:
                        pass
        shutil.rmtree(self.dir, ignore_errors=True)

    def script(self, name: str, text: str) -> str:
        path = os.path.join(self.dir, name)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(path, 0o755)
        return path

    def run_server(self, env: dict[str, str], *args: str, timeout: float = 15) -> subprocess.CompletedProcess[str]:
        return subprocess.run([SERVER, *args], env=dict(self.env, **env), capture_output=True,
                              text=True, timeout=timeout, check=False, stdin=subprocess.DEVNULL)


class Llama(Base):
    def test_command_line(self) -> None:
        llama = self.script("llama-server", FAKE_LLAMA)
        out = os.path.join(self.dir, "argv")
        p = subprocess.Popen([SERVER, llama], env=dict(self.env, OUT=out,
                             LLAMA_EXTRA_ARGS="--no-mmproj-offload  --spec-replace * x"),
                             stdin=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        _, err = p.communicate(timeout=15)
        self.assertEqual(p.returncode, 0, err)
        with open(out, encoding="utf-8") as f:
            lines = f.read().splitlines()
        # exec: llama-server takes the script's place (systemd's main PID stays the server)
        self.assertEqual(lines[0], f"pid={p.pid}")
        self.assertEqual(lines[1:], ["--no-mmproj-offload", "--spec-replace", "*", "x", "--host",
                                     "127.0.0.1", "--port", "8080", "-np", "1", "--jinja", "--metrics"])

    def test_engine_names(self) -> None:
        llama = self.script("llama-server", FAKE_LLAMA)
        out = os.path.join(self.dir, "argv")
        for engine in ("", "llama", "LLAMA"):
            with self.subTest(engine=engine):
                p = self.run_server({"OUT": out, "DELVE_ENGINE": engine}, llama)
                self.assertEqual(p.returncode, 0, p.stderr)
                with open(out, encoding="utf-8") as f:
                    self.assertEqual(f.read().splitlines()[1:3], ["--host", "127.0.0.1"])
        p = self.run_server({"DELVE_ENGINE": "docker"}, llama)
        self.assertEqual(p.returncode, 1)
        self.assertIn("is not llama, strata or maya", p.stderr)

    def test_usage(self) -> None:
        for args in ((), ("a", "b")):
            with self.subTest(args=args):
                p = self.run_server({}, *args)
                self.assertEqual(p.returncode, 1)
                self.assertIn("usage", p.stderr)
        p = self.run_server({}, os.path.join(self.dir, "missing"))
        self.assertEqual(p.returncode, 1)
        self.assertIn("not an executable", p.stderr)


def real_maya_runs() -> bool:
    return subprocess.run(["pgrep", "^maya-"], capture_output=True, check=False).returncode == 0


FAKE_MAYA = """#!/bin/sh
{
    echo "pid=$$"
    echo "cwd=$(pwd)"
    echo "display=${DISPLAY-unset}/${WAYLAND_DISPLAY-unset}"
    for a in "$@"; do echo "$a"; done
} > "$OUT"
"""


@unittest.skipIf(real_maya_runs(), "a real Maya engine runs on this machine")
class Maya(Base):
    def setUp(self) -> None:
        super().setUp()
        self.maya = os.path.join(self.dir, "project-maya")
        os.makedirs(self.maya)
        path = os.path.join(self.maya, "maya.sh")
        with open(path, "w", encoding="utf-8") as f:
            f.write(FAKE_MAYA)
        os.chmod(path, 0o755)
        with open(os.path.join(self.maya, "maya-ds4.json"), "w", encoding="utf-8") as f:
            f.write("{}")
        self.out = os.path.join(self.dir, "argv")
        self.env.update(DELVE_ENGINE="maya", MAYA_DIR=self.maya, MAYA_CONFIG="maya-ds4.json",
                        OUT=self.out, DISPLAY=":0", WAYLAND_DISPLAY="wayland-1")

    def test_command_line(self) -> None:
        p = subprocess.Popen([SERVER, "/nonexistent/llama-server"], env=self.env,
                             stdin=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        _, err = p.communicate(timeout=15)
        self.assertEqual(p.returncode, 0, err)
        self.assertIn("starting Maya with maya-ds4.json on 127.0.0.1:8080", err)
        with open(self.out, encoding="utf-8") as f:
            lines = f.read().splitlines()
        # exec, in Maya's folder, without a display (no browser window)
        self.assertEqual(lines[:3], [f"pid={p.pid}", f"cwd={os.path.realpath(self.maya)}",
                                     "display=unset/unset"])
        self.assertEqual(lines[3:], ["--config", os.path.join(self.maya, "maya-ds4.json"),
                                     "--port", "8080", "--host", "127.0.0.1"])

    def test_another_engine_is_refused(self) -> None:
        engine = os.path.join(self.dir, "maya-ds4")
        shutil.copy(shutil.which("sleep") or "/bin/sleep", engine)
        other = subprocess.Popen([engine, "60"])
        try:
            p = self.run_server({}, "/nonexistent/llama-server")
        finally:
            other.kill()
            other.wait()
        self.assertEqual(p.returncode, 1)
        self.assertIn(f"a Maya engine runs already ({other.pid})", p.stderr)
        self.assertFalse(os.path.exists(self.out))

    def test_settings_refused_before_anything_runs(self) -> None:
        for env in ({"MAYA_DIR": ""}, {"MAYA_DIR": "project-maya"},
                    {"MAYA_DIR": os.path.join(self.dir, "missing")}, {"MAYA_CONFIG": ""},
                    {"MAYA_CONFIG": "../maya-ds4.json"}, {"MAYA_CONFIG": "-x.json"},
                    {"MAYA_CONFIG": "a b.json"}, {"MAYA_CONFIG": "a;id.json"},
                    {"MAYA_CONFIG": "maya-ds4.yaml"}, {"MAYA_CONFIG": "missing.json"},
                    {"MAYA_CONFIG": "x" * 65 + ".json"}):
            with self.subTest(env=env):
                p = self.run_server(env, "/nonexistent/llama-server")
                self.assertEqual(p.returncode, 1, p.stderr)
                self.assertFalse(os.path.exists(self.out))


@unittest.skipIf(real_engine_runs(), "a real strata-host runs on this machine")
class Strata(Base):
    def setUp(self) -> None:
        super().setUp()
        shutil.copy(shutil.which("sleep") or "/bin/sleep", os.path.join(self.dir, "strata-host"))
        self.strata = self.script("strata", FAKE_STRATA)
        self.env.update(DELVE_ENGINE="strata", STRATA_PRESET="flashnext-128k", STRATA_BIN=self.strata)

    def pid(self, name: str) -> int:
        with open(os.path.join(self.dir, name), encoding="utf-8") as f:
            return int(f.read().strip())

    def start(self) -> tuple[subprocess.Popen[str], str]:
        err = os.path.join(self.dir, "stderr")
        f = open(err, "w", encoding="utf-8")  # noqa: SIM115 - closed by the child's end
        p = subprocess.Popen([SERVER, "/nonexistent/llama-server"], env=self.env,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=f, text=True)
        f.close()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            with open(err, encoding="utf-8") as g:
                text = g.read()
            if "Strata serves" in text or p.poll() is not None:
                return p, text
            time.sleep(0.1)
        p.kill()
        self.fail("delve-model-server did not report the engine in 10 s")

    def test_launch_and_engine_gone(self) -> None:
        p, text = self.start()
        self.assertIsNone(p.poll(), text)
        with open(os.path.join(self.dir, "strata.argv"), encoding="utf-8") as f:
            self.assertEqual(f.read().split(), ["launch", "--preset", "flashnext-128k", "--no-tui",
                                                "--port", "8080", "--access", "local"])
        host, front = self.pid("host.pid"), self.pid("front.pid")
        self.assertIn(f"strata-host {host}, in front of it {front}", text)
        os.kill(host, signal.SIGTERM)
        self.assertEqual(p.wait(timeout=10), 1)
        with open(os.path.join(self.dir, "stderr"), encoding="utf-8") as f:
            self.assertIn("the Strata engine is gone", f.read())

    def test_front_gone(self) -> None:
        p, text = self.start()
        self.assertIsNone(p.poll(), text)
        os.kill(self.pid("front.pid"), signal.SIGKILL)  # the engine runs on; the port is gone
        self.assertEqual(p.wait(timeout=10), 1)

    def test_another_engine_is_refused(self) -> None:
        other = subprocess.Popen([os.path.join(self.dir, "strata-host"), "60"])
        try:
            p = self.run_server({}, "/nonexistent/llama-server")
        finally:
            other.kill()
            other.wait()
        self.assertEqual(p.returncode, 1)
        self.assertIn(f"runs already (strata-host {other.pid})", p.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.dir, "strata.argv")))

    def test_launch_failures(self) -> None:
        p = self.run_server({"FAKE_MODE": "fail"}, "/nonexistent/llama-server")
        self.assertEqual(p.returncode, 1)
        self.assertIn("strata launch failed (exit 3)", p.stderr)
        p = self.run_server({"FAKE_MODE": "nohost"}, "/nonexistent/llama-server")
        self.assertEqual(p.returncode, 1)
        self.assertIn("no strata-host of this unit runs", p.stderr)

    def test_settings_refused_before_anything_runs(self) -> None:
        for env in ({"STRATA_PRESET": ""}, {"STRATA_PRESET": "../x"}, {"STRATA_PRESET": "-x"},
                    {"STRATA_PRESET": "a b"}, {"STRATA_PRESET": "a;id"}, {"STRATA_PRESET": "x" * 65},
                    {"STRATA_BIN": os.path.join(self.dir, "missing")}):
            with self.subTest(env=env):
                p = self.run_server(env, "/nonexistent/llama-server")
                self.assertEqual(p.returncode, 1, p.stderr)
                self.assertFalse(os.path.exists(os.path.join(self.dir, "strata.argv")))
        # the default CLI is ~/.local/bin/strata
        env = dict(self.env)
        del env["STRATA_BIN"]
        p = subprocess.run([SERVER, "x"], env=env, capture_output=True, text=True, timeout=15, check=False)
        self.assertIn(f"{self.dir}/.local/bin/strata is not an executable", p.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=1)
