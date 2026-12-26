"""Reads results out of a benchmark's output.

    raw text -> clean lines -> launcher reports (time, perf)   take their own lines
                            -> JSON documents                  take their own lines
                            -> known tools (pgbench, fio, ...) claim the rest if they match
                            -> otherwise `name: number unit` lines, by section if
                               `=== name ===` headings repeat the same names
                            -> --metric-regex                  always wins

    A result file the program wrote is read the same way, and wins over what was printed.

Tools are recognized by what they print, not by program name, so a script that calls
pgbench works too. Known tools share one vocabulary (`tps`, `ops_per_sec`, `latency_avg`,
`latency_p99`), with the operation or job in front when there are several.
Values and units are kept as printed.
"""

import csv
import json
import math
import re
import statistics
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import NamedTuple

from .parse import CONFIG_PREFIX, REDACTED, is_known_unit, is_secret_name, normalize_name, split_unit, to_display
from .store import Metric

MAX_METRICS = 500  # more than this is a log, not a result
MAX_REPEATS = 20  # an indented line that comes back more often is about one item, not about the run
MAX_SECTIONS = 30
MAX_QUERIES = 100  # timed one by one; TPC-DS has 99
MAX_LINE = 2000  # no tool prints a longer result line, except JSON

_ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)?|[@-Z\\-_])")
_NUM = r"[-+]?(?:\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?"
_SUFFIX = {"": 1, "n": 1e-9, "u": 1e-6, "m": 1e-3, "k": 1e3, "M": 1e6, "G": 1e9, "T": 1e12,
           "Ki": 2**10, "Mi": 2**20, "Gi": 2**30, "Ti": 2**40}  # fmt: skip


@dataclass
class Extraction:
    metrics: dict[str, Metric]
    warnings: list[str] = field(default_factory=list)
    sources: dict[str, list[str]] = field(default_factory=dict)  # result file -> the metrics from it


class _Found(dict):
    """Metrics by name. A repeated name keeps its last value and how often it appeared."""

    def __init__(self):
        super().__init__()
        self.warnings: list[str] = []
        self.doubtful: dict[str, Metric] = {}  # data in a log rather than results: only used if asked for

    def merge(self, other: "_Found") -> None:
        self.update(other)
        self.warnings += other.warnings
        self.doubtful |= other.doubtful

    def put(self, name: str, value, unit: str | None = None) -> None:
        if isinstance(value, bool) or value is None:
            return
        number = float(value.replace(",", "")) if isinstance(value, str) else float(value)
        if name and math.isfinite(number):
            self[name] = Metric(number, unit, self[name].count + 1 if name in self else 1)


class Pattern(NamedTuple):
    """How to read one metric, from `compile_pattern` or `.benchtab.toml`."""

    name: str
    regex: re.Pattern
    source: str  # for messages
    required: bool  # warn when nothing matches; a project's patterns may be for another program


def extract(
    stdout: str,
    stderr: str = "",
    params: Mapping[str, str] | None = None,
    only: Iterable[str] = (),
    ignore: Iterable[str] = (),
    patterns: Iterable[Pattern] = (),
    files: Mapping[str, str] | None = None,
) -> Extraction:
    """Find the metrics in a finished run's output. stdout wins over stderr, and the text of
    result `files` over both, because tools print rounded numbers.

    `only` and `ignore` are names from --metric and --ignore-metric. `patterns` come from
    `compile_pattern` and are never filtered, since the user asked for them by name.
    """
    found = _Found()
    streams = [_clean_lines(stderr), _clean_lines(stdout)]
    for lines in streams:
        stream = _Found()
        _read_stream(lines, stream)
        found.merge(stream)
    origin = {}
    for file, text in (files or {}).items():
        stream = _Found()
        _read_file(text, stream)
        if not stream and not stream.warnings:
            found.warnings.append(f"no results found in {file}")
        stream.warnings = [f"{file}: {warning}" for warning in stream.warnings]
        found.merge(stream)
        origin |= dict.fromkeys(stream, file)

    only, ignore = {normalize_name(n) for n in only}, {normalize_name(n) for n in ignore}
    doubtful = {name: metric for name, metric in found.doubtful.items() if name not in found}
    found.update({name: metric for name, metric in doubtful.items() if name in only})
    metrics = _drop_echoes(found, params or {})
    metrics = {k: m for k, m in metrics.items() if k not in ignore and (not only or k in only)}
    warnings = found.warnings + _suspect_percentiles(metrics)
    left_out = [name for name in doubtful if name not in ignore]
    if left_out and not only and not patterns:  # else the user has already chosen
        more = f" and {len(left_out) - 3} more" if len(left_out) > 3 else ""
        warnings.append(
            f"left out {', '.join(left_out[:3])}{more}: the output is a log, and they look like data in it, not results; "
            "choose results with --metric NAME or --metric-regex"
        )
    if len(metrics) > MAX_METRICS:
        warnings.append(f"found {len(metrics)} metrics, kept the first {MAX_METRICS}; use --metric NAME to choose")
        metrics = dict(list(metrics.items())[:MAX_METRICS])
    sources = {file: [k for k in metrics if origin.get(k.removesuffix(".out")) == file] for file in files or {}}
    streams = [_clean_lines(text) for text in (files or {}).values()] + streams if patterns else streams
    for name, regex, source, required in patterns:
        matches = [m for lines in streams for m in regex.finditer("\n".join(lines))]
        if not matches:
            if required:
                warnings.append(f"{source} {name}: no match in the output")
            continue
        try:
            metrics[name] = Metric(float(matches[-1][1].replace(",", "")), count=len(matches))
        except (ValueError, AttributeError):
            warnings.append(f"{source} {name}: {matches[-1][1]!r} is not a number")
    return Extraction(metrics, warnings, sources)


