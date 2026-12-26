# Plan: close the DOJ gaps in Data Sets 9, 10 and 11

Status 2026-12-26: done. Every number in Data Sets 9, 10 and 11 is accounted for.

- 225,533 documents added; the site lists 1,445,641 in all (17 of them a separate FBI Vault series).
- Numbering check over the site's own listing, EFTA00039025 to EFTA02730260: Data Set 11 has no
  breaks. Data Sets 9 and 10 have breaks only at the numbers below.
- 53 files DOJ cannot serve are in `missing_documents` (`ops/doj-load-missing.sh`): 48 stored
  empty, 1 broken, 4 damaged with no readable page. None are withdrawn.
- 16 more numbers already had records and needed nothing.
- 4 PDFs that DOJ stores cut short were indexed with the 29 pages that can be read.
- No audio or video came with the gap files, so there was nothing to transcribe.

Status 2026-11-21 (kept for history): Phase 0 code is done on branch `doj-gap-ingest` (not committed or deployed). It also fixes a vector-store bug found along the way: adding documents to a lazily loaded store saved only the new vectors over the whole store. Nothing has been downloaded and nothing on the site has changed.

## Where we start

- Data Sets 1 to 8 and 12 match DOJ (one single-page gap each in DS1 at EFTA00000229 and DS8 at EFTA00013397).
- DS9, DS10 and DS11 have 113,701 breaks in the EFTA numbering, listed in `doj-gaps-2026-11-21.csv`.
- Missing files: at least 113,701 (each break holds one or more files), at most about 228,000 (DOJ's page slots minus what we hold). Up to about 598,000 Bates pages.
- DOJ's listing pages past page 1 refuse scripts (403, Akamai bot protection), so we will not use the listing. Every file URL sits behind an "Are you 18 or older?" check that sets a cookie.

## How the gaps get filled without DOJ's listing

EFTA numbers are page stamps: a file starting at N with P pages is followed by a file starting at N + P. For each break:

1. Request the file that should start it (`EFTA{start}.pdf`; if that is not there, the media types the archive already holds: .mp4, .mov, .m4a, .wav, .avi, .mp3).
2. Found: read its page count; if the break is not closed yet, the next file starts right after it. Repeat.
3. Not found: DOJ withdrew or never published that number. Step forward one number and probe again, at most 25 probes per break; anything left goes on an "unresolved" list for review. Confirmed misses go into the existing `missing_documents` table, which the admin panel already shows.

## Phase 0: code fixes before any ingest (in this repo)

1. **Guard `cleanup_stale_documents()` in `run.py`.** It deletes every database row whose file is not on local disk. Since the move to R2 the production VM holds no document folders, so `run.py extract` there would wipe almost the whole archive. Make it skip when R2 is configured, and refuse to delete more than a small share of rows in one run.
2. **Add `run.py ingest-batch <dir>`.** It indexes a prepared batch (extracted JSON plus precomputed embeddings): skips paths already in the database, inserts in small transactions, appends to the vector store and saves the pickle once per batch. Today `add_batch` rewrites the whole ~2 GB pickle every 256 documents, which would mean hundreds of full rewrites. It never runs the stale cleanup.
3. **Fix duplicate rows in the CSV export.** `get_documents_for_export` joins `doj_manifest` on filename only, so files listed under two data sets come out twice. Join on data set as well.
4. Tests for all three, then deploy as usual.

## Phase 1: gap-filling downloader (runs on the Mac)

`ops/doj-fill-gaps.py`, resumable from a ledger file:

- Uses the cookie the age check sets after you approve it; no other way around DOJ's protections. If DOJ answers file requests with 403 the way it does for listing pages, the tool stops and we rethink.
- Polite: 2 requests at a time, about one per second, long back-off on 403 or 429.
- Saves files as `DOJ Disclosures/Data Set N/EFTA########.ext` in a batch folder, so paths match existing rows.
- **First run: the DS1 and DS8 files only**, as a test of the age check, download and page-count logic.

## Phase 2: process each batch on the Mac

The Mac has 33 GB free (97% full), so work goes in batches of about 5,000 files or 10 GB, whichever comes first:

1. Download the batch.
2. Extract text with the existing extractor (Tesseract OCR for scans; about 11% of current DS9 to DS11 files are scans).
3. Compute embeddings on the Mac's GPU with the same model (`all-MiniLM-L6-v2`, first 8,000 characters), so the 2-vCPU VM does not have to.
4. Upload the files to R2 under the same paths and check sizes. This needs an R2 API token on the Mac that can write to `epsteinfta-docs`; you create it and put it in the local `.env`.
5. Delete the local copies once R2 has them; keep the small extracted JSON.

Built: `ops/doj-prepare-batch.py {all,extract,embed,upload,clean,pack,status} <batch>`. On the
97-file calibration batch: 97 extracted, 0 failed, 0 empty, 94 embedded (on the Mac GPU), 35 s
in all; a dry-run `ingest_batch` into a scratch database inserted 97 rows with the right data
sets and paths, full-text search found them, and a rerun changed nothing. Upload, clean and
pack are tested against a fake R2 only.

Extractor fix made along the way: `page_count` now counts every page of a PDF. It used to count
only pages that yielded text, which understates files with blank or unreadable pages.

Decided 2026-11-21: PDFs with no extractable text are kept (empty text, real page count, no
vector; the viewer shows "No text content available."). `--skip-empty` restores the old behaviour.

Second extractor fix: a scanned page whose text layer holds only a production stamp
(EFTA00000229, EFTA_R1_..., DOJ-OGR-...) now gets OCR like a page with no text layer, and keeps
the stamp. In the samples, 3 of 99 files were such pages; OCR found no further text on them
(likely photos), but scans of typed pages will now become searchable.

## Phase 3: ingest on production

Built (2026-11-22): `ops/doj-ship-batch.sh BATCH...`, run from the Mac. For each batch it
checks `uploaded.jsonl` shows every file in R2, checks the VM (deployed code has
`ingest-batch`, free disk at least twice the vector store plus 5 GB, at least 6 GB of
memory available, no other ingest running), copies `<batch>.tar.gz` to the VM and runs
`run.py ingest-batch` there through `ops/doj-ingest-remote.sh`. The ingest runs under
`systemd-run` as the service's user with the service's `.env`, so it sees the same R2
settings as the site. After all batches it restarts the service once, waits for the site,
compares `/api/stats` before and after, and checks one document per batch is listed.
`--dry-run` stops after the checks; `--no-restart` leaves the restart for later. Shipping
a batch twice adds nothing. Each run is logged in `<batch>/shipped.jsonl`.

Each restart gives about 15 seconds of 502s and a slow first search while the model
loads, so ship several batches per run rather than one at a time.

Prod at the first dry run: 53 GB disk free, 9.6 GB memory available, vector store 2.1 GB.

## Running it

`caffeinate -is ops/doj-backfill.sh` loops until no gaps are left: download about 2.5 GB into
`~/doj-batches/full/bNNN` at about 1.5 requests per second, while the previous batch is
prepared, uploaded, deleted locally and shipped in the background (one at a time). One
ledger (`~/doj-batches/full/ledger.jsonl`, seeded with the calibration runs) carries the
whole run, so a restart resumes, and a batch interrupted part-way is finished first.
`touch ~/doj-batches/full/STOP` ends it after the current batch. The log is
`~/doj-batches/full/backfill.log`. Started 2026-11-23.

Found on the first test batch: some PDFs reached R2 truncated (copied from the old VM's
disk, where an earlier download had stopped part-way; the site never listed them). The
upload now replaces a remote PDF only when it lacks its `%%EOF` end marker and our copy is
a complete, larger PDF (status `replaced`); every other difference stays a conflict.

## Phase 4: verify and close out

- Re-run the site export and the numbering check: every break should be closed or on the withdrawn/unresolved lists.
- Load withdrawn numbers into `missing_documents`.
- Add the gap check as a repeatable script in `ops/`, so new DOJ re-issues can be caught later.

## Calibration (2026-11-21)

Two-file test (DS1, DS8) and a seeded random sample of 20 gaps each in DS9, DS10 and DS11,
at one request per second with the age-check cookie:

| | DS9 | DS10 | DS11 |
|---|---|---|---|
| Gaps closed / sampled | 20 / 20 | 20 / 20 | 20 / 20 |
| Files fetched | 33 | 35 | 29 |
| Pages fetched = gap pages | 383 | 42 | 47 |
| Withdrawn numbers (misses) | 0 | 0 | 0 |
| Median file size | 54 KB | 57 KB | 50 KB |
| Data per page | about 46 KB | about 48 KB | about 62 KB |
| Low-text scans (need OCR) | 2 | 1 | 0 |

97 requests, 97 files, 96 seconds, no 403s. Every gap so far is a real missing file, and the
page-number chain closed each one exactly. Downloads land in `~/doj-batches/<batch>/`.

Projection from files per gap: about 64k (DS9) + 82k (DS10) + 41k (DS11), so roughly 185,000
files, about 30 GB, about 51 hours at one request per second. DS10's projection sits at its
upper bound (about 80k), which means DS10 has almost no withdrawn slots.

## Rough numbers

| Item | Estimate |
|---|---|
| Files to fetch | about 185k measured (bounds 114k to 228k) |
| Download time at 1 request/s | about 51 hours, run in sessions |
| Extraction and embeddings on the M1 Max | under a day in total |
| Extra R2 storage | about 30 GB measured, under $1 a month |
| VM | database grows 10 to 20%, vector store RAM about +0.2 to 0.4 GB (the app uses about 5 of 16 GB) |

## Decisions needed from you

1. OK to accept DOJ's 18+ check and download, starting with the two-file test.
2. An R2 write token on the Mac (you create it and enter it; I never see or type it).
3. Disk: free up space on the Mac, or point the batch folder at an external drive.
4. Ingest windows on production (each ends with a reload: the admin reindex, or a restart with its 1.5 to 2 minutes of 502s).
