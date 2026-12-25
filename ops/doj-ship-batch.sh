#!/usr/bin/env bash
# Ship prepared DOJ gap batches to production and add them to the site.
#
#   ops/doj-ship-batch.sh [--dry-run] [--no-restart] BATCH [BATCH...]
#
# BATCH is a batch folder made by ops/doj-fill-gaps.py and prepared with
# ops/doj-prepare-batch.py (extract, embed, upload, pack), or its <batch>.tar.gz.
# Run from your Mac in the main checkout; it reads SSH details from .deploy.env.
#
# For each batch it:
#   1. checks the files were uploaded to R2 (uploaded.jsonl has no failures or conflicts)
#   2. checks the VM is ready (deployed code, disk, memory, no other ingest running)
#   3. copies the archive to the VM and runs `run.py ingest-batch` there through
#      ops/doj-ingest-remote.sh, which only adds documents and never deletes
# Then it restarts the service once, so the site loads the new search vectors, waits for
# the site to come back, and checks the new documents are listed.
#
# --dry-run     run the checks only; copy and change nothing
# --no-restart  ingest but leave the restart for later (search vectors stay old until then;
#               the server refuses to save over the newer ones in the meantime)
#
# Shipping a batch twice is harmless: documents already in the database are skipped.
# Each run appends what happened to <batch>/shipped.jsonl.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
REMOTE_SCRIPT="${ROOT}/ops/doj-ingest-remote.sh"
SITE="${SITE:-https://epsteinfta.com}"
# shellcheck disable=SC1091
source "${ROOT}/.deploy.env"
SSH_TARGET="${SSH_USER:?}@${SSH_HOST:?}"
REMOTE_DIR="${REMOTE_DIR:-/opt/epstein}"
SERVICE="${SERVICE_NAME:-epstein}"
REMOTE_ENV="REMOTE_DIR=${REMOTE_DIR} SERVICE_NAME=${SERVICE}"

DRY_RUN=false
RESTART=true
BATCHES=()
for arg in "$@"; do
    case "$arg" in
    --dry-run) DRY_RUN=true ;;
    --no-restart) RESTART=false ;;
    -h | --help) sed -n '2,25p' "$0"; exit 0 ;;
    -*) echo "unknown option: $arg" >&2; exit 64 ;;
    *) BATCHES+=("$arg") ;;
    esac
done
[ "${#BATCHES[@]}" -gt 0 ] || { echo "usage: $0 [--dry-run] [--no-restart] BATCH..." >&2; exit 64; }

remote() { ssh "$SSH_TARGET" "env ${REMOTE_ENV} bash -s -- $*" <"$REMOTE_SCRIPT"; }

site_total() {
    curl -fsS "${SITE}/api/stats?nc=$(date +%s)$RANDOM" |
        python3 -c 'import json,sys; print(json.load(sys.stdin)["total_documents"])'
}

# ---- 1. local checks ------------------------------------------------------------------
ARCHIVES=()
FOLDERS=()
for b in "${BATCHES[@]}"; do
    b="${b%/}"
    if [ -d "$b" ]; then
        folder="$b"
        archive="${b}.tar.gz"
    else
        archive="$b"
        folder="${b%.tar.gz}"
    fi
    [ -f "$archive" ] || { echo "no archive ${archive}: run ops/doj-prepare-batch.py pack ${folder}" >&2; exit 1; }
    if [ -d "$folder" ]; then
        python3 - "$folder" <<'EOF' || exit 1
import json, sys
from collections import Counter
from pathlib import Path
batch = Path(sys.argv[1])
log = batch / "uploaded.jsonl"
if not log.exists():
    sys.exit(f"{batch.name}: nothing uploaded to R2 yet: run ops/doj-prepare-batch.py upload {batch}")
last = {}
for line in log.read_text().splitlines():
    if line.strip():
        r = json.loads(line)
        last[r["path"]] = r["status"]
bad = Counter(s for s in last.values() if s not in ("uploaded", "present", "replaced"))
ok = sum(1 for s in last.values() if s in ("uploaded", "present", "replaced"))
print(f"{batch.name}: {ok} files in R2" + (f", NOT in R2: {dict(bad)}" if bad else ""))
if bad:
    print("  documents for those files will be skipped by the ingest (it checks R2 itself)")
EOF
    else
        echo "$(basename "$archive"): no batch folder beside it, skipping the upload check"
    fi
    ARCHIVES+=("$archive")
    FOLDERS+=("$folder")
done

