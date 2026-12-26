"""Reads the settings in config files named on the command line: `fio job.fio` gives the
parameters `cfg.bs`, `cfg.iodepth`, ...

    find      which arguments are config files (not the files a program writes to)
    parse     by extension: JSON, TOML, YAML, INI-like, Java properties
    flatten   sections and nesting become dotted names

A file passed as standard input, as in `duckdb < q.sql`, is recorded by its name and hash.
A file that can't be read is recorded by its hash with one warning. Nothing here may stop
the benchmark.
"""

import fcntl
import hashlib
import json
import os
import re
import stat
import tomllib
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

from .parse import CONFIG_PREFIX, REDACTED, normalize_name

MAX_FILE = 1_000_000  # bytes; larger files are data, not settings
MAX_FILES = 10
MAX_KEYS = 200  # per file
MAX_VALUE = 200  # characters
MAX_DEPTH = 8
MAX_STDIN = 100_000_000  # bytes to hash; takes about 0.1 s

EXTENSIONS = {".json", ".toml", ".yaml", ".yml", ".ini", ".cfg", ".conf", ".fio", ".properties"}

# Flags whose file has no known extension, by program. Such files are read as properties.
_YCSB = frozenset({"P"})
CONFIG_FLAGS = {"ycsb": _YCSB, "ycsb.sh": _YCSB, "site.ycsb.Client": _YCSB}

# A file named by one of these is written, not read. An old one must not count as settings.
_OUTPUT = re.compile(r"(^|_)(o|out|output|outfile|results?|export|exportfile|report|log|logfile|save|dump)(_|$)")

# Names that mean a password in a config file, though not on a command line.
_PASSWORD = {"pass", "pwd"}


@dataclass
class Settings:
    params: dict[str, str] = field(default_factory=dict)
    files: dict[str, dict] = field(default_factory=dict)  # as typed -> {"sha256": ...}
    warnings: list[str] = field(default_factory=list)
    incomplete: bool = False
    _stats: dict[str, tuple] = field(default_factory=dict)
    _names: dict[str, list[str]] = field(default_factory=dict)  # as typed -> its params

    def drop_changed(self) -> list[str]:
        """Forget files that changed while the program ran: it wrote them, so they aren't
        its settings. Returns the parameters to remove."""
        dropped = []
        for name, before in self._stats.items():
            if file_state(name) not in (before, None):  # None: it was a temporary file
                dropped += self._names.pop(name, [])
                self.files.pop(name, None)
        return dropped


def read_settings(args: list[str], program: str, config_flags: Iterable[str] = ()) -> Settings:
    """Read the config files among a program's own arguments. Paths are relative to the
    current folder, as they are for the program."""
    found = Settings()
    flags = CONFIG_FLAGS.get(program.rsplit("/", 1)[-1], frozenset()) | {f.lstrip("-") for f in config_flags}
    each: dict[str, dict[str, str]] = {}
    for name, kind in _find(args, flags):
        if len(found.files) == MAX_FILES:
            found.warnings.append(f"only the first {MAX_FILES} config files were read")
            found.incomplete = True
            break
        try:
            before = file_state(name)
            data = Path(name).read_bytes()
        except OSError:
            continue  # the program will complain itself, if it needs the file
        found.files[name] = {"sha256": hashlib.sha256(data).hexdigest()}
        found._stats[name] = before
        try:
            leaves = _flatten(_parse(data.decode("utf-8-sig"), kind))
            values: dict[str, str] = {}
            for key, value in leaves:
                if len(values) == MAX_KEYS and key not in values:
                    found.warnings.append(f"{name} has more than {MAX_KEYS} settings; only the first {MAX_KEYS} were recorded")
                    found.incomplete = True
                    break
                values[key] = value
        except _NoYaml:
            found.warnings.append(f"{name} was not read, because YAML needs PyYAML next to benchtab; only its hash was recorded")
            continue
        except (ValueError, RecursionError) as exc:
            reason = str(exc).splitlines()[0][:120] if str(exc) else type(exc).__name__
            found.warnings.append(f"the settings in {name} could not be read ({reason}); only its hash was recorded")
            continue
        each[name] = _without_shared_section(values)

    names = [key for values in each.values() for key in values]
    stems: dict[str, None] = {}
    for name, values in each.items():
        prefix = CONFIG_PREFIX
        if len(names) != len(set(names)):  # two files share a name, so every name says its file
            stem = base = normalize_name(Path(name).stem) or "file"
            count = 1
            while stem in stems:
                count += 1
                stem = f"{base}_{count}"
            stems[stem] = None
            prefix += f"{stem}."
        found._names[name] = [prefix + key for key in values]
        found.params |= {prefix + key: value for key, value in values.items()}
    return found


