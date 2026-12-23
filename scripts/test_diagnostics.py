"""Offline collector failure and validation tests. No network or AWS clients."""

import datetime as dt
from decimal import Decimal
from email.utils import format_datetime
from io import BytesIO
import json
from pathlib import Path
import socket
import ssl
import sys
import unittest
from unittest.mock import Mock, patch
from zipfile import BadZipFile, ZipFile

from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
from botocore.exceptions import ClientError, EndpointConnectionError
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lambda" / "ingest"))
import ca_xlsx
import diagnostics as d
import nc_csv
from fixtures import sources as f


def http(code, *, hint=None, data=None):
    response = requests.Response()
    response.status_code = code
    response._content = data
    if hint is not None:
        response.headers["retry-after"] = hint
    return requests.HTTPError("private URL and response", response=response)


def filing(i=1, **overrides):
    return {"notice_id": f"private-reference-{i}", "company": "Private Test Factory", "state": "NC",
            "notice_date": "2026-10-18", "employees_affected": 37, **overrides}


def stats(rows, previous=None, **kwargs):
    return d.analyze("NC", rows, previous, f.NOW, **kwargs)


class Classification(unittest.TestCase):
    def test_exhaustive_safe_vocabulary(self):
        categories = """HTTP_TIMEOUT HTTP_404 HTTP_403 HTTP_429 HTTP_5XX DNS_ERROR TLS_ERROR
            UNEXPECTED_CONTENT_TYPE EMPTY_DOCUMENT DOCUMENT_CORRUPT MISSING_REQUIRED_COLUMNS
            SCHEMA_CHANGED PARSER_EXCEPTION UNEXPECTED_RECORD_COUNT DATA_VALIDATION_FAILURE
            SOURCE_RELOCATED SOURCE_STALE MISSED_COLLECTION AUTHENTICATION_REQUIRED CAPTCHA_DETECTED
            INFRASTRUCTURE_ERROR UNKNOWN"""
        self.assertEqual(set(categories.split()), d.CATEGORIES)
        for key in d.CATEGORIES:
            failure = d.Failure(key)
            self.assertEqual(key, d.classify(failure))
            self.assertEqual(d.SUMMARY[key], str(failure))
        self.assertEqual(d.SUMMARY["UNKNOWN"], str(d.Failure("untrusted content")))
        self.assertFalse(d.REPAIRABLE & (d.TRANSIENT | {"TLS_ERROR", "HTTP_403", "INFRASTRUCTURE_ERROR",
                                                        "AUTHENTICATION_REQUIRED", "CAPTCHA_DETECTED"}))
        self.assertLessEqual(d.STRUCTURAL, d.REPAIRABLE)

    def test_http_and_network(self):
        for code, value in [(401, "AUTHENTICATION_REQUIRED"), (403, "HTTP_403"), (404, "HTTP_404"),
                            (410, "SOURCE_RELOCATED"), (429, "HTTP_429"), (408, "HTTP_TIMEOUT"),
                            (502, "HTTP_5XX"), (500, "HTTP_5XX"), (418, "UNKNOWN")]:
            with self.subTest(code=code):
                self.assertEqual(value, d.classify(http(code)))
        for exc, category in [
                (http(503, data=b"<title>CAPTCHA</title>"), "CAPTCHA_DETECTED"),
                (requests.HTTPError("HTTP_404"), "UNKNOWN"),
                (requests.Timeout(), "HTTP_TIMEOUT"), (requests.ConnectTimeout(), "HTTP_TIMEOUT"),
                (TimeoutError(), "HTTP_TIMEOUT"), (requests.TooManyRedirects(), "SOURCE_RELOCATED"),
                (requests.exceptions.SSLError(), "TLS_ERROR"), (ssl.SSLError(), "TLS_ERROR"),
                (socket.gaierror(), "DNS_ERROR"), (requests.ConnectionError(socket.gaierror()), "DNS_ERROR"),
                (requests.ConnectionError(ssl.SSLError()), "TLS_ERROR")]:
            with self.subTest(exc=type(exc).__name__):
                self.assertEqual(category, d.classify(exc))

    def test_aws_is_never_an_agency_error(self):
        for exc in [ClientError({"Error": {"Code": "AccessDenied", "Message": "private"},
                                 "ResponseMetadata": {"HTTPStatusCode": 403}}, "GetObject"),
                    EndpointConnectionError(endpoint_url="private"), OSError("private")]:
            self.assertEqual("INFRASTRUCTURE_ERROR", d.classify(exc))

    def test_parser_diagnostics_never_return_source_text(self):
        cases = [
            (BadZipFile("private"), "DOCUMENT_CORRUPT"),
            (ValueError("Missing EDD headers"), "MISSING_REQUIRED_COLUMNS"),
            (ValueError("Unexpected NC headers"), "MISSING_REQUIRED_COLUMNS"),
            (ValueError("Ambiguous EDD headers"), "SCHEMA_CHANGED"),
            (ValueError("Invalid NC count"), "DATA_VALIDATION_FAILURE"),
            (ValueError("Invalid isoformat string: 'private'"), "DATA_VALIDATION_FAILURE"),
            (ValueError("Stale EDD workbook"), "SOURCE_STALE"),
            (ValueError("Expected one NC CSV export"), "SOURCE_RELOCATED"),
            (ValueError("Empty EDD workbook"), "EMPTY_DOCUMENT"),
            (ValueError("NC filing lost a worksite"), "UNEXPECTED_RECORD_COUNT"),
            (KeyError("private"), "PARSER_EXCEPTION"),
            (RuntimeError("private URL, HTTP_404, Missing EDD headers"), "UNKNOWN"),
        ]
        for exc, expected in cases:
            self.assertEqual(expected, d.classify(exc))
            self.assertNotIn("private", d.SUMMARY[d.classify(exc)])


