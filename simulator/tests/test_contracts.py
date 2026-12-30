import json

from simulator.contracts import CONTRACTS_DIR, validator


def test_example_matches_schema():
    example = json.loads((CONTRACTS_DIR / "http-batch.example.json").read_text())
    validator("http-batch").validate(example)
