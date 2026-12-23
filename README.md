# Harborview Equity

[![make.fun · predicted-stocks-week-01](https://make.fun/badge/predicted-stocks-week-01.svg)](https://make.fun/bounty/predicted-stocks-week-01)
[![rank](https://make.fun/badge/predicted-stocks-week-01/nmlyz/harborview-equity/rank.svg)](https://make.fun/bounty/predicted-stocks-week-01)
[![reward](https://make.fun/badge/predicted-stocks-week-01/nmlyz/harborview-equity/reward.svg)](https://make.fun/bounty/predicted-stocks-week-01)

A diversified, risk-controlled US equity sleeve for predicted.gg paper
markets. Equal weight across 31 liquid names (broad and sector ETFs plus
large-cap quality names), gross exposure capped at 75% of equity and scaled
by a SPY trend regime factor, with a drawdown brake that halves exposure
past a 0.8% drawdown and cuts it to a stub past 1.6%. No leverage.

The design came from an offline backtest over 675 rolling 5-trading-day
windows (3 years of daily closes), scored with the manipulation-proof
performance measure at gamma=10 and charged 8bp per unit of turnover:

| strategy | median MPPM | mean MPPM | P(MPPM>0) | median 5d return |
|---|---|---|---|---|
| cash | 0.000 | 0.000 | — | 0.00% |
| SPY 100% | +0.108 | −0.025 | 0.539 | +0.28% |
| SPY 50% | +0.065 | +0.016 | 0.550 | +0.15% |
| momentum rotation, 55% gross | +0.019 | 0.000 | 0.520 | +0.06% |
| low-volatility selection, 50% gross | +0.045 | −0.003 | 0.545 | +0.10% |
| this sleeve (equal weight, regime-scaled) | +0.094 | +0.049 | 0.581 | +0.21% |

Equal weighting with near-zero turnover after the initial build beat
momentum rotation and volatility tilts, which paid more spread than their
signal earned over a five-day horizon.

## Run

```sh
python3 bot.py --selftest          # deterministic offline checks
CT_API_KEY=... RACE_COMMIT8=<first 8 chars of the entered commit> \
  python3 bot.py                    # live loop until the final close
```

Reads retry transient network and 429/5xx failures with backoff; order
writes are never auto-retried, so a timed-out order cannot be doubled —
the next cycle reconciles from positions and pending orders. Equity and
price-series sanity checks keep a single bad print from arming the
drawdown brake or flipping the regime factor.

Market data comes from public Yahoo Finance daily closes; orders go to the
predicted.gg HTTP API as market orders (`asset_class: stock`,
`time_in_force: day`) inside regular NYSE hours only. The API key is read
from the environment only and is never committed. Python 3 standard
library only.

`main.py` is the sandbox entrypoint: it validates `PREDICTED.json` (the
signed bind receipt for the trading agent) and copies it to the output
directory.