class Retry(unittest.TestCase):
    def test_bounded_exponential_backoff_and_jitter(self):
        op = Mock(side_effect=[TimeoutError(), http(503), socket.gaierror(), b"data"])
        waits = []
        self.assertEqual(b"data", d.retry(op, 3, sleep=waits.append, jitter=lambda: 0.5))
        self.assertEqual([0.625, 1.125, 2.125], waits)
        op = Mock(side_effect=ConnectionResetError())
        with self.assertRaises(ConnectionResetError):
            d.retry(op, 20, sleep=lambda _: None)
        self.assertEqual(4, op.call_count)

    def test_retry_after_seconds_and_http_date(self):
        for hint in ("5", format_datetime(f.NOW + dt.timedelta(seconds=5), usegmt=True)):
            op = Mock(side_effect=[http(429, hint=hint), b"data"])
            waits = []
            self.assertEqual(b"data", d.retry(op, 1, sleep=waits.append, now=lambda: f.NOW))
            self.assertEqual([5], waits)

    def test_defer_long_or_broken_retry_after_and_do_not_retry_access_restrictions(self):
        for exc in [http(503, hint="40"), http(429, hint="broken"), http(401), http(403), http(404), http(501),
                    http(503, data=b"Please verify you are human"), requests.exceptions.SSLError(),
                    requests.exceptions.ProxyError(), d.Failure("SCHEMA_CHANGED"),
                    d.Failure("CAPTCHA_DETECTED"), EndpointConnectionError(endpoint_url="private")]:
            op = Mock(side_effect=exc)
            with self.assertRaises(type(exc)):
                d.retry(op, 2, sleep=lambda _: self.fail("must defer to the next run"))
            op.assert_called_once_with()