def compile_pattern(spec: str) -> Pattern:
    """Check one `--metric-regex NAME=REGEX` before the benchmark starts."""
    name, eq, regex = spec.partition("=")
    if not eq or not normalize_name(name):
        raise ValueError(f"--metric-regex needs NAME=REGEX, got {spec!r}")
    return make_pattern(name, regex, "--metric-regex")


def make_pattern(name: str, regex: str, source: str, required: bool = True) -> Pattern:
    if not normalize_name(name):
        raise ValueError(f"{source} {name!r} is not a name")
    try:
        pattern = re.compile(regex, re.MULTILINE)
    except re.error as e:
        raise ValueError(f"{source} {name}: {e}") from None
    if not pattern.groups:
        raise ValueError(f"{source} {name}: put parentheses around the number, e.g. 'took (\\d+) ms'")
    return Pattern(normalize_name(name), pattern, source, required)


def _read_file(text: str, found: _Found) -> None:
    """Read a result file: one or more JSON values, or else text like printed output."""
    docs, at, decoder = [], 0, json.JSONDecoder()
    try:
        while (at := re.compile(r"\s*").match(text, at).end()) < len(text):
            doc, at = decoder.raw_decode(text, at)
            docs += doc if isinstance(doc, list) else [doc]
    except (ValueError, RecursionError):
        return _read_stream(_clean_lines(text), found)
    for doc in docs:
        if isinstance(doc, dict):
            read_json(doc, found)


def _clean_lines(text: str) -> list[str]:
    """Remove colors, and keep only the final state of lines redrawn with \\r."""
    return [line.rstrip("\r").rsplit("\r", 1)[-1] for line in _ANSI.sub("", text).split("\n")]


def _read_stream(lines: list[str], found: _Found) -> None:
    for reader in (_read_time, _read_perf, _read_json_documents):
        lines = reader(lines, found)
    lines = [line for line in lines if len(line) <= MAX_LINE]
    before = len(found)
    tools = _Found()
    for reader in (_read_pgbench, _read_sysbench, _read_redis, _read_memtier, _read_ycsb, _read_db_bench, _read_fio,
                   _read_google_benchmark, _read_google_csv, _read_sql_timer, _read_duckdb_runner):  # fmt: skip
        reader(lines, tools)
    found.merge(tools)
    if len(found) == before:
        _read_sections(lines, found)


def _drop_echoes(found: _Found, params: Mapping[str, str]) -> dict[str, Metric]:
    """Programs often print their settings back. A different value is kept as `<name>.out`."""
    metrics = {}
    from_files = {name.rpartition(".")[2]: value for name, value in params.items() if name.startswith(CONFIG_PREFIX)}
    for name, metric in found.items():
        if name not in params:
            if not _same(from_files.get(name), metric.value):
                metrics[name] = metric
        elif params[name] != REDACTED and not is_secret_name(name):
            if not _same(params[name], metric.value):
                metrics[f"{name}.out"] = metric
    return metrics


def _same(setting: str | None, value: float) -> bool:
    try:
        return setting is not None and float(setting) == value
    except ValueError:
        return False


def _suspect_percentiles(metrics: dict[str, Metric]) -> list[str]:
    """Some tools print impossible percentiles, such as sysbench's 0.00 with a 0.96 minimum."""
    warnings = []
    for name, metric in metrics.items():
        base, sep, _ = name.rpartition("_p") if re.search(r"_p\d+(_\d+)?$", name) else ("", "", "")
        low, high = metrics.get(f"{base}_min"), metrics.get(f"{base}_max")
        if sep and low and high and not low.value * 0.99 <= metric.value <= high.value * 1.01:
            unit = f" {metric.unit}" if metric.unit else ""
            warnings.append(
                f"{name} is {metric.value:g}{unit}, outside the printed range "
                f"{low.value:g} to {high.value:g}{unit}; don't trust it"
            )
    return warnings


# --- Any program -------------------------------------------------------------

_WORD = r"(?:[A-Za-z_][\w.\-/%]*|\d+(?:\.\d+)?(?:th|st|nd|rd)\b)"
_WORDS = rf"{_WORD}(?: +{_WORD}){{0,5}}(?:\s*[(\[][^()\[\]]+[)\]])?"
_WORDY_KEY = re.compile(rf"({_WORDS})\s*[=:]\s*(\$?)({_NUM})")
_PLAIN_KEY = re.compile(rf"([A-Za-z_][\w.\-/]*)\s*[=:]\s*(\$?)({_NUM})")
_STATS = re.compile(rf"({_WORDS})\s*:\s+([A-Za-z]\w*\s*=.*)")  # latency : mean=4.4  p95=5.2
_STAT = re.compile(r"mean|avg|average|median|min|max|std|stdev|stddev|p\d+(_\d+)?")
_SHARE = re.compile(rf"({_WORDS})\s*[=:]\s*{_NUM}\s*/\s*{_NUM}\s*=\s*({_NUM})\s*%")  # accuracy : 9/10 = 90%
_UNIT = re.compile(r"\s*([^\s,;=:()]+(?: per \w+| items/s)?)(?=[\s,;]|$)")


