"""Runs a benchmark and gathers the facts around it.

    gather() -> git state   commit, diff of tracked changes, untracked files
             -> program     hash of the benchmark itself, when it is built locally
             -> machine, lockfiles, compiler, allowed environment variables

It runs before the benchmark starts, so its cost is bounded: every cap below marks the
run as incomplete instead of making the user wait. A fact that can't be read becomes a
warning and never stops the run.

    launch() -> child       stdout, stderr --pipes (or one pty)--> _Tape, kept for the store
                                                    and --> our own output, as it arrives
                signals --> child, unless the terminal already sent them to it
                child exits -> read what is left -> Outcome -> exit_like()

One thread does all of it: a single select() waits for output, signals and the exit.
"""

import contextlib
import errno
import fcntl
import hashlib
import io
import json
import os
import platform
import re
import selectors
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import termios
import threading
import time
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import NoReturn

from . import ENV_PREFIX, NAME
from .store import git_folder

MAX_STORED = 10_000_000  # bytes of diffs and untracked text kept per run
MAX_TEXT_FILE = 1_000_000  # larger untracked files are recorded by hash only
MAX_HASHED_FILES = 2_000
MAX_HASHED_BYTES = 200_000_000
MAX_PROGRAM = 1_000_000_000
MAX_BUILD_INFO = 10_000
GIT_TIMEOUT = 30  # seconds
VERSION_TIMEOUT = 10  # seconds

STORED_HEAD = 1_000_000  # bytes of each output stream kept in the store: the start...
STORED_TAIL = 4_000_000  # ...and the end
READ_TAIL = 10_000_000  # bytes searched for metrics, on top of the start; takes about 4 s
QUIET = 0.2  # seconds without output, after the program exits, before we stop reading
MAX_DRAIN = 3  # seconds to wait for more when something else is still printing...
MAX_UNHEARD = 3_000_000  # bytes to read on after our own reader has gone, as in `| head`
MAX_LATE = 2_000_000  # ...and bytes to read from it. A program's own last output is smaller: it fits in a pipe

ENV_NAMES = frozenset({"PATH", "LD_LIBRARY_PATH", "LD_PRELOAD", "PYTHONPATH"})
ENV_PREFIXES = ("DYLD_", "OMP_", "MKL_", "OPENBLAS_", "CUDA_", ENV_PREFIX + "PARAM_")

LOCKFILES = (
    "uv.lock", "poetry.lock", "Pipfile.lock", "requirements*.txt", "package-lock.json", "pnpm-lock.yaml",
    "yarn.lock", "Cargo.lock", "go.sum", "Gemfile.lock",
)  # fmt: skip
NATIVE_BUILD_FILES = ("Makefile", "CMakeLists.txt", "meson.build")

# Untracked files with these names are recorded by hash, never by content.
_SECRET_FILE = re.compile(r"\.env.*|.*\.(pem|key)|id_(rsa|ed25519).*|.*(secret|credential|password|token).*", re.I)

_PRIVATE_KEY = re.compile(rb"-----BEGIN [A-Z ]*PRIVATE KEY-----")


class CaptureError(Exception):
    """Something the user asked to record can't be, with a message fit to print as one line."""


@dataclass
class Facts:
    code: dict = field(default_factory=lambda: {"sha": None, "dirty": None})
    machine: dict = field(default_factory=dict)
    deps: dict = field(default_factory=dict)
    env: dict[str, str] = field(default_factory=dict)
    blobs: dict[str, bytes] = field(default_factory=dict)
    incomplete: list[str] = field(default_factory=list)  # reasons, for Run.capture_incomplete
    warnings: list[str] = field(default_factory=list)

    def cut(self, reason: str, warning: str) -> None:
        if reason not in self.incomplete:
            self.incomplete.append(reason)
        self.warnings.append(warning)


