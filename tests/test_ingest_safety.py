"""Guards for adding documents to a live archive whose files live in R2.

Covers: the stale-row cleanup refusing mass deletes, vector-store writes keeping the
lazily loaded vectors, `ingest_batch`, and export rows not doubling for files DOJ
lists in two data sets. Run: python -m unittest discover -s tests"""

import importlib
import json
import os
import pickle
import sqlite3
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

# The PDF stack isn't needed here; stub it (and tqdm, used by build_index) when absent.
try:
    import extractor  # noqa: F401
except ImportError:
    _stub = types.ModuleType("extractor")
    _stub.extract_email_date = lambda *a, **k: None
    sys.modules["extractor"] = _stub
try:
    import tqdm  # noqa: F401
except ImportError:
    _tqdm = types.ModuleType("tqdm")
    _tqdm.tqdm = lambda it, **_k: it
    sys.modules["tqdm"] = _tqdm

from database import Database, VectorStore, ingest_batch  # noqa: E402

R2_ENV = {"R2_ACCOUNT_ID": "acct", "R2_ACCESS_KEY_ID": "key", "R2_SECRET_ACCESS_KEY": "secret"}
NO_R2_ENV = {k: "" for k in R2_ENV}
DIM = 4


class FakeModel:
    """Stands in for the sentence-transformer: a fixed vector per text."""

    def encode(self, texts, convert_to_numpy=True, show_progress_bar=False):
        one = isinstance(texts, str)
        rows = [np.full(DIM, float(len(t) % 7), dtype=np.float32) for t in ([texts] if one else texts)]
        return rows[0] if one else np.array(rows)


def _write_store(d: Path, n: int):
    with open(d / "embeddings.pkl", "wb") as f:
        pickle.dump([np.full(DIM, i, dtype=np.float32) for i in range(n)], f)
    with open(d / "metadata.pkl", "wb") as f:
        pickle.dump([{"doc_id": f"d{i}"} for i in range(n)], f)


def _store(d: Path) -> VectorStore:
    vs = VectorStore(str(d))
    vs.model = FakeModel()
    return vs


def _load_run():
    try:
        import dotenv  # noqa: F401
    except ImportError:
        stub = types.ModuleType("dotenv")
        stub.load_dotenv = lambda *a, **k: None
        sys.modules["dotenv"] = stub
    sys.path.insert(0, str(ROOT))
    return importlib.import_module("run")


