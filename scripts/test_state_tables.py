"""Synthetic HTML contracts for local collectors. No request leaves this process."""

from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lambda" / "ingest"))
import collection
from states import tables, trial


HEADERS = {
    "AK": "Company|Location|Notice Date|Layoff Date|Employees Affected|Notes",
    "GA": "GA WARN ID|Company Name|Submitted Date|Total Number of Affected Employees|",
    "IN": "Company|City|Affected Workers|Notice Date|LO/CL Date|NAICS|Description of Work/Industry|Notice Type|",
    "MD": "Notice Date|NAICS Code|Company|Location|Local Area|Total Employees|Effective Date|Type",
    "MO": "Received|Title|Industry|Location(s)|County|Region|Type|Layoff date(s)|# affected|Notes",
    "NE": "Date|Company|Jobs Affected|Location",
    "OR": "Track #|Notification Date|Layoff Type|Count|Employer|City|NoticeLink",
    "SD": "Company|Location|Date Received|Employees Affected",
    "TN": "Date of Posting|Company|County|Affected Workers|Closure/Layoff Date|Notice/Type",
    "UT": "Date of Notice|Company Name|Location|Affected Workers",
    "WI": ("Company|City|Affected Workers (Change)|Notice Received|Original Notice Type / Update Type|"
           "Layoff Begin Date|NAICS Description|County|Workforce Development Area"),
}


def agency_table(code, *rows, attrs=""):
    def row(values, tag):
        return "<tr>" + "".join(f"<{tag}>{v}</{tag}>" for v in values) + "</tr>"
    header = row(HEADERS[code].split("|"), "th")
    return f"<table{attrs}>{header}" + "".join(row(r, "td") for r in rows) + "</table>"


def page(body):
    return f'<html><head><meta charset="UTF-8"></head><body>{body}</body></html>'.encode()


def link(href, name="Sample Inc."):
    return f'<a href="{href}">{name}</a>'


def parse(code, body, year=2026):
    def get(url):
        if url != tables.URLS[code]:
            raise AssertionError("Unexpected secondary request")
        return page(body)
    return tables.collect(code, get, year)


