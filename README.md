# AURUM — BTC · GOLD Market Intelligence

A self-hosted research and algorithmic-trading terminal for **Bitcoin** and **gold**. It ingests live public market data from **Binance** and **Delta Exchange**, computes a multi-timeframe technical and order-flow read, ranks **hit-and-run trade setups**, writes an **AI market brief**, executes a **paper-trading autopilot**, and **learns from every closed paper trade** by re-weighting its strategies.

> **Research software, not financial advice or production certification.** Delta India live execution is optional and requires a separate manual confirmation for every order. The exchange adapter is not production-proven until its full order lifecycle has been validated on India demo/testnet.

---

## What it does

| Capability | Implementation |
|---|---|
| Live BTC + GOLD prices | Binance spot tickers/klines + Delta Exchange mark price, with failover |
| Derivatives context | Funding rate **and its historical percentile**, annualized carry, funding interval, OI 1h/24h/7d change, long/short percentile, taker buy share, L2 order-book imbalance, perp basis |
| Gold macro overlay | FRED 10y real yield (`DFII10`), broad dollar (`DTWEXBGS`), spot XAU, and PAXG premium/discount vs spot |
| Session context | UTC session windows, liquidity tier, weekend flag, COMEX gold open/closed state |
| Technical engine | EMA 20/50/200, RSI, MACD, ATR, ADX/DI, Bollinger, stochastic, VWAP, OBV, volume z-score, Donchian, pivots, market structure, candle patterns |
| Market sentiment | Weighted composite of trend, momentum, flow, structure, derivatives and basis, plus a bounded gold macro/PAXG-premium tilt, with confidence and regime labels |
| Hit-and-run scanner | Range breakout, momentum burst, VWAP reclaim, trend pullback, liquidity sweep, range fade — across 5m/15m/1h |
| Trade planning | Entry, ATR/swing stop, TP1/TP2, R:R, risk-based quantity, **net-of-cost EV**, funding drag, session/volatility size multiplier, spread/depth/data-quality gates |
| AI brain | Google Gemini (native `generateContent`) with automatic model fallback, strict-JSON briefs and post-trade reviews; Groq and optional xAI Grok fallbacks; deterministic fallback always available |
| Execution | Paper broker with realistic fees, slippage, partial exits, stops, and funding carry; optional Delta India execution uses manually confirmed IOC-limit entries and verified reduce-only TP/SL brackets |
| Risk controls | Risk % per trade, max concurrent positions, one position per market, daily loss guard, equity floor, **portfolio heat cap**, **consecutive-loss circuit breaker**, cooldowns, leverage cap, spread/depth caps |
| Self-learning | Smoothed Bayesian win-rate + average-R strategy weights, exploration bonus, regime **and session** memory, confidence calibration, MFE/MAE and funding metrics, AI/rule-based lessons |
| Dashboard | Live WebSocket terminal, candlestick chart with EMA/VWAP/Bollinger/RSI and trade levels, scanner, separate paper and Delta live position panels, equity curve, journal |

### Why PAXG for gold?

Gold spot (XAU/USD) is closed on weekends and needs a metals broker feed. **PAXG** is tokenized physical gold that trades 24/7 against USDT on Binance, so it gives a continuous, executable gold proxy with real order-book and funding data. AURUM reads **Binance PAXGUSDT** as the primary gold market. AURUM queries PAXGUSD on Delta India. When turnover is below the cross-venue threshold, it uses Binance perpetual mark/index basis where available. Gold macro context comes from FRED real yields, the broad dollar, and spot XAU, while the PAXG premium/discount vs spot is shown as a token-basis risk.

---

## Quick start (Windows)

```bat
cd aurum
run.bat
```

The launcher creates `.venv`, installs dependencies, opens `http://127.0.0.1:8000`, and starts the server.

