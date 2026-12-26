"""The commands. Each one reads its options, calls the other modules and prints.

    run      parse -> gather -> launch -> extract -> save -> end like the program
    watch    run, for a script: each benchmark it calls becomes a run of its own
    ls, compare            store -> view
    import, export         sheet -> store, store -> sheet
    note, where, rm, restore, gc      store

The table goes to stdout. Everything `run` says goes to stderr, because stdout belongs to
the benchmark.
"""

import sys

from . import ENV_PREFIX, NAME, __version__

if sys.platform.startswith("win"):  # before the imports below, which fail there
    raise SystemExit(f"{NAME}: Windows is not supported; use Linux, macOS or WSL")

import argparse
import contextlib
import datetime
import os
import re
import shlex
import shutil
import signal
import time
from collections import Counter
from pathlib import Path

from . import shell
from .capture import CaptureError, Facts, Outcome, exit_like, gather, hold_signals, join_parent, launch
from .config import read_settings, read_stdin
from .extract import Pattern, compile_pattern, extract
from .parse import format_numbers, importance, label_params, normalize_name, parse_argv, scrub_text, split_unit, to_display
from .project import Project, ProjectError, find_project, read_project
from .results import ResultFiles, find_results
from .store import Run, Store, StoreError, find_store, short_id
from .watch import KNOWN, WatchError, find_programs, stand_ins, without_stand_ins


class Problem(Exception):
    """Something the user has to fix, with a message fit to print as one line."""


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")  # file names and arguments may not be valid text
    from_view = ()
    try:
        args = _parser().parse_args(argv)
        if args.command not in (_run, _watch):  # which don't wait for the table library to load
            from .sheet import SheetError
            from .view import ViewError

            from_view = (ViewError, SheetError)
        return args.command(args) or 0
    except (Problem, StoreError, CaptureError, WatchError, ProjectError, *from_view) as exc:
        say(str(exc))
        return 2
    except KeyboardInterrupt:
        exit_like(Outcome(exit_code=130, signal=signal.SIGINT))
    except BrokenPipeError:  # e.g. benchtab ls | head
        os.dup2(os.open(os.devnull, os.O_WRONLY), 1)
        return 0


def say(text: str, file: str | None = None) -> None:
    """Print a line for the user, or leave it in `file` for `watch` to print."""
    if not file:
        try:
            print(f"{NAME}: {text}", file=sys.stderr, flush=True)
        except OSError:  # the terminal or pipe is gone, which must not cost the user a run
            os.dup2(os.open(os.devnull, os.O_WRONLY), 2)
        return
    with contextlib.suppress(OSError), open(file, "a", errors="backslashreplace") as messages:
        messages.write(" ".join(text.splitlines()) + "\n")  # one write, so parallel runs don't mix


# --- run and watch -----------------------------------------------------------


def _run(args: argparse.Namespace) -> None:
    command = _command(args, "run -- ./bench --threads 8")
    os.environ["PATH"] = without_stand_ins(os.environ.get("PATH", os.defpath))
    try:
        _, outcome, _ = _record(args, command)
    except (Problem, StoreError, CaptureError, ProjectError) as exc:  # all from before the benchmark started
        if not args.messages:
            raise
        # The script around us doesn't know about benchtab, so its benchmark runs anyway.
        say(f"warning: a run of {args.program} was not recorded: {exc}", args.messages)
        signal.signal(signal.SIGPIPE, signal.SIG_DFL)  # Python ignores it, and exec would keep that
        os.execv(command[0], command)
    exit_like(outcome)


