"""The FBI Vault series about the review of the investigative holdings: its own
subcategory in every extractor, and picked up by ops/doj-prepare-batch.py.
Run: python -m unittest discover -s tests"""

import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

_spec = importlib.util.spec_from_file_location("doj_prepare_batch", ROOT / "ops" / "doj-prepare-batch.py")
pb = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pb)

try:
    import extractor
except ImportError:  # PDF stack not installed
    extractor = None

NAME = "Records regarding the review of the Investigative Holdings related to Jeffrey Epstein Part 01.pdf"
SERIES = "Investigative Holdings Review"


@unittest.skipIf(extractor is None, "extractor dependencies not installed")
class Subcategory(unittest.TestCase):
    CASES = {
        NAME: SERIES,
        NAME.replace("Part 01", "Part 17"): SERIES,
        NAME.replace("Part 01", "Part 01 of 17"): SERIES,
        "Jeffrey Epstein Part 03 of 08.pdf": "Part 03 of 08",
        "Jeffrey Epstein Part 1 of 9.pdf": "Part 01 of 09",
        "Something else.pdf": "FBI Records",
    }

    def test_batch_tool_and_every_extractor_class_agree(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            classes = [extractor.PDFExtractor, extractor.ImageExtractor, extractor.AudioVideoExtractor]
            for name, want in self.CASES.items():
                path = base / "FBI Vault" / name
                self.assertEqual(extractor._categorize_file_simple(path, base), ("FBI Vault", want))
                for cls in classes:
                    obj = cls.__new__(cls)  # skip __init__: it needs the archive's folders
                    obj.base_path = base
                    got = obj._categorize_file(path)
                    self.assertEqual((got["category"], got["subcategory"]), ("FBI Vault", want), cls.__name__)


class DataFiles(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.batch = Path(self.tmp.name) / "b"

    def tearDown(self):
        self.tmp.cleanup()

    def _touch(self, rel):
        p = self.batch / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"%PDF x")

    def _found(self):
        return [p.relative_to(self.batch).as_posix() for p in pb.data_files(self.batch)]

    def test_vault_pdfs_are_found_without_a_doj_folder(self):
        for rel in [f"FBI Vault/{NAME}", "FBI Vault/B.PDF", "FBI Vault/half.pdf.crdownload",
                    "FBI Vault/.DS_Store", "FBI Vault/._B.PDF", "FBI Vault/sub/C.pdf", "incoming/file.pdf"]:
            self._touch(rel)
        self.assertEqual(self._found(), ["FBI Vault/B.PDF", f"FBI Vault/{NAME}"])

    def test_doj_batches_are_unchanged(self):
        for rel in ["DOJ Disclosures/Data Set 9/EFTA00000002.pdf", "DOJ Disclosures/Data Set 9/EFTA00000001.mp4",
                    "DOJ Disclosures/Data Set 9/EFTA00000003.pdf.part", "DOJ Disclosures/Data Set 9/notes.pdf"]:
            self._touch(rel)
        self.assertEqual(self._found(), ["DOJ Disclosures/Data Set 9/EFTA00000001.mp4",
                                         "DOJ Disclosures/Data Set 9/EFTA00000002.pdf"])

    def test_an_empty_batch_has_no_files(self):
        self.batch.mkdir()
        self.assertEqual(self._found(), [])


@unittest.skipIf(extractor is None, "extractor dependencies not installed")
class ExtractAndIngest(unittest.TestCase):
    """A Vault PDF goes through the batch tool and into a database; a rerun adds nothing."""

    def test_end_to_end(self):
        try:
            import pymupdf
        except ImportError:
            self.skipTest("pymupdf not installed")
        from database import Database, VectorStore, ingest_batch

        with tempfile.TemporaryDirectory() as tmp:
            batch = Path(tmp) / "vault"
            (batch / "FBI Vault").mkdir(parents=True)
            pdf = pymupdf.open()
            pdf.new_page().insert_text((72, 72), "IMD Processing Guidance\nFBI(25-cv-2791)-26")
            pdf.save(batch / "FBI Vault" / NAME)
            counts = pb.step_extract(batch, workers=1, keep_empty=True, timeout=60)
            self.assertEqual((counts["extracted"], counts["failed"]), (1, 0))
            [jf] = (batch / "extracted_text").glob("*.json")
            doc = json.loads(jf.read_text())
            self.assertEqual((doc["path"], doc["category"], doc["subcategory"]),
                             (f"FBI Vault/{NAME}", "FBI Vault", SERIES))

            site = Path(tmp) / "site"
            (site / "vector_store").mkdir(parents=True)
            db = Database(str(site / "epstein.db"))
            run = lambda: ingest_batch(str(batch), str(site), db=db,
                                       vector_store=VectorStore(str(site / "vector_store")),
                                       file_exists=lambda p: (batch / p).is_file())
            self.assertEqual(run()["inserted"], 1)
            again = run()
            self.assertEqual((again["inserted"], again["already_in_db"], again["vectors_added"]), (0, 1, 0))


if __name__ == "__main__":
    unittest.main()
