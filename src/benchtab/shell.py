"""Finds the benchmarks a shell script calls by path, which `watch` can't record, and puts
`benchtab run` in front of them.

    text -> _Reader     the commands of the script, as words with their position
         -> find_calls  those that start a wanted program by path: ./db_bench, $BIN/db_bench,
                        $DB with DB=./build/db_bench, numactl -N0 ./db_bench
         -> fix         the same text with a few words inserted

This changes someone's script, so in doubt a call is left alone: the reader gives up on
text it can't follow, and `check` lets the shell itself read the result.
"""

import os
import re
import shlex
import shutil
import subprocess
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

from . import NAME
from .parse import parse_argv

MAX_SCRIPT = 1_000_000  # bytes
MAX_STEPS = 100  # to find out what a word can be
SHELLS = {"sh", "bash", "dash", "zsh", "ksh"}

# Words that may stand in front of a command and are part of the shell's own language, or
# that run it unchanged. `time` prints another report as a program, so it stays in front.
_BEFORE = {"if", "then", "elif", "else", "while", "until", "do", "!", "{", "time", "exec", "command", "nohup"}
_DECLARE = {"export", "readonly", "local", "declare", "typeset"}
_ASSIGNMENT = re.compile(r"(\w+)(?:\[[^\]]*\])?\+?=(.*)", re.DOTALL)
_REST = re.compile(r"(?:\\\n|[^\n])*")  # of the line, and those a \ joins to it
_BOTH = re.compile(r"2>|&>|>&|\|&")
_COMMAND = re.compile(r"\$\([^()]*\)|`[^`]*`")
_VARIABLE = re.compile(r"\$(?:(\w+)|\{(\w+)(?:\[[@*]\])?(?::?[-=]([^{}]*))?\})")


@dataclass
class Script:
    path: str  # as the user typed it, or where PATH has it
    data: bytes
    shell: str

    @property
    def text(self) -> str:
        return self.data.decode(errors="surrogateescape")


@dataclass(frozen=True)
class Call:
    at: int  # where `benchtab run` belongs
    line: int  # from 1
    program: str


def find_script(command: list[str]) -> Script | None:
    """The shell script a command runs: `./sweep.sh`, `bash -x sweep.sh 4`, ..."""
    path = parse_argv(command).path
    if not os.path.isfile(path):
        path = shutil.which(path) or ""
    try:
        if not os.path.isfile(path) or os.path.getsize(path) > MAX_SCRIPT:
            return None
        data = Path(path).read_bytes()
    except OSError:
        return None
    if b"\0" in data:
        return None  # a program
    first = data.split(b"\n", 1)[0].decode(errors="replace")
    if first.startswith("#!"):
        named = (word.rsplit("/", 1)[-1] for word in first[2:].split())
        shell = next((word for word in named if word in SHELLS), None)
    else:
        ending = os.path.splitext(path)[1].lstrip(".")
        shell = "sh" if not ending else ending if ending in SHELLS else None
        if shell == "sh" and command[0].rsplit("/", 1)[-1] in SHELLS:
            shell = command[0].rsplit("/", 1)[-1]
    return Script(path, data, shell) if shell else None


def find_calls(text: str, names: Iterable[str]) -> list[Call] | None:
    """The calls of these programs by path, in order. None if the text can't be followed."""
    reader = _Reader(text)
    try:
        reader.read()
    except (_Unclear, RecursionError):
        return None
    names, calls = set(names), {}
    for words in reader.commands:
        rest = list(_own_words(words))
        if not rest:
            continue
        at, first = rest[0]
        program = _program(first, names, reader.values)
        if not program:  # maybe a launcher starts it
            started = parse_argv([_plain(word) for _, word in rest]).path
            # the word as written, because its quotes say how a variable is split
            word = next((word for _, word in rest if _plain(word) == started), "")
            program = _program(word, names, reader.values)
        if program:
            calls[at] = Call(at, text.count("\n", 0, at) + 1, program)
    return [calls[at] for at in sorted(calls)]


def fix(text: str, calls: list[Call]) -> str:
    for call in sorted(calls, key=lambda call: -call.at):
        rest = _REST.match(text, call.at)[0]
        quiet = "--quiet " if _BOTH.search(rest) else ""  # the script reads or keeps stderr too
        text = f"{text[: call.at]}{NAME} run {quiet}--program {shlex.quote(call.program)} -- {text[call.at :]}"
    return text


def changed_lines(old: str, new: str) -> Iterator[tuple[int, str, str]]:
    for number, (a, b) in enumerate(zip(old.split("\n"), new.split("\n"), strict=True), 1):
        if a != b:
            yield number, a.strip(), b.strip()


def check(script: Script, new: str) -> bool:
    """Does the script's own shell still accept it? -n reads a script without running it."""

    def accepts(data: bytes) -> bool:
        return subprocess.run([script.shell, "-n"], input=data, capture_output=True).returncode == 0

    if not shutil.which(script.shell):
        return True
    return accepts(new.encode(errors="surrogateescape")) or not accepts(script.data)


