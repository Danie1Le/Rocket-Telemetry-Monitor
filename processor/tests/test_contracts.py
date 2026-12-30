import json

from processor.contracts import CONTRACTS_DIR, validator


def test_alert_example_matches_schema():
    example = json.loads((CONTRACTS_DIR / "alert.example.json").read_text())
    validator("alert").validate(example)
