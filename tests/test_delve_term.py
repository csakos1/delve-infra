"""bin/delve-term and shell/delve-term.zsh offline tests: what the reporter sends, that it
never fails loudly, the hook's rules for what is not reported, and - with a real
interactive zsh on a pty and a backend that only records - the reports of running
commands, their progress and their end.

No backend needed. The zsh parts are skipped where there is no zsh. Exit 0 = all OK.
"""

from __future__ import annotations

import http.server
import importlib.machinery
import importlib.util
import json
import os
import pty
import select
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from typing import Any

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
BIN = os.path.join(ROOT, "bin", "delve-term")
HOOK = os.path.join(ROOT, "shell", "delve-term.zsh")
_loader = importlib.machinery.SourceFileLoader("delve_term", BIN)
_spec = importlib.util.spec_from_loader("delve_term", _loader)
assert _spec is not None
term = importlib.util.module_from_spec(_spec)
_loader.exec_module(term)

TOKEN = "dlv_" + "a" * 43
ZSH = shutil.which("zsh")


class Backend:
    """Records what is posted to /api/v1/desk/jobs; answers `status`."""

    def __init__(self, status: int = 200, *, start: bool = True) -> None:
        self.posts: list[dict[str, Any]] = []
        self.headers: list[dict[str, str]] = []
        backend = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if self.path == "/api/v1/desk/jobs":
                    backend.posts.append(json.loads(body))
                    backend.headers.append(dict(self.headers.items()))
                self.send_response(status)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *args: Any) -> None:
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        if start:
            self.start()

    def start(self) -> None:
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def of(self, event: str) -> list[dict[str, Any]]:
        return [p for p in self.posts if p["event"] == event]


def home_with(url: str, token: str = TOKEN) -> str:
    home = tempfile.mkdtemp(prefix="delve-term-")
    os.makedirs(os.path.join(home, ".config", "delve"))
    path = os.path.join(home, ".config", "delve", "desk.env")
    with open(path, "w", encoding="utf-8") as f:
        f.write(f"# the agent's\nDELVE_DESK_TOKEN={token}\nDELVE_DESK_URL='{url}'\n")
    os.chmod(path, 0o600)
    return home


