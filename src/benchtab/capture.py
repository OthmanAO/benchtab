"""Gathers the facts around a run: code version, machine, dependencies and environment.

    gather() -> git state   commit, diff of tracked changes, untracked files
             -> program     hash of the benchmark itself, when it is built locally
             -> machine, lockfiles, compiler, allowed environment variables

It runs before the benchmark starts, so its cost is bounded: every cap below marks the
run as incomplete instead of making the user wait. A fact that can't be read becomes a
warning and never stops the run.
"""

import contextlib
import hashlib
import io
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import tarfile
import threading
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from . import ENV_PREFIX
from .store import git_folder

MAX_STORED = 10_000_000  # bytes of diffs and untracked text kept per run
MAX_TEXT_FILE = 1_000_000  # larger untracked files are recorded by hash only
MAX_HASHED_FILES = 2_000
MAX_HASHED_BYTES = 200_000_000
MAX_PROGRAM = 1_000_000_000
MAX_BUILD_INFO = 10_000
GIT_TIMEOUT = 30  # seconds
VERSION_TIMEOUT = 10  # seconds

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