# --- What a command starts ---------------------------------------------------


def _own_words(words: list[tuple[int, str]]) -> Iterator[tuple[int, str]]:
    """A command without the assignments and shell words in front of it."""
    at = 0
    while at < len(words):
        word = words[at][1]
        after = words[at + 1][1] if at + 1 < len(words) else ""
        if word == "time" and after == "-p":
            at += 2
        elif _ASSIGNMENT.fullmatch(word) or word in _BEFORE:
            at += 1
        else:
            break
    yield from words[at:]


def _plain(word: str) -> str:
    return re.sub(r"\\(.)|[\"']", lambda m: m[1] or "", word, flags=re.DOTALL)


def _program(word: str, names: set[str], values: dict[str, list[str]]) -> str | None:
    """The wanted program this word starts by path. A plain name goes through PATH, where
    `watch` sees it."""
    texts = _expand(_plain(word), values) if "'" not in word else {_plain(word)}
    if '"' not in word and "$" in word:
        texts = [(text.split() or [""])[0] for text in texts]  # the shell splits it too
    texts = [text for text in texts if "$" not in text]
    found = {text.rsplit("/", 1)[-1] for text in texts}
    if len(found) != 1 or not any("/" in text for text in texts):
        return None  # a variable that can be two programs has no single name for the table
    return found.pop() if found <= names else None


def _expand(text: str, values: dict[str, list[str]]) -> set[str]:
    """What a word can become, with the values the script itself gives its variables."""
    found: set[str] = set()
    seen, left = {text}, [text]
    for _ in range(MAX_STEPS):  # variables can be defined by each other, or by themselves
        if not left:
            break
        text = left.pop(0)
        while (shorter := _COMMAND.sub("\0", text)) != text:  # what a command prints is unknown
            text = shorter
        m = _VARIABLE.search(text)
        if not m:
            found.add(text)
            continue
        known = values.get(m[1] or m[2], []) + ([m[3]] if m[3] else [])
        for value in known or ["\0"]:  # unknown, but the rest of the word may be enough
            new = text[: m.start()] + _plain(value) + text[m.end() :]
            if new not in seen and len(new) < 1000:
                seen.add(new)
                left.append(new)
    return found


# --- Reading a script --------------------------------------------------------


class _Unclear(Exception):
    pass


