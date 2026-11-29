#!/bin/bash
# Restore the S3 backup into a folder (never over the live data). READ access needed: use an admin
# profile, not the upload-only one. Changes nothing in S3 and nothing outside --dest.
#
# Usage: scripts/restore_from_s3.sh --dest DIR --profile ADMIN_PROFILE [--only TIER] [--dry-run]
#          [--bucket NAME] [--region REGION]
#   --only   recordings | sensitive | market | derived | memory   (default: all five)
#   --dry-run  print what would be copied; copy nothing
# Bucket and region default to TICK_S3_BUCKET / AWS_REGION from the environment or .env.
#
# Result under DEST:  backend/backtest/data, backend/algo/logs, backend/backtest/results (the
# recordings and sensitive files, in the layout of the repo), backend/... (the market and derived
# archives extracted in place) and memory/ (Claude's memory folder). Look it over, then copy what
# you want back into the repo; nothing is overwritten for you.
set -u
ROOT=$(cd "$(dirname "$0")/.." && pwd)
DEST=""; PROFILE=""; ONLY=""; DRY=0
BUCKET=${TICK_S3_BUCKET:-}; REGION=${AWS_REGION:-}
envval() { grep -E "^$1=" "$ROOT/.env" 2>/dev/null | head -1 | cut -d= -f2- | tr -d "\"'"; }
[ -z "$BUCKET" ] && BUCKET=$(envval TICK_S3_BUCKET)
[ -z "$REGION" ] && REGION=$(envval AWS_REGION)
while [ $# -gt 0 ]; do
  case "$1" in
    --dest) DEST=$2; shift 2;;
    --profile) PROFILE=$2; shift 2;;
    --only) ONLY=$2; shift 2;;
    --bucket) BUCKET=$2; shift 2;;
    --region) REGION=$2; shift 2;;
    --dry-run) DRY=1; shift;;
    -h|--help) sed -n '2,16p' "$0" | sed 's/^# \{0,1\}//'; exit 0;;
    *) echo "unknown option: $1" >&2; exit 2;;
  esac
done
[ -z "$DEST" ] && { echo "--dest DIR is required (restore into a scratch folder, not the repo)" >&2; exit 2; }
[ -z "$PROFILE" ] && { echo "--profile is required: reading needs an admin profile (the upload-only user cannot read)" >&2; exit 2; }
[ -z "$BUCKET" ] || [ -z "$REGION" ] && { echo "bucket and region unknown: pass --bucket/--region or set TICK_S3_BUCKET / AWS_REGION" >&2; exit 2; }
case "$ONLY" in ""|recordings|sensitive|market|derived|memory) ;; *) echo "--only: recordings | sensitive | market | derived | memory" >&2; exit 2;; esac
case "$(cd "$(dirname "$DEST")" 2>/dev/null && pwd)/$(basename "$DEST")" in
  "$ROOT"|"$ROOT"/backend|"$ROOT"/backend/*) echo "refusing to restore into the live repo data: choose another --dest" >&2; exit 2;;
esac
AWS=(aws --profile "$PROFILE" --region "$REGION")
FLAGS=(--only-show-errors); [ "$DRY" = 1 ] && FLAGS+=(--dryrun)
show() { echo "+ ${*//$BUCKET/<bucket>}"; }
run() { show "$@"; "$@"; }
want() { [ -z "$ONLY" ] || [ "$ONLY" = "$1" ]; }
mkdir -p "$DEST"

for tier in recordings sensitive; do
  want $tier || continue
  for kind in data:backend/backtest/data journals:backend/algo/logs results:backend/backtest/results; do
    run "${AWS[@]}" s3 sync "s3://$BUCKET/$tier/${kind%%:*}/" "$DEST/${kind#*:}/" "${FLAGS[@]}" || echo "  (nothing under $tier/${kind%%:*}/, or no access)"
  done
done
if want memory; then
  run "${AWS[@]}" s3 sync "s3://$BUCKET/sensitive/memory/" "$DEST/memory/" "${FLAGS[@]}" || echo "  (no memory folder in the bucket)"
fi
for tier in market derived; do
  want $tier || continue
  keys=$("${AWS[@]}" s3api list-objects-v2 --bucket "$BUCKET" --prefix "$tier/" --query 'Contents[].Key' --output text 2>/dev/null | tr '\t' '\n' | grep '\.tar\.gz$')
  for key in $keys; do
    if [ "$DRY" = 1 ]; then echo "+ would extract s3://<bucket>/$key into $DEST/backend"; continue; fi
    mkdir -p "$DEST/backend"
    show "${AWS[@]}" s3 cp "s3://$BUCKET/$key" - "|" tar xz -C "$DEST/backend"
    "${AWS[@]}" s3 cp "s3://$BUCKET/$key" - --only-show-errors | tar xz -C "$DEST/backend" || echo "  FAILED: $key"
  done
done
echo "done: look through $DEST, then copy what you need into the repo"