_HEADING = re.compile(r"\s*([=\-#*~])\1+\s*([^\s=\-#*~].*?)\s*\1{2,}\s*")
_REPETITION = re.compile(r"(iter(ation)?|run|round|trial|rep(eat|etition)?|pass|attempt|step|epoch|sample|batch)_?\d+(_.*)?")


def _read_sections(lines: list[str], found: _Found) -> None:
    """`name: number` lines. If `=== name ===` headings divide them into sections that
    repeat the same names, the section goes in front: `knn_accuracy`."""
    sections = [("", _Found())]
    indented: dict[str, int] = {}
    for line in lines:
        if m := _HEADING.fullmatch(line):
            sections.append((_operation(m[2]), _Found()))
            continue
        read = _Found()
        _read_pairs(line, read)
        for name, metric in read.items():
            sections[-1][1].put(name, metric.value, metric.unit)
            if line[0].isspace():
                indented[name] = indented.get(name, 0) + 1
    names = {name for name, section in sections if name and section}
    seen: dict[str, set[str]] = {}  # metric -> the sections that have it
    for name, section in sections:
        for metric in section:
            seen.setdefault(metric, set()).add(name)
    divided = any(len(where - {""}) > 1 for where in seen.values()) and len(names) <= MAX_SECTIONS
    divided = divided and not any(_REPETITION.fullmatch(name) for name in names)
    last = sections[-1][0]
    for section, metrics in sections:
        for name, metric in metrics.items():
            # Totals printed at the very end stand below the last heading, but are not about it.
            total = section == last and len(seen[name]) == 1 and re.match(r"(total|overall)(_|$)", name)
            full = f"{section}_{name}" if divided and section and not total else name
            count = metric.count + (found[full].count if full in found else 0)
            found[full] = Metric(metric.value, metric.unit, count)
    for name, count in indented.items():
        if count > MAX_REPEATS and name in found and found[name].count == count:
            found.doubtful[name] = found.pop(name)


def _read_pairs(line: str, found: _Found) -> None:
    """Read a line only if all of it is `name: number unit` pairs, so log lines don't match."""
    line = re.sub(r"(?<=[^\s:=]) {1,3}\([^()]*\)$", "", line.strip())  # "tps = 12 (excluding setup)"
    if m := _SHARE.fullmatch(line):
        return found.put(split_unit(m[1])[0], m[2], "%")
    if m := _STATS.fullmatch(line):
        stats = _Found()
        _read_pairs(m[2], stats)
        name, unit = split_unit(m[1])
        if stats and all(_STAT.fullmatch(stat) for stat in stats):
            for stat, metric in stats.items():
                found.put(f"{name}_{stat}", metric.value, metric.unit or unit)
        return
    pairs, at, key = [], 0, _WORDY_KEY
    while at < len(line):
        pair = key.match(line, at)
        if not pair:
            return
        at = pair.end()
        unit = _UNIT.match(line, at)
        if unit and is_known_unit(unit[1]) and not pair[2]:
            at = unit.end()
        elif at < len(line) and line[at] not in " \t,;":
            return  # glued to something else: a version, a time, a size like 4k
        else:
            unit = None
        pairs.append((pair[1], pair[3], pair[2] or (unit[1] if unit else None)))
        gap = re.compile(r"[\s,;]*").match(line, at)
        key = _WORDY_KEY if re.search(r"[,;]|\s{2}", gap[0]) else _PLAIN_KEY
        at = gap.end()
    for name, value, unit in pairs:
        name, name_unit = split_unit(name)
        found.put(name, value, unit or name_unit)


# --- JSON --------------------------------------------------------------------


def _read_json_documents(lines: list[str], found: _Found) -> list[str]:
    """Read JSON objects that start at the left margin, on one line or pretty-printed."""
    text = "\n".join(lines)
    rest, at, failures = [], 0, 0
    objects: list[tuple[_Found, bool]] = []  # True: from no known tool, and spread over several lines
    for start in (m.start() for m in re.finditer(r"^\{\s*[\"}]", text, re.MULTILINE)):
        if start < at or failures > 100:  # inside the last document, or not JSON at all
            continue
        try:
            doc, end = json.JSONDecoder().raw_decode(text, start)
        except (ValueError, RecursionError):
            failures += 1
            continue
        line_end = text.find("\n", end)
        line_end = len(text) if line_end < 0 else line_end
        if not text[end:line_end].strip():
            read = _Found()
            read_json(doc, read)
            objects.append((read, "\n" in text[start:end] and not _known_json(doc)))
            found.warnings += read.warnings
            rest += text[at:start].split("\n")
            at = line_end
    rest += text[at:].split("\n")
    is_data = _is_data([read for read, printed in objects if read and printed]) and any(map(str.strip, rest))
    for read, printed in objects:
        for name, metric in read.items():
            if is_data and printed:
                found.doubtful[name] = metric
            else:
                found.put(name, metric.value, metric.unit)
    return rest


