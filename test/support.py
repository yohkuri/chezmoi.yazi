"""Shared real-runtime fixture, with no third-party Python dependencies."""
from contextlib import contextmanager
import errno
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time

REPO = Path(__file__).resolve().parent.parent
NAMES = ["clean", "local", "source", "bad", "space name", "日本語",
         'quote"name', "back\\slash", "new\nline", "carriage\rreturn", "-dash"]


def write(path, value):
    Path(path).write_bytes(value.encode() if isinstance(value, str) else value)


def read(path):
    # Do not normalize CR/LF in filenames or captured process output.
    return Path(path).read_bytes().decode()


def run(args, *, cwd=None, env=None, timeout=10):
    result = subprocess.run(args, cwd=cwd, env=env, capture_output=True, timeout=timeout)
    assert result.returncode == 0, (args, result.returncode, result.stderr.decode(errors="replace"))
    return result.stdout.decode()


def editor_config(root):
    """chezmoi's [edit] keys that run the fixture editor, test/editor.py."""
    return ('command=' + json.dumps(sys.executable) + '\nargs='
            + json.dumps([str(REPO / "test/editor.py"), str(root)]) + '\n')


def lua(value):
    """Serialize fixture values to Lua without JSON-only Unicode escapes."""
    if value is None:
        return "nil"
    if isinstance(value, (str, Path)):
        return '"' + ''.join(f"\\{byte:03d}" for byte in str(value).encode()) + '"'
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, (list, tuple)):
        return "{" + ",".join(lua(item) for item in value) + "}"
    if isinstance(value, dict):
        return "{" + ",".join(f"[{lua(k)}]={lua(v)}" for k, v in value.items()) + "}"
    return str(value)


def environment(root):
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("CHEZMOI_", "YAZI_", "PYTHON"))}
    for key, directory in {"YAZI_CONFIG_HOME": "config", "XDG_CONFIG_HOME": "config",
                           "XDG_STATE_HOME": "state", "XDG_CACHE_HOME": "cache",
                           "XDG_DATA_HOME": "data"}.items():
        env[key] = str(root / directory)
    env.update(YAZI_LOG="debug", TERM="xterm-256color", LC_ALL="C")
    return env


# process.client puts these before every query; they keep its output exact.
QUERY_FLAGS = ["--no-tty", "--no-pager", "--color=false", "--progress=false", "--skip-secrets=false"]
# Queries override the user's filters. The preflight narrows its source-entry
# and source-directory queries on purpose (actions.facts); any managed query
# may pass those pairs, since a call does not say which query it is.
FILTERS = {"status": {("all", "none")},
           "managed": {("all", "none"), ("files,symlinks,dirs", "externals"), ("dirs", "externals")}}
CONTEXT_FLAGS = {"--config", "--source", "--destination", "--persistent-state", "--cache"}
ACTIONS = {"add", "re-add", "edit", "diff", "apply", "forget", "destroy"}


def chezmoi_args(root):
    return ["--config", str(root / "config/chezmoi.toml"), "--source", str(root / "source"),
            "--destination", str(root / "dest"), "--persistent-state", str(root / "chezmoi.db"),
            "--cache", str(root / "cache/chezmoi"), *QUERY_FLAGS]


def check_call(args):
    """Return whether one recorded plugin call is a query, after checking it."""
    assert not any(arg.startswith("--force") for arg in args), args
    index = 0
    while index < len(args) and args[index].startswith("-"):
        index += 2 if args[index] in CONTEXT_FLAGS else 1
    assert index < len(args), ("No subcommand", args)
    command = args[index]
    if command not in ("execute-template", *FILTERS) and "--no-tty" not in args:
        assert command in ACTIONS, ("Unknown action", args)
        return False
    assert command in ("execute-template", *FILTERS), ("Unknown query", args)
    options = args[:args.index("--")] if "--" in args else args
    for flag in QUERY_FLAGS:
        name = flag.split("=")[0]
        given = [arg for arg in options if arg == name or arg.startswith(name + "=")]
        assert given == [flag] and options.index(flag) < index, (args, flag)
    filters = [arg for arg in options if arg.startswith(("--include", "--exclude", "-i", "-x"))]
    if command not in FILTERS:
        assert not filters, args
        return True
    values = dict(arg.split("=", 1) for arg in filters if arg.startswith(("--include=", "--exclude=")))
    assert len(filters) == len(values) == 2 and options.index(filters[0]) > index, args
    assert (values.get("--include"), values.get("--exclude")) in FILTERS[command], args
    return True


