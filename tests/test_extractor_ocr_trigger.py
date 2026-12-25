"""A scanned page whose text layer is only a production stamp still gets OCR.
Run: python -m unittest discover -s tests"""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "backend"))

try:
    from extractor import merge_ocr_text, page_needs_ocr
except ImportError:  # PDF stack not installed
    page_needs_ocr = None


@unittest.skipIf(page_needs_ocr is None, "extractor dependencies not installed")
class OcrTrigger(unittest.TestCase):
    def test_empty_and_stamp_only_pages_need_ocr(self):
        for text in ["", "  \n", "EFTA00000229", "tt\nEFTA00768248", "EFTA_R1_00515039\nEFTA02012822",
                     "DOJ-OGR-00032188", "FBI(25-cv-2791)-1", "FBI(25-cv-3200)-78",
                     "FBI (25-CV-3200) - 78\n"]:
            self.assertTrue(page_needs_ocr(text), text)

    def test_pages_with_real_text_do_not(self):
        for text in ["Native Placeholder\nNo Images Produced\nEFTA00013397", "To: From: Subject: hello",
                     "EFTA is mentioned in a sentence here",
                     "Epstein Overview\nFBI(25-cv-3200)-78", "Case FBI(25-cv-2791) is pending"]:
            self.assertFalse(page_needs_ocr(text), text)

    def test_merge_keeps_a_stamp_ocr_missed(self):
        self.assertEqual(merge_ocr_text("EFTA00000229", "Dear Sir,\nthe flight"),
                         "Dear Sir,\nthe flight\nEFTA00000229")
        self.assertEqual(merge_ocr_text("EFTA00000229", "letter EFTA00000229"), "letter EFTA00000229")
        self.assertEqual(merge_ocr_text("EFTA00000229", "   "), "EFTA00000229")
        self.assertEqual(merge_ocr_text("FBI(25-cv-2791)-14", "Processing guidance"),
                         "Processing guidance\nFBI(25-cv-2791)-14")


if __name__ == "__main__":
    unittest.main()