def _watch(args: argparse.Namespace) -> None:
    command = _command(args, "watch --record sysbench -- ./sweep.sh")
    names = _names(args.record)
    path = os.environ["PATH"] = without_stand_ins(os.environ.get("PATH", os.defpath))
    project = _project(args)
    script = shell.find_script(command)
    by_path = shell.find_calls(script.text, names or {*KNOWN, *project.record}) if script else []
    if args.fix:
        return _fix(script, by_path, names or [*KNOWN, *project.record], command)
    usual = [] if names else [name for name in project.record if shutil.which(name, path=path)]
    wanted = names or usual
    if by_path:
        for call in by_path[:5]:
            say(f"warning: {script.path} line {call.line} calls {call.program} by its path, so this call is not recorded")
        more = f" ({len(by_path) - 5} more like these)" if len(by_path) > 5 else ""
        fixing = shlex.join([NAME, "watch", "--fix", *(f"--record={name}" for name in names), "--", *command])
        say(f"to change the script{more}: {fixing}")
        only = {call.program for call in by_path if not shutil.which(call.program, path=path)}
        wanted = [name for name in wanted if name not in only]
        if not any(shutil.which(name, path=path) for name in wanted or ([] if names else KNOWN)):
            raise Problem("nothing else in it can be recorded, so it was not started")
    elif project.record and not wanted:
        raise Problem(f"none of the programs to record in {_shown(project)} is on your PATH: {', '.join(project.record)}")
    programs = find_programs(wanted, path)
    store, _ = _open_store(args)
    store.check_writable()
    if not names and not args.quiet:
        source = f" (from {_shown(project)})" if usual else ""
        say(f"recording calls to {', '.join(programs)}{source}; choose others with --record")
    options = ["--dir", str(store.path.absolute()), *_options_for_calls(args)]
    if project.path:  # the script may call a benchmark from a folder outside the project
        options += ["--settings", str(project.path)]
    with stand_ins(programs, options, path, store.path) as made:
        run, outcome, warnings = _record(args, command, watch_path=made.path)
        messages = Counter(text for text in made.messages if text not in warnings)
    for text, times in list(messages.items())[:10]:
        say(text + (f" ({times} times)" if times > 1 else ""))
    if len(messages) > 10:
        say(f"... and {len(messages) - 10} more messages like these")

    calls = []
    for run_id in outcome.children:
        with contextlib.suppress(StoreError):  # it was not saved, which has its own message
            calls.append(store.load(run_id))
    calls = [call for call in calls if call.kind == "run"]
    counts = Counter(call.program for call in calls)
    missed = [name for name in names or programs if not counts[name]] if names or not (calls or by_path) else []
    if missed := [name for name in missed if name not in {call.program for call in by_path or ()}]:
        say(
            f"warning: no call to {' or '.join(missed)} was recorded. A script gets past {NAME} if it calls a program by "
            f"its path (./{missed[0]}), through sudo, or changes PATH; put `{NAME} run --` in front of such a call"
        )
    if calls and not args.quiet:
        failed = sum(call.status != "completed" for call in calls)
        parts = ", ".join(f"{count} {program}" for program, count in counts.items())
        say(f"recorded {_count(len(calls))}: {parts}{f' ({failed} not completed)' if failed else ''}; see {NAME} ls")
    exit_like(outcome)


def _fix(script: shell.Script | None, calls: list[shell.Call] | None, names: list[str], command: list[str]) -> None:
    """Show how the script would change, and change it after a yes. Doesn't run it."""
    if script is None or calls is None:
        why = "is not a shell script" if script is None else "could not be understood"
        raise Problem(f"{script.path if script else command[0]} {why}, so put `{NAME} run --` in front of its benchmarks yourself")
    if not calls:
        say(f"{script.path} calls none of these by path: {', '.join(names)}. Look for another with --record NAME")
        return
    if not shutil.which(NAME):
        raise Problem(f"{NAME} itself is not on your PATH, so the script could not call it")
    new = shell.fix(script.text, calls)
    if not shell.check(script, new):
        raise Problem(f"{script.path} was not changed: {script.shell} would not accept the result")
    print(f"{script.path}:")
    for number, before, after in shell.changed_lines(script.text, new):
        print(f"{number:5} - {before}\n{number:5} + {after}")
    path, kept = Path(script.path), Path(f"{script.path}.orig")
    if kept.exists() and kept.read_bytes() != script.data:
        raise Problem(f"{kept} already exists; move it away, because the original is kept under that name")
    if not sys.stdin.isatty():
        raise Problem("nothing was changed: this needs your answer, so run it in a terminal")
    if not _confirmed(f"change {script.path} like this, and keep the original as {kept}?"):
        say("nothing was changed")
        return
    try:
        if path.read_bytes() != script.data:
            raise Problem(f"{path} was changed by something else in the meantime, so it was left alone")
        shutil.copy2(path, kept)
        path.write_bytes(new.encode(errors="surrogateescape"))  # in place: keeps its owner, mode and links
    except OSError as exc:
        raise Problem(f"{exc.filename or path} could not be written: {exc.strerror}") from exc
    say(f"changed {path}. Run it as usual: these calls are now recorded without `{NAME} watch` too")


