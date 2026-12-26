#!/usr/bin/env bash
# The production half of ops/doj-ship-batch.sh. It is streamed to the VM over ssh
# (`ssh host bash -s -- <cmd> < this file`); there is no need to copy it there.
#
#   check                 print the VM's readiness as key=value lines, change nothing
#   ingest <archive>      unpack one batch archive (made by doj-prepare-batch.py pack)
#                         and run `run.py ingest-batch` on it
#   missing <DS:FILE>...  record files DOJ cannot serve in missing_documents (the admin
#                         list of missing files); a file the site already has is skipped
#
# The ingest runs as the service's user with the service's environment file, through
# systemd-run, so it sees the same R2 settings as the site even when .env is readable
# only by root, and every file it writes keeps the service's owner. Only one ingest
# runs at a time (flock). The service is not restarted here.
#
# Settings (environment): REMOTE_DIR (default /opt/epstein), SERVICE_NAME (epstein),
# MIN_MEM_GB (6). RUN_AS=direct runs python as the calling user without sudo or
# systemd-run; the tests use it.
set -euo pipefail

REMOTE_DIR="${REMOTE_DIR:-/opt/epstein}"
SERVICE="${SERVICE_NAME:-epstein}"
MIN_MEM_GB="${MIN_MEM_GB:-6}"
RUN_AS="${RUN_AS:-service}"
PY="${PY:-${REMOTE_DIR}/venv/bin/python}"
STAGING="${REMOTE_DIR}/.ingest-staging"
LOCK="${REMOTE_DIR}/.ingest.lock"

as_root() { if [ "$RUN_AS" = direct ]; then "$@"; else sudo "$@"; fi; }

service_user() {
    local u=""
    if [ "$RUN_AS" != direct ]; then
        u="$(systemctl show -p User --value "$SERVICE" 2>/dev/null || true)"
    fi
    [ -n "$u" ] || u="$(stat -c %U "${REMOTE_DIR}/epstein.db" 2>/dev/null || id -un)"
    echo "$u"
}

gb() { awk -v k="$1" 'BEGIN {printf "%.1f", k / 1024 / 1024}'; }

cmd_check() {
    local free_kb mem_kb vec_kb user busy
    free_kb="$(df -Pk "$REMOTE_DIR" | awk 'NR==2 {print $4}')"
    mem_kb="$(awk '/^MemAvailable:/ {print $2}' /proc/meminfo 2>/dev/null || echo 0)"
    vec_kb="$(du -sk "${REMOTE_DIR}/vector_store" 2>/dev/null | awk '{print $1}')"
    vec_kb="${vec_kb:-0}"
    user="$(service_user)"
    busy=no
    if [ -e "$LOCK" ] && command -v flock >/dev/null && ! flock -n "$LOCK" true; then busy=yes; fi

    echo "run_py_has_ingest_batch=$(grep -q '"ingest-batch"' "${REMOTE_DIR}/run.py" && echo yes || echo no)"
    echo "service_user=${user}"
    echo "service_active=$(systemctl is-active "$SERVICE" 2>/dev/null || echo unknown)"
    echo "disk_free_gb=$(gb "$free_kb")"
    echo "mem_available_gb=$(gb "$mem_kb")"
    echo "vector_store_gb=$(gb "$vec_kb")"
    echo "ingest_running=${busy}"

    local problems=()
    grep -q '"ingest-batch"' "${REMOTE_DIR}/run.py" ||
        problems+=("the deployed run.py has no ingest-batch command: deploy main first")
    # The vector pickles are rewritten beside the old ones, then swapped in.
    [ "$free_kb" -gt $((vec_kb * 2 + 5 * 1024 * 1024)) ] ||
        problems+=("less free disk than twice the vector store plus 5 GB")
    [ "$mem_kb" -ge $((MIN_MEM_GB * 1024 * 1024)) ] ||
        problems+=("under ${MIN_MEM_GB} GB of memory available (the ingest loads the whole vector matrix)")
    [ "$busy" = no ] || problems+=("another ingest is running")
    if [ "${#problems[@]}" -eq 0 ]; then
        echo "ready=yes"
    else
        echo "ready=no"
        printf 'problem=%s\n' "${problems[@]}"
        return 1
    fi
}