Manual start:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m app.auth --if-missing
.\.venv\Scripts\python.exe -m app
```

Python 3.11+ is required. Public market data needs no API keys.

---

## Add an AI brain (optional)

Copy `.env.example` to `.env` and fill in the providers you use:

```ini
# Google Gemini — primary brain
GEMINI_API_KEY=...
GEMINI_MODEL=gemini-3.5-flash-lite
GEMINI_FALLBACK_MODELS=gemini-3.1-flash-lite,gemini-flash-lite-latest

# Groq — automatic fallback when Gemini is unavailable
GROQ_API_KEY=gsk_...
GROQ_MODEL=openai/gpt-oss-120b
GROQ_FALLBACK_MODELS=qwen/qwen3.8-27b,openai/gpt-oss-20b

# Optional xAI Grok fallback
XAI_API_KEY=...
GROK_MODEL=grok-4.3
```

Restart the server. The header shows `AI · GEMINI`; if Gemini is rate-limited or
down, AURUM tries Groq and then xAI Grok when their keys are configured. With no keys it shows `LOCAL ENGINE` —
the quantitative engine and deterministic brief remain fully functional.

Provider calls are server-side only, rate-limited by the brief interval, and fail
over automatically. AI output is parsed as strict JSON and sanitized; the numeric
trade decisions are deterministic, not delegated to the LLM.

---

## How the decision engine works

### 1. Market read

For each symbol and timeframe (5m, 15m, 1h) the engine computes:

- **Trend** — price vs EMA20/50/200, EMA stack, slope, ADX/DI, structure, VWAP.
- **Momentum** — RSI, MACD histogram normalized by ATR, stochastic, 3-bar ROC.
- **Flow** — signed volume z-score, OBV slope, taker buy share, order-book imbalance.
- **Structure** — support/resistance proximity, Donchian breaks, candle patterns.
- **Derivatives** — funding **percentile rank and z-score** against recent settlements (contrarian), OI 1h/24h change **confirmed or diverging from price**, crowded long/short percentile.
- **Cross-venue** — Binance perp mark/index basis; Delta basis only when Delta has real turnover.
- **Macro (gold)** — 10y real yield trend/percentile, broad-dollar trend/percentile, spot XAU. A falling real yield and weaker dollar are tailwinds; the tilt is bounded and deliberately slow.
- **Token basis (gold)** — PAXG premium/discount vs spot XAU, used as a small mean-reversion tilt and a risk flag.

The weighted score is clamped to **−100…+100** and blended across timeframes (1h 45%, 15m 35%, 5m 20%). Confidence penalizes disagreement, thin data, stale candles, wide spreads, extreme basis, and low-liquidity sessions.

### 2. Hit-and-run scanner

Each setup is detected only when its trigger is **fresh** (e.g. a breakout of the prior 20-bar high on this candle, not five candles ago). Scores add trend/flow/derivative alignment, multi-timeframe agreement, volume expansion, ADX, pattern confirmation, **learned strategy weight**, regime **and session** performance, and subtract spread cost. Only one best idea per timeframe/direction is surfaced.

Before a setup is actionable the scanner requires:

- score ≥ `min_score`;
- **net expectancy ≥ 0.05R after round-trip fees, slippage, the quoted spread and expected funding carry**;
- no large-sample empirical veto (see below);
- spread ≤ `max_spread_bps` and top-of-book depth ≥ `min_depth_usd`;
- data quality ≥ 55;
- for gold, COMEX must be open unless the setup is strong enough to justify the thin session.

In paper mode, a four-hour setup that clears every check above and has no four-hour validation result can open as a **Paper trial**. A failed validation still blocks it. The scanner shows why autopilot is waiting, and the trade journal labels trial fills. Live Delta orders require the full validation rules and manual confirmation.

Position size is scaled down in low-liquidity sessions, weekends, closed COMEX hours, high ATR percentile and thin books. The trade plan uses the larger of 1×ATR, 12 bps of price, and 1.5× spread as the stop buffer, adjusted to the nearest swing. TP1 = 1R (bank half), TP2 = 2R (runner). Range fades use 0.9R/1.5R.

The **Paper trading brain** runs on the server using exchange quotes and closed candles. It ranks eligible setups by estimated return after costs within each validation tier. It blends the estimate with the strategy's average realized return, weighting the paper history by at most 50%. It checks the live quote again before opening and records its decision in the journal.

While autopilot is enabled, the brain reassesses its automatic positions on two timeframes. It can move the stop to the entry price after a gain of at least 0.75R when the entry signal weakens. It can exit at the simulated executable quote when both timeframes strongly oppose the position. Existing stops, targets, and time exits continue to operate when autopilot is off. The risk desk shows entry decisions and the position cards show management decisions. No external AI key is required for these decisions.

### 3. Self-learning loop

Every closed trade updates:

```
smoothed_win_rate = (wins + 5) / (trades + 10)
avg_r             = sum_r / trades
weight            = 0.55 + 0.95 * smoothed_win_rate + 0.18 * clamp(avg_r, -1, 1)
weight            = shrink_toward_1_until_6_trades(weight)
```

- Under-sampled strategies receive a small **exploration bonus**, so they are not starved of data.
- Performance is grouped by **symbol × regime** and **symbol × UTC session**; the scanner down-weights contexts that have historically lost.
- Confidence buckets are calibrated against realized win rate.
- MFE/MAE, funding paid and entry spread are recorded for every round trip, so the model can distinguish bad entries from bad exits.
- After each exit, a deterministic lesson is written immediately; if an LLM is configured, a richer post-mortem replaces it asynchronously and can nudge the strategy weight by at most ±0.15.

This is deliberately **online adaptive weighting, not an unbounded neural net** — it cannot hallucinate trades, and sample-size shrinkage prevents one lucky trade from dominating. It is a learning system, not a guarantee of profit.

### 4. Empirical calibration from real candles

`tools/optimize.py` replays the scanner on Binance BTC and PAXG candles: 120 days at 5m, 15m and 1h, and 1,000 days at 4h. It checks 4h pullbacks separately on the preceding 600 days, with independent indicator warm-up and no positions crossing the boundary.

- entry at the next candle open after the signal (no look-ahead);
- ATR/swing stops wide enough to keep estimated execution costs at or below 0.25R; half exits at TP1 and the remainder trails toward TP2 (3R on 4h);
- a conservative intrabar rule that resolves a bar touching both stop and target in favour of the stop;
- round-trip fees, slippage and a spread floor deducted from every trade;
- time stop at the configured maximum hold for that timeframe.

Results are stored in `data/calibration.json` as per setup/symbol/timeframe cells with trade count, TP1/TP2/stop hit rates, net expectancy in R, and a lower confidence bound. The scanner then:

- blends the empirical net expectancy into the model's net EV, shrunk toward the model value by sample size (`n / (n + 80)`); costs are deducted once, not twice. The shrink is one-sided for losers: a measured negative cell is never rescued by the heuristic model, whose reference is capped at zero;
- scales position size down when the lower bound is weak, never up beyond 1.1×;
- nudges the setup score by at most ±5 points;
- **vetoes a setup entirely** only when a cell has ≥120 replay trades and its lower-bound net expectancy is below −0.20R.

Cells with fewer than 20 trades are ignored, so a quiet setup simply keeps the model estimate. Refresh the table any time with:

```
.\.venv\Scripts\python.exe tools\optimize.py --days 120
```

The API reloads the file automatically on the next scan; no restart is needed. This is walk-forward in spirit but not a guarantee: one 120-day window can still be regime-specific, and the replay approximates portfolio overlap rather than simulating every simultaneous position.

**4h qualification.** Only shallow EMA-trend pullbacks are eligible for paper execution on 4h. For the same instrument and direction, the lower confidence bound on mean net R must exceed zero in both windows. The GOLD long pullback earned +0.273R per trade across 102 recent signals but lost 0.104R per trade across 57 earlier signals. None of the four instrument/direction pairs qualified. The dashboard reports the qualifying count separately from the pooled averages. Historical net R excludes funding.

### 5. Risk & execution

- Paper risk per trade defaults to **0.75% of equity**; paper quantity is derived from stop distance and a session/volatility size multiplier. Delta live quantity is selected manually in the order ticket.
- Notional is capped at **5× equity**; one position per market; max 3 concurrent.
- **Portfolio heat** (sum of open initial risk) is capped at **3% of equity**; a new trade is rejected if it would breach the cap.
- Daily loss guard defaults to **3% of starting equity**; when hit, new risk is blocked.
- **Consecutive-loss circuit breaker** pauses new risk for 120 minutes after 4 straight losses.
- Entry/exit fees 5 bps, slippage 2 bps, and entries cross **half the quoted spread**. Exits are polled, not look-ahead perfect.
- **Perpetual funding is charged to paper P&L** at each settlement boundary using the live rate and the venue's actual interval (8h BTC, 4h PAXG). Missed settlements are caught up after downtime.
- TP1 banks 50%, moves stop to break-even; after TP1 the stop trails at 1.4×ATR.
- Stalled trades exit on a timeframe-aware time stop.

The **autopilot** is on by default but executes **paper trades only**. Turn it off from the Risk Desk or settings.

---

## Architecture

```
Binance spot + USDT-M futures ─┐
FRED real yields / broad USD ──┤
gold-api spot XAU ─────────────┼─► ExchangeHub + MacroDesk ─► Analysis (6 components × 3 TFs)
Delta Exchange v2 public API ──┘                                      │
                                                                      ▼
                                                          Hit & Run Scanner ──► Opportunities
                                                                      │
                       ┌──────────────────────────────────────────────┼────────────────────┐
                       ▼                                              ▼                    ▼
                AI Brain (optional)                          Paper Broker          Learning Loop
           Gemini → Groq → local engine                risk, fees, funding,     weights, regimes,
                       │                                TP/trail, heat cap      sessions, calibration
                       └──────────────► FastAPI + WebSocket ◄────────────────────────────┘
                                                │
                                       Live dashboard (vanilla JS)
