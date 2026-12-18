# Test fixtures

Real benchmark output that benchtab's metric readers (T5), result-file reading (T16) and config parsing (T13) are tested against. Each `outputs/<label>/` folder holds `stdout.txt` and `stderr.txt` (exact bytes, captured through a pipe) and `meta.json` (command, exit code, tool version).

## Real runs (2026-12-18, macOS arm64, local throwaway servers)
| Fixture | Tool | What it covers |
|---|---|---|
| `fio-randread-normal` | fio 3.x | Sectioned normal output: IOPS/BW line, clat stats, percentile rows starting with ` \|` |
| `fio-randread-json` | fio | `--output-format=json` on stdout |
| `fio-randread-jsonfile` | fio | `--output=` result file (`result-file.json`), stdout nearly empty |
| `fio-jobfile-two-jobs` | fio | Two jobs from `configs/fio-mixed.fio`: per-job sections, mixed read/write |
| `redis-benchmark-quiet` | redis-benchmark 8.x | `-q` one line per test, **with `\r` progress redraws even through a pipe** |
| `redis-benchmark-default` | redis-benchmark | Sectioned `====== SET ======` blocks, percentile tables |
| `redis-benchmark-csv` | redis-benchmark | `--csv`: clean header and rows (preferred when present) |
| `memtier-default` | memtier_benchmark 2.6 | Results table on stdout (Sets/Gets/Totals); `\r` progress on stderr |
| `memtier-jsonfile` | memtier_benchmark | `--json-out-file` result file (`result-file.json`) |
| `pgbench-tpcb` | pgbench 17 | Flat `key = value unit (note)` and `key: value` lines |
| `pgbench-select-progress-r` | pgbench | `-P 2` progress lines plus `-r` per-statement latency table |
| `sysbench-oltp-rw` | sysbench 1.0.20 | Sectioned report; units in headers (`Latency (ms):`); `total:` under a sub-section |
| `sysbench-oltp-rw-interval` | sysbench | `--report-interval` lines plus `--percentile=99` |
| `sysbench-cpu`, `sysbench-memory` | sysbench | Non-OLTP report shapes |
| `sysbench-fileio` | sysbench | File I/O report: `reads/s`, `read, MiB/s` |
| `memtier-two-runs` | memtier_benchmark | `--run-count 2`: best, worst and average tables |
| `redis-benchmark-lists` | redis-benchmark | Names with notes: `LRANGE_100 (first 100 elements)`, `LPUSH (needed to benchmark LRANGE)` |
| `redis-benchmark-custom` | redis-benchmark | `--csv` for a custom two-word command |
| `fio-numjobs-ungrouped`, `-json` | fio | `--numjobs=3` without `--group_reporting`: three results with one name |
| `time-l-macos` | macOS `time -l` | Resource report on stderr next to a program's own `name=value` line |

## Synthetic (invented numbers, published formats)
| Fixture | Why synthetic | Format source |
|---|---|---|
| `db_bench-fill-read-synthetic` | db_bench not installed | Result and histogram lines from real committed db_bench output; header block from memory [unverified] |
| `ycsb-workloada-synthetic` | YCSB not installed | `[OVERALL]`/`[OP]` lines from the YCSB wiki example; µs names and stderr status from memory [unverified] |
Replace these with real runs when possible (`tools/capture_output.py`).

## Quirks these fixtures pin down
- **`\r` progress through pipes** (redis-benchmark stdout, memtier stderr): split on `\r` as well as `\n`, keep only the final segment of a redrawn line, and never parse `rps=` progress segments as results.
- **Impossible values happen:** sysbench printed `95th percentile: 0.00` with `min: 0.91` ms. Store what was printed, but flag percentile values outside [min, max] as suspect instead of trusting them silently.
- **Section headers carry meaning and units:** sysbench `Latency (ms):`, fio job headers, redis `====== SET ======`.
- **Machine-readable modes exist and should win:** redis `--csv`, fio JSON, memtier JSON file.
- **Inconsistent spacing:** YCSB `[OVERALL],Throughput(ops/sec), 98.9` vs `[READ], Operations, 509`.

## Configs
- `configs/fio-mixed.fio`: INI job file with `[global]` plus two job sections.
- `configs/ycsb-workloada`: extensionless Java-properties workload (standard CoreWorkload keys), used with `-P`.
