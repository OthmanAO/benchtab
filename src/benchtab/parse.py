"""Turns raw facts into values that are safe and comparable to store.

Pure functions: no files, processes or environment. In order: names, units, command
lines, redaction. Every table of programs, flags and units lives here, once.
"""

import math
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace

# --- Names -------------------------------------------------------------------


def normalize_name(name: str) -> str:
    """The one spelling of a column: `--key-size`, `Key size` and `key_size` match.

    Single letters keep their case, because `-p` and `-P` are different flags. Names that
    benchtab builds itself, like `wrap.numactl.membind`, join normalized parts with dots;
    to look one up, normalize both sides.
    """
    joined = re.sub(r"[-_.\s()\[\]]+", "_", name).strip("_")
    return joined if len(joined) == 1 else joined.lower()


def split_unit(name: str) -> tuple[str, str | None]:
    """`Throughput (ops/s)` gives `throughput` and `ops/s`. Other brackets stay in the name."""
    m = re.fullmatch(r"(.*\S)\s*[(\[]([^()\[\]]+)[)\]]\s*", name)
    if m and _lookup_unit(m[2].strip()):
        return normalize_name(m[1]), m[2].strip()
    return normalize_name(name), None


# --- Units -------------------------------------------------------------------

# Spelling -> (unit shown, factor). Case matters: M is mega, m is milli.
_TIME = {
    "ns": 1e-6, "nsec": 1e-6, "nanoseconds": 1e-6,
    "us": 1e-3, "\u00b5s": 1e-3, "\u03bcs": 1e-3, "usec": 1e-3, "micros": 1e-3, "microseconds": 1e-3,
    "ms": 1, "msec": 1, "millis": 1, "milliseconds": 1,
    "s": 1e3, "sec": 1e3, "secs": 1e3, "second": 1e3, "seconds": 1e3,
    "min": 6e4, "mins": 6e4, "minutes": 6e4, "h": 3.6e6, "hours": 3.6e6,
}  # fmt: skip
_DATA = {
    "B": 1e-6, "byte": 1e-6, "bytes": 1e-6, "kB": 1e-3, "KB": 1e-3, "MB": 1, "GB": 1e3, "TB": 1e6,
    "KiB": 2**10 / 1e6, "MiB": 2**20 / 1e6, "GiB": 2**30 / 1e6, "TiB": 2**40 / 1e6,
}  # fmt: skip
_COUNTED = {
    "op": "ops", "ops": "ops", "operation": "ops", "operations": "ops",
    "req": "req", "reqs": "req", "request": "req", "requests": "req",
    "tx": "tx", "txn": "tx", "txns": "tx", "transaction": "tx", "transactions": "tx",
    "query": "queries", "queries": "queries", "item": "items", "items": "items", "IO": "IO", "IOs": "IO",
}  # fmt: skip
_RATE_WORDS = {"iops": "IO", "qps": "queries", "rps": "req", "tps": "tx"}
_PREFIX = {"": 1, "k": 1e3, "K": 1e3, "M": 1e6, "G": 1e9}


def _lookup_unit(unit: str) -> tuple[str, float] | None:
    if unit in _TIME:
        return "ms", _TIME[unit]
    if unit in _DATA:
        return "MB", _DATA[unit]
    if unit in ("%", "x"):
        return unit, 1
    if m := re.fullmatch(r"([kKMG]?)([A-Za-z]{3,4})", unit):
        if base := _RATE_WORDS.get(m[2].lower()):
            return f"{base}/s", _PREFIX[m[1]]
    if (m := re.fullmatch(r"(\S+)/op", unit)) and m[1] in _TIME:
        return "us/op", _TIME[m[1]] * 1e3
    if not (m := re.fullmatch(r"(.+?)(?:\s*/\s*|\s+per\s+)(?:s|sec|second)\.?", unit)):
        return None
    amount = m[1].strip()
    if amount in _DATA:
        return "MB/s", _DATA[amount]
    if amount in _COUNTED:
        return f"{_COUNTED[amount]}/s", 1
    if amount[0] in _PREFIX and amount[1:].strip() in _COUNTED:
        return f"{_COUNTED[amount[1:].strip()]}/s", _PREFIX[amount[0]]
    return (f"{amount}/s", 1) if re.fullmatch(r"[A-Za-z]+", amount) else None