def gather(
    cwd: Path,
    program: str,
    *,
    store: Path | None = None,
    repos: Iterable[str] = (),
    env_names: Iterable[str] = (),
    build_info: str | None = None,
    environ: Mapping[str, str] = os.environ,
) -> Facts:
    """Record the state of everything the run depends on, just before it starts.

    `program` is `CommandLine.path`. `store` is left out of the untracked files. `repos`
    are extra repositories from --repo; one that can't be read raises CaptureError, so a
    typo shows before a long benchmark instead of after it.
    """
    cwd = Path(cwd).resolve()
    facts = Facts()
    extra = _extra_repos(cwd, [*repos, *filter(None, environ.get(ENV_PREFIX + "REPOS", "").split(":"))])

    root, warning = git_folder(cwd, "--show-toplevel")
    if warning:
        facts.warnings.append(warning)
    if root:
        facts.code, state = _read_repo(root, "diff", facts)
        _read_untracked(root, state, store, facts)
    for name, (path, env) in extra.items():
        if path != root:
            facts.code.setdefault("repos", {})[name], _ = _read_repo(path, f"diff.{name}", facts, env)

    recorded = [cwd, *([root] if root else []), *(path for path, _ in extra.values())]
    if found := _read_program(cwd, program, recorded, environ):
        facts.code["program"] = found
    facts.machine = read_machine()
    facts.deps = _read_deps(cwd, root or cwd, facts)
    if build_info:
        facts.deps["build_info"] = _read_build_info(build_info, cwd, facts)
    named = set(env_names)
    facts.env = {k: v for k, v in environ.items() if k in ENV_NAMES or k in named or k.startswith(ENV_PREFIXES)}
    return facts


# --- Git ---------------------------------------------------------------------


class _GitError(Exception):
    pass


@dataclass
class _State:
    """What `git status` reports."""

    sha: str | None = None
    branch: str | None = None
    changed: list[str] = field(default_factory=list)  # tracked files that differ from the commit
    untracked: list[str] = field(default_factory=list)
    dirty_submodules: list[str] = field(default_factory=list)


def _git(root: Path, *args: str, limit: int | None = None, env: Mapping[str, str] | None = None) -> bytes:
    """Run git without prompts or waiting locks. Reads one byte past `limit`, then stops.

    git is stopped with SIGTERM, not SIGKILL, so it removes any lock file it holds.
    """
    env = {**(os.environ if env is None else env), "LC_ALL": "C", "GIT_OPTIONAL_LOCKS": "0"}
    with subprocess.Popen(
        ["git", *args], cwd=root, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
    ) as child:
        timed_out = threading.Event()
        timer = threading.Timer(GIT_TIMEOUT, lambda: (timed_out.set(), child.terminate()))
        timer.start()
        try:
            out = child.stdout.read() if limit is None else child.stdout.read(limit + 1)
            if limit is not None and len(out) > limit:
                child.terminate()
                return out
            code = child.wait()
        finally:
            timer.cancel()
    if timed_out.is_set():
        raise _GitError(f"git {args[0]} took over {GIT_TIMEOUT} s")
    if code != 0:
        raise _GitError(f"git {args[0]} failed")
    return out


def _git_status(root: Path, env: Mapping[str, str] | None) -> _State:
    out = _git(root, "status", "--porcelain=v2", "--branch", "-z", "--untracked-files=all", "--no-renames",
               "--ignore-submodules=none", env=env)  # fmt: skip
    state = _State()
    for entry in out.split(b"\0"):
        kind, _, rest = os.fsdecode(entry).partition(" ")
        if kind == "#":
            name, _, value = rest.partition(" ")
            if name == "branch.oid" and value != "(initial)":
                state.sha = value
            elif name == "branch.head" and value != "(detached)":
                state.branch = value
        elif kind == "?":
            state.untracked.append(rest)
        elif kind in ("1", "u"):
            fields = rest.split(" ", 7 if kind == "1" else 9)
            state.changed.append(fields[-1])
            if fields[1][0] == "S" and "M" in fields[1]:
                state.dirty_submodules.append(fields[-1])
    return state


