# Collector validation and failure classification

[diagnostics.py](../lambda/ingest/diagnostics.py) validates an agency response and one complete reporting window. It does not contact agencies, write storage, send alerts or decide whether to dispatch a repair. The [incident evidence collector](../lambda/ingest/incidents/evidence.py) calls it before the monitored California and North Carolina paths commit data. Local trial adapters keep their own format checks.

## Processing a report

1. Use `retry` only for an approved, idempotent read. Do not wrap a whole ingestion, submission, write or notification. Preserve any stricter source-specific limit. For example, Alabama permits only one daily report request.
2. Call `inspect_document(data, kind, content_type)` before parsing. It checks the payload size, access barriers, media type, signatures and basic integrity for XLSX, XLS, CSV, HTML, PDF or JSON. It accepts an absent or generic media label if the payload passes the checks. XLSX checks include required ZIP members, checksums, encryption and total expanded size. A format check cannot prove that every row or page was published.
3. Require the adapter to verify expected headers, worksheet selection, date periods, pagination and any independent row total. Preserve explicit withdrawals and the existing correction and deduplication rules. The evidence collector separately tracks the selected worksheet title by hash and compares the approved header vocabulary. Compatible structure changes generate a warning.
4. Pass the full set of normalized filings for that period to `analyze`, including unchanged filings. Supply rejected and duplicate counts measured by the parser when available. The result contains counts, the latest notice date, warning categories and reasons, the period, and private history. Keep only the last successful result per period for comparison. Reuse an identical digest only with matching validation settings, aliases and collector version, and no intervening failure. Zero new notices is normal.
5. On a raised exception, classify it and preserve the previous checkpoint. Keep unvalidated data away from notices and alerts. Render only `SUMMARY[classify(exc)]` and approved metadata in notifications. Exception strings, response bodies, HTTP headers, confidential URLs and raw rows can contain sensitive or misleading text.

## Outcome by category

| Category | Handling |
| --- | --- |
| `HTTP_TIMEOUT`, `DNS_ERROR`, `HTTP_429`, `HTTP_5XX` | Retry the allowed read within the source budget. Escalate persistent failures to the operator. Only 500, 502, 503 and 504 are retried among server responses. |
| `HTTP_403`, `AUTHENTICATION_REQUIRED`, `CAPTCHA_DETECTED`, `TLS_ERROR` | Stop and review access, authorization or transport. Never attempt to bypass the restriction. |
| `HTTP_404`, `SOURCE_RELOCATED` | Review the current agency link and approved hosts. Never guess a replacement URL. |
| `MISSING_REQUIRED_COLUMNS`, `SCHEMA_CHANGED` | Compare sanitized schema evidence. Only a confirmed, supported, unambiguous alias change can proceed through the repair controller. |
| `UNEXPECTED_CONTENT_TYPE`, `EMPTY_DOCUMENT`, `DOCUMENT_CORRUPT` | Check the response and source availability privately. Discard a login page or challenge as repair input. |
| `UNEXPECTED_RECORD_COUNT`, `DATA_VALIDATION_FAILURE`, `SOURCE_STALE` | Compare source totals, dates, sites and reporting periods. Distinguish a hard adapter failure from an advisory statistical warning. |
| `PARSER_EXCEPTION`, `UNKNOWN` | Reproduce with sanitized fixtures and inspect the parser before changing it. |
| `MISSED_COLLECTION`, `INFRASTRUCTURE_ERROR` | Check the schedule, Lambda and storage independently of the parser. AWS service failures stay separate from agency HTTP failures. |

The retry helper caps extra attempts at three. Its initial delay is 0.5 seconds plus up to 0.25 seconds of random jitter. The base doubles on each retry. `Retry-After` seconds and HTTP dates are minimum waits. If a delay is malformed or exceeds the eight-second default per-retry budget, the helper stops and leaves the next check to the scheduler. A dropped connection can be retried. Proxy, credential and TLS errors are excluded.

