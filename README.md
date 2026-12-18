# benchtab

Wrap any benchmark command and get one comparable table of runs: code version, parameters, environment and the metrics your tool already prints. No spreadsheet, no `results_final_v3/`.

```bash
benchtab run -- ./db_bench --benchmarks=fillrandom --threads=8
benchtab ls
```

Status: pre-alpha. Nothing works yet beyond `benchtab --version`.

Install (once published): `uv tool install benchtab`, which can fetch its own Python on clusters with an old system Python. `pipx install benchtab` also works. To try it without installing: `uvx benchtab`.

Linux and macOS only.
