#!/usr/bin/env bash
# Record original stock.raw SHA-256 and compare against the immutable expected value.
set -uo pipefail
BASE="${1:?base dir}"; LABEL="${2:-check}"
EXPECT=55be4be485cb899425c04c7a834eaaec0c33982166137d545f0d4a5c0ca241fb
STOCK=/root/s5m2-v37/work/review/stock.raw
got=$(sha256sum "$STOCK" | awk '{print $1}')
ts=$(date -Iseconds)
echo "$ts $LABEL $got $STOCK" >> "$BASE/stock.sha256.log"
if [ "$got" != "$EXPECT" ]; then
  echo "STOCK_SHA_MISMATCH label=$LABEL got=$got expected=$EXPECT"
  exit 1
fi
echo "STOCK_SHA_OK label=$LABEL $got"