@dataclass
class _Reader:
    """Splits a script into commands. It knows quotes, comments, here-documents, `$(...)`,
    `case` and `[[ ]]`: every place where a path is only text."""

    text: str
    at: int = 0
    commands: list[list[tuple[int, str]]] = field(default_factory=list)
    values: dict[str, list[str]] = field(default_factory=dict)  # of variables, as written
    documents: list[tuple[str, bool]] = field(default_factory=list)  # that start at the next line
    ends: list[str] = field(default_factory=list)  # what the open `read`s wait for

    def read(self, end: str = "") -> None:
        """Read commands up to `end`, which is `)`, a backtick or the end of the text."""
        self.ends.append(end)
        self._commands(end)
        self.ends.pop()

    def _commands(self, end: str) -> None:
        words: list[tuple[int, str]] = []
        pattern = False  # are we at a pattern of a `case`?

        def finish() -> None:
            nonlocal words
            self._add(words)
            words = []

        while self.at < len(self.text):
            c = self.text[self.at]
            if c in " \t\r":
                self.at += 1
            elif self.text.startswith("\\\n", self.at):
                self.at += 2
            elif c == "#":
                self.at = self._find("\n", or_end=True)
            elif pattern:
                if c == ")":
                    pattern = False
                    self.at += 1
                elif c in "(|\n":
                    self.at += 1
                elif self._word() == "esac":
                    pattern, words = False, [(self.at, "esac")]
            elif c == end:
                finish()
                self.at += 1
                return
            elif c == "\n":
                finish()
                self._newline()
            elif c in "<>" or self.text.startswith("&>", self.at):
                if words and words[-1][1].isdigit() and words[-1][0] + len(words[-1][1]) == self.at:
                    words.pop()  # 2>file
                self._redirect()
            elif c in ";&|":
                finish()
                pattern = self.text[self.at : self.at + 2] in (";;", ";&")
                while self.at < len(self.text) and self.text[self.at] in ";&|" and not self.text.startswith("&>", self.at):
                    self.at += 1
            elif c == "(":
                if self.text.startswith("((", self.at) and all(word in _BEFORE for _, word in words):
                    self._balanced()
                    words = [(self.at, "((")]
                elif all(word in _BEFORE for _, word in words):
                    self.at += 1
                    self.read(")")
                    words = [(self.at, "(")]  # only redirections can follow
                else:  # name() { ...
                    self._balanced()
                    words = []
            elif c == ")":
                raise _Unclear
            else:
                start = self.at
                word = self._word()
                command = [w for _, w in words if w not in _BEFORE]
                if word == "[[" and not command:
                    self._test()
                words.append((start, word))
                if word == "in" and command[:1] == ["case"] and len(command) == 2:
                    pattern, words = True, []
        if end:
            raise _Unclear
        finish()

    def _add(self, words: list[tuple[int, str]]) -> None:
        """Keep a command. One that only sets variables tells us their values."""
        texts = [word for _, word in words if word not in _BEFORE]
        given = texts[1:] if texts[:1] and texts[0] in _DECLARE else texts
        found = [_ASSIGNMENT.fullmatch(text) for text in given]
        if given is not texts or all(found):
            for m in filter(None, found):
                self.values.setdefault(m[1], []).append(m[2][1:-1].strip() if m[2].startswith("(") else m[2])
        if words:
            self.commands.append(words)

    def _find(self, what: str, or_end: bool = False) -> int:
        at = self.text.find(what, self.at)
        if at < 0 and not or_end:
            raise _Unclear
        return at if at >= 0 else len(self.text)

    def _newline(self) -> None:
        self.at += 1
        for name, tabs in self.documents:
            while True:
                if self.at >= len(self.text):
                    break  # shells accept a missing last line, with a warning
                stop = self._find("\n", or_end=True)
                line = self.text[self.at : stop]
                self.at = stop + 1
                if (line.lstrip("\t") if tabs else line) == name:
                    break
        self.documents = []

    def _redirect(self) -> None:
        m = re.compile(r"&>>?|<<<|<<-?|[<>]\(|>>|>\||<>|[<>]&?").match(self.text, self.at)
        self.at = m.end()
        if m[0].endswith("("):
            return self.read(")")
        while self.at < len(self.text) and self.text[self.at] in " \t":
            self.at += 1
        if self.text[self.at : self.at + 2] in ("<(", ">("):  # > >(tee log)
            return self._redirect()
        name = self._word()
        if m[0] in ("<<", "<<-"):
            self.documents.append((_plain(name), m[0] == "<<-"))

    def _word(self) -> str:
        start = self.at
        while self.at < len(self.text) and (c := self.text[self.at]) not in " \t\r\n;&|<>)":
            if c == "(":
                before = self.text[start : self.at]
                if not re.search(r"[?*+@!]$|^\w+\+?=$", before):  # a pattern, or an array
                    break
                self._balanced()
            elif c == "\\":
                self.at += 2
            elif c == "'":
                self.at += 1
                self.at = self._find("'") + 1
            elif c == '"':
                self._double()
            elif c == "`":
                if self.ends[-1] == "`":
                    break
                self.at += 1
                self.read("`")
            elif c == "$":
                self._dollar()
            else:
                self.at += 1
        if self.at == start:
            raise _Unclear
        return self.text[start : self.at]

    def _double(self) -> None:
        self.at += 1
        while (c := self._next()) != '"':
            if c == "\\":
                self.at += 2
            elif c == "`":
                self.at += 1
                self.read("`")
            elif c == "$":
                self._dollar(quoted=True)
            else:
                self.at += 1
        self.at += 1

    def _dollar(self, quoted: bool = False) -> None:
        self.at += 1
        if self.text.startswith("((", self.at):
            self._balanced()
        elif self.text.startswith("(", self.at):
            self.at += 1
            self.read(")")
        elif self.text.startswith("{", self.at):
            while (c := self._next()) != "}":
                if c == "\\":
                    self.at += 2
                elif c == "$":
                    self._dollar(quoted)
                elif c == '"':
                    self._double()
                elif c == "'" and not quoted:
                    self.at += 1
                    self.at = self._find("'") + 1
                else:
                    self.at += 1
            self.at += 1
        elif self.text.startswith("'", self.at) and not quoted:
            self.at += 1
            while self._next() != "'":
                self.at += 2 if self.text[self.at] == "\\" else 1
            self.at += 1
        elif self.at < len(self.text) and (self.text[self.at].isalnum() or self.text[self.at] in "_#?!@*$-"):
            self.at += 1

    def _next(self) -> str:
        if self.at >= len(self.text):
            raise _Unclear
        return self.text[self.at]

    def _balanced(self) -> None:
        """Skip `( ... )`, with everything in it."""
        depth = 0
        while True:
            c = self._next()
            if c == "\\":
                self.at += 2
                continue
            if c == "'":
                self.at += 1
                self.at = self._find("'")
            elif c == '"':
                self._double()
                continue
            depth += (c == "(") - (c == ")")
            self.at += 1
            if not depth:
                return

    def _test(self) -> None:
        """Skip the rest of `[[ ... ]]`."""
        while True:
            if self._next() in " \t\r\n()<>&|;":
                self.at += 1
            elif self._word() == "]]":
                return
