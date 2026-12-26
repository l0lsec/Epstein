"""ops/doj-fill-gaps.py against a local stand-in for DOJ's file server.
Run: python -m unittest discover -s tests"""

import importlib.util
import hashlib
import json
import tempfile
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("doj_fill_gaps", ROOT / "ops" / "doj-fill-gaps.py")
fg = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fg)


def fake_pdf(pages: int) -> bytes:
    return f"%PDF-1.7 fake pages={pages}\n".encode()


def fake_page_count(path: Path) -> int:
    return int(path.read_bytes().split(b"pages=")[1].split()[0])


class FakeDOJ:
    """Serves FILES[(ds, name)]; sends the age-check redirect without the cookie."""

    def __init__(self, files, html_for=(), refuse=False, etag_matches=True):
        self.files, self.html_for, self.refuse = files, set(html_for), refuse
        self.etag_matches = etag_matches  # False: ETags that are not the body's MD5
        self.requests = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                path = urllib.parse.unquote(self.path)  # /DataSet 9/EFTA....pdf
                _, folder, name = path.split("/")
                ds = int(folder.replace("DataSet ", ""))
                owner.requests.append((ds, name))
                if owner.refuse:
                    return self._send(403, b"denied", "text/html")
                if "justiceGovAgeVerified=true" not in (self.headers.get("Cookie") or ""):
                    self.send_response(302)
                    self.send_header("Location", f"https://www.justice.gov/age-verify?destination={path}")
                    self.end_headers()
                    return
                if name in owner.html_for:
                    return self._send(200, b"<html>error</html>", "text/html")
                body = owner.files.get((ds, name))
                if body is None:
                    return self._send(404, b"not found", "text/html")
                ctype = "application/pdf" if name.endswith(".pdf") else "video/mp4"
                etag = hashlib.md5(body).hexdigest() if owner.etag_matches else "abc123"
                self._send(200, body, ctype, etag)

            def _send(self, code, body, ctype, etag=None):
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                if etag:
                    self.send_header("ETag", f'"{etag}"')
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


FILES = {
    (9, "EFTA00000100.pdf"): fake_pdf(3),
    (9, "EFTA00000103.pdf"): fake_pdf(2),
    (9, "EFTA00000105.mp4"): b"\x00\x00\x00\x18ftypmp42",
    # 200 withdrawn; 201 is a 3-page file
    (9, "EFTA00000201.pdf"): fake_pdf(3),
}