class ListTests(unittest.TestCase):
    def test_registration_and_no_data_are_not_success(self):
        self.assertEqual({"AK", "GA", "HI", "IN", "MD", "MO", "NE", "OR", "SD", "TN", "UT", "WI", "WV"},
                         set(tables.URLS))
        self.assertEqual({"HI", "MO", "TN"}, tables.OFFLINE_ONLY)
        for code in tables.URLS:
            with self.subTest(code=code):
                with self.assertRaises(ValueError):
                    parse(code, "<h1>Maintenance</h1>")
                with self.assertRaises(ValueError):
                    tables.collect(code, lambda _: b"<table><tr><td>unclosed</td></tr>", 2026)

    def test_alaska_postmark_and_qualified_count(self):
        doc = agency_table("AK", [""], [link("/RR/notices/first.pdf?q=26"), "Anchorage", "6/7/26",
                                        "10/04/26", "1 Alaska Worker", "Closure; permanent"],
                           ["Other Co", "North Slope", "9/30/26*", "4/2/27 to 5/1/27", "Up to 300", ""])
        item, starred = parse("AK", doc)
        self.assertEqual("Closure", item["notice_type"])
        self.assertEqual("permanent", item["layoff_type"])
        self.assertEqual(1, item["employees_affected"])
        self.assertEqual("https://jobs.alaska.gov/RR/notices/first.pdf?q=26", item["source_url"])
        self.assertEqual("2026-09-30", starred["postmark_date"])
        self.assertEqual("Up to 300", starred["reported_count"])
        for field in ("notice_date", "effective_date", "employees_affected", "city"):
            self.assertIsNone(starred[field])
        with self.assertRaises(ValueError):
            parse("AK", doc.replace("Employees Affected", "Position Count"))
        with self.assertRaises(ValueError):
            parse("AK", doc.replace("6/7/26", "2/31/26"))
        with self.assertRaises(ValueError):
            parse("AK", doc.replace("/RR/notices/", "https://attacker.invalid/"))

    def test_south_dakota_national_counts_and_locations(self):
        doc = agency_table("SD", ["Sample", "Nationwide", "7/1/26", "173 (nationwide)"],
                           ["Second", "n/a", "6/30/26", "2 (South Dakota)"],
                           ["Third", "Rapid City", "6/18/26", "324 (11 reside in South Dakota)"],
                           ["Fourth", "South Dakota", "5/1/26", "1-5"])
        nationwide, local, residents, estimate = parse("SD", doc)
        self.assertIsNone(nationwide["city"])
        self.assertIsNone(nationwide["employees_affected"])
        self.assertEqual(173, nationwide["national_count"])
        self.assertIsNone(local["city"])
        self.assertEqual(2, local["employees_affected"])
        self.assertEqual(11, residents["resident_count"])
        self.assertIsNone(residents["employees_affected"])
        self.assertEqual("1-5", estimate["reported_count"])
        self.assertIsNone(estimate["employees_affected"])

    def test_south_dakota_group_one_document_and_reject_conflicting_counts(self):
        employer = link("warn_notices/sample.pdf")
        first = [employer, "Mitchell", "7/1/26", "10"]
        second = [employer, "Aberdeen", "7/1/26", "20"]
        item, = parse("SD", agency_table("SD", first, second, first))
        self.assertEqual(30, item["employees_affected"])
        self.assertEqual(2, len(item["worksites"]))
        self.assertIsNone(item["city"])
        with self.assertRaises(ValueError):
            parse("SD", agency_table("SD", first, [*first[:3], "11"]))

    def test_nebraska_demands_warn_context_and_preserves_fraction(self):
        title = "<p><strong>WARN Notices received by the State of Nebraska</strong></p>"
        doc = agency_table("NE", ["12/1/26", link("/webdocs/getfile/a"), "1,200", "Lincoln"],
                           ["12/3/26", "Example", "141.5", "Remote"])
        first, second = parse("NE", title + doc)
        self.assertEqual("2026-12-01", first["received_date"])
        self.assertEqual(1200, first["employees_affected"])
        self.assertIsNone(second["employees_affected"])
        self.assertEqual("141.5", second["reported_count"])
        self.assertIsNone(second["city"])
        with self.assertRaises(ValueError):
            parse("NE", title + "<h3>All layoff and closure events</h3>" + doc)

    def test_indiana_current_and_previous_year_including_amendment(self):
        doc = agency_table("IN", ["One Ltd", "Muncie", "123", "1/2/26", "3/1/26", "12", "Test", "CL",
                                  link("/dwd/files/test one.pdf", "")],
                           ["Two Revised (12/8/25)", "Gary", "8", "11/5/25", "1/1/26 – 1/3/26", "11", "", "LO", ""],
                           ["Archive", "Gary", "20", "1/5/2022", "3/6/22", "", "", "LO", ""])
        current, prior = parse("IN", doc)
        self.assertEqual("Closure", current["notice_type"])
        self.assertIn("test%20one.pdf", current["source_url"])
        self.assertEqual("Two", prior["company"])
        self.assertEqual("Layoff", prior["notice_type"])
        self.assertEqual("2025-12-08", prior["processed_date"])
        self.assertIsNone(prior["effective_date"])
        self.assertEqual("1/1/26 – 1/3/26", prior["effective_date_text"])
        with self.assertRaises(ValueError):
            parse("IN", doc.replace("1/2/26", "N/A"))

    def test_maryland_retains_mixed_source_classification(self):
        first = ["01/08/26", "121", "Sample", "Test location", "Anne County", "5 (Remote workers in MD)",
                 "02/12/26 - 03/10/26", "Mass Layoff"]
        doc = agency_table("MD", first, [*first[:6], "1/3/26-12/8/25", "Plant Closure"])
        doc = doc.replace("Total Employees", "Total<br>Employees")
        a, b = parse("MD", "<h3>WARN / ESA / Other Dislocations Log</h3>" + doc)
        self.assertEqual("unconfirmed", a["classification"])
        self.assertEqual("unconfirmed", b["classification"])
        self.assertEqual(5, a["employees_affected"])
        self.assertEqual("2026-02-12", a["effective_date"])
        self.assertIsNone(b["effective_date"])
        self.assertIsNone(b["city"])
        with self.assertRaises(ValueError):
            parse("MD", "<h3>Other program</h3>" + doc)

    def test_utah_revision_on_same_date_and_year_guard(self):
        doc = "<h2>2026</h2>" + agency_table(
            "UT", ["01/04/26", "Sample", "Ogden", "99"], ["01/04/26 Updated", "Sample (Amended)", "Ogden", "101 Revised"],
            ["01/05/26", "Sample", "State of Utah", "4"])
        previous = "<h2>2025</h2>" + agency_table("UT", ["11/05/25", "Sample", "Provo", "9"])
        revised, distinct, old = parse("UT", doc + previous)
        self.assertTrue(revised["amended"])
        self.assertEqual("Sample", revised["company"])
        self.assertEqual(101, revised["employees_affected"])
        self.assertIsNone(distinct["city"])
        self.assertEqual("2025-11-05", old["notice_date"])
        with self.assertRaises(ValueError):
            parse("UT", previous)
        with self.assertRaises(ValueError):
            parse("UT", doc.replace("01/04/26", "01/04/25"))

    def test_annual_offline_reports(self):
        mo = agency_table("MO", ["12/01/26", link("/warn-notice/sample"), "Test", "Kansas City", "Jackson",
                                 "West", "Closing", "1/1/27, 2/15/27", "123", "Date updated: 12/4/26"])
        case, = parse("MO", mo)
        self.assertEqual("2026-12-01", case["received_date"])
        self.assertEqual("2026-12-04", case["updated_date"])
        self.assertEqual(["2027-01-01", "2027-02-15"], case["effective_dates"])
        self.assertIsNone(case["effective_date"])
        with self.assertRaises(ValueError):
            parse("MO", mo + '<a rel="next">Next</a>')
        tn = "<h2>2026 WARN Notices</h2>" + agency_table("TN", ["6/1/26", "Sample", "Knox", "37",
                                                              "7-15-2026", "#202500001"])
        case, = parse("TN", tn)
        self.assertEqual("Knox", case["county"])
        self.assertIsNone(case["city"])
        self.assertEqual("2026-06-01", case["posted_date"])
        self.assertEqual("202500001", case["source_notice_number"])
        self.assertEqual("2026-07-15", case["effective_date"])
        with self.assertRaises(ValueError):
            parse("TN", tn, year=2027)

    def test_missouri_totals_and_explicit_withdrawals(self):
        mo = agency_table("MO", ["07/28/2026", "Sample", "Industry", "Location", "County", "Area",
                                 "Furlough", "10/05/2026", "16", "Notice rescinded."],
                          ["09/11/2026", "Other", "", "", "", "Statewide", "Closing", "", "20", ""])
        footer = '<tr><td colspan="8">Total:</td><td>36</td><td></td></tr>'
        report = mo.replace("</table>", footer + "</table>")
        withdrawn, other = parse("MO", report)
        self.assertEqual("withdrawn", withdrawn["status"])
        self.assertEqual("2026-10-05", withdrawn["effective_date"])
        self.assertIsNone(other["city"])
        with self.assertRaises(ValueError):
            parse("MO", report.replace(">36<", ">35<"))
        with self.assertRaises(ValueError):
            parse("MO", report, year=2025)

    def test_missouri_revision_preserves_received_label_and_contributes_to_total(self):
        rows = agency_table(
            "MO", ["10/05/2026 rev", "Sample", "Retail", "East", "Central", "South", "Closing",
                   "09/11/2026<br>01/01/2027", "19", ""],
            ["10/08/2026", "Second", "Services", "West", "Central", "", "Layoff",
             "On or after 12/01/2026", "12", ""])
        report = rows.replace("</table>", '<tr><td colspan="8">Total:</td><td>31</td></tr></table>')
        revision, ordinary = parse("MO", report)
        self.assertEqual(("2026-10-05", "10/05/2026 rev"),
                         (revision["received_date"], revision["source_received_text"]))
        self.assertTrue(revision["review_reason"])
        self.assertEqual(["2026-09-11", "2027-01-01"], revision["effective_dates"])
        self.assertEqual("Retail", revision["industry"])
        self.assertIsNone(revision["effective_date"])
        self.assertIsNone(ordinary.get("review_reason"))
        self.assertIsNone(ordinary["effective_date"])
        self.assertEqual("On or after 12/01/2026", ordinary["effective_date_text"])
        for changed in (report.replace("2026 rev", "2026 tentative"), report.replace(">31<", ">12<"),
                        report.replace(">19<", "><").replace(">31<", ">12<")):
            with self.assertRaises(ValueError):
                parse("MO", changed)

    def test_tennessee_multiple_dates_and_conditional_notice(self):
        tn = "<h2>2026 WARN Notices</h2>" + agency_table(
            "TN", ["12/8/2026", "Sample", "Monroe", "177", "12-8-2026, 12-22-2026 and 2-1-2027", "#202600017"],
            ["12/1/2026", "Sample", "Monroe", "177", "Conditional", "#202600015"])
        phases, conditional = parse("TN", tn)
        self.assertIsNone(phases["effective_date"])
        self.assertIn("2-1-2027", phases["effective_date_text"])
        self.assertIsNone(phases.get("review_reason"))
        self.assertIsNone(conditional["effective_date"])
        self.assertEqual("Conditional", conditional["effective_date_text"])
        self.assertTrue(conditional["review_reason"])
        self.assertNotEqual(phases["source_notice_number"], conditional["source_notice_number"])

    def test_tennessee_keeps_explicit_year_and_does_not_promote_a_conditional_date(self):
        report = "<h3>2026 WARN Notices</h3>" + agency_table(
            "TN", ["11/9/26", "Sample", "East", "23", "12-17-2027", "#202600111"],
            ["11/8/26", "Other", "Central", "5", "Conditional - 01/02/2027", "#202600110"])
        ordinary, uncertain = parse("TN", report)
        self.assertEqual("12-17-2027", ordinary["effective_date_text"])
        self.assertEqual("2027-12-17", ordinary["effective_date"])
        self.assertIsNone(ordinary["notice_date"])
        self.assertIsNone(uncertain["effective_date"])
        self.assertTrue(uncertain["review_reason"])