def owned(root):
    root = Path(root)
    assert stat.S_ISDIR(root.lstat().st_mode), "Fixture must be a real directory"
    root = root.resolve()
    assert re.fullmatch(r"chezmoi-yazi-test-[\w-]+", root.name), "Not a fixture directory"
    marker = root / "manual.json"
    assert stat.S_ISREG(marker.lstat().st_mode), "Missing regular fixture marker"
    assert json.loads(read(marker)) == {"version": 1, "root": str(root), "repo": str(REPO)}, "Ownership mismatch"
    return root


def stop(root, grace=10):
    """Stop the fixture's tmux server; return whether a process had to be killed."""
    socket = root / "tmux.sock"
    try:
        mode = socket.lstat().st_mode
    except FileNotFoundError:
        return False
    assert stat.S_ISSOCK(mode), "Unexpected socket path"
    tmux = ["tmux", "-S", str(socket)]
    try:
        panes = subprocess.run([*tmux, "list-panes", "-a", "-F", "#{pane_pid}"],
                               capture_output=True, text=True, timeout=5, env=environment(root)).stdout
    except subprocess.TimeoutExpired:
        panes = None
    pids = {int(pid) for pid in (panes or "").split()}
    groups = {group for pid, group, _ in processes() if pid in pids}
    result = subprocess.run([*tmux, "kill-server"], capture_output=True, timeout=5, env=environment(root))
    stopped = result.stderr.decode().strip() in (
        f"no server running on {socket}", f"error connecting to {socket} (Connection refused)")
    assert result.returncode == 0 or (result.returncode == 1 and stopped), result.stderr
    assert panes is not None, "tmux list-panes timed out, so no leftover process was checked"
    # Yazi whose terminal closes while a plugin waits in ya.confirm can keep
    # running, and SIGTERM does not end it (docs/validation.md has the cause).
    # It can be a grandchild of the pane, as under the guide's launcher, so
    # look at whole process groups. Yazi whose terminal probe goes unanswered
    # takes about five seconds to quit (test/da1.py), so wait ten.
    killed = []
    for pid in settle(groups, grace):
        try:
            os.kill(pid, signal.SIGKILL)
            killed.append(pid)
        except ProcessLookupError:
            pass
    if killed:
        print(f"Killed {sorted(killed)}, which outlived the tmux server", file=sys.stderr)
    left = settle(groups, 2)
    assert not left, f"Processes {sorted(left)} survived SIGKILL"
    return bool(killed)


def processes():
    """Yield (pid, process group, command) for every process."""
    # -ww keeps the command whole whatever COLUMNS says; any process's argv
    # may hold bytes that are not UTF-8.
    result = subprocess.run(["ps", "-A", "-ww", "-o", "pid=,pgid=,command="],
                            capture_output=True, text=True, errors="replace", timeout=5)
    assert result.returncode == 0, result.stderr
    for line in result.stdout.splitlines():
        pid, group, *command = line.split(None, 2)
        yield int(pid), int(group), "".join(command)


def leftover(groups):
    """Return the processes of groups whose command still names a fixture."""
    return {pid for pid, group, command in processes()
            if group in groups and "chezmoi-yazi-test-" in command}


def settle(groups, timeout):
    """Wait up to timeout for the processes leftover finds to end; return those left."""
    deadline = time.monotonic() + timeout
    while (left := leftover(groups)) and time.monotonic() < deadline:
        time.sleep(0.05)
    return left


# Yazi shows up to three notifications at a time, as many as fit the height,
# and starts a queued one's timeout only once it shows, so a notification, or text one covers, can wait behind
# several earlier ones: where a test keeps the defaults, as the guide's
# foreground launcher does, the plugin's last 7 s and the guide's up to 10 s.
SCREEN_TIMEOUT = 30
# The plugin's notify_timeout here and in the guide walks that
# test/manual_runtime.py starts, which also shortens the guide's own; short of
# the 7-second default so that a wait for a notification to go is short too.
NOTIFY_TIMEOUT = 2


