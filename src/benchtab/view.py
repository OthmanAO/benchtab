"""Draws the tables: `ls` has a row per run, `compare` a column per run.

    Run -> Record     aliases applied, units converted, facts named
        -> select()   status, --since, --where, one program at a time
        -> Column     one per name and unit; those that never change go in one line below
        -> table      as many columns as fit, then what the reader should know about it

Nothing here changes what is stored.
"""

import difflib
import re
import sys
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field

from rich.cells import cell_len
from rich.console import Console
from rich.text import Text

from .parse import CONFIG_PREFIX, format_numbers, importance, normalize_name, to_display
from .store import Metric, Run, run_time, short_id

MAX_CELL = 32  # characters; longer text keeps its start and end
GAP = 2  # spaces between columns
STYLES = {"fact": "dim", "param": "cyan", "metric": "bold"}


class ViewError(Exception):
    """A question about the runs that can't be answered, with a message fit for one line."""


class NoColumn(ViewError):
    pass


# --- Records -----------------------------------------------------------------


@dataclass
class Record:
    """One run with the names and units the reader sees."""

    run: Run
    params: dict[str, str]
    metrics: dict[str, float]
    units: dict[str, str | None]  # of the metrics
    facts: dict[str, object]
    printed: dict[str, Metric]  # the metrics as the program printed them


def read(run: Run, aliases: Mapping[str, str]) -> Record:
    params, metrics = _renamed(run.params, aliases), _renamed(run.metrics, aliases)
    shown = {metrics[name]: to_display(m.value, m.unit) for name, m in run.metrics.items()}
    code, machine = run.code, run.machine
    facts = {
        "run": short_id(run.id),
        "program": run.program,
        "status": run.status,
        "exit_code": run.exit_code,
        "commit": _commit(code),
        "sha": code.get("sha"),
        "branch": code.get("branch"),
        "dirty": _yes_no(code.get("dirty")),
        "program_sha256": (code.get("program") or {}).get("sha256"),
        "settings_sha256": (run.deps.get("project") or {}).get("sha256"),  # .benchtab.toml
        "host": str(machine.get("hostname") or "").split(".")[0] or None,  # laptops gain and lose .local
        "os": machine.get("os"),
        "kernel": machine.get("kernel"),
        "cpu": machine.get("cpu"),
        "capture": run.capture,
        "source": run.source,
        "wall": None if run.wall_seconds is None else round(run.wall_seconds, 3),
        "note": run.note or None,
    }
    for name, repo in (code.get("repos") or {}).items():
        facts[f"repo.{name}.sha"] = _commit(repo)
        facts[f"repo.{name}.dirty"] = _yes_no(repo.get("dirty"))
    return Record(
        run,
        {params[name]: str(value) for name, value in run.params.items()},
        {name: value for name, (value, _) in shown.items()},
        {name: unit for name, (_, unit) in shown.items()},
        facts,
        {metrics[name]: m for name, m in run.metrics.items()},
    )


def _renamed(names: Iterable[str], aliases: Mapping[str, str]) -> dict[str, str]:
    """The name to show for each of a run's names. One that is taken in this run is not
    used, because one of the two values would disappear."""
    shown = {name: name for name in names}
    for name in shown if aliases else ():
        new = aliases.get(normalize_name(name), name)
        if new not in shown and new not in shown.values():
            shown[name] = new
    return shown


def _commit(code: Mapping) -> str | None:
    return code["sha"][:7] if code.get("sha") else None


def _yes_no(value: bool | None) -> str | None:
    return None if value is None else "yes" if value else "no"


