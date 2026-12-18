"""Command-line entry point. Commands land here in T8; for now only --version."""

import sys

from . import NAME, __version__


def main(argv: list[str] | None = None) -> int:
    if sys.platform.startswith("win"):
        print(f"{NAME}: Windows is not supported (needs POSIX ptys and file locks).", file=sys.stderr)
        return 2
    args = sys.argv[1:] if argv is None else argv
    if args in (["--version"], ["-V"]):
        print(f"{NAME} {__version__}")
        return 0
    print(f"{NAME} {__version__}: commands are not built yet (see the design doc, tasks T3-T8).", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
