"""Local export tests using synthetic layouts and the reviewed Alabama spelling. No network or AWS."""

import datetime as dt
from io import BytesIO
import json
from pathlib import Path
import sys
import unittest
from urllib.parse import urljoin
from zipfile import ZipFile

from openpyxl import Workbook

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lambda" / "ingest"))
from collection import Store
import state_feeds
from states import sheets
from states.sheets import exports


def workbook(tabs):
    book = Workbook()
    book.remove(book.active)
    for name, rows in tabs.items():
        tab = book.create_sheet(name)
        for row in rows:
            tab.append(row)
    data = BytesIO()
    book.save(data)
    book.close()
    return data.getvalue()


def report(code, label, path, data):
    return {
        sheets.URLS[code]: f'<a href="{path}">{label}</a>'.encode(),
        urljoin(sheets.URLS[code], path): data,
    }


def collect(code, data, year=2026):
    requests = data if isinstance(data, dict) else {sheets.URLS[code]: data}
    return sheets.collect(code, requests.__getitem__, year)


def tr(values, tag="td"):
    return "<tr>" + "".join(f"<{tag}>{value}</{tag}>" for value in values) + "</tr>"


def html(rows):
    return ("<html><body><table>" + "".join(rows) + "</table></body></html>").encode()


def wa_page(index, dates):
    header = ["Company", "Location", "Layoff Start Date", "# of Workers", "Closure Layoff",
              "Type of Layoff", "Received Date", "Notice"]
    pager = (f"<table><tr><td><span>{index}</span>"
             f"""<a href="javascript:__doPostBack('ucPSW$gvMain','Page${index + 1}')">Next</a>"""
             "</td></tr></table>")
    rows = [tr([pager]), tr(header, "th")]
    for i, day in enumerate(dates):
        rows.append(tr([f"Example {i}", "Seattle and Spokane", "01/01/2027", "50", "Closure", "Permanent",
                        day, '<a href="/private.pdf">Notice</a>']))
    return ('<html><input type="hidden" name="__VIEWSTATE" value="x">'
            '<input type="hidden" name="__EVENTVALIDATION" value="y">'
            '<input type="hidden" name="ignored" value="other">'
            '<table id="ucPSW_gvMain">' + "".join(rows) + '</table></html>').encode()