def finder(records: list[Record], wanted: str) -> tuple[str, set[str], Callable[[Record], object]]:
    """Look a column up as the user typed it: its kind, its real names, and how to read it."""
    key = normalize_name(re.sub(r"\[[^\]]*\]$", "", wanted))  # `latency[ms]`, as a header shows it
    every: dict[str, None] = {}
    for kind, part in (("param", "params"), ("metric", "metrics"), ("fact", "facts")):
        known = dict.fromkeys(name for r in records for name in getattr(r, part))
        every |= known
        if names := {name for name in known if normalize_name(name) == key}:
            return kind, names, lambda r, p=part, n=names: next((getattr(r, p)[x] for x in n if x in getattr(r, p)), None)
    # `iodepth` finds `cfg.iodepth`, unless files have several settings of that name
    inside = {name for name in every if name.startswith(CONFIG_PREFIX) and normalize_name(name.rpartition(".")[2]) == key}
    if len(inside) == 1:
        return finder(records, *inside)
    if inside:
        raise ViewError(f"several columns are called {wanted!r}: {', '.join(sorted(inside))}")
    metrics = {name for r in records for name in r.run.metrics if f"{normalize_name(name)}_count" == key}
    if metrics:  # how many times a metric was printed
        return "fact", {wanted}, lambda r: next((r.run.metrics[x].count for x in metrics if x in r.run.metrics), None)
    close = difflib.get_close_matches(key, every, n=3)
    hint = f"did you mean {' or '.join(close)}?" if close else f"there are: {', '.join(list(every)[:20])}"
    raise NoColumn(f"no column {wanted!r}; {hint}")


# --- Choosing runs -----------------------------------------------------------

_CONDITION = re.compile(r"\s*([^=!<>~]+?)\s*(!=|<=|>=|==|=|<|>|~)\s*(.*?)\s*", re.DOTALL)


@dataclass
class Condition:
    name: str
    operator: str
    value: str

    @classmethod
    def parse(cls, text: str) -> "Condition":
        if not (m := _CONDITION.fullmatch(text)):
            raise ViewError(f"--where needs NAME=VALUE (or != < <= > >= ~), got {text!r}")
        return cls(m[1], "=" if m[2] == "==" else m[2], m[3])

    def test(self, records: list[Record]) -> Callable[[Record], bool]:
        kind, _, get = finder(records, self.name)
        wanted = _number(self.value)
        if kind == "metric" and wanted is None and self.operator not in ("~", "=", "!="):
            unit = next((r.units[n] for r in records for n in r.units if normalize_name(n) == normalize_name(self.name)), None)
            raise ViewError(f"{self.name} is a number{f' in {unit}' if unit else ''}, so compare it with one, not {self.value!r}")

        def matches(record: Record) -> bool:
            found = get(record)
            if found is None:
                return self.operator == "!="
            if self.operator == "~":
                return self.value.lower() in str(found).lower()
            a, b = _number(found), wanted
            if a is None or b is None:
                a, b = str(found), self.value
            return {"=": a == b, "!=": a != b, "<": a < b, "<=": a <= b, ">": a > b, ">=": a >= b}[self.operator]

        return matches


def _number(value: object) -> float | None:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return None if number != number else number


@dataclass
class Selection:
    records: list[Record] = field(default_factory=list)
    title: str = ""
    hidden: list[str] = field(default_factory=list)  # what was left out and how to see it