def read_stdin() -> tuple[str, str | None] | None:
    """The name and hash of the file that is our standard input, and so the program's.
    Nothing is taken from it: the program still reads all of it."""
    try:
        info = os.fstat(0)
        # Somewhere in the middle, it is the list a `while read` loop around us works through.
        if not stat.S_ISREG(info.st_mode) or os.lseek(0, 0, os.SEEK_CUR):
            return None
        digest, at = hashlib.sha256(), 0
        while info.st_size <= MAX_STDIN and (data := os.pread(0, 1 << 20, at)):
            digest.update(data)
            at += len(data)
        name = "(inline)"  # the shell's own temporary file for `<< EOF`
        if info.st_nlink:
            if hasattr(fcntl, "F_GETPATH"):
                name = os.fsdecode(fcntl.fcntl(0, fcntl.F_GETPATH, bytes(1024)).rstrip(b"\0"))
            else:
                name = os.readlink("/proc/self/fd/0")
            here = os.path.realpath(os.curdir)
            name = os.path.relpath(name, here) if name.startswith(here + "/") else name
        return name, digest.hexdigest() if info.st_size <= MAX_STDIN else None
    except (OSError, ValueError):
        return None


def file_state(name: str) -> tuple | None:
    """Changes whenever the file is written. None if there is no such file."""
    try:
        info = os.stat(name)
    except OSError:
        return None
    return info.st_ino, info.st_size, info.st_mtime_ns


# --- Which arguments are config files ----------------------------------------


def _find(args: list[str], flags: Iterable[str]) -> Iterator[tuple[str, str]]:
    """Yields each file with its kind: an extension."""
    flag = ""
    for token in args:
        name, eq, value = token.partition("=")
        if token.startswith("-") or eq:
            key, path = name.lstrip("-"), value
            if not eq:
                flag = key
                continue
        else:
            key, path = flag, token
        flag = ""
        if not path or _OUTPUT.search(normalize_name(key).lower()):
            continue
        extension = os.path.splitext(path)[1].lower()
        if extension not in EXTENSIONS:
            if key not in flags:
                continue
            extension = ".properties"
        try:
            info = os.stat(path)
        except (OSError, ValueError):
            continue
        if stat.S_ISREG(info.st_mode) and info.st_size <= MAX_FILE:
            yield path, extension


# --- Formats -----------------------------------------------------------------


class _NoYaml(Exception):
    pass


def _parse(text: str, kind: str):
    if kind == ".json":
        return json.loads(text)
    if kind == ".toml":
        return tomllib.loads(text)
    if kind == ".properties":
        return _properties(text)
    if kind not in (".yaml", ".yml"):
        return _ini(text, kind)
    try:
        import yaml
    except ImportError:
        raise _NoYaml from None
    try:
        return yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ValueError(str(exc)) from exc