cmd_prepare_staging() {
    as_root mkdir -p "$STAGING"
    as_root chown "$(id -un)" "$STAGING"
    echo "staging=${STAGING}"
}

cmd_ingest() {
    local archive="$1" user work top rc
    [ -f "$archive" ] || { echo "no such archive: $archive" >&2; return 1; }
    user="$(service_user)"

    exec 9>"$LOCK"
    if command -v flock >/dev/null; then
        flock -n 9 || { echo "another ingest is running" >&2; return 1; }
    fi

    work="${STAGING}/$(basename "$archive" .tar.gz).$$"
    mkdir -p "$work"
    tar -xzf "$archive" -C "$work" --no-same-owner
    top="$(find "$work" -mindepth 1 -maxdepth 1 -type d | head -n 1)"
    [ -n "$top" ] && [ -d "$top/extracted_text" ] ||
        { echo "archive has no <batch>/extracted_text" >&2; rm -rf "$work"; return 1; }
    as_root chown -R "$user" "$work"

    set +e
    if [ "$RUN_AS" = direct ]; then
        (cd "$REMOTE_DIR" && PYTHONUNBUFFERED=1 "$PY" run.py ingest-batch "$top" </dev/null)
    else
        sudo systemd-run --quiet --wait --pipe --collect \
            --uid="$user" --working-directory="$REMOTE_DIR" \
            -p EnvironmentFile=-"${REMOTE_DIR}/.env" --setenv=PYTHONUNBUFFERED=1 \
            "$PY" run.py ingest-batch "$top" </dev/null
    fi
    rc=$?
    set -e

    # 0 = all ingested, 2 = some documents skipped because their file is not in R2.
    # Either way the database has what it can take; the batch can be shipped again.
    if [ "$rc" -eq 0 ] || [ "$rc" -eq 2 ]; then
        as_root rm -rf "$work"
        rm -f "$archive"
    else
        echo "ingest failed; kept ${work} and ${archive} for a look" >&2
    fi
    echo "ingest_exit=${rc}"
    return "$rc"
}

cmd_missing() {
    [ "$#" -gt 0 ] || { echo "usage: missing <DS:FILE>..." >&2; return 64; }
    local code run=()
    # A short transaction with a long wait, so it queues behind the site's own writes.
    code='
import re, sqlite3, sys
con = sqlite3.connect("file:epstein.db?mode=rw", uri=True, timeout=60)
added = known = 0
listed = []
with con:
    for item in sys.argv[1:]:
        m = re.fullmatch(r"(\d{1,2}):(EFTA\d{8}\.\w{2,4})", item)
        if not m:
            sys.exit(f"bad item: {item}")
        ds, name = int(m[1]), m[2]
        if con.execute("SELECT 1 FROM documents WHERE path = ?",
                       (f"DOJ Disclosures/Data Set {ds}/{name}",)).fetchone():
            listed.append(name)
            continue
        old = con.execute("SELECT 1 FROM missing_documents WHERE filename = ? AND dataset_num = ?",
                          (name, ds)).fetchone()
        con.execute("""INSERT INTO missing_documents (filename, url, dataset_num, page_found_on)
                       VALUES (?, ?, ?, NULL)
                       ON CONFLICT(filename, dataset_num) DO UPDATE SET
                           last_checked = CURRENT_TIMESTAMP, check_count = check_count + 1""",
                    (name, f"https://www.justice.gov/epstein/files/DataSet%20{ds}/{name}", ds))
        added += not old
        known += bool(old)
total = con.execute("SELECT COUNT(*) FROM missing_documents").fetchone()[0]
print(f"missing_documents: {added} added, {known} already listed, {total} in all")
if listed:
    print("skipped, the site has a record for them: " + " ".join(listed))
'
    if [ "$RUN_AS" != direct ]; then run=(sudo -u "$(service_user)"); fi
    (cd "$REMOTE_DIR" && ${run[@]+"${run[@]}"} "$PY" -c "$code" "$@" </dev/null)
}

case "${1:-}" in
check) cmd_check ;;
missing) shift; cmd_missing "$@" ;;
prepare) cmd_prepare_staging ;;
ingest) cmd_ingest "${2:?usage: ingest <archive.tar.gz>}" ;;
*) echo "usage: $0 check | prepare | ingest <archive.tar.gz> | missing <DS:FILE>..." >&2; exit 64 ;;
esac
