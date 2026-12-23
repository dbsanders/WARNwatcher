"""Shared alert eligibility and employer identity for ingestion, matching and watches."""
import json
from pathlib import Path
import re
import unicodedata

APPROVED = frozenset(json.loads(Path(__file__).with_name("alert_states.json").read_text()))

# Exact, reviewed spelling variants only. Never infer corporate relationships.
ALIASES = {"lowes": "lowes companies"}
SUFFIXES = {"inc", "incorporated", "corp", "corporation", "llc", "ltd", "limited", "llp", "plc"}


def company_key(value):
    text = unicodedata.normalize("NFKC", value or "").casefold()
    words = re.findall(r"[^\W_]+", re.sub(r"[’'.]", "", text))
    while len(words) > 1 and words[-1] in SUFFIXES:
        words.pop()
    key = " ".join(words)
    return ALIASES.get(key, key)