def _ini(text: str, kind: str) -> dict:
    """INI and its relatives: fio jobs (flags without a value), redis.conf (`name value`),
    postgresql.conf (no sections, comments after a value)."""
    top: dict = {}
    section = top
    # `bind 127.0.0.1 ::1` is a name and its value, so only other files may have spaces in names.
    name = r"[\w.\-/]+" if kind == ".conf" else r"[^=:]+?"
    pair, flag = re.compile(rf"({name})\s*[=:]\s*(.*)"), re.compile(r"[\w.\-/]+")
    for number, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line[0] in "#;!":
            continue
        if m := re.fullmatch(r"\[([^\]]+)\]\s*(?:[#;].*)?", line):
            section = top.setdefault(f"[{m[1].strip()}]", {})
            continue
        if flag.fullmatch(line):
            _put(section, line, "true")
            continue
        m = pair.fullmatch(line) or (kind == ".conf" and re.fullmatch(r"([A-Za-z][\w.\-]*)\s+(.*)", line))
        if not m:
            raise ValueError(f"line {number} is not a setting")
        _put(section, m[1], _unquote(m[2]))
    return top


def _unquote(value: str) -> str:
    if m := re.fullmatch(r"""(["'])(.*?)\1\s*(?:[#;].*)?""", value):
        return m[2]
    return re.sub(r"(^|\s+)[#;].*", "", value)


def _properties(text: str) -> dict:
    settings: dict = {}
    text = re.sub(r"(?m)^[ \t]*[#!].*$", "", text)
    text = re.sub(r"(?<!\\)((?:\\\\)*)\\\r?\n[ \t]*", r"\1", text)  # a line that ends in \ goes on
    for line in text.splitlines():
        if m := re.fullmatch(r"\s*((?:\\.|[^\\\s=:])+)(?:\s*[=:]\s*|\s+|$)(.*)", line):
            _put(settings, re.sub(r"\\(.)", r"\1", m[1]), re.sub(r"\\(.)", r"\1", m[2]).rstrip())
    return settings


def _put(section: dict, name: str, value: str) -> None:
    """A repeated setting keeps every value, like a repeated flag: `a,b`."""
    section[name] = value if section.get(name, value) == value else f"{section[name]},{value}"


# --- Names and values --------------------------------------------------------


def _flatten(data) -> Iterator[tuple[tuple[str, ...], str]]:
    if not isinstance(data, dict):
        raise ValueError("it holds a list or a single value, not settings")
    return _leaves(data, ())


def _leaves(value, path: tuple[str, ...]) -> Iterator[tuple[tuple[str, ...], str]]:
    nested = isinstance(value, dict) or isinstance(value, list) and any(isinstance(v, (dict, list)) for v in value)
    if nested and value and len(path) < MAX_DEPTH:
        items = value.items() if isinstance(value, dict) else enumerate(value, 1)
        for key, inner in items:
            if name := normalize_name(str(key)):
                yield from _leaves(inner, (*path, name))
    else:
        secret = path[-1].lower() in _PASSWORD
        yield path, REDACTED if secret else _text(value)


def _text(value) -> str:
    """A value as it would be typed: `true`, `8`, `a,b`."""
    if isinstance(value, bool) or value is None:
        return {True: "true", False: "false", None: "null"}[value]
    if isinstance(value, list) and value:
        text = ",".join(map(_text, value)) if not any(isinstance(v, (dict, list)) for v in value) else json.dumps(value, default=str)
    elif isinstance(value, (dict, list)):
        text = json.dumps(value, default=str)
    else:
        text = str(value)
    if len(text) <= MAX_VALUE:
        return text
    digest = hashlib.sha256(text.encode(errors="replace")).hexdigest()  # so that a difference still shows
    return f"{text[:40]}\u2026 ({len(text)} characters, {digest[:8]})"


def _without_shared_section(values: dict[tuple[str, ...], str]) -> dict[str, str]:
    """Dotted names. A section that holds everything says nothing, so it is left out."""
    paths = list(values)
    if paths and all(len(p) > 1 and p[0] == paths[0][0] for p in paths):
        return {".".join(p[1:]): v for p, v in values.items()}
    return {".".join(p): v for p, v in values.items()}
