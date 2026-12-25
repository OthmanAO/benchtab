"""Stand-ins that let `benchtab watch` record the benchmarks an unchanged script calls.

A temporary folder goes first on the script's PATH. It holds one small shell script per
recorded program, which runs `benchtab run` on the real one, whose path was looked up
beforehand. The script must not notice, so a stand-in writes what it has to say to a file,
which `watch` prints at the end.

Inside a recorded call the folder is taken off PATH again (`without_stand_ins`). So a
stand-in can't call itself, and a benchmark that starts another one is a single run.
"""

import contextlib
import os
import shlex
import shutil
import sys
import tempfile
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

from . import NAME

# Recorded without --record. extract.py reads the output of all of them.
KNOWN = ("db_bench", "fio", "memtier_benchmark", "pgbench", "redis-benchmark", "sysbench", "ycsb", "ycsb.sh")

_MARK = f".{NAME}-stand-ins"


class WatchError(Exception):
    """A name or folder that can't be used, with a message fit to print as one line."""


def without_stand_ins(path: str) -> str:
    return os.pathsep.join(p for p in path.split(os.pathsep) if not p or not os.path.exists(os.path.join(p, _MARK)))


def find_programs(names: Iterable[str], path: str) -> dict[str, str]:
    """The full path of every program to record."""
    names = list(dict.fromkeys(names))
    for name in names:
        if "/" in name:
            raise WatchError(
                f"--record takes a name, not a path: --record {os.path.basename(name)}. If the script calls it by "
                f"its path, `{NAME} watch --fix` can change the script"
            )
    found = {name: shutil.which(name, path=path) for name in names or KNOWN}
    if missing := [name for name in names if not found[name]]:
        raise WatchError(f"{', '.join(missing)} not found on your PATH, so calls to it can't be recorded")
    if not any(found.values()):
        raise WatchError(f"which programs should be recorded? Add --record NAME, e.g. {NAME} watch --record mybench -- ./sweep.sh")
    return {name: os.path.abspath(real) for name, real in found.items() if real}


@dataclass
class StandIns:
    folder: Path
    path: str  # the PATH for the script

    @property
    def messages(self) -> list[str]:
        """What the stand-ins had to say, oldest first."""
        try:
            return (self.folder / "messages").read_text(errors="replace").splitlines()
        except OSError:
            return []


@contextlib.contextmanager
def stand_ins(programs: dict[str, str], options: list[str], path: str, spare: Path) -> Iterator[StandIns]:
    """Create the folder. Some clusters forbid running programs from /tmp; then it goes
    into `spare`, the store."""
    for place in (None, spare):
        try:
            made = tempfile.TemporaryDirectory(prefix=f"{NAME}-watch-", dir=place, ignore_cleanup_errors=True)
        except OSError:
            continue
        with made as name:
            folder, bin = Path(name), Path(name) / "bin"
            bin.mkdir()
            (bin / _MARK).touch()
            for program, real in programs.items():
                # -P: a json.py in the script's folder must not replace Python's own
                command = [sys.executable, "-P", "-m", "benchtab.cli", "run", "--quiet"]
                command += ["--messages", str(folder / "messages"), *options, "--program", program, "--", real]
                (bin / program).write_text(f'#!/bin/sh\nexec {shlex.join(command)} "$@"\n')
                (bin / program).chmod(0o755)
            if all(os.access(bin / program, os.X_OK) for program in programs):
                yield StandIns(folder, os.pathsep.join([str(bin), path]))
                return
    raise WatchError("no temporary folder allows running programs; set TMPDIR to one that does")