def _read_repo(root: Path, blob: str, facts: Facts, env: Mapping[str, str] | None = None) -> tuple[dict, _State]:
    """Commit, branch and diff of one repository."""
    try:
        state = _git_status(root, env)
    except _GitError as exc:
        facts.cut("git_failed", f"the code version of {root} was not recorded: {exc}")
        return {"sha": None, "dirty": None}, _State()
    code = {"sha": state.sha, "branch": state.branch, "dirty": None, "untracked": len(state.untracked)}
    if state.sha is None:  # no commit yet: there is nothing to compare with, so keep every file
        state.untracked += state.changed
        code["untracked"] = len(state.untracked)
        return code, state

    code["dirty"] = bool(state.changed)
    if state.dirty_submodules:
        names = ", ".join(state.dirty_submodules[:3])
        facts.cut("submodule_changes", f"changes inside submodule {names} are not recorded; add --repo {names.split(', ')[0]}")
    if state.changed:
        limit = MAX_STORED - sum(map(len, facts.blobs.values()))
        try:
            diff = _git(root, "diff", "HEAD", "--full-index", "--no-color", "--no-ext-diff", "--no-textconv",
                        "--src-prefix=a/", "--dst-prefix=b/", "--submodule=short",
                        "--ignore-submodules=none", limit=limit, env=env)  # fmt: skip
        except _GitError as exc:
            facts.cut("git_failed", f"uncommitted changes in {root} were not recorded: {exc}")
            return code, state
        if len(diff) > limit:
            diff = diff[:limit]
            facts.cut("diff_truncated", f"uncommitted changes in {root} are over {MAX_STORED // 10**6} MB; the stored diff is cut off")
        facts.blobs[blob] = diff
    return code, state


def _extra_repos(cwd: Path, paths: Iterable[str]) -> dict[str, tuple[Path, dict[str, str]]]:
    """Name each --repo after its folder. Inside a git hook, GIT_DIR and friends point at
    the main repository, so they are removed for the others."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    found: dict[str, tuple[Path, dict[str, str]]] = {}
    for given in paths:
        path = cwd / Path(given).expanduser()
        root, warning = git_folder(path, "--show-toplevel", env) if path.is_dir() else (None, "no such folder")
        if not root:
            raise CaptureError(f"--repo {given}: {warning or 'not a git repository'}")
        if any(root == known for known, _ in found.values()):
            continue
        base = name = re.sub(r"[^\w-]+", "_", root.name) or "repo"
        for n in range(2, len(found) + 2):
            if name not in found:
                break
            name = f"{base}_{n}"
        found[name] = (root, env)
    return found


# --- Untracked files ---------------------------------------------------------


def _read_untracked(root: Path, state: _State, store: Path | None, facts: Facts) -> None:
    """Hash untracked files, and keep the text of small ones.

    Files in crowded folders come last, so a forgotten data/ can't push out a new source file.
    """
    store = store.resolve() if store else None
    paths = [p for p in state.untracked if not (store and (root / p).is_relative_to(store))]
    facts.code["untracked"] = len(paths)
    if not paths:
        return
    crowd = Counter(p.split("/", 1)[0] for p in paths)
    paths.sort(key=lambda p: (crowd[p.split("/", 1)[0]], p))

    listed, skipped, budget = [], Counter(), MAX_HASHED_BYTES
    room = MAX_STORED - sum(map(len, facts.blobs.values()))
    packed = io.BytesIO()
    full = False
    with tarfile.open(fileobj=packed, mode="w") as tar:
        for path in paths:
            if len(listed) >= MAX_HASHED_FILES:
                skipped[path.split("/", 1)[0]] += 1
                continue
            entry, text = _read_file(root / path, path, budget)
            if entry is None:
                skipped[path.split("/", 1)[0]] += 1
                continue
            listed.append(entry)
            budget -= entry.get("size", 0) if "sha256" in entry else 0
            if text is None:
                continue
            if len(text) > room:
                full = True
                continue
            room -= len(text)
            info = tarfile.TarInfo(path)
            info.size, info.mode = len(text), entry["mode"]
            tar.addfile(info, io.BytesIO(text))
            entry["stored"] = True
    facts.blobs["untracked.json"] = json.dumps({"files": listed, "not_read": sum(skipped.values())}).encode()
    if any(entry.get("stored") for entry in listed):
        facts.blobs["untracked.tar"] = packed.getvalue()
    if skipped:
        folder, _ = skipped.most_common(1)[0]
        where = f"{folder}/" if (root / folder).is_dir() else folder
        facts.cut(
            "untracked_truncated",
            f"{sum(skipped.values())} of {len(paths)} untracked files were not recorded, mostly {where}; "
            "add it to .gitignore if the benchmark doesn't need it",
        )
    if full:
        facts.cut("untracked_truncated", f"untracked files are over {MAX_STORED // 10**6} MB; some are recorded by hash only")


def _read_file(file: Path, path: str, budget: int) -> tuple[dict | None, bytes | None]:
    """Describe one untracked file. Returns no entry if reading it would pass `budget`, and
    its content only if it is small text that doesn't look secret."""
    entry: dict = {"path": path}
    try:
        info = file.lstat()
        if stat.S_ISLNK(info.st_mode):
            return {**entry, "link": os.readlink(file)}, None
        if stat.S_ISDIR(info.st_mode):
            return {**entry, "kind": "repository"}, None  # git lists a nested repository as a folder
        if not stat.S_ISREG(info.st_mode):
            return {**entry, "kind": "special"}, None  # reading a pipe would hang
        if info.st_size > budget:
            return None, None
        digest, kept = _hash_file(file, budget, keep=MAX_TEXT_FILE)
    except OSError as exc:
        return {**entry, "error": exc.strerror or str(exc)}, None
    entry |= {"size": info.st_size, "mode": stat.S_IMODE(info.st_mode), "sha256": digest}
    if any(_SECRET_FILE.fullmatch(part) for part in path.split("/")) or (kept and _PRIVATE_KEY.search(kept)):
        return {**entry, "secret_like": True}, None
    return entry, None if kept is None or b"\0" in kept[:8192] else kept