def is_known_unit(unit: str) -> bool:
    return _lookup_unit(unit) is not None


def to_display(value: float, unit: str | None) -> tuple[float, str | None]:
    """Convert a stored value to the one unit its kind is shown in.

    Time is shown in ms, data in MB and rates per second, whatever other runs contain.
    A unit benchtab does not know is left alone.
    """
    found = _lookup_unit(unit) if unit else None
    return (value * found[1], found[0]) if found else (value, unit)


_THROUGHPUT = re.compile(r"(^|_)(tps|qps|rps|iops|bw|throughput|bandwidth|per_sec(ond)?)(_|$)")
_SCORE = re.compile(r"(^|_)(accuracy|score)(_|$)")
_LATENCY = re.compile(r"(^|_)(c?lat|latency|p\d+)(_|$)")
_QUALITY = re.compile(r"(^|_)(f1|recall|auc)(_|$)")  # not precision: it is often a setting


def importance(name: str, unit: str | None) -> int:
    """Sorts metrics for display: throughput and scores, latency, then the rest. Tools often print
    settings and totals first, which would push the result off a narrow screen."""
    if (to_display(1, unit)[1] or "").endswith("/s") or _THROUGHPUT.search(name) or _SCORE.search(name):
        return 0
    return 1 if _LATENCY.search(name) or _QUALITY.search(name) else 2


def format_numbers(values: list[float]) -> list[str]:
    """Five significant digits, never cutting whole digits. One precision for the whole
    list, so the decimal points of a column line up."""
    tiny = any(0 < abs(v) < 1e-7 or abs(v) >= 1e15 for v in values)
    if tiny:
        return [f"{v:.5g}" for v in values]
    places = max((_places(v) for v in values), default=0)
    return [f"{v:.{places}f}" for v in values]


def _places(value: float) -> int:
    if not value:
        return 0
    text = f"{value:.{max(0, 4 - math.floor(math.log10(abs(value))))}f}"
    return len(text.partition(".")[2].rstrip("0"))


# --- Command lines -----------------------------------------------------------


@dataclass(frozen=True)
class CommandLine:
    program: str  # name shown in the table
    path: str  # the program as typed, e.g. ./db_bench
    params: dict[str, str]
    start: int = 0  # where its own arguments begin in argv


def _options(spec: str) -> dict[str, str]:
    """`n=ntasks mem` means -n and --ntasks share a column, and all three take a value."""
    names = {}
    for item in spec.split():
        short, _, long = item.partition("=")
        names[short] = names[long or short] = long or short
    return names


@dataclass(frozen=True)
class _Launcher:
    """A command that starts another command. Its options become `wrap.<tool>.<option>`.

    Only options that take a separate value are listed: without them the value would be
    mistaken for the program. Any other option is recorded as true.
    """

    tool: str
    values: dict[str, str] = field(default_factory=dict)
    pairs: frozenset[str] = frozenset()  # options followed by a name and a value
    positional: str | None = None  # an argument before the program, e.g. the taskset mask
    target: frozenset[str] = frozenset()  # options whose value is the program, e.g. java -jar
    code: frozenset[str] = frozenset()  # options whose value is inline code
    assignments: bool = False  # accepts NAME=value before the program
    subcommand: str | None = None