def _confirmed(question: str) -> bool:
    print(f"{NAME}: {question} [y/N] ", end="", file=sys.stderr, flush=True)
    return sys.stdin.readline().strip().lower() in ("y", "yes")


def _options_for_calls(args: argparse.Namespace) -> list[str]:
    """The options of `watch` that are about the benchmarks, for the `run` of each call."""
    options = [f"--{name}" for name in ("no-parse-args", "pty") if getattr(args, name.replace("-", "_"))]
    for name in ("param", "metric", "ignore-metric", "metric-regex", "bool-flag", "env"):
        options += [f"--{name}={value}" for value in getattr(args, name.replace("-", "_"))]
    options += [f"--repo={os.path.abspath(os.path.expanduser(path))}" for path in args.repo]
    return options + ([f"--build-info={args.build_info}"] if args.build_info else [])


def _command(args: argparse.Namespace, example: str) -> list[str]:
    command = args.argv[1:] if args.argv[:1] == ["--"] else args.argv
    if not command:
        raise Problem(f"which command? e.g. {NAME} {example}")
    return command


def _record(args: argparse.Namespace, command: list[str], watch_path: str | None = None) -> tuple[Run, Outcome, list[str]]:
    """Run the command and save it. Also returns the warnings given before it started.

    With `watch_path`, the PATH for a watched script, the run is only a group.
    """
    # Everything that can go wrong is checked before the benchmark starts.
    store, warning = _open_store(args)
    project = _project(args)
    try:
        patterns = [compile_pattern(spec) for spec in args.metric_regex]
        from_env = label_params(os.environ, (), ENV_PREFIX + "PARAM_")
        labels = label_params(os.environ, args.param, ENV_PREFIX + "PARAM_")
    except ValueError as exc:
        raise Problem(str(exc)) from exc
    store.check_writable()
    patterns = _choose(project, args, patterns)
    redact = _redactions(store, [*args.redact, *project.redact])
    line = parse_argv(command, [*args.bool_flag, *project.bool_flags], args.program, redact)
    run = Run(program=line.program, command=command)
    settings = read_settings([] if args.no_parse_args else command[line.start :], line.path, project.config_flags)
    run.params = {**({} if args.no_parse_args else line.params), **settings.params, **labels}
    results = find_results(command[line.start :], line.path)
    if stdin := read_stdin():
        run.params.setdefault("stdin", stdin[0])
        if stdin[1]:  # so that a change in the script shows in the table
            run.params.setdefault("stdin_hash", stdin[1][:8])

    facts = gather(
        Path.cwd(), line.path, store=store.path, repos=args.repo, env_names=args.env, build_info=args.build_info
    )
    run.code, run.machine, run.deps = facts.code, facts.machine, facts.deps
    if stdin:
        run.deps["stdin"] = {"path": stdin[0], "sha256": stdin[1]}
    if project.sha256:
        run.deps["project"] = {"sha256": project.sha256}
    warnings = list(dict.fromkeys(filter(None, [warning, *facts.warnings])))
    if not warnings and "branch" not in facts.code:
        warnings = ["not in a git repository, so the code version is not recorded"]
    warnings += project.warnings + settings.warnings
    if settings.incomplete:
        facts.incomplete.append("config_truncated")
    warnings = [f"warning: {text}" for text in warnings]
    for text in warnings:
        say(text, args.messages)
    if from_env and not args.quiet:
        shown = ", ".join(scrub_text(f"{name}={value}") for name, value in from_env.items())
        say(f"labels from {ENV_PREFIX}PARAM_*: {shown}")

    run.parent = join_parent(run.id)
    with hold_signals() as held:
        environ = os.environ
        if watch_path:  # with the store, for a `benchtab run` in the script itself
            environ = {**os.environ, "PATH": watch_path, ENV_PREFIX + "DIR": str(store.path.absolute())}
        outcome = launch(command, run.id, use_pty=args.pty, environ=environ)
        run.kind = "group" if outcome.nested or watch_path else "run"
        for name in settings.drop_changed():
            if name not in labels:
                run.params.pop(name, None)
        if settings.files:
            run.deps["config"] = settings.files
        for text in _fill(run, facts, outcome, args, patterns, results):
            say(f"warning: {text}", args.messages)
        try:
            store.save(run, blobs={**facts.blobs, **outcome.blobs}, env=facts.env)
        except StoreError as exc:
            say(f"this run was not recorded: {exc}", args.messages)
        else:
            if not args.quiet and not watch_path:
                say(_saved(run))
    if held and outcome.signal is None:
        outcome.signal = held[0]  # Ctrl-C while saving is meant for the loop around us
    return run, outcome, warnings


