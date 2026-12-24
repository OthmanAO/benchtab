"""CSV in and out.

    file -> read()     encoding, separator, header row
         -> map_columns()   each column's role: from the options, else guessed from its
                       name, its unit, the runs already stored, and its position
         -> to_runs()  one Run per row
    records -> write() the same layout back: facts, parameters, wall time, metrics, note

A file that `write` made is recognized by its run ids and read back exactly, without
guessing: everything before `wall (s)` is a parameter, everything after it a metric.
"""

import csv
import datetime
import difflib
import hashlib
import io
import json
import re
import time
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from .parse import importance, is_known_unit, normalize_name, split_unit, to_display
from .store import Metric, Run, is_run_id, new_run_id, run_time
from .view import Record

WALL = "wall (s)"
EXPORTED = ("run", "when", "program", "status", "exit_code", "commit", "dirty", "host")

# Names people give to facts that benchtab keeps apart from parameters.
_FACTS = {
    "program": "program", "status": "status", "note": "note", "notes": "note", "comment": "note", "comments": "note",
    "remarks": "note", "commit": "commit", "sha": "commit", "git_sha": "commit", "git_commit": "commit",
    "commit_sha": "commit", "commit_hash": "commit", "git_hash": "commit", "revision": "commit",
    "date": "when", "when": "when", "time": "when", "timestamp": "when", "datetime": "when", "date_time": "when",
    "host": "host", "hostname": "host", "machine": "host",
}  # fmt: skip

_MEASURED = re.compile(r"(^|_)(time|runtime|duration|elapsed|mean|median|avg|average|stddev|speedup)(_|$)")
_SUMMARY = {"average", "avg", "mean", "median", "total", "sum", "geomean", "min", "max"}
_MISSING = {"", "-", "--", "\u2013", "\u2014", "?", "n/a", "na", "nan", "none", "null", "tbd",
            "#n/a", "#div/0!", "#value!", "#ref!", "#num!", "#name?"}  # fmt: skip
_NUMBER = re.compile(r"([-+]?(?:\d{1,3}(?:,\d{3})+|\d+)?(?:\.\d*)?(?:[eE][-+]?\d+)?)\s*(\D.*)?")
_COMMA_NUMBER = re.compile(r"[-+]?(?:\d{1,3}(?:\.\d{3})+|\d+)(?:,\d+)?(?![\d.,])")
_DATE_FORMATS = ("%Y/%m/%d", "%Y/%m/%d %H:%M", "%Y/%m/%d %H:%M:%S", "%d %b %Y", "%b %d, %Y", "%d %B %Y", "%B %d, %Y")


class SheetError(Exception):
    """A file or option that can't be used, with a message fit to print as one line."""


# --- Reading the file --------------------------------------------------------


@dataclass
class Sheet:
    headers: list[str]
    rows: list[list[str]]  # as wide as the headers
    line_numbers: list[int]  # of the rows, as a spreadsheet counts them
    decimal_comma: bool = False


def read(path: Path) -> Sheet:
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise SheetError(f"can't read {path}: {exc.strerror}") from exc
    if data.startswith((b"PK\x03\x04", b"\xd0\xcf\x11\xe0")):
        raise SheetError(f"{path} is a spreadsheet program's own format; save it as CSV first")
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = data.decode("utf-16", errors="replace")
    else:
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = data.decode("cp1252", errors="replace")  # what Excel writes on older Windows

    tables = []
    for separator in ",;\t":
        try:
            tables.append((separator, list(csv.reader(io.StringIO(text, newline=""), delimiter=separator))))
        except csv.Error as exc:
            raise SheetError(f"{path} is not a CSV file ({exc})") from exc
    separator, table = max(tables, key=lambda t: sum(len(row) > 1 for row in t[1]) * 1000 + max(map(len, t[1]), default=0))
    table = [[cell.strip() for cell in row] for row in table]

    # Titles above the table fill one or two cells; the header fills most of them.
    filled = [sum(map(bool, row)) for row in table]
    start = next((i for i, n in enumerate(filled) if n and n >= max(filled) / 2), None)
    if start is None or not any(filled[start + 1 :]):
        raise SheetError(f"{path} has no rows below its header")
    width = max(len(row) for row, n in zip(table[start:], filled[start:], strict=True) if n)
    kept = [i for i in range(start + 1, len(table)) if filled[i]]
    pad = [""] * width
    rows = [(table[i] + pad)[:width] for i in kept]
    cells = [cell for row in rows for cell in row]
    comma = separator == ";" and any(re.fullmatch(r"-?(\d{1,3}(\.\d{3})+|\d+),\d+", c) for c in cells)
    comma = comma and not any(re.fullmatch(r"-?\d{1,3}(,\d{3})*\.\d+", c) and not re.fullmatch(r"-?\d{1,3}(\.\d{3})+", c) for c in cells)
    return Sheet((table[start] + pad)[:width], rows, [i + 1 for i in kept], comma)


