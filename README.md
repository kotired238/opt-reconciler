# opt-reconciler

An offline Python engine for options chains and their Greeks. It loads chain snapshots from JSON,
validates them, and reports bad market data before anything is priced.

## Status

Session 1 covers the data models (`src/opt_reconciler/models.py`):

- **Structural validation** raises `pydantic.ValidationError` for data that cannot describe a
  chain. This covers negative or zero prices, naive timestamps, quotes timestamped after the
  snapshot, an expiry before the snapshot date, duplicate contracts and unknown fields.
- **Integrity checks** via `OptionChain.issues()` report data that is well formed but wrong as a
  market:
  - `crossed`: bid > ask (a locked market is allowed)
  - `stale`: quote older than `max_staleness` (default 60 s)
  - `parity`: European put–call parity gap `(C−P) − (S·e^{−qT} − K·e^{−rT})` larger than
    `parity_tolerance` plus half the two legs' combined spread

Prices are `Decimal`. Parity assumes European exercise; for American options it is only a bound.

## Usage

```python
from pathlib import Path
from opt_reconciler.models import OptionChain

chain = OptionChain.model_validate_json(Path("fixtures/chain_xyz_corrupted.json").read_text())
for issue in chain.issues():
    print(issue.kind, issue.strike, issue.option_type, issue.detail)
```

## Fixtures

All data is synthetic, priced with Black–Scholes and quoted to the cent.

| File | Contents |
| --- | --- |
| `chain_xyz_clean.json` | XYZ, 30 days, strikes 90–110 |
| `chain_qrs_clean.json` | QRS, 93 days, strikes 230–270 |
| `chain_xyz_corrupted.json` | XYZ with a crossed 95 put, a stale 110 call and a parity break at 100 |

## Tests

```bash
.venv/bin/pytest
```
