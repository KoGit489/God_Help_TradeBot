# God_Help_TradeBot

Private workspace for a Webull trading bot; test and validate before live trading.

## Current status

The installed sandbox strategy enters one ticker per day by default, only
from **04:00 to before 07:00 Eastern**. It buys bullish reads and shorts
bearish reads, including fallback, using available buying power in whole
shares. After a fill it monitors a 10% protective stop and looks for a
confirmed reversal before 15:59 (earlier on short sessions). It does not
liquidate on the clock; neither the stop price nor a peak fill is guaranteed.
See [deployment and strategy details](./DEPLOY.md) for the review loggers,
safe updater and recovery checks.

The broker-independent foundation includes:

- Explicit price, position-value, and dollar-risk guardrails.
- Decimal-based position sizing and take-profit planning.
- Deterministic paper-mode candidate screening using price, momentum, volume, spread, and range position.
- Virtual cash, positions, market/limit/stop fills, and long OCO-style target/stop behavior.
- U.S. trading-session detection with holiday and early-close handling.
- Webull sandbox adapter backed by the official OpenAPI SDK: authenticated quotes,
  positions, real order previews, and simulated place/cancel against `api.sandbox.webull.com`.
- No live trading: `live_mode` cannot be enabled and production endpoints are never used.

Sandbox credentials come from Webull OpenAPI Management; the bot targets the
configured **sandbox margin account** for shorts. Verify the selected account
with `god-help-tradebot --check-account`; do not print credentials.

Run the tests with:

```powershell
$env:PYTHONPATH = "$PWD\src"
py -3 -m pytest -q
```

Sandbox setup:

1. Copy `.env.example` to `.env` in the project root.
2. Fill in the Webull sandbox credentials only.
3. Keep `.env` local and uncommitted; it is already ignored by Git.
4. Follow the [sandbox startup checks](./DEPLOY.md) before enabling entries.