def number(text: str, decimal_comma: bool = False) -> tuple[float, str | None] | None:
    """`1,234.5`, `12 ms`, `3.4k` or `95%` as a value and its unit. None if it isn't one."""
    if decimal_comma:
        m = _COMMA_NUMBER.match(text)
        if not m:  # such as the date 03.04.2026
            return None
        text = m[0].replace(".", "").replace(",", ".") + text[m.end() :]
    m = _NUMBER.fullmatch(text)
    if not m or not re.search(r"\d", m[1]):
        return None
    try:
        value, rest = float(m[1].replace(",", "")), (m[2] or "").strip()
    except ValueError:
        return None
    if not rest or is_known_unit(rest):
        return value, rest or None
    if rest in ("k", "K", "M", "G"):
        return value * {"k": 1e3, "K": 1e3, "M": 1e6, "G": 1e9}[rest], None
    return None


# --- What each column is -----------------------------------------------------


@dataclass
class Column:
    header: str
    cells: list[str]
    role: str = ""  # "param", "metric", "skip" or a fact: "note", "commit", "when", ...
    name: str = ""
    unit: str | None = None  # from the header
    forced: bool = False  # by an option

    def example(self) -> str:
        return next((c for c in self.cells if c), "")


@dataclass
class Options:
    param_cols: list[str] = field(default_factory=list)
    metric_cols: list[str] = field(default_factory=list)
    skip_cols: list[str] = field(default_factory=list)
    rename: dict[str, str] = field(default_factory=dict)  # as typed
    date_format: str | None = None


def map_columns(sheet: Sheet, options: Options, aliases: Mapping[str, str], known: Mapping[str, str]) -> tuple[list[Column], list[str]]:
    """Decide what every column is. `known` maps names in stored runs to "param" or
    "metric". Returns the columns and what the user should be told."""
    columns = [Column(h or f"column {i + 1}", [row[i] for row in sheet.rows]) for i, h in enumerate(sheet.headers)]
    notes: list[str] = []
    exported = is_export(sheet)
    if not exported and sum(bool(re.fullmatch(r"\d+(\.\d+)?", h)) for h in sheet.headers) >= 3:
        raise SheetError(
            "the column names are numbers. Either the row of names is missing, or this is a grid with one setting "
            "across the top; benchtab needs one row per run, with that setting in its own column"
        )
    for column in columns:
        if exported:
            m = re.fullmatch(r"(.*) \(([^()]*)\)", column.header)
            column.name, column.unit = (m[1], m[2]) if m else (column.header, None)
        else:
            column.name, column.unit = split_unit(column.header)
            column.name = aliases.get(column.name, column.name)
    for role, names in (("param", options.param_cols), ("metric", options.metric_cols), ("skip", options.skip_cols)):
        for wanted in names:
            for column in _find(columns, wanted):
                column.role, column.forced = role, True
    for old, new in options.rename.items():
        for column in _find(columns, old):
            name, unit = split_unit(new)
            if not name:
                raise SheetError(f"--rename needs OLD=NEW, got {old!r}")
            column.name, column.unit = name, unit or column.unit

    for column in columns:
        if not any(column.cells) and not column.forced:
            column.role = "skip"
    if exported:
        _assign_exported(columns, sheet)
    else:
        _assign_facts(columns, sheet, options, notes)
        _guess(columns, sheet, known)
    seen: Counter = Counter()
    for column in columns:
        seen[column.role, column.name] += 1
        if exported:  # here a repeated name is one metric in two kinds of unit, never both in a row
            continue
        if column.role in ("param", "metric") and (count := seen[column.role, column.name]) > 1:
            column.name = f"{column.name}_{count}"
    if not any(c.role == "metric" for c in columns):
        notes.append("no column looks like a result; name them with --metric-cols")
    return columns, notes


