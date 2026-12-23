# Collector header regression cases

Each JSON file records one reviewed rename. The offline gate reconstructs a report from a safe list of header labels and a column index. Synthetic records and expected results live in the trusted harness. The model cannot change those records or expectations.

Run `build/check311/bin/python -B scripts/test_repair_gate.py` to replay all existing fixtures and both example proposals. See [the repair policy](../../../docs/repair-gate.md) for details.
