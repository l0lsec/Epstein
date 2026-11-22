#!/usr/bin/env bash
# Store R2 API credentials in this checkout's .env, for ops/doj-prepare-batch.py upload/clean.
#
# Create the token first: Cloudflare dashboard > R2 > Manage API tokens > Create Account API
# token, permission "Object Read & Write", scoped to the epsteinfta-docs bucket.
# The secret is typed into a hidden prompt: it never reaches your shell history, the process
# list or git (.env is ignored). The file is left readable by you only.
#
# Afterwards the script checks the token works with one read-only lookup in the bucket.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${ROOT}/.env"
ACCOUNT_ID="${R2_ACCOUNT_ID:-834b30cbb3f5f3ed6e289322814882b5}"
BUCKET="${R2_BUCKET:-epsteinfta-docs}"
PYTHON="${PYTHON:-python3}"

read -r -p "R2 Access Key ID: " KEY_ID
read -r -s -p "R2 Secret Access Key (hidden): " SECRET
echo
[ -n "$KEY_ID" ] && [ -n "$SECRET" ] || { echo "Both values are required." >&2; exit 1; }

# Replace any existing R2_* lines, keep everything else.
umask 077
printf 'R2_ACCOUNT_ID=%s\nR2_ACCESS_KEY_ID=%s\nR2_SECRET_ACCESS_KEY=%s\nR2_BUCKET=%s\n' \
    "$ACCOUNT_ID" "$KEY_ID" "$SECRET" "$BUCKET" |
"$PYTHON" -c '
import os, sys
path = sys.argv[1]
new = sys.stdin.read().splitlines()
keys = {l.split("=", 1)[0] for l in new}
old = open(path).read().splitlines() if os.path.exists(path) else []
kept = [l for l in old if l.split("=", 1)[0] not in keys]
tmp = path + ".tmp"
with open(tmp, "w") as f:
    f.write("\n".join(kept + new) + "\n")
os.chmod(tmp, 0o600)
os.replace(tmp, path)
print("Wrote", len(new), "R2 settings to", path)
' "$ENV_FILE"
unset SECRET

echo "Checking the token against ${BUCKET}..."
cd "$ROOT/backend"
"$PYTHON" -c '
import sys
from pathlib import Path
try:
    from dotenv import load_dotenv
    import httpx  # noqa: F401  (storage needs it)
except ImportError as e:
    sys.exit(f"Saved, but not checked: {e.name} is not installed for this python. "
             "Re-run with PYTHON=<a python that has requirements.txt installed>.")
load_dotenv(Path("..") / ".env", override=True)
import storage
if not storage.enabled():
    sys.exit("R2 settings did not load from .env")
# Any key will do: 200 or 404 both mean the bucket accepted the signature.
resp = storage._http().head(storage._object_url("HEAD", "DOJ Disclosures/.credentials-check"))
if resp.status_code in (200, 404):
    print("OK: token reads the bucket")
elif resp.status_code in (401, 403):
    sys.exit(f"Refused ({resp.status_code}): the key ID or secret is wrong, or the token lacks this bucket")
else:
    sys.exit(f"Unexpected answer from R2: {resp.status_code}")
'