def _find(columns: list[Column], wanted: str) -> list[Column]:
    keys = {normalize_name(wanted), split_unit(wanted)[0]}
    found = [c for c in columns if normalize_name(c.header) in keys or split_unit(c.header)[0] in keys or c.name in keys]
    if not found:
        close = difflib.get_close_matches(wanted, [c.header for c in columns], n=2, cutoff=0.5)
        hint = f"did you mean {' or '.join(map(repr, close))}?" if close else f"there are: {', '.join(c.header for c in columns)}"
        raise SheetError(f"the file has no column {wanted!r}; {hint}")
    return found


def is_export(sheet: Sheet) -> bool:
    return sheet.headers[0] == "run" and WALL in sheet.headers and all(is_run_id(row[0]) for row in sheet.rows)


def _assign_exported(columns: list[Column], sheet: Sheet) -> None:
    after_wall = False
    for column in columns:
        if column.header == WALL:
            column.role, after_wall = "wall", True
        elif column.forced or column.role == "skip":
            continue
        elif column.header in EXPORTED and not after_wall:
            column.role = column.header
        elif column.header == "note" and after_wall:
            column.role = "note"
        elif re.fullmatch(r"repo\..+\.(sha|dirty)", column.header) and not after_wall:
            column.role = "repo"
        else:
            # A column added by hand may hold text, wherever it is.
            column.role = "metric" if after_wall and _numeric(column, sheet) else "param"
            column.name = re.sub(r"^(param|metric)\.", "", column.name)


def _assign_facts(columns: list[Column], sheet: Sheet, options: Options, notes: list[str]) -> None:
    taken = set()
    for column in columns:
        fact = _FACTS.get(column.name)
        values = [c for c in column.cells if c]
        if column.role or not fact or fact in taken or column.unit:
            continue
        if fact == "commit" and not all(re.fullmatch(r"[0-9a-fA-F]{6,40}", v) for v in values):
            continue
        if fact == "status" and not {v.lower() for v in values} <= {"completed", "failed", "interrupted"}:
            continue
        if fact == "when":
            try:
                read_dates(values, options.date_format)
            except SheetError as exc:
                if options.date_format:
                    raise
                if all(re.fullmatch(r"\d{1,2}[/.\-]\d{1,2}[/.\-]\d{2,4}.*", v) for v in values):
                    notes.append(f"{column.header} was left out: {exc}")
                    column.role = "skip"
                continue
        column.role = fact
        taken.add(fact)


def _numeric(column: Column, sheet: Sheet) -> bool:
    values = [c for c in column.cells if c.lower() not in _MISSING]
    return bool(values) and all(number(v, sheet.decimal_comma) for v in values)


def _guess(columns: list[Column], sheet: Sheet, known: Mapping[str, str]) -> None:
    """Settings usually stand left of the results, so the first column that is clearly a
    result divides the rest. Names in stored runs are better evidence and go first."""

    def is_result(column: Column) -> bool:
        if not any(number(c, sheet.decimal_comma) for c in column.cells):
            return False  # a time_unit, for instance
        shown = to_display(1, column.unit)[1]
        named = importance(column.name, column.unit) < 2 or _MEASURED.search(column.name)
        return bool(named) or bool(shown) and shown != "MB"

    open_ones = [c for c in columns if not c.role]
    numeric = {id(c) for c in columns if _numeric(c, sheet)}
    results = [
        i for i, c in enumerate(columns)
        if c.role == "metric" or not c.role and known.get(c.name, "metric") == "metric" and is_result(c)
    ]  # fmt: skip
    for column in open_ones:
        at = columns.index(column)
        if column.name in known:
            column.role = known[column.name]
        elif at in results:
            column.role = "metric"  # even with a few cells that aren't numbers: those are reported
        elif id(column) not in numeric:
            column.role = "param"
        elif results:
            column.role = "metric" if at > results[0] else "param"
        else:
            fractions = any((n := number(c, sheet.decimal_comma)) and n[0] % 1 for c in column.cells)
            column.role = "metric" if fractions else "param"


# --- Dates -------------------------------------------------------------------


