#!/usr/bin/env python3
"""Turn a batch downloaded by ops/doj-fill-gaps.py into something production can ingest.
Also takes PDFs placed by hand in <batch>/FBI Vault/.

Runs on the Mac, in steps that can each be re-run safely:

    extract  text from every PDF in the batch (Tesseract OCR for scans), one
             <batch>/extracted_text/<id>.json per document, same format and ids as
             the server's extractor (id = md5 of "<relative path>_<size>")
    embed    vectors for documents with text, same model and truncation as the site
             (all-MiniLM-L6-v2, first 8,000 characters): <batch>/embeddings.npy
             and <batch>/embedding_ids.json
    upload   the files to R2 under their archive paths, size-checked; never replaces
             an object that is already there with different content
    clean    delete local copies that R2 verifiably holds (the JSON stays)
    pack     <batch>.tar.gz of what `run.py ingest-batch` needs on the VM
    status   counts for each step

`all` runs extract and embed (add --upload to also upload, then clean and pack).

Files whose PDF yields no text at all (even after OCR) are kept as documents with
empty text: viewable, findable by filename, no vector. The site's extractor used to
drop them, which is likely how some of the gaps arose. --skip-empty restores the old
behaviour. Either way they are listed in <batch>/empty.jsonl. Audio and video are listed in media_pending.jsonl
for a separate transcription pass.

Upload needs R2_ACCOUNT_ID, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY (and R2_BUCKET if
not epsteinfta-docs) in the environment or the repo's .env, with write access.
"""
from __future__ import annotations

import argparse
import json
import multiprocessing
import os
import sys
import tarfile
import threading
import time
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from concurrent.futures import TimeoutError as FuturesTimeout
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parent.parent
BACKEND = ROOT / "backend"
MODEL_NAME = "all-MiniLM-L6-v2"  # must match VectorStore in backend/database.py
EMBED_CHARS = 8000               # VectorStore truncates the same way
MEDIA_EXT = {".mp4", ".mov", ".m4a", ".wav", ".avi", ".mp3", ".mkv", ".webm", ".m4v", ".wmv"}
MEDIA_TYPES = {".pdf": "application/pdf", ".mp4": "video/mp4", ".mov": "video/quicktime",
               ".m4a": "audio/mp4", ".wav": "audio/wav", ".avi": "video/x-msvideo",
               ".mp3": "audio/mpeg"}


# ---------------------------------------------------------------------- helpers

# Upload outcomes that leave the right file in R2.
DONE_STATUSES = ("uploaded", "present", "replaced")


def _real(p: Path) -> bool:
    """Not an AppleDouble sidecar: exFAT and other non-Mac disks get a `._NAME` file
    beside each file that has extended attributes."""
    return not p.name.startswith("._")


def json_docs(batch: Path):
    return sorted(p for p in (batch / "extracted_text").glob("*.json") if _real(p))


def data_files(batch: Path):
    """Every document file in the batch: DOJ files under "DOJ Disclosures/", then PDFs
    placed directly in "FBI Vault/" (downloaded by hand: the Vault refuses scripts)."""
    files = []
    root = batch / "DOJ Disclosures"
    if root.is_dir():
        files += sorted(p for p in root.rglob("EFTA*") if p.is_file() and not p.name.endswith(".part"))
    vault = batch / "FBI Vault"
    if vault.is_dir():
        files += sorted(p for p in vault.iterdir()
                        if p.is_file() and p.suffix.lower() == ".pdf" and not p.name.startswith("."))
    return files


def read_jsonl(path: Path):
    if not path.exists():
        return []
    with open(path) as f:
        return [json.loads(l) for l in f if l.strip()]


class JsonlLog:
    def __init__(self, path: Path):
        self.lock = threading.Lock()
        self.fh = open(path, "a")

    def write(self, rec):
        with self.lock:
            self.fh.write(json.dumps(rec) + "\n")
            self.fh.flush()

    def close(self):
        self.fh.close()


# ---------------------------------------------------------------------- steps

