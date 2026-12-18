#!/usr/bin/env python3
"""Capture one real benchmark run as a test fixture for benchtab (task T1).

Usage:
    python3 capture_output.py LABEL [--out DIR] [--version-cmd "CMD"] -- COMMAND [ARGS...]

Example:
    python3 capture_output.py pgbench-select -- pgbench -S -c 8 -T 30 bench
    python3 capture_output.py db_bench-fill --version-cmd "./db_bench --version" -- ./db_bench --benchmarks=fillrandom

Output (one folder per LABEL, default tests/fixtures/outputs/LABEL/ next to this script):
    stdout.txt   exact bytes the command wrote to stdout (captured through a pipe, like benchtab's default)
    stderr.txt   exact bytes written to stderr
    meta.json    command line, exit code, wall time, OS, optional tool version

The output still shows live in your terminal. Standard library only, Python 3.8+,
so lab mates can run this single file on any Linux or macOS machine and send
back the folder.

Before sharing a folder, read it: benchmark output can contain hostnames,
paths or connection strings. Edit or delete anything private.
"""

import argparse
import json
import os
import platform
import shlex
import subprocess
import sys
import threading
import time

DEFAULT_OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tests", "fixtures", "outputs")


def tee(src, dst_file, terminal):
    """Copy a child pipe to a file and to the terminal, byte for byte."""
    for chunk in iter(lambda: src.read1(65536) if hasattr(src, "read1") else src.read(65536), b""):
        dst_file.write(chunk)
        terminal.write(chunk)
        terminal.flush()


def main():
    if "--" not in sys.argv:
        print(__doc__, file=sys.stderr)
        return 2
    split = sys.argv.index("--")
    command = sys.argv[split + 1:]
    parser = argparse.ArgumentParser(description="Capture a benchmark run as a benchtab fixture.")
    parser.add_argument("label", help="folder name, e.g. pgbench-select or sysbench-oltp")
    parser.add_argument("--out", default=DEFAULT_OUT, help="parent folder for fixtures")
    parser.add_argument("--version-cmd", help='command that prints the tool version, e.g. "pgbench --version"')
    opts = parser.parse_args(sys.argv[1:split])
    if not command:
        parser.error("no command after --")
    if "/" in opts.label or opts.label in (".", ".."):
        parser.error("label must be a plain folder name")

    folder = os.path.abspath(os.path.join(opts.out, opts.label))
    if os.path.exists(folder):
        print(f"capture: {folder} already exists; pick another label", file=sys.stderr)
        return 2
    os.makedirs(folder)

    version = None
    if opts.version_cmd:
        try:
            v = subprocess.run(shlex.split(opts.version_cmd), capture_output=True, timeout=10)
            version = (v.stdout or v.stderr).decode("utf-8", "replace").strip()[:500]
        except (OSError, subprocess.TimeoutExpired) as exc:
            version = f"unavailable: {exc}"

    start = time.time()
    try:
        child = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except OSError as exc:
        print(f"capture: cannot start {command[0]}: {exc}", file=sys.stderr)
        os.rmdir(folder)
        return 127

    with open(os.path.join(folder, "stdout.txt"), "wb") as out_f, open(os.path.join(folder, "stderr.txt"), "wb") as err_f:
        threads = [
            threading.Thread(target=tee, args=(child.stdout, out_f, sys.stdout.buffer)),
            threading.Thread(target=tee, args=(child.stderr, err_f, sys.stderr.buffer)),
        ]
        for t in threads:
            t.start()
        interrupted = False
        while True:
            try:
                code = child.wait()
                break
            except KeyboardInterrupt:
                # Ctrl-C already reached the child (same process group); keep waiting so its summary is saved.
                interrupted = True
        for t in threads:
            t.join()

    meta = {
        "label": opts.label,
        "argv": command,
        "exit_code": code,
        "interrupted": interrupted,
        "wall_seconds": round(time.time() - start, 3),
        "captured_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "os": platform.system(),
        "machine": platform.machine(),
        "tool_version": version,
        "capture": "pipe",
    }
    with open(os.path.join(folder, "meta.json"), "w") as f:
        json.dump(meta, f, indent=2)
        f.write("\n")
    print(f"\ncapture: saved {folder} (exit {code}). Read it before sharing.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