def _is_data(objects: list[_Found]) -> bool:
    """A log that shows its settings, requests and answers prints several objects with
    nothing in common. A benchmark prints one, or the same kind again and again."""
    kinds: list[set[str]] = []
    for names in map(set, objects):
        related = [kind for kind in kinds if kind & names]
        kinds = [kind for kind in kinds if not kind & names] + [names.union(*related)]
    return len(objects) > 2 and len(kinds) > 1


def _known_json(doc: dict) -> bool:
    return (
        "fio version" in doc
        or ("benchmarks" in doc and "context" in doc)
        or ("run information" in doc and "configuration" in doc)
        or doc.keys() == {"metric", "measurement", "value"}
    )


def read_json(doc: dict, found: _Found) -> None:
    """Read one JSON result: a known tool's, or the top-level numbers of any other."""
    try:
        if "fio version" in doc:
            _put_fio_jobs(list(_fio_json_jobs(doc)), found)
        elif "benchmarks" in doc and "context" in doc:
            _put_google_benchmarks(list(_google_json_rows(doc, found)), found)
        elif "run information" in doc and "configuration" in doc:
            _read_memtier_json(doc, found)
        elif doc.keys() == {"metric", "measurement", "value"}:
            _read_ycsb_line(f"[{doc['metric']}], {doc['measurement']}, {doc['value']}", found)
        else:
            for name, value in doc.items():
                if isinstance(value, (int, float)):
                    name, unit = split_unit(name)
                    found.put(name, value, unit)
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, StopIteration) as e:
        found.warnings.append(f"could not read the JSON results ({type(e).__name__}: {e})")


# --- Launchers: time and perf ------------------------------------------------

_MAC_TIME = {
    "maximum resident set size": ("max_rss", "B"),
    "peak memory footprint": ("peak_memory", "B"),
    "instructions retired": ("instructions", None),
    "cycles elapsed": ("cycles", None),
}


def _read_time(lines: list[str], found: _Found) -> list[str]:
    """GNU `time -v` and macOS `time -l`, both of which print a block at the end."""
    rest, gnu, mac = [], False, False
    for line in lines:
        gnu = gnu or line.startswith("\tCommand being timed:")
        if m := re.fullmatch(r"\s+([\d.]+) real\s+([\d.]+) user\s+([\d.]+) sys\s*", line):
            for name, value in zip(("elapsed", "user_time", "system_time"), m.groups(), strict=True):
                found.put(name, value, "s")
            mac = True
        elif mac and (m := re.fullmatch(r"\s+(\d+)  ([a-z ]+)", line)):
            if m[2] in _MAC_TIME:
                name, unit = _MAC_TIME[m[2]]
                found.put(name, m[1], unit)
        elif gnu:
            _, _, value = line.rpartition(": ")
            if m := re.match(r"\t(User|System) time \(seconds\)", line):
                found.put(f"{m[1].lower()}_time", value, "s")
            elif line.startswith("\tElapsed (wall clock)"):
                found.put("elapsed", sum(float(p) * 60**i for i, p in enumerate(reversed(value.split(":")))), "s")
            elif line.startswith("\tMaximum resident set size"):
                found.put("max_rss", value, "KiB")
            elif line.startswith("\tMajor (requiring I/O) page faults"):
                found.put("major_page_faults", value)
            gnu = not line.startswith("\tExit status:")
        else:
            mac = False
            rest.append(line)
    return rest


_PERF_EVENT = r"[A-Za-z][\w\-.:/=]*"
_PERF_CSV = re.compile(
    rf"([\d.]+|<not \w+>)([,;|\t])([A-Za-z]*)\2({_PERF_EVENT})\2(?:[\d.]+%\2)?\d+\2\d+\.\d+(?:\2.*)?"
)
_PERF_ROW = re.compile(
    rf"\s*(?:({_NUM})|<not \w+>)\s+(?:(msec|ns|[KMGT]?i?B|Joules)\s+)?({_PERF_EVENT})(?:\s+\((\w+)\))?\s*(?:[#(].*)?"
)


def _read_perf(lines: list[str], found: _Found) -> list[str]:
    """`perf stat`, both the report and the `-x,` form."""

    def put(event: str, value: str, unit: str | None) -> None:
        event = re.sub(r":[ukhGHpPSDW]+$", "", event).strip("/")
        found.put(normalize_name(event), value, unit or None)

    rest, report = [], False
    for line in lines:
        if re.match(r"\s*Performance counter stats for ", line):
            report = True
        elif m := _PERF_CSV.fullmatch(line):
            if not m[1].startswith("<"):
                put(m[4], m[1], m[3])
        elif report and (m := re.fullmatch(r"\s*([\d.]+)\s+(?:\+-\s+[\d.]+\s+)?seconds (time elapsed|user|sys)\b.*", line)):
            found.put({"time elapsed": "elapsed", "user": "user_time", "sys": "system_time"}[m[2]], m[1], "s")
        elif report and (m := _PERF_ROW.fullmatch(line)):
            if m[1]:
                put(m[3], m[1], m[2] or m[4])
        elif not (report and re.fullmatch(r"\s*(#.*)?", line)):
            report = False
            rest.append(line)
    return rest


