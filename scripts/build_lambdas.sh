#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BUILD_DIR="$ROOT_DIR/build"
DIST_DIR="$ROOT_DIR/dist"

if [[ $# -eq 0 ]]; then
  # Keep unrelated private trials, evidence, rollback copies and the local
  # virtual environment. Each package cleans only its own staging directory.
  set -- ingest match_notify monthly_digest watchlist_api cleanup_unverified collector_control
fi

mkdir -p "$BUILD_DIR" "$DIST_DIR"

build_lambda() {
  local name="$1"
  local src_dir="$ROOT_DIR/lambda/$name"
  local out_dir="$BUILD_DIR/$name"

  case "$name" in
    ingest|match_notify|monthly_digest|watchlist_api|cleanup_unverified|collector_control) ;;
    *) echo "Unknown Lambda: $name" >&2; exit 1 ;;
  esac

  rm -rf "$out_dir" "$DIST_DIR/$name.zip"
  mkdir -p "$out_dir"
  cp "$src_dir/app.py" "$out_dir/app.py"
  case "$name" in
    ingest|collector_control)
      local shared="$ROOT_DIR/lambda/ingest"
      cp "$shared"/{ca_xlsx,nc_csv,candidates,collection,diagnostics,repair_formats}.py "$out_dir/"
      cp "$shared"/{schedules,jurisdictions}.json "$out_dir/"
      mkdir -p "$out_dir/incidents" "$out_dir/formats"
      cp "$shared"/formats/{CA,NC}.json "$out_dir/formats/"
      cp "$shared"/incidents/*.py "$out_dir/incidents/"
      if [[ "$name" == ingest ]]; then
        cp "$src_dir"/{pipeline,shadow_storage,state_feeds,filings,filing_keys}.py "$out_dir/"
        cp "$src_dir/alert_states.json" "$out_dir/"
        # Include only parser source. Trial archives, rendered pages and
        # local diagnostic tools must never be packaged.
        (cd "$src_dir" && find states -type f -name '*.py' -print | tar -cf - -T -) | tar -xf - -C "$out_dir"
      else
        cp "$src_dir/github_dispatch.py" "$out_dir/"
      fi
      ;;
    match_notify|watchlist_api)
      cp "$ROOT_DIR/lambda/monitoring.py" "$out_dir/"
      mkdir -p "$out_dir/ingest"
      cp "$ROOT_DIR/lambda/ingest"/{filing_keys.py,alert_states.json} "$out_dir/ingest/"
      ;;
  esac

  if [[ "$name" == watchlist_api ]]; then
    mkdir -p "$out_dir/watchlist_api"
    cp "$src_dir/collector_admin.py" "$out_dir/watchlist_api/"
  fi

  if [[ -f "$src_dir/requirements.txt" ]]; then
    # Terraform deploys Python 3.11 on Lambda's default x86_64 architecture.
    # Resolve wheels for that runtime even when packaging on macOS or newer Python.
    local requirements="$src_dir/requirements.txt"
    if [[ "$name" == ingest ]]; then
      requirements="$src_dir/requirements-feeds.txt"
    fi
    python3 -m pip install -r "$requirements" -t "$out_dir" --upgrade \
      --platform manylinux2014_x86_64 --python-version 3.11 \
      --implementation cp --abi cp311 --only-binary=:all:
  fi

  (
    cd "$out_dir"
    find . -type d -name "__pycache__" -prune -exec rm -rf {} +
    zip -r "$DIST_DIR/$name.zip" .
  )
}

for name in "$@"; do
  build_lambda "$name"
done

echo "Built:"
for name in "$@"; do
  echo " - $DIST_DIR/$name.zip"
done