def _hash_file(file: Path, limit: int, keep: int = 0) -> tuple[str, bytes | None]:
    """sha256 of at most `limit` bytes, and the content if it is under `keep` bytes."""
    digest, kept, total = hashlib.sha256(), [], 0
    with open(file, "rb") as handle:
        while total < limit and (chunk := handle.read(min(1 << 20, limit - total))):
            digest.update(chunk)
            total += len(chunk)
            if total < keep:
                kept.append(chunk)
    return digest.hexdigest(), b"".join(kept) if total < keep else None


# --- Program, dependencies, machine ------------------------------------------


def _read_program(cwd: Path, program: str, folders: list[Path], environ: Mapping[str, str]) -> dict | None:
    """Hash the benchmark if it lives in a recorded folder. Installed tools are left out."""
    if not program:
        return None
    installed = None if "/" in program else shutil.which(program, path=environ.get("PATH"))
    try:
        file = Path(installed or cwd / Path(program).expanduser()).resolve()
        info = file.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_PROGRAM:
            return None
        home = next((folder for folder in folders if file.is_relative_to(folder)), None)
        if home is None:
            return None
        digest, _ = _hash_file(file, MAX_PROGRAM)
    except (OSError, ValueError, RuntimeError):
        return None
    return {"path": str(file.relative_to(home)), "sha256": digest, "size": info.st_size, "mtime": info.st_mtime}


def _read_deps(cwd: Path, root: Path, facts: Facts) -> dict:
    folders = list(dict.fromkeys([root, cwd]))
    deps: dict = {}
    for folder in folders:
        for pattern in LOCKFILES:
            for file in sorted(folder.glob(pattern)):
                with contextlib.suppress(OSError):
                    if file.is_file():
                        deps.setdefault("lockfiles", {})[os.path.relpath(file, root)] = _hash_file(file, MAX_HASHED_BYTES)[0]
    if any((folder / name).is_file() for folder in folders for name in NATIVE_BUILD_FILES):
        for compiler in ("cc", "c++"):
            try:
                version = _first_line([compiler, "--version"])
            except subprocess.TimeoutExpired:
                facts.warnings.append(f"{compiler} --version took over {VERSION_TIMEOUT} s, so its version was not recorded")
                continue
            if version:
                deps.setdefault("compilers", {})[compiler] = version
    return deps


def _first_line(command: list[str]) -> str | None:
    try:
        done = subprocess.run(
            command, capture_output=True, text=True, errors="replace", timeout=VERSION_TIMEOUT, stdin=subprocess.DEVNULL
        )
    except OSError:
        return None
    return done.stdout.partition("\n")[0].strip() or None if done.returncode == 0 else None


