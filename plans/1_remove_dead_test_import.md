# Plan: Remove the unused `pytest` import from test_webapp_tiles.py

**Source:** code_review.md — "Code quality / correctness" → *test_webapp_tiles.py imports pytest but never uses it*

## Problem

`test_webapp_tiles.py:5` has `import pytest`. Nothing in the file references `pytest` — the `page`
fixture comes from `pytest-playwright` via the plugin mechanism, not from the import. Confirmed by
`pyflakes`.

## Why it matters

Marginal on its own. It is included as its own plan because it is a zero-risk, zero-dependency
cleanup that can land in the first wave and keeps `pyflakes` output clean, so future runs of the
linter surface only real findings.

## Approach

Delete line 5 (`import pytest`) and the now-redundant blank line, leaving:

```python
"""Covers zoom behavior past Lantmäteriet's max native zoom (15) for the topowebb layer."""

import re

BASE_URL = "http://localhost:5000"
```

Do not touch anything else in the file — `4_fix_out_of_range_tile_status` and
`8_gate_tile_proxy_access` both edit this file later, so keep the diff to one line. (Note
`8_gate_tile_proxy_access` adds a test that needs `pytest` again, for `@pytest.mark.gated` — deleting
it now is still right, since nothing uses it until then.)

## Files touched

- `test_webapp_tiles.py`

## Verification

```bash
python3 -m pyflakes test_webapp_tiles.py     # no output
python3 -m pytest test_webapp_tiles.py --collect-only -q --browser chromium   # still collects 7 tests
```

## Clarifications needed

None.
