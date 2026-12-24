"""Owns everything benchtab keeps on disk. No other module knows the layout.

    <store>/
      runs/<id>/run.json        facts, params and metrics: all that `ls` reads
      runs/<id>/<blob>.gz       stdout, stderr, diff, untracked files, environment
      runs/.tmp-*               a run being written
      trash/<id>/               runs removed with `rm`, until `gc --trash`
      aliases.json, settings.json, lock

A run is written to a temporary folder and renamed into place, so readers see a whole
run or none, and parallel writers never touch the same files.
"""

import fcntl
import gzip
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, fields, replace
from pathlib import Path

from . import ENV_PREFIX, NON_GIT_STORE_DIRNAME, SCHEMA_VERSION, STORE_DIRNAME
from .parse import scrub

OUTPUT_BLOBS = ("stdout", "stderr")  # the only blobs `gc --older-than` may delete
_BLOB = re.compile(r"stdout|stderr|diff(\.[\w-]+)?|untracked\.(json|tar)")  # diff.<name>: an extra --repo
ENV_BLOB = "env.json"
STALE_TMP_SECONDS = 3600

_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"  # Crockford base32: no I, L, O, U
_ID = re.compile(rf"[0-7][{_ALPHABET}]{{25}}")


class StoreError(Exception):
    """A storage problem with a message fit to print as one line."""


# --- Run ids -----------------------------------------------------------------


def new_run_id(now: float | None = None) -> str:
    """A ULID: 48 bits of milliseconds, then 80 random bits, so ids sort by time."""
    ms = int((time.time() if now is None else now) * 1000)
    n = (ms << 80) | secrets.randbits(80)
    return "".join(_ALPHABET[(n >> shift) & 31] for shift in range(125, -1, -5))


def is_run_id(text: str) -> bool:
    return bool(_ID.fullmatch(text))


def run_time(run_id: str) -> float:
    """When the run started, in epoch seconds, read from its id."""
    ms = 0
    for char in run_id[:10]:
        ms = ms * 32 + _ALPHABET.index(char)
    return ms / 1000


def short_id(run_id: str) -> str:
    """The random end of an id. The start is a timestamp, the same for a whole sweep."""
    return run_id[-6:].lower()


# --- The run record ----------------------------------------------------------


@dataclass
class Metric:
    """A number exactly as the program printed it. Units convert only for display."""

    value: float
    unit: str | None = None
    count: int = 1


@dataclass
class Run:
    id: str = field(default_factory=new_run_id)
    schema_version: int = SCHEMA_VERSION
    kind: str = "run"  # "run", or "group" for a run that only contains other runs
    source: str = "run"  # "run" or "import"
    parent: str | None = None
    status: str = "completed"  # "completed", "failed" or "interrupted"
    exit_code: int | None = None
    wall_seconds: float | None = None
    program: str = ""
    command: list[str] = field(default_factory=list)
    params: dict[str, str] = field(default_factory=dict)
    metrics: dict[str, Metric] = field(default_factory=dict)
    note: str = ""
    capture: str = "pipe"  # "pipe" or "pty"
    capture_incomplete: list[str] = field(default_factory=list)  # reasons
    machine: dict = field(default_factory=dict)
    code: dict = field(default_factory=dict)
    deps: dict = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict) -> "Run":
        """Build a run from run.json. Unknown fields are ignored, missing ones defaulted."""
        if not isinstance(data, dict):
            raise ValueError("not a JSON object")
        version = data.get("schema_version")
        if version != SCHEMA_VERSION:
            raise ValueError(f"written by another benchtab version (schema {version})")
        for name, kind in (("params", dict), ("metrics", dict), ("command", list), ("machine", dict), ("code", dict), ("deps", dict)):
            if not isinstance(data.get(name, kind()), kind):
                raise ValueError(f"bad {name}")
        known = {f.name: data[f.name] for f in fields(cls) if f.name in data}
        try:
            known["metrics"] = {
                name: Metric(m["value"], m.get("unit"), m.get("count", 1))
                for name, m in data.get("metrics", {}).items()
            }
        except (KeyError, TypeError, AttributeError):
            raise ValueError("bad metrics") from None
        return cls(**known)


# --- Where the store is ------------------------------------------------------