class OrphanDeleteGuard(unittest.TestCase):
    def setUp(self):
        self.run = _load_run()

    def test_r2_configured_always_refuses(self):
        with mock.patch.dict(os.environ, {**R2_ENV, "EPSTEIN_ALLOW_MASS_CLEANUP": "1"}):
            self.assertIn("R2", self.run.orphan_delete_refusal(1, 1_000_000))

    def test_a_few_stale_rows_may_go(self):
        with mock.patch.dict(os.environ, {**NO_R2_ENV, "EPSTEIN_ALLOW_MASS_CLEANUP": ""}):
            self.assertEqual(self.run.orphan_delete_refusal(0, 10), "")
            self.assertEqual(self.run.orphan_delete_refusal(100, 1000), "")
            self.assertEqual(self.run.orphan_delete_refusal(5_000, 1_000_000), "")

    def test_mass_missing_is_refused_unless_overridden(self):
        with mock.patch.dict(os.environ, {**NO_R2_ENV, "EPSTEIN_ALLOW_MASS_CLEANUP": ""}):
            self.assertIn("EPSTEIN_ALLOW_MASS_CLEANUP", self.run.orphan_delete_refusal(1_150_000, 1_200_000))
        with mock.patch.dict(os.environ, {**NO_R2_ENV, "EPSTEIN_ALLOW_MASS_CLEANUP": "1"}):
            self.assertEqual(self.run.orphan_delete_refusal(1_150_000, 1_200_000), "")

    def _db_with_rows(self, base: Path, n: int):
        conn = sqlite3.connect(base / "epstein.db")
        conn.execute("CREATE TABLE documents (id TEXT, path TEXT, category TEXT)")
        conn.execute("CREATE TABLE documents_fts (x)")
        conn.executemany("INSERT INTO documents VALUES (?, ?, 'DOJ Disclosures')",
                         [(f"id{i}", f"DOJ Disclosures/Data Set 9/f{i}.pdf") for i in range(n)])
        conn.commit()
        conn.close()

    def _count(self, base: Path) -> int:
        conn = sqlite3.connect(base / "epstein.db")
        try:
            return conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
        finally:
            conn.close()

    def test_cleanup_keeps_rows_when_files_live_in_r2(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            self._db_with_rows(base, 500)
            with mock.patch.object(self.run, "BASE_PATH", base), mock.patch.dict(os.environ, R2_ENV):
                self.assertEqual(self.run.cleanup_stale_documents(), 0)
            self.assertEqual(self._count(base), 500)

    def test_cleanup_refuses_when_almost_every_file_is_absent(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            self._db_with_rows(base, 500)
            with mock.patch.object(self.run, "BASE_PATH", base), \
                    mock.patch.dict(os.environ, {**NO_R2_ENV, "EPSTEIN_ALLOW_MASS_CLEANUP": ""}):
                self.assertEqual(self.run.cleanup_stale_documents(), 0)
            self.assertEqual(self._count(base), 500)

    def test_cleanup_still_removes_a_few_stale_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            self._db_with_rows(base, 50)
            for i in range(3, 50):  # files for all but 3 rows exist
                p = base / f"DOJ Disclosures/Data Set 9/f{i}.pdf"
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(b"%PDF")
            with mock.patch.object(self.run, "BASE_PATH", base), \
                    mock.patch.dict(os.environ, {**NO_R2_ENV, "EPSTEIN_ALLOW_MASS_CLEANUP": ""}):
                self.assertEqual(self.run.cleanup_stale_documents(), 3)
            self.assertEqual(self._count(base), 47)


class VectorStoreWrites(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        _write_store(self.dir, 10)

    def tearDown(self):
        self.tmp.cleanup()

    def _reloaded(self) -> VectorStore:
        vs = _store(self.dir)
        self.assertTrue(vs._ensure_matrix())
        return vs

    def test_add_batch_on_a_lazy_store_keeps_existing_vectors(self):
        vs = _store(self.dir)  # metadata only: the matrix is not loaded yet
        vs.add_batch([{"id": "n1", "text": "x" * 200}, {"id": "n2", "text": "y" * 300}])
        again = self._reloaded()
        self.assertEqual(again._embeddings_matrix.shape, (12, DIM))
        self.assertEqual(len(again.metadata), 12)
        np.testing.assert_array_equal(again._embeddings_matrix[3], np.full(DIM, 3))
        self.assertEqual([m["doc_id"] for m in again.metadata[-2:]], ["n1", "n2"])

    def test_add_document_then_save_keeps_existing_vectors(self):
        vs = _store(self.dir)
        vs.add_document("new", "z" * 150, {"filename": "new.pdf"})
        vs._save()
        self.assertEqual(self._reloaded()._embeddings_matrix.shape, (11, DIM))

    def test_add_document_replaces_an_existing_vector_in_place(self):
        vs = _store(self.dir)
        vs.add_document("d4", "abc", {"filename": "d4.pdf"})
        vs._save()
        again = self._reloaded()
        self.assertEqual(again._embeddings_matrix.shape, (10, DIM))
        np.testing.assert_array_equal(again._embeddings_matrix[4], FakeModel().encode("abc"))

    def test_remove_doc_ids_on_a_lazy_store(self):
        vs = _store(self.dir)
        self.assertEqual(vs.remove_doc_ids({"d0", "d9"}), 2)
        again = self._reloaded()
        self.assertEqual([m["doc_id"] for m in again.metadata], [f"d{i}" for i in range(1, 9)])
        np.testing.assert_array_equal(again._embeddings_matrix[0], np.full(DIM, 1))

    def test_save_refuses_after_another_process_saved(self):
        server = _store(self.dir)
        server._ensure_matrix()
        ingest = _store(self.dir)
        ingest.add_embeddings([{"doc_id": "n1"}], np.ones(DIM))
        with self.assertRaises(RuntimeError):
            server._save()  # would have put back the 10-vector copy
        self.assertEqual(self._reloaded()._embeddings_matrix.shape, (11, DIM))

    def test_matrix_load_rereads_metadata_saved_meanwhile(self):
        server = _store(self.dir)  # read 10 metadata rows at startup
        _store(self.dir).add_embeddings([{"doc_id": "n1"}, {"doc_id": "n2"}], np.ones((2, DIM)))
        self.assertTrue(server._ensure_matrix())  # first search loads the 12-row matrix
        self.assertEqual(len(server.metadata), 12)
        self.assertEqual(server.metadata[-1]["doc_id"], "n2")

    def test_out_of_step_store_refuses_writes(self):
        with open(self.dir / "metadata.pkl", "wb") as f:
            pickle.dump([{"doc_id": f"d{i}"} for i in range(9)], f)
        vs = _store(self.dir)
        vs._load_matrix_locked = lambda: True  # keep the mismatch (no re-read)
        vs._embeddings_matrix = np.ones((10, DIM), dtype=np.float32)
        with self.assertRaises(RuntimeError):
            vs.add_embeddings([{"doc_id": "n1"}], np.ones(DIM))


def _extracted(doc_id, path, text):
    return {"id": doc_id, "filename": os.path.basename(path), "path": path,
            "category": "DOJ Disclosures", "subcategory": "Data Set 9", "file_type": "pdf",
            "page_count": 1, "char_count": len(text), "full_text": text}


class IngestBatch(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name) / "site"
        self.batch = Path(self.tmp.name) / "batch"
        (self.base / "vector_store").mkdir(parents=True)
        _write_store(self.base / "vector_store", 2)
        self.db = Database(str(self.base / "epstein.db"))
        self.db.insert_document(_extracted("old", "DOJ Disclosures/Data Set 9/EFTA00039025.pdf", "old " * 50))
        ex = self.batch / "extracted_text"
        ex.mkdir(parents=True)
        self.docs = {
            "a": _extracted("a", "DOJ Disclosures/Data Set 9/EFTA00040963.pdf", "alpha " * 40),
            "b": _extracted("b", "DOJ Disclosures/Data Set 9/EFTA00040970.pdf", "beta " * 40),
            # same path as the row already indexed, under a different id
            "dup": _extracted("dup", "DOJ Disclosures/Data Set 9/EFTA00039025.pdf", "old " * 50),
            # file never reached R2
            "lost": _extracted("lost", "DOJ Disclosures/Data Set 9/EFTA00041000.pdf", "gone " * 40),
        }
        for doc_id, doc in self.docs.items():
            (ex / f"{doc_id}.json").write_text(json.dumps(doc))
        np.save(self.batch / "embeddings.npy", np.full((1, DIM), 9, dtype=np.float32))
        (self.batch / "embedding_ids.json").write_text(json.dumps(["a"]))
        self.in_r2 = {d["path"] for k, d in self.docs.items() if k != "lost"}

    def tearDown(self):
        self.tmp.cleanup()

    def _ingest(self):
        return ingest_batch(str(self.batch), str(self.base), db=self.db,
                            vector_store=_store(self.base / "vector_store"),
                            file_exists=lambda p: p in self.in_r2)

    def test_adds_new_documents_only_and_saves_vectors_once(self):
        with mock.patch.object(VectorStore, "_save", autospec=True, side_effect=VectorStore._save) as save:
            s = self._ingest()
        self.assertEqual(save.call_count, 1)
        self.assertEqual((s["inserted"], s["already_in_db"]), (2, 1))
        self.assertEqual(s["no_file"], ["DOJ Disclosures/Data Set 9/EFTA00041000.pdf"])
        self.assertEqual((s["vectors_added"], s["vectors_computed"]), (2, 1))  # a precomputed, b computed
        self.assertEqual(self.db.get_indexed_doc_ids(), {"old", "a", "b"})

        vs = _store(self.base / "vector_store")
        self.assertTrue(vs._ensure_matrix())
        self.assertEqual(vs._embeddings_matrix.shape, (4, DIM))
        self.assertNotIn("dup", [m["doc_id"] for m in vs.metadata])
        ids = [m["doc_id"] for m in vs.metadata]
        np.testing.assert_array_equal(vs._embeddings_matrix[ids.index("a")], np.full(DIM, 9))

        index = json.loads((self.base / "extracted_text" / "index.json").read_text())
        self.assertEqual(set(index["files"]), {"a", "b"})
        self.assertTrue((self.base / "extracted_text" / "a.json").exists())
        self.assertFalse((self.base / "extracted_text" / "lost.json").exists())

    def test_rerun_changes_nothing(self):
        self._ingest()
        s = self._ingest()
        self.assertEqual((s["inserted"], s["vectors_added"]), (0, 0))
        self.assertEqual(len(self.db.get_indexed_doc_ids()), 3)


class ExportManifestJoin(unittest.TestCase):
    def test_file_listed_in_two_data_sets_exports_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(str(Path(tmp) / "epstein.db"))
            doc = _extracted("x", "DOJ Disclosures/Data Set 10/EFTA02205655.pdf", "text " * 30)
            doc["subcategory"] = "Data Set 10"
            db.insert_document(doc)
            for ds in (10, 11):
                db.add_to_manifest("EFTA02205655.pdf",
                                   f"https://www.justice.gov/epstein/files/DataSet%20{ds}/EFTA02205655.pdf", ds)
            rows = db.get_documents_for_export(filename="EFTA02205655")
            self.assertEqual(len(rows), 1)
            self.assertIn("DataSet%2010", rows[0]["doj_url"])


if __name__ == "__main__":
    unittest.main()
