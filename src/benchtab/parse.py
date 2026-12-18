"""Turns raw facts into values that are safe and comparable to store.

Only redaction lives here so far; `store.Store.save` calls it, so every run passes
through it no matter which command created the run. Argument parsing, name
normalization and units arrive with T4.
"""

import re
from dataclasses import replace

REDACTED = "<redacted>"

# Names are split on - _ . and spaces, and whole segments are compared, so
# --key_size and --key-pattern are kept while --api-key is not.
SECRET_SEGMENTS = {"auth", "authenticate", "credential", "credentials", "secret", "token"}
SECRET_KEY_PREFIXES = {"access", "api", "auth", "encryption", "private", "secret"}  # <prefix>_key
SECRET_SUBSTRINGS = ("password", "passwd", "passphrase", "apikey")  # catches PGPASSWORD
SECRET_NAMES = {"mysql_pwd"}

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
    return {
        k: REDACTED if k in short or is_secret_name(k, extra) else scrub_text(v, extra)
        for k, v in values.items()
    }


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
    extra = frozenset("_".join(s for s in re.split(r"[-_.\s]+", n.lower()) if s) for n in redact)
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
