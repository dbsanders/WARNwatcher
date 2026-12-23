"""Regression checks for the unverified fixture formats. No agency requests."""

import json
from pathlib import Path
import sys
import unittest

from fixtures import candidates as f

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lambda" / "ingest"))
import candidates as c
import collection


def texas(**changes):
    return json.dumps([{**f.TX_ROW, **changes}]).encode()


class CandidateTests(unittest.TestCase):
    def test_quiet_baselines_amendments_and_retries(self):
        store = collection.Store(fixture=True)
        for state in c.URLS:
            self.assertNotIn(state, collection.SOURCES)
            self.assertEqual([], collection.collect(state, store, fetch=f.fixture_fetch, simulate=True))
            amendment, = collection.collect(state, store, fetch=f.revised_fetch, simulate=True)
            self.assertEqual(2, amendment["revision"])
            self.assertIn("employees_affected", amendment["changed_fields"])
            self.assertEqual([], collection.collect(state, store, fetch=f.revised_fetch, simulate=True))
            self.assertEqual(2, len(store.history[amendment["notice_id"]]))
        self.assertIsNone(store.health["TX"]["newest_notice_date"])

    def test_smaller_report_preserves_last_validated_data(self):
        store = collection.Store(fixture=True)
        rows = [f.TX_ROW, {**f.TX_ROW, ":id": "another"}]
        collection.collect("TX", store, fetch=lambda url, timeout: json.dumps(rows).encode())
        checkpoint = store.checkpoints["TX"]
        self.assertEqual([], collection.collect("TX", store, fetch=f.revised_fetch, simulate=True))
        self.assertEqual(checkpoint, store.checkpoints["TX"])
        self.assertEqual(1, store.health["TX"]["failures"])
        self.assertEqual(2, len(store.notices))

    def test_state_scoped_ids_and_count_corrections(self):
        ids = set()
        for state in ("AL", "TX", "IA"):
            url = c.URLS[state]
            self.assertEqual("fixture://" + state, url)
            original, = c.parse(state, f.fixture_fetch(url, 5))
            corrected, = c.parse(state, f.revised_fetch(url, 5))
            self.assertEqual(state, original["state"])
            self.assertEqual(original["notice_id"], corrected["notice_id"])
            ids.add(original["notice_id"])
            self.assertEqual(original["employees_affected"] + 3, corrected["employees_affected"])
            site, = corrected["worksites"]
            self.assertEqual("site", corrected["count_scope"])
            self.assertEqual(corrected["employees_affected"], site["employees_affected"])
            self.assertEqual(corrected["effective_date"], site["effective_date"])
        self.assertEqual(3, len(ids))

    def test_al_quoted_employer_and_duplicate_closure(self):
        original, = c.parse("AL", (f.AL_HEADER + f.AL_ROW * 2).encode())
        self.assertEqual("Sample Mill, Inc.", original["company"])
        self.assertEqual("2026-03-10", original["notice_date"])
        self.assertEqual("Closure", original["notice_type"])
        self.assertEqual("Permanent", original["layoff_type"])
        self.assertEqual(105, original["employees_affected"])
        conflict = f.AL_ROW.replace(",105,", ",106,")
        with self.assertRaises(ValueError):
            c.parse("AL", (f.AL_HEADER + f.AL_ROW + conflict).encode())

    def test_tx_row_id_dates_and_withdrawal(self):
        original, = c.parse("TX", texas())
        self.assertIsNone(original["source_notice_number"])
        self.assertIsNone(original["notice_date"])
        self.assertEqual("2026-04-21", original["received_date"])
        self.assertEqual("2026-04-24", original["processed_date"])
        update, = c.parse("TX", texas(effective_date="2026-07-20", status="Rescinded", workers=None))
        self.assertEqual(original["notice_id"], update["notice_id"])
        self.assertEqual("2026-07-20", update["effective_date"])
        self.assertEqual("withdrawn", update["status"])
        self.assertIsNone(update["employees_affected"])
        self.assertIsNone(update["worksites"][0]["employees_affected"])

    def test_ia_excel_dates_and_column_order(self):
        original, = c.parse("IA", f.workbook())
        reordered, = c.parse("IA", f.workbook(f.IA_HEADER[::-1], [f.IA_ROW[::-1]]))
        self.assertEqual(original, reordered)
        self.assertEqual("2026-05-04", original["notice_date"])
        self.assertEqual("2026-08-17", original["effective_date"])
        self.assertEqual("Temporary", original["layoff_type"])

    def test_missing_headers_empty_and_truncated_reports(self):
        for state, url in c.URLS.items():
            for payload in (b"", b"<html>Unavailable</html>", f.fixture_fetch(url, 1)[:-10]):
                with self.subTest(state=state, size=len(payload)), self.assertRaises(ValueError):
                    c.parse(state, payload)
        for state, payload in [
            ("AL", f.AL_HEADER.encode()),
            ("AL", (f.AL_HEADER.replace("County", "City") + f.AL_ROW).encode()),
            ("AL", (f.AL_HEADER + "partial,record\n").encode()),
            ("TX", b"[]"), ("TX", b"[{}]"), ("TX", b'[{":id":"1",":id":"2"}]'),
            ("IA", f.workbook(rows=())), ("IA", f.workbook(sheet="Archive")),
            ("IA", f.workbook(header=f.IA_HEADER[:-1])),
        ]:
            with self.subTest(state=state), self.assertRaises(ValueError):
                c.parse(state, payload)

    def test_invalid_fields_block_the_entire_file(self):
        for field, value in [
            (":id", None), ("employer", "  "), ("received_date", None), ("status", "Unclear"),
            ("workers", True), ("workers", -1), ("workers", "1,2"), ("workers", 123.5),
            ("effective_date", "2026-02-30"), ("city", ["wrong type"]),
        ]:
            row = {**f.TX_ROW, ":id": "second", field: value}
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                c.parse("TX", json.dumps([f.TX_ROW, row]).encode())
        with self.assertRaises(ValueError):
            c.parse("IA", f.workbook(rows=[(*f.IA_ROW[:2], "Bad date", *f.IA_ROW[3:])]))


if __name__ == "__main__":
    unittest.main()