class Exports(unittest.TestCase):
    al = b'AL202600001,Closure,01/20/2026,04/01/2026,"Example, Co",Auburn,122,3100\n'
    al_sites = (
        b'AL202500012,Layoff,10/24/2025,11/01/2025,"East Coast Migrant Head Start",Semmes,10,1493\n'
        b'AL202500012,Layoff,10/24/2025,11/01/2025,"East Coast Migrant Head Start",Steele,10,1493\n'
        b'AL202500012,Layoff,10/24/2025,11/01/2025,"East Coast Migrant Head Start Project",Loxley,10,1493\n'
    )
    fl_header = ["Warn Number", "LWDB", "Company Name", "Address 1", "Address 2", "City", "State",
                 "Zip", "County", "State Notification Date", "Layoff Begin Date", "Layoff End Date",
                 "Affected Employees", "Industry"]
    fl_row = ["W-1130", "9", "Example", "1 Test St", "", "Miami", "FL", "33101", "Dade",
              "02/01/2026", "04/01/2026", "04/10/2026", "105", "Trade"]
    tx = {
        "notice_date": "2026-01-01T00:00:00.000", "wfdd_received_date": "2026-01-10T00:00:00.000",
        "layoff_date": "2026-04-01T00:00:00.000", "total_layoff_number": "1,234", "job_site_name": "Example",
        "county_name": "Travis", "city_name": "Austin",
    }

    def test_alabama_headerless_daily_csv_once_no_html(self):
        calls = []

        def get(url):
            calls.append(url)
            return self.al * 2 + self.al.replace(b"01/20/2026", b"01/20/2024")

        row, = sheets.collect("AL", get, 2026)
        self.assertEqual([exports.AL_CSV], calls)
        self.assertEqual("AL202600001", row["source_notice_number"])
        self.assertEqual("Example, Co", row["company"])
        self.assertEqual("Closure", row["notice_type"])
        self.assertEqual("2026-04-01", row["effective_date"])
        self.assertEqual(122, row["employees_affected"])

    def test_alabama_shared_number_never_sums_a_repeated_total(self):
        data = self.al + self.al.replace(b"Auburn", b"Mobile")
        row, = collect("AL", {exports.AL_CSV: data})
        self.assertIsNone(row["employees_affected"])
        self.assertIsNone(row["city"])
        self.assertEqual({"Auburn", "Mobile"}, {site["city"] for site in row["worksites"]})

    def test_alabama_reviewed_sites_preserve_exact_reported_labels(self):
        row, = collect("AL", {exports.AL_CSV: self.al_sites})
        reverse = b"".join(reversed(self.al_sites.splitlines(keepends=True)))
        self.assertEqual([row], collect("AL", {exports.AL_CSV: reverse}))
        self.assertNotIn("review_reason", row)
        self.assertIsNone(row["employees_affected"])
        self.assertIsNone(row["city"])
        short = "East Coast Migrant Head Start"
        self.assertEqual(short + " Project", row["company"])
        self.assertEqual({"Semmes": short, "Steele": short, "Loxley": short + " Project"},
                         {s["city"]: s["source_company_text"] for s in row["worksites"]})
        self.assertEqual([10, 10, 10], [s["employees_affected"] for s in row["worksites"]])

    def test_alabama_unreviewed_name_variants_stay_on_hold(self):
        for old, new in [(b"AL202500012", b"AL202500013"), (b"1493", b"1494"),
                         (b"Steele", b"Mobile"), (b" Project", b" Services"), (b",10,", b",12,"),
                         (b"11/01/2025", b"12/01/2025"), (b"10/24/2025", b"10/21/2025"),
                         (b"Layoff", b"Closure")]:
            with self.subTest(field=old):
                rows = collect("AL", {exports.AL_CSV: self.al_sites.replace(old, new)})
                self.assertEqual(3, len(rows))
                self.assertTrue(all(r["review_reason"] for r in rows))

    def test_alabama_rejects_wrong_shape_and_incomplete_documents(self):
        for data in (self.al.rstrip(), self.al.replace(b"122,", b""), b"Maintenance\n",
                     self.al.replace(b"Closure", b"Unexpected"), self.al.replace(b"AL2026", b"N/A")):
            with self.subTest(data=data), self.assertRaises(ValueError):
                collect("AL", {exports.AL_CSV: data})

    def florida(self, contents):
        def get(url, *, data):
            self.assertEqual(sheets.URLS["FL"], url)
            self.assertEqual("export", data["appForm"])
            self.assertEqual("2025-01-01", data["StateNotificationStartDate"])
            self.assertEqual("2026-12-31", data["StateNotificationEndDate"])
            return contents
        return sheets.collect("FL", get, 2026)

    def test_florida_groups_confident_sites_and_preserves_end(self):
        other = self.fl_row.copy()
        other[3] = "2 Test St"
        other[12] = "67"
        row, = self.florida(html([tr(self.fl_header), tr(self.fl_row), tr(other), tr(other)]))
        self.assertEqual("W-1130", row["source_notice_number"])
        self.assertEqual("2026-02-01", row["received_date"])
        self.assertEqual("2026-04-10", row["effective_end_date"])
        self.assertIsNone(row["employees_affected"])
        self.assertEqual({105, 67}, {s["employees_affected"] for s in row["worksites"]})

    def test_florida_ambiguous_employer_conflicting_counts_and_reversed_dates(self):
        for index, replacement in [(2, "Other"), (12, "15"), (11, "02/10/2026")]:
            other = self.fl_row.copy()
            other[index] = replacement
            rows = self.florida(html([tr(self.fl_header), tr(self.fl_row), tr(other)]))
            self.assertTrue(all(row["review_reason"] for row in rows))

    def test_florida_non_city_labels_survive_grouping(self):
        multiple = self.fl_row.copy()
        multiple[5] = multiple[8] = "MULTIPLE LOCATIONS"
        row, = self.florida(html([tr(self.fl_header), tr(multiple)]))
        self.assertIsNone(row["city"])
        self.assertIsNone(row["county"])
        self.assertEqual("MULTIPLE LOCATIONS", row["reported_location"])
        county = self.fl_row.copy()
        county[5] = "Dade County"
        row, = self.florida(html([tr(self.fl_header), tr(multiple), tr(county)]))
        self.assertIsNone(row["city"])
        self.assertIsNone(row["reported_location"])
        self.assertEqual({"MULTIPLE LOCATIONS", "Dade County"}, {s["reported_location"] for s in row["worksites"]})

    def test_florida_reordered_sites_do_not_create_a_revision(self):
        broad = self.fl_row.copy()
        broad[5] = broad[8] = "MULTIPLE LOCATIONS"
        normal_first, = self.florida(html([tr(self.fl_header), tr(self.fl_row), tr(broad)]))
        broad_first, = self.florida(html([tr(self.fl_header), tr(broad), tr(self.fl_row)]))
        self.assertEqual(normal_first, broad_first)
        self.assertIsNone(normal_first["reported_location"])
        self.assertIsNone(normal_first["reported_county"])

    def test_florida_rejects_partial_exports(self):
        for data in (html([tr(self.fl_header), tr(self.fl_row)])[:-28], html([tr(self.fl_header)]),
                     html([tr(self.fl_header[:-1]), tr(self.fl_row)]),
                     html([tr(self.fl_header), tr(self.fl_row[:-1])])):
            with self.assertRaises(ValueError):
                self.florida(data)

    def texas(self, rows, total):
        return collect("TX", {
            exports.TX_API + "?$select=count(*)": json.dumps([{"count": total}]).encode(),
            exports.TX_API + "?$limit=50000": json.dumps(rows).encode(),
        })

    def test_texas_differentiates_receipt_and_entry_and_keeps_unknowns(self):
        first, second = self.texas([
            self.tx, {**self.tx, "job_site_name": "Other", "layoff_date": None, "total_layoff_number": None},
            {**self.tx, "notice_date": "2023-01-04T00:00:00.000"},
        ], "3")
        self.assertEqual(1234, first["employees_affected"])
        self.assertEqual("2026-01-01", first["received_date"])
        self.assertEqual("2026-01-10", first["processed_date"])
        for field in ("notice_date", "effective_date", "employees_affected", "source_notice_number"):
            self.assertIsNone(second[field])

    def test_texas_request_count_must_match_and_schema_must_hold(self):
        for data, count in [([self.tx], "2"), ([], "0"), ([], "50001"), ([{}], "1"),
                            ([{**self.tx, "job_site_name": ""}], 1), ([{**self.tx, "total_layoff_number": "-1"}], 1)]:
            with self.assertRaises(ValueError):
                self.texas(data, count)

    def test_texas_amendments_are_not_new_filings(self):
        labels = ["Example Updated", "Example (Updated March 2026)", "Example - REVISED", "Updated Tools"]
        rows = self.texas([{**self.tx, "job_site_name": label} for label in labels], len(labels))
        for label, row in zip(labels, rows[:-1]):
            self.assertEqual("Example", row["company"])
            self.assertEqual(label, row["source_company_text"])
            self.assertTrue(row["review_reason"])
        self.assertEqual("Updated Tools", rows[-1]["company"])
        self.assertNotIn("review_reason", rows[-1])

    def test_washington_public_pager_stops_after_prior_year(self):
        calls = []

        def get(url, data=None):
            self.assertEqual(exports.WA_SEARCH, url)
            calls.append(data)
            if not data:
                return wa_page(1, ["12/01/2026"] * 15)
            self.assertNotIn("ignored", data)
            self.assertEqual("Page$2", data["__EVENTARGUMENT"])
            self.assertEqual("ucPSW$gvMain", data["__EVENTTARGET"])
            return wa_page(2, ["01/01/2025", "12/31/2024"])

        rows = sheets.collect("WA", get, 2026)
        self.assertEqual(2, len(calls))
        self.assertEqual(16, len(rows))
        self.assertEqual("Closure", rows[0]["notice_type"])
        self.assertEqual("Permanent", rows[0]["layoff_type"])
        self.assertIsNone(rows[0]["city"])
        self.assertEqual("Seattle and Spokane", rows[0]["reported_location"])

    def test_washington_pagination_errors_are_fatal(self):
        for data in (wa_page(1, ["01/01/2026"] * 15), wa_page(1, ["12/31/2025", "01/15/2026"]),
                     wa_page(1, ["01/01/2026"]), wa_page(2, ["04/01/2026"]), html([tr(["No results"])])):
            with self.assertRaises(ValueError):
                sheets.collect("WA", lambda *args, **kwargs: data, 2026)


