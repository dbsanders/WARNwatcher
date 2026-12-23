"""Synthetic agency-like documents, parsed with real XLSX and PDF readers. No HTTP."""

from datetime import date
from io import BytesIO
from pathlib import Path
import sys
import unittest
from urllib.parse import urljoin
from zipfile import ZipFile

from openpyxl import Workbook, load_workbook
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lambda" / "ingest"))

from states import reports  # noqa: E402


def pdf(rows, grid=""):
    """Make one letter-sized page. Each row is a string or (x, text) pairs."""
    writer = PdfWriter()
    page = writer.add_blank_page(width=792, height=612)
    font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                             NameObject("/Subtype"): NameObject("/Type1"),
                             NameObject("/BaseFont"): NameObject("/Courier")})
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})
    })
    stream = DecodedStreamObject()
    content = [grid]
    for i, line in enumerate(rows):
        fields = [(18, line)] if isinstance(line, str) else line
        for x, value in fields:
            value = value.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
            content.append(f"BT /F1 5 Tf 1 0 0 1 {x} {580-12*i} Tm ({value}) Tj ET")
    stream.set_data("\n".join(content).encode("ascii"))
    page[NameObject("/Contents")] = stream
    out = BytesIO()
    writer.write(out)
    return out.getvalue()


def workbook(month, *, total=4, delta=None, supplement_total=6, header="WORKERS AFFECTED:", split=False,
             address="100 Main Street", information="rescheduled", initial=date(2026, 10, 3),
             ending=date(2026, 12, 7), supplemental_start=date(2026, 12, 6)):
    wb = Workbook()
    sheet = wb.active
    sheet.append(["COMPANY NAME:", "COMPANY ADDRESS:", "CITY, STATE, ZIP:", "TYPE OF EVENT:",
                  "WARN RECEIVED DATE:", "FIRST LAYOFF DATE:", "ENDING LAYOFF DATE:", header,
                  "TYPE OF LAYOFF:", "COUNTY:"])
    sheet.append(["Example Co", address, "Springfield, IL 62701", "Closing", date(2026, month, 3),
                  "on or about 12/5", ending, "3     9" if split else 4,
                  "Permanent", "Cook    Will" if split else "Sangamon"])
    sheet.append(["Total Layoff Events", 1] + [None] * 4 + ["Total Impacted", total])
    if delta is not None:
        sheet.append([None, "SUPPLEMENTAL NOTICES"])
        sheet.append(["COMPANY NAME:", "COMPANY ADDRESS:", "SUPP INFORMATION", "INTIAL NOTICE RECEIVED DATE:",
                      "SUPP NOTICE RECEIVED DATE:", "ADDITIONAL WORKERS AFFECTED:",
                      "FIRST LAYOFF DATE:", "ENDING LAYOFF DATE:"])
        sheet.append(["Example Co", address, information, initial,
                      date(2026, month, 6), delta, supplemental_start, None])
        sheet.append(["Example Co", "Other Street", "revised", date(2026, 3, 1),
                      date(2026, month, 6), 7, None, None])
        if supplement_total is not None:
            sheet.append([None] * 4 + ["Total Impacted", supplement_total])
    out = BytesIO()
    wb.save(out)
    wb.close()
    return out.getvalue()