def select(
    records: list[Record],
    *,
    program: str | None = None,
    all_programs: bool = False,
    unfinished: bool = False,
    since: float | None = None,
    where: Iterable[Condition] = (),
) -> Selection:
    """The runs `ls` shows: finished runs of the program that ran last, unless told otherwise."""
    where = list(where)
    unfinished = unfinished or any(normalize_name(c.name) in ("status", "exit_code") for c in where)
    result = Selection()
    if since is not None:
        records = [r for r in records if run_time(r.run.id) >= since]
    if not unfinished:
        kept = [r for r in records if r.run.status == "completed" and r.run.kind == "run"]
        stopped = sum(r.run.status != "completed" for r in records)
        if stopped:
            result.hidden.append(f"{stopped} failed or interrupted hidden (--all)")
        records = kept

    # Latest first, but a mistyped command must not take the place of the real benchmark.
    latest = sorted(reversed(records), key=lambda r: r.run.status != "completed" or r.run.kind != "run")
    names = list(dict.fromkeys(r.run.program for r in latest))
    if program is not None:
        if records and program not in names:
            raise ViewError(f"no runs of {program!r}; there are: {', '.join(names)}")
        records = [r for r in records if r.run.program == program]
    elif not all_programs and len(names) > 1:
        shown = [r for r in records if r.run.program == names[0]]
        parents = {r.run.parent for r in shown}
        shown = [r for r in records if r.run.program == names[0] or r.run.id in parents]
        others = ", ".join(names[1:4]) + (", ..." if len(names) > 4 else "")
        count = len(records) - len(shown)
        result.hidden.append(
            f"{count} run{'s' if count > 1 else ''} of other programs hidden: {others} (--program NAME or --all-programs)"
        )
        records = shown
    for test in [c.test(records) for c in where] if records else ():
        records = [r for r in records if test(r)]

    result.records = records
    names = list(dict.fromkeys(r.run.program for r in records))
    what = names[0] if len(names) == 1 else f"{len(names)} programs" if names else program or "benchtab"
    result.title = f"{what}: {len(records)} run{'' if len(records) == 1 else 's'}"
    return result


def sort(records: list[Record], name: str, descending: bool) -> list[Record]:
    """By any column. Numbers sort as numbers, and runs without a value go last."""
    get = finder(records, name)[2]
    have = [r for r in records if get(r) is not None]

    def key(record: Record) -> tuple:
        number = _number(get(record))
        return (1, 0.0, str(get(record))) if number is None else (0, number, "")

    return sorted(have, key=key, reverse=descending) + [r for r in records if get(r) is None]


# --- Columns -----------------------------------------------------------------


@dataclass
class Column:
    name: str
    kind: str  # "fact", "param" or "metric"
    values: list  # one per run; None where the run has none
    unit: str | None = None

    def constant(self) -> bool:
        return self.values[0] is not None and all(v == self.values[0] for v in self.values)

    def texts(self) -> list[str]:
        numbers = [v for v in self.values if isinstance(v, float)]
        shown = iter(format_numbers(numbers))
        return ["" if v is None else next(shown) if isinstance(v, float) else tidy(str(v)) for v in self.values]

    def numeric(self) -> bool:
        return all(v is None or _number(v) is not None for v in self.values)

    def summary(self) -> str:
        """`name=value` for a column that never changes."""
        return f"{self.name}={self.texts()[0]}{f' {self.unit}' if self.unit else ''}"