# --- pgbench and sysbench: one fixed line per result -------------------------

# Each line pattern gives one (name, unit) per captured number.
_PGBENCH = [
    (r"scaling factor: (\d+)", [("scaling_factor", None)]),
    (r"number of transactions actually processed: (\d+)(?:/\d+)?", [("transactions", None)]),
    (r"number of failed transactions: (\d+) .*", [("failed_transactions", None)]),
    (r"latency average\s*[=:] ([\d.]+) ms.*", [("latency_avg", "ms")]),
    (r"latency stddev\s*[=:] ([\d.]+) ms.*", [("latency_stddev", "ms")]),
    (r"initial connection time = ([\d.]+) ms", [("initial_connection_time", "ms")]),
    (r"tps = ([\d.]+) (?!\(including connections establishing).*", [("tps", "tps")]),
]
_SYSBENCH = [
    (r"transactions:\s+(\d+)\s+\(([\d.]+) per sec\.\)", [("transactions", None), ("tps", "tps")]),
    (r"queries:\s+(\d+)\s+\(([\d.]+) per sec\.\)", [("queries", None), ("qps", "qps")]),
    (r"ignored errors:\s+(\d+) .*", [("errors", None)]),
    (r"reconnects:\s+(\d+) .*", [("reconnects", None)]),
    (r"events per second:\s+([\d.]+)", [("events_per_sec", "events/s")]),
    (r"Total operations: (\d+) \(\s*([\d.]+) per second\)", [("operations", None), ("ops_per_sec", "ops/s")]),
    (r"[\d.]+ MiB transferred \(([\d.]+) MiB/sec\)", [("throughput", "MiB/s")]),
    (r"reads/s:\s+([\d.]+)", [("reads_per_sec", "reads/s")]),
    (r"writes/s:\s+([\d.]+)", [("writes_per_sec", "writes/s")]),
    (r"fsyncs/s:\s+([\d.]+)", [("fsyncs_per_sec", "fsyncs/s")]),
    (r"read, MiB/s:\s+([\d.]+)", [("read_throughput", "MiB/s")]),
    (r"written, MiB/s:\s+([\d.]+)", [("write_throughput", "MiB/s")]),
    (r"total time:\s+([\d.]+)s", [("total_time", "s")]),
    (r"total number of events:\s+(\d+)", [("events", None)]),
    (r"min:\s+([\d.]+)(?:ms)?", [("latency_min", "ms")]),
    (r"avg:\s+([\d.]+)(?:ms)?", [("latency_avg", "ms")]),
    (r"max:\s+([\d.]+)(?:ms)?", [("latency_max", "ms")]),
]


def _read_table(lines: list[str], table: list, found: _Found) -> None:
    for line in lines:
        for pattern, names in table:
            if m := re.fullmatch(pattern, line):
                for (name, unit), value in zip(names, m.groups(), strict=True):
                    found.put(name, value, unit)
                break


def _read_pgbench(lines: list[str], found: _Found) -> None:
    if any(line.startswith("number of transactions actually processed:") for line in lines):
        # Per-script results are indented; only the totals start at the margin.
        _read_table([line.rstrip() for line in lines], _PGBENCH, found)


def _read_sysbench(lines: list[str], found: _Found) -> None:
    if not any(re.match(r"sysbench \d|General statistics:", line) for line in lines):
        return
    lines = [line.strip() for line in lines]
    _read_table(lines, _SYSBENCH, found)
    for line in lines:
        if m := re.fullmatch(r"(?:approx\.\s+)?(\d+)(?:th)? percentile:\s+([\d.]+)(?:ms)?", line):
            found.put(f"latency_p{m[1]}", m[2], "ms")


# --- SQL shells and DuckDB ---------------------------------------------------


def _read_sql_timer(lines: list[str], found: _Found) -> None:
    """`.timer on` in the DuckDB and SQLite shells: one line after every statement."""
    pattern = re.compile(r"Run Time(?: \(s\))?: real ([\d.]+) user ([\d.]+) sys ([\d.]+)")
    times = [tuple(map(float, m.groups())) for line in lines if (m := pattern.fullmatch(line))]
    if not times:
        return
    found.put("total_time", round(sum(real for real, _, _ in times), 6), "s")
    found.put("cpu_time", round(sum(user + system for _, user, system in times), 6), "s")
    if len(times) > MAX_QUERIES:
        found.warnings.append(f"{len(times)} statements were timed; with more than {MAX_QUERIES}, only the total is kept")
    elif len(times) > 1:
        for number, (real, _, _) in enumerate(times, 1):
            found.put(f"query_{number}_time", real, "s")


def _read_duckdb_runner(lines: list[str], found: _Found) -> None:
    """DuckDB's benchmark_runner: a table of `name<tab>run<tab>timing`."""
    if "name\trun\ttiming" not in lines:
        return
    timings: dict[str, list[float]] = {}
    for line in lines:
        if m := re.fullmatch(r"([^\t]+)\t\d+\t([\d.]+|[A-Z]+)", line):
            name = normalize_name(m[1].removeprefix("benchmark/").removesuffix(".benchmark"))
            if m[2].isalpha():  # ERROR, TIMEOUT or INCORRECT
                found.warnings.append(f"{m[1]} failed: {m[2]}")
                timings[name] = []
            else:
                timings.setdefault(name, []).append(float(m[2]))
    for name, values in timings.items():
        if values:
            found.put(f"{name}_time", statistics.median(values), "s")