def read_dates(values: Iterable[str], chosen: str | None = None) -> dict[str, float]:
    """Dates as epoch seconds. 03/04/2026 can be March or April, so such a column is used
    only if one of its dates settles the order."""
    values = list(values)
    if chosen:
        formats: Iterable[str] = (chosen,)
    else:
        parts = [m for v in values if (m := re.match(r"(\d{1,2})[/.\-](\d{1,2})[/.\-]\d{4}", v))]
        day_first, month_first = any(int(m[1]) > 12 for m in parts), any(int(m[2]) > 12 for m in parts)
        if parts and day_first == month_first:
            raise SheetError(f"dates like {parts[0][0]} can be read in two ways; add --date-format %d/%m/%Y or %m/%d/%Y")
        order = "%d/%m/%Y" if day_first else "%m/%d/%Y"
        formats = [*_DATE_FORMATS, *(order + clock for clock in ("", " %H:%M", " %H:%M:%S", " %I:%M %p"))]
    return {v: _read_date(v, formats, bool(chosen)) for v in values}


def _read_date(text: str, formats: Iterable[str], exact: bool) -> float:
    found = None
    if not exact:
        try:
            found = datetime.datetime.fromisoformat(text)
        except ValueError:
            text = re.sub(r"^(\d{1,2})[.\-](\d{1,2})[.\-](\d{4})", r"\1/\2/\3", text)
    for pattern in formats if not found else ():
        try:
            found = datetime.datetime.strptime(text, pattern)
            break
        except ValueError:
            continue
    if not found or not 1990 <= found.year <= 2200:
        raise SheetError(f"{text!r} is not a date benchtab can read" + (" with this --date-format" if exact else ""))
    return found.timestamp()


# --- Rows to runs ------------------------------------------------------------


@dataclass
class Imported:
    runs: list[Run] = field(default_factory=list)
    known: int = 0  # rows left out because they were imported before
    notes: list[str] = field(default_factory=list)


def to_runs(
    sheet: Sheet, columns: list[Column], *, file: str, program: str | None, date_format: str | None,
    stored: set[str], trashed: set[str], imported: set[str], now: float | None = None,
) -> Imported:  # fmt: skip
    """One run per row. `stored` and `trashed` are run ids, `imported` the row hashes of
    earlier imports: rows found there are not added twice."""
    result = Imported()
    batch = new_run_id(now)
    by_role: dict[str, Column] = {c.role: c for c in columns if c.role not in ("param", "metric", "skip", "repo")}
    exported = "run" in by_role  # then the ids hold the dates, exactly
    dated = "when" in by_role and not exported
    dates = read_dates([c for c in by_role["when"].cells if c], date_format) if dated else {}
    if program is None and ("program" not in by_role or not all(by_role["program"].cells)):
        raise SheetError("which program are these results from? Add --program NAME, the name benchtab ls shows for new runs")
    unreadable: dict[str, list[str]] = {}
    summaries: list[int] = []
    repeats: Counter = Counter()
    params = [(c, c.cells if exported else _param_texts(c, sheet)) for c in columns if c.role == "param"]
    began = (time.time() if now is None else now) - len(sheet.rows) / 1000

    for at, row in enumerate(sheet.rows):
        if not exported and next(filter(None, row)).lower() in _SUMMARY and any(not c.cells[at] for c, _ in params):
            summaries.append(sheet.line_numbers[at])
            continue
        content = json.dumps([[h, c] for h, c in zip(sheet.headers, row, strict=True) if c])
        repeats[content] += 1  # two equal rows are two runs
        digest = hashlib.sha256(f"{repeats[content]} {content}".encode()).hexdigest()

        def fact(role: str, at: int = at) -> str:
            return by_role[role].cells[at] if role in by_role else ""

        run_id = fact("run")
        if run_id in stored or digest in imported:
            result.known += 1
            continue
        when = dates.get(fact("when"))
        if not exported or run_id in trashed:
            started = run_time(run_id) if exported else began if when is None else when
            run_id = new_run_id(started + at / 1000)  # rows of one day keep their order
        run = Run(id=run_id, source="import", parent=batch, program=program or fact("program"), note=fact("note"))
        run.deps = {"import": {"file": file, "row": sheet.line_numbers[at], "sha256": digest, "dated": exported or when is not None}}
        run.status = fact("status").lower() or "completed"
        run.exit_code = int(fact("exit_code")) if re.fullmatch(r"\d+", fact("exit_code")) else None
        run.wall_seconds = value[0] if (value := number(fact("wall"), sheet.decimal_comma)) else None
        run.code = {"sha": fact("commit").lower() or None, "dirty": {"yes": True, "no": False}.get(fact("dirty"))}
        for column in columns:
            if column.role == "repo" and column.cells[at]:
                _, name, what = re.split(r"^repo\.(.+)\.(sha|dirty)$", column.header)[:3]
                cell = column.cells[at]
                run.code.setdefault("repos", {}).setdefault(name, {})[what] = cell if what == "sha" else cell == "yes"
        if fact("host"):
            run.machine = {"hostname": fact("host")}
        run.params = {c.name: texts[at] for c, texts in params if texts[at]}
        for column in columns:
            cell = column.cells[at]
            if column.role != "metric" or cell.lower() in _MISSING:
                continue
            if found := number(cell, sheet.decimal_comma):
                run.metrics[column.name] = Metric(found[0], found[1] or column.unit)
            else:
                unreadable.setdefault(column.header, []).append(cell)
        result.runs.append(run)
    if summaries:
        lines = ", ".join(map(str, summaries))
        result.notes.append(f"row{'s' if len(summaries) > 1 else ''} {lines} left out: a summary of other rows, not a run")
    for header, cells in unreadable.items():
        result.notes.append(f"{header}: {len(cells)} cell{'s' if len(cells) > 1 else ''} left empty because it's not a number, e.g. {cells[0]!r}")
    return result


