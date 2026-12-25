"""Finds the file a benchmark writes its results to, when its command line names one:
`fio --output=out.json` prints nothing to read.

Only flags known to mean this count. A file that this run didn't write holds the results
of an older run, so it is never read.
"""

import hashlib
import os
import stat
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from .config import CONFIG_FLAGS, file_state

MAX_FILE = 10_000_000  # bytes; reading one of the worst kind takes about 6 s


@dataclass
class ResultFiles:
    before: dict[str, tuple | None]  # as typed -> its state before the program started
    texts: dict[str, str] = field(default_factory=dict)
    hashes: dict[str, str] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    def read(self, completed: bool) -> None:
        """Read what the program wrote. Nothing that goes wrong here may cost the run."""
        for name, before in self.before.items():
            after = file_state(name)
            try:
                if after is None:
                    if completed:  # else it is no surprise
                        self.warnings.append(f"the result file {name} was not written")
                elif not stat.S_ISREG(os.stat(name).st_mode):
                    pass  # /dev/stdout, or /dev/null
                elif after == before:
                    self.warnings.append(f"the result file {name} is from before this run, so it was not read")
                elif os.path.getsize(name) > MAX_FILE:
                    self.warnings.append(f"the result file {name} is over {MAX_FILE // 10**6} MB, so it was not read")
                else:
                    data = Path(name).read_bytes()
                    self.hashes[name] = hashlib.sha256(data).hexdigest()
                    self.texts[name] = data.decode("utf-8-sig", errors="replace")
            except OSError as exc:
                self.warnings.append(f"the result file {name} could not be read ({exc.strerror})")


def find_results(args: list[str], program: str) -> ResultFiles:
    """`args` are the program's own arguments. Paths are relative to the current folder."""
    named = dict(_named(args, program.rsplit("/", 1)[-1]))  # by flag: a repeated one replaces the first
    return ResultFiles({name: file_state(name) for name in named.values() if name})


def _named(args: list[str], program: str) -> Iterator[tuple[str, str]]:
    for token, after in zip(args, [*args, ""][1:], strict=True):
        flag, eq, value = token.partition("=")
        if flag == "--benchmark_out":  # Google Benchmark, which is part of many programs and needs the `=`
            yield flag, value
        elif flag == "--json-out-file" or (flag in ("--output", "-output") and program.startswith("fio")):  # memtier, fio
            yield flag.lstrip("-"), value if eq else after
        elif program in CONFIG_FLAGS:  # YCSB: -p exportfile=out.json
            if token.startswith("-pexportfile="):
                yield "exportfile", value
            elif token == "-p" and after.startswith("exportfile="):
                yield "exportfile", after.partition("=")[2]