_MPI = _Launcher(
    "mpirun",
    _options("n=np c=np N=npernode ppn H=host hosts hostfile machinefile f=hostfile x map-by bind-to rank-by wdir"),
    pairs=frozenset({"mca", "genv", "env"}),
)
_PYTHON = _Launcher("python", _options("W X"), target=frozenset("m"), code=frozenset("c"))
_SHELL = _Launcher("shell", _options("o O"), code=frozenset("c"))
LAUNCHERS = {
    "env": _Launcher("env", _options("u=unset C=chdir"), assignments=True),
    "time": _Launcher("time", _options("f=format o=output")),
    "nice": _Launcher("nice", _options("n=adjustment")),
    "numactl": _Launcher("numactl", _options("N=cpunodebind m=membind C=physcpubind i=interleave p=preferred")),
    "taskset": _Launcher("taskset", _options("c=cpu-list ac=cpu-list"), positional="mask"),
    "chrt": _Launcher("chrt", _options("T=sched-runtime P=sched-period D=sched-deadline"), positional="priority"),
    "timeout": _Launcher("timeout", _options("k=kill-after s=signal"), positional="duration"),
    "perf": _Launcher(
        "perf",
        _options(
            "e=event p=pid t=tid r=repeat x=field-separator o=output C=cpu I=interval-print G=cgroup D=delay "
            "M=metrics log-fd timeout"
        ),
        subcommand="stat",
    ),
    "sudo": _Launcher("sudo", _options("u=user g=group h=host p=prompt C=close-from D=chdir R=chroot"), assignments=True),
    "mpirun": _MPI,
    "mpiexec": _MPI,
    "srun": _Launcher(
        "srun",
        _options(
            "n=ntasks N=nodes c=cpus-per-task p=partition t=time A=account w=nodelist G=gpus J=job-name o=output "
            "e=error C=constraint q=qos D=chdir x=exclude mem mem-per-cpu cpu-bind gpus-per-task gpus-per-node "
            "ntasks-per-node gres reservation mpi hint distribution"
        ),
    ),
    "python": _PYTHON,
    "python2": _PYTHON,
    "python3": _PYTHON,
    "bash": _SHELL,
    "sh": _SHELL,
    "dash": _SHELL,
    "ksh": _SHELL,
    "zsh": _SHELL,
    "node": _Launcher("node", _options("r=require"), code=frozenset("ep")),
    "ruby": _Launcher("ruby", _options("I r=require"), code=frozenset("e")),
    "java": _Launcher("java", _options("cp=classpath"), target=frozenset({"jar"})),
    "uv": _Launcher(
        "uv",
        _options("p=python with with-editable with-requirements extra group package directory project env-file"),
        target=frozenset("m"),
        subcommand="run",
    ),
    "cargo": _Launcher(
        "cargo",
        _options("p=package F=features target profile manifest-path j=jobs"),
        target=frozenset({"bin", "example"}),
        subcommand="run",
    ),
}

# Flags that never take a value, for tools where the next word would be misread as one.
SWITCHES = {
    "pgbench": frozenset("iSNnrClvdk"),
    "redis-benchmark": frozenset({"q", "e", "l", "I", "csv", "tls", "cluster"}),
    "memtier_benchmark": frozenset({"R", "hide-histogram", "random-data", "cluster-mode", "tls", "distinct-client-seed"}),
    "ycsb": frozenset("s"),
    "ycsb.sh": frozenset("s"),
    "fio": frozenset({"minimal", "append-terse", "time_based", "group_reporting", "thread"}),
}

_NUMBER = re.compile(r"-\.?\d[\d.,]*(?:[eE][-+]?\d+)?")
_FLAG_NAME = re.compile(r"[A-Za-z][\w.:+\-]*")


def _is_flag(token: str) -> bool:
    return len(token) > 1 and token[0] == "-" and not _NUMBER.fullmatch(token)


def _split_flag(token: str) -> tuple[str, str | None]:
    """A flag's name and the value attached to it, if any.

    `-P16` is P with value 16, but `-threads` is one word, as Java and Go tools write it.
    """
    body = token.lstrip("-")
    if token[1] != "-":
        if m := re.fullmatch(r"(Xm[xsn]|Xss)(\d.*)", body):  # java -Xmx4g
            return m[1], m[2]
        if m := re.fullmatch(r"([A-Za-z])([^\w=.:+\-].*|\d.*)", body, re.DOTALL):
            return m[1], m[2]
    name, eq, value = body.partition("=")
    return name, value if eq else None