def _read_build_info(command: str, cwd: Path, facts: Facts) -> str:
    """Output of the user's --build-info command, e.g. 'make --dry-run | head'."""
    try:
        done = subprocess.run(
            command, shell=True, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            timeout=GIT_TIMEOUT,
        )  # fmt: skip
    except subprocess.TimeoutExpired:
        facts.cut("build_info_failed", f"--build-info took over {GIT_TIMEOUT} s and was stopped")
        return ""
    if done.returncode != 0:
        facts.cut("build_info_failed", f"--build-info exited with {done.returncode}")
    return done.stdout[:MAX_BUILD_INFO].decode(errors="replace").strip()


def read_machine() -> dict:
    """What has to match for two timings to be comparable, plus how busy the machine was."""
    system = platform.uname()
    facts = {
        "hostname": system.node,
        "os": f"macOS {platform.mac_ver()[0]}" if system.system == "Darwin" else system.system,
        "kernel": system.release,
        "arch": system.machine,
        "cpu": None,
        "cpus": os.cpu_count(),
        "memory_bytes": None,
    }
    with contextlib.suppress(OSError, ValueError):
        facts["memory_bytes"] = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    if system.system == "Darwin":
        with contextlib.suppress(subprocess.TimeoutExpired):
            facts["cpu"] = _first_line(["/usr/sbin/sysctl", "-n", "machdep.cpu.brand_string"])
    else:
        with contextlib.suppress(OSError):
            facts["os"] = platform.freedesktop_os_release().get("PRETTY_NAME", system.system)
        with contextlib.suppress(OSError):
            facts["cpu"] = _cpu_model(Path("/proc/cpuinfo").read_text(errors="replace"))
        with contextlib.suppress(OSError):
            facts["governor"] = Path("/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor").read_text().strip()
    with contextlib.suppress(OSError):
        facts["load_1m"] = round(os.getloadavg()[0], 2)
    return facts


def _cpu_model(cpuinfo: str) -> str | None:
    """x86 names the model. ARM gives only numbers, which still tell two machines apart."""
    fields = dict(re.findall(r"^([^\t:]+?)\s*:\s*(.*)$", cpuinfo, re.MULTILINE))
    if name := fields.get("model name") or fields.get("Model"):
        return name
    if "CPU part" in fields:
        return f"ARM implementer {fields.get('CPU implementer')} part {fields['CPU part']}"
    return None


# --- Running the benchmark ---------------------------------------------------

_RELAYED = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT)
_INTERRUPTS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)  # SIGQUIT only asks a JVM for a thread dump


@dataclass
class Outcome:
    status: str = "completed"  # as in Run.status
    exit_code: int = 0  # as a shell reports it: 128 + N when killed by signal N
    signal: int | None = None  # what killed the program, for exit_like
    wall_seconds: float | None = None
    capture: str = "pipe"  # "pipe" or "pty"
    children: list[str] = field(default_factory=list)  # ids of runs the program started through benchtab
    stdout: str = ""  # for extract(): far more than what is stored
    stderr: str = ""
    blobs: dict[str, bytes] = field(default_factory=dict)
    incomplete: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def nested(self) -> bool:
        """The program called benchtab itself, so its own run is only a group."""
        return bool(self.children)