```

```
aurum/
  app/
    main.py        FastAPI routes, WebSocket, static mount
    engine.py      refresh loop, state assembly, autopilot, AI scheduling
    exchange.py    Binance + Delta clients, normalized snapshots
    sessions.py    UTC session, liquidity and COMEX-gold context
    macro.py       FRED real yield / broad dollar, spot XAU, PAXG premium
    indicators.py  technical indicator library
    analysis.py    component scoring, regime, confidence, levels
    scanner.py     setup detection + trade plans + net-EV ranking
    learning.py    adaptive weights, performance, calibration, lessons
    broker.py      paper execution, funding carry, exit management
    brain.py       LLM provider chain + deterministic fallback
    db.py          SQLite schema and persistence
    config.py      symbols, timeframes, defaults, env
  web/             dashboard (HTML/CSS/JS + vendored lightweight-charts)
  data/aurum.db    runtime database (created on first run)
```

---

## Configuration

All defaults live in `app/config.py` and can be overridden in `.env`. Risk values can also be changed live in the UI and persist in SQLite.

| Env | Default | Meaning |
|---|---|---|
| `AURUM_STARTING_EQUITY` | 10000 | Paper account size |
| `AURUM_RISK_PCT` | 0.75 | Paper risk per trade, % of equity |
| `AURUM_MAX_POSITIONS` | 3 | Concurrent paper positions |
| `AURUM_MAX_DAILY_LOSS_PCT` | 3.0 | Daily loss guard |
| `AURUM_MIN_SCORE` | 64 | Minimum actionable scanner score |
| `AURUM_AUTO_TRADE` | true | Paper autopilot |
| `AURUM_FEE_BPS` / `SLIPPAGE_BPS` | 5 / 2 | Execution costs |
| `AURUM_LEVERAGE_CAP` | 5 | Max notional / equity |
| `AURUM_COOLDOWN_MIN` | 25 | Per-market re-entry cooldown |
| `AURUM_MAX_PORTFOLIO_HEAT_PCT` | 3.0 | Sum of open initial risk / equity |
| `AURUM_MAX_CONSECUTIVE_LOSSES` | 4 | Loss-streak circuit breaker |
| `AURUM_LOSS_PAUSE_MIN` | 120 | Pause after a losing streak |
| `AURUM_MIN_DEPTH_USD` | 20000 | Minimum top-of-book depth |
| `AURUM_MAX_SPREAD_BPS` | 12 | Maximum quoted spread |
| `AI_BRIEF_INTERVAL` | 180 | Seconds between LLM briefs |

The server binds to `127.0.0.1` by default. The Windows launcher prompts for an initial password for `admin`. For manual or container installs, run `python -m app.auth --if-missing` against the service database. Sign in with that account and use Settings to change the password or sign out. Sessions last 30 days. To recover access, run `python -m app.auth --username admin` on the server. Resetting the password signs out all browsers.

---

## Running the single-user service

Run one AURUM process per database. The scanner, autopilot and exchange reconciliation run in that process. Use the service account’s Python environment and configure its supervisor to restart the process on failure. Set `AURUM_ENV_FILE` in the service environment to select a private configuration file. Set `AURUM_DB` to a local SQLite path outside synchronized folders. Restrict both directories to the service account. The Delta setup dialog writes verified credentials to the selected configuration file.

For remote access, use HTTPS or an encrypted private network. If you terminate TLS at a reverse proxy, forward the original Host header, HTTPS scheme and WebSocket upgrades, and configure Uvicorn to trust only your proxy. Monitor `/health` for process availability and `/ready` for fresh market data with a completed analysis. Detailed feed status is available after sign-in at `/api/health`.

Before upgrading, take a SQLite online backup or stop the service before copying its database. Restore the backup to a separate directory and run `PRAGMA integrity_check` against the restored file. Test the release in paper mode on that copy with separate configuration and live execution disabled. For a rollback, stop the service and restore the matching application version and database backup together.

## API

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/state` | Full dashboard snapshot |
| GET | `/api/chart/{BTC\|GOLD}?tf=15m` | Candles, EMA/VWAP/BB, RSI, plan |
| GET | `/api/scanner` | Ranked opportunities |
| GET | `/api/brief?refresh=true` | AI/deterministic market read |
| POST | `/api/trade/open` | Open a paper trade, or submit a manually selected contract quantity when Delta live is armed |
| POST | `/api/trade/{id}/close` | Close a paper or Delta position |
| GET | `/api/performance` | KPIs, equity curve, calibration |
| GET | `/api/calibration` | Empirical replay summary and per-cell edge |
| GET | `/api/trades`, `/api/lessons` | Journal data |
| POST | `/api/settings` | Update risk/automation |
| POST | `/api/reset` | Reset paper account |
| WS | `/ws` | Live state stream |

