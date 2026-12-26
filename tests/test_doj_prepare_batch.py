"""ops/doj-prepare-batch.py: upload never overwrites R2, clean only deletes verified files.
Run: python -m unittest discover -s tests"""

import importlib.util
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("doj_prepare_batch", ROOT / "ops" / "doj-prepare-batch.py")
pb = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pb)

R2_ENV = {"R2_ACCOUNT_ID": "a", "R2_ACCESS_KEY_ID": "k", "R2_SECRET_ACCESS_KEY": "s"}


def fake_storage(remote: dict, fail=()):
    """A stand-in for backend/storage.py backed by a dict of key -> size."""
    m = types.ModuleType("storage")
    m.base = None
    m.configure = lambda base: setattr(m, "base", Path(base))
    m.remote_size = lambda key: remote.get(key)
    m.forget = lambda key: None

    def upload(path, media_type="application/octet-stream"):
        key = Path(path).relative_to(m.base).as_posix()
        if key in fail:
            return False
        remote[key] = Path(path).stat().st_size
        return True

    m.upload = upload
    return m


def fake_put(storage, path, rel, media_type, attempts=5):
    ok = storage.upload(path, media_type)
    return ok, "" if ok else "HTTP 500: test failure"


class UploadAndClean(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.batch = Path(self.tmp.name) / "b001"
        folder = self.batch / "DOJ Disclosures" / "Data Set 9"
        folder.mkdir(parents=True)
        for name, body in [("EFTA00000001.pdf", b"%PDF new"), ("EFTA00000002.pdf", b"%PDF same"),
                           ("EFTA00000003.pdf", b"%PDF differs"), ("EFTA00000004.pdf", b"%PDF fails")]:
            (folder / name).write_bytes(body)
        self.key = lambda n: f"DOJ Disclosures/Data Set 9/{n}"

    def tearDown(self):
        self.tmp.cleanup()

    def _upload(self, remote, fail=()):
        with mock.patch.dict(sys.modules, {"storage": fake_storage(remote, fail)}), \
                mock.patch.dict(os.environ, R2_ENV), mock.patch.object(pb, "_load_r2_env", lambda: None), mock.patch.object(pb, "_put", fake_put):
            return pb.step_upload(self.batch, workers=2)

    def test_upload_skips_present_and_never_overwrites(self):
        remote = {self.key("EFTA00000002.pdf"): len(b"%PDF same"),
                  self.key("EFTA00000003.pdf"): 999}
        counts = self._upload(remote, fail={self.key("EFTA00000004.pdf")})
        self.assertEqual((counts["uploaded"], counts["present"], counts["conflict"], counts["failed"]),
                         (1, 1, 1, 1))
        self.assertEqual(remote[self.key("EFTA00000003.pdf")], 999)  # left alone

    def test_clean_deletes_only_verified_files(self):
        self._upload({self.key("EFTA00000003.pdf"): 999}, fail={self.key("EFTA00000004.pdf")})
        res = pb.step_clean(self.batch)
        self.assertEqual(res["removed"], 2)  # 0001 uploaded, 0002 uploaded
        left = sorted(p.name for p in pb.data_files(self.batch))
        self.assertEqual(left, ["EFTA00000003.pdf", "EFTA00000004.pdf"])

    def test_rerun_upload_retries_only_what_is_not_done(self):
        remote = {}
        self._upload(remote, fail={self.key("EFTA00000004.pdf")})
        counts = self._upload(remote)
        self.assertEqual(counts["skipped_already"], 3)
        self.assertEqual(counts["uploaded"], 1)

    def test_pack_holds_only_what_ingest_needs(self):
        (self.batch / "extracted_text").mkdir()
        (self.batch / "extracted_text" / "x.json").write_text(json.dumps({"id": "x"}))
        (self.batch / "embedding_ids.json").write_text("[]")
        import tarfile
        res = pb.step_pack(self.batch)
        with tarfile.open(res["archive"]) as tar:
            names = sorted(tar.getnames())
        self.assertEqual(names, ["b001/embedding_ids.json", "b001/extracted_text", "b001/extracted_text/x.json"])


class ReplaceTruncatedCopies(unittest.TestCase):
    """A PDF that reached R2 cut short is replaced by the complete download; any
    other difference stays a conflict."""

    FULL = b"%PDF-1.5\n" + b"x" * 5000 + b"\n%%EOF\n"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.batch = Path(self.tmp.name) / "b002"
        folder = self.batch / "DOJ Disclosures" / "Data Set 9"
        folder.mkdir(parents=True)
        (folder / "EFTA00000010.pdf").write_bytes(self.FULL)   # R2 copy truncated
        (folder / "EFTA00000011.pdf").write_bytes(self.FULL)   # R2 copy complete but different
        (folder / "EFTA00000012.pdf").write_bytes(b"%PDF-1.5\n" + b"y" * 5000)  # ours is cut short
        self.key = lambda n: f"DOJ Disclosures/Data Set 9/{n}"
        self.remote_bodies = {
            self.key("EFTA00000010.pdf"): self.FULL[:1200],
            self.key("EFTA00000011.pdf"): b"%PDF-1.4\nother\n%%EOF\n",
            self.key("EFTA00000012.pdf"): b"%PDF-1.5\nz\n",
        }

    def tearDown(self):
        self.tmp.cleanup()

    def test_only_a_truncated_remote_pdf_is_replaced(self):
        remote = {k: len(v) for k, v in self.remote_bodies.items()}
        tail = lambda storage, key, n=pb.PDF_TAIL: self.remote_bodies[key][-n:]
        with mock.patch.dict(sys.modules, {"storage": fake_storage(remote)}), \
                mock.patch.dict(os.environ, R2_ENV), mock.patch.object(pb, "_load_r2_env", lambda: None), mock.patch.object(pb, "_put", fake_put), \
                mock.patch.object(pb, "_remote_tail", tail):
            counts = pb.step_upload(self.batch, workers=1)
        self.assertEqual((counts["replaced"], counts["conflict"]), (1, 2))
        self.assertEqual(remote[self.key("EFTA00000010.pdf")], len(self.FULL))
        self.assertEqual(remote[self.key("EFTA00000011.pdf")], len(self.remote_bodies[self.key("EFTA00000011.pdf")]))
        self.assertEqual(pb.step_clean(self.batch)["removed"], 1)

    def test_a_failed_replacement_is_retried_not_kept_as_conflict(self):
        remote = {k: len(v) for k, v in self.remote_bodies.items()}
        tail = lambda storage, key, n=pb.PDF_TAIL: self.remote_bodies[key][-n:]
        with mock.patch.dict(sys.modules, {"storage": fake_storage(remote, fail={self.key("EFTA00000010.pdf")})}), \
                mock.patch.dict(os.environ, R2_ENV), mock.patch.object(pb, "_load_r2_env", lambda: None), \
                mock.patch.object(pb, "_put", fake_put), mock.patch.object(pb, "_remote_tail", tail):
            counts = pb.step_upload(self.batch, workers=1)
        self.assertEqual((counts["failed"], counts["replaced"], counts["conflict"]), (1, 0, 2))
        failed = [r for r in pb.read_jsonl(self.batch / "uploaded.jsonl") if r["status"] == "failed"]
        self.assertEqual([r["error"] for r in failed], ["HTTP 500: test failure"])

    def test_unreadable_remote_is_left_alone(self):
        remote = {k: len(v) for k, v in self.remote_bodies.items()}
        with mock.patch.dict(sys.modules, {"storage": fake_storage(remote)}), \
                mock.patch.dict(os.environ, R2_ENV), mock.patch.object(pb, "_load_r2_env", lambda: None), mock.patch.object(pb, "_put", fake_put), \
                mock.patch.object(pb, "_remote_tail", lambda *a, **k: None):
            counts = pb.step_upload(self.batch, workers=1)
        self.assertEqual((counts["replaced"], counts["conflict"]), (0, 3))


def _have(*mods):
    try:
        for m in mods:
            importlib.import_module(m)
        return True
    except ImportError:
        return False


@unittest.skipUnless(_have("pdfplumber", "pymupdf", "dateutil", "tqdm"), "PDF stack not installed")
class EmptyPdfIsKept(unittest.TestCase):
    """A PDF with no extractable text becomes a document with empty text and its real
    page count, and ingests as a database row without a vector."""

    def setUp(self):
        import pymupdf

        self.tmp = tempfile.TemporaryDirectory()
        self.batch = Path(self.tmp.name) / "b-empty"
        folder = self.batch / "DOJ Disclosures" / "Data Set 9"
        folder.mkdir(parents=True)
        doc = pymupdf.open()
        doc.new_page()
        doc.new_page()
        doc.save(folder / "EFTA00050000.pdf")

    def tearDown(self):
        self.tmp.cleanup()

    def _extract(self, keep):
        return pb.step_extract(self.batch, workers=1, keep_empty=keep, timeout=60)

    def test_kept_by_default_and_ingested_without_a_vector(self):
        counts = self._extract(keep=True)
        self.assertEqual((counts["empty"], counts["empty_kept"], counts["extracted"]), (1, 1, 1))
        [jf] = (self.batch / "extracted_text").glob("*.json")
        doc = json.loads(jf.read_text())
        self.assertEqual((doc["full_text"], doc["page_count"], doc["subcategory"]), ("", 2, "Data Set 9"))
        self.assertEqual(doc["path"], "DOJ Disclosures/Data Set 9/EFTA00050000.pdf")
        self.assertNotIn("full_path", doc)

        sys.path.insert(0, str(ROOT / "backend"))
        from database import Database, VectorStore, ingest_batch

        base = Path(self.tmp.name) / "site"
        (base / "vector_store").mkdir(parents=True)
        db = Database(str(base / "epstein.db"))
        s = ingest_batch(str(self.batch), str(base), db=db, vector_store=VectorStore(str(base / "vector_store")),
                         file_exists=lambda p: (self.batch / p).is_file())
        self.assertEqual((s["inserted"], s["vectors_added"]), (1, 0))
        self.assertEqual(db.get_document_full_text(doc["id"]), "")

    def test_skip_empty_leaves_it_out(self):
        counts = self._extract(keep=False)
        self.assertEqual((counts["empty"], counts["empty_kept"], counts["extracted"]), (1, 0, 0))
        self.assertFalse(list((self.batch / "extracted_text").glob("*.json")))
        self.assertEqual(len(pb.read_jsonl(self.batch / "empty.jsonl")), 1)


if __name__ == "__main__":
    unittest.main()
