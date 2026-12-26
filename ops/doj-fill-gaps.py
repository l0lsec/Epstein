#!/usr/bin/env python3
"""Fill gaps in the archive's EFTA numbering by fetching the missing files from DOJ.

EFTA numbers are page stamps: a file starting at N with P pages is followed by the
file starting at N + P. For each gap (from the reconciliation CSV) this requests the
file that should start it. Found: save it, read its page count, continue right after
it until the gap closes. Not found under any known extension: DOJ withdrew or never
published that number, so step forward one and probe again, up to --max-probes per
gap; whatever is left is logged as unresolved.

Every step is appended to a ledger (JSON lines), so a run can stop at any time and
the next run resumes where it left off. Files land as
    <out>/DOJ Disclosures/Data Set N/EFTA########.ext
which is the path layout the archive uses, ready for extraction (plan Phase 2).

DOJ puts an "Are you 18 or older?" check in front of every file; answering Yes sets
the cookie justiceGovAgeVerified=true. This tool sends that cookie only when run
with --accept-doj-age-check. It does not try to get past anything else: on repeated
403/429 answers, or a response that is not the file, it stops.

Page counts need PyMuPDF (`pip install pymupdf`).

Examples:
    ops/doj-fill-gaps.py --gaps reconciliation/doj-gaps-2026-11-21.csv \\
        --out ~/doj-batches/b001 --datasets 1,8 --accept-doj-age-check
    ops/doj-fill-gaps.py ... --datasets 9 --max-files 5000 --max-gb 10
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import random
import shutil
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

DOJ_BASE = "https://www.justice.gov/epstein/files"
AGE_COOKIE = "justiceGovAgeVerified=true"
USER_AGENT = "Mozilla/5.0 (archive gap fill; one request per second)"
# Extensions the archive already holds for EFTA files, most common first.
EXTENSIONS = (".pdf", ".mp4", ".mov", ".m4a", ".wav", ".avi", ".mp3")
MEDIA_PREFIXES = ("video/", "audio/")


class StopRun(Exception):
    """Something a human should look at: the run stops, the ledger keeps progress."""


# --------------------------------------------------------------------------- gaps

def load_gaps(csv_path: Path, datasets=None):
    gaps = []
    with open(csv_path, newline="") as f:
        for row in csv.DictReader(f):
            ds = int(row["data_set"])
            if datasets and ds not in datasets:
                continue
            gaps.append((ds, int(row["first_missing_efta"]), int(row["last_missing_efta"])))
    return gaps


def gap_key(ds: int, start: int) -> str:
    return f"{ds}:{start}"


# ------------------------------------------------------------------------- ledger

class Ledger:
    """Append-only JSON-lines log. Replaying it gives each gap's resume point."""

    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.Lock()
        self.cursor = {}   # gap key -> next EFTA number to try
        self.done = set()  # gap keys finished
        self.files = 0
        self.bytes = 0
        if path.exists():
            with open(path) as f:
                for line in f:
                    if line.strip():
                        self._apply(json.loads(line))
        self._fh = open(path, "a")

    def _apply(self, ev):
        key = ev.get("gap")
        if ev["type"] == "file":
            self.cursor[key] = ev["efta"] + max(1, ev["pages"])
            self.files += 1
            self.bytes += ev["bytes"]
        elif ev["type"] in ("miss", "empty", "broken"):
            self.cursor[key] = ev["efta"] + 1
        elif ev["type"] in ("gap_done", "unresolved"):
            self.done.add(key)

    def write(self, ev):
        ev = {**ev, "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        with self.lock:
            self._apply(ev)
            self._fh.write(json.dumps(ev) + "\n")
            self._fh.flush()

    def close(self):
        self._fh.close()


# --------------------------------------------------------------------------- HTTP

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None  # a redirect here means the age check bounced us; report it


class Fetcher:
    """Polite GETs: one request per `delay` seconds across all threads, back-off on
    403/429, and a stop after too many of them in a row."""

    def __init__(self, base_url: str, delay: float, accept_age_check: bool,
                 max_refusals: int = 6, timeout: int = 120):
        self.base_url = base_url.rstrip("/")
        self.delay = delay
        self.cookie = AGE_COOKIE if accept_age_check else ""
        self.max_refusals = max_refusals
        self.timeout = timeout
        self._next_slot = 0.0
        self._slot_lock = threading.Lock()
        self._refusals = 0
        self._opener = urllib.request.build_opener(_NoRedirect)
        self.requests = 0

    def url_for(self, ds: int, name: str) -> str:
        return f"{self.base_url}/{urllib.parse.quote(f'DataSet {ds}')}/{name}"

    def _wait_turn(self):
        with self._slot_lock:
            now = time.monotonic()
            slot = max(now, self._next_slot)
            self._next_slot = slot + self.delay
        time.sleep(max(0.0, slot - now))

    def get(self, url: str, dest_tmp: Path):
        """Returns (status, content_type, bytes_written, etag). Writes the body to
        dest_tmp only for a 200 response."""
        backoff = 30
        while True:
            self._wait_turn()
            self.requests += 1
            headers = {"User-Agent": USER_AGENT}
            if self.cookie:
                headers["Cookie"] = self.cookie
            req = urllib.request.Request(url, headers=headers)
            try:
                with self._opener.open(req, timeout=self.timeout) as r:
                    ctype = (r.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                    with open(dest_tmp, "wb") as out:
                        shutil.copyfileobj(r, out, 1 << 20)
                    self._refusals = 0
                    etag = (r.headers.get("ETag") or "").strip('"').lower()
                    return 200, ctype, dest_tmp.stat().st_size, etag
            except urllib.error.HTTPError as e:
                if e.code in (301, 302, 303, 307, 308):
                    loc = e.headers.get("Location", "")
                    if "age-verify" in loc:
                        raise StopRun("DOJ redirected to the age check: run with "
                                      "--accept-doj-age-check, or the cookie stopped working")
                    raise StopRun(f"unexpected redirect to {loc} for {url}")
                if e.code == 404:
                    self._refusals = 0
                    return 404, "", 0, ""
                if e.code in (403, 429):
                    self._refusals += 1
                    if self._refusals >= self.max_refusals:
                        raise StopRun(f"DOJ refused {self._refusals} requests in a row "
                                      f"(HTTP {e.code}); stopping rather than pushing on")
                    print(f"  HTTP {e.code} on {url}; waiting {backoff}s", flush=True)
                    time.sleep(backoff)
                    backoff = min(backoff * 2, 900)
                    continue
                if 500 <= e.code < 600:
                    print(f"  HTTP {e.code} on {url}; retrying in {backoff}s", flush=True)
                    time.sleep(backoff)
                    backoff = min(backoff * 2, 900)
                    continue
                raise StopRun(f"HTTP {e.code} for {url}")
            except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                print(f"  network error on {url}: {e}; retrying in {backoff}s", flush=True)
                time.sleep(backoff)
                backoff = min(backoff * 2, 900)


# -------------------------------------------------------------------- page counts

def _pymupdf():
    try:
        import pymupdf
    except ImportError:  # PyMuPDF before 1.24.3 only offers the old name
        import fitz as pymupdf
    return pymupdf


def pdf_page_count(path: Path) -> int:
    with _pymupdf().open(path) as doc:
        return doc.page_count


def looks_like(ext: str, ctype: str, head: bytes) -> bool:
    if ext == ".pdf":
        return head.startswith(b"%PDF")
    return ctype.startswith(MEDIA_PREFIXES) or ctype == "application/octet-stream"


# ------------------------------------------------------------------------ the run

BAD_AT_DOJ = object()  # _try_number's marker: DOJ stores this number as an empty/broken file


def _is_stored_object(path: Path, etag: str) -> bool:
    """True when the body is exactly the object S3 stores (single-part ETag = MD5)."""
    if not etag or "-" in etag:
        return False
    return hashlib.md5(path.read_bytes()).hexdigest() == etag


class GapFiller:
    def __init__(self, fetcher: Fetcher, ledger: Ledger, out: Path, *, max_probes: int,
                 max_files: int, max_bytes: int, min_free_bytes: int,
                 page_counter=pdf_page_count, extensions=EXTENSIONS):
        self.f = fetcher
        self.ledger = ledger
        self.out = out
        self.max_probes = max_probes
        self.max_files = max_files
        self.max_bytes = max_bytes
        self.min_free_bytes = min_free_bytes
        self.page_counter = page_counter
        self.extensions = extensions
        self.stop = threading.Event()
        self.stop_reason = ""
        self.started_files = ledger.files
        self.started_bytes = ledger.bytes

    def _check_limits(self):
        if self.max_files and self.ledger.files - self.started_files >= self.max_files:
            return f"reached --max-files {self.max_files}"
        if self.max_bytes and self.ledger.bytes - self.started_bytes >= self.max_bytes:
            return "reached --max-gb"
        if shutil.disk_usage(self.out).free < self.min_free_bytes:
            return "free disk space below --min-free-gb"
        return ""

    def _halt(self, reason: str):
        if not self.stop.is_set():
            self.stop_reason = reason
            self.stop.set()

    def _try_number(self, ds: int, n: int):
        """Fetch the file starting at EFTA n. Returns (name, path, bytes, pages, sha) or None."""
        folder = self.out / "DOJ Disclosures" / f"Data Set {ds}"
        folder.mkdir(parents=True, exist_ok=True)
        for ext in self.extensions:
            name = f"EFTA{n:08d}{ext}"
            dest = folder / name
            tmp = folder / (name + ".part")
            status, ctype, size, etag = self.f.get(self.f.url_for(ds, name), tmp)
            if status == 404:
                continue
            with open(tmp, "rb") as fh:
                head = fh.read(8)
            ok = bool(size) and looks_like(ext, ctype, head)
            pages = 1
            if ok and ext == ".pdf":
                try:
                    pages = self.page_counter(tmp)
                except Exception:
                    ok = False
            if not ok:
                # DOJ stores some numbers as empty or broken files (EFTA00326497 is 0 bytes,
                # EFTA00774768 is 43 bytes of noise). When the body's MD5 equals the S3
                # ETag, this is DOJ's own stored object, not an error page or throttling:
                # log it, keep a copy of the bytes as evidence, and go on. Anything else
                # stops the run.
                if _is_stored_object(tmp, etag):
                    if size:
                        bad = self.out / "doj-broken" / f"Data Set {ds}"
                        bad.mkdir(parents=True, exist_ok=True)
                        os.replace(tmp, bad / name)
                    else:
                        tmp.unlink(missing_ok=True)
                    return BAD_AT_DOJ, ("empty" if not size else "broken"), name, size
                tmp.unlink(missing_ok=True)
                raise StopRun(f"{name}: got {ctype or 'no content type'} ({size} bytes), "
                              "not the file; check it by hand")
            sha = hashlib.sha256(tmp.read_bytes()).hexdigest()
            os.replace(tmp, dest)
            return name, dest, size, pages, sha
        return None

    def fill(self, ds: int, start: int, end: int):
        key = gap_key(ds, start)
        if key in self.ledger.done:
            return
        n = self.ledger.cursor.get(key, start)
        probes = 0
        while n <= end:
            if self.stop.is_set():
                return
            reason = self._check_limits()
            if reason:
                self._halt(reason)
                return
            hit = self._try_number(ds, n)
            if hit and hit[0] is BAD_AT_DOJ:
                _, kind, bad_name, size = hit
                self.ledger.write({"type": kind, "gap": key, "ds": ds, "efta": n,
                                   "name": bad_name, "bytes": size})
                n += 1
                probes = 0
                continue
            if hit:
                name, _dest, size, pages, sha = hit
                self.ledger.write({"type": "file", "gap": key, "ds": ds, "efta": n,
                                   "name": name, "bytes": size, "pages": pages, "sha256": sha})
                if n + pages - 1 > end:
                    print(f"  note: {name} has {pages} pages and runs past the gap end "
                          f"{end}; the archive's page count for the next file may be off",
                          flush=True)
                n += max(1, pages)
                probes = 0
                continue
            self.ledger.write({"type": "miss", "gap": key, "ds": ds, "efta": n})
            n += 1
            probes += 1
            if probes >= self.max_probes and n <= end:
                self.ledger.write({"type": "unresolved", "gap": key, "ds": ds,
                                   "start": n, "end": end})
                return
        self.ledger.write({"type": "gap_done", "gap": key, "ds": ds, "start": start, "end": end})

    def run(self, gaps, workers: int):
        def work(g):
            if self.stop.is_set():
                return
            try:
                self.fill(*g)
            except StopRun as e:
                self._halt(str(e))
            except Exception as e:  # keep the ledger usable; report the first failure
                self._halt(f"{type(e).__name__}: {e}")

        with ThreadPoolExecutor(max_workers=workers) as ex:
            list(ex.map(work, gaps))


def summarize(ledger_path: Path) -> dict:
    by_ds = defaultdict(lambda: {"files": 0, "bytes": 0, "pages": 0, "misses": 0,
                                 "empty_at_doj": 0, "broken_at_doj": 0, "gaps_done": 0,
                                 "unresolved": 0})
    with open(ledger_path) as f:
        for line in f:
            ev = json.loads(line)
            s = by_ds[ev["ds"]]
            if ev["type"] == "file":
                s["files"] += 1
                s["bytes"] += ev["bytes"]
                s["pages"] += ev["pages"]
            elif ev["type"] == "miss":
                s["misses"] += 1
            elif ev["type"] == "empty":
                s["empty_at_doj"] += 1
            elif ev["type"] == "broken":
                s["broken_at_doj"] += 1
            elif ev["type"] == "gap_done":
                s["gaps_done"] += 1
            elif ev["type"] == "unresolved":
                s["unresolved"] += 1
    return dict(sorted(by_ds.items()))


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--gaps", required=True, type=Path, help="reconciliation CSV of gaps")
    p.add_argument("--out", required=True, type=Path, help="batch folder to download into")
    p.add_argument("--ledger", type=Path, help="default: <out>/ledger.jsonl")
    p.add_argument("--datasets", help="comma-separated data set numbers, e.g. 1,8")
    p.add_argument("--limit-gaps", type=int, default=0, help="only the first N open gaps")
    p.add_argument("--sample", type=int, default=0,
                   help="a random N of the open gaps per data set (for calibration)")
    p.add_argument("--seed", type=int, default=1, help="random seed for --sample")
    p.add_argument("--max-files", type=int, default=0, help="stop after N new files")
    p.add_argument("--max-gb", type=float, default=0, help="stop after this much new data")
    p.add_argument("--min-free-gb", type=float, default=5, help="stop when the disk gets this full")
    p.add_argument("--max-probes", type=int, default=25, help="misses in a row before a gap is left unresolved")
    p.add_argument("--workers", type=int, default=2, help="gaps worked at once")
    p.add_argument("--delay", type=float, default=1.0, help="seconds between requests (all workers)")
    p.add_argument("--base-url", default=DOJ_BASE, help=argparse.SUPPRESS)
    p.add_argument("--accept-doj-age-check", action="store_true",
                   help="answer Yes to DOJ's 18+ check (sends justiceGovAgeVerified=true)")
    p.add_argument("--summary", action="store_true", help="print the ledger summary and exit")
    a = p.parse_args(argv)

    a.out.mkdir(parents=True, exist_ok=True)
    ledger_path = a.ledger or a.out / "ledger.jsonl"
    if a.summary:
        print(json.dumps(summarize(ledger_path), indent=1))
        return 0
    try:
        _pymupdf()
    except ImportError:
        print("PyMuPDF is needed for page counts: pip install pymupdf", file=sys.stderr)
        return 2

    datasets = {int(x) for x in a.datasets.split(",")} if a.datasets else None
    ledger = Ledger(ledger_path)
    gaps = [g for g in load_gaps(a.gaps, datasets) if gap_key(g[0], g[1]) not in ledger.done]
    if a.sample:
        rng = random.Random(a.seed)
        by_ds = defaultdict(list)
        for g in gaps:
            by_ds[g[0]].append(g)
        gaps = [g for ds in sorted(by_ds)
                for g in sorted(rng.sample(by_ds[ds], min(a.sample, len(by_ds[ds]))))]
    if a.limit_gaps:
        gaps = gaps[:a.limit_gaps]
    print(f"{len(gaps)} open gaps; ledger has {ledger.files} files "
          f"({ledger.bytes / 1e9:.2f} GB) from earlier runs", flush=True)

    fetcher = Fetcher(a.base_url, a.delay, a.accept_doj_age_check)
    filler = GapFiller(fetcher, ledger, a.out, max_probes=a.max_probes, max_files=a.max_files,
                       max_bytes=int(a.max_gb * 1e9), min_free_bytes=int(a.min_free_gb * 1e9))
    t0 = time.time()
    try:
        filler.run(gaps, a.workers)
    except KeyboardInterrupt:
        filler._halt("interrupted")
    finally:
        ledger.close()
    new_files = ledger.files - filler.started_files
    print(f"\n{new_files} new files, {(ledger.bytes - filler.started_bytes) / 1e6:.1f} MB, "
          f"{fetcher.requests} requests in {time.time() - t0:.0f}s", flush=True)
    if filler.stop_reason:
        print(f"Stopped: {filler.stop_reason}", flush=True)
    print(json.dumps(summarize(ledger_path), indent=1))
    hard_stop = filler.stop_reason and not filler.stop_reason.startswith(("reached", "free disk"))
    return 1 if hard_stop else 0


if __name__ == "__main__":
    sys.exit(main())