class Runtime:
    def __init__(self, git_plugin=None, *, instrument=True, probe=True, keep=None):
        self.root = Path(tempfile.mkdtemp(prefix="chezmoi-yazi-test-")).resolve()
        self.owned_root = self.root
        self.started = self.opened = False
        self.probe = probe
        self.last_capture = ""
        self.last_capture_ansi = ""
        self.keep = bool(os.environ.get("KEEP_FIXTURE")) if keep is None else keep
        try:
            self.setup(git_plugin, instrument, probe)
        except BaseException:
            self.close()
            raise

    def setup(self, git_plugin, instrument, probe):
        root = self.root
        for directory in ["source", "dest", "config/plugins", "state", "cache", "data"]:
            (root / directory).mkdir(parents=True, exist_ok=True)
        self.source, self.dest = root / "source", root / "dest"
        # Not at the fixture root: chezmoi add protects the directory holding its
        # config, and there that would take in the destination.
        self.cfg = root / "config/chezmoi.toml"
        write(self.cfg, "")
        self.env = environment(root)
        self.instrument = root / "state/instrument"
        self.control, self.calls = self.instrument / "control", self.instrument / "calls"
        self.barrier, self.report = self.instrument / "barrier", self.instrument / "report.json"
        self.dispatch = self.instrument / "dispatch.lua"
        self.socket = root / "tmux.sock"
        self.replies = root / "da1-replies"
        self.args = chezmoi_args(root)
        command = shutil.which("chezmoi")
        assert command, "chezmoi is required"
        if instrument:
            self.instrument.mkdir()
            wrapper = root / "chezmoi-wrapper"
            wrapped = [sys.executable, str(REPO / "test/command.py"), str(self.instrument), command]
            write(wrapper, '#!/bin/sh\nexec ' + shlex.join(wrapped) + ' "$@"\n')
            wrapper.chmod(0o700)
            command = wrapper
        (root / "config/plugins/chezmoi.yazi").symlink_to(REPO)
        opts = dict(command=command, config=self.cfg, source=self.source, destination=self.dest,
                    persistent_state=root / "chezmoi.db", cache=root / "cache/chezmoi",
                    timeout=1, cache_ttl=0.2, error_backoff=0.5, notify_timeout=NOTIFY_TIMEOUT)
        init = 'require("chezmoi"):setup ' + lua(opts) + '\n'
        config = '[mgr]\nshow_hidden=true\nlinemode="none"\n'
        for name in (["chezmoi", "git"] if git_plugin else ["chezmoi"]):
            for url in ["*", "*/"]:
                config += f'[[plugin.prepend_fetchers]]\nurl="{url}"\nrun="{name}"\ngroup="{name}"\n'
        if git_plugin:
            (root / "config/plugins/git.yazi").symlink_to(Path(git_plugin).resolve(strict=True))
            init += 'require("git"):setup()\n'
            write(root / "config/theme.toml", '[git]\nuntracked_sign="G "\n')
            run(["git", "-c", "init.templateDir=", "init", "--quiet", str(self.dest)], env=self.env)
        write(root / "config/init.lua", init)
        write(root / "config/yazi.toml", config)
        keys = dict(C="plugin chezmoi -- menu", R="plugin chezmoi -- refresh", Y="app:theme",
                    N="cd " + shlex.quote(str(self.dest / ".config")), B="cd " + shlex.quote(str(self.dest)),
                    G="tab_create " + shlex.quote(str(self.dest / ".config")), H="tab_switch 0")
        if probe:
            keys["T"] = "plugin probe"
        write(root / "config/keymap.toml", ''.join(
            f'[[mgr.prepend_keymap]]\non={json.dumps(k)}\nrun={json.dumps(v)}\n' for k, v in keys.items()))
        if probe:
            self.plugin("probe", dict(report=self.report, dispatch=self.dispatch))

    def plugin(self, name, values):
        text = read(REPO / f"test/{name}.lua")
        annotation = "--- @sync entry\n" if text.startswith("--- @sync entry\n") else ""
        text = text[len(annotation):]
        prefix = ''.join(f"local {key} = {lua(value)}\n" for key, value in values.items())
        directory = self.root / f"config/plugins/{name}.yazi"
        directory.mkdir(exist_ok=True)
        write(directory / "main.lua", annotation + prefix + text)

    def chezmoi(self, *args):
        return run(["chezmoi", *self.args, *map(str, args)], cwd=self.root, env=self.env)

    def tmux(self, *args):
        return run(["tmux", "-S", str(self.socket), "-f", "/dev/null", *map(str, args)],
                   cwd=self.root, env=self.env, timeout=5)

    def session(self, *command, cwd=None):
        """Open the test pane running command, with test/da1.py answering Yazi's probe."""
        assert not self.socket.exists(), "Refusing an existing socket"
        # tmux expands formats in -c, and formats and strftime sequences in pipe-pane's command.
        directory = ["-c", str(cwd).replace("#", "##")] if cwd else []
        reply = ("exec " + shlex.join([sys.executable, str(REPO / "test/da1.py"), str(self.replies)])
                 + " 2>>" + shlex.quote(str(self.root / "da1.log")))
        reply = reply.replace("%", "%%").replace("#", "##")
        # Even if only pipe-pane fails, the server runs and close must stop it.
        self.started = self.opened = True
        # Attach the pipe in the same tmux call, so that it is in place before Yazi probes.
        self.tmux("new-session", "-d", "-s", "test", "-x", "140", "-y", "40", *directory, *command,
                  ";", "pipe-pane", "-IO", "-t", "test", reply)

    def start(self, settle=0.7):
        self.session("yazi", self.dest)
        if settle:
            time.sleep(settle)

    def key(self, key, settle=0.1):
        # The settle after the key is kept. Moved before the next key, so that a
        # screen wait starts at once, it saved nothing: Yazi shows a key's effect
        # in about 65 ms. Dropped, keys after a g chord or the guide's digit keys
        # were lost (docs/validation.md, Unexplained).
        self.tmux("send-keys", "-t", "test", "-l", key)
        if settle:
            time.sleep(settle)

    def capture(self, ansi=False, saved=False):
        """With saved, capture the main screen that an alternate screen, such as
        Yazi's, keeps aside."""
        args = ["capture-pane"]
        if ansi:
            args.append("-e")
        if saved:
            args.append("-a")
        capture = self.tmux(*args, "-p", "-t", "test")
        if saved:
            return capture  # Not what the pane shows, so not the capture a failure reports.
        if ansi:
            self.last_capture_ansi = capture
        else:
            self.last_capture = capture
        return capture

    def pane_format(self, text):
        """Expand a tmux format, such as #{alternate_on}, for the test pane."""
        return self.tmux("display-message", "-p", "-t", "test", text).strip()

    def wait_screen(self, predicate, description, timeout=SCREEN_TIMEOUT, stable=False):
        """Return a capture that satisfies predicate; with stable, only once two
        captures in a row are the same, so that no redraw is half done."""
        deadline = time.monotonic() + timeout
        capture = previous = ""
        while time.monotonic() < deadline:
            capture = self.capture()
            if predicate(capture) and (not stable or capture == previous):
                return capture
            previous = capture
            time.sleep(0.05)
        raise AssertionError(f"Timed out waiting for {description}\n{capture}\n{self.logs()}")

    def alive(self):
        result = subprocess.run(
            ["tmux", "-S", str(self.socket), "-f", "/dev/null", "has-session", "-t", "test"],
            cwd=self.root, env=self.env, capture_output=True, timeout=5)
        return result.returncode == 0

    def quit(self, timeout=8):
        self.capture()
        self.capture(ansi=True)
        self.key("q", settle=0)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not self.alive():
                self.started = False
                return
            time.sleep(0.05)
        raise AssertionError("Yazi did not exit after q\n" + self.capture())

    def logs(self):
        return '\n'.join(read(p) for p in (self.root / "state").rglob("*.log"))

    def wait_json(self, path, description, timeout, interval=0.05):
        """Return the JSON document in path once it is whole.

        A plugin's io.open creates the file before the text reaches it, so a
        file that exists can still be empty or cut short, even inside a
        character. The last read comes at the deadline, not before it.
        """
        deadline = time.monotonic() + timeout
        while True:
            try:
                return json.loads(read(path))
            except (FileNotFoundError, json.JSONDecodeError, UnicodeDecodeError) as error:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AssertionError(f"Timed out waiting for {description}: {type(error).__name__}: {error}\n"
                                         f"{self.logs()}\n{self.capture()}") from error
            time.sleep(min(interval, remaining))

    def snapshot(self, request=None, *, timeout=2, interval=0.05):
        self.report.unlink(missing_ok=True)
        if request is None:
            self.key("T")
        else:
            request()
        return self.wait_json(self.report, "the probe's response", timeout, interval)

    def wait(self, predicate, timeout=8):
        deadline = time.monotonic() + timeout
        result = None
        while time.monotonic() < deadline:
            result = self.snapshot()
            if predicate(result):
                return result
            time.sleep(0.1)
        raise AssertionError(f"Runtime condition timed out: {result}\n{self.logs()}\n{self.capture()}")

    def idle(self):
        """Wait until no action holds the lock and no status pass runs."""
        return self.wait(lambda s: not s["action_busy"] and not s["running"])

    def refresh(self, predicate):
        epoch = self.snapshot()["epoch"]
        self.key("R")
        return self.wait(lambda s: s["epoch"] > epoch and predicate(s))

    def process_tests(self):
        self.process_report = self.instrument / "process.json"
        self.process_pid = self.instrument / "child.pid"
        self.plugin("runner", dict(python=sys.executable, script=REPO / "test/child.py",
                                   pid_file=self.process_pid, report=self.process_report))

    def check_process(self, mode):
        self.process_report.unlink(missing_ok=True)
        write(self.dispatch, mode)
        self.snapshot()
        result = self.wait_json(self.process_report, f"the process report for {mode}", 3)
        if mode == "stderr":
            assert result["output"] == "abcd\0ok\n", result
        else:
            assert result["error"] == "timeout" and result["elapsed"] < 1, result
        try:
            os.kill(int(read(self.process_pid)), 0)
        except ProcessLookupError:
            return
        raise AssertionError(f"Child survived {mode}")

    def check_calls(self):
        """Check every chezmoi call the plugin made; an uninstrumented run recorded none."""
        if not self.calls.exists():
            return
        queries = [check_call(json.loads(line)) for line in read(self.calls).splitlines()]
        assert any(queries), "No query was recorded"

    def check_replies(self):
        """Check that test/da1.py answered Yazi's probe if a pane was opened."""
        if self.opened and not self.replies.exists():
            log = self.root / "da1.log"
            raise AssertionError(
                "test/da1.py answered no DA1 query, so each hide and quit waited 5 s; "
                "check its QUERY against this Yazi. Its stderr:\n" + (read(log) if log.exists() else "(none)"))

    def close(self):
        assert self.root == self.owned_root and not self.root.is_symlink()
        assert re.fullmatch(r"chezmoi-yazi-test-[\w-]+", self.root.name)
        if self.started:
            stop(self.root)
        if self.keep:
            print(f"Evidence: {self.root}")
        else:
            # A terminating Yazi child may write one last cache file while the
            # tree is being removed. Retry only that bounded cleanup race.
            for attempt in range(20):
                try:
                    shutil.rmtree(self.root)
                    break
                except OSError as error:
                    if error.errno != errno.ENOTEMPTY or attempt == 19:
                        raise
                    time.sleep(0.1)


@contextmanager
def fixture(git_plugin=None, **kwargs):
    instance = Runtime(git_plugin, **kwargs)
    try:
        yield instance
        # Stop Yazi first so that no call starts after the check reads them.
        killed = instance.started and stop(instance.root)
        instance.started = False
        instance.check_calls()
        assert not killed, "The test ended with a process waiting, such as on a prompt"
        instance.check_replies()
    finally:
        instance.close()


def baseline(t):
    """Shared initial manual/runtime state; scripts are added only after apply."""
    targets = []
    for name in NAMES:
        write(t.source / name, "original\n")
        targets.append(t.dest / name)
    write(t.root / "initial.diff", t.chezmoi("diff", *targets))
    t.chezmoi("apply", *targets)
    write(t.dest / "local", "local edit\n")
    write(t.source / "source", "source edit\n")
    write(t.dest / "unmanaged", "other\n")
    for path in [t.source / "dot_config", t.dest / ".config", t.source / "exact_dot_exact", t.dest / ".exact"]:
        path.mkdir()
    write(t.source / "dot_config/new", "new\n")
    write(t.source / "exact_dot_exact/keep", "same\n")
    write(t.dest / ".exact/keep", "same\n")
    write(t.dest / ".exact/extra", "extra\n")
    write(t.source / "symlink_link", "clean\n")
    (t.dest / "link").symlink_to("clean")
    write(t.source / "ignored", "source\n")
    write(t.source / ".chezmoiignore", "ignored\n")
    write(t.dest / "ignored", "actual\n")
    write(t.source / ".chezmoiremove", "remove-me\n")
    write(t.dest / "remove-me", "remove\n")
    write(t.source / "dot_config/run_once_pending.sh", '#!/bin/sh\ntouch ' + shlex.quote(str(t.root / "script-ran")) + '\n')
