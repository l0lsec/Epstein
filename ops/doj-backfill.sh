#!/usr/bin/env bash
# Close the DOJ gaps end to end, one disk-sized batch at a time, until none are left.
#
#   caffeinate -is ops/doj-backfill.sh [RUN_DIR]
#
# Each round: download about BATCH_GB of missing files (ops/doj-fill-gaps.py), extract
# and embed them, upload to R2, delete the verified local copies, then add them to the
# site (ops/doj-ship-batch.sh, one service restart per batch). One ledger in RUN_DIR
# carries the run, so stopping and starting again picks up where it left off, and a
# batch interrupted mid-way is finished before a new one starts.
#
# It stops by itself when all gaps are done, when DOJ refuses or answers oddly, when a
# step fails, or when the disk is too full. To stop cleanly after the current batch:
#   touch RUN_DIR/STOP
#
# Settings (environment): PYTHON (default ~/doj-batches/venv/bin/python), BATCH_GB (3),
# MIN_FREE_GB (5), MAX_BATCHES (0 = no limit), GAPS (reconciliation/doj-gaps-2026-11-21.csv), DATASETS (all).
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUN_DIR="${1:-$HOME/doj-batches/full}"
PYTHON="${PYTHON:-$HOME/doj-batches/venv/bin/python}"
BATCH_GB="${BATCH_GB:-3}"
MIN_FREE_GB="${MIN_FREE_GB:-5}"
MAX_BATCHES="${MAX_BATCHES:-0}"
ROUNDS=0
GAPS="${GAPS:-$ROOT/reconciliation/doj-gaps-2026-11-21.csv}"
LEDGER="$RUN_DIR/ledger.jsonl"
LOG="$RUN_DIR/backfill.log"

mkdir -p "$RUN_DIR"
exec > >(tee -a "$LOG") 2>&1

say() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }
stop() { say "STOPPED: $1"; exit "${2:-1}"; }

[ -x "$PYTHON" ] || stop "no python at $PYTHON (set PYTHON)"
[ -f "$GAPS" ] || stop "no gap list at $GAPS"
cd "$ROOT"

has_data() { [ -d "$1/DOJ Disclosures" ] && [ -n "$(find "$1/DOJ Disclosures" -type f ! -name '*.part' -print -quit)" ]; }
shipped() { [ -f "$1/shipped.jsonl" ] && grep -q '"exit": [02],' "$1/shipped.jsonl"; }

finish_batch() {
    local b="$1"
    say "$(basename "$b"): extract, embed, upload, clean, pack"
    "$PYTHON" ops/doj-prepare-batch.py all --upload "$b" || stop "preparing $(basename "$b") failed"
    say "$(basename "$b"): shipping to production"
    ./ops/doj-ship-batch.sh "$b" || stop "shipping $(basename "$b") failed"
}

say "backfill starting in $RUN_DIR (batches of ${BATCH_GB} GB)"

# A batch left part-way by an earlier run is finished first.
for b in "$RUN_DIR"/b[0-9][0-9][0-9]; do
    [ -d "$b" ] || continue
    if ! shipped "$b" && { has_data "$b" || [ -d "$b/extracted_text" ]; }; then
        say "$(basename "$b") was not shipped; finishing it"
        finish_batch "$b"
        ROUNDS=$((ROUNDS + 1))
    fi
done

while true; do
    [ -e "$RUN_DIR/STOP" ] && { rm -f "$RUN_DIR/STOP"; stop "STOP file found" 0; }
    [ "$MAX_BATCHES" -gt 0 ] && [ "$ROUNDS" -ge "$MAX_BATCHES" ] && stop "MAX_BATCHES=${MAX_BATCHES} reached" 0
    ROUNDS=$((ROUNDS + 1))

    n=1
    while [ -e "$(printf '%s/b%03d' "$RUN_DIR" "$n")" ]; do n=$((n + 1)); done
    b="$(printf '%s/b%03d' "$RUN_DIR" "$n")"
    mkdir -p "$b"

    say "$(basename "$b"): downloading up to ${BATCH_GB} GB"
    args=(--gaps "$GAPS" --out "$b" --ledger "$LEDGER" --max-gb "$BATCH_GB"
          --min-free-gb "$MIN_FREE_GB" --accept-doj-age-check)
    [ -n "${DATASETS:-}" ] && args+=(--datasets "$DATASETS")
    "$PYTHON" ops/doj-fill-gaps.py "${args[@]}" | tee "$RUN_DIR/last-download.log"
    rc="${PIPESTATUS[0]}"
    [ -d "$b" ] && cp "$RUN_DIR/last-download.log" "$b/download.log"

    if has_data "$b"; then
        finish_batch "$b"
    else
        rmdir "$b" 2>/dev/null || true
    fi

    [ "$rc" -eq 0 ] || stop "the downloader stopped (see $RUN_DIR/last-download.log)"
    # The downloader only stops early with a "Stopped:" line (size or disk limit); without
    # one it has worked through every open gap.
    if ! grep -q '^Stopped:' "$RUN_DIR/last-download.log"; then
        say "no open gaps left"
        "$PYTHON" ops/doj-fill-gaps.py --gaps "$GAPS" --out "$RUN_DIR" --ledger "$LEDGER" --summary
        stop "all gaps done" 0
    fi
    if grep -q '^Stopped: free disk' "$RUN_DIR/last-download.log"; then
        free_gb="$(df -Pk "$RUN_DIR" | awk 'NR==2 {printf "%d", $4 / 1024 / 1024}')"
        [ "$free_gb" -gt $((MIN_FREE_GB + 2)) ] || stop "disk still nearly full after cleaning (${free_gb} GB free)"
    fi
done