def tidy(text: str) -> str:
    """One line of plain characters. The middle is cut, since paths differ at the end."""
    text = "".join(c if c.isprintable() else repr(c)[1:-1] for c in text)
    if len(text) > MAX_CELL:
        text = text[: MAX_CELL // 2 - 1] + "\u2026" + text[-MAX_CELL // 2 :]
    return text


def param_columns(records: list[Record]) -> list[Column]:
    names = dict.fromkeys(name for r in records for name in r.params)
    return [Column(name, "param", [r.params.get(name) for r in records]) for name in names]


def metric_columns(records: list[Record]) -> list[Column]:
    """One column per metric, or one per unit when its units can't be converted."""
    columns = []
    for name in dict.fromkeys(name for r in records for name in r.metrics):
        units = dict.fromkeys(r.units[name] for r in records if name in r.metrics)
        for unit in units:
            values = [r.metrics[name] if name in r.metrics and r.units[name] == unit else None for r in records]
            columns.append(Column(f"{name}[{unit}]" if len(units) > 1 and unit else name, "metric", values, unit))
    return sorted(columns, key=lambda c: importance(c.name.partition("[")[0], c.unit))


def fact_column(records: list[Record], name: str) -> Column:
    return Column(name, "fact", [r.facts.get(name) for r in records], "s" if name == "wall" else None)


def _present(records: list[Record], name: str) -> list[Column]:
    """A fact's column, unless no run has it."""
    return [c for c in [fact_column(records, name)] if any(v is not None for v in c.values)]


def _varying_facts(records: list[Record]) -> tuple[list[Column], list[Column]]:
    """Code versions, split into those that differ and those that don't."""
    names = ["commit", *dict.fromkeys(n for r in records for n in r.facts if n.startswith("repo."))]
    columns = [c for n in names for c in _present(records, n)]
    return [c for c in columns if not c.constant()], [c for c in columns if c.constant()]


# --- What the reader should know ---------------------------------------------


def marks(record: Record) -> str:
    run = record.run
    found = "*" if run.code.get("dirty") else ""
    found += "!" if run.capture_incomplete else ""
    return found + ("?" if run.kind == "run" and run.status == "completed" and not run.metrics else "")


def _notes(records: list[Record], columns: Iterable[Column]) -> list[str]:
    """Reasons why these runs may not be comparable, and what the marks mean."""
    notes = []
    for name, message in (
        ("host", "these runs come from different machines ({}), so the code may not explain the difference"),
        ("kernel", "the kernel changed between these runs ({}), so the code may not explain the difference"),
    ):
        values = list(dict.fromkeys(r.facts[name] for r in records if r.facts[name]))
        if len(values) > 1:
            notes.append("warning: " + message.format(", ".join(map(str, values[:4]))))
            break
    if len({r.run.capture for r in records}) > 1:
        notes.append("warning: some of these runs used --pty, which can change what a program prints")
    split = dict.fromkeys(c.name.partition("[")[0] for c in columns if c.kind == "metric" and "[" in c.name)
    for name in split:
        notes.append(f"warning: {name} was printed in units that can't be converted, so it has a column for each")
    seen = "".join(marks(r) for r in records)
    legend = {"*": "had uncommitted changes", "!": "not everything was recorded", "?": "no metrics found"}
    if used := [f"{mark} {meaning}" for mark, meaning in legend.items() if mark in seen]:
        notes.append("   ".join(used))
    return notes


# --- Drawing -----------------------------------------------------------------


class _Console(Console):
    def on_broken_pipe(self) -> None:
        raise  # rich would exit with 1, but `benchtab ls | head` is fine


class Screen:
    """Where tables go. `width` is None when the output is not a terminal: then nothing
    is left out, so `grep` and `less -S` see every column."""

    def __init__(self, width: int | None, file=None):
        self.width = width
        self.console = _Console(width=width or 100_000, highlight=False, markup=False, emoji=False, file=file or sys.stdout)

    def line(self, text: str, style: str = "") -> None:
        self.console.print(Text(text, style=style), soft_wrap=True)

    def same(self, columns: list[Column], runs: int) -> None:
        """One line for everything that never changes."""
        if not columns:
            return
        text, items = f"Same in {'both' if runs == 2 else f'all {runs}'}:", [c.summary() for c in columns]
        for at, item in enumerate(items):
            rest = f"  +{len(items) - at} more"
            if self.width and at and cell_len(f"{text}  {item}") + (len(rest) if at < len(items) - 1 else 0) > self.width:
                text += rest
                break
            text += f"  {item}"
        self.line(text, "dim")


    def table(self, rows: list[list[tuple[str, str]]], right: list[bool]) -> None:
        """Rows of (text, style) cells. Drawn here because rich takes seconds for thousands of rows."""
        widths = [max(cell_len(row[i][0]) for row in rows) for i in range(len(right))]
        for row in rows:
            line, owed = Text(), 0  # owed: spaces to add before the next text, so no line ends in spaces
            for (text, style), width, to_right in zip(row, widths, right, strict=True):
                free = width - cell_len(text)
                if text:
                    line.append(" " * (owed + free * to_right))
                    line.append(text, style=style)
                    owed = 0 if to_right else free
                else:
                    owed += free
                owed += GAP
            self.console.print(line, no_wrap=True, overflow="ellipsis")


def _when(run: Run) -> str:
    if run.source == "import" and not (run.deps.get("import") or {}).get("dated"):
        return "imported"  # its id holds the time of the import, which would mislead here
    started = time.localtime(run_time(run.id))
    return time.strftime("%m-%d %H:%M" if started.tm_year == time.localtime().tm_year else "%Y-%m-%d", started)


def _width(column: Column) -> int:
    lines = [column.name, column.unit or "", *column.texts()]
    return max(map(cell_len, lines)) + GAP


def fit(params: list[Column], metrics: list[Column], room: int | None) -> tuple[list[Column], int]:
    """As many columns as fit, and how many were left out. Parameters come first, but
    leave at least half of the space for results."""
    if room is None:
        return params + metrics, 0

    def take(columns: list[Column], space: int) -> tuple[list[Column], int]:
        taken = []
        for column in columns:
            if _width(column) > space:
                break
            taken.append(column)
            space -= _width(column)
        return taken, space

    needed = sum(map(_width, metrics))
    left, _ = take(params, max(room - needed, room // 2))
    right, _ = take(metrics, room - sum(map(_width, left)))
    return left + right, len(params) + len(metrics) - len(left) - len(right)


def _id_texts(records: list[Record]) -> list[str]:
    return [f"{short_id(r.run.id)} {marks(r)}".rstrip() for r in records]


def show_runs(screen: Screen, chosen: Selection, wanted: list[str] = (), default: list[str] = ()) -> None:
    """`benchtab ls`. `wanted` are the columns of --cols, `default` those of the project."""
    records = chosen.records
    if not records:
        screen.line("No runs to show." if chosen.hidden else "No runs yet. Record one with: benchtab run -- COMMAND")
        for text in chosen.hidden:
            screen.line(text, "dim")
        return

    ids = Column("run", "fact", _id_texts(records))
    lead, same, notes = [Column("when", "fact", [_when(r.run) for r in records])], [], []
    metrics = metric_columns(records)
    about_default = []
    if default and not wanted:
        wanted, about_default = _default_columns(records, default)
    if wanted:
        middle, metrics = _wanted_columns(records, wanted, metrics), []
    else:
        for name in ("program", "status"):
            column = fact_column(records, name)
            if not column.constant() or (name == "status" and column.values[0] != "completed"):
                lead.append(column)
        facts, same_facts = _varying_facts(records)
        lead += facts
        middle = param_columns(records)
        if len(records) > 1:
            same = [c for c in middle if c.constant()] + same_facts + [c for c in metrics if c.constant()]
        else:
            lead += same_facts
        middle, metrics = [c for c in middle if c not in same], [c for c in metrics if c not in same]
        metrics += _present(records, "wall")
        notes = _present(records, "note")

    fixed = [ids, *lead]
    room = screen.width - sum(map(_width, fixed + notes)) if screen.width else None
    shown, left_out = fit(middle, metrics, room)

    columns = [*fixed, *shown, *notes]
    rows = [[(c.name, STYLES[c.kind]) for c in columns]]
    if any(c.unit for c in columns):
        rows.append([(c.unit or "", "dim") for c in columns])
    rows += zip(*([(t, "dim" if c in (ids, lead[0]) else "") for t in c.texts()] for c in columns), strict=True)

    screen.line(chosen.title, "bold")
    screen.table(rows, [c.numeric() and c.kind != "fact" or c.name == "wall" for c in columns])
    if left_out:
        screen.line(f"+{left_out} more column{'s' if left_out > 1 else ''} (choose with --cols a,b,c)", "dim")
    screen.same(same, len(records))
    for text in _notes(records, columns):
        screen.line(text, "yellow" if text.startswith("warning") else "dim")
    for text in about_default + chosen.hidden:
        screen.line(text, "dim")


def _default_columns(records: list[Record], names: list[str]) -> tuple[list[str], list[str]]:
    """Those of the project's columns that these runs have, and what the reader should
    know: a setting that differs must not stay hidden without a word."""
    wanted, absent, notes, shown = [], [], [], set()
    for name in names:
        try:
            shown |= finder(records, name)[1]
            wanted.append(name)
        except NoColumn:
            absent.append(name)
        except ViewError as exc:
            notes.append(str(exc))
    if absent:
        notes.append(f"default columns that these runs don't have: {', '.join(absent)}")
    if wanted:
        differ = [c.name for c in param_columns(records) + _varying_facts(records)[0] if not c.constant() and c.name not in shown]
        more = f" (+{len(differ) - 8} more)" if len(differ) > 8 else ""
        also = f"; also different: {', '.join(differ[:8])}{more}" if differ else ""
        notes.append(f"columns chosen by .benchtab.toml{also}; --cols all shows every column")
    return wanted, notes


def _wanted_columns(records: list[Record], wanted: list[str], metrics: list[Column]) -> list[Column]:
    columns = []
    for name in wanted:
        kind, names, get = finder(records, name)
        if kind == "metric":
            columns += [c for c in metrics if any(c.name == n or c.name.startswith(f"{n}[") for n in names)]
        else:
            label = min(names)
            columns.append(Column(label, kind, [get(r) for r in records], "s" if label == "wall" else None))
    return columns


def show_mapping(screen: Screen, rows: list[tuple[str, str, str]]) -> None:
    """What `benchtab import` made of each column: its header, its role, an example."""
    head = [("column", "dim"), ("becomes", "dim"), ("example", "dim")]
    screen.table([head, *([(tidy(a), ""), (b, "bold"), (tidy(c), "dim")] for a, b, c in rows)], [False] * 3)


def show_comparison(screen: Screen, records: list[Record]) -> None:
    """`benchtab compare`: a column per run, with each metric's change from the first."""
    fitting = records
    params, metrics = param_columns(records), metric_columns(records)
    facts, same_facts = _varying_facts(records)
    same = [c for c in params if c.constant()] + same_facts + [c for c in metrics if c.constant()]
    if len(records) == 1:
        same, facts = [], facts + same_facts
    rows = [Column("when", "fact", [_when(r.run) for r in records])]
    for name in ("program", "status", "host"):
        column = fact_column(records, name)
        if not column.constant() and any(column.values) or (name == "status" and column.values[0] != "completed"):
            rows.append(column)
    rows += facts + [c for c in params if c not in same] + [c for c in metrics if c not in same]
    rows += _present(records, "wall") + _present(records, "note")

    cells = [_with_change(c) for c in rows]
    labels = [f"{c.name} ({c.unit})" if c.unit else c.name for c in rows]
    heads = _id_texts(records)
    if screen.width:
        room = screen.width - max(map(cell_len, labels)) - GAP
        for at in range(len(records)):
            room -= max(cell_len(t) for t in (heads[at], *(row[at] for row in cells))) + GAP
            if room < -GAP and at:
                fitting = records[:at]
                break

    lines = [[("", ""), *((head, "bold") for head in heads[: len(fitting)])]]
    for column, label, texts in zip(rows, labels, cells, strict=True):
        lines.append([(label, STYLES[column.kind]), *((text, "") for text in texts[: len(fitting)])])
    screen.table(lines, [False] + [True] * len(fitting))
    if len(fitting) < len(records):
        screen.line(f"+{len(records) - len(fitting)} more runs don't fit; benchtab ls shows a row per run", "dim")
    screen.same(same, len(records))
    for text in _notes(records, metrics):
        screen.line(text, "yellow" if text.startswith("warning") else "dim")


def _with_change(column: Column) -> list[str]:
    texts, first = column.texts(), column.values[0]
    if (column.kind != "metric" and column.name != "wall") or not first:
        return texts
    changes = ["" if v is None else f" ({(v - first) / abs(first):+.1%})" for v in column.values[1:]]
    return [texts[0], *(t + c for t, c in zip(texts[1:], changes, strict=True))]