class PublicReports(unittest.TestCase):
    def run_pdf(self, code, label, path, rows, grid=""):
        root = reports.URLS[code]
        links = f'<a href="https://outside.invalid{path}">{label}</a><a href="{path}">{label}</a>'.encode()
        files = {root: links, urljoin(root, path): pdf(rows, grid)}
        return reports.collect(code, files.__getitem__, 2026)

    def idaho(self, count="107 (7 in ID)"):
        edges = [75, 115, 180, 340, 475, 530, 560, 590, 640, 720]
        grid = "\n".join([f"{x} 562 m {x} 495 l S" for x in edges] +
                         [f"75 {y} m 720 {y} l S" for y in (562, 550, 525, 495)])

        def row(*values):
            return [(x + 1, value) for x, value in zip(edges, values) if value]

        return self.run_pdf("ID", "Idaho WARN notices (current)", "/wp-content/uploads/2026/12/report.pdf", [
            "State of Idaho", "WARN Act Notices",
            row("Date of Letter", "Updates", "Company", "Address", "City", "State", "Zip",
                "No. of Employees Affected", "Effective or Commencing Date"),
            row("9/2/26", "received 9/3/26", "Synthetic Co", "1 Street", "Boise", "ID", "83701", count, "12/1/26"),
            row("", "revised 10/1/26", "", "2 Street", "Eagle", "", "83616", "", "1/1/27"),
            row("8/1/26", "", "Second Co", "3 Street", "Meridian", "ID", "83702", "40-50", "12/1/26"),
        ], grid)

    def test_idaho_grid_local_subset_ranges_and_merged_sites(self):
        first, second = self.idaho()
        self.assertEqual((7, 107), (first["employees_affected"], first["reported_total"]))
        self.assertEqual("2026-09-03", first["received_date"])
        self.assertIsNone(first["effective_date"])
        self.assertEqual(["2026-12-01", "2027-01-01"], first["reported_effective_dates"])
        self.assertEqual(["Boise", "Eagle"], [s["city"] for s in first["worksites"]])
        self.assertEqual(["83701", "83616"], [s["postal_code"] for s in first["worksites"]])
        self.assertIsNone(first["postal_code"])
        self.assertTrue(all(s["employees_affected"] is None for s in first["worksites"]))
        self.assertIsNone(second["employees_affected"])
        self.assertEqual("40-50", second["reported_count_range"])
        with self.assertRaises(ValueError):
            self.idaho("3 (8 in ID)")

    def test_illinois_months_header_totals_and_supplement_handling(self):
        base = "https://www.illinoisworknet.com/DownloadPrint/"
        current, prior = base + "November.xlsx", base + "October.xlsx"
        files = {
            reports.URLS["IL"]: (f'<a href="{current}">Nov 30, 2026 WARN\u200b</a>'
                                 f'<a href="{prior}">Oct 31 20\u200b26 WARN</a>').encode(),
            current: workbook(11, delta=-1), prior: workbook(10),
        }

        def read():
            return reports.collect("IL", files.__getitem__, 2026)

        old, new, review = read()
        self.assertEqual(4, old["employees_affected"])
        self.assertEqual(-1, old["supplements"][0]["worker_delta"])
        self.assertEqual("Unlinked Illinois supplement", review["review_reason"])
        self.assertEqual("2026-11", new["report_period"])
        self.assertEqual(("Closing", "Closure"), (new["reported_type"], new["notice_type"]))
        self.assertIsNone(new["effective_date"])
        self.assertIsNone(new["notice_date"])
        self.assertEqual("2026-11-03", new["received_date"])
        files[current] = workbook(11, total=0, split=True)
        self.assertEqual(["Cook", "Will"], [s["county"] for s in read()[1]["worksites"]])
        self.assertEqual(12, read()[1]["employees_affected"])
        for data in (workbook(11, total=3), workbook(11, header="New Name:"), workbook(9),
                     workbook(11, delta=-1, supplement_total=5), workbook(11, delta=-1, supplement_total=None)):
            files[current] = data
            with self.assertRaises(ValueError):
                read()

    def test_illinois_amendments_require_an_exact_site_and_unambiguous_status(self):
        def read(address="100 Main Street", **kwargs):
            root = reports.URLS["IL"]
            files = {
                root: (b'<a href="/DownloadPrint/new.xlsx">Nov 30, 2026 WARN</a>'
                       b'<a href="/DownloadPrint/old.xlsx">Oct 31, 2026 WARN</a>'),
                urljoin(root, "/DownloadPrint/new.xlsx"): workbook(11, delta=-1, address=address, **kwargs),
                urljoin(root, "/DownloadPrint/old.xlsx"): workbook(10, address=address),
            }
            return reports.collect("IL", files.__getitem__, 2026)

        old, new, _ = read(information="WARN notice was withdrawn.", ending="Feb. 2027",
                           supplemental_start="1/1-14/27")
        self.assertEqual("withdrawn", old["status"])
        self.assertEqual("filed", new["status"])
        self.assertEqual("Feb. 2027", new["reported_end"])
        self.assertIsNone(new["effective_end_date"])
        self.assertEqual("1/1-14/27", old["supplements"][0]["reported_start"])
        self.assertIsNone(old["supplements"][0]["start"])
        original, _, held, _ = read(address=None, information="Notice withdrawn")
        self.assertEqual("filed", original["status"])
        self.assertEqual("Unlinked Illinois supplement", held["review_reason"])
        for kwargs in ({"information": "Notice not withdrawn"}, {"information": "Closing canceled, layoffs continue"},
                       {"initial": None}, {"initial": date(2026, 11, 7)}, {"supplemental_start": "1/14-1/27"}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                read(**kwargs)

    def test_illinois_hidden_template_rows_must_be_outside_the_subtotal(self):
        # As in the May and June archives, a prior draft contains the same
        # employer in the same month. Anchor the table to the published SUM.
        book = load_workbook(BytesIO(workbook(11, delta=-1)))
        sheet = book.active
        sheet.insert_rows(8)
        for cell in sheet[7]:
            sheet.cell(8, cell.column, cell.value)
        sheet.row_dimensions[8].hidden = True
        data = BytesIO()
        book.save(data)
        book.close()

        def read(formula):
            # openpyxl writes formulas without their cached numeric results.
            # Supply both values as in a real monthly workbook.
            payload = BytesIO()
            with ZipFile(data) as source, ZipFile(payload, "w") as output:
                for name in source.namelist():
                    raw = source.read(name)
                    if name == "xl/worksheets/sheet1.xml" and formula:
                        cell = b'<c r="F9" t="n"><v>6</v></c>'
                        self.assertIn(cell, raw)
                        raw = raw.replace(cell, f'<c r="F9"><f>{formula}</f><v>6</v></c>'.encode())
                    output.writestr(name, raw)
            root = reports.URLS["IL"]
            files = {
                root: (b'<a href="/DownloadPrint/new.xlsx">Nov 30, 2026 WARN</a>'
                       b'<a href="/DownloadPrint/old.xlsx">Oct 31, 2026 WARN</a>'),
                urljoin(root, "/DownloadPrint/new.xlsx"): payload.getvalue(),
                urljoin(root, "/DownloadPrint/old.xlsx"): workbook(10),
            }
            return reports.collect("IL", files.__getitem__, 2026)

        old, _, held = read("SUM(F6:F7)")
        self.assertEqual(-1, old["supplements"][0]["worker_delta"])
        self.assertEqual("Unlinked Illinois supplement", held["review_reason"])
        for invalid in ("", "SUM(F6:F8)", "SUM(F7:F7)", "SUM(G6:G7)"):
            with self.subTest(formula=invalid), self.assertRaises(ValueError):
                read(invalid)

    def test_north_dakota_wrapped_employer_unknown_ranges_and_remote_figures(self):
        lines = [
            "WARN Notices Received by Job Service North Dakota, 2015 - Current",
            "Company Name   Location   WARN Dated   Date of Layoff/Closure   Number Laid Off/Affected   Notes",
            "Two-Line",
            "Employer    Fargo, ND   1/3/26   25+   date unknown",
            "Example One   Nationwide    1/1/26    starts 3/1/26     500",
            "Example Two   Bismarck, ND   1/2/26    3/6/26 - 2/5/26   112     Closure",
            "1 of 1",
        ]

        def run():
            return self.run_pdf("ND", "WARN Notices 2015 to Present", "/sites/www/files/example.pdf", lines)

        first, remote, invalid = run()
        self.assertEqual("Two-Line Employer", first["company"])
        self.assertIsNone(first["employees_affected"])
        self.assertIsNone(first["effective_date"])
        self.assertIsNone(remote["employees_affected"])
        self.assertEqual("500", remote["reported_count"])
        self.assertEqual("Closure", invalid["notice_type"])
        self.assertIsNone(invalid["effective_date"])
        lines[-1] = "1 of 2"
        with self.assertRaises(ValueError):
            run()

    def test_north_dakota_ambiguous_notes_never_announce_a_closure_or_withdrawal(self):
        notes = ["No closure expected, only a layoff", "Layoff and closure", "No layoffs",
                 "Notice has not been withdrawn", "Closure canceled but layoffs remain",
                 "WARN notice was rescinded.", "Permanent Layoffs", "Closure due to contract termination."]
        rows = self.run_pdf("ND", "WARN Notices 2015 to Present", "/sites/www/files/example.pdf", [
            "WARN Notices Received by Job Service North Dakota, 2015 - Current",
            "Company Name   Location   WARN Dated   Date of Layoff/Closure   Number Laid Off/Affected   Notes",
            *(f"Employer {i}    Fargo, ND   1/3/26   3/6/26    25   {note}" for i, note in enumerate(notes)),
            "1 of 1",
        ])
        for row in rows[:5]:
            self.assertIsNone(row["notice_type"])
            self.assertEqual("filed", row["status"])
        for row in rows[3:5]:
            self.assertTrue(row["review_reason"])
        self.assertEqual("withdrawn", rows[5]["status"])
        self.assertEqual(("Layoff", "Permanent"), (rows[6]["notice_type"], rows[6]["layoff_type"]))
        self.assertEqual("Closure", rows[7]["notice_type"])

    def test_north_dakota_nationwide_headcounts_require_an_exact_state_subset(self):
        def read(*figures):
            return self.run_pdf("ND", "WARN Notices 2015 to Present", "/sites/www/files/example.pdf", [
                "WARN Notices Received by Job Service North Dakota, 2015 - Current",
                "Company Name   Location   WARN Dated   Date of Layoff/Closure   Number Laid Off/Affected   Notes",
                *(f"Employer {i}    Nationwide   1/3/26   3/6/26    {value}" for i, value in enumerate(figures)),
                "1 of 1",
            ])

        remote = "Dakota Remote Work Unit closure; 10 remote workers reside in North Dakota"
        rows = read("(14 reported in ND)", "324   " + remote, "5-10 reported in ND",
                    "325   Approximately 20 remote workers reside in North Dakota")
        self.assertEqual([14, 10, None, None], [row["employees_affected"] for row in rows])
        self.assertEqual("Closure", rows[1]["notice_type"])
        self.assertEqual("5-10 reported in ND", rows[2]["reported_count"])
        for contradictory in ("5   " + remote, "(8 reported in ND)   " + remote):
            with self.subTest(count=contradictory), self.assertRaises(ValueError):
                read(contradictory)

    def test_south_carolina_count_and_subtotal_guard(self):
        def row(*cells):
            return list(zip((20, 224, 290, 350, 444, 487, 561), cells))

        lines = ["WARN Report", "South Carolina", "Start Date: 1/1/2026", "End Date: 12/10/2026",
                 row("Company", "County", "Notice Date", "Layoff/Closure Date", "Impacted", "Layoff/Closure", "Address"),
                 row("Example", "Charleston", "1/15/26", "3/1/26 - 3/8/26", "42", "Temporary Closure", "1 Street"),
                 row("Total WARN:", "1", "", "", "42")]

        def run():
            return self.run_pdf("SC", "2026 Layoff Notifications", "/sites/scworks/files/snapshot.pdf", lines)

        result, = run()
        self.assertEqual("2026-03-08", result["effective_end_date"])
        self.assertEqual(("Temporary", "Closure"), (result["layoff_type"], result["notice_type"]))
        lines[-1] = row("Total WARN:", "1", "", "", "40")
        with self.assertRaises(ValueError):
            run()
        lines.pop()
        with self.assertRaises(ValueError):
            run()

    def test_public_readers_reject_other_origins_or_placeholder_pages(self):
        for code in reports.URLS.keys() - reports.OFFLINE_ONLY:
            with self.subTest(code=code), self.assertRaises(ValueError):
                reports.collect(code, {reports.URLS[code]: b'<h1>Services unavailable</h1>'}.__getitem__, 2026)

    def test_stale_annual_report_and_external_sharepoint_target_are_rejected_before_download(self):
        directory = {
            "SC": b'<a href="/sites/scworks/files/previous.pdf">2025 Layoff Notifications</a>',
            "IL": (b'<a href="/DownloadPrint/October.xlsx">Oct 31 2026 WARN</a>'
                   b'<a href="/_layouts/download.aspx?SourceUrl=https%3A%2F%2Foutside.invalid%2FDownloadPrint%2Fcurrent.xlsx">'
                   b'Nov 30 2026 WARN</a>'),
        }
        for state, document in directory.items():
            with self.subTest(state=state), self.assertRaises(ValueError):
                reports.collect(state, {reports.URLS[state]: document}.__getitem__, 2026)


class SuppliedReports(unittest.TestCase):
    def read(self, state, *lines):
        self.assertIn(state, reports.OFFLINE_ONLY)
        return reports.collect(state, {reports.URLS[state]: pdf(lines)}.__getitem__, 2026)

    def test_louisiana_new_separate_address_table(self):
        result, = self.read("LA", "2026 WARN Notices",
                            "Company Name   Address   Notice Date   Layoff Date   Employees Affected   Industry",
                            "Example Inc    100 First Street   12/10/25    02/05/26    87     Energy", "Page 1 of 1")
        self.assertEqual(("2025-12-10", 87), (result["notice_date"], result["employees_affected"]))

    def test_new_mexico_missing_count_preserves_received_date(self):
        result, = self.read("NM", "New Mexico Department of Workforce Solutions 2024 WARN",
                            "NOTICE DATE    JOB SITE NAME    COUNTY NAME    WDA NAME    TOTAL LAYOFF NUMBER",
                            "LAYOFF DATE    RECEIVED DATE    CITY NAME",
                            "5/1/24   Sample    County    Central region     7/7/24    5/9/24   Example")
        self.assertEqual("2024-05-09", result["received_date"])
        self.assertEqual("2024-07-07", result["effective_date"])
        self.assertIsNone(result["employees_affected"])

    def test_minnesota_only_flagged_rows_and_complete_totals(self):
        lines = ["Plant Closings/Mass Layoffs/WARN Report - November 2026",
                 "RR Start Date    Layoff Name    City    Industry    Layoff Start   WARN Act    WARN Received",
                 "Layoff Type    Layoff Status    Affected Workers",
                 "November 2026    First Shop    St Paul   Retail   11/1/26    No    Closing    Small Layoff    1",
                 "Second Shop    Duluth   Retail    1/2/27   Yes   11/2/26    Workforce    RR in Progress    115",
                 "Reduction", "Total Sum    2   116   2"]
        row, = self.read("MN", *lines)
        self.assertEqual(("Second Shop", "Workforce Reduction", True),
                         (row["company"], row["notice_type"], row["estimated"]))
        lines[-1] = "Total Sum    2   117   2"
        with self.assertRaises(ValueError):
            self.read("MN", *lines)

    def test_minnesota_never_moves_a_date_across_the_warn_flag(self):
        lines = ["Plant Closings/Mass Layoffs/WARN Report - August 2026",
                 "RR Start Date   Layoff Name   Account: City   Account: Industry   Layoff Start",
                 "WARN Act   WARN Received   Layoff Type   Layoff Status   Affected Workers   Layoff Count",
                 "August 2026   Sample   West   Retail   10/4/26   YES   8/4/26   Closing   RR in Progress   7",
                 "Second   East   Retail   10/4/26   YES   Closing   RR in Progress   9",
                 "Third   North   Manufacturing   YES   8/5/26   Closing   RR in Progress   2",
                 "Fourth   South   Food   8/1/26   NO   8/4/26   Closing   Small Layoff Services   1",
                 "Total Sum   4   19   4"]
        ordinary, no_receipt, no_start = self.read("MN", *lines)
        self.assertIsNone(ordinary.get("review_reason"))
        self.assertEqual("2026-08", ordinary["report_period"])
        self.assertEqual("2026-10-04", no_receipt["effective_date"])
        self.assertIsNone(no_receipt["received_date"])
        self.assertTrue(no_receipt["review_reason"])
        self.assertEqual("2026-08-05", no_start["received_date"])
        self.assertIsNone(no_start["effective_date"])
        self.assertTrue(no_start["review_reason"])
        # A missing field before an actual date could be either city or industry.
        lines[5] = lines[5].replace("Manufacturing", "10/4/26")
        with self.assertRaises(ValueError):
            self.read("MN", *lines)

    def test_minnesota_incomplete_non_warn_rows_still_reconcile_and_never_become_filings(self):
        lines = ["Plant Closings/Mass Layoffs/WARN Report - September 2026",
                 "RR Start Date   Layoff Name   City   Industry   Layoff Start   WARN Act   WARN Received",
                 "Layoff Type   Layoff Status   Affected Workers",
                 "September 2026   First   West   9/19/26   No   Temporary Layoff   Small Layoff Services   11",
                 "Second   East   Retail   No   Closing   RR in Progress   17",
                 "Third   North   Health   11/1/26   Yes   9/1/26   Closing   RR in Progress   3",
                 "Total Sum    3    31    3"]
        row, = self.read("MN", *lines)
        self.assertEqual(("Third", 3), (row["company"], row["employees_affected"]))
        for change in (lines + [lines[-1]], lines + [lines[5]],
                       [*lines[:-1], "Total Sum   1   3   1"], [*lines[:-1], "Total Sum   3   31   2"],
                       [*lines[:-1], "Total Sum   3   about 31   3"],
                       [*lines[:3], lines[3].replace("   11", "   -"), *lines[4:-1], "Total Sum   3   20   3"],
                       [s.replace("Second   East", "October 2026   Second   East") for s in lines],
                       [s.replace("9/19/26   No", "9/19/26   Unknown") for s in lines],
                       [s.replace("First   West", "First   Yes") for s in lines],
                       [s.replace("September 2026   First", "June 2026   First") for s in lines],
                       [s.replace("WARN Act   WARN Received", "WARN Received   WARN Act") for s in lines]):
            with self.assertRaises(ValueError):
                self.read("MN", *change)

    def test_minnesota_month_header_and_unreported_count_never_infer_zero(self):
        lines = ["Plant Closings/Mass Layoffs/WARN Report - July 2026",
                 "Month   Layoff Name   City   Industry   Layoff Start   WARN Act   WARN Received",
                 "Layoff Type   Layoff Status   Affected Workers   Layoff Count",
                 "July 2026   First   West   Travel   8/31/26   Yes   7/2/26   Closing   Aversion/Retention   -",
                 "Second   East   Travel   8/23/26   Yes   7/8/26   Closing   Small Layoff Services   8",
                 "Total Sum   2   8   2"]
        uncertain, ordinary = self.read("MN", *lines)
        self.assertEqual("-", uncertain["reported_count"])
        self.assertIsNone(uncertain["employees_affected"])
        self.assertEqual("Aversion/Retention", uncertain["source_status"])
        self.assertTrue(uncertain["review_reason"])
        self.assertEqual(8, ordinary["employees_affected"])
        self.assertIsNone(ordinary.get("review_reason"))
        with self.assertRaises(ValueError):
            self.read("MN", *lines[:-1], "Total Sum   2   10   2")

    def test_mississippi_non_warn_and_aggregate_mismatch(self):
        lines = ["Mississippi Department of Employment Security", "FIRST QUARTER - PROGRAM YEAR 2026",
                 "Date of Notice    Company Name   City   County    Workforce Area  Event Number",
                 "NAICS Code   Type of Action    Number Affected    Date of Action   Reason - Comments",
                 "8/1/26   Shop One   Anywhere    North   State   N/A    Services    Closure    10   10/1/26    NON-WARN",
                 "8/3/26   Shop Two   Sample    North   State   RR-MS-2026-0123    Tech   Layoff    50    10/2/26    WARN - reason",
                 "Types of Notices    Notices Received    Number Affected", "WARN    1   50", "NON-WARN    1   10"]
        row, = self.read("MS", *lines)
        self.assertEqual(("Shop Two", "RR-MS-2026-0123"), (row["company"], row["source_notice_number"]))
        lines[-2] = "WARN    2    50"
        with self.assertRaises(ValueError):
            self.read("MS", *lines)

    def test_nevada_explicit_flag_and_ambiguous_date(self):
        lines = ["2026 Warn Notices", "Received Date    Effective Date    Type   Affected Total    Employer    City    County    Notification",
                 "4/2/26    6/1/26    Layoff   85    Skip Co    Reno    Washoe   Non-WARN",
                 "NR    6/2/26    Closure   NR    Example Co    Reno    Washoe   WARN",
                 "6/3/26    Closure    5   Unclear Co    Reno    Washoe   WARN"]
        row, ambiguous = self.read("NV", *lines)
        self.assertEqual("Example Co", row["company"])
        self.assertEqual("2026-06-02", row["effective_date"])
        self.assertIsNone(row["received_date"])
        self.assertIsNone(row["employees_affected"])
        self.assertEqual("2026-06-03", ambiguous["unassigned_date"])
        self.assertTrue(ambiguous["review_reason"])
        self.assertIsNone(ambiguous["effective_date"])
        self.assertIsNone(ambiguous["received_date"])
        lines[-1] += " amendment needed"
        with self.assertRaises(ValueError):
            self.read("NV", *lines)

    def test_nevada_preserves_remote_and_out_of_year_receipt_without_correcting_it(self):
        records = self.read(
            "NV", "2026 Warn Notices",
            "Received Date    Effective Date    Type   Affected Total    Employer    City    County    Notification",
            "1/8/2025   3/10/2026   Layoff   4   Sample   Remote   Remote   WARN",
            "1/8/2026   2/1/2027   Closure   5   Second   Reno   Washoe   WARN")
        prior, current = records
        self.assertEqual("2025-01-08", prior["received_date"])
        self.assertEqual("1/8/2025", prior["source_received_text"])
        self.assertTrue(prior["review_reason"])
        self.assertIsNone(prior["city"])
        self.assertIsNone(prior["county"])
        self.assertEqual("Remote", prior["reported_location"])
        self.assertEqual("Remote", prior["reported_county"])
        self.assertEqual("Reno", current["city"])
        self.assertEqual("Washoe", current["county"])
        self.assertEqual("2027-02-01", current["effective_date"])
        self.assertIsNone(current.get("review_reason"))

    def test_offline_reports_reject_truncated_and_wrong_documents(self):
        for state in reports.OFFLINE_ONLY:
            for data in [b"%PDF-1.3", b"<html>offline</html>", pdf(["Wrong table"])]:
                with self.subTest(state=state), self.assertRaises(ValueError):
                    reports.collect(state, {reports.URLS[state]: data}.__getitem__, 2026)


if __name__ == "__main__":
    unittest.main()
