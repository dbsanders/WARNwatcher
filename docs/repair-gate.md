# Offline collector repair gate

The first automated repair class covers **one renamed required header** in California's EDD workbook or North Carolina's Commerce CSV. A repair adds a reviewed spelling to one state's [format configuration](../lambda/ingest/formats/) and creates one [regression fixture](../scripts/repair/fixtures/). Both configurations start empty. Enabling incident detection or running these tests does not enable new labels, downloads or notifications.

## Evidence boundary

The collector calls `repair_formats.schema(state, content)` on a validated source and on the failed export. Compare the last validated schema for the same collector with the newly observed one. For North Carolina, use the corresponding annual export. A landing page is unsuitable evidence. The examples in `expected_schema()` support local demonstrations only. Missing prior evidence requires review.

Only normalized labels from the [reviewed vocabulary](../lambda/ingest/repair_formats.py) survive. Other nonempty labels become `<opaque>` and blank cells become `<blank>`. Document text, records, filenames, worksheet names, formulas, error messages and URLs stay out of the gate. Extraction returns an empty list for unsupported or unreadable input. It limits reports to 16 MiB and 64 columns. XLSX inspection additionally caps expanded size at 64 MiB, ZIP entries at 256 and sheets at 32. The CSV header must fit within the first 8 KiB.

Use `candidate(state, expected, observed)` to determine eligibility before starting an automated repair. Recheck the same pair in a clean trusted checkout immediately before publication. A candidate requires all of the following.

- Both schemas have the same width, a single changed position and no opaque, blank or duplicate semantic fields.
- The earlier layout has every required group. The changed layout lacks exactly one group and the new label represents that same field.
- The replacement is listed under the intended state and field in `CATALOG`. Existing synonyms and previously accepted aliases are already supported. They cannot trigger another repair.
- California distinguishes notice and receipt dates. North Carolina distinguishes per-site counts from company totals. A generic count such as “affected employees” cannot repair a North Carolina site count. If an alternative required column is still present, the failure needs separate diagnosis.

Escalate all other changes. Examples include renamed sheets, multiple changes, ambiguous counts, unknown columns, access restrictions and errors outside the two parsers. Never use an arbitrary header from an agency document as the proposed spelling.

## Trusted validation

The [gate](../scripts/repair/gate.py) accepts two small UTF-8 JSON objects. The trusted incident projection contains exactly `state`, `expected` and `observed` and is limited to 4 KiB. The model may supply only `state`, `field` and `alias`, up to 512 bytes. For example, an observed change from `no. of employees` to `impacted workers` in California permits this response.

```json
{"state":"CA","field":"employees affected","alias":"impacted workers"}
```

The response must equal the independently derived proposal. Duplicate JSON keys, arbitrary paths, code, explanations, unknown fields and mismatched labels fail validation. The incident must come from the trusted evidence step. The gate cannot authenticate an incident or detect its recovery on its own.

The gate reconstructs the old and failed layouts with the same synthetic rows. It requires a header error on the old parser and a failed pipeline run retaining the previous snapshot. It temporarily overrides only the configuration bytes in memory and runs both actual parsers and the shared collection pipeline. It checks the following outcomes.

1. Both historical samples retain their results and known identifiers, including California's legacy ID.
2. The changed report parses identically, retains both original filings, links back to the prior snapshot and produces zero simulated deliveries.
3. An unchanged second run leaves the snapshot untouched. A genuine correction from 70 to 71 workers produces exactly one new revision for the same filing. The other filing and the original first-seen time remain intact.
4. Repeating that correction and replaying the historical report cause no simulated deliveries or rollback. Previous regression fixtures must also pass.

The data source, snapshot store and clock are local. The gate imports no Lambda handler and uses no cloud credentials. It checks the shared pipeline's correction behavior and both California parser modes. California's existing production handler still uses its legacy ID and dispatch paths. Run the separate mocked ingestion and collection suites to check those paths. A synthetic pass cannot establish the completeness of a real report.

## Local rehearsal

Run from the project root with Python 3.11 and the dependencies in `scripts/requirements-dev.txt`. This example uses an ephemeral pair of JSON inputs and leaves the repository untouched.

```bash
build/check311/bin/python -B - <<'PY'
import json
from pathlib import Path
import subprocess
import sys
import tempfile

sys.path.insert(0, "lambda/ingest")
import repair_formats

old = repair_formats.expected_schema("CA")
new = ["impacted workers" if label == "no. of employees" else label for label in old]
incident = {"state": "CA", "expected": old, "observed": new}
proposal = {"state": "CA", "field": "employees affected", "alias": "impacted workers"}
with tempfile.TemporaryDirectory() as d:
    folder = Path(d).resolve()
    for name, value in [("incident", incident), ("proposal", proposal)]:
        (folder / name).write_text(json.dumps(value))
    subprocess.run([sys.executable, "-B", "scripts/repair/gate.py",
                    "--incident", folder / "incident", "--proposal", folder / "proposal"], check=True)
PY
build/check311/bin/python -B scripts/test_repair_gate.py
build/check311/bin/python -B scripts/test_collection.py
build/check311/bin/python -B scripts/test_run_collection.py
build/check311/bin/python -B scripts/test_ingestion.py
```

After the example alias has been installed, reusing that proposal is deliberately rejected. The automated tests create isolated temporary configurations to keep exercising the policy.

## Producing a reviewable patch

Use a fresh checkout of the trusted base without any model-edited files. Pass the same authenticated incident projection and untrusted proposal to `scripts/repair/gate.py --incident <file> --proposal <file> --apply`. This option writes two local files. The example above would change `lambda/ingest/formats/CA.json` and create `scripts/repair/fixtures/CA-impacted-workers.json`. The fixture records the prior labels, changed column index and approved mapping. It cannot supply records, code or expected results. Output paths are derived locally, destination links are refused, and the new fixture must be created exclusively. A failure returns a nonzero exit code. Discard the entire disposable checkout on failure.

Validate again in a trusted, isolated job and compare the two files byte for byte with `gate.validate(incident, proposal)` from the original base. Verify there are no other tracked or untracked changes, run the tests against the proposed checkout and recheck incident eligibility before opening a draft. Never take an executable patch or an output path from a model. No gate command invokes Git, creates a pull request, merges or deploys.

Review the private agency evidence outside the public PR, especially date meaning, reporting period, count scope and missing records. Cross-check the private failed document against the reviewed parser with notifications disabled before any authorized rollout. If the change is inappropriate, reject the draft. To roll back an installed mapping, revert its configuration and fixture together through normal review. Preserve validated checkpoints and sent history.

## Adding support

Review the agency format and existing parser before extending the catalog. Add only unambiguous field-like labels and a separate required-group rule for each distinct meaning. A new state also needs a bounded sanitizer, an offline source fixture, an identity baseline, a real collection replay with a correction and tests for conflicting interpretations. Changes to policy, executable code or dependencies require human review outside the automated repair path.
