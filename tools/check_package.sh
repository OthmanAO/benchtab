#!/bin/sh
# Installs a built package on its own, away from the source folder, and uses it once.
#   uv build && tools/check_package.sh dist/*.whl
set -eu
: "${1:?name the package to check, e.g. dist/*.whl}"
for package; do
  package=$(cd "$(dirname "$package")" && pwd)/$(basename "$package")
  work=$(mktemp -d)
  trap 'rm -rf "$work"' EXIT
  export UV_TOOL_DIR="$work/tools" UV_TOOL_BIN_DIR="$work/bin" BENCHTAB_DIR="$work/store"
  uv tool install --quiet "$package"
  cd "$work"
  bin/benchtab run --quiet --program check -- echo "throughput=5 ops/s"
  bin/benchtab ls | grep -q throughput
  bin/benchtab export >runs.csv
  bin/benchtab import runs.csv --dry-run 2>&1 | grep -q "1 run already here"
  bin/benchtab --version
  cd - >/dev/null
  rm -rf "$work"
done