class Workbooks(unittest.TestCase):
    ia_header = ["Company", "Address", "City", "County", "St", "Notice Type", "Emp #", "Notice Date", "Layoff Date"]
    ia_row = ["Example", "1 Main", "Ames", "Story", "IA", "Closing", 50, dt.date(2026, 1, 2), dt.date(2026, 3, 2)]
    ky_header = ["Date Received", "County", "Company: Company Name", "Number of Employees Affected",
                 "Closure or Layoff?", "Projected Date", "Notice Type", "Notice: Notice Number"]
    ky_current = ["1/15/2026", "Fayette", "Example", 12, "Closure", "3/1/2026", "WARN Notice", "Notice 100"]
    ky_overlap = ["12/01/2025", "Boone", "Overlap", 15, "Layoff", "3/15/2026", "WARN Notice", "Notice 99"]
    mt_header = ["Year", "Date of Notice", "Name of Company", "County", "Industry",
                 "Date of Impact", "Number of Employees Affected"]
    nj_header = ["Company", "City", "Month Posted", "Effective Date", "Workforce Affected"]
    ri_header = ["WARN Date", "Date Received", "Company Name", "Location of Layoffs",
                 "Number Affected", "Effective Date", "Closing Yes/No"]

    def iowa(self, tabs):
        files = report("IA", "WARN Log (Microsoft Excel File)", "/media/421/download?inline", workbook(tabs))
        return collect("IA", files)

    def test_iowa_selects_year_tabs_by_name_and_keeps_amendments_for_review(self):
        amended = self.ia_row[:5] + ["Amendment - Change in Number", 44, "11/01/2025", "01/30/2026"]
        old_heading = self.ia_header.copy()
        old_heading[1] = "Address Line 1"
        current, old = self.iowa({
            "2024": [["Old table"]],
            "2025": [old_heading, amended],
            "2026": [["Iowa WARN Log"], self.ia_header, self.ia_row],
        })
        self.assertEqual("Closing", current["notice_type"])
        self.assertEqual("2026-01-02", current["notice_date"])
        self.assertEqual("1 Main", old["address"])
        self.assertIn("amendment", old["review_reason"])

    def test_iowa_requires_both_expected_sheets_and_distinct_headers(self):
        good = [self.ia_header, self.ia_row]
        for invalid in ({"2026": good}, {"2025": good, "2026": [self.ia_header]},
                        {"2025": good, "2026": [self.ia_header + ["Company"], self.ia_row]},
                        {"2025": good, "2026": [self.ia_header[:-1], self.ia_row]}):
            with self.assertRaises(ValueError):
                self.iowa(invalid)

    def test_workbook_reads_past_stale_declared_sheet_dimensions(self):
        data = workbook({
            "2025": [self.ia_header, self.ia_row],
            "2026": [self.ia_header, self.ia_row, ["Last Filing", *self.ia_row[1:]]],
        })
        corrected = BytesIO()
        with ZipFile(BytesIO(data)) as source, ZipFile(corrected, "w") as target:
            for part in source.namelist():
                target.writestr(part, source.read(part).replace(b'dimension ref="A1:I3"', b'dimension ref="A1:I2"'))
        rows = collect("IA", report("IA", "WARN Log", "/media/3/download", corrected.getvalue()))
        self.assertIn("Last Filing", {row["company"] for row in rows})

    def test_wrong_redirect_ambiguous_link_or_bad_workbook_rejected(self):
        for path in ("https://unrelated.invalid/media/4/download", "file:///tmp/warn.xlsx"):
            with self.assertRaises(ValueError):
                collect("IA", f'<a href="{path}">WARN Log</a>'.encode())
        with self.assertRaises(ValueError):
            collect("IA", b'<a href="/media/1/download">WARN Log</a><a href="/media/2/download">WARN Log</a>')
        with self.assertRaises(ValueError):
            collect("IA", report("IA", "WARN Log", "/media/3/download", b"<html>Service notice</html>"))

    def test_montana_preserves_bad_report_date_and_impact_range(self):
        data = workbook({"WARN": [
            self.mt_header,
            [2026, "03/20/2026", "Example", "Silver Bow", "Services", "04/30/2026", 10],
            [2025, "01/31/225", "Other", "Cascade", "Services", "02/03/25, 02/11/25", "up to 25"],
            [2024, "03/12/2024", "Prior", "Dawson", "Services", "06/01/24", 33],
        ]})
        files = report("MT", "WARN Notices 2015 - 2026", "/_docs/wioa/xyz.xlsx", data)
        rows = collect("MT", files)
        self.assertEqual([rows[0]], sheets.montana_current(files.__getitem__, 2026))
        self.assertEqual(2, len(rows))
        self.assertIsNone(rows[0]["city"])
        self.assertEqual("Silver Bow", rows[0]["county"])
        self.assertEqual("01/31/225", rows[1]["notice_date_text"])
        self.assertIsNone(rows[1]["notice_date"])
        self.assertIsNone(rows[1]["effective_date"])
        self.assertIsNone(rows[1]["employees_affected"])
        self.assertTrue(rows[1]["review_reason"])

    def montana_current(self, year, *rows):
        book = workbook({"WARN": [self.mt_header, *rows]})
        files = report("MT", f"WARN Notices 2015 - {year}", "/_docs/wioa/new.xlsx", book)
        return sheets.montana_current(files.__getitem__, year)

    def test_montana_current_fails_on_ambiguous_or_misplaced_recent_dates(self):
        first = [2026, "3/20/26", "Example", "Silver Bow", None, "4/30/26", 10]
        for section, notice, impact in [(None, "4/15/226", "6/15/26"), (None, "4/15/26", "6/15/226"),
                                        (2024, "4/15/26", "6/15/26"), (2026, "4/15/25", "6/15/25")]:
            with self.subTest(section=section, notice=notice), self.assertRaises(ValueError):
                other = [section, notice, "Other", "Cascade", None, impact, 2]
                self.montana_current(2026, first, other)

    def test_montana_current_validates_previous_section_and_late_filings_after_rollover(self):
        current = [2027, "1/2/27", "Example", "Silver Bow", None, "3/1/27", 10]
        prior = [2026, "12/28/26", "Other", "Cascade", None, "3/4/27", 2]
        late = [None, "12/31/26", "Late", "Cascade", None, "3/6/27", 3]
        old = [2025, "11/17/225", "Older", "Dawson", None, "3/6/26", 4]
        items = self.montana_current(2027, current, prior, late, old)
        self.assertEqual(["Example", "Other", "Late"], [r["company"] for r in items])
        for rows in [(current, old), (prior, current), (prior, old)]:
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                self.montana_current(2027, *rows)

    def test_montana_stale_content_rejected_even_with_current_link(self):
        data = workbook({"WARN": [self.mt_header, [2025, "01/03/25", "Old", "Dawson", None, None, 10]]})
        with self.assertRaises(ValueError):
            collect("MT", report("MT", "WARN Notices 2015 - 2026", "/_docs/wioa/xyz.xlsx", data))

    def test_county_labels_do_not_turn_into_a_single_worksite(self):
        labels = ["Multiple", "Ravalli/Pondera", "Jefferson County - Louisville", "Out of the State County"]
        contents = [[2026, "03/20/2026", "Example", label, "Services", "04/30/2026", 10]
                    for label in [*labels, "Lewis & Clark"]]
        data = workbook({"WARN": [self.mt_header, *contents]})
        rows = collect("MT", report("MT", "WARN Notices 2015 - 2026", "/_docs/wioa/xyz.xlsx", data))
        for label, row in zip(labels, rows[:-1]):
            self.assertEqual(label, row["reported_location"])
            self.assertIsNone(row["county"])
        self.assertEqual("Lewis & Clark", rows[-1]["county"])

    def test_new_jersey_preserves_month_precision_and_ambiguous_geography(self):
        data = workbook({
            "2026 WARN Notices": [self.nj_header, ["Example", "Statewide", "March", "6/3/26 - 8/1/26", "15 (A), 6 (B)"]],
            "2025 WARN Notices": [self.nj_header, ["Old", "Edison", "July", "9/3/25", 11]],
        })
        files = report("NJ", "2004-2026 WARN Notice Archive (in Excel)", "/labor/assets/PDFs/WARN/log.xlsx", data)
        current, old = collect("NJ", files)
        self.assertEqual("2026-03", current["posting_month"])
        self.assertEqual("Statewide", current["reported_location"])
        self.assertIsNone(current["city"])
        self.assertEqual("6/3/26 - 8/1/26", current["effective_date_text"])
        self.assertIsNone(current["employees_affected"])
        self.assertIsNone(current["notice_date"])
        self.assertEqual("2025-09-03", old["effective_date"])

    def test_new_jersey_counties_and_multiple_locations_are_not_cities(self):
        labels = ["Hudson County", "Hudson and Bergen Counties", "Multiple Locations"]
        data = workbook({
            "2026 WARN Notices": [self.nj_header] + [["Example", label, "March", "6/3/26", 42] for label in labels],
            "2025 WARN Notices": [self.nj_header, ["Old", "Edison", "July", "9/3/25", 11]],
        })
        rows = collect("NJ", report("NJ", "WARN Notice Archive (Excel)", "/labor/assets/PDFs/WARN/log.xlsx", data))
        self.assertEqual(labels, [r["reported_location"] for r in rows[:-1]])
        self.assertTrue(all(r["city"] is None for r in rows[:-1]))
        self.assertEqual("Edison", rows[-1]["city"])

    def test_kentucky_distinguishes_county_and_collapses_cross_year_overlap(self):
        current = workbook({"WARN Report": [self.ky_header, self.ky_current, self.ky_overlap]})
        prior = workbook({"2025": [
            ["Date Received", "Company Name", "Employees", "Closure or Layoff?", "Projected Date", "Notice Link", "Notice URL"],
            ["12/01/2025", "Overlap", 15, "Layoff", "3/12/2026", "WARN", "https://example.invalid/alpha"],
            ["07/01/2025", "Old", 52, "Closure", "9/1/2025", "WARN", "https://example.invalid/beta"],
        ]})
        files = report("KY", "WARN Notice Report", "/Services/Documents/New.xlsx", current)
        older = report("KY", "Prior Year WARN Notices", "/Services/Documents/Old.xlsx", prior)
        files[sheets.URLS["KY"]] += older.pop(sheets.URLS["KY"])
        # The current-year feed must not request the prior report, even if linked.
        current_only, = sheets.kentucky_current(files.__getitem__, 2026)
        first, second, third = collect("KY", {**files, **older})
        self.assertEqual(first, current_only)
        self.assertEqual("Fayette", first["county"])
        self.assertIsNone(first["city"])
        self.assertEqual("Notice 100", first["source_notice_number"])
        self.assertEqual("2026-03-12", second["archive_effective_date"])
        self.assertTrue(second["review_reason"])
        self.assertNotIn("example.invalid", json.dumps(third))

    def test_kentucky_current_validates_entire_report_including_overlap(self):
        for index, value in [(7, "Notice 100"), (7, "Notice 099"), (7, None),
                             (0, "12/1/2024"), (0, "1/1/2027"), (4, "Withdrawn"),
                             (6, "Unverified"), (5, "Malformed")]:
            overlap = self.ky_overlap.copy()
            overlap[index] = value
            data = workbook({"WARN Report": [self.ky_header, self.ky_current, overlap]})
            files = report("KY", "WARN Notice Report", "/Services/Documents/New.xlsx", data)
            with self.subTest(index=index, value=value), self.assertRaises(ValueError):
                sheets.kentucky_current(files.__getitem__, 2026)

    def test_kentucky_current_rollover_requires_current_receipts(self):
        rows = [self.ky_header, self.ky_current]
        path = "/Services/Documents/New.xlsx"
        old = report("KY", "WARN Notice Report", path, workbook({"WARN Report": rows}))
        with self.assertRaisesRegex(ValueError, "Stale"):
            sheets.kentucky_current(old.__getitem__, 2027)
        rows.append(["1/3/2027", "Fayette", "Next", 9, None, "3/1/2027", "WARN Notice", "Notice 101"])
        new = report("KY", "WARN Notice Report", path, workbook({"WARN Report": rows}))
        item, = sheets.kentucky_current(new.__getitem__, 2027)
        self.assertEqual("2027-01-03", item["received_date"])
        self.assertIsNone(item["notice_type"])
        self.assertIsNone(item["notice_date"])

    def test_rhode_island_closure_ceilings_and_state_counts(self):
        data = workbook({
            "2026": [["Rhode Island WARN Report"], self.ri_header,
                     ["1/02/26", "1/03/26", "Example", "Pawtucket, RI", "Up to 50", "3/1/26", "Yes - HQ Relocating"]],
            "2025": [self.ri_header, ["1/03/25", "1/05/25", "Other", "Texas",
                                      "1,205 Remote Workers (3 from RI)", "4/1/25 - 6/1/25", "No"]],
        })
        row, old = collect("RI", report("RI", "Warn Report Excel file", "/sites/g/files/active.xlsx", data))
        self.assertEqual("Closure", row["notice_type"])
        self.assertEqual("Pawtucket", row["city"])
        self.assertIsNone(row["employees_affected"])
        self.assertEqual("Up to 50", row["employees_affected_text"])
        self.assertEqual(3, old["employees_affected"])
        self.assertEqual("state", old["count_scope"])
        self.assertIsNone(old["city"])