# --- Tools that report several operations ------------------------------------


def _operation(name: str) -> str:
    """`LRANGE_100 (first 100 elements)` gives `lrange_100`."""
    return normalize_name(re.sub(r"[^\w/]+", "_", name.split(" (")[0]))[:60]


def _percentile(value: str | float) -> str:
    """`99.00` gives `p99`, `99.9` gives `p99_9`."""
    return f"p{float(value):g}".replace(".", "_")


def _read_redis(lines: list[str], found: _Found) -> None:
    section, header, csv = None, None, None
    for line in lines:
        line = line.strip()
        if line.startswith('"test","rps"'):
            csv = [c.strip('"') for c in line.split(",")]
        elif csv and (m := re.fullmatch(r'"(.*?)"((?:,"[\d.]+")+)', line)):
            for column, value in zip(csv[1:], re.findall(r'"([\d.]+)"', m[2]), strict=False):
                stat = re.fullmatch(r"(\w+)_latency_ms", column)
                found.put(f"{_operation(m[1])}_{'latency_' + stat[1] if stat else column}", value, "ms" if stat else "rps")
        elif m := re.fullmatch(r"====== (.+) ======", line):
            section = _operation(m[1])
        elif m := re.fullmatch(r"(.+): ([\d.]+) requests per second(?:, p50=([\d.]+) msec)?", line):
            if m[1] == "throughput summary":
                found.put(f"{section}_rps" if section else "rps", m[2], "rps")
            elif "(needed to benchmark" not in m[1]:  # redis-benchmark filling a list for the next test
                found.put(f"{_operation(m[1])}_rps", m[2], "rps")
                found.put(f"{_operation(m[1])}_latency_p50", m[3], "ms")
        elif section and (m := re.fullmatch(r"([\d.]+) requests per second", line)):  # before redis 6.2
            found.put(f"{section}_rps", m[1], "rps")
        elif section and line.split() == ["avg", "min", "p50", "p95", "p99", "max"]:
            header = line.split()
        elif header:
            values = line.split()
            if len(values) == len(header):
                for stat, value in zip(header, values, strict=True):
                    found.put(f"{section}_latency_{stat}", value, "ms")
            header = None


def _read_memtier(lines: list[str], found: _Found) -> None:
    title, columns = "", None
    for line in lines:
        if re.match(r"(ALL STATS|\w+ RUN RESULTS|AGGREGATED AVERAGE RESULTS)", line):
            title = line
        elif re.match(r"Type\s+Ops/sec\s", line):
            # With --run-count, the best and worst runs come before the average.
            columns = None if title.startswith(("BEST", "WORST")) else re.split(r"\s{2,}", line.strip())[1:]
        elif columns and (m := re.match(r"(Sets|Gets|Totals|\w+)\s+([\d.]+|---)\s", line)):
            if m[1] == "Waits":
                continue
            prefix = "" if m[1] == "Totals" else f"{m[1].lower()}_"
            for column, value in zip(columns, line.split()[1:], strict=False):
                if value != "---":
                    _put_memtier(prefix, column, value, found)
            columns = None if m[1] == "Totals" else columns


def _put_memtier(prefix: str, column: str, value, found: _Found) -> None:
    if m := re.fullmatch(r"([KMG]?B)/sec", column):
        found.put(f"{prefix}throughput", value, f"{m[1]}/s")
    elif m := re.fullmatch(r"(\w+)/sec", column):
        found.put(f"{prefix}{m[1].lower()}_per_sec", value, f"{m[1].lower()}/s")
    elif m := re.fullmatch(r"p([\d.]+) Latency", column):
        found.put(f"{prefix}latency_{_percentile(m[1])}", value, "ms")
    elif m := re.fullmatch(r"(Average|Avg\.|Min|Max) Latency", column):
        found.put(f"{prefix}latency_{m[1][:3].lower() if m[1] != 'Average' else 'avg'}", value, "ms")


def _read_memtier_json(doc: dict, found: _Found) -> None:
    # With --run-count the name is "AGGREGATED AVERAGE RESULTS (3 runs)", next to the best and worst run.
    results = next(v for k, v in doc.items() if k.startswith(("ALL STATS", "AGGREGATED AVERAGE RESULTS")))
    for kind, stats in results.items():
        if kind in ("Runtime", "Waits") or not isinstance(stats, dict) or "Ops/sec" not in stats:
            continue
        prefix = "" if kind == "Totals" else f"{_operation(kind)}_"
        for column in ("Ops/sec", "Hits/sec", "Misses/sec", "KB/sec", "Average Latency", "Min Latency", "Max Latency"):
            if kind != "Sets" or column not in ("Hits/sec", "Misses/sec"):  # always 0: only reads can hit
                _put_memtier(prefix, column, stats.get(column), found)
        for name, value in stats.get("Percentile Latencies", {}).items():
            if re.fullmatch(r"p[\d.]+", name):
                _put_memtier(prefix, f"{name} Latency", value, found)


