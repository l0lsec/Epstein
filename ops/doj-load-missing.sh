#!/usr/bin/env bash
# Record the files DOJ cannot serve in the site's missing_documents table.
#
#   ops/doj-load-missing.sh [--dry-run] LEDGER [LEDGER|DS:FILE...]
#
# LEDGER is a ledger.jsonl written by ops/doj-fill-gaps.py; its "miss" (withdrawn),
# "empty" and "broken" entries are loaded. DS:FILE (9:EFTA00597207.pdf) adds a file by
# hand, for one DOJ stores cut short with no readable page. Running it again only
# updates the dates. Nothing is removed and the service is not restarted.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DRY_RUN=false
[ "${1:-}" != --dry-run ] || { DRY_RUN=true; shift; }
[ "$#" -gt 0 ] || { sed -n '2,9p' "$0"; exit 64; }

ITEMS="$(python3 -c '
import json, re, sys
items = set()
for arg in sys.argv[1:]:
    if re.fullmatch(r"\d{1,2}:EFTA\d{8}\.\w{2,4}", arg):
        items.add(arg)
        continue
    for line in open(arg):
        r = json.loads(line)
        if r["type"] in ("miss", "empty", "broken"):
            name = r.get("name") or "EFTA%08d.pdf" % r["efta"]
            items.add("%d:%s" % (r["ds"], name))
print("\n".join(sorted(items)))
' "$@")"
[ -n "$ITEMS" ] || { echo "nothing to load"; exit 0; }
echo "$(wc -l <<<"$ITEMS" | tr -d ' ') files DOJ cannot serve"
if $DRY_RUN; then echo "$ITEMS"; exit 0; fi

# shellcheck disable=SC1091
source "${ROOT}/.deploy.env"
ssh "${SSH_USER:?}@${SSH_HOST:?}" \
    "env REMOTE_DIR=${REMOTE_DIR:-/opt/epstein} SERVICE_NAME=${SERVICE_NAME:-epstein} bash -s -- missing $(tr '\n' ' ' <<<"$ITEMS")" \
    <"${ROOT}/ops/doj-ingest-remote.sh"