def launch(command: list[str], run_id: str, *, use_pty: bool = False, environ: Mapping[str, str] = os.environ) -> Outcome:
    """Run the benchmark as if benchtab weren't there, and keep a copy of what it prints.

    Must be called from the main thread, because it handles signals.
    """
    outcome = Outcome()
    sys.stdout.flush()
    sys.stderr.flush()
    pty = None
    if use_pty:
        try:
            pty = _open_pty()
            outcome.capture = "pty"
        except (OSError, termios.error) as exc:
            outcome.warnings.append(f"--pty is not available here ({exc.args[-1]}), so output went through pipes")
    with _nesting_folder(run_id) as folder, _Relay() as relay:
        env = {**environ, ENV_PREFIX + "RUN_ID": run_id, ENV_PREFIX + "RUN_DIR": str(folder)}
        started = time.perf_counter()
        try:
            child = _spawn(command, env, pty[1] if pty else subprocess.PIPE)
        except OSError as exc:
            for fd in pty or ():
                os.close(fd)
            outcome.status = "failed"
            outcome.exit_code, reason = _why_not_started(command[0], env, exc)
            outcome.warnings.append(reason)
            return outcome
        relay.attach(child)

        tapes = {"stdout": _Tape()} if pty else {"stdout": _Tape(), "stderr": _Tape()}
        fds = {pty[0]: 1} if pty else {child.stdout.fileno(): 1, child.stderr.fileno(): 2}
        streams = {fd: (tape, to) for (fd, to), tape in zip(fds.items(), tapes.values(), strict=True)}
        try:
            cut_off = _follow(relay, streams, pty[1] if pty else None)
        finally:
            for pipe in (child.stdout, child.stderr):
                if pipe:
                    pipe.close()
            if pty:
                os.close(pty[0])
        outcome.wall_seconds = relay.ended - started
        with contextlib.suppress(OSError):  # the program may have emptied the temporary folder
            outcome.children = sorted(file.name for file in folder.iterdir() if file.name != _LOCK)

    code = child.returncode
    outcome.signal = -code if code < 0 else None
    outcome.exit_code = 128 - code if code < 0 else code
    if outcome.signal in _RELAYED or any(s in _INTERRUPTS for s in relay.received):
        outcome.status = "interrupted"
    elif code:
        outcome.status = "failed"
    if cut_off:
        outcome.warnings.append(
            f"something {command[0]} started is still running and holds its output open. benchtab stopped reading, "
            "so that process may stop when it next prints; send its output to a file to avoid this"
        )
    outcome.stdout, outcome.stderr = tapes["stdout"].text(), tapes["stderr"].text() if "stderr" in tapes else ""
    outcome.blobs = {name: tape.stored() for name, tape in tapes.items()}
    if any(tape.size > STORED_HEAD + STORED_TAIL for tape in tapes.values()):
        outcome.incomplete.append("output_truncated")
    if any(tape.size > STORED_HEAD + READ_TAIL for tape in tapes.values()):
        outcome.incomplete.append("metrics_truncated")
        outcome.warnings.append(
            f"the output is very long: only the first {STORED_HEAD // 10**6} MB and "
            f"last {READ_TAIL // 10**6} MB were searched for metrics"
        )
    return outcome


@contextlib.contextmanager
def hold_signals() -> Iterator[list[int]]:
    """Keep a second Ctrl-C from losing a run that is being saved. Yields the signals that
    came in meanwhile, so the caller can act on them afterwards."""
    held: list[int] = []

    def hold(number: int, _frame) -> None:
        held.append(number)  # first, because another signal can interrupt the line below
        if len(held) == 1:
            with contextlib.suppress(OSError):
                os.write(2, f"{NAME}: saving the run, one moment\n".encode())

    old = {n: signal.signal(n, hold) for n in _INTERRUPTS if signal.getsignal(n) != signal.SIG_IGN}
    try:
        yield held
    finally:
        for number, handler in old.items():
            signal.signal(number, handler)


def exit_like(outcome: Outcome) -> NoReturn:
    """End benchtab the way the program ended.

    After Ctrl-C a shell stops its loop only if the command died from the signal. With a
    plain exit(130), `for t in 1 2 4; do benchtab run ...; done` would carry on.
    """
    with contextlib.suppress(OSError):
        sys.stdout.flush()
        sys.stderr.flush()
    if outcome.signal in _INTERRUPTS:
        signal.signal(outcome.signal, signal.SIG_DFL)
        os.kill(os.getpid(), outcome.signal)
    sys.exit(outcome.exit_code)


def _spawn(command: list[str], env: Mapping[str, str], out: int) -> subprocess.Popen:
    """Start the program in our own process group and with our own stdin, so that Ctrl-C,
    Ctrl-Z and typed input reach it as usual."""
    err = subprocess.STDOUT if out != subprocess.PIPE else out
    try:
        return subprocess.Popen(command, stdout=out, stderr=err, env=env, bufsize=0)
    except OSError as exc:
        script = shutil.which(command[0], path=env.get("PATH"))
        if exc.errno != errno.ENOEXEC or not script or _is_binary(script):
            raise
    # A script without a #! line. Shells run those themselves, so we do too.
    return subprocess.Popen(["/bin/sh", script, *command[1:]], stdout=out, stderr=err, env=env, bufsize=0)


def _is_binary(path: str) -> bool:
    with open(path, "rb") as file:
        return b"\0" in file.read(4096)


