#!/usr/bin/env bash
# Reproducible Track-A runner. Usage: run_track_a_all.sh <run_base_dir> "<modes>"
# Each mode uses a fresh disposable copy of stock.raw and a fresh virtual SD copy.
set -uo pipefail
BASE="${1:?run base dir required}"
MODES="${2:-main nosdlut restock}"
STOCK=/root/s5m2-v37/work/review/stock.raw
EXPECT=55be4be485cb899425c04c7a834eaaec0c33982166137d545f0d4a5c0ca241fb
CARD_SRC=/root/s5m2-v37/work/track-a/card2.initial.raw
NOSDLUT_SRC=/root/s5m2-v37/work/track-a/variants/card_nosdlut.raw
SCRIPTS=/mnt/e/S5M2/lumen-plus/evidence/track-a/scripts
export PYTHONPATH=/root/s5m2-v37/work/track-a-compat
mkdir -p "$BASE"
bash "$SCRIPTS/check_stock.sh" "$BASE" start || exit 4
if pgrep -f '[q]emu-system-aarch64' >/dev/null; then
  echo "STALE_QEMU_PROCESS" | tee -a "$BASE/orphan.log"
  pgrep -af '[q]emu-system-aarch64' | tee -a "$BASE/orphan.log"
  exit 5
fi
overall=0
for mode in $MODES; do
  echo "===== MODE $mode start $(date -Iseconds) ====="
  rm -rf "$BASE/$mode"; mkdir -p "$BASE/$mode"
  cp --sparse=auto "$STOCK" "$BASE/nand-$mode.raw"
  if [ "$mode" = "nosdlut" ]; then cp --sparse=auto "$NOSDLUT_SRC" "$BASE/card-$mode.raw";
  else cp --sparse=auto "$CARD_SRC" "$BASE/card-$mode.raw"; fi
  sha256sum "$STOCK" "$BASE/nand-$mode.raw" "$BASE/card-$mode.raw" > "$BASE/inputs-$mode.sha256"
  python3 "$SCRIPTS/run_track_a_full.py" --mode "$mode" --out "$BASE/$mode" \
      --nand "$BASE/nand-$mode.raw" --card "$BASE/card-$mode.raw" \
      > "$BASE/$mode.stdout" 2>&1
  rc=$?
  echo "$rc" > "$BASE/$mode.rc"
  echo "===== MODE $mode rc=$rc end $(date -Iseconds) ====="
  if [ "$rc" -ne 0 ]; then overall=1; fi
  sleep 1
  if pgrep -f '[q]emu-system-aarch64' >/dev/null; then
    echo "ORPHAN_QEMU_AFTER_$mode" | tee -a "$BASE/orphan.log"
    pgrep -af '[q]emu-system-aarch64' | tee -a "$BASE/orphan.log"
    exit 6
  fi
  bash "$SCRIPTS/check_stock.sh" "$BASE" "after-$mode" || exit 4
  tail -25 "$BASE/$mode.stdout"
done
exit "$overall"