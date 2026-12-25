"""Reads `.benchtab.toml`, a project's own defaults for the options.

    [metrics]
    regex = { load_time = 'loaded in ([\\d.]+) ms' }
    [columns]
    rename = { "Throughput(ops/sec)" = "throughput" }
    default = ["threads", "throughput"]
    [watch]
    record = ["mybench"]
    [params]
    config_flags = ["-P"]
    bool_flags = ["--verbose"]
    redact = ["--license"]

Nothing in it can run a command, because it may come with a repository someone cloned. An
unknown key is a warning, so a file for a newer benchtab still works. Any other mistake is
an error before the benchmark starts: skipping the file could store a password it names.
"""

import hashlib
import os
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from .extract import Pattern, make_pattern
from .parse import split_unit

FILE = ".benchtab.toml"

KEYS = {
    "metrics": {"regex": dict},
    "columns": {"rename": dict, "default": list},
    "watch": {"record": list},
    "params": {"config_flags": list, "bool_flags": list, "redact": list},
}
_EXAMPLES = {dict: '{ name = "text" }', list: '["name", "other"]'}


class ProjectError(Exception):
    """A mistake in the file, with a message fit to print as one line."""


@dataclass
class Project:
    """The file's contents, or empty when there is none."""

    path: Path | None = None
    sha256: str | None = None
    patterns: list[Pattern] = field(default_factory=list)
    rename: dict[str, str] = field(default_factory=dict)  # both names normalized
    default: list[str] = field(default_factory=list)  # columns, with `rename` applied
    record: list[str] = field(default_factory=list)
    config_flags: list[str] = field(default_factory=list)
    bool_flags: list[str] = field(default_factory=list)
    redact: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def find_project(cwd: Path | None = None) -> Path | None:
    """The nearest file in this folder or above it, but never outside the repository."""
    cwd = Path.cwd() if cwd is None else cwd
    for folder in (cwd, *cwd.parents):
        if os.path.isfile(folder / FILE):
            return folder / FILE
        if os.path.exists(folder / ".git"):  # a file in worktrees and submodules
            return None
    return None


def read_project(path: Path | None) -> Project:
    if path is None:
        return Project()
    shown = os.path.relpath(path)
    try:
        data = path.read_bytes()
        table = tomllib.loads(data.decode("utf-8-sig"))
    except OSError as exc:
        raise ProjectError(f"{shown} could not be read: {exc.strerror}") from exc
    except (ValueError, RecursionError) as exc:
        hint = "; put patterns in single quotes: '(\\d+) ms'" if "Unescaped" in str(exc) else ""
        raise ProjectError(f"{shown} is not valid TOML: {exc or type(exc).__name__}{hint}") from exc

    project = Project(path, hashlib.sha256(data).hexdigest())
    values = _known_values(table, shown, project.warnings)
    for name, regex in values.pop("regex", {}).items():
        try:
            project.patterns.append(make_pattern(name, regex, f"[metrics] regex in {shown}:", required=False))
        except ValueError as exc:
            raise ProjectError(str(exc)) from exc
    for old, new in values.pop("rename", {}).items():
        names = split_unit(old)[0], split_unit(new)[0]
        if not all(names):
            raise ProjectError(f"[columns] rename in {shown} needs two names, got {old!r} = {new!r}")
        project.rename[names[0]] = names[1]
    for name in values.get("record", []):
        if "/" in name:
            raise ProjectError(f"[watch] record in {shown} takes names, not paths, got {name!r}")
    for key, names in values.items():
        setattr(project, key, names)
    project.default = [project.rename.get(split_unit(name)[0], name) for name in project.default]
    return project


def _known_values(table: Mapping, shown: str, warnings: list[str]) -> dict[str, dict | list]:
    """Every value we know, with its type checked. Keys are unique across sections."""
    values: dict[str, dict | list] = {}
    for section, content in table.items():
        if section not in KEYS:
            warnings.append(f"unknown section [{section}] in {shown}{_similar(section, KEYS)}")
            continue
        if not isinstance(content, dict):
            raise ProjectError(f"{section} in {shown} has to be a section: [{section}]")
        for key, value in content.items():
            kind = KEYS[section].get(key)
            if kind is None:
                warnings.append(f"unknown key {key} under [{section}] in {shown}{_similar(key, KEYS[section])}")
                continue
            texts = value.values() if isinstance(value, dict) else value
            if not isinstance(value, kind) or not all(isinstance(text, str) and text.strip() for text in texts):
                raise ProjectError(f"[{section}] {key} in {shown} has to look like {_EXAMPLES[kind]}")
            values[key] = value
    return values


def _similar(name: str, known: Mapping) -> str:
    import difflib

    close = difflib.get_close_matches(name.lower(), known, n=1)
    return f"; did you mean {close[0]}?" if close else f"; there are: {', '.join(known)}"