def _why_not_started(program: str, env: Mapping[str, str], exc: OSError) -> tuple[int, str]:
    """The exit code a shell would give, and one line for the user."""
    if exc.errno == errno.ENOENT:
        if shutil.which(program, path=env.get("PATH")):
            return 127, f"{program}: the interpreter in its first line (#!) was not found"
        return 127, f"{program}: command not found"
    return 126, f"{program}: could not be started ({exc.strerror})"


def _open_pty() -> tuple[int, int]:
    """A terminal for the program to print to: (our end, its end)."""
    ours, its = os.openpty()
    try:
        settings = termios.tcgetattr(its)
        settings[1] &= ~termios.OPOST  # else every \n is stored as \r\n
        termios.tcsetattr(its, termios.TCSANOW, settings)
        for fd in (1, 2, 0):
            with contextlib.suppress(OSError):
                columns, rows = os.get_terminal_size(fd)
                termios.tcsetwinsize(its, (rows, columns))
                break
    except (OSError, termios.error):
        os.close(ours)
        os.close(its)
        raise
    return ours, its


class _Relay:
    """Catches the signals that would stop benchtab and passes them to the program, so
    benchtab outlives it and can save the run."""

    def __enter__(self) -> "_Relay":
        self.child: subprocess.Popen | None = None
        self.received: list[int] = []
        self.ended: float | None = None  # when the program exited
        # Python writes a byte to `woken` at every signal, which ends the wait in _follow.
        self.wakeup, self.woken = os.pipe()
        os.set_blocking(self.wakeup, False)
        os.set_blocking(self.woken, False)
        self.old_wakeup = signal.set_wakeup_fd(self.woken, warn_on_full_buffer=False)
        self.old = {signal.SIGCHLD: signal.signal(signal.SIGCHLD, self._check_exit)}
        for number in _RELAYED:
            if signal.getsignal(number) != signal.SIG_IGN:  # nohup and background jobs ignore some; keep that
                self.old[number] = signal.signal(number, self._handle)
        return self

    def __exit__(self, *_) -> None:
        for number, handler in self.old.items():
            signal.signal(number, handler)
        signal.set_wakeup_fd(self.old_wakeup)
        os.close(self.wakeup)
        os.close(self.woken)

    def attach(self, child: subprocess.Popen) -> None:
        early, self.child = list(self.received), child
        for number in early:  # arrived while the program was starting, so it may have missed them
            child.send_signal(number)
        self._check_exit()

    def _check_exit(self, *_) -> None:
        # Done in the handler, so the time is right even while we are stuck printing to a paused `less`.
        if self.child and self.ended is None and self.child.poll() is not None:
            self.ended = time.perf_counter()

    def _handle(self, number: int, _frame) -> None:
        self.received.append(number)
        # Ctrl-C reaches every process in the foreground group, so the program already has
        # it. A second copy would make many programs skip their clean shutdown. SIGHUP is not
        # like that: when a terminal closes, only its first program is told, and on macOS
        # opening /dev/tty would then wait forever.
        if self.child and (number in (signal.SIGTERM, signal.SIGHUP) or not _in_foreground()):
            self.child.send_signal(number)


def _in_foreground() -> bool:
    """Do Ctrl-C and friends reach us from a terminal?"""
    try:
        terminal = os.open("/dev/tty", os.O_RDONLY | os.O_NOCTTY)
    except OSError:
        return False
    try:
        return os.tcgetpgrp(terminal) == os.getpgrp()
    except OSError:
        return False
    finally:
        os.close(terminal)


class _Tape:
    """Everything a stream printed, up to a limit: its start and a long end."""

    def __init__(self):
        self.size = 0
        self.head = bytearray()
        self.tail = bytearray()

    def add(self, data: bytes) -> None:
        self.size += len(data)
        room = STORED_HEAD - len(self.head)
        if room > 0:
            self.head += data[:room]
            data = data[room:]
        self.tail += data
        if len(self.tail) > READ_TAIL * 1.25:  # trimming at every read would be slow
            del self.tail[:-READ_TAIL]

    def _joined(self, limit: int, note: str) -> bytes:
        if self.size <= len(self.head) + limit:
            return bytes(self.head + self.tail)
        left_out = self.size - len(self.head) - limit
        return bytes(self.head) + note.format(left_out).encode() + bytes(self.tail[-limit:])

    def stored(self) -> bytes:
        return self._joined(STORED_TAIL, f"\n[{NAME}: {{}} bytes left out here]\n")

    def text(self) -> str:
        return self._joined(READ_TAIL, "\n").decode(errors="replace")


