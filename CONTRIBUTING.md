# Contributing

Thanks for helping. Issues and pull requests are welcome.

## Development setup

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
ruff check . && ruff format --check .
pytest
tableau-rotator demo
```

Tests never touch real AWS or Tableau. AWS calls are checked with
`botocore.stub.Stubber` (which validates parameters against the real service
model) and `moto`; Tableau calls with `responses` and the in-memory fake in
`src/tableau_rotator/fakes.py`.

## Ground rules

- Never commit real configs, ARNs, Tableau URLs, tokens or keys, including in
  tests and issue text. Use `.invalid` hostnames and `000000000000` accounts.
- Anything that writes must stay behind `--apply`, and read-only commands must
  not read secret values.
- New journal fields must not contain secret values or clear identifiers; add
  them to `_ALLOWED_DATA_KEYS` and extend `test_journal_contains_no_secrets_or_clear_identifiers`.
- Cite the vendor documentation for every new API call in the module docstring.

## Adding a destination

Implement the `Destination` protocol in `src/tableau_rotator/destinations/base.py`
(`connect`, `discover`, `deliver`, `verify`, `close`) in a new subpackage, with
tests against recorded request shapes. Use the vendor's documented REST API only;
browser automation is a non-goal. Keep runtime dependencies to `boto3` and `requests`.