class Reporter(unittest.TestCase):
    def test_settings(self) -> None:
        self.assertEqual(
            term.settings({"DELVE_DESK_TOKEN": TOKEN}), ("http://127.0.0.1:8700", TOKEN)
        )
        self.assertEqual(
            term.settings({"DELVE_DESK_TOKEN": TOKEN, "DELVE_DESK_URL": "http://localhost:9/"}),
            ("http://localhost:9", TOKEN),
        )
        for env in (
            {},
            {"DELVE_DESK_TOKEN": "nope"},
            {"DELVE_DESK_TOKEN": TOKEN, "DELVE_DESK_URL": "https://127.0.0.1:8700"},
            {"DELVE_DESK_TOKEN": TOKEN, "DELVE_DESK_URL": "http://192.168.1.5:8700"},
            {"DELVE_DESK_TOKEN": TOKEN, "DELVE_DESK_URL": "http://u@127.0.0.1:8700"},
            {"DELVE_DESK_TOKEN": TOKEN, "DELVE_DESK_URL": "http://127.0.0.1:8700/x"},
        ):
            with self.assertRaises(term.TermError, msg=str(env)):
                term.settings(env)

    def test_the_environment_file(self) -> None:
        home = home_with("http://127.0.0.1:1")
        try:
            got = term.read_env(os.path.join(home, ".config", "delve", "desk.env"))
            self.assertEqual(
                got, {"DELVE_DESK_TOKEN": TOKEN, "DELVE_DESK_URL": "http://127.0.0.1:1"}
            )
            self.assertEqual(term.read_env(os.path.join(home, "missing")), {})
        finally:
            shutil.rmtree(home)

    def test_progress_words(self) -> None:
        body = term.progress_body
        self.assertEqual(body("j-01", ["37/120"]), {"event": "progress", "id": "j-01", "done": 37.0, "total": 120.0})  # fmt: skip
        self.assertEqual(body("j-01", ["45%", "half", "way"])["note"], "half way")
        self.assertEqual(body("j-01", ["45%"])["total"], 100.0)
        self.assertEqual(body("j-01", ["12"]), {"event": "progress", "id": "j-01", "done": 12.0})
        self.assertEqual(body("j-01", ["2.5/4"])["done"], 2.5)
        self.assertEqual(body("j-01", ["3/0"]), {"event": "progress", "id": "j-01", "done": 3.0})
        self.assertEqual(body("j-01", ["writing", "the", "report"]), {"event": "progress", "id": "j-01", "note": "writing the report"})  # fmt: skip
        self.assertEqual(len(body("j-01", ["x" * 1000])["note"]), 400)
        for bad in ([], [" "]):
            with self.assertRaises(term.TermError):
                body("j-01", bad)

    def test_report_bodies(self) -> None:
        parse = term.report_parser().parse_args
        args = parse(["running", "--id=77-1-2", "--started=1795817763.25",
                      "--command=--weird -x", "--tty=pts/8", "--cwd=~/x", "--terminal=kitty"])  # fmt: skip
        self.assertEqual(
            term.report_body(args),
            {"event": "running", "id": "77-1-2", "started_at": 1795817763.25,
             "command": "--weird -x", "terminal": "kitty", "tty": "pts/8", "cwd": "~/x"},
        )  # fmt: skip
        args = parse(["done", "--id=77-1-2", "--started=1.5", "--exit=300", "--duration=12.5",
                      "--session=delve-1", "--window=0", "--command=" + "x" * 5000])  # fmt: skip
        got = term.report_body(args)
        self.assertEqual((got["exit_code"], got["duration_s"], got["session"]), (255, 12.5, "delve-1"))  # fmt: skip
        self.assertEqual(len(got["command"]), 4000)
        with self.assertRaises(term.TermError):
            term.report_body(parse(["running", "--id=a b", "--started=1"]))

    def run_as(self, name: str, argv: list[str], home: str, **env: str) -> Any:
        bindir = tempfile.mkdtemp(prefix="delve-term-bin-")
        self.addCleanup(shutil.rmtree, bindir)
        link = os.path.join(bindir, name)
        os.symlink(os.path.abspath(BIN), link)
        return subprocess.run(  # fixed argv, test-only
            [link, *argv],
            env={"HOME": home, "PATH": "/usr/bin:/bin", **env},
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    def test_it_sends_with_the_agents_token_and_never_fails_loudly(self) -> None:
        backend = Backend()
        home = home_with(backend.url)
        self.addCleanup(backend.close)
        self.addCleanup(shutil.rmtree, home)
        r = self.run_as("delve-term", ["done", "--id=77-1-1", "--started=5", "--exit=1",
                                       "--duration=42", "--command=make -j8"], home)  # fmt: skip
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))
        self.assertEqual(
            backend.posts,
            [{"event": "done", "id": "77-1-1", "started_at": 5.0, "exit_code": 1,
              "duration_s": 42.0, "command": "make -j8"}],
        )  # fmt: skip
        self.assertEqual(backend.headers[0]["Authorization"], f"Bearer {TOKEN}")
        # the command's own word
        r = self.run_as("delve-progress", ["37/120", "qwen38", "q6"], home, DELVE_JOB="77-1-1")
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))
        self.assertEqual(
            backend.posts[1],
            {"event": "progress", "id": "77-1-1", "done": 37.0, "total": 120.0,
             "note": "qwen38 q6"},
        )  # fmt: skip
        # outside a hooked shell: nothing, and no complaint - a script may call it anywhere
        r = self.run_as("delve-progress", ["1/2"], home)
        self.assertEqual((r.returncode, r.stdout, r.stderr, len(backend.posts)), (0, "", "", 2))
        r = self.run_as("delve-progress", [], home, DELVE_JOB="77-1-1")
        self.assertEqual(r.returncode, 2)
        self.assertIn("say how far", r.stderr)
        r = self.run_as("delve-term", ["--check"], home)
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("backend: ok", r.stdout)
        self.assertNotIn(TOKEN, r.stdout)

    def test_a_backend_that_is_away_or_refuses_is_no_error(self) -> None:
        refusing = Backend(status=401)
        self.addCleanup(refusing.close)
        for url in ("http://127.0.0.1:1", refusing.url):
            home = home_with(url)
            self.addCleanup(shutil.rmtree, home)
            argv = ["running", "--id=77-1-1", "--started=5"]
            r = self.run_as("delve-term", argv, home)
            self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""), url)
            r = self.run_as("delve-term", ["--verbose", *argv], home)
            self.assertEqual(r.returncode, 1, url)
            self.assertIn("delve-term: the backend", r.stderr)
            r = self.run_as("delve-term", ["--check"], home)
            self.assertEqual(r.returncode, 1, url)
        # no token at all
        empty = tempfile.mkdtemp(prefix="delve-term-")
        self.addCleanup(shutil.rmtree, empty)
        r = self.run_as("delve-term", ["running", "--id=77-1-1", "--started=5"], empty)
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))


SKIPPED = """vim a.txt
sudo -u agent vim x
sudo -i
git log --oneline
git diff | less
python3
tail -f x.log
journalctl -u delve-backend -f
journalctl -fu x
/usr/bin/htop
flutter run -d linux
sleep 30; vim x
ls | less
docker logs --follow x
command ssh host
psql
env A=1 btop
tmux attach -t delve-1"""

REPORTED = """flutter test
sudo pacman -Syu
FOO=1 BAR=2 make -j8
git push
python3 bench.py
tail -n 5 x.log
journalctl -u x -n 50
flutter build linux
time make
make 2>&1 | tee log
nohup ./bench.sh
psql -f x.sql
( sleep 20 )
cd ~/x && flutter test
make -f Makefile.x
echo "a; vim"
for i in 1 2; do sleep 9; done"""