def _choose(project: Project, args: argparse.Namespace, patterns: list[Pattern]) -> list[Pattern]:
    """The project's patterns, unless the options say otherwise, and those of the options."""
    only, not_wanted = ({normalize_name(n) for n in names} for names in (args.metric, args.ignore_metric))
    not_wanted |= {pattern.name for pattern in patterns}
    return [p for p in project.patterns if p.name not in not_wanted and (not only or p.name in only)] + patterns


def _redactions(store: Store, names: list[str]) -> list[str]:
    """Remember these names in the store, and return every name it knows."""
    known = store.load_settings().get("redact", [])
    if not set(names) <= set(known):
        store.add_redactions(names)
        known = store.load_settings()["redact"]
    return known


def _fill(
    run: Run, facts: Facts, outcome: Outcome, args: argparse.Namespace, patterns: list, results: ResultFiles
) -> list[str]:
    """Copy the outcome into the run, with its metrics. Returns the warnings."""
    run.status, run.exit_code, run.wall_seconds = outcome.status, outcome.exit_code, outcome.wall_seconds
    run.capture = outcome.capture
    run.capture_incomplete = [*facts.incomplete, *outcome.incomplete]
    warnings = list(outcome.warnings)
    if run.kind == "group":
        return warnings  # the numbers in its output belong to the runs inside it
    if outcome.wall_seconds is None:
        return warnings  # it never started
    try:
        results.read(run.status == "completed")
        warnings += results.warnings
        found = extract(outcome.stdout, outcome.stderr, run.params, args.metric, args.ignore_metric, patterns, results.texts)
    except Exception as exc:  # a mistake in our own code must not cost the user a long run
        return [*warnings, f"the metrics could not be read ({type(exc).__name__}: {exc}); the output is stored"]
    run.metrics = found.metrics
    warnings += found.warnings
    if results.texts:
        run.deps["results"] = {
            file: {"sha256": results.hashes[file], "metrics": names} for file, names in found.sources.items()
        }
    if not run.metrics and run.status == "completed" and not (results.before or found.warnings):
        warnings.append("no metrics found in the output; name one with --metric-regex 'NAME=took (\\d+) ms'")
    return warnings


def _saved(run: Run) -> str:
    """One line that shows what was understood, so a wrong number is noticed at once."""
    ended = "" if run.status == "completed" else f" ({run.status}, exit code {run.exit_code})"
    text = f"saved run {short_id(run.id)}{ended}"
    if run.kind == "group":
        return f"{text}; the runs inside it have their own rows"
    parts = []
    for name, metric in sorted(run.metrics.items(), key=lambda item: importance(item[0], item[1].unit))[:4]:
        value, unit = to_display(metric.value, metric.unit)
        repeated = f" (last of {metric.count})" if metric.count > 1 else ""
        parts.append(f"{name}={format_numbers([value])[0]}{f' {unit}' if unit else ''}{repeated}")
    if len(run.metrics) > 4:
        parts.append(f"+{len(run.metrics) - 4} more")
    for file, about in run.deps.get("results", {}).items():
        if about["metrics"]:
            parts.append(f"({len(about['metrics'])} from {file})")
    return "  ".join([text, *parts])