def _follow(relay: _Relay, streams: dict[int, tuple[_Tape, int]], its_end: int | None) -> bool:
    """Copy output until the program has exited and everything it printed is read.

    Returns whether another process still held the output open. `its_end` is the program's
    end of the pty. We keep it open until the output is read, because macOS throws unread
    output away when the last one closes.
    """
    reading, listening = set(streams), {to for _, to in streams.values()}
    waited = late = unheard = 0
    with selectors.DefaultSelector() as selector:
        for fd in (relay.wakeup, *streams):
            selector.register(fd, selectors.EVENT_READ)
        while reading or relay.ended is None:
            ended, before = relay.ended, time.perf_counter()
            ready = selector.select(None if ended is None else QUIET)
            waited += time.perf_counter() - before if ended else 0
            for key, _ in ready:
                if key.fd == relay.wakeup:
                    with contextlib.suppress(BlockingIOError):
                        os.read(relay.wakeup, 4096)
                    continue
                tape, to = streams[key.fd]
                if data := _read(key.fd):
                    tape.add(data)
                    late += len(data) if ended else 0
                    if to in listening and not _pass_on(to, data):
                        listening.discard(to)  # e.g. `| head` has gone; the run still counts
                    unheard += 0 if to in listening else len(data)
                    if unheard > MAX_UNHEARD:  # it may never end by itself: close the pipe, as `head` did
                        selector.unregister(key.fd)
                        reading.discard(key.fd)
                        with open(os.devnull) as nothing:
                            os.dup2(nothing.fileno(), key.fd)  # not close(): the caller does that
                else:
                    selector.unregister(key.fd)
                    reading.discard(key.fd)
            if ended and reading and (not ready or waited > MAX_DRAIN or late > MAX_LATE):
                if its_end is None:
                    return True
                os.close(its_end)
                its_end = None
    if its_end is not None:
        os.close(its_end)
    return False


def _read(fd: int) -> bytes:
    try:
        return os.read(fd, 65536)
    except OSError as exc:
        if exc.errno == errno.EIO:  # how Linux reports the end of a pty
            return b""
        raise


def _pass_on(fd: int, data: bytes) -> bool:
    """Print to our own stdout or stderr. False if nobody is there to read it."""
    left = memoryview(data)
    while left:
        try:
            left = left[os.write(fd, left) :]
        except BlockingIOError:
            with selectors.DefaultSelector() as selector:
                selector.register(fd, selectors.EVENT_WRITE)
                selector.select()
        except OSError:
            return False
    return True


# --- Runs inside runs --------------------------------------------------------

_LOCK = "lock"


@contextlib.contextmanager
def _nesting_folder(run_id: str) -> Iterator[Path]:
    """Where benchtab runs started by this program leave their id. The lock lasts as long
    as we do, so a shell that outlives this run can't link later runs to it."""
    try:
        made = tempfile.TemporaryDirectory(prefix=f"{NAME}-", ignore_cleanup_errors=True)
        lock = open(Path(made.name) / _LOCK, "w")
        fcntl.flock(lock, fcntl.LOCK_EX)
    except OSError as exc:
        raise CaptureError(f"could not create a temporary folder: {exc.strerror}") from exc
    with made as folder, lock:
        yield Path(folder)


def join_parent(run_id: str, environ: Mapping[str, str] = os.environ) -> str | None:
    """The id of the run this one was started from, if that run is still going. Tells it
    that it has a child, so it won't store the child's numbers as its own."""
    parent, folder = environ.get(ENV_PREFIX + "RUN_ID"), environ.get(ENV_PREFIX + "RUN_DIR")
    if not parent or not folder:
        return None
    try:
        with open(Path(folder) / _LOCK) as lock:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return None  # nobody holds it: that run was killed
    except BlockingIOError:
        (Path(folder) / run_id).touch()
        return parent
    except OSError:
        return None