def _read_ycsb(lines: list[str], found: _Found) -> None:
    if not any(line.startswith("[OVERALL],") for line in lines):
        return
    for line in lines:
        _read_ycsb_line(line, found)


def _read_ycsb_line(line: str, found: _Found) -> None:
    m = re.fullmatch(rf"\[([\w-]+)\],\s*([^,]+?)\s*,\s*({_NUM})\s*", line)
    if not m or m[1] == "CLEANUP" or m[1].startswith("TOTAL_GC"):
        return
    prefix = "" if m[1] == "OVERALL" else f"{_operation(m[1])}_"
    name, unit = re.fullmatch(r"(.*?)(?:\((.+)\))?", m[2]).groups()
    if name == "Throughput":
        found.put(f"{prefix}ops_per_sec", m[3], "ops/s")
    elif name == "RunTime":
        found.put("runtime", m[3], unit)
    elif name == "Operations":
        found.put(f"{prefix}operations", m[3])
    elif stat := re.fullmatch(r"(Average|Min|Max)Latency", name):
        found.put(f"{prefix}latency_{stat[1].lower().replace('average', 'avg')}", m[3], unit)
    elif stat := re.fullmatch(r"([\d.]+)(?:th)?PercentileLatency", name):
        found.put(f"{prefix}latency_{_percentile(stat[1])}", m[3], unit)
    elif name.startswith("Return=") and name != "Return=OK":
        found.put(f"{prefix}{normalize_name(name.replace('=', '_'))}", m[3])


def _read_db_bench(lines: list[str], found: _Found) -> None:
    op, histogram = None, False
    for line in lines:
        if m := re.match(r"(\S+)\s*:\s+([\d.]+) micros/op\b", line):
            op, histogram = _operation(m[1]), False
            found.put(f"{op}_time_per_op", m[2], "micros/op")
            if rate := re.search(r"\s(\d+) ops/sec", line):
                found.put(f"{op}_ops_per_sec", rate[1], "ops/s")
            if rate := re.search(r"([\d.]+) MB/s", line):
                found.put(f"{op}_throughput", rate[1], "MB/s")
        elif op and line.startswith("Microseconds per "):
            histogram = True
        elif histogram and re.match(r"(Count|Min|Percentiles): ", line):
            for label, value in re.findall(r"(Average|StdDev|Min|Median|Max|P[\d.]+): ([\d.]+)", line):
                stat = {"Average": "avg", "StdDev": "stddev", "Median": "p50"}.get(label, label.lower())
                if label != "P50":  # the same number as Median
                    found.put(f"{op}_latency_{stat.replace('.', '_')}", value, "us")


# --- fio ---------------------------------------------------------------------

_FIO_PERCENTILES = (50, 95, 99, 99.9)  # fio prints 17 of them for each direction


def _scaled(text: str) -> float:
    m = re.fullmatch(r"([\d.]+)([A-Za-z]*)", text)
    return float(m[1]) * _SUFFIX[m[2]]


def _read_fio(lines: list[str], found: _Found) -> None:
    jobs: dict[tuple, dict] = {}
    job = direction = percentiles = None
    for line in lines:
        if re.fullmatch(r"fio-\d\S*", line):  # a new fio started
            _put_fio_jobs([(name, stats) for (name, _), stats in jobs.items()], found)
            jobs, job = {}, None
        elif m := re.match(r"(.+): \(groupid=\d+, jobs=\d+\): err=\s*\d+.*?: pid=(\d+):", line):
            job = jobs[m[1], m[2]] = {}
        elif job is None:
            continue
        elif line.startswith("Run status group"):
            job = None
        elif m := re.match(r"\s+(read|write|trim): IOPS=([\d.]+[kMG]?), BW=([\d.]+)(\w+/s)", line):
            direction = m[1]
            job[f"{direction}_iops"] = (_scaled(m[2]), "IOPS")
            job[f"{direction}_bw"] = (float(m[3]), m[4])
        elif direction and (m := re.match(r"\s+lat \((\w+)\): min=.*\bavg=\s*([\d.]+)", line)):
            job[f"{direction}_lat_avg"] = (float(m[2]), m[1])
        elif direction and (m := re.match(r"\s+(c?lat) percentiles \((\w+)\):", line)):
            percentiles = m.groups()
        elif percentiles and line.lstrip().startswith("|"):
            for p, value in re.findall(r"([\d.]+)th=\[\s*([\d.]+[kMG]?)\]", line):
                if float(p) in _FIO_PERCENTILES:
                    job[f"{direction}_{percentiles[0]}_{_percentile(p)}"] = (_scaled(value), percentiles[1])
    _put_fio_jobs([(name, stats) for (name, _), stats in jobs.items()], found)


def _fio_json_jobs(doc: dict):
    for job in doc["jobs"]:
        stats = {}
        for direction in ("read", "write", "trim"):
            data = job.get(direction, {})
            if not data.get("total_ios"):
                continue
            stats[f"{direction}_iops"] = (data["iops"], "IOPS")
            stats[f"{direction}_bw"] = (data["bw_bytes"], "B/s")
            stats[f"{direction}_lat_avg"] = (data["lat_ns"]["mean"], "ns")
            for kind in ("clat", "lat"):
                for p, value in data.get(f"{kind}_ns", {}).get("percentile", {}).items():
                    if float(p) in _FIO_PERCENTILES:
                        stats[f"{direction}_{kind}_{_percentile(p)}"] = (value, "ns")
        yield job["jobname"], stats