Interactive API docs: `http://127.0.0.1:8000/docs`.

---

## Commercialization checklist

This repository is a complete single-tenant product core. Before selling it as a multi-user SaaS you still need:

1. **Auth & tenancy** — accounts, sessions, per-user databases/accounts, RBAC.
2. **Billing** — Stripe subscriptions, plan limits, trial handling.
3. **Live brokerage adapter** — validate the Delta adapter on the exchange demo environment and provide tenant-specific custody, permissions and reconciliation before offering shared brokerage access.
4. **Compliance** — jurisdiction-specific licensing, risk disclosures, suitability checks, audit logs, data retention. Signal software can be regulated as investment advice in many jurisdictions.
5. **Operations** — Postgres, Redis, background workers, monitoring/alerting, backups, secrets manager, TLS/reverse proxy, rate limiting.
6. **Model governance** — walk-forward backtesting, out-of-sample validation, drift monitoring, and a change log for weights. Never market historical results as guaranteed future performance.

The AI provider keys and exchange credentials must remain server-side; the browser never receives them.

---

## Troubleshooting

- **Binance unavailable in your region** — the client tries `data-api.binance.vision`, then `api.binance.com`, then falls back to Delta candles. Futures context is optional; the engine degrades gracefully and shows `DEGRADED`.
- **No scanner rows** — the threshold is deliberately selective. Lower `AURUM_MIN_SCORE` or wait for volume expansion. A quiet tape should produce no trades.
- **AI shows local engine** — add a key to `.env` and restart. The app is fully functional without one.
- **Port in use** — change `AURUM_PORT` in `.env`.
- **Reset everything** — use *Reset paper account* in settings, or delete `data/aurum.db` while the server is stopped.