def find_store(explicit: str | os.PathLike | None = None, cwd: Path | None = None) -> tuple[Path, str | None]:
    """Return the store folder and an optional warning. Creates nothing.

    Order: --dir, BENCHTAB_DIR, the repository's shared git folder (the same for every
    worktree and subfolder), the nearest .benchtab in a parent folder, then here.
    """
    cwd = Path.cwd() if cwd is None else Path(cwd)
    chosen = explicit or os.environ.get(ENV_PREFIX + "DIR")
    if chosen:
        return (cwd / Path(chosen).expanduser()).resolve(), None

    common, warning = git_folder(cwd, "--git-common-dir")
    if common:
        return common / STORE_DIRNAME, None
    for folder in (cwd, *cwd.resolve().parents):
        if (folder / NON_GIT_STORE_DIRNAME).is_dir():
            return (folder / NON_GIT_STORE_DIRNAME).resolve(), warning
    return (cwd / NON_GIT_STORE_DIRNAME).resolve(), warning


def git_folder(cwd: Path, which: str, env: Mapping[str, str] | None = None) -> tuple[Path | None, str | None]:
    """Ask git for `--git-common-dir` or `--show-toplevel`. Also returns a warning if git
    is missing or the repository is broken, but not for a plain folder."""
    try:
        done = subprocess.run(
            ["git", "rev-parse", which],
            cwd=cwd,
            capture_output=True,
            encoding=sys.getfilesystemencoding(),
            errors="surrogateescape",
            env={**(os.environ if env is None else env), "LC_ALL": "C"},
        )
    except FileNotFoundError:
        return None, "git was not found, so runs are stored without a code version"
    if done.returncode == 0:
        return (cwd / done.stdout.rstrip("\n")).resolve(), None
    if "not a git repository (or any" in done.stderr:  # other failures mean a broken repository
        damaged = next((f / ".git" for f in (cwd, *cwd.resolve().parents) if (f / ".git").exists()), None)
        return None, f"{damaged} exists, but git does not recognize it as a repository" if damaged else None
    reason = (done.stderr.strip().splitlines() or ["unknown error"])[0]
    return None, f"git could not read this repository ({reason})"


# --- The store ---------------------------------------------------------------


