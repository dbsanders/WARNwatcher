"""Synthetic web pages, exports and public form results. No network or real accounts."""

import csv
from datetime import datetime, timezone
from html import escape
from io import StringIO
import json
from pathlib import Path
import sys
import unittest
from urllib.parse import parse_qs, urlencode, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lambda" / "ingest"))
from collection import Store
from states import portals, trial
from states.portals import east, joblink, other


def as_csv(rows):
    buf = StringIO()
    csv.writer(buf).writerows(rows)
    return buf.getvalue().encode()


def job_form():
    return b'''<form id="warn_layoff_search" action="/search/warn_lookups" method="get">
        <input name="q[notice_eq]" value="true">
        <datepicker input-name="q[notice_on_gteq]"></datepicker>
        <datepicker input-name="q[notice_on_lteq]"></datepicker></form>'''


def job_page(key, continuation="", kind="WARN"):
    heads = "".join(f"<th>{h}</th>" for h in ("Employer", "City", "ZIP", "LWIB Area",
                                             "Notice Date &#9660;", "WARN Type"))
    return f'''<main><table><thead><tr>{heads}</tr></thead><tbody><tr>
        <td><a href="/search/warn_lookups/{key}">Example</a></td>
        <td>Example City</td><td>12345</td><td>Central</td><td>Oct 8, 2026</td>
        <td>{kind}</td></tr></tbody></table>{continuation}</main></html>'''.encode()


def job_detail(count="37", name="Example"):
    lines = [("Company Name", name), ("Address", "Town, ST"), ("Notice Date", "Oct 08, 2026"),
             ("Number of Employees Affected", count)]
    fields = "".join(f'<h3 class="definition-list__title">{key}</h3>'
                     f'<p class="definition-list__definition">{value}</p>' for key, value in lines)
    return f"<main><h2>WARN Notice</h2>{fields}</main>".encode()


class JoblinkTests(unittest.TestCase):
    def test_current_and_prior_year_sorted_results_and_details(self):
        for code in ("AR", "AZ", "DE", "KS", "ME", "VT"):
            with self.subTest(code=code):
                def fetch(url):
                    parts = urlsplit(url)
                    self.assertEqual(parts.netloc, joblink.HOSTNAMES[code])
                    if url == portals.URLS[code]:
                        return job_form()
                    if parts.path == joblink.PATH:
                        params = parse_qs(parts.query)
                        self.assertEqual(params["q[notice_eq]"], ["true"])
                        if code != "AR":
                            self.assertEqual(params["q[notice_on_gteq]"], ["2025-01-01"])
                            self.assertEqual(params["q[notice_on_lteq]"], ["2026-12-31"])
                        if "page" in params:
                            return job_page("106")
                        next_url = url + "&page=2"
                        return job_page("105", f'<a rel="next" href="{escape(next_url)}">Next</a>')
                    return job_detail("37" if parts.path.endswith("105") else "Unknown")

                rows = portals.collect(code, fetch, 2026)
                self.assertEqual(["105", "106"], [r["key"] for r in rows])
                self.assertEqual([37, None], [r["employees_affected"] for r in rows])
                self.assertEqual("2026-10-08", rows[0]["notice_date"])
                self.assertIsNone(rows[0]["city"])
                self.assertEqual("Example City", rows[0]["reported_city"])

    def test_no_detail_request_for_non_warn(self):
        def fetch(url):
            if url.endswith("/new"):
                return job_form()
            self.assertTrue(urlsplit(url).query)
            return job_page("12", kind="Non-WARN")
        with self.assertRaisesRegex(ValueError, "No confirmed"):
            portals.collect("AR", fetch, 2026)

    def test_truncated_first_page_cannot_create_a_baseline(self):
        inputs = iter([job_form(), job_page("1").partition(b"</tbody>")[0], job_detail()])
        with self.assertRaisesRegex(ValueError, "Truncated"):
            portals.collect("AZ", lambda url: next(inputs), 2026)

    def test_lost_or_untrusted_continuation(self):
        for link in ('<a href="/search/warn_lookups?page=2">2</a>',
                     '<a rel="next" href="https://other.invalid/">Next</a>',
                     '<a rel="next" href="/search/warn_lookups?page=1">Loop</a>'):
            with self.subTest(link=link), self.assertRaises(ValueError):
                inputs = iter([job_form(), job_page("100", link), job_detail()])
                portals.collect("AZ", lambda url: next(inputs), 2026)

    def test_unexpected_mismatched_or_incomplete_details_fail(self):
        for detail in (job_detail(name="Other"), b"Maintenance", job_detail(count="about five")):
            with self.assertRaises(ValueError):
                inputs = iter([job_form(), job_page("7"), detail])
                portals.collect("KS", lambda url: next(inputs), 2026)