# --- ls and compare ----------------------------------------------------------


def _ls(args: argparse.Namespace) -> None:
    from . import view

    chosen = _selection(args)
    if args.sort and chosen.records:
        chosen.records = view.sort(chosen.records, args.sort, args.desc)
    wanted = _names(args.cols)
    every = [name.lower() for name in wanted] == ["all"]
    view.show_runs(_screen(), chosen, [] if every else wanted, [] if every else _project(args).default)


def _selection(args: argparse.Namespace):
    """The runs that --program, --all, --since and --where ask for."""
    from . import view

    records = _records(args)
    where = [view.Condition.parse(text) for text in args.where]
    since = _since(args.since) if args.since else None
    return view.select(
        records, program=args.program, all_programs=args.all_programs, unfinished=args.all, since=since, where=where
    )


def _compare(args: argparse.Namespace) -> None:
    from . import view

    store, _ = _open_store(args)
    aliases = _aliases(store, args)
    ids = dict.fromkeys(store.resolve(ref) for ref in args.runs)
    view.show_comparison(_screen(), [view.read(store.load(i), aliases) for i in ids])


def _records(args: argparse.Namespace) -> list:
    from . import view

    store, warning = _open_store(args)
    if warning:
        say(f"warning: {warning}")
    aliases = _aliases(store, args)
    return [view.read(run, aliases) for run in store.iter_runs(warn=say)]


def _aliases(store: Store, args: argparse.Namespace) -> dict[str, str]:
    """The names to show instead of others: old -> new. Those from `import --rename` come
    first, like every option, and the project's names apply to the result."""
    project, stored = _project(args), store.load_aliases()
    for text in project.warnings:
        say(f"warning: {text}")
    ours = project.rename
    for old, new in stored.items():
        if old in ours and ours.get(new, new) != ours[old]:
            say(f"warning: {old} is shown as {new}, because of an earlier import --rename; to change it, rename {new} in {_shown(project)}")
    return ours | {old: ours.get(new, new) for old, new in stored.items()}


def _screen():
    from .view import Screen

    return Screen(shutil.get_terminal_size().columns if sys.stdout.isatty() else None)


# --- import and export -------------------------------------------------------


def _import(args: argparse.Namespace) -> None:
    from . import sheet, view

    store, _ = _open_store(args)
    if args.undo:
        return _undo_import(store)
    if not args.file:
        raise Problem(f"which file? e.g. {NAME} import results.csv --program db_bench --dry-run")
    options = sheet.Options(
        _names(args.param_cols), _names(args.metric_cols), _names(args.skip_cols), date_format=args.date_format
    )
    for text in args.rename:
        old, eq, new = text.partition("=")
        if not eq or not old.strip() or not normalize_name(new):
            raise Problem(f"--rename needs OLD=NEW, got {text!r}")
        options.rename[old.strip()] = new.strip()

    aliases, runs = _aliases(store, args), list(store.iter_runs(warn=say))
    known: dict[str, str] = {}
    for run in runs:
        if run.source == "run" and args.program in (None, run.program):
            known |= {aliases.get(name, name): "param" for name in run.params}
            known |= {aliases.get(name, name): "metric" for name in run.metrics}
    path = Path(args.file).expanduser()
    table = sheet.read(path)
    columns, notes = sheet.map_columns(table, options, aliases, known)
    found = sheet.to_runs(
        table, columns, file=path.name, program=args.program, date_format=args.date_format,
        stored=set(store.ids()), trashed=set(store.trashed_ids()),
        imported={run.deps["import"].get("sha256") for run in runs if isinstance(run.deps.get("import"), dict)},
    )  # fmt: skip

    screen = _screen()
    view.show_mapping(screen, [(c.header, _becomes(c), c.example()) for c in columns])
    print(flush=True)
    for text in notes + found.notes:
        say(f"warning: {text}")
    already = f"; {_count(found.known)} already here" if found.known else ""
    if args.dry_run:
        if found.runs:
            shown = view.Selection([view.read(run, aliases) for run in found.runs[:10]])
            shown.title = f"The first {len(shown.records)} of {len(found.runs)}" if len(found.runs) > 10 else "The runs"
            view.show_runs(screen, shown)
        say(f"nothing was imported: this was a trial. {_count(len(found.runs))} to import{already}")
        return
    store.check_writable()
    _redactions(store, _project(args).redact)
    done = 0
    try:
        for run in found.runs:
            store.save(run)
            done += 1
    finally:
        if done < len(found.runs):
            say(f"stopped after {done} of {_count(len(found.runs))}; import the file again to add the rest")
    names = {c.name for c in columns if c.role in ("param", "metric")}  # a note or date has no name to change
    renamed = {split_unit(old)[0]: split_unit(new)[0] for old, new in options.rename.items()}
    renamed = {old: new for old, new in renamed.items() if new in names and old != new}
    if renamed:
        store.update_aliases(renamed)
        say("in every run, " + ", ".join(f"{old} is now shown as {new}" for old, new in renamed.items()))
    say(f"imported {_count(done)}{already}{f'; undo with: {NAME} import --undo' if done else ''}")