class Store:
    def __init__(self, path: str | os.PathLike):
        self.path = Path(path)
        self.runs = self.path / "runs"
        self.trash = self.path / "trash"

    # Writing

    def check_writable(self) -> None:
        """Called before a benchmark starts, so a full or read-only disk shows now and not
        after hours of work."""
        try:
            self.runs.mkdir(parents=True, exist_ok=True)
            tempfile.TemporaryFile(dir=self.runs).close()
        except OSError as exc:
            raise StoreError(f"can't store runs in {self.path} ({exc.strerror}); choose another folder with --dir") from exc

    def save(self, run: Run, blobs: Mapping[str, bytes] | None = None, env: Mapping[str, str] | None = None) -> Path:
        """Redact and write one run. Either the whole run appears or nothing does."""
        blobs = dict(blobs or {})
        if unknown := sorted(name for name in blobs if not _BLOB.fullmatch(name)):
            raise ValueError(f"unknown blobs: {unknown}")
        if not _ID.fullmatch(run.id):
            raise ValueError(f"bad run id: {run.id!r}")
        run, clean_env = scrub(run, dict(env or {}), self.load_settings().get("redact", []))
        if clean_env:
            blobs[ENV_BLOB] = _to_json(clean_env)

        final = self.runs / run.id
        tmp = None
        try:
            self.runs.mkdir(parents=True, exist_ok=True)
            self._sweep_stale_tmp()
            tmp = Path(tempfile.mkdtemp(prefix=".tmp-", dir=self.runs))  # private: output may hold secrets
            for name, data in blobs.items():
                _write_synced(tmp / f"{name}.gz", gzip.compress(data, compresslevel=6))
            _write_synced(tmp / "run.json", _to_json(asdict(run)))
            _sync_dir(tmp)
            os.rename(tmp, final)
            _sync_dir(self.runs)
        except OSError as exc:
            if tmp:
                shutil.rmtree(tmp, ignore_errors=True)
            raise StoreError(f"could not save the run in {self.runs}: {exc.strerror or exc}") from exc
        return final

    def set_note(self, run_id: str, note: str) -> None:
        """Replace a run's note. Everything else in its run.json stays as it was."""
        run = replace(self.load(run_id), note=note)  # refuses a damaged run
        path = self.runs / run_id / "run.json"
        with self._locked():
            data = json.loads(path.read_bytes())
            data["note"] = scrub(run, {}, self.load_settings().get("redact", []))[0].note
            fresh = path.with_name(".run.json-new")
            try:
                _write_synced(fresh, _to_json(data))
                os.replace(fresh, path)
            except OSError as exc:
                raise StoreError(f"could not change run {short_id(run_id)}: {exc.strerror}") from exc

    def _sweep_stale_tmp(self) -> None:
        """Remove folders left by a benchtab that was killed while saving."""
        for tmp in self.runs.glob(".tmp-*"):
            try:
                if time.time() - tmp.stat().st_mtime > STALE_TMP_SECONDS:
                    shutil.rmtree(tmp, ignore_errors=True)
            except FileNotFoundError:
                pass  # another process finished or removed it

    # Reading

    def ids(self) -> list[str]:
        """Run ids, oldest first."""
        return _ids_in(self.runs)

    def trashed_ids(self) -> list[str]:
        return _ids_in(self.trash)

    def load(self, run_id: str) -> Run:
        try:
            run = Run.from_dict(json.loads((self.runs / run_id / "run.json").read_bytes()))
        except FileNotFoundError:
            raise StoreError(f"run {short_id(run_id)} has no run.json") from None
        except OSError as exc:
            raise StoreError(f"run {short_id(run_id)} could not be read: {exc.strerror}") from exc
        except ValueError as exc:  # includes invalid JSON and invalid UTF-8
            raise StoreError(f"run {short_id(run_id)} could not be read: {exc}") from exc
        if run.id != run_id:
            raise StoreError(f"run {short_id(run_id)} could not be read: its folder and id differ")
        return run

    def iter_runs(self, warn: Callable[[str], None]) -> Iterator[Run]:
        """Every readable run, oldest first. Unreadable ones are reported and skipped."""
        for run_id in self.ids():
            try:
                yield self.load(run_id)
            except StoreError as exc:
                if (self.runs / run_id).exists():  # else removed while we were reading
                    warn(f"skipped: {exc}")

    def read_blob(self, run_id: str, name: str) -> bytes | None:
        """A stored blob, or None if it was never captured or `gc` dropped it."""
        try:
            return gzip.decompress((self.runs / run_id / f"{name}.gz").read_bytes())
        except FileNotFoundError:
            return None
        except (OSError, EOFError) as exc:
            raise StoreError(f"{name} of run {short_id(run_id)} could not be read: {exc}") from exc

    def resolve(self, ref: str, trashed: bool = False) -> str:
        """Turn `last`, `last~2`, or either end of an id into a full run id."""
        ids = self.trashed_ids() if trashed else self.ids()
        place = "the trash" if trashed else "this store"
        if m := re.fullmatch(r"last(?:~(\d+))?", ref):
            back = int(m[1] or 0)
            if back >= len(ids):
                raise StoreError(f"no run matches {ref}: {place} has {len(ids)}")
            return ids[-1 - back]
        key = ref.upper()
        found = [i for i in ids if key and (i.startswith(key) or i.endswith(key))]
        if len(found) == 1:
            return found[0]
        if not found:
            raise StoreError(f"no run matches {ref!r} in {place}")
        shown = ", ".join(short_id(i) for i in found[:5])
        raise StoreError(f"{ref!r} matches {len(found)} runs ({shown}{', ...' if len(found) > 5 else ''})")

    # Removing and cleaning up

    def remove(self, run_id: str) -> None:
        """Move a run to the trash. `restore` undoes it."""
        self._move(run_id, self.runs, self.trash)

    def restore(self, run_id: str) -> None:
        self._move(run_id, self.trash, self.runs)

    def _move(self, run_id: str, source: Path, target: Path) -> None:
        if not _ID.fullmatch(run_id):
            raise ValueError(f"bad run id: {run_id!r}")
        try:
            target.mkdir(parents=True, exist_ok=True)
            os.rename(source / run_id, target / run_id)
        except OSError as exc:
            raise StoreError(f"could not move run {short_id(run_id)}: {exc.strerror}") from exc

    def trash_sizes(self) -> dict[str, int]:
        """What `gc --trash` would delete: run id to bytes."""
        return {i: _tree_size(self.trash / i) for i in self.trashed_ids()}

    def empty_trash(self, run_ids: Iterable[str]) -> None:
        """Permanently delete exactly these trashed runs: the ones the user confirmed."""
        present = set(self.trashed_ids())
        for run_id in run_ids:
            if run_id in present:
                try:
                    shutil.rmtree(self.trash / run_id)
                except OSError as exc:
                    raise StoreError(f"could not delete run {short_id(run_id)}: {exc.strerror}") from exc

    def old_output_sizes(self, older_than_seconds: float, now: float | None = None) -> dict[str, int]:
        """What `gc --older-than` would delete: run id to bytes of stored output."""
        cutoff = (time.time() if now is None else now) - older_than_seconds
        sizes = {i: sum(_size(p) for p in self._output_files(i)) for i in self.ids() if run_time(i) < cutoff}
        return {i: size for i, size in sizes.items() if size}

    def drop_output(self, run_ids: Iterable[str]) -> None:
        """Permanently delete stored stdout and stderr. Params, metrics and code stay."""
        present = set(self.ids())
        for run_id in run_ids:
            if run_id in present:
                for path in self._output_files(run_id):
                    try:
                        path.unlink(missing_ok=True)
                    except OSError as exc:
                        raise StoreError(f"could not delete {path.name}: {exc.strerror}") from exc

    def _output_files(self, run_id: str) -> list[Path]:
        return [self.runs / run_id / f"{name}.gz" for name in OUTPUT_BLOBS]

    def size(self) -> int:
        """Bytes used by the whole store, trash included."""
        return _tree_size(self.path)

    # Shared files: the only ones more than one process may change

    def load_aliases(self) -> dict[str, str]:
        return self._read_shared("aliases.json")

    def update_aliases(self, changes: Mapping[str, str]) -> None:
        with self._locked():
            self._write_shared("aliases.json", {**self.load_aliases(), **changes})

    def load_settings(self) -> dict:
        return self._read_shared("settings.json")

    def add_redactions(self, names: Iterable[str]) -> None:
        """Remember `--redact` names for every later run."""
        with self._locked():
            settings = self.load_settings()
            settings["redact"] = sorted({*settings.get("redact", []), *names})
            self._write_shared("settings.json", settings)

    def _read_shared(self, name: str) -> dict:
        """Read a shared file. A damaged one stops us: ignoring it could leak a secret
        (settings) or split a column (aliases), and the next update would erase it."""
        path = self.path / name
        try:
            data = json.loads(path.read_bytes())
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            raise StoreError(f"{path} could not be read ({exc}); fix or delete it") from exc
        if not isinstance(data, dict):
            raise StoreError(f"{path} is not a JSON object; fix or delete it")
        return data

    def _write_shared(self, name: str, data: dict) -> None:
        fd, tmp = tempfile.mkstemp(prefix=f".{name}-", dir=self.path)
        os.close(fd)
        try:
            _write_synced(Path(tmp), _to_json(data))
            os.replace(tmp, self.path / name)
        except OSError as exc:
            Path(tmp).unlink(missing_ok=True)
            raise StoreError(f"could not write {self.path / name}: {exc.strerror}") from exc

    @contextmanager
    def _locked(self) -> Iterator[None]:
        """Hold the store lock across read, change and write, so no update is lost."""
        try:
            self.path.mkdir(parents=True, exist_ok=True)
            handle = open(self.path / "lock", "a")
        except OSError as exc:
            raise StoreError(f"could not open the lock in {self.path}: {exc.strerror}") from exc
        with handle:  # closing the file releases the lock
            try:
                fcntl.flock(handle, fcntl.LOCK_EX)
            except OSError as exc:
                raise StoreError(f"could not lock {self.path}: {exc.strerror}") from exc
            yield


# --- File helpers ------------------------------------------------------------


def _ids_in(folder: Path) -> list[str]:
    try:
        return sorted(name for name in os.listdir(folder) if _ID.fullmatch(name))
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise StoreError(f"could not read {folder}: {exc.strerror}") from exc


def _to_json(data) -> bytes:
    return (json.dumps(data, indent=1) + "\n").encode()


def _write_synced(path: Path, data: bytes) -> None:
    with open(path, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())


def _sync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _tree_size(folder: Path) -> int:
    return sum(_size(Path(root) / name) for root, _, names in os.walk(folder) for name in names)