class EastTests(unittest.TestCase):
    def _ny(self, count="20", redundant="20"):
        fields = ["Business Legal Name", "Date Layoff/Closure Starts", "Date of WARN Notice ", "Date Posted ",
                  "Impacted Site Address", "Impacted Site County", "Layoff or Closure?",
                  "Permanent or Temporary Layoff?", "Reason for Layoff/Closure", "Index",
                  "Number of Affected Workers ", "Number of Affected Workers "]
        data = ["Factory", "2027-03-01", "2026-12-17", "2026-12-18", "10 Main", "Albany",
                "Closure", "Permanent", "Other", "1", count, redundant]
        landing = f'<tableau-viz src="{east.VIZ}?:lang=en"></tableau-viz>'.encode()
        return {"NY": landing, "CSV": as_csv([fields, data])}

    def test_new_york_dashboard_repeated_measure(self):
        data = self._ny()
        row, = portals.collect("NY", lambda u: data["CSV" if ".csv?" in u else "NY"], 2026)
        self.assertEqual(("2026-12-17", "2026-12-18", "2027-03-01"),
                         (row["notice_date"], row["posted_date"], row["effective_date"]))
        self.assertEqual(20, row["employees_affected"])
        self.assertIsNone(row["key"])
        data = self._ny(redundant="21")
        with self.assertRaisesRegex(ValueError, "Conflicting"):
            portals.collect("NY", lambda u: data["CSV" if ".csv?" in u else "NY"], 2026)

    def test_new_york_changed_workbook_or_missing_rows(self):
        for responses in [[b'<tableau-viz src="https://unrelated.invalid/"></tableau-viz>'],
                          [self._ny()["NY"], self._ny()["CSV"].splitlines()[0]]]:
            with self.assertRaises(ValueError):
                portals.collect("NY", lambda u: responses.pop(0), 2026)

    def test_ct_current_previous_and_document_token_exclusion(self):
        def fetch(url):
            if url == east.URLS["CT"]:
                return f'<a href="{east.CT_BASE}?prefix=%2Frapid_response%2Fwarn_documents">list</a>'.encode()
            if "GetSpecializedData" not in url:
                return b'<select id="yearPicker"><option value="2026"></option><option value="2025"></option></select>'
            params = parse_qs(urlsplit(url).query)
            index = int(params["pageIndex"][0])
            year = 2025 if "2025" in params["prefix"][0] else 2026
            props = {"warn_document_date": f"{year}-01-02", "affected_company": "Example",
                     "warn_document_received_date": f"{year}-01-03", "union_address": "private",
                     "number_of_impacted_workers": "Not provided", "closing_dates_": "2-5-27",
                     "layoff_dates": "1-22-27 - 2-5-27"}
            doc = {"name": f"rapid_response/warn_documents/{year}/example-{index}.pdf",
                   "blobToken": "private", "blobProperties": props}
            return json.dumps({"totalPages": 2, "currentPage": index, "blobItems": [doc]}).encode()

        rows = portals.collect("CT", fetch, 2026)
        self.assertEqual(["2026", "2026", "2025", "2025"], [r["report_period"] for r in rows])
        self.assertEqual("Closure", rows[0]["notice_type"])
        self.assertEqual("2027-01-22", rows[0]["effective_date"])
        self.assertEqual("2027-02-05", rows[0]["closing_date"])
        self.assertIsNone(rows[0]["employees_affected"])
        self.assertNotIn("private", json.dumps(rows))

    def test_ct_malformed_year_held_for_review(self):
        doc = {"name": "rapid_response/warn_documents/2025/example.pdf",
               "blobProperties": {"warn_document_date": "0025-04-25", "affected_company": "Example"}}
        row, = east._ct_rows([doc], 2025, east.CT_BASE)
        self.assertTrue(row["review_reason"])

    def test_ct_invalid_century_keeps_receipt_without_guessing_notice_date(self):
        props = {"warn_document_date": "0005-02-04", "affected_company": "Example",
                 "warn_document_received_date": "2025-02-10"}
        doc = {"name": "rapid_response/warn_documents/2025/example.pdf", "blobProperties": props}
        row, = east._ct_rows([doc], 2025, east.CT_BASE)
        self.assertIsNone(row["review_reason"])
        self.assertIsNone(row["notice_date"])
        self.assertEqual("0005-02-04", row["reported_notice_date"])
        self.assertEqual("2025-02-10", row["received_date"])
        for notice, receipt in (("0025-02-04", "2026-02-10"), ("2024-02-04", "2025-02-10")):
            props.update(warn_document_date=notice, warn_document_received_date=receipt)
            row, = east._ct_rows([doc], 2025, east.CT_BASE)
            self.assertTrue(row["review_reason"])

    def test_ct_missing_local_count_is_unknown_even_when_total_is_present(self):
        props = {"warn_document_date": "2025-02-04", "affected_company": "Example",
                 "number_of_impacted_workers": "90; #CT workers not indicated"}
        doc = {"name": "rapid_response/warn_documents/2025/example.pdf", "blobProperties": props}
        row, = east._ct_rows([doc], 2025, east.CT_BASE)
        self.assertIsNone(row["employees_affected"])
        self.assertIsNone(row["review_reason"])
        self.assertEqual("unknown", row["count_scope"])
        self.assertEqual(props["number_of_impacted_workers"], row["reported_count"])
        props["number_of_impacted_workers"] = "90; other workers not indicated"
        row, = east._ct_rows([doc], 2025, east.CT_BASE)
        self.assertTrue(row["review_reason"])

    def test_va_hq_is_not_assumed_to_be_the_affected_site(self):
        header = "".join(f"<th>{s}</th>" for s in east.VA_FIELDS)
        row = ("<td><a href='/source.pdf'>Example</a><br>10 Main St<br>Other state</td>"
               "<td>11/12/2026</td><td>02/01/2027</td><td>82</td>"
               "<td>Example County, VA</td><td>Private contact</td><td>Closure</td><td>No</td>")
        data = f'<table id="warn-notice-table"><tr>{header}</tr><tbody><tr>{row}</tr></tbody></table></html>'
        result, = portals.collect("VA", lambda u: data.encode(), 2026)
        self.assertEqual("Example", result["company"])
        self.assertEqual("Example County", result["county"])
        self.assertEqual("https://virginiaworks.gov/source.pdf", result["source_url"])
        self.assertIsNone(result["address"])
        self.assertNotIn("Private contact", json.dumps(result))
        with self.assertRaises(ValueError):
            portals.collect("VA", lambda u: data.replace("<td>No</td>", "").encode(), 2026)

        rescinded = data.replace(">Example</a>", ">Example - Rescinded</a>")
        change, = portals.collect("VA", lambda u: rescinded.encode(), 2026)
        self.assertEqual(("Example", "withdrawn"), (change["company"], change["status"]))
        self.assertTrue(change["review_reason"])
        explicit = rescinded.replace("source.pdf", "Updated-Rescinded-Example.pdf")
        withdrawn, = portals.collect("VA", lambda u: explicit.encode(), 2026)
        self.assertEqual("withdrawn", withdrawn["status"])
        self.assertFalse(withdrawn.get("review_reason"))
        store = Store()
        for page in (data, explicit, explicit):
            trial.collect("VA", store, now=datetime(2026, 12, 22, tzinfo=timezone.utc),
                          fetch=lambda url, data=None: page.encode())
        original, = store.notices.values()
        self.assertEqual([], store.review)
        self.assertEqual(("withdrawn", 2), (original["status"], original["revision"]))
        with self.assertRaisesRegex(ValueError, "Truncated"):
            portals.collect("VA", lambda u: data.partition("</tbody>")[0].encode(), 2026)

    def test_va_distinct_reported_addresses_separate_rows_but_counts_do_not(self):
        header = "".join(f"<th>{s}</th>" for s in east.VA_FIELDS)
        row = ("<tr><td>Example<br>10 Main St</td><td>11/12/2026</td><td>02/01/2027</td>"
               "<td>82</td><td>Example, VA</td><td>Contact</td><td>Closure</td><td>No</td></tr>")
        def collect_rows(rows):
            doc = f'<table id="warn-notice-table"><tr>{header}</tr><tbody>{rows}</tbody></table></html>'
            store = Store()
            trial.collect("VA", store, now=datetime(2026, 12, 22, tzinfo=timezone.utc),
                          fetch=lambda url, data=None: doc.encode())
            return store

        rows = row + row.replace("10 Main", "11 Main")
        baseline = collect_rows(rows)
        self.assertEqual([], baseline.review)
        self.assertEqual({"10 Main St", "11 Main St"},
                         {entry["reported_address"] for entry in baseline.notices.values()})
        self.assertTrue(all(entry["address"] is None for entry in baseline.notices.values()))
        conflict = collect_rows(rows + row.replace("82", "81"))
        self.assertEqual(2, len(conflict.review))
        retained, = conflict.notices.values()
        self.assertEqual("11 Main St", retained["reported_address"])

    def _pa(self, count, address="Market St", truncated=False):
        page = b'<a href="/agencies/dli/programs-services/workforce-development-home/warn-requirements/warn-notices">List</a>'
        listing = f'''<h2>2026</h2><h2>December</h2><div id="a-one" class="cmp-accordion__item">
        <h3>Factory</h3><div class="text">{address} COUNTY: Lancaster # AFFECTED: {count}
        EFFECTIVE DATE: beginning 2/15/2027; ending 4/14/2027 CLOSURE OR LAYOFF: Closing</div></div>'''
        if not truncated:
            listing += "</html>"
        return portals.collect("PA", lambda u: listing.encode() if u.endswith("warn-notices") else page, 2026)[0]

    def test_pa_month_and_site_counts(self):
        row = self._pa("104")
        self.assertEqual("2026-12", row["report_period"])
        self.assertIsNone(row["notice_date"])
        self.assertEqual(104, row["employees_affected"])
        self.assertEqual(("2027-02-15", "2027-04-14"), (row["effective_date"], row["effective_end"]))
        qualified = self._pa("86 Nationwide (39 residents)")
        self.assertIsNone(qualified["employees_affected"])
        self.assertTrue(qualified["review_reason"])
        self.assertTrue(self._pa("90", "UPDATED TO REVISE NUMBER Market St")["review_reason"])
        with self.assertRaisesRegex(ValueError, "Truncated"):
            self._pa("104", truncated=True)


