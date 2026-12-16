"""Offline regression tests: run python -m unittest -v test_postprocessing."""
import contextlib
import io
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

import postprocessing as scraper

DAY = date(2026, 12, 16)
TEXT = """Sheriff's Daily Report
12/16/2026
Under the Custody of the Sheriff
Total Male and Female 5,739
Jail Population 5,738
Community Corrections
1
Jail Population - Behind the Walls
Unrelated 3,444
"""
EXPECTED = {"Date": "2026-12-16", "Jail Population": 5738,
            "Community Corrections": 1, "Total Male And Female": 5739}


class ParserTests(unittest.TestCase):
    def test_new_format(self):
        self.assertEqual(scraper.parse_summary(TEXT, DAY), EXPECTED)

    def test_same_line_zero(self):
        text = TEXT.replace("5,739", "5,738").replace("Community Corrections\n1", "Community Corrections 0")
        self.assertEqual(scraper.parse_summary(text, DAY)["Community Corrections"], 0)

    def test_wrong_date(self):
        with self.assertRaisesRegex(ValueError, "does not match"):
            scraper.parse_summary(TEXT, date(2026, 12, 15))

    def test_wrong_total(self):
        with self.assertRaisesRegex(ValueError, "does not equal"):
            scraper.parse_summary(TEXT.replace("5,739", "5,740"), DAY)

    def test_missing_value(self):
        with self.assertRaisesRegex(ValueError, "exactly one count"):
            scraper.parse_summary(TEXT.replace("Community Corrections\n1", "Community Corrections"), DAY)

    def test_duplicate_label(self):
        with self.assertRaisesRegex(ValueError, "exactly one count"):
            scraper.parse_summary(TEXT.replace("Jail Population 5,738", "Jail Population 5,738\nJail Population 5,738"), DAY)

    def test_html_response_rejected(self):
        with self.assertRaisesRegex(ValueError, "not a PDF"):
            scraper.parse_pdf(b"<html>Not found</html>", DAY)

    def test_month_boundary(self):
        url = scraper.pdf_url(date(2026, 11, 30))
        self.assertIn("/2026/11/", url)
        self.assertTrue(url.endswith("2026_11_30.pdf"))
        self.assertEqual(scraper.date_range(date(2026, 11, 30), date(2026, 12, 1)),
                         [date(2026, 11, 30), date(2026, 12, 1)])

    def test_next_month_fallback(self):
        day = date(2026, 7, 31)
        primary, alternate = scraper.candidate_urls(day)
        self.assertIn("/2026/07/", primary)
        self.assertIn("/2026/08/", alternate)
        self.assertTrue(alternate.endswith("2026_07_31.pdf"))
        with patch.object(scraper, "fetch_url", side_effect=[
            HTTPError(primary, 404, "Not Found", {}, None), b"%PDF-test"
        ]) as fetch:
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(scraper.download_pdf(day), b"%PDF-test")
            self.assertEqual([c.args[0] for c in fetch.call_args_list], [primary, alternate])


class AppendTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.history_path = self.directory / scraper.DATA_FILE
        self.old = {"Date": "2026-12-14", "Jail Population": "6000.0",
                    "Community Corrections": "3", "Total Male And Female": "6003.0"}
        scraper.atomic_csv(self.history_path, scraper.FIELDS, [self.old])
        self.old_bytes = self.history_path.read_bytes()

    def fake_scrape(self, day):
        if day == DAY:
            return day, EXPECTED, None
        return day, None, "HTTPError: 404"

    def test_dry_run_preserves_bytes(self):
        with patch.object(scraper, "scrape_one", side_effect=self.fake_scrape):
            with contextlib.redirect_stdout(io.StringIO()):
                added, errors = scraper.update_data(self.directory, date(2026, 12, 15), DAY, dry_run=True)
        self.assertEqual(len(added), 1)
        self.assertEqual(len(errors), 1)
        self.assertEqual(self.history_path.read_bytes(), self.old_bytes)
        self.assertFalse((self.directory / scraper.FAILURE_FILE).exists())

    def test_append_preserves_existing_and_logs_failure(self):
        with patch.object(scraper, "scrape_one", side_effect=self.fake_scrape):
            with contextlib.redirect_stdout(io.StringIO()):
                scraper.update_data(self.directory, date(2026, 12, 14), DAY)
        _, history = scraper.read_history(self.history_path)
        self.assertEqual(len(history), 2)
        self.assertEqual(history[date(2026, 12, 14)], self.old)
        self.assertEqual(history[DAY]["Jail Population"], "5738")
        self.assertIn("2026-12-15", (self.directory / scraper.FAILURE_FILE).read_text())
        after = self.history_path.read_bytes()
        with patch.object(scraper, "scrape_one") as mock:
            with contextlib.redirect_stdout(io.StringIO()):
                scraper.update_data(self.directory, DAY, DAY)
            mock.assert_not_called()
        self.assertEqual(self.history_path.read_bytes(), after)


if __name__ == "__main__":
    unittest.main()
