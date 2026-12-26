"""Fast checks for the harness's byte handling and cleanup boundaries."""
import errno
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr
import io
from unittest import mock
from da1 import QUERY, answer
from support import (QUERY_FLAGS, REPO, Runtime, check_call, environment, leftover, lua, owned, processes,
                     stop, write)


class SupportTests(unittest.TestCase):
    def test_lua_string_roundtrip(self):
        value = 'space " quote \\ slash\r\n日本語\0end'
        result = subprocess.run(["lua", "-e", "io.write(" + lua(value) + ")"],
                                capture_output=True, check=True, timeout=5)
        self.assertEqual(result.stdout, value.encode())

    def test_lua_serializer_handles_nested_arrays(self):
        self.assertEqual(lua([{"x": [True, 2, None]}]), '{{["\\120"]={true,2,nil}}}')

    def test_reports_are_read_once_whole(self):
        whole = json.dumps({"output": "abcd\0ok\n", "name": "日本語"}, ensure_ascii=False).encode()
        inside = whole.index("日".encode()) + 1
        now, states = 0.0, []

        def sleep(seconds):
            nonlocal now
            now += seconds
            if states:
                write(instance.process_report, states.pop(0))

        with tempfile.TemporaryDirectory(prefix="chezmoi-yazi-test-") as directory:
            root = Path(directory)
            instance = Runtime.__new__(Runtime)
            instance.process_report, instance.process_pid = root / "process.json", root / "child.pid"
            instance.dispatch = root / "dispatch.lua"
            write(instance.process_pid, "1")
            with (mock.patch("support.time.sleep", side_effect=sleep),
                  mock.patch("support.time.monotonic", side_effect=lambda: now),
                  mock.patch("support.os.kill", side_effect=ProcessLookupError),
                  mock.patch.multiple(instance, snapshot=mock.Mock(), logs=lambda: "LOGS", capture=lambda: "SCREEN")):
                # Absent, created but empty, cut inside a character, cut before the end, whole.
                states = [b"", whole[:inside], whole[:-1], whole]
                instance.check_process("stderr")
                self.assertEqual(states, [])
                # Whole only at the deadline, which the interval would overshoot.
                start, states = now, [whole]
                instance.process_report.unlink()
                self.assertIn("output", instance.wait_json(instance.process_report, "it", 1, interval=30))
                self.assertEqual(now - start, 1)
                for content, reason in [(None, "FileNotFoundError"), (b"", "JSONDecodeError: Expecting value"),
                                        (whole[:inside], "UnicodeDecodeError")]:
                    instance.process_report.unlink(missing_ok=True)
                    if content is not None:
                        write(instance.process_report, content)
                    with self.subTest(reason=reason), self.assertRaises(AssertionError) as raised:
                        instance.wait_json(instance.process_report, "it", 1)
                    for part in ["waiting for it", reason, "LOGS", "SCREEN"]:
                        self.assertIn(part, str(raised.exception))

    def test_owned_marker_and_symlink(self):
        with tempfile.TemporaryDirectory(prefix="chezmoi-yazi-test-") as directory:
            root = Path(directory).resolve()
            with self.assertRaises(FileNotFoundError):
                owned(root)
            marker = root / "manual.json"
            write(marker, json.dumps(dict(version=1, root=str(root), repo=str(REPO))))
            self.assertEqual(owned(root), root)
            write(marker, json.dumps(dict(version=1, root="/", repo=str(REPO))))
            with self.assertRaises(AssertionError):
                owned(root)
            link = root / "alias"
            link.symlink_to(root)
            with self.assertRaises(AssertionError):
                owned(link)
            (root / "tmux.sock").symlink_to(marker)
            with self.assertRaises(AssertionError):
                stop(root)
            self.assertTrue(marker.exists())

    def test_da1_counts_each_query_once_across_reads(self):
        stream = b"draw" + QUERY + b"\x1b[0c" + QUERY + QUERY + b"more"
        for size in range(1, len(stream) + 1):
            tail, total = b"", 0
            for start in range(0, len(stream), size):
                count, tail = answer(tail + stream[start:start + size])
                total += count
            self.assertEqual(total, 3, size)

    def test_check_call(self):
        context = ["--config", "/c", "--cache", "/k"]
        status = [*QUERY_FLAGS, *context, "status", "--include=all", "--exclude=none", "--", "/d/a"]
        narrow = [*QUERY_FLAGS, *context, "managed", "--include=dirs", "--exclude=externals"]
        action = [*context, "apply", "--include=all", "--exclude=none", "--recursive=true", "--", "/d/a"]
        self.assertTrue(check_call(status) and check_call(narrow))
        self.assertFalse(check_call(action))
        for args in [status[1:], [*QUERY_FLAGS[:-1], *context, "status", QUERY_FLAGS[-1], *status[-4:]],
                     [*status[:-3], "--exclude=encrypted", *status[-2:]],
                     [*status[:-4], "--", "--include=all", "--exclude=none", "/d/a"],
                     [*status[:-2], "--include=all", *status[-2:]],
                     [*narrow[:-1], "--exclude=none"], [*action, "--force=true"],
                     [*status[:-2], "-x", "encrypted", *status[-2:]],
                     [*status[:-2], "--exclude", "encrypted", *status[-2:]],
                     [*QUERY_FLAGS, *context, "--include=all", "--exclude=none", "status", "--", "/d/a"],
                     [*status[:-2], "--color=true", *status[-2:]],
                     [*QUERY_FLAGS, *context, "source-path", "--", "/d/a"],
                     [*QUERY_FLAGS, *context], [*context, "remove", "--", "/d/a"]]:
            with self.subTest(args=args), self.assertRaises(AssertionError):
                check_call(args)

    @unittest.skipUnless(shutil.which("tmux"), "tmux is not installed")
    def test_stop_kills_only_what_outlives_the_server(self):
        # Each pane writes its ready file once its signals are set. "child"
        # leaves a grandchild in the pane's group, as the guide's launcher does.
        script = ("import signal, subprocess, sys, time\n"
                  "if sys.argv[2] != 'plain':\n"
                  "    if sys.argv[2] == 'child':\n"
                  "        subprocess.Popen([sys.executable, sys.argv[0], sys.argv[1], 'ignore'])\n"
                  "        sys.argv[1] += '.parent'\n"
                  "    else:\n"
                  "        for number in (signal.SIGHUP, signal.SIGTERM): signal.signal(number, signal.SIG_IGN)\n"
                  "open(sys.argv[1], 'w').close()\ntime.sleep(30)")
        for mode, killed in [("plain", False), ("ignore", True), ("child", True)]:
            with self.subTest(mode=mode), tempfile.TemporaryDirectory(prefix="chezmoi-yazi-test-") as directory:
                root = Path(directory).resolve()
                ready = root / "ready"
                tmux = ["tmux", "-S", str(root / "tmux.sock"), "-f", "/dev/null"]
                groups = set()
                write(root / "pane.py", script)
                try:
                    subprocess.run([*tmux, "new-session", "-d", sys.executable, str(root / "pane.py"), str(ready), mode],
                                   check=True, timeout=5, env=environment(root))
                    pane = int(subprocess.run([*tmux, "list-panes", "-F", "#{pane_pid}"], check=True,
                                              timeout=5, capture_output=True, env=environment(root)).stdout)
                    for _ in range(100):
                        if ready.exists():
                            break
                        time.sleep(0.05)
                    self.assertTrue(ready.exists())
                    groups = {group for pid, group, _ in processes() if pid == pane}
                    errors = io.StringIO()
                    with redirect_stderr(errors):
                        self.assertEqual(stop(root, grace=1), killed)
                    self.assertEqual("outlived the tmux server" in errors.getvalue(), killed)
                finally:
                    for pid in leftover(groups):
                        try:
                            os.kill(pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass

    def test_cleanup_retries_transient_nonempty_directory(self):
        root = Path(tempfile.mkdtemp(prefix="chezmoi-yazi-test-")).resolve()
        instance = Runtime.__new__(Runtime)
        instance.root = instance.owned_root = root
        instance.started = instance.keep = False
        actual_rmtree = shutil.rmtree
        attempts = 0

        def remove(path):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise OSError(errno.ENOTEMPTY, "writer raced with cleanup", path)
            actual_rmtree(path)

        try:
            with mock.patch("support.shutil.rmtree", side_effect=remove), mock.patch("support.time.sleep"):
                instance.close()
            self.assertEqual(attempts, 2)
            self.assertFalse(root.exists())
        finally:
            if root.exists():
                actual_rmtree(root)


if __name__ == "__main__":
    unittest.main()