class CollectionWindows(unittest.TestCase):
    # Still December 31 in all three state time zones.
    december = dt.datetime(2027, 1, 1, 0, 5, tzinfo=dt.timezone.utc)
    january = dt.datetime(2027, 1, 5, 18, tzinfo=dt.timezone.utc)

    def check(self, code, store, files, now, *, failed=False):
        def fetch(url, data=None):
            return files[url]

        self.assertEqual([], state_feeds.collect(code, store, fetch=fetch, now=now))
        self.assertEqual(int(failed), store.health[code]["failures"])

    def test_alabama_collects_once_per_notice_and_preserves_good_snapshot_on_conflict(self):
        store = Store()
        files = {exports.AL_CSV: Exports.al_sites + Exports.al}
        self.check("AL", store, files, self.december)
        self.assertEqual(2, len(store.notices))
        self.assertEqual([1, 3], sorted(len(row["worksites"]) for row in store.notices.values()))
        self.assertEqual("2026-01-20", store.health["AL"]["newest_notice_date"])
        checkpoint = store.checkpoints["AL"]
        original = store.notices.copy()
        files[exports.AL_CSV] = files[exports.AL_CSV].replace(b" Project", b" Foundation")
        self.check("AL", store, files, self.december, failed=True)
        self.assertEqual(3, len(store.review))
        self.assertEqual(original, store.notices)
        self.assertEqual(checkpoint, store.checkpoints["AL"])

    def test_kentucky_active_report_retains_history_on_rollover(self):
        def files(*rows):
            book = workbook({"WARN Report": [Workbooks.ky_header, *rows]})
            return report("KY", "WARN Notice Report", "/Services/Documents/Current.xlsx", book)

        store = Store()
        current = files(Workbooks.ky_current, Workbooks.ky_overlap)
        self.check("KY", store, current, self.december)
        self.assertEqual(1, len(store.notices))
        self.assertEqual("2026-01-15", store.health["KY"]["coverage_start"])
        self.assertEqual(2, store.checkpoints["KY"]["requests"])
        self.check("KY", store, current, self.january, failed=True)
        self.assertEqual({"2026": 1}, store.checkpoints["KY"]["periods"])
        fresh = ["1/2/2027", "Fayette", "New", 5, "Layoff", "3/1/2027", "WARN Notice", "Notice 101"]
        self.check("KY", store, files(fresh, Workbooks.ky_current), self.january)
        self.assertEqual({"2027": 1}, store.checkpoints["KY"]["periods"])
        self.assertEqual(2, len(store.notices))
        self.assertEqual("2027-01-02", store.health["KY"]["newest_notice_date"])

    def test_montana_rechecks_closed_section_without_reimporting_older_dates(self):
        def files(year, *rows):
            book = workbook({"WARN": [Workbooks.mt_header, *rows]})
            return report("MT", f"WARN Notices 2015 - {year}", "/_docs/wioa/current.xlsx", book)

        store = Store()
        old = [2025, "01/31/225", "Old", "Cascade", None, "02/03/25", 3]
        current = [2026, "12/28/26", "Example", "Dawson", None, "03/01/27", 7]
        self.check("MT", store, files(2026, current, old), self.december)
        self.assertEqual({"2026": 1}, store.checkpoints["MT"]["periods"])
        new = [2027, "01/02/27", "New", "Dawson", None, "03/02/27", 20]
        late = [None, "12/31/26", "Late", "Cascade", None, "02/28/27", 9]
        self.check("MT", store, files(2027, new, current, late, old), self.january)
        self.assertEqual({"2026": 2, "2027": 1}, store.checkpoints["MT"]["periods"])
        self.assertEqual(3, len(store.notices))
        self.assertEqual("2027-01-02", store.health["MT"]["newest_notice_date"])
        self.assertFalse(store.review)