def georgia_page(*, action="gv_datatables_data", post_url="https://www.tcsg.edu/wp-admin/admin-ajax.php"):
    settings = {"action": action, "view_id": 10, "post_id": 20, "nonce": "not-a-credential",
                "shortcode_atts": {"id": 10, "detail": None}}
    config = {"ajax": {"url": post_url, "type": "POST", "data": settings},
              "lengthMenu": [[10, 25, 50, -1], [10, 25, 50, "All"]],
              "columns": [{"name": f"field_{i}"} for i in range(5)]}
    return page(agency_table("GA", attrs=' class="gv-datatables" data-viewid="10"')
                + f"<script>const config = {json.dumps(config)};</script>")


def oregon_page(current, last, keys):
    def ore_link(page_number):
        return f' href="/Layoff/warn?page={page_number}"' if current < last else ""
    rows = [[str(key), "12/25/2026 12:00:00 AM", "Permanent closure", "11" if key != 1 else "",
             "Sample", "City, WA", link(f"/Layoff/WARN/UploadIndex/{key}", "")] for key in keys]
    return page(agency_table("OR", *rows)
                + f'<ul class="pagination"><li class="active">{current}</li>'
                + f'<li><a rel="next"{ore_link(current + 1)}>next</a></li>'
                + f'<li class="PagedList-skipToLast"><a{ore_link(last)}>last</a></li></ul>')