class OtherTests(unittest.TestCase):
    def test_employ_oklahoma_count_and_key_check(self):
        data = {"headers": other.OK_HEADERS, "total": 1,
                "rows": [["ref", "Example", "Town", "12345", "Regional", "12/1/2026", "Plant Closing"]]}
        fetch = lambda u: json.dumps(data).encode()
        row, = portals.collect("OK", fetch, 2026)
        self.assertIsNone(row["employees_affected"])
        self.assertIsNone(row["city"])
        self.assertEqual("Town", row["reported_city"])
        data["total"] = 2
        with self.assertRaises(ValueError):
            portals.collect("OK", fetch, 2026)
        data["rows"] *= 2
        with self.assertRaises(ValueError):
            portals.collect("OK", fetch, 2026)

    def test_oh_saved_file_with_preamble(self):
        data = as_csv([["Monthly report"], ["Company", "Date Received", "City/County",
                                           "Potential Number Affected", "Layoff Date(s)", "Notice ID"],
                       ["Sample", "06/04/2026", "Town", "120", "07/01/2026", "OH65"]])
        row, = portals.collect("OH", lambda u: data, 2026)
        self.assertEqual(("OH65", "2026-06-04", 120), (row["source_notice_number"], row["received_date"],
                                                      row["potential_count"]))
        self.assertIsNone(row["employees_affected"])
        with self.assertRaises(ValueError):
            portals.collect("OH", lambda u: data.replace(b"Company", b"Contact"), 2026)

    def test_mi_saved_json_requires_complete_listing(self):
        listing = {"Count": 1, "Results": [{"Html": '''<div class="search-results__section-content">
            <a href="/example.pdf">Sample</a><p>Number of jobs impacted: 75<br>County: Sample</p>
            <p>Layoff date: 5/12/2026</p></div>'''}]}
        row, = portals.collect("MI", lambda u: json.dumps(listing).encode(), 2026)
        self.assertEqual(("Sample", "2026-05-12", 75), (row["company"], row["effective_date"], row["employees_affected"]))
        listing["Count"] = 2
        with self.assertRaises(ValueError):
            portals.collect("MI", lambda u: json.dumps(listing).encode(), 2026)


if __name__ == "__main__":
    unittest.main()
