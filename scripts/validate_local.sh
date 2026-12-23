#!/usr/bin/env bash
# Package without touching the working ZIPs. Use only cached providers,
# a backend-free directory and mock-provider tests. No AWS CLI calls.
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."
export AWS_PROFILE=warnwatcher-prod AWS_REGION=us-west-2 AWS_DEFAULT_REGION=us-west-2
export AWS_EC2_METADATA_DISABLED=true AWS_CONFIG_FILE=/dev/null AWS_SHARED_CREDENTIALS_FILE=/dev/null
export CHECKPOINT_DISABLE=1
unset TF_DATA_DIR TF_WORKSPACE TF_CLI_ARGS TF_CLI_ARGS_init TF_CLI_ARGS_test
providers="$PWD/infra/.terraform/providers"
if [[ ! -d "$providers" ]]; then
  echo "Local validation requires the locked providers in $providers." >&2
  exit 1
fi
mkdir -p build
review="$(mktemp -d "$PWD/build/validate.XXXXXX")"
mkdir -p "$review/scripts" "$review/infra/tests"
cp scripts/build_lambdas.sh "$review/scripts/"
cp infra/*.tf infra/.terraform.lock.hcl "$review/infra/"
cp infra/tests/*.tftest.hcl "$review/infra/tests/"
ln -s "$PWD/lambda" "$review/lambda"
echo "Isolated validation directory: $review"
bash "$review/scripts/build_lambdas.sh" > "$review/build.log" || { tail -30 "$review/build.log"; exit 1; }
tail -7 "$review/build.log"
for archive in "$review"/dist/*.zip; do
  unzip -tq "$archive"
done
python3 - "$review/dist/ingest.zip" <<'PY'
from sys import argv
from zipfile import ZipFile
from pathlib import Path

with ZipFile(argv[1]) as archive:
    expected = {"app.py", "repair_formats.py", "diagnostics.py", "incidents/health.py",
                "incidents/evidence.py", "incidents/storage.py", "formats/CA.json", "formats/NC.json",
                "ca_xlsx.py", "nc_csv.py", "collection.py", "candidates.py",
                "state_feeds.py", "states/reader.py", "states/trial.py", "states/registry.py",
                "bs4/__init__.py", "pypdf/__init__.py",
                "pipeline.py", "shadow_storage.py", "schedules.json", "jurisdictions.json",
                "filings.py", "filing_keys.py", "alert_states.json"}
    missing = expected.difference(archive.namelist())
    if missing:
        raise SystemExit(f"Missing ingestion files: {sorted(missing)}")
    if any(name.startswith(("fixtures/", "scripts/", "WARNwatcher-sources")) or
           (name.startswith("states/") and not name.endswith(("/", ".py"))) for name in archive.namelist()):
        raise SystemExit("Local fixture or planning data in ingestion ZIP")
shared = ["monitoring.py", "ingest/filing_keys.py", "ingest/alert_states.json"]
for name, members in {"watchlist_api": ["watchlist_api/collector_admin.py", *shared],
                      "match_notify": shared,
                      "collector_control": ["github_dispatch.py", "incidents/control.py", "incidents/repair.py",
                                            "cryptography/__init__.py", "formats/NC.json"]}.items():
    with ZipFile(Path(argv[1]).with_name(name + ".zip")) as archive:
        if set(members) - set(archive.namelist()):
            raise SystemExit("Incomplete package for " + name)
PY
terraform -chdir="$review/infra" fmt -check
terraform -chdir="$review/infra" fmt -check tests
terraform -chdir="$review/infra" init -backend=false -lockfile=readonly -plugin-dir="$providers" -input=false -no-color
terraform -chdir="$review/infra" validate -no-color
terraform -chdir="$review/infra" test -no-color
