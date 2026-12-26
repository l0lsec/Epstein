#!/usr/bin/env bash
# Close the DOJ gaps end to end, one disk-sized batch at a time, until none are left.
#
#   caffeinate -is ops/doj-backfill.sh [RUN_DIR]
#
# Each round downloads about BATCH_GB of missing files (ops/doj-fill-gaps.py) while the
# previous batch is processed in the background: extract and embed, upload to R2, delete
# the verified local copies, then add it to the site (ops/doj-ship-batch.sh, one service
# restart per batch). At most one batch is processed at a time, so at most two batches
# are on disk. One ledger in RUN_DIR carries the run, so stopping and starting again
# picks up where it left off, and batches left part-way are finished first.
#
# It stops by itself when all gaps are done, when DOJ refuses or answers oddly, when a
# step fails, or when the disk is too full. To stop cleanly after the current batch:
#   touch RUN_DIR/STOP
# Ctrl-C stops everything at once; that is safe too (the next run resumes).
#
# KEEP=1 keeps everything instead (for a big disk): each batch is extracted, embedded,
# uploaded to R2 (UPLOAD=0 leaves that for the end too) and packed in the background, but
# its files stay and nothing reaches the site until every gap is done. Then all batches
# are shipped in one go with a single service restart. Run it on an APFS disk (or an APFS
# disk image on an exFAT drive): exFAT adds a `._` sidecar beside every file.
#
# Settings (environment): PYTHON (default ~/doj-batches/venv/bin/python), BATCH_GB (2.5),
# MIN_FREE_GB (5), DELAY (0.67 s between DOJ requests, about 1.5 per second), WORKERS (2,
# gaps worked at once; DELAY still caps the request rate across all of them),
# MAX_BATCHES (0 = no limit), GAPS (reconciliation/doj-gaps-2026-11-21.csv), DATASETS (all),
# KEEP (0), UPLOAD (1, with KEEP=1), NOTIFY (1: a Mac notification whenever the run ends,
# with the reason, so a stop overnight doesn't go unnoticed).
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUN_DIR="${1:-$HOME/doj-batches/full}"
PYTHON="${PYTHON:-$HOME/doj-batches/venv/bin/python}"
BATCH_GB="${BATCH_GB:-2.5}"
MIN_FREE_GB="${MIN_FREE_GB:-5}"
DELAY="${DELAY:-0.67}"
WORKERS="${WORKERS:-2}"
MAX_BATCHES="${MAX_BATCHES:-0}"
KEEP="${KEEP:-0}"
UPLOAD="${UPLOAD:-1}"
NOTIFY="${NOTIFY:-1}"
ROUNDS=0
GAPS="${GAPS:-$ROOT/reconciliation/doj-gaps-2026-11-21.csv}"
LEDGER="$RUN_DIR/ledger.jsonl"
LOG="$RUN_DIR/backfill.log"
BG_PID=""
BG_BATCHES=()

mkdir -p "$RUN_DIR"
exec > >(tee -a "$LOG") 2>&1

say() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }
STOP_MSG=""
stop() { STOP_MSG="$1"; say "STOPPED: $1"; exit "${2:-1}"; }

notify() {
    [ "$NOTIFY" = 1 ] && command -v osascript >/dev/null || return 0
    osascript -e 'on run argv' -e 'display notification (item 1 of argv) with title "DOJ backfill" sound name "Basso"' \
        -e 'end run' "$1" >/dev/null 2>&1 || true
}
# Every way out of the run says why: a stop() reason, Ctrl-C, or an unexpected exit.
on_exit() {
    local rc=$?
    notify "${STOP_MSG:-exited unexpectedly (code $rc)}. Log: $LOG"
}
trap on_exit EXIT

# Background jobs of a script ignore Ctrl-C, so take the whole process group down.
on_interrupt() { trap - INT TERM; STOP_MSG="interrupted"; say "interrupted; stopping all steps"; kill -TERM 0 2>/dev/null; exit 130; }
trap on_interrupt INT TERM

[ -x "$PYTHON" ] || stop "no python at $PYTHON (set PYTHON)"
[ -f "$GAPS" ] || stop "no gap list at $GAPS"
cd "$ROOT"