class _Params(dict):
    def put(self, name: str, value: str, prefix: str = "") -> None:
        """Add a parameter. A repeated flag keeps every value: `a,b`."""
        if not _FLAG_NAME.fullmatch(name):
            return  # never make a column out of something we could not parse
        key = prefix + normalize_name(name)
        self[key] = value if self.get(key, value) == value else f"{self[key]},{value}"


def _read_launcher(argv: list[str], at: int, launcher: _Launcher, params: _Params) -> tuple[int, str | None, bool]:
    """Read a launcher's options from `at`. Returns the next position, the program if an
    option named it, and whether what follows is inline code's arguments."""
    prefix = f"wrap.{launcher.tool}."
    positional = launcher.positional
    target = None
    while at < len(argv):
        token = argv[at]
        if token == "--":
            return at + 1, target, False
        if not token.startswith("-") or token == "-":
            if launcher.assignments and (m := re.fullmatch(r"([A-Za-z_]\w*)=(.*)", token, re.DOTALL)):
                params.put(m[1].lstrip("_"), m[2])
            elif positional:
                params.put(positional, token, prefix)
                positional = None
            elif launcher.tool == "cargo":
                pass  # cargo's program arguments come after --
            else:
                break
            at += 1
            continue
        if _NUMBER.fullmatch(token):  # nice -10
            params.put("adjustment", token[1:], prefix)
            at += 1
            continue
        name, value = _split_flag(token)
        at += 1
        if name in launcher.code or (launcher.tool == "shell" and re.fullmatch(r"[a-z]+c", name)):  # bash -lc
            return at + 1, None, True
        if name in launcher.pairs:
            if at + 1 < len(argv):
                params.put(argv[at], argv[at + 1], f"{prefix}{normalize_name(name)}.")
            at += 2
            continue
        if value is None and (name in launcher.values or name in launcher.target) and at < len(argv):
            value = argv[at]
            at += 1
        if name in launcher.target and value is not None:
            target = value
            if launcher.tool == "cargo":
                continue
            return at, target, False
        if positional and launcher.values.get(name) == "cpu-list":
            positional = None  # taskset -c 0-7 replaces the mask
        params.put(launcher.values.get(name, name), "true" if value is None else value, prefix)
    return at, target, False


def _basename(path: str) -> str:
    return path.rstrip("/").rsplit("/", 1)[-1]


def parse_argv(
    argv: list[str], switches: Iterable[str] = (), program: str | None = None, redact: Iterable[str] = ()
) -> CommandLine:
    """Find the program behind any launchers, and read its parameters.

    `switches` are flags that take no value (`--bool-flag`). `program` overrides the name;
    if it also appears in argv, parameters are read from there, which handles launchers
    benchtab does not know. Secrets are redacted before anything is parsed.
    """
    argv, _ = _scrub_command(argv, _redact_names(redact))
    named = next((i for i, t in enumerate(argv) if program and _basename(t) == _basename(program)), None)
    before = argv if named is None else argv[:named]
    launch = _Params()
    at, path = 0, ""
    while at < len(before):
        path = argv[at]
        launcher = LAUNCHERS.get(re.sub(r"^python3\.\d+$", "python3", _basename(path)))
        if launcher and launcher.subcommand:
            launcher = launcher if before[at + 1 : at + 2] == [launcher.subcommand] else None
        if launcher is None:
            at += 1
            break
        at, target, is_code = _read_launcher(before, at + (2 if launcher.subcommand else 1), launcher, launch)
        if target or is_code:
            path = target or path
            break
    if named is not None:
        at, path = named + 1, argv[named]

    switches = {normalize_name(s.lstrip("-")) for s in switches}
    switches |= {normalize_name(s) for s in SWITCHES.get(_basename(path), ())}
    own = _Params()
    _read_arguments(argv[at:], switches, own)
    return CommandLine(program or _basename(path), path, {**launch, **own}, at)