@unittest.skipUnless(ZSH, "no zsh here")
class Hook(unittest.TestCase):
    def test_what_is_not_reported(self) -> None:
        script = (
            "DELVE_TERM_BIN=/bin/true\n"
            f'src=$(sed "s/^\\[\\[ -o interactive \\]\\] || return 0//" {HOOK!r})\n'
            'eval "$src"\n'
            'DELVE_TERM_IGNORE+=("flutter run")\n'
            'while IFS= read -r c; do _delve_term_skip "$c" && print -r -- "$c"; done\n'
        )
        assert ZSH is not None
        r = subprocess.run(  # fixed argv, test-only
            [ZSH, "-f", "-c", script],
            input=SKIPPED + "\n" + REPORTED + "\n",
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(r.stderr, "")
        self.assertEqual(r.stdout.strip().split("\n"), SKIPPED.split("\n"))

    def test_an_interactive_shell_reports_its_long_commands(self) -> None:
        backend = Backend(start=False)  # listening; served once the shell is forked
        home = home_with(backend.url)
        bindir = os.path.join(home, "bin")
        os.mkdir(bindir)
        os.symlink(os.path.abspath(BIN), os.path.join(bindir, "delve-progress"))
        self.addCleanup(backend.close)
        self.addCleanup(shutil.rmtree, home)
        with open(os.path.join(home, ".zshrc"), "w", encoding="utf-8") as f:
            f.write(
                "PS1='%% '\nsetopt hist_ignore_space\n"
                "last() { print \"status=$?\" }\nprecmd_functions+=(last)\n"
                "DELVE_TERM_FLOOR_S=1 DELVE_TERM_BEAT_S=1\n"
                f"DELVE_TERM_BIN={os.path.abspath(BIN)!r}\n"
                'DELVE_TERM_IGNORE=("sleep 1.6")\n'
                f"source {HOOK!r}\n"
            )
        assert ZSH is not None
        pid, fd = pty.fork()
        if pid == 0:
            os.execve(
                ZSH,
                [ZSH, "-i"],
                {"HOME": home, "ZDOTDIR": home, "TERM": "dumb",
                 "PATH": f"{bindir}:/usr/bin:/bin", "KITTY_WINDOW_ID": "1"},
            )  # fmt: skip
        backend.start()
        seen: list[str] = []

        def read(seconds: float) -> None:
            end = time.time() + seconds
            while time.time() < end:
                ready, _, _ = select.select([fd], [], [], 0.05)
                if ready:
                    try:
                        seen.append(os.read(fd, 65536).decode("utf-8", "replace"))
                    except OSError:
                        return

        def run(line: str, seconds: float) -> None:
            os.write(fd, (line + "\n").encode())
            read(seconds)

        try:
            read(1.0)
            run("sleep 0.2", 1.0)  # shorter than the floor: nothing
            self.assertEqual(backend.posts, [])
            run("cd /tmp && sleep 2.6", 3.6)
            run(" sleep 1.3", 2.3)  # a leading space: without its text
            run("sh -c 'delve-progress 3/10 half; sleep 1.3; exit 3'", 2.3)
            run("sleep 1.6", 2.4)  # on the operator's own list
            run("sleep 1.4 | cat; false", 2.4)
            read(2.5)  # after the last end: no heartbeat may follow
        finally:
            os.write(fd, b"exit\n")
            read(0.5)
            os.close(fd)
            os.waitpid(pid, 0)
        screen = "".join(seen)
        done = backend.of("done")
        self.assertEqual(
            [d.get("command") for d in done],
            ["cd /tmp && sleep 2.6", None,
             "sh -c 'delve-progress 3/10 half; sleep 1.3; exit 3'", "sleep 1.4 | cat; false"],
        )  # fmt: skip
        self.assertEqual([d["exit_code"] for d in done], [0, 0, 3, 1])
        first = done[0]
        self.assertTrue(2.5 <= first["duration_s"] < 3.5, first)
        self.assertEqual((first["terminal"], first["cwd"]), ("kitty", "/tmp"))
        self.assertTrue(first["tty"].startswith("pts/"), first)
        self.assertNotIn("session", first)
        self.assertLess(abs(first["started_at"] - time.time()), 60)
        # running: after the floor and then the heartbeats, each before its own end
        beats = [p for p in backend.of("running") if p["id"] == first["id"]]
        self.assertIn(len(beats), (1, 2), backend.posts)
        self.assertEqual(beats[0]["command"], "cd /tmp && sleep 2.6")
        self.assertEqual(beats[0]["started_at"], first["started_at"])
        ids = [p["id"] for p in backend.posts]
        for d in done:
            last = len(ids) - 1 - ids[::-1].index(d["id"])
            self.assertEqual(backend.posts[last]["event"], "done", d["id"])
        self.assertEqual(len({d["id"] for d in done}), 4)
        # the command's own progress carries the id the hook gave it
        (progress,) = backend.of("progress")
        self.assertEqual(progress["id"], done[2]["id"])
        self.assertEqual((progress["done"], progress["total"], progress["note"]), (3.0, 10.0, "half"))
        # the prompt's other hooks still see the command's status, and no job-control noise
        self.assertIn("status=3", screen)
        self.assertNotIn("[1]", screen)


if __name__ == "__main__":
    unittest.main(argv=[sys.argv[0]], verbosity=1)
