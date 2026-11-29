#!/bin/bash
# Create the backup bucket and the upload-only IAM user (idempotent). Prints the commands by
# default; --apply runs them. Needs an ADMIN profile (never the root user: it refuses).
#
# Usage: scripts/aws_bootstrap.sh --bucket NAME --region REGION --profile ADMIN_PROFILE [--user NAME] [--apply]
#   --user   IAM user for the platform to upload with (default ibclient-uploader)
#
# What it sets: a private bucket (public access blocked, AES256 default encryption, versioning), one
# lifecycle rule (Standard -> Glacier Instant Retrieval after 30 days, old versions expire after 30
# days, stale multipart uploads cleaned after 7), and an inline policy that lets the user PUT objects
# and LIST under recordings/ sensitive/ market/ derived/ only: no read, no delete. It does NOT create
# an access key: run `aws iam create-access-key --user-name USER` yourself, then
# `aws configure --profile USER` (see docs/data.md), and keep the secret out of chat and the repo.
set -u
BUCKET=""; REGION=""; PROFILE=""; USER_NAME=ibclient-uploader; APPLY=0
while [ $# -gt 0 ]; do
  case "$1" in
    --bucket) BUCKET=$2; shift 2;;
    --region) REGION=$2; shift 2;;
    --profile) PROFILE=$2; shift 2;;
    --user) USER_NAME=$2; shift 2;;
    --apply) APPLY=1; shift;;
    -h|--help) sed -n '2,14p' "$0" | sed 's/^# \{0,1\}//'; exit 0;;
    *) echo "unknown option: $1" >&2; exit 2;;
  esac
done
[ -z "$BUCKET" ] || [ -z "$REGION" ] || [ -z "$PROFILE" ] && { echo "--bucket, --region and --profile are required" >&2; exit 2; }
AWS=(aws --profile "$PROFILE" --region "$REGION")
WHO=$("${AWS[@]}" sts get-caller-identity --query Arn --output text 2>&1) || { echo "profile $PROFILE has no working credentials" >&2; exit 1; }
case "$WHO" in *:root) echo "profile $PROFILE is the ROOT user: create an admin IAM user and use that" >&2; exit 1;; esac
show() { echo "+ ${*//$BUCKET/<bucket>}"; }
step() { show "$@"; [ "$APPLY" = 1 ] && { "$@" >/dev/null || { echo "  FAILED" >&2; exit 1; }; }; return 0; }
[ "$APPLY" = 1 ] || echo "(printing only: add --apply to run these)"

if "${AWS[@]}" s3api head-bucket --bucket "$BUCKET" >/dev/null 2>&1; then echo "bucket exists: configuring it again is harmless"
elif [ "$REGION" = us-east-1 ]; then step "${AWS[@]}" s3api create-bucket --bucket "$BUCKET"
else step "${AWS[@]}" s3api create-bucket --bucket "$BUCKET" --create-bucket-configuration "LocationConstraint=$REGION"; fi
step "${AWS[@]}" s3api put-public-access-block --bucket "$BUCKET" --public-access-block-configuration \
  BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
step "${AWS[@]}" s3api put-bucket-encryption --bucket "$BUCKET" --server-side-encryption-configuration \
  '{"Rules":[{"ApplyServerSideEncryptionByDefault":{"SSEAlgorithm":"AES256"}}]}'
step "${AWS[@]}" s3api put-bucket-versioning --bucket "$BUCKET" --versioning-configuration Status=Enabled
step "${AWS[@]}" s3api put-bucket-lifecycle-configuration --bucket "$BUCKET" --lifecycle-configuration \
  '{"Rules":[{"ID":"all-tier","Status":"Enabled","Filter":{"Prefix":""},"Transitions":[{"Days":30,"StorageClass":"GLACIER_IR"}],"NoncurrentVersionExpiration":{"NoncurrentDays":30},"AbortIncompleteMultipartUpload":{"DaysAfterInitiation":7}}]}'

if "${AWS[@]}" iam get-user --user-name "$USER_NAME" >/dev/null 2>&1; then echo "user exists: only its policy is refreshed"
else step "${AWS[@]}" iam create-user --user-name "$USER_NAME"; fi
POLICY='{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Action":["s3:PutObject"],"Resource":["arn:aws:s3:::'$BUCKET'/recordings/*","arn:aws:s3:::'$BUCKET'/sensitive/*","arn:aws:s3:::'$BUCKET'/market/*","arn:aws:s3:::'$BUCKET'/derived/*"]},{"Effect":"Allow","Action":["s3:ListBucket"],"Resource":"arn:aws:s3:::'$BUCKET'","Condition":{"StringLike":{"s3:prefix":["recordings/*","sensitive/*","market/*","derived/*"]}}}]}'
step "${AWS[@]}" iam put-user-policy --user-name "$USER_NAME" --policy-name upload --policy-document "$POLICY"
cat <<TXT

Next, by hand (the secret must not pass through chat or the repo):
  aws --profile $PROFILE iam create-access-key --user-name $USER_NAME
  aws configure --profile $USER_NAME            # paste the key, region $REGION
  then put TICK_S3_BUCKET, AWS_PROFILE=$USER_NAME and AWS_REGION=$REGION in .env and run
  cd backend && ../.venv/bin/python -m backtest data --sync --dry-run
TXT