def _becomes(column) -> str:
    if column.role == "skip":
        return "(left out)"
    if column.role == "param":
        return f"parameter {column.name}"
    if column.role == "metric":
        return f"result {column.name}{f' in {column.unit}' if column.unit else ''}"
    return {"when": "date", "run": "run id", "wall": "wall time", "repo": "code version"}.get(column.role, column.role)


def _undo_import(store: Store) -> None:
    runs = [run for run in store.iter_runs(warn=say) if run.source == "import" and run.parent]
    if not runs:
        raise Problem("there is no import to undo")
    last = max(run.parent for run in runs)
    batch = [run for run in runs if run.parent == last]
    for run in batch:
        store.remove(run.id)
    say(f"moved {_count(len(batch))} imported from {batch[0].deps['import']['file']} to the trash")


def _export(args: argparse.Namespace) -> None:
    from . import sheet

    chosen = _selection(args)
    records = [r for r in chosen.records if r.run.kind == "run"]
    if records:
        sheet.write(records, sys.stdout)
        sys.stdout.flush()
    say("; ".join([f"exported {_count(len(records))}", *chosen.hidden]))


def _names(groups: list[str]) -> list[str]:
    return [name.strip() for group in groups for name in group.split(",") if name.strip()]


# --- The store ---------------------------------------------------------------


def _project(args: argparse.Namespace) -> Project:
    chosen = getattr(args, "settings", None)
    return read_project(Path(chosen) if chosen else find_project())


def _shown(project: Project) -> str:
    return os.path.relpath(project.path)


def _open_store(args: argparse.Namespace) -> tuple[Store, str | None]:
    path, warning = find_store(args.dir)
    return Store(path), warning


def _note(args: argparse.Namespace) -> None:
    store, _ = _open_store(args)
    run_id = store.resolve(args.run)
    store.set_note(run_id, args.text)
    say(f"{'noted on' if args.text else 'removed the note of'} run {short_id(run_id)}")


def _where(args: argparse.Namespace) -> None:
    store, _ = _open_store(args)
    print(store.path, flush=True)  # alone on stdout, for cd "$(benchtab where)"
    runs, trashed = len(store.ids()), len(store.trashed_ids())
    say(f"{_count(runs)}, {_bytes(store.size())}{f', {trashed} more in the trash' if trashed else ''}")
    if path := find_project():
        say(f"settings from {path}")


def _rm(args: argparse.Namespace) -> None:
    store, _ = _open_store(args)
    ids = dict.fromkeys(store.resolve(ref) for ref in args.runs)  # all of them first: `last` changes as runs go
    for run_id in ids:
        store.remove(run_id)
    say(f"moved {_count(len(ids))} to the trash; undo with: {NAME} restore {' '.join(map(short_id, ids))}")


def _restore(args: argparse.Namespace) -> None:
    store, _ = _open_store(args)
    ids = dict.fromkeys(store.resolve(ref, trashed=True) for ref in args.runs)
    for run_id in ids:
        store.restore(run_id)
    say(f"restored {_count(len(ids))}")


