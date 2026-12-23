#!/usr/bin/env bash
set -euo pipefail

usage() {
  echo "Usage: $0 <web-bucket-name> <cloudfront-distribution-id> [--managed-coverage | --coverage-only] [--dryrun]" >&2
  exit 1
}
[[ $# -ge 2 ]] || usage

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
FRONTEND_DIR="$ROOT_DIR/frontend"
WEB_BUCKET="$1"
DIST_ID="$2"
shift 2
coverage_only=false
dryrun=false
for option in "$@"; do
  case "$option" in
    --managed-coverage) ;; # Retained for existing callers.
    --coverage-only) coverage_only=true ;;
    --dryrun) dryrun=true ;;
    *) usage ;;
  esac
done

[[ "${AWS_PROFILE:-}" == warnwatcher-prod ]] || { echo "Set AWS_PROFILE=warnwatcher-prod." >&2; exit 1; }
export AWS_REGION=us-west-2 AWS_DEFAULT_REGION=us-west-2
aws_cli=(aws --profile warnwatcher-prod)
[[ "$( "${aws_cli[@]}" sts get-caller-identity --query Account --output text)" == 591132358443 ]] || {
  echo "Unexpected AWS account. Stopped." >&2
  exit 1
}

# The hourly Lambda owns coverage.json, even when all feeds are paused.
options=(--delete --exclude coverage.json)
paths=("/*")
if $coverage_only; then
  options=(--exclude "*")
  paths=("/" "/coverage.json")
  for asset in index.html coverage.html coverage-map.js coverage.js shared.js public.css; do
    [[ -f "$FRONTEND_DIR/$asset" ]] || { echo "Missing $asset" >&2; exit 1; }
    options+=(--include "$asset")
    paths+=("/$asset")
  done
fi
if $dryrun; then options+=(--dryrun); fi
"${aws_cli[@]}" s3 sync "$FRONTEND_DIR" "s3://$WEB_BUCKET" "${options[@]}"
if $dryrun; then exit 0; fi
"${aws_cli[@]}" cloudfront create-invalidation --distribution-id "$DIST_ID" --paths "${paths[@]}"
echo "Frontend deployed to s3://$WEB_BUCKET"