---

## Delta live setup

Use **Risk Desk → Settings** to paste a Delta Exchange API key and secret. Credentials are sent to the server only and are never returned to the browser. After successful verification they are saved in the server-side `.env`; keep that file private. Create the key with trading permissions only and do not enable withdrawals.

All Delta calls use a fixed Delta India endpoint; Delta Global is not supported. `DELTA_ENVIRONMENT=india` (default) selects production (`https://api.india.delta.exchange`); `DELTA_ENVIRONMENT=india_demo` selects India's demo/testnet (`https://cdn-ind.testnet.deltaex.org`). Use separate keys for each environment and restart AURUM after changing this setting.

### Placing a live trade through AURUM

1. **Start on India demo first.** Stop AURUM, set `DELTA_ENVIRONMENT=india_demo` in `.env`, add a separate demo API key/secret with trading permission only (withdrawals disabled), and restart. Switch to `india` production only after you've validated the full order lifecycle on demo. The environment is selected at startup.
2. **Verify and arm the account.** In AURUM open **Risk Desk → Settings**, enter the matching Delta India key and secret, and select **Verify**. AURUM checks the wallet, supported contracts and existing positions before arming. Check the Delta status and available USD balance on the dashboard; a verification error means live execution is not armed. If Delta restricts API access by IP, allow the server's outbound IP in Delta's API settings.
3. **Choose a current actionable setup.** In the scanner, only rows with an enabled **Execute** button can be submitted. **Watch** rows are blocked by a score, net-expectancy, spread, depth, data-quality or market-hours rule. AURUM rejects expired setups too; refresh and reassess instead of trying to force one.
4. **Choose your live quantity.** Click **Execute**. The confirmation dialog fetches a fresh Delta quote and wallet balance and lets you enter a whole-contract quantity. It calculates estimated loss at the selected stop as a percentage of available USD balance; the configured per-trade risk percentage and paper leverage cap do not size or block manual live quantities. Live collateral sizing uses Delta's reported product leverage (up to 200×) with an 80% collateral reserve, plus the configured live notional and product limits.
5. **Confirm the order explicitly.** Recheck direction, quantity, entry, stop, target and estimated loss. Click **Execute live on Delta** only if you accept the risk. AURUM sends an IOC limit entry with a slippage ceiling; it can fill fully, partially or not at all. A no-fill result opens no position. For a fill, AURUM reconciles the actual filled contracts and attaches a Delta position bracket with a market stop and limit TP2 for the actual position size. If either bracket leg cannot be verified, AURUM attempts a reduce-only emergency close and disables further live entries. Do not retry after an ambiguous/error result until you check Delta and the AURUM execution status.
6. **Monitor and close.** Check **Live positions** for the Delta position, sync time, P&L, stop and TP2 protection status. Use **Close on Delta** for an individual position; AURUM submits a reduce-only market close. The red **KILL ALL TRADES** action is broader: it closes Delta positions, cancels every open Delta order (including orders not created by AURUM), closes paper positions, disables automation and switches execution back to paper. Review its confirmation carefully.