def _put_fio_jobs(jobs: list[tuple[str, dict]], found: _Found) -> None:
    """Name each job's results. Copies of one job (--numjobs) add up to one result."""
    copies: dict[str, list[dict]] = {}
    for name, stats in jobs:
        copies.setdefault(name, []).append(stats)
    for name, group in copies.items():
        prefix = f"{_operation(name)}_" if len(copies) > 1 else ""
        if len(group) == 1:
            for stat, (value, unit) in group[0].items():
                found.put(prefix + stat, value, unit)
            continue
        for stat in dict.fromkeys(s for stats in group for s in stats if s.endswith(("_iops", "_bw"))):
            shown = [to_display(*stats[stat]) for stats in group if stat in stats]
            found.put(prefix + stat, sum(value for value, _ in shown), shown[0][1])
        found.warnings.append(
            f"fio job {name!r} ran as {len(group)} copies: IOPS and bandwidth are added up, latency is left out; "
            "run fio with --group_reporting to get latency"
        )


# --- Google Benchmark --------------------------------------------------------

_AGGREGATES = ("mean", "median", "stddev", "cv")
_GOOGLE_FIELDS = {
    "family_index", "per_family_instance_index", "repetitions", "repetition_index", "threads", "iterations",
    "real_time", "cpu_time", "items_per_second", "bytes_per_second",
}  # fmt: skip


def _google_json_rows(doc: dict, found: _Found):
    for b in doc["benchmarks"]:
        if b.get("error_occurred"):
            found.warnings.append(f"{b['name']} failed: {b.get('error_message', 'no message')}")
            continue
        aggregate = b.get("aggregate_name")
        name = b.get("run_name") or b["name"].removesuffix(f"_{aggregate}")
        stats = {"time": (b.get("real_time"), b.get("time_unit")), "cpu_time": (b.get("cpu_time"), b.get("time_unit"))}
        stats["items_per_sec"] = (b.get("items_per_second"), "items/s")
        stats["throughput"] = (b.get("bytes_per_second"), "B/s")
        for key, value in b.items():
            if key not in _GOOGLE_FIELDS and isinstance(value, (int, float)):
                stats[normalize_name(key)] = (value, None)
        yield name, aggregate, stats


def _read_google_benchmark(lines: list[str], found: _Found) -> None:
    rows, inside = [], False
    for line in lines:
        if re.match(r"Benchmark\s+Time\s+CPU\s+Iterations", line):
            inside = True
        elif inside and (
            m := re.match(r"(\S.*?)\s+([\d.e+]+) (ns|us|ms|s)\s+([\d.e+]+) (ns|us|ms|s)\s+\d+\b(.*)", line)
        ):
            base, _, suffix = m[1].rpartition("_")
            aggregate = suffix if suffix in _AGGREGATES else None
            stats = {"time": (m[2], m[3]), "cpu_time": (m[4], m[5])}
            for key, value, scale, rate in re.findall(r"([\w.]+)=([\d.]+(?:e[-+]\d+)?)([A-Za-z]*)(/s)?", m[6]):
                number = float(value) * _SUFFIX.get(scale, 1)
                if key == "bytes_per_second":
                    stats["throughput"] = (number, "B/s")
                elif key == "items_per_second":
                    stats["items_per_sec"] = (number, "items/s")
                else:
                    stats[normalize_name(key)] = (number, f"{normalize_name(key)}/s" if rate else None)
            rows.append((base if aggregate else m[1], aggregate, stats))
    _put_google_benchmarks(rows, found)


def _read_google_csv(lines: list[str], found: _Found) -> None:
    start = next((i for i, line in enumerate(lines) if line.startswith("name,iterations,real_time,cpu_time,")), None)
    if start is None:
        return
    benchmarks = []
    for row in csv.DictReader(lines[start:]):
        if row["time_unit"] not in ("ns", "us", "ms", "s") and row.get("error_occurred") != "true":
            break  # the table has ended
        b = {key: value for key, value in row.items() if key and value}
        for key in b.keys() - {"name", "time_unit", "label", "error_occurred", "error_message"}:
            b[key] = float(b[key])
        base, _, suffix = b["name"].rpartition("_")
        if suffix in _AGGREGATES:
            b |= {"aggregate_name": suffix, "run_name": base}
        benchmarks.append(b)
    _put_google_benchmarks(list(_google_json_rows({"benchmarks": benchmarks}, found)), found)


def _put_google_benchmarks(rows: list[tuple[str, str | None, dict]], found: _Found) -> None:
    """One set of columns per benchmark. With repetitions, the mean takes the plain name."""
    repeated = {name for name, aggregate, _ in rows if aggregate}
    for name, aggregate, stats in rows:
        if (name in repeated and not aggregate) or (aggregate and aggregate not in ("mean", "stddev")):
            continue
        for stat, (value, unit) in stats.items():
            suffix = "_stddev" if aggregate == "stddev" else ""
            found.put(f"{normalize_name(name)}_{stat}{suffix}", value, unit)
