#!/usr/bin/env bash
# Upload one file to the release R2 bucket, retry transient failures, and check the stored size.
# usage: r2_put.sh <file> <key> <cache-control> <content-type>
# Needs R2_ACCOUNT_ID, R2_BUCKET, and the AWS credentials of the bucket in the environment.
set -euo pipefail

file="$1" key="$2" cache="$3" type="$4"
endpoint="https://${R2_ACCOUNT_ID}.r2.cloudflarestorage.com"
size="$(stat -c%s "$file")"

for attempt in 1 2 3 4; do
  if aws s3 cp "$file" "s3://${R2_BUCKET}/${key}" --endpoint-url "$endpoint" \
       --cache-control "$cache" --content-type "$type" &&
     stored="$(aws s3api head-object --bucket "$R2_BUCKET" --key "$key" --endpoint-url "$endpoint" \
       --query ContentLength --output text)" &&
     [ "$stored" = "$size" ]; then
    exit 0
  fi
  echo "upload of $key failed (attempt $attempt)" >&2
  sleep $((attempt * 15))
done
echo "giving up on $key" >&2
exit 1