# ---- 2. VM checks ---------------------------------------------------------------------
echo "Checking the VM..."
if ! remote check; then
    echo "The VM is not ready; nothing was shipped." >&2
    exit 1
fi
BEFORE="$(site_total)"
echo "Site lists ${BEFORE} documents."

if $DRY_RUN; then
    echo "Dry run: would ship ${#ARCHIVES[@]} batch(es)$($RESTART && echo ", then restart ${SERVICE}")."
    exit 0
fi

# ---- 3. ship and ingest ---------------------------------------------------------------
STAGING="$(remote prepare | sed -n 's/^staging=//p')"
[ -n "$STAGING" ] || { echo "could not prepare the staging folder on the VM" >&2; exit 1; }

INSERTED=0
VECTORS=0
FAILED=0
for i in "${!ARCHIVES[@]}"; do
    archive="${ARCHIVES[$i]}"
    folder="${FOLDERS[$i]}"
    name="$(basename "$archive")"
    echo
    echo "=== ${name} ($(du -h "$archive" | cut -f1)) ==="
    scp -q "$archive" "${SSH_TARGET}:${STAGING}/${name}"
    out="$(mktemp)"
    set +e
    remote ingest "${STAGING}/${name}" 2>&1 | tee "$out"
    rc="${PIPESTATUS[0]}"
    set -e
    ins="$(sed -n 's/^ *Inserted: *\([0-9]*\).*/\1/p' "$out" | tail -n 1)"
    vec="$(sed -n 's/^ *Vectors added: *\([0-9]*\).*/\1/p' "$out" | tail -n 1)"
    nofile="$(sed -n 's/.*⚠ \([0-9]*\) skipped: file not on disk or in R2.*/\1/p' "$out" | tail -n 1)"
    rm -f "$out"
    INSERTED=$((INSERTED + ${ins:-0}))
    VECTORS=$((VECTORS + ${vec:-0}))
    [ "$rc" -eq 0 ] || [ "$rc" -eq 2 ] || FAILED=$((FAILED + 1))
    if [ -d "$folder" ]; then
        printf '{"at": "%s", "archive": "%s", "exit": %s, "inserted": %s, "vectors_added": %s, "no_file": %s}\n' \
            "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$name" "$rc" "${ins:-0}" "${vec:-0}" "${nofile:-0}" \
            >>"${folder}/shipped.jsonl"
    fi
    if [ "$rc" -ne 0 ] && [ "$rc" -ne 2 ]; then
        echo "Ingest of ${name} failed (exit ${rc}); stopping before the next batch." >&2
        break
    fi
done

echo
echo "Inserted ${INSERTED} documents, added ${VECTORS} search vectors."

# ---- 4. restart and verify ------------------------------------------------------------
if [ "$INSERTED" -gt 0 ] || [ "$VECTORS" -gt 0 ]; then
    if $RESTART; then
        echo "Restarting ${SERVICE} so it loads the new search vectors..."
        ssh "$SSH_TARGET" "sudo systemctl restart ${SERVICE}"
        up=false
        for _ in $(seq 1 60); do
            sleep 5
            if curl -fsS -o /dev/null "${SITE}/api/stats?nc=$(date +%s)$RANDOM"; then up=true; break; fi
        done
        $up || { echo "Site not answering after 5 minutes: ssh ${SSH_TARGET} 'journalctl -u ${SERVICE} -n 50'" >&2; exit 1; }
        AFTER="$(site_total)"
        echo "Site is up and lists ${AFTER} documents ($((AFTER - BEFORE)) more than before; expected ${INSERTED})."
    else
        echo "Not restarted (--no-restart): the site's search vectors stay old until ${SERVICE} restarts."
    fi
fi

# Spot-check: one document from each batch is listed by the site.
for folder in "${FOLDERS[@]}"; do
    [ -d "${folder}/extracted_text" ] || continue
    fname="$(python3 -c 'import json,sys,glob; f=sorted(glob.glob(sys.argv[1]+"/extracted_text/*.json")); print(json.load(open(f[0]))["filename"] if f else "")' "$folder")"
    [ -n "$fname" ] || continue
    n="$(curl -fsS -G "${SITE}/api/documents/export" --data-urlencode "filename=${fname}" -d "nc=$RANDOM" |
        python3 -c 'import json,sys; print(json.load(sys.stdin)["total"])' 2>/dev/null || echo "?")"
    echo "$(basename "$folder"): ${fname} listed on the site: $([ "$n" != "?" ] && [ "$n" -ge 1 ] && echo yes || echo "NO (${n})")"
done

[ "$FAILED" -eq 0 ] || exit 1