def step_extract(batch: Path, workers: int, keep_empty: bool, timeout: int) -> dict:
    out_dir = batch / "extracted_text"
    out_dir.mkdir(exist_ok=True)
    state_path = batch / "extract_state.jsonl"
    seen = {r["path"] for r in read_jsonl(state_path)}
    state = JsonlLog(state_path)
    empty = JsonlLog(batch / "empty.jsonl")
    media = JsonlLog(batch / "media_pending.jsonl")
    counts = {"extracted": 0, "empty": 0, "empty_kept": 0, "failed": 0, "media": 0,
              "skipped_already": 0}

    todo = []
    for p in data_files(batch):
        rel = p.relative_to(batch).as_posix()
        if rel in seen:
            counts["skipped_already"] += 1
        elif p.suffix.lower() in MEDIA_EXT:
            media.write({"path": rel, "bytes": p.stat().st_size})
            state.write({"path": rel, "status": "media"})
            counts["media"] += 1
        elif p.suffix.lower() == ".pdf":
            todo.append(p)
    print(f"extract: {len(todo)} PDFs to do, {counts['skipped_already']} done earlier", flush=True)

    def record(p: Path, result):
        rel = p.relative_to(batch).as_posix()
        if not result or result.get("error"):
            state.write({"path": rel, "status": "failed",
                         "error": (result or {}).get("error", "worker crashed or timed out")})
            counts["failed"] += 1
            return
        result.pop("full_path", None)  # a path on this Mac means nothing on the server
        result["path"] = rel
        if not result.get("has_content"):
            empty.write({"path": rel, "id": result["id"], "page_count": result.get("page_count")})
            counts["empty"] += 1
            if not keep_empty:
                state.write({"path": rel, "status": "empty"})
                return
            counts["empty_kept"] += 1
        with open(out_dir / f"{result['id']}.json", "w") as f:
            json.dump(result, f)
        state.write({"path": rel, "status": "ok", "id": result["id"],
                     "ocr": result.get("extraction_method") == "ocr"})
        counts["extracted"] += 1

    # The backend's own worker function: importable in a spawned process (which gets
    # this sys.path), so a PDF that crashes the parser only takes its worker down.
    if str(BACKEND) not in sys.path:
        sys.path.insert(0, str(BACKEND))
    from extractor import _extract_pdf_subprocess

    ctx = multiprocessing.get_context("spawn")
    chunk = max(1, workers) * 50
    done = 0
    for i in range(0, len(todo), chunk):
        part = todo[i:i + chunk]
        ex = ProcessPoolExecutor(max_workers=workers, mp_context=ctx)
        futs = {ex.submit(_extract_pdf_subprocess, (str(p), str(batch), True)): p for p in part}
        # Deadline for the whole chunk: as if each worker spent `timeout` on every file.
        deadline = timeout * (len(part) // max(1, workers) + 1)
        pending = set(futs)
        try:
            for fut in as_completed(futs, timeout=deadline):
                pending.discard(fut)
                try:
                    res = fut.result()
                except Exception as e:  # the worker crashed on this file
                    res = {"error": f"{type(e).__name__}: {e}"}
                record(futs[fut], res)
                done += 1
        except FuturesTimeout:
            for fut in pending:  # hung on a pathological PDF: give up on these
                record(futs[fut], {"error": f"no result within {deadline}s"})
                done += 1
            for proc in list(getattr(ex, "_processes", {}).values()):
                proc.terminate()
        finally:
            ex.shutdown(wait=False, cancel_futures=True)
        print(f"  {done}/{len(todo)}", flush=True)
    for log in (state, empty, media):
        log.close()
    return counts


def step_embed(batch: Path, batch_size: int) -> dict:
    import numpy as np

    docs = []
    for jf in json_docs(batch):
        with open(jf) as f:
            d = json.load(f)
        text = d.get("full_text") or ""
        if len(text) > 100:  # build_index skips shorter texts too
            docs.append((d["id"], text[:EMBED_CHARS]))
    if not docs:
        return {"embedded": 0}
    import torch
    from sentence_transformers import SentenceTransformer

    device = "mps" if torch.backends.mps.is_available() else "cpu"
    model = SentenceTransformer(MODEL_NAME, device=device)
    vecs = model.encode([t for _, t in docs], batch_size=batch_size, convert_to_numpy=True,
                        show_progress_bar=True)
    vecs = np.asarray(vecs, dtype=np.float32)
    tmp = batch / "embeddings.tmp.npy"
    np.save(tmp, vecs)
    os.replace(tmp, batch / "embeddings.npy")
    with open(batch / "embedding_ids.json", "w") as f:
        json.dump([i for i, _ in docs], f)
    return {"embedded": len(docs), "dim": int(vecs.shape[1]), "device": device}


def _load_r2_env():
    try:
        from dotenv import load_dotenv
        load_dotenv(ROOT / ".env")
    except ImportError:
        pass
    missing = [k for k in ("R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY")
               if not os.getenv(k, "").strip()]
    if missing:
        raise SystemExit("upload needs " + ", ".join(missing) + " (environment or .env)")


PDF_TAIL = 4096


def _remote_tail(storage, key: str, n: int = PDF_TAIL) -> Optional[bytes]:
    """The last n bytes of an R2 object, or None if they could not be read."""
    try:
        resp = storage._http().get(storage._object_url("GET", key), headers={"Range": f"bytes=-{n}"})
    except Exception:
        return None
    return resp.content if resp.status_code in (200, 206) else None


def _pdf_complete(head: bytes, tail: bytes) -> bool:
    return head.startswith(b"%PDF") and b"%%EOF" in tail


def _replaceable(storage, path: Path, rel: str, remote: int) -> bool:
    """True when R2 holds a truncated copy of this PDF and ours is complete.

    Some files reached R2 cut short (copied from the old VM's disk, where an earlier
    download had stopped part-way). The site never listed them, and they serve nobody,
    so the full file from DOJ may take their place. Any other difference is left alone."""
    if path.suffix.lower() != ".pdf" or remote >= path.stat().st_size:
        return False
    with open(path, "rb") as f:
        head = f.read(8)
        f.seek(max(0, path.stat().st_size - PDF_TAIL))
        tail = f.read()
    if not _pdf_complete(head, tail):
        return False
    remote_tail = _remote_tail(storage, rel)
    return remote_tail is not None and b"%%EOF" not in remote_tail


def _put(storage, path: Path, rel: str, media_type: str, attempts: int = 5) -> tuple[bool, str]:
    """Upload one file to R2, streamed in chunks so large PDFs don't hit the client's
    per-send timeout (storage.upload sends the whole file in one write). Retries with a
    growing pause; returns (ok, the last error)."""
    import httpx

    size = path.stat().st_size
    timeout = httpx.Timeout(30.0, write=120.0, read=300.0)
    error = ""
    for attempt in range(attempts):
        try:
            with open(path, "rb") as fh:
                resp = httpx.put(storage._object_url("PUT", rel), content=fh, timeout=timeout,
                                 headers={"content-type": media_type, "content-length": str(size)})
            if resp.status_code == 200:
                return True, ""
            error = f"HTTP {resp.status_code}: {resp.text[:200]}"
        except Exception as e:
            error = f"{type(e).__name__}: {e}"[:300]
        time.sleep(15 * (attempt + 1))
    return False, error


def step_upload(batch: Path, workers: int) -> dict:
    _load_r2_env()
    sys.path.insert(0, str(BACKEND))
    import storage

    storage.configure(batch)
    log_path = batch / "uploaded.jsonl"
    done = {r["path"] for r in read_jsonl(log_path) if r.get("status") in DONE_STATUSES}
    log = JsonlLog(log_path)
    counts = {"uploaded": 0, "present": 0, "replaced": 0, "conflict": 0, "failed": 0,
              "skipped_already": 0}
    lock = threading.Lock()

    def one(p: Path):
        rel = p.relative_to(batch).as_posix()
        size = p.stat().st_size
        remote = storage.remote_size(rel)
        error = ""
        media_type = MEDIA_TYPES.get(p.suffix.lower(), "application/octet-stream")
        if remote == size:
            status = "present"
        elif remote is not None and not _replaceable(storage, p, rel, remote):
            status = "conflict"  # R2 has a different object at this path: leave it
        else:
            put_ok, error = _put(storage, p, rel, media_type)
            if put_ok:
                storage.forget(rel)
                ok = storage.remote_size(rel) == size
                status = ("replaced" if remote is not None else "uploaded") if ok else "failed"
                if not ok:
                    error = "size on R2 differs after upload"
            else:
                status = "failed"  # a later run retries it
        row = {"path": rel, "bytes": size, "status": status, "remote_bytes": remote}
        if status == "failed":
            row["error"] = error
        log.write(row)
        with lock:
            counts[status] += 1

    files = [p for p in data_files(batch) if p.relative_to(batch).as_posix() not in done]
    counts["skipped_already"] = len(done)
    print(f"upload: {len(files)} files to check/upload", flush=True)
    with ThreadPoolExecutor(max_workers=workers) as ex:
        list(ex.map(one, files))
    log.close()
    return counts


def step_clean(batch: Path) -> dict:
    ok = {r["path"]: r["bytes"] for r in read_jsonl(batch / "uploaded.jsonl")
          if r.get("status") in DONE_STATUSES}
    removed = freed = 0
    for p in data_files(batch):
        rel = p.relative_to(batch).as_posix()
        if ok.get(rel) == p.stat().st_size:
            freed += p.stat().st_size
            p.unlink()
            removed += 1
    return {"removed": removed, "freed_mb": round(freed / 1e6, 1)}


def step_pack(batch: Path) -> dict:
    out = batch.with_name(batch.name + ".tar.gz")
    with tarfile.open(out, "w:gz") as tar:
        tar.add(batch / "extracted_text", arcname=f"{batch.name}/extracted_text",
                filter=lambda ti: ti if not Path(ti.name).name.startswith("._") else None)
        for name in ("embeddings.npy", "embedding_ids.json"):
            if (batch / name).exists():
                tar.add(batch / name, arcname=f"{batch.name}/{name}")
    return {"archive": str(out), "mb": round(out.stat().st_size / 1e6, 1)}


def step_status(batch: Path) -> dict:
    from collections import Counter

    st = Counter(r["status"] for r in read_jsonl(batch / "extract_state.jsonl"))
    up = Counter(r["status"] for r in read_jsonl(batch / "uploaded.jsonl"))
    ids = batch / "embedding_ids.json"
    return {
        "files_on_disk": len(data_files(batch)),
        "extract": dict(st),
        "ocr_used": sum(1 for r in read_jsonl(batch / "extract_state.jsonl") if r.get("ocr")),
        "json_docs": len(json_docs(batch))
        if (batch / "extracted_text").exists() else 0,
        "embedded": len(json.loads(ids.read_text())) if ids.exists() else 0,
        "upload": dict(up),
    }


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("step", choices=["all", "extract", "embed", "upload", "clean", "pack", "status"])
    p.add_argument("batch", type=Path, help="batch folder made by ops/doj-fill-gaps.py")
    p.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 4) - 2))
    p.add_argument("--timeout", type=int, default=300, help="seconds per PDF (OCR is slow)")
    p.add_argument("--skip-empty", action="store_true",
                   help="leave out PDFs with no extractable text (default: keep them)")
    p.add_argument("--embed-batch", type=int, default=64)
    p.add_argument("--upload", action="store_true", help="with `all`: also upload, clean, pack")
    a = p.parse_args(argv)
    batch = a.batch.expanduser().resolve()
    if not batch.is_dir():
        raise SystemExit(f"{batch} is not a folder")

    steps = {"all": ["extract", "embed"] + (["upload", "clean", "pack"] if a.upload else [])}
    for step in steps.get(a.step, [a.step]):
        if step == "extract":
            res = step_extract(batch, a.workers, not a.skip_empty, a.timeout)
        elif step == "embed":
            res = step_embed(batch, a.embed_batch)
        elif step == "upload":
            res = step_upload(batch, min(a.workers, 8))
        elif step == "clean":
            res = step_clean(batch)
        elif step == "pack":
            res = step_pack(batch)
        else:
            res = step_status(batch)
        print(f"{step}: {json.dumps(res)}", flush=True)
        if step == "upload" and (res["failed"] or res["conflict"]):
            raise SystemExit("upload had failures or conflicts; not cleaning or packing")
    return 0


if __name__ == "__main__":
    sys.exit(main())