class GapFill(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.out = Path(self.tmp.name) / "batch"
        self.out.mkdir()
        self._sleep = mock.patch.object(fg.time, "sleep", lambda s: None)
        self._sleep.start()

    def tearDown(self):
        self._sleep.stop()
        self.tmp.cleanup()

    def _run(self, doj, gaps, accept=True, **kw):
        ledger = fg.Ledger(self.out / "ledger.jsonl")
        filler = fg.GapFiller(
            fg.Fetcher(doj.url, delay=0, accept_age_check=accept, max_refusals=kw.pop("max_refusals", 6)),
            ledger, self.out, max_probes=kw.pop("max_probes", 25), max_files=kw.pop("max_files", 0),
            max_bytes=0, min_free_bytes=0, page_counter=fake_page_count)
        filler.run(gaps, workers=2)
        ledger.close()
        return filler

    def _events(self):
        return [json.loads(l) for l in (self.out / "ledger.jsonl").read_text().splitlines()]

    def test_follows_the_page_chain_across_a_gap(self):
        doj = FakeDOJ(FILES)
        try:
            f = self._run(doj, [(9, 100, 105)])
        finally:
            doj.close()
        self.assertEqual(f.stop_reason, "")
        files = [e for e in self._events() if e["type"] == "file"]
        self.assertEqual([(e["efta"], e["pages"]) for e in files], [(100, 3), (103, 2), (105, 1)])
        self.assertTrue((self.out / "DOJ Disclosures/Data Set 9/EFTA00000105.mp4").exists())
        self.assertFalse(list(self.out.rglob("*.part")))
        self.assertEqual(self._events()[-1]["type"], "gap_done")

    def test_withdrawn_number_is_logged_and_skipped(self):
        doj = FakeDOJ(FILES)
        try:
            self._run(doj, [(9, 200, 203)])
        finally:
            doj.close()
        kinds = [(e["type"], e.get("efta")) for e in self._events()]
        self.assertEqual(kinds, [("miss", 200), ("file", 201), ("gap_done", None)])
        # every known extension was tried for the withdrawn number
        self.assertEqual(sum(1 for r in doj.requests if r[1].startswith("EFTA00000200")), len(fg.EXTENSIONS))

    def test_gives_up_on_a_gap_after_max_probes(self):
        doj = FakeDOJ(FILES)
        try:
            self._run(doj, [(9, 300, 320)], max_probes=3)
        finally:
            doj.close()
        ev = self._events()
        self.assertEqual([e["type"] for e in ev], ["miss", "miss", "miss", "unresolved"])
        self.assertEqual((ev[-1]["start"], ev[-1]["end"]), (303, 320))

    def test_without_the_age_check_flag_it_stops(self):
        doj = FakeDOJ(FILES)
        try:
            f = self._run(doj, [(9, 100, 105)], accept=False)
        finally:
            doj.close()
        self.assertIn("age check", f.stop_reason)
        self.assertEqual(len(doj.requests), 1)

    def test_resumes_without_refetching(self):
        doj = FakeDOJ(FILES)
        try:
            first = self._run(doj, [(9, 100, 105)], max_files=1)
            self.assertIn("max-files", first.stop_reason)
            before = len(doj.requests)
            self._run(doj, [(9, 100, 105)])
        finally:
            doj.close()
        self.assertNotIn((9, "EFTA00000100.pdf"), doj.requests[before:])
        self.assertEqual([e["efta"] for e in self._events() if e["type"] == "file"], [100, 103, 105])

    def test_repeated_refusals_stop_the_run(self):
        doj = FakeDOJ(FILES, refuse=True)
        try:
            f = self._run(doj, [(9, 100, 105)], max_refusals=3)
        finally:
            doj.close()
        self.assertIn("refused", f.stop_reason)
        self.assertEqual(len(doj.requests), 3)

    def test_html_instead_of_the_file_stops_the_run(self):
        doj = FakeDOJ(FILES, html_for={"EFTA00000100.pdf"})
        try:
            f = self._run(doj, [(9, 100, 105)])
        finally:
            doj.close()
        self.assertIn("not the file", f.stop_reason)
        self.assertFalse(list(self.out.rglob("EFTA*")))


    def test_empty_pdf_from_doj_is_logged_and_skipped(self):
        files = {**FILES, (9, "EFTA00000099.pdf"): b""}
        doj = FakeDOJ(files)
        try:
            f = self._run(doj, [(9, 99, 105)])
        finally:
            doj.close()
        self.assertEqual(f.stop_reason, "")
        ev = self._events()
        self.assertIn({"type": "empty", "efta": 99},
                      [{"type": e["type"], "efta": e.get("efta")} for e in ev if e["type"] == "empty"])
        self.assertEqual(sorted(e["name"] for e in ev if e["type"] == "file"),
                         ["EFTA00000100.pdf", "EFTA00000103.pdf", "EFTA00000105.mp4"])
        self.assertEqual(ev[-1]["type"], "gap_done")
        self.assertEqual(fg.summarize(self.out / "ledger.jsonl")[9]["empty_at_doj"], 1)
        self.assertFalse(list(self.out.rglob("*.part")))

    def test_empty_answer_that_is_not_the_stored_object_stops_the_run(self):
        files = {(9, "EFTA00000300.pdf"): b""}
        doj = FakeDOJ(files, etag_matches=False)
        try:
            f = self._run(doj, [(9, 300, 300)])
        finally:
            doj.close()
        self.assertIn("not the file", f.stop_reason)

    def test_broken_file_stored_at_doj_is_kept_aside_and_skipped(self):
        noise = bytes(range(43))
        files = {**FILES, (9, "EFTA00000099.pdf"): noise}
        doj = FakeDOJ(files)
        try:
            f = self._run(doj, [(9, 99, 105)])
        finally:
            doj.close()
        self.assertEqual(f.stop_reason, "")
        ev = self._events()
        broken = [e for e in ev if e["type"] == "broken"]
        self.assertEqual([(e["efta"], e["bytes"]) for e in broken], [(99, 43)])
        self.assertEqual((self.out / "doj-broken" / "Data Set 9" / "EFTA00000099.pdf").read_bytes(), noise)
        self.assertFalse((self.out / "DOJ Disclosures" / "Data Set 9" / "EFTA00000099.pdf").exists())
        self.assertIn("EFTA00000100.pdf", [e["name"] for e in ev if e["type"] == "file"])
        self.assertEqual(fg.summarize(self.out / "ledger.jsonl")[9]["broken_at_doj"], 1)

    def test_pdf_that_will_not_open_and_is_not_verified_stops_the_run(self):
        files = {(9, "EFTA00000400.pdf"): b"%PDF-1.7 truncated"}
        doj = FakeDOJ(files, etag_matches=False)
        try:
            f = self._run(doj, [(9, 400, 400)])
        finally:
            doj.close()
        self.assertIn("not the file", f.stop_reason)

    def test_a_run_of_stored_empty_pdfs_does_not_stop_the_run(self):
        files = {(9, f"EFTA{n:08d}.pdf"): b"" for n in range(300, 310)}
        doj = FakeDOJ(files)
        try:
            f = self._run(doj, [(9, 300, 309)])
        finally:
            doj.close()
        self.assertEqual(f.stop_reason, "")
        self.assertEqual(fg.summarize(self.out / "ledger.jsonl")[9]["empty_at_doj"], 10)


if __name__ == "__main__":
    unittest.main()