class LinkedTableTests(unittest.TestCase):
    def test_georgia_uses_public_all_and_validates_counts_and_ids(self):
        first = [link("/warn-public-view/entry/123/", "GA202600001"), "One &amp; Two", "December 9, 2026", "300", ""]
        second = {"0": link("/warn-public-view/entry/234/", "GA202600002"), "1": "Other", "2": "March 1, 2026",
                  "3": None, "4": "", "gv_marker": [{"ignored": "map metadata"}]}
        response = {"recordsTotal": 2, "recordsFiltered": 2, "data": [first, second]}
        calls = []

        def get(url, *, data=None):
            calls.append(url)
            if data is None:
                self.assertEqual(url, tables.URLS["GA"])
                return georgia_page()
            self.assertIn(url, tables.POST_URLS["GA"])
            self.assertEqual("gv_datatables_data", data["action"])
            self.assertEqual("-1", data["length"])
            self.assertEqual("10", data["shortcode_atts[id]"])
            return json.dumps(response).encode()

        a, b = tables.collect("GA", get, 2026)
        self.assertEqual(2, len(calls))
        self.assertEqual("GA202600001", a["source_notice_number"])
        self.assertEqual("One & Two", a["company"])
        self.assertEqual("2026-12-09", a["received_date"])
        self.assertEqual(300, a["employees_affected"])
        self.assertNotIn("gv_marker", b)
        self.assertIsNone(b["employees_affected"])
        response["recordsTotal"] = 3
        with self.assertRaises(ValueError):
            tables.collect("GA", get, 2026)
        response.update(recordsTotal=2, data=[first, first])
        with self.assertRaises(ValueError):
            tables.collect("GA", get, 2026)

    def test_georgia_rejects_page_provided_endpoint_or_action_before_post(self):
        for payload in (georgia_page(post_url="https://invalid.example/"), georgia_page(action="other")):
            with self.assertRaises(ValueError):
                tables.collect("GA", lambda _: payload, 2026)

    def test_oregon_joins_every_page_and_uses_track_ids(self):
        pages = {tables.URLS["OR"]: oregon_page(1, 2, range(1, 21)),
                 "https://ccwd.hecc.oregon.gov/Layoff/warn?page=2": oregon_page(2, 2, [21, 22])}
        rows = tables.collect("OR", pages.__getitem__, 2026)
        self.assertEqual(22, len(rows))
        self.assertEqual("22", rows[-1]["source_notice_number"])
        self.assertIsNone(rows[0]["employees_affected"])
        self.assertEqual("City, WA", rows[0]["city"])
        self.assertTrue(rows[0]["source_url"].endswith("/UploadIndex/1"))

    def test_oregon_incomplete_duplicate_missing_or_changed_continuation(self):
        normal = oregon_page(1, 2, range(1, 21))
        for start, second in (
            (oregon_page(1, 2, [1]), oregon_page(2, 2, [2])),
            (normal, oregon_page(2, 2, [20])),
            (normal, oregon_page(3, 3, [21])),
            (normal, oregon_page(2, 3, range(21, 41))),
            (normal.replace(b"/Layoff/warn?page=2", b"https://invalid.example/page"), oregon_page(2, 2, [21])),
        ):
            with self.assertRaises(ValueError):
                tables.collect("OR", lambda url: start if url == tables.URLS["OR"] else second, 2026)

    def test_wisconsin_updates_change_totals_and_rescind_same_filing(self):
        header = "<h1>2026 Layoff Notices and Updates Filed with DWD</h1>"
        source = [link("/files/base.pdf", "Sample Inc."), "Madison", "100", "1/4/2026", "CL", "4/1/2026",
                  "Example", "Dane", "Region"]
        update = [link("/files/new.pdf", "UPDATE 1 - Sample Inc."), "Madison", "120 (+20)", "2/1/2026",
                  "AW, LS", "4/20/2026", "Example", "Dane", "Region"]
        cancel = [link("/files/cancel.pdf", "UPDATE 2 - Sample Inc."), "Madison", "0 (-120)", "3/1/2026",
                  "RN", "Unknown", "Example", "Dane", "Region"]
        initial, = parse("WI", header + agency_table("WI", source))
        revised, = parse("WI", header + agency_table("WI", source, update))
        final, = parse("WI", header + agency_table("WI", source, update, cancel))
        self.assertEqual(120, revised["employees_affected"])
        self.assertEqual("2026-04-20", revised["effective_date"])
        self.assertEqual("2026-01-04", revised["received_date"])
        self.assertEqual("2026-02-01", revised["updated_date"])
        self.assertEqual("Closure", revised["notice_type"])
        self.assertEqual(initial["key"], final["key"])
        self.assertEqual("withdrawn", final["status"])
        self.assertTrue(final["source_url"].endswith("/cancel.pdf"))
        with self.assertRaises(ValueError):
            parse("WI", header + agency_table("WI", source, cancel))
        update[1] = "Milwaukee"
        with self.assertRaises(ValueError):
            parse("WI", header + agency_table("WI", source, update))

    def test_wisconsin_document_sites_auxiliary_table_and_residuals(self):
        original = [link("/pdf/first.pdf"), "Madison", "20", "7/2/26", "WR", "Unknown", "", "Dane", ""]
        another = [original[0], "Milwaukee", "15", *original[3:7], "Milwaukee", ""]
        other = "<table><tr><th>Company</th><th>Reason for Update</th></tr></table>"
        doc = "<h1>2026 Layoff Notices</h1>" + agency_table("WI", original, another) + other
        filing, = parse("WI", doc)
        self.assertEqual(35, filing["employees_affected"])
        self.assertEqual(2, len(filing["worksites"]))
        self.assertIsNone(filing["city"])
        self.assertIsNone(filing["effective_date"])
        with self.assertRaises(ValueError):
            parse("WI", doc, year=2027)

    def test_wisconsin_missing_indexed_update_cannot_undo_a_withdrawal(self):
        def reference(month, target, reason):
            return (f'<h2 id="{month}">{month}</h2><table><tr><th>Company</th><th>Reason for Update</th></tr>'
                    f'<tr><td>{link(target)}</td><td>{reason}</td></tr></table>')

        # The secondary index can use a different reason from the actual
        # update. Only the full update row can establish withdrawal or count.
        header = ("<h1>2026 Layoff Notices</h1>" + reference("march", "#january", "AW")
                  + reference("february", "/dislocatedworker/layoff-notices/#january", "LS")
                  + '<h2 id="january">January</h2>')
        source = [link("/files/base.pdf"), "Madison", "100", "1/2/2026", "CL", "4/1/2026", "", "Dane", ""]
        correction = [link("/files/new.pdf", "UPDATE 1 - Sample Inc."), "Madison", "80 (-20)", "2/2/2026",
                      "AW", "4/1/2026", "", "Dane", ""]
        withdrawal = [link("/files/end.pdf", "UPDATE 2 - Sample Inc."), "Madison", "0 (-80)", "3/1/2026",
                      "RN", "Unknown", "", "Dane", ""]
        complete = header + agency_table("WI", source, correction, withdrawal)
        incomplete = header + agency_table("WI", source, correction)
        store = collection.Store()

        def check(body, day):
            trial.collect("WI", store, now=datetime(2026, 3, day, tzinfo=timezone.utc),
                          fetch=lambda url, data=None: page(body))

        check(complete, 2)
        saved = store.checkpoints["WI"]
        check(complete, 3)
        self.assertEqual(0, store.health["WI"]["failures"])
        check(incomplete, 4)
        self.assertEqual(1, store.health["WI"]["failures"])
        self.assertEqual(saved, store.checkpoints["WI"])
        check(complete, 5)
        self.assertEqual(0, store.health["WI"]["failures"])
        retained, = store.notices.values()
        self.assertEqual(("withdrawn", 0, 1),
                         (retained["status"], retained["employees_affected"], retained["revision"]))
        for broken in (complete.replace("#january", "#february"),
                       complete.replace("Sample Inc.</a></td><td>LS", "Other Inc.</a></td><td>LS"),
                       complete.replace("/layoff-notices/", "/layoff-notices/2025/")):
            with self.assertRaises(ValueError):
                parse("WI", broken)

    def test_hawaii_only_approved_summary_fields(self):
        url = "https://labor.hawaii.gov/wdd/warn-notices/warn-notice-sample/"
        html = (f'<link rel="canonical" href="{url}"><h1>WARN Notice – Sample Permanent Closure</h1>'
                '<h2>Date Department Received WARN</h2><p>November 2, 2026</p>'
                '<h2>Date of Closure or When Employees Will Be Affected</h2><ul><li>Date of closing: January 8, 2027</li></ul>'
                '<h2>Number of Affected Employees (Total)</h2><ul><li>Number affected nationwide: 300</li>'
                '<li>Hawaii-based employees affected: 7</li></ul>'
                '<h2>Company/Employer Information</h2><ul><li>Legal Employer: Sample</li><li>Contact Person: confidential</li></ul>')
        first, = parse("HI", html)
        self.assertEqual("Sample", first["company"])
        self.assertNotIn("confidential", json.dumps(first))
        self.assertEqual("2027-01-08", first["effective_date"])
        self.assertEqual("2026-11-02", first["received_date"])
        self.assertEqual("Closure", first["notice_type"])
        self.assertEqual("Permanent", first["layoff_type"])
        self.assertEqual(7, first["employees_affected"])
        absent, = parse("HI", html.replace("Hawaii-based employees affected: 7", "Total employees statewide: 200"))
        self.assertIsNone(absent["employees_affected"])
        bundle = (f'<article data-source-url="{url}">{html}</article>'
                  f'<article data-source-url="{url.replace("sample", "other")}">{html}</article>')
        self.assertEqual(2, len(parse("HI", bundle)))
        with self.assertRaises(ValueError):
            parse("HI", bundle.replace("warn-notice-other", "warn-notice-sample"))
        with self.assertRaises(ValueError):
            parse("HI", html.replace("Legal Employer:", "Contact:"))

    def test_west_virginia_index_filters_supplements_and_duplicates(self):
        body = ('<details><summary>2026 WARN Listings</summary>'
                + link("/wp-content/uploads/2026/01/first.pdf", "Example WARN 1-2-26")
                + link("/wp-content/uploads/2026/02/another.pdf", "Example WARN 1-2-26")
                + link("/wp-content/uploads/2026/04/update.pdf", "Example_Supplemental_WARN_4_1_26")
                + link("/wp-content/uploads/2026/05/second.pdf", "Other WARN 05-2026")
                + "</details>")
        first, second = parse("WV", body)
        self.assertEqual("Example", first["company"])
        self.assertEqual("2026-01-02", first["document_date"])
        self.assertEqual(1, len(first["alternate_documents"]))
        self.assertIsNone(first["notice_date"])
        self.assertEqual("index_only", first["classification"])
        self.assertEqual("2026-05", second["report_period"])
        self.assertIsNone(second["employees_affected"])
        with self.assertRaises(ValueError):
            parse("WV", body.replace("2026 WARN Listings", "2025 WARN Listings"))
        with self.assertRaises(ValueError):
            parse("WV", body.replace("first.pdf", "unknown.zip"))


if __name__ == "__main__":
    unittest.main()
