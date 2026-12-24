# benchtab

Wrap any benchmark command and get one comparable table of runs: code version, parameters, environment and the metrics your tool already prints. No spreadsheet, no `results_final_v3/`.

```bash
for t in 1 2 4; do benchtab run -- sysbench cpu --threads=$t --time=1 run; done
benchtab ls
```

```
sysbench: 3 runs
run     when         threads  events_per_sec  latency_max    events   wall
                                    events/s           ms                s
mk8fhc  12-24 12:21        1        13880242         0.05  13884045  1.022
b5rd7c  12-24 12:21        2        27419327         0.03  27427059  1.009
w0v9m2  12-24 12:21        4        52070272         0.56  52084748  1.009
Same in all 3:  arg1=cpu  time=1  arg2=run  latency_min=0 ms  latency_avg=0 ms  +2 more
```

Your benchmark behaves as it would without `benchtab`: same output, same exit code, same Ctrl-C.

| Command | What it does |
|---|---|
| `benchtab run -- CMD` | runs CMD and records it |
| `benchtab ls` | one row per run; only what differs gets a column. `--where 'threads>=8'`, `--sort tps --desc`, `--cols threads,tps`, `--since 7d` |
| `benchtab compare last~1 last` | runs side by side, with the change from the first |
| `benchtab note last "baseline"` | writes a note on a run |
| `benchtab rm last`, `restore` | moves a run to the trash, and back |
| `benchtab where` | where the runs are stored, and how much space they use |
| `benchtab gc` | deletes old output or the trash for good, after asking |

Runs are stored on your computer only, inside the repository's `.git/benchtab` (or `.benchtab` outside a repository). Passwords in arguments and environment variables are redacted. Program output and uncommitted changes to tracked files are stored as they are.

Status: pre-alpha, not yet on PyPI beyond a placeholder.

Install (once published): `uv tool install benchtab`, which can fetch its own Python on clusters with an old system Python. `pipx install benchtab` also works. To try it without installing: `uvx benchtab`.

Linux and macOS only.