class Documents(unittest.TestCase):
    def assert_document_error(self, expected, payload, kind, mime=None):
        with self.assertRaises(d.Failure) as caught:
            d.inspect_document(payload, kind, mime)
        self.assertEqual(expected, caught.exception.category)
        self.assertNotIn("private", str(caught.exception))

    def test_current_approved_formats(self):
        d.inspect_document(f.workbook(), "xlsx", "application/octet-stream")
        d.inspect_document(f.fixture_fetch(f.NC_FILE, 1), "CSV", "text/csv; charset=utf-8")
        d.inspect_document(f.fixture_fetch(f.NC_PAGE, 1), "html")
        d.inspect_document(b"<html><body><a href='/login'>Log in</a></body></html>", "html")
        d.inspect_document(b"%PDF-1.4\nexample\n%%EOF\n", "pdf", "application/pdf")
        d.inspect_document(b'{"data":[1]}', "json", "application/json")

    def test_html_substitutions_and_challenges(self):
        for payload, category in [
                (b"<html>Maintenance</html>", "UNEXPECTED_CONTENT_TYPE"),
                (b"<title>Login</title>", "AUTHENTICATION_REQUIRED"),
                (b"<form><input type='password'></form>", "AUTHENTICATION_REQUIRED"),
                (b"<h1>Access denied</h1>", "HTTP_403"),
                (b"<title>Just a moment ...</title>", "CAPTCHA_DETECTED"),
                (b"<body>Verify that you are a human</body>", "CAPTCHA_DETECTED")]:
            for kind in ["xlsx", "csv"]:
                self.assert_document_error(category, payload, kind, "text/html")
        self.assert_document_error("UNEXPECTED_CONTENT_TYPE", b"a,b\n1,2\n", "csv", "text/html")

    def test_empty_and_damaged_files(self):
        for kind in ("xlsx", "csv", "html", "json", "pdf", "xls"):
            self.assert_document_error("EMPTY_DOCUMENT", b"\xef\xbb\xbf   \n", kind)
        for data, kind in [(f.workbook()[:-80], "xlsx"), (b"a,b\n1", "csv"),
                           (b'a,b\n1,"private', "csv"), (b'[{"private"', "json"),
                           (b"<html><body><p>partial</p>", "html"), (b"%PDF-1.3\n", "pdf"),
                           (b"private", "xls")]:
            self.assert_document_error("DOCUMENT_CORRUPT", data, kind)
        fake = BytesIO()
        with ZipFile(fake, "w") as archive:
            archive.writestr("xl/workbook.xml", b"private")
        self.assert_document_error("DOCUMENT_CORRUPT", fake.getvalue(), "xlsx")
        self.assert_document_error("SCHEMA_CHANGED", b"Company;Employees\nA;15\n", "csv")