class LocalInputs(unittest.TestCase):
    def test_offline_sources_never_advertised_as_live(self):
        self.assertEqual({"CO", "MA"}, sheets.OFFLINE_ONLY)
        self.assertEqual({"WA", "FL"}, set(sheets.POST_URLS))

    def test_every_state_rejects_empty_or_maintenance_input(self):
        for code in sheets.URLS:
            for data in (b"", b"<html>Maintenance</html>"):
                with self.subTest(code=code, data=data), self.assertRaises(ValueError):
                    sheets.collect(code, lambda *args, **kwargs: data, 2026)

    def test_massachusetts_manual_csv_keeps_update_for_review(self):
        data = (b'RECEIVED,EMPLOYER,CITY/TOWN,REGION,DATE(S) OF LAYOFFS,# EMPLOYEES IMPACTED\n'
                b'12/16/26,*Updated* Example,"Boston and Waltham,MA",Boston,2/01/27 - 2/07/27,51\n')
        row, = collect("MA", data)
        self.assertEqual("2026-12-16", row["received_date"])
        self.assertEqual("Example", row["company"])
        self.assertTrue(row["review_reason"])
        self.assertIsNone(row["city"])
        self.assertIsNone(row["effective_date"])

    def test_colorado_manual_csv_requires_explicit_local_headcount(self):
        data = (b"Company Name,WARN Date,CO Layoffs,Total Layoffs,Workforce Area,Begin Date\n"
                b"Example,01/15/26,15,1000,Denver,03/15/26\n")
        row, = collect("CO", data)
        self.assertEqual(15, row["employees_affected"])
        self.assertIsNone(row["city"])
        with self.assertRaises(ValueError):
            collect("CO", data.replace(b"CO Layoffs", b"National Count"))


if __name__ == "__main__":
    unittest.main()
