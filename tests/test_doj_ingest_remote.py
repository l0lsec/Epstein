"""ops/doj-ingest-remote.sh unpacks a batch archive and ingests it into a site.
Runs the real script with RUN_AS=direct against a throwaway site folder.
Run: python -m unittest discover -s tests"""

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "ops" / "doj-ingest-remote.sh"


def _have(*mods):
    try:
        for m in mods:
            __import__(m)
        return True
    except ImportError:
        return False


@unittest.skipUnless(shutil.which("bash") and _have("numpy", "dotenv"), "bash, numpy or dotenv missing")
class IngestRemote(unittest.TestCase):
    def setUp(self):
        import numpy as np

        self.tmp = tempfile.TemporaryDirectory()
        tmp = Path(self.tmp.name)
        # A site whose run.py and backend are the repo's: run.py takes BASE_PATH from its
        # own (unresolved) location, so everything lands in this folder.
        self.site = tmp / "site"
        self.site.mkdir()
        (self.site / "run.py").symlink_to(ROOT / "run.py")
        (self.site / "backend").symlink_to(ROOT / "backend")
        (self.site / "vector_store").mkdir()

        batch = tmp / "b001"
        (batch / "extracted_text").mkdir(parents=True)
        ids = []
        for n, text in [(1, "A letter about a flight " * 10), (2, "")]:
            rel = f"DOJ Disclosures/Data Set 9/EFTA0009000{n}.pdf"
            body = b"%PDF fake " + bytes([n])
            f = self.site / rel  # the file "is in R2": here, on the site's disk
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(body)
            doc_id = hashlib.md5(f"{rel}_{len(body)}".encode()).hexdigest()
            doc = {"id": doc_id, "filename": Path(rel).name, "original_filename": Path(rel).name,
                   "path": rel, "category": "DOJ Disclosures", "subcategory": "Data Set 9",
                   "file_type": "pdf", "page_count": 1, "pages": [{"page": 1, "text": text}],
                   "full_text": text, "char_count": len(text), "has_content": bool(text)}
            (batch / "extracted_text" / f"{doc_id}.json").write_text(json.dumps(doc))
            if text:
                ids.append(doc_id)
        np.save(batch / "embeddings.npy", np.random.rand(len(ids), 384).astype("float32"))
        (batch / "embedding_ids.json").write_text(json.dumps(ids))

        self.staging = tmp / "drop"
        self.staging.mkdir()
        self.archive = self.staging / "b001.tar.gz"
        with tarfile.open(self.archive, "w:gz") as tar:
            tar.add(batch, arcname="b001")

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, *args):
        env = dict(os.environ, RUN_AS="direct", REMOTE_DIR=str(self.site), PY=sys.executable,
                   MIN_MEM_GB="0")
        return subprocess.run(["bash", str(SCRIPT), *args], env=env, capture_output=True, text=True,
                              timeout=300)

    def _db_count(self):
        with sqlite3.connect(self.site / "epstein.db") as con:
            return con.execute("SELECT COUNT(*) FROM documents").fetchone()[0]

    def test_ingest_adds_documents_and_cleans_up(self):
        r = self._run("ingest", str(self.archive))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("ingest_exit=0", r.stdout)
        self.assertRegex(r.stdout, r"Inserted:\s+2")
        self.assertRegex(r.stdout, r"Vectors added:\s+1")
        self.assertEqual(self._db_count(), 2)
        self.assertFalse(self.archive.exists())
        self.assertEqual(list((self.site / ".ingest-staging").glob("*")), [])

    def test_shipping_twice_adds_nothing(self):
        shutil.copy(self.archive, self.staging / "again.tar.gz")
        self.assertEqual(self._run("ingest", str(self.archive)).returncode, 0)
        r = self._run("ingest", str(self.staging / "again.tar.gz"))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertRegex(r.stdout, r"Inserted:\s+0")
        self.assertEqual(self._db_count(), 2)

    def test_rejects_an_archive_without_a_batch(self):
        bad = self.staging / "bad.tar.gz"
        with tarfile.open(bad, "w:gz") as tar:
            tar.add(self.site / "vector_store", arcname="nothing")
        r = self._run("ingest", str(bad))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("no <batch>/extracted_text", r.stderr)
        self.assertFalse((self.site / "epstein.db").exists())

    def test_missing_files_are_recorded_once_and_never_for_a_listed_document(self):
        self.assertEqual(self._run("ingest", str(self.archive)).returncode, 0)
        r = self._run("missing", "9:EFTA00326497.pdf", "9:EFTA00090001.pdf")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("1 added, 0 already listed, 1 in all", r.stdout)
        self.assertIn("EFTA00090001.pdf", r.stdout.split("skipped")[1])
        self.assertIn("0 added, 1 already listed", self._run("missing", "9:EFTA00326497.pdf").stdout)
        with sqlite3.connect(self.site / "epstein.db") as con:
            rows = con.execute("SELECT filename, url, dataset_num, check_count FROM missing_documents").fetchall()
        self.assertEqual(rows, [("EFTA00326497.pdf",
                                 "https://www.justice.gov/epstein/files/DataSet%209/EFTA00326497.pdf", 9, 2)])
        self.assertNotEqual(self._run("missing", "9:../x.pdf").returncode, 0)

    def test_check_reports_readiness(self):
        r = self._run("check")
        self.assertIn("run_py_has_ingest_batch=yes", r.stdout)
        self.assertIn("ingest_running=no", r.stdout)


if __name__ == "__main__":
    unittest.main()
