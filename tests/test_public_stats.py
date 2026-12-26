"""The public totals (home page) count only what visitors can open, by the same rule as Browse.
Run: python -m unittest discover -s tests"""

import os
import sys
import tempfile
import types
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "backend"))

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

from database import Database  # noqa: E402


def _doc(doc_id, category, file_type="pdf", pages=2, subcategory="Set", filename=None):
    name = filename or f"{doc_id}.{file_type}"
    return {
        "id": doc_id, "filename": name, "path": f"{category}/{name}", "category": category,
        "subcategory": subcategory, "file_type": file_type, "page_count": pages,
        "full_text": "text", "char_count": 4,
    }


DOCS = [
    _doc("doj-1", "DOJ Disclosures"),
    _doc("doj-2", "DOJ Disclosures", "video", pages=0),
    _doc("court-1", "Court Records", pages=5),
    _doc("withheld", "DOJ Disclosures", "video", pages=7),                                # hidden by an admin
    _doc("archived", "DOJ Disclosures", filename="EFTA00000001_old.pdf"),                 # an older version
    _doc("secret", "Private Set"),                                                       # a hidden file set
]


class PublicStats(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(os.path.join(self.tmp.name, "epstein.db"))
        self.db.insert_documents_batch(DOCS)
        with self.db.get_connection() as conn:
            conn.execute("UPDATE documents SET is_hidden = 1 WHERE id = 'withheld'")
            conn.execute("INSERT INTO hidden_categories (category) VALUES ('Private Set')")
            conn.commit()

    def tearDown(self):
        self.tmp.cleanup()

    def test_public_totals_leave_out_what_visitors_cannot_open(self):
        s = self.db.get_stats(include_hidden=False)
        self.assertEqual((s["total_documents"], s["total_pages"]), (3, 7))
        self.assertEqual(s["by_category"], [{"category": "DOJ Disclosures", "count": 2},
                                            {"category": "Court Records", "count": 1}])
        self.assertNotIn("Private Set", str(s))

    def test_public_totals_match_browse(self):
        s = self.db.get_stats(include_hidden=False)
        self.assertEqual(s["total_documents"], self.db.count_documents())
        self.assertEqual(s["by_category"], self.db.get_category_counts())
        for row in s["by_file_type"]:
            self.assertEqual(row["count"], self.db.count_documents(file_type=row["file_type"]), row)

    def test_full_totals_still_count_everything(self):
        s = self.db.get_stats()
        self.assertEqual((s["total_documents"], s["total_pages"]), (6, 18))
        self.assertEqual({r["file_type"]: r["count"] for r in s["by_file_type"]}, {"pdf": 4, "video": 2})
        self.assertIn({"category": "Private Set", "subcategory": "Set", "count": 1}, s["by_subcategory"])


if __name__ == "__main__":
    unittest.main()