Live autopilot is intentionally disabled: enabling the dashboard autopilot does not submit Delta orders. Live orders always need the per-trade confirmation above. Never treat a green/armed status as proof that fills or stops have been validated in production; first exercise entry, partial fill, stop, close, restart reconciliation and failure cases using India demo.

- The live adapter remains disabled until wallet verification succeeds.
- If Delta returns `invalid_api_key`, AURUM now identifies the active endpoint/environment. A failed verification does not save credentials and forces execution back to paper mode with autopilot disabled; re-enter the matching key and secret after confirming whether it is an India production or India demo key.
- Every live order requires manual confirmation. Live autopilot is intentionally disabled.
- The dashboard separates paper positions from Delta India live positions and shows the latest successful position-sync time, contract quantity, unrealized P&L, stop and TP2 levels, and stop-protection status.
- The red dashboard **KILL ALL TRADES** action closes Delta live positions, cancels all open Delta orders, closes all paper positions at current market prices, disables autopilot, and switches execution back to paper. It requires confirmation and reports incomplete closes explicitly.
- The Risk Desk and header show the Delta wallet's available/total balances and whether live execution is armed. Balances refresh from Delta once per minute and immediately before sizing.
- Live quantities are selected manually as whole contracts. The preview calculates stop-loss dollars and their percentage of available USD balance from the current Delta quote and the selected stop; the configured per-trade risk percentage and paper leverage cap do not cap this quantity. Entry orders remain IOC limits with a slippage ceiling, and selected sizes are rechecked against available collateral using Delta's reported product leverage (capped at 200×), the configured live notional cap, product minimum/maximum, stop validity, spread and slippage limits. AURUM does not set account leverage; Delta remains authoritative for actual margin acceptance.
- Estimated stop loss is a price-based estimate, not a guaranteed maximum loss. Actual losses can exceed it, and stop orders are not guaranteed to fill at their trigger price. Live orders still require a final manual confirmation.
- Filled live entries are reconciled against Delta order status and receive a verified Delta-native reduce-only bracket: a market stop and limit TP2 sized to the open position. Delta manages the bracket as a paired position exit. If either leg cannot be verified, AURUM attempts a reduce-only emergency close and locks live entries. Delta positions and their stop/TP protection status are reconciled for the dashboard; manual closes submit reduce-only orders to Delta.
- **Terminate all Delta trades** closes positions first, verifies they are flat, then cancels remaining orders and switches the engine back to paper mode.
- Live sizing is capped by `DELTA_MAX_NOTIONAL_USD` and all existing risk guards.
- **Run 30-day research** performs a chronological train/test grid search and stores ranked candidates and records which passed the expectancy, win-rate and consistency checks.
- Research fetches the requested candle window (up to 365 days), uses only completed candles, enters at the next candle's open, records positions that remain open at the simulation horizon, and requires at least 20 simulated trades in each split. Its R results are gross and exclude trading fees, slippage and funding; passing the research gate is not evidence of live profitability.

Automated tests use mocked Delta India responses; they do not prove live exchange execution. Validate the order, partial-fill, stop-trigger, close, restart-reconciliation, and failure paths with demo credentials and `DELTA_ENVIRONMENT=india_demo` before using production credentials. Never use a real-money order as a test. Live trading is risk-bearing and not guaranteed to be profitable.

---

## Disclaimer

AURUM is market-research software. It does not provide investment advice, portfolio management, or a guarantee of profit. Leveraged derivatives can result in losses exceeding deposits. Past performance and model estimates are not indicative of future results. You are responsible for complying with the laws and exchange terms applicable in your jurisdiction.