def _read_arguments(args: list[str], switches: set[str], params: _Params) -> None:
    at = position = 0
    flags_over = False
    while at < len(args):
        token = args[at]
        at += 1
        if token == "--" and not flags_over:
            flags_over = True
            continue
        if flags_over or not _is_flag(token):
            position += 1
            params[f"arg{position}"] = token
            continue
        if m := re.fullmatch(r"-D([A-Za-z][\w.\-]*)=(.*)", token, re.DOTALL):  # -Dkey=value
            params.put(m[1], m[2])
            continue
        name, value = _split_flag(token)
        if value is None:
            takes_value = normalize_name(name) not in switches and at < len(args) and not _is_flag(args[at])
            value = args[at] if takes_value else "true"
            at += takes_value
        # -p recordcount=1000 (YCSB) names the parameter in its value
        if len(name) == 1 and (m := re.fullmatch(r"([A-Za-z][\w.\-]*)=(.*)", value, re.DOTALL)):
            name, value = m[1], m[2]
        params.put(name, value)


def label_params(environ: Mapping[str, str], overrides: Iterable[str], env_prefix: str) -> dict[str, str]:
    """Parameters the user set by hand: `<env_prefix>NAME=value`, then `--param NAME=value`.

    They replace a parameter of the same name read from the command line.
    """
    labels = {
        normalize_name(name.removeprefix(env_prefix)): value
        for name, value in environ.items()
        if name.startswith(env_prefix) and name != env_prefix
    }
    for item in overrides:
        name, eq, value = item.partition("=")
        if not eq or not normalize_name(name):
            raise ValueError(f"--param needs NAME=VALUE, got {name!r}")
        labels[normalize_name(name)] = value
    return labels


# --- Redaction ---------------------------------------------------------------
# `store.Store.save` calls `scrub`, so every run passes through it no matter which
# command created the run.

REDACTED = "<redacted>"
CONFIG_PREFIX = "cfg."  # of parameters read from a config file

# Names are split on - _ . and spaces, and whole segments are compared, so
# --key_size and --key-pattern are kept while --api-key is not.
SECRET_SEGMENTS = {"auth", "authenticate", "credential", "credentials", "secret", "token"}
SECRET_KEY_PREFIXES = {"access", "api", "auth", "encryption", "private", "secret"}  # <prefix>_key
SECRET_SUBSTRINGS = ("password", "passwd", "passphrase", "apikey")  # catches PGPASSWORD
SECRET_NAMES = {"mysql_pwd", "requirepass", "masterauth"}

# Short flags that carry a password, by program. They apply after the program appears.
_MYSQL_FLAGS = frozenset("pP")
SECRET_SHORT_FLAGS = {
    "mysql": _MYSQL_FLAGS,
    "mysqladmin": _MYSQL_FLAGS,
    "mysqldump": _MYSQL_FLAGS,
    "mysqlslap": _MYSQL_FLAGS,
    "mariadb": _MYSQL_FLAGS,
    "mariadb-slap": _MYSQL_FLAGS,
    "redis-benchmark": frozenset("a"),
    "redis-cli": frozenset("a"),
    "memtier_benchmark": frozenset("a"),
    "sshpass": frozenset("p"),
}

_URL_USERINFO = re.compile(r"([A-Za-z][A-Za-z0-9+.\-]*://)[^/\s]*@")
_VALUE = r"\"[^\"]*\"|'[^']*'|[^\s,;&\"'}]+"
# key=value, key: value and "key": "value". A value starting with // is a URL, not a secret.
_INNER_PAIR = re.compile(rf"([A-Za-z_][\w.\-]*)([\"']?\s*[=:]\s*)(?!//)({_VALUE})")