def _gc(args: argparse.Namespace) -> None:
    if not args.trash and not args.older_than:
        raise Problem("choose what to delete: --trash, or --older-than 90d for old stored output")
    store, _ = _open_store(args)
    age = _age(args.older_than, "--older-than") if args.older_than else 0
    if args.trash:
        sizes = store.trash_sizes()
        _delete(sizes, f"{_count(len(sizes))} in the trash", store.empty_trash, args.yes)
    if args.older_than:
        sizes = store.old_output_sizes(age)
        what = f"the stored output of {_count(len(sizes))} older than {args.older_than} (parameters, metrics and code stay)"
        _delete(sizes, what, store.drop_output, args.yes)


def _delete(sizes: dict[str, int], what: str, delete, sure: bool) -> None:
    if not sizes:
        say(f"nothing to delete: {what}")
        return
    question = f"delete {what}, {_bytes(sum(sizes.values()))}? This can't be undone."
    if not sure:
        if not sys.stdin.isatty():
            raise Problem(f"{question} Add --yes to confirm")
        if not _confirmed(question):
            say("nothing was deleted")
            return
    delete(sizes)
    say(f"deleted {what}")


def _count(runs: int) -> str:
    return f"{runs} run{'' if runs == 1 else 's'}"


def _bytes(size: int) -> str:
    return f"{size / 1e6:.1f} MB" if size >= 1e5 else f"{size / 1e3:.1f} kB"


_SECONDS = {"m": 60, "h": 3600, "d": 86400, "w": 7 * 86400}


def _age(text: str, option: str) -> float:
    if not (m := re.fullmatch(r"(\d+(?:\.\d+)?)([mhdw])", text)):
        raise Problem(f"{option} needs an age such as 30m, 12h, 7d or 2w, got {text!r}")
    return float(m[1]) * _SECONDS[m[2]]


def _since(text: str) -> float:
    try:
        return datetime.datetime.fromisoformat(text).timestamp()  # local time
    except ValueError:
        return time.time() - _age(text, "--since (or a date such as 2027-01-25)")