has_data() { [ -d "$1/DOJ Disclosures" ] && [ -n "$(find "$1/DOJ Disclosures" -type f ! -name '*.part' -print -quit)" ]; }
shipped() { [ -f "$1/shipped.jsonl" ] && grep -q '"exit": [02],' "$1/shipped.jsonl"; }
prepared() { [ -f "$1/prepared" ] && [ -f "$1.tar.gz" ]; }
# A batch still owes work: KEEP=1 asks only that it is prepared, otherwise that it is shipped.
pending() {
    if [ "$KEEP" = 1 ]; then ! prepared "$1"; else ! shipped "$1"; fi
}

# KEEP=1: everything but clean and ship; the files stay on disk.
keep_batch() {
    local b="$1" step
    say "$(basename "$b"): extract, embed$([ "$UPLOAD" = 1 ] && echo ", upload"), pack (files kept)"
    for step in extract embed $([ "$UPLOAD" = 1 ] && echo upload) pack; do
        if [ "$step" = upload ]; then
            # Uploads fail now and then (a big PDF while the downloads share the line); the
            # step retries only what failed, so give it two more rounds before stopping.
            "$PYTHON" ops/doj-prepare-batch.py upload "$b" ||
                { sleep 120; "$PYTHON" ops/doj-prepare-batch.py upload "$b"; } ||
                { sleep 300; "$PYTHON" ops/doj-prepare-batch.py upload "$b"; } ||
                stop "upload of $(basename "$b") failed (see failed rows in $b/uploaded.jsonl)"
            continue
        fi
        "$PYTHON" ops/doj-prepare-batch.py "$step" "$b" || stop "$step of $(basename "$b") failed"
    done
    date -u +%Y-%m-%dT%H:%M:%SZ >"$b/prepared"
}

# KEEP=1, after the last gap: upload what is left, then ship every batch not yet on the
# site in one call, so the service restarts once.
ship_all() {
    local b todo=()
    for b in "$RUN_DIR"/b[0-9][0-9][0-9]; do
        [ -d "$b" ] && ! shipped "$b" && [ -d "$b/extracted_text" ] || continue
        if [ "$UPLOAD" != 1 ]; then
            say "$(basename "$b"): uploading to R2"
            "$PYTHON" ops/doj-prepare-batch.py upload "$b" || stop "upload of $(basename "$b") failed"
        fi
        todo+=("$b")
    done
    [ "${#todo[@]}" -gt 0 ] || { say "nothing left to ship"; return 0; }
    say "shipping ${#todo[@]} batches to production (one restart at the end)"
    ./ops/doj-ship-batch.sh "${todo[@]}" || stop "shipping failed"
}

finish_batch() {
    local b="$1"
    if [ "$KEEP" = 1 ]; then keep_batch "$b"; return; fi
    say "$(basename "$b"): extract, embed, upload, clean, pack"
    "$PYTHON" ops/doj-prepare-batch.py all --upload "$b" || stop "preparing $(basename "$b") failed"
    say "$(basename "$b"): shipping to production"
    ./ops/doj-ship-batch.sh "$b" || stop "shipping $(basename "$b") failed"
}

process_in_background() {
    local b="$1"
    say "$(basename "$b"): processing in the background (log: $b/process.log)"
    (finish_batch "$b") >"$b/process.log" 2>&1 &
    BG_PID=$!
    BG_BATCHES=("$b")
}

# Wait for the batch being processed; stop the run if processing failed.
wait_background() {
    [ -n "$BG_PID" ] || return 0
    local b rc=0 failed=""
    wait "$BG_PID" || rc=$?
    BG_PID=""
    for b in "${BG_BATCHES[@]}"; do
        [ -f "$b/process.log" ] || continue
        grep -E '^(extract|upload|clean|pack): |^Inserted|^Site is up|listed on the site' "$b/process.log" |
            sed -E "s/^($(basename "$b"): )?/    $(basename "$b"): /"
        if [ -z "$failed" ] && pending "$b"; then failed="$b"; fi
    done
    if [ "$rc" -ne 0 ]; then
        b="${failed:-${BG_BATCHES[0]}}"
        BG_BATCHES=()
        stop "processing $(basename "$b") failed (see $b/process.log)"
    fi
    for b in "${BG_BATCHES[@]}"; do say "$(basename "$b"): $([ "$KEEP" = 1 ] && echo prepared || echo shipped)"; done
    BG_BATCHES=()
}