def is_secret_name(name: str, extra: frozenset[str] = frozenset()) -> bool:
    """True when a parameter, flag or variable name says its value is a secret."""
    segments = [s for s in re.split(r"[-_.\s]+", name.lower()) if s]
    joined = "_".join(segments)
    if joined in extra or joined in SECRET_NAMES:
        return True
    if any(s in SECRET_SEGMENTS for s in segments) or any(s in joined for s in SECRET_SUBSTRINGS):
        return True
    return any(a in SECRET_KEY_PREFIXES and b == "key" for a, b in zip(segments, segments[1:]))


def _redact_names(names: Iterable[str]) -> frozenset[str]:
    return frozenset("_".join(s for s in re.split(r"[-_.\s]+", n.lower()) if s) for n in names)


def scrub_text(text: str, extra: frozenset[str] = frozenset()) -> str:
    """Redact URL logins and secret key=value pairs inside one string."""

    def pair(m: re.Match) -> str:
        return f"{m[1]}{m[2]}{REDACTED}" if is_secret_name(m[1], extra) else m[0]

    return _INNER_PAIR.sub(pair, _URL_USERINFO.sub(rf"\1{REDACTED}@", text))


def _scrub_command(command: list[str], extra: frozenset[str]) -> tuple[list[str], set[str]]:
    """Redact a command line. Also returns the short flags that carry secrets in it."""
    short = {name for name in extra if len(name) == 1}
    out: list[str] = []
    redact_next = False
    for token in command:
        if redact_next and not token.startswith("-"):
            out.append(REDACTED)
            redact_next = False
            continue
        redact_next = False
        if re.search(r"\s", token):  # e.g. bash -c "mysqlslap -psecret"
            words = re.split(r"(\s+)", scrub_text(token, extra))
            words[::2], inner_short = _scrub_command(words[::2], extra)
            short |= inner_short
            out.append("".join(words))
            continue
        short |= SECRET_SHORT_FLAGS.get(token.rsplit("/", 1)[-1], frozenset())
        flag, eq, _ = token.partition("=")
        if token.startswith("-") and is_secret_name(flag.lstrip("-"), extra):
            out.append(f"{flag}={REDACTED}" if eq else token)
            redact_next = not eq
        elif re.match(r"-[^-]", token) and token[1] in short:
            out.append(f"{token[:2]}{REDACTED}" if len(token) > 2 else token)
            redact_next = len(token) == 2
        else:
            out.append(scrub_text(token, extra))
    return out, short


def _scrub_named(values: dict[str, str], extra: frozenset[str], short: set[str] = frozenset()) -> dict[str, str]:
    def secret(name: str) -> bool:  # `cfg.redis.requirepass` is judged by its last part too
        return name in short or is_secret_name(name, extra) or is_secret_name(name.rpartition(".")[2], extra)

    return {k: REDACTED if secret(k) else scrub_text(v, extra) for k, v in values.items()}


def _scrub_strings(value, extra: frozenset[str]):
    if isinstance(value, str):
        return scrub_text(value, extra)
    if isinstance(value, dict):
        return {k: _scrub_strings(v, extra) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_scrub_strings(v, extra) for v in value]
    return value


def scrub(run, env: dict[str, str], redact: list[str] = ()):
    """Return copies of a run and its recorded environment with secrets redacted.

    `redact` holds extra names from `--redact`. Output, diffs and untracked files are
    not touched: they stay local and are never exported.
    """
    extra = _redact_names(redact)
    command, short = _scrub_command(run.command, extra)
    clean = replace(
        run,
        command=command,
        params=_scrub_named(run.params, extra, short),
        note=scrub_text(run.note, extra),
        machine=_scrub_strings(run.machine, extra),
        code=_scrub_strings(run.code, extra),
        deps=_scrub_strings(run.deps, extra),
    )
    return clean, _scrub_named(env, extra)