def _param_texts(column: Column, sheet: Sheet) -> list[str]:
    """Spell values as a command line would: `1,000` and `8.0` become `1000` and `8`."""
    if not _numeric(column, sheet):
        return [c.lower() if c in ("TRUE", "FALSE", "True", "False") else c for c in column.cells]
    texts = []
    for cell in column.cells:
        found = None if cell.lower() in _MISSING else number(cell, sheet.decimal_comma)
        if found and re.fullmatch(r"[-+\d.,]+", cell):  # as text, because a long seed doesn't fit a float
            cell = cell.replace(".", "").replace(",", ".") if sheet.decimal_comma else cell.replace(",", "")
            cell = re.sub(r"\.0*$", "", cell)
        texts.append(cell if found else "")  # `4k` stays as it is
    return texts


# --- Writing -----------------------------------------------------------------


def plain(value: float) -> str:
    """Every digit, and no `.0` after a whole number."""
    return str(int(value)) if value == int(value) and abs(value) < 1e15 else repr(value)


def write(records: list[Record], out) -> None:
    """One row per run with everything `ls` can show. Never the output, diffs or environment."""
    repos = dict.fromkeys(name for r in records for name in r.facts if name.startswith("repo."))
    params = dict.fromkeys(name for r in records for name in r.params)
    fixed = {*EXPORTED, *repos, "wall", "note"}
    metrics = []  # (header, name, unit shown, whether to convert)
    for name in dict.fromkeys(name for r in records for name in r.metrics):
        printed = dict.fromkeys(r.printed[name].unit for r in records if name in r.metrics)
        title = f"metric.{name}" if name in fixed or name in params else name
        for unit in printed if len(printed) == 1 else dict.fromkeys(r.units[name] for r in records if name in r.metrics):
            metrics.append((f"{title} ({unit})" if unit else title, name, unit, len(printed) > 1))

    table = csv.writer(out, lineterminator="\n")
    table.writerow([*EXPORTED, *repos, *(f"param.{p}" if p in fixed else p for p in params), WALL, *(m[0] for m in metrics), "note"])
    for r in records:
        run, facts = r.run, r.facts
        when = datetime.datetime.fromtimestamp(run_time(run.id)).strftime("%Y-%m-%d %H:%M:%S")
        row = [run.id, when, run.program, run.status, run.exit_code, facts["sha"], facts["dirty"], facts["host"]]
        row += [_full_sha(run, name) if name.endswith(".sha") else facts.get(name) for name in repos]
        row += [r.params.get(name) for name in params]
        row.append(None if run.wall_seconds is None else plain(run.wall_seconds))
        for _, name, unit, convert in metrics:
            if name not in r.metrics or (r.units if convert else {name: unit})[name] != unit:
                row.append(None)
            else:
                row.append(plain(r.metrics[name] if convert else r.printed[name].value))
        table.writerow(["" if cell is None else cell for cell in [*row, run.note]])


def _full_sha(run: Run, column: str) -> str | None:
    return (run.code.get("repos") or {}).get(column.removeprefix("repo.").removesuffix(".sha"), {}).get("sha")