The incident policy can confirm `MISSING_REQUIRED_COLUMNS`, `SCHEMA_CHANGED` and `SOURCE_RELOCATED` sooner than other failures. The broader `REPAIRABLE` set describes potential investigation categories. The [controller's eligibility check](../lambda/ingest/incidents/health.py) is narrower and requires enabled states, matching evidence and a supported change. A warning does not open an incident or authorize an automated repair.

## Thresholds and reporting windows

Set reviewed validation overrides in the existing collector policy's `thresholds.default` and `thresholds.<state>` objects. The state wins over the policy default. Unspecified values fall back to `STATE_THRESHOLDS` and then `DEFAULT_THRESHOLDS`. The following example tightens the employee safety bound globally and flags a smaller decrease for NC. It does not enable monitoring or repairs.

```json
{
  "thresholds": {
    "default": {"max_employees": 2000000},
    "NC": {"drop_percent": 15, "required_fields": ["source_notice_number"]}
  }
}
```

| Setting | Default | Meaning |
| --- | ---: | --- |
| `min_year` | 1988 | Earliest accepted full calendar year |
| `filing_future_days` | 366 | Maximum days ahead for notice, receipt, posting and processing dates |
| `effective_future_days` | 1826 | Maximum days ahead for impact and closure dates |
| `max_employees` | 5,000,000 | Largest allowed integer per filing or worksite |
| `required_fields` | empty | Additional required normalized date fields, source notice number, employee count or notice type |
| `min_baseline` | 5 | Minimum previous records for history checks or current parsed rows for rate checks |
| `drop_percent` | 20 | Percentage decrease in accepted filing count |
| `missing_percent` | 10 | Percentage of tracked historical identifiers now absent |
| `rejected_percent` | 10 | Increase in rejection rate, in percentage points |
| `duplicate_percent` | 10 | Increase in duplicate rate, in percentage points |
| `rolling_days` | 0 | Number of days including today to retain for a rolling comparison. Zero compares the caller's full period. |

The defensive date and count bounds are implementation defaults. They are not filing deadlines. Every accepted filing needs an identifier and a real employer label. California also requires a notice, receipt or processing date. Invalid full dates, reversed explicit date ranges, a mismatched state, invalid headcounts and an empty set of accepted filings fail validation. A missing optional count remains unknown. The checks do not require an impact to follow filing because retroactive reports exist.

The four statistical reasons are `record_decrease`, `historical_disappearance`, `rejected` and `duplicates`. These are advisory. Verified truncation, missing required fields or an adapter's existing completeness rule still blocks a commit. `parsed` counts source rows, `accepted` counts distinct filing identifiers and `rejected` counts parser rejections. A multi-site filing can absorb several rows. Never infer duplicate counts from parsed minus accepted.

California uses the fiscal period verified by the adapter. NC compares each annual export with its own prior successful result. A new period starts a fresh baseline. For a true rolling source, configure `rolling_days` and use a consistent window key. The rolling comparison excludes records with unknown dates and records outside the window. It uses the first available notice, receipt, processing or posting date. An adapter must fetch every page before analysis.

Private history stores a 96-bit digest of each state and filing identifier plus a three-byte date. It occupies at most 81,920 ASCII bytes per period. Beyond 4,096 distinct filings the smallest hashes form a deterministic sample, indicated by `history_sampled`. The previous sample is compared with **all** current IDs, so reordering and sample turnover cannot manufacture losses. `missing_count` then reports missing sampled IDs only. The full count comparison remains exact for nonrolling periods. Corrections retaining an ID do not count as a disappearance. A source that replaces identifiers can trigger a warning. Keep the history private because predictable public identifiers could be guessed.

## Offline checks

From the repository root with the local test environment installed, run the following commands.

```bash
build/check311/bin/python -B scripts/test_diagnostics.py
build/check311/bin/python -B scripts/test_collection.py
```

The diagnostic tests use synthetic failures, the approved parser fixtures and local DynamoDB serialization. They cover rate limits, challenges, damaged containers, unsafe fields, state overrides, annual rollover, quiet checks, corrections, lost rows, multi-site filings and bounded history. No cloud credentials are needed.