say "backfill starting in $RUN_DIR (batches of ${BATCH_GB} GB, ${DELAY}s between requests, ${WORKERS} workers$([ "$KEEP" = 1 ] && echo ", keeping files, shipping at the end"))"

# Batches left part-way by an earlier run are finished first. With KEEP=1 they are
# finished one after another in a single background job, so downloading resumes at once.
left=()
for b in "$RUN_DIR"/b[0-9][0-9][0-9]; do
    [ -d "$b" ] || continue
    if pending "$b" && { has_data "$b" || [ -d "$b/extracted_text" ]; }; then
        say "$(basename "$b") was left part-way; finishing it"
        if [ "$KEEP" = 1 ]; then left+=("$b"); else finish_batch "$b"; fi
        ROUNDS=$((ROUNDS + 1))
    fi
done
if [ "${#left[@]}" -gt 0 ]; then
    say "processing $(for b in "${left[@]}"; do basename "$b"; done | xargs) in the background (logs: <batch>/process.log)"
    (for b in "${left[@]}"; do finish_batch "$b" >"$b/process.log" 2>&1 || exit 1; done) &
    BG_PID=$!
    BG_BATCHES=("${left[@]}")
fi

while true; do
    if [ -e "$RUN_DIR/STOP" ]; then
        rm -f "$RUN_DIR/STOP"
        wait_background
        stop "STOP file found" 0
    fi
    if [ "$MAX_BATCHES" -gt 0 ] && [ "$ROUNDS" -ge "$MAX_BATCHES" ]; then
        wait_background
        stop "MAX_BATCHES=${MAX_BATCHES} reached" 0
    fi
    ROUNDS=$((ROUNDS + 1))

    n=1
    while [ -e "$(printf '%s/b%03d' "$RUN_DIR" "$n")" ]; do n=$((n + 1)); done
    b="$(printf '%s/b%03d' "$RUN_DIR" "$n")"
    mkdir -p "$b"

    say "$(basename "$b"): downloading up to ${BATCH_GB} GB"
    args=(--gaps "$GAPS" --out "$b" --ledger "$LEDGER" --max-gb "$BATCH_GB"
          --min-free-gb "$MIN_FREE_GB" --delay "$DELAY" --workers "$WORKERS" --accept-doj-age-check)
    [ -n "${DATASETS:-}" ] && args+=(--datasets "$DATASETS")
    "$PYTHON" ops/doj-fill-gaps.py "${args[@]}" | tee "$RUN_DIR/last-download.log"
    rc="${PIPESTATUS[0]}"
    [ -d "$b" ] && cp "$RUN_DIR/last-download.log" "$b/download.log"

    # One batch is processed at a time: ship the previous one before starting this one.
    wait_background
    if has_data "$b"; then
        process_in_background "$b"
    else
        rmdir "$b" 2>/dev/null || true
    fi

    if [ "$rc" -ne 0 ]; then
        wait_background
        stop "the downloader stopped (see $RUN_DIR/last-download.log)"
    fi
    # The downloader only stops early with a "Stopped:" line (size or disk limit); without
    # one it has worked through every open gap.
    if ! grep -q '^Stopped:' "$RUN_DIR/last-download.log"; then
        wait_background
        say "no open gaps left"
        "$PYTHON" ops/doj-fill-gaps.py --gaps "$GAPS" --out "$RUN_DIR" --ledger "$LEDGER" --summary
        [ "$KEEP" = 1 ] && ship_all
        stop "all gaps done" 0
    fi
    if grep -q '^Stopped: free disk' "$RUN_DIR/last-download.log"; then
        wait_background
        free_gb="$(df -Pk "$RUN_DIR" | awk 'NR==2 {printf "%d", $4 / 1024 / 1024}')"
        [ "$KEEP" != 1 ] || stop "disk full (${free_gb} GB free); KEEP=1 keeps every file, so free space or move RUN_DIR"
        [ "$free_gb" -gt $((MIN_FREE_GB + 2)) ] || stop "disk still nearly full after cleaning (${free_gb} GB free)"
    fi
done