class Validation(unittest.TestCase):
    def test_real_parser_contracts_and_site_counts(self):
        notices, info = ca_xlsx.validate_ca_report(f.workbook(), {})
        result = d.analyze("CA", notices, None, f.NOW, period=info["period"])
        self.assertEqual("2026", result["period"])
        self.assertEqual("2026-08-13", result["newest_notice_date"])
        rows, count = nc_csv.parse_csv(f.fixture_fetch(f.NC_FILE, 1), 2026, None, [])
        result = stats(rows, parsed=count)
        self.assertEqual((2, 1, 0), (result["parsed"], result["accepted"], result["duplicates"]))
        self.assertEqual([], result["warnings"])

    def test_bad_data_blocks_publication(self):
        for field, values in {
                "company": [None, "", " ", "Unknown", "n/a", 12], "notice_id": ["", None],
                "notice_date": ["1980-01-01", "2027-04-42", "20260401", "2099-01-01", "private"],
                "effective_date": ["1900-01-01", "2088-02-01", 12345],
                "state": ["CA"], "worksites": [[], [{"employees_affected": -1}], [{"effective_date": "broken"}]],
                "employees_affected": [-1, 1.2, "1", True, Decimal("1.5"), Decimal("NaN"), 5_000_001],
        }.items():
            for value in values:
                with self.subTest(field=field), self.assertRaises(d.Failure) as caught:
                    stats([filing(**{field: value})])
                self.assertEqual("DATA_VALIDATION_FAILURE", caught.exception.category)
        with self.assertRaises(d.Failure) as caught:
            stats([])
        self.assertEqual("UNEXPECTED_RECORD_COUNT", caught.exception.category)
        with self.assertRaises(d.Failure):
            d.analyze("CA", [filing(state="CA", notice_date=None)], {}, f.NOW)

    def test_unknowns_are_preserved_and_thresholds_can_be_overridden(self):
        result = stats([filing(notice_date=None, employees_affected=None), filing(2, employees_affected=0)])
        self.assertFalse(result["warnings"])
        with patch.dict(d.STATE_THRESHOLDS, NC={"max_employees": 30}):
            with self.assertRaises(d.Failure):
                stats([filing()])
            self.assertEqual(1, stats([filing()], thresholds={"max_employees": 37})["accepted"])
        with self.assertRaises(ValueError):
            stats([filing()], thresholds={"misspelt": 1})

    def test_source_specific_fields_and_dates(self):
        limits = {"required_fields": ["source_notice_number", "employees_affected"]}
        with self.assertRaises(d.Failure):
            stats([filing()], thresholds=limits)
        self.assertEqual(1, stats([filing(source_notice_number="123", employees_affected=0)],
                                  thresholds=limits)["accepted"])
        with self.assertRaises(d.Failure):
            stats([filing(effective_date="2026-12-01", effective_end_date="2026-10-15")])
        with self.assertRaises(ValueError):
            stats([filing()], thresholds={"required_fields": ["unsupported"]})

    def test_quiet_replay_corrections_and_reordering(self):
        rows = [filing(i) for i in range(10)]
        baseline = stats(rows)
        self.assertEqual(baseline, stats(reversed(rows), baseline))
        rows[0]["employees_affected"] = Decimal("150")
        rows[1]["status"] = "withdrawn"
        corrected = stats(rows, baseline)
        self.assertEqual(baseline, corrected)
        self.assertNotIn("private", json.dumps(corrected).lower())

    def test_disappearance_even_with_equal_count_is_advisory(self):
        rows = [filing(i) for i in range(10)]
        baseline = stats(rows)
        changed = stats(rows[:9] + [filing(50)], baseline)
        self.assertEqual(1, changed["missing_count"])
        self.assertEqual(["historical_disappearance"], changed["warning_reasons"])
        self.assertEqual(["UNEXPECTED_RECORD_COUNT"], changed["warnings"])
        partial = stats(rows[:5], baseline)
        self.assertEqual(["record_decrease", "historical_disappearance"], partial["warning_reasons"])

    def test_increases_in_duplicate_and_rejected_rates(self):
        rows = [filing(i) for i in range(10)]
        baseline = stats(rows)
        result = stats(rows + rows[:3], baseline, rejected=2)
        self.assertEqual((15, 10, 2, 3), tuple(result[k] for k in ("parsed", "accepted", "rejected", "duplicates")))
        self.assertEqual(["rejected", "duplicates"], result["warning_reasons"])
        self.assertEqual(["DATA_VALIDATION_FAILURE"], result["warnings"])
        self.assertFalse(stats(rows + rows[:3], result, rejected=2)["warnings"])

    def test_annual_rollover_and_rolling_publication_window(self):
        rows = [filing(i) for i in range(10)]
        baseline = stats(rows, period=2025)
        result = stats([filing(25)], baseline, period=2026)
        self.assertEqual(0, result["missing_count"])
        self.assertEqual([], result["warnings"])
        with self.assertRaises(d.Failure) as caught:
            stats(rows, result, period=2025)
        self.assertEqual("SOURCE_STALE", caught.exception.category)
        rolling = stats([filing(30, notice_date="2026-12-22")], stats(rows), thresholds={"rolling_days": 30})
        self.assertEqual([], rolling["warnings"])
        self.assertEqual(0, rolling["missing_count"])

    def test_history_is_small_deterministic_and_dynamo_compatible(self):
        rows = [filing(i) for i in range(5000)]
        baseline = stats(rows)
        self.assertTrue(baseline["history_sampled"])
        self.assertLess(len(json.dumps(baseline)), 90000)
        restored = TypeDeserializer().deserialize(TypeSerializer().serialize(baseline))
        result = stats(reversed(rows + [filing(5001)]), restored)
        self.assertFalse(result["warnings"])
        self.assertEqual(0, result["missing_count"])
        with self.assertRaises(d.Failure) as caught:
            stats(rows[:1], {**restored, "history": "broken!"})
        self.assertEqual("INFRASTRUCTURE_ERROR", caught.exception.category)


if __name__ == "__main__":
    unittest.main()