# --- Options -----------------------------------------------------------------


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=NAME, allow_abbrev=False, description="One table for all your benchmark runs."
    )
    parser.add_argument("-V", "--version", action="version", version=f"{NAME} {__version__}")
    commands = parser.add_subparsers(required=True, metavar="COMMAND")

    def add(name: str, function, help: str, **options) -> argparse.ArgumentParser:
        command = commands.add_parser(name, help=help, description=help, allow_abbrev=False, **options)
        command.set_defaults(command=function)
        command.add_argument("--dir", metavar="PATH", help=f"use the runs stored here (also {ENV_PREFIX}DIR)")
        return command

    many = {"action": "append", "default": []}
    run = add("run", _run, "Run a benchmark and record it.", usage=f"{NAME} run [options] [--] COMMAND [ARG ...]")
    run.add_argument("--program", metavar="NAME", help="name of the program in the table")
    run.add_argument("--messages", help=argparse.SUPPRESS)  # for `watch`: a file for everything we would print
    run.add_argument("--settings", help=argparse.SUPPRESS)  # for `watch`: its .benchtab.toml
    watch = add(
        "watch", _watch, "Run a script and record each benchmark it calls, without changing the script.",
        usage=f"{NAME} watch [--record NAME] [options] [--] COMMAND [ARG ...]",
    )  # fmt: skip
    watch.add_argument("--record", metavar="NAME", **many, help="record calls to this program (repeatable; default: known benchmarks)")
    watch.add_argument("--fix", action="store_true", help="change the script, after asking, so that benchmarks it calls by path are recorded")
    watch.set_defaults(messages=None, program=None, settings=None)
    for command in (run, watch):  # `watch` hands them to the runs it records
        command.add_argument("--param", metavar="NAME=VALUE", **many, help="record a parameter, or replace one")
        command.add_argument("--metric", metavar="NAME", **many, help="record only this metric (repeatable)")
        command.add_argument("--ignore-metric", metavar="NAME", **many, help="leave this metric out")
        command.add_argument("--metric-regex", metavar="NAME=REGEX", **many, help="read a metric with a pattern: 'took=took (\\d+) ms'")
        command.add_argument("--bool-flag", metavar="NAME", **many, help="this flag of the program takes no value")
        command.add_argument("--no-parse-args", action="store_true", help="don't read parameters from the command line or config files")
        command.add_argument("--repo", metavar="PATH", **many, help="also record the version of this repository")
        command.add_argument("--env", metavar="NAME", **many, help="also record this environment variable")
        command.add_argument("--build-info", metavar="COMMAND", help="record what this command prints, e.g. compiler flags")
        command.add_argument("--redact", metavar="NAME", **many, help="treat this flag as a secret, now and in later runs")
        command.add_argument("--pty", action="store_true", help="let the program print to a terminal (live progress bars)")
        command.add_argument("-q", "--quiet", action="store_true", help="print only warnings")
        command.add_argument("argv", nargs=argparse.REMAINDER, metavar="COMMAND", help="exactly as you would type it")

    ls = add("ls", _ls, "Show a table of runs.")
    export = add("export", _export, "Write runs as CSV to standard output, for a spreadsheet or another computer.")
    export.add_argument("--csv", action="store_true", help="the only format, so it may be left out")
    for command in (ls, export):
        command.add_argument("--program", metavar="NAME", help="this program instead of the last one used")
        command.add_argument("--all-programs", action="store_true", help="every program")
        command.add_argument("--all", action="store_true", help="include failed and interrupted runs")
        command.add_argument("--where", metavar="CONDITION", **many, help="e.g. threads=8, 'tps>1000' or 'note~baseline' (repeatable)")
        command.add_argument("--since", metavar="WHEN", help="an age such as 7d or 12h, or a date")
    ls.add_argument("--cols", metavar="A,B,C", **many, help="show these columns, or all")
    ls.add_argument("--sort", metavar="COLUMN", help="smallest first (default: by time)")
    ls.add_argument("--desc", action="store_true", help="with --sort: largest first")

    load = add("import", _import, "Add the rows of a CSV file as runs.")
    load.add_argument("file", nargs="?", metavar="FILE", help="one row per run, with column names at the top")
    load.add_argument("--csv", action="store_true", help="the only format, so it may be left out")
    load.add_argument("--program", metavar="NAME", help="the program these results are from")
    load.add_argument("--dry-run", action="store_true", help="show what would be imported, and change nothing")
    load.add_argument("--param-cols", metavar="A,B", **many, help="these columns are settings")
    load.add_argument("--metric-cols", metavar="A,B", **many, help="these columns are results")
    load.add_argument("--skip-cols", metavar="A,B", **many, help="leave these columns out")
    load.add_argument("--rename", metavar="OLD=NEW", **many, help="use another name for a column, here and in every run")
    load.add_argument("--date-format", metavar="FORMAT", help="how dates are written, e.g. %%d/%%m/%%Y")
    load.add_argument("--undo", action="store_true", help="move the runs of the last import to the trash")

    reference = "a run id from ls, or last, last~1, ..."
    compare = add("compare", _compare, "Show runs side by side, with changes from the first.")
    compare.add_argument("runs", nargs="+", metavar="RUN", help=reference)
    note = add("note", _note, "Write a note on a run.")
    note.add_argument("run", metavar="RUN", help=reference)
    note.add_argument("text", metavar="TEXT", help='replaces the old note; "" removes it')
    add("where", _where, "Print where the runs are stored, and how much space they use.")
    rm = add("rm", _rm, "Move runs to the trash.")
    rm.add_argument("runs", nargs="+", metavar="RUN", help=reference)
    restore = add("restore", _restore, "Bring runs back from the trash.")
    restore.add_argument("runs", nargs="+", metavar="RUN", help=reference)
    gc = add("gc", _gc, "Delete old data for good, after asking.")
    gc.add_argument("--trash", action="store_true", help="delete the runs in the trash")
    gc.add_argument("--older-than", metavar="AGE", help="delete stored output older than e.g. 90d, but keep the runs")
    gc.add_argument("--yes", action="store_true", help="don't ask")
    return parser


if __name__ == "__main__":
    raise SystemExit(main())
