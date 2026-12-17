# Predictions Bot

The **master model** and the **hub** for three self-learning crypto bots on Alpaca:

| Bot | Repo | Trades on | Model | Role |
|---|---|---|---|---|
| **Predictions Bot** (this one) | XS-T/Predictions-Bot | 1h candles, 1-day horizon | Neural network + gradient-boosted trees | Master model, and the one dashboard for all three |
| **CPTB** | [XS-T/CPTB](https://github.com/XS-T/CPTB) | 4h candles, 1-day horizon | Neural network + gradient-boosted trees | Teacher |
| **PCBP** | [XS-T/PCBP](https://github.com/XS-T/PCBP) | 4h candles, 1-day horizon (its own settings) | Neural network + gradient-boosted trees | Teacher, the senior bot: its history goes back to October |

Every bot is self-learning, has **its own Alpaca account**, and learns from price history, from how its own predictions turned out, and from its own trades. This bot also learns from the other two: their opinions at every candle, their track records, and both bots' real closed trades. The long-term goal is one model that has absorbed what all three know.

**PCBP and CPTB run the same engine**, each in its own repo and image, with its own data, Alpaca account, key and settings. PCBP's data is the older bot's: its predictions, graded results and models (`bot.db`, `models/model_<number>.joblib`) carry on. The earlier 1-minute PCBP program is kept on PCBP's `legacy-1min-program` branch and isn't part of the stack any more.

All three run as **one Docker stack**. This bot is the only container on Traefik and serves **one dashboard** that controls everything. CPTB and PCBP run headless on a private network. Deploying: [deploy/README.md](deploy/README.md).

> **Read this first.** Most trading bots lose money, mainly to fees. Alpaca's base crypto fee is 0.25% per side (taker), so every round trip costs about 0.5% plus spread before a bot makes a cent. All three bots **buy nothing until their predictions have proven accurate**, and none goes live until it shows an after-fee edge on data it never trained on.
>
> Paper trade for weeks, not days, and only go live with money you can lose.

---

## The dashboard

One dashboard at `https://BOT_DOMAIN/` for all three bots.

| Page | What it shows and controls |
|---|---|
| **Overview** | Every bot's equity, positions, model, mode and state (running, paused, locked until predictions prove accurate, kill switch), plus **"Is each bot's trading and learning working?"**: a live check per bot of fresh data, model trained and beating a coin flip, predictions being made and graded, confidence vs reality, the predictions gate, broker reachable, kill switch clear and recent errors. **Pause all** and **Kill all** are in the top bar. |
| **Predictions Bot**, **CPTB** and **PCBP** | The full set of tabs: Overview, Trades, Predictions, Learning, Checks, Settings, Logs (plus **Teachers** on the Predictions Bot). Start/pause, kill switch, close positions, settings, retrain, models, corrections and going live. The Predictions Bot's Overview also has a **Master model** section: its exam against both teachers per training run, stated vs actual win rate per day, graded predictions per day, progress on the predictions gate, and what all three bots say right now. |
| **Alerts** | Where alerts go and which ones: Discord webhook, email (SMTP), browser notifications. Pick the events and a minimum level, and press **Send a test alert**. |
| **System** (admin) | Backups (schedule, history, downloads, **Back up now**), migration records, version and disk use. |
| **Users** (admin) | Add admins and viewers, reset someone's 2FA, disable accounts. |
| **Audit** (admin) | Every sign-in and change: who, from where, what, and the result. |

- **Roles:** *admins* control everything; *viewers* see everything but can't change anything, enforced on the server, not just hidden in the page.
- **2FA:** every account sets up an authenticator app at first sign-in. Each code works once. Switching a bot to live needs the person's password and a fresh code. Your account menu has password change and 2FA.
- **Alerts:** a bot going down or coming back, kill switches, paper/live changes, trading locks and unlocks, trades, errors, failing checks and backups. Repeats are held back by a cooldown. Webhook URLs and the SMTP password are write-only: the dashboard never shows them again.
- **Audit log:** passwords, codes and keys are never written to it.
- **Backups:** all three bots' data daily at 03:00, kept 14 days (the newest three are always kept). Restore steps: [deploy/README.md](deploy/README.md#restoring-a-backup).

**How it reaches the other bots:** over the private `bots` Docker network, with a shared key per bot (`CPTB_TOKEN`, `PCBP_TOKEN`). The hub's server makes every call and names the hub user acting, so each bot's own log says who did what. Browsers only ever talk to the hub and never see those keys. The hub also reads both bots' data volumes read-only, to learn from them.

**If a bot isn't reachable,** this bot keeps trading and learning without it; the dashboard shows it as not answering and sends a "bot down" alert.

---

## How it learns from CPTB and PCBP

### Their opinions, every candle

Every hour, for each coin, the other two bots' opinions are added to this bot's own inputs:

| From | What it reads (read-only) | Inputs it gets |
|---|---|---|
| **CPTB** | Its database (every prediction, when it was made, and how it turned out) and its current champion model | CPTB's latest probability that a trade wins, how old that call is, and how often its recent graded predictions were right |
| **PCBP** | The same as CPTB: its database and champion model | The same three inputs, from PCBP's own predictions |

It also gets whether the two agree. From those plus its own inputs, the model learns when each bot is worth listening to, for example trusting PCBP more while its recent calls have been landing.

**No looking into the future:**
- A teacher's opinion at any moment is the latest prediction it had actually *made* by then. A prediction recorded late (say, catching up after a restart) only counts from when it was recorded. Asking a teacher's model directly happens only for live decisions it hasn't made a call on, never for history.
- **Live recording:** every hour, what both bots said is saved, and later training uses those saved values instead of rebuilding them.

**What to expect early on.** PCBP's predictions go back to October, so the master learns from them from its first training run. CPTB's only exist for as long as CPTB has been predicting, so its part starts small and grows every 4 hours.

### Their real trades as lessons

Both teachers' closed trades become training examples: each one gets the market as this bot saw it when the teacher bought, labelled by what the trade really earned after that bot's own fills and fees. They count 2× (paper) or 4× (live) a normal candle. Like this bot's own trades, they only teach once this bot's predictions gate is open. Settings → **Learn from the teachers' real trades** turns them off.

### Does it help? Measured every training run

- **With vs without:** the same quick model is trained twice on the same rows, with and without the teachers' inputs, and both are scored on recent data neither has seen. In **auto** mode (the default), a model version leaves the teachers out if they measurably don't help; they keep being recorded and are tested again next run. `always` and `off` are in Settings.
- **The exam:** on unseen data, graded on this bot's own definition of a win, it compares the master on its own, the master with the teachers' inputs, and each teacher alone (each only on the hours it had an opinion).
- **Graduation:** when the master on its own beats both teachers by 0.005 AUC or more, 3 training runs in a row, it has learned what they know and could trade without them. The teachers keep running and teaching either way.

The **Teachers** tab shows the exam per model version, the graduation streak, the with/without comparison, and all three bots' real trades over the last 30 days. Early on it may say "not enough data" for CPTB: a teacher is only judged on unseen hours it had an opinion on.

---

## Running it

**Production:** the combined stack. [deploy/README.md](deploy/README.md) has the steps, the Traefik settings, moving existing data across, the runbook and backups.

**Locally on Windows (testing):**
1. Install Python 3.11+ (tick "Add to PATH").
2. Double-click `run.bat`. The first run creates `.venv`, installs packages, creates `.env` and opens it.
3. Set `ADMIN_PASSWORD` and this bot's Alpaca paper keys in `.env`. To learn from and control the other two, also set `CPTB_DATA_DIR` and `PCBP_DATA_DIR` to their `data` folders, and `CPTB_URL`/`CPTB_TOKEN` and `PCBP_URL`/`PCBP_TOKEN` to their APIs.
4. Run `run.bat` again. The dashboard opens at http://127.0.0.1:8002; sign in and set up 2FA.

**Upgrading:** keep your `data` folder. The database adds any missing columns on start and keeps every row; existing hub accounts become admins and are asked to set up 2FA at their next sign-in.

To try it with no keys at all, set `DATA_SOURCE=synthetic`. It runs on fake prices with a local simulator.

**Forgot the password, or lost your 2FA phone:** `python -m app.reset_password NEW_PASSWORD` resets the first admin's password; add `--reset-2fa` to also clear 2FA, or `--user NAME` for another account. In Docker, run it from the `predictions-bot` container's console.

**The image** is built by `.github/workflows/docker-publish.yml`: tests first; pull requests then do a test build without publishing, and pushes to `main` publish `ghcr.io/xs-t/predictions-bot:latest`.

---

# The trading and learning engine (shared with CPTB)

This bot's engine is CPTB's, with the hub and the teachers added. The differences: it decides **every hour** (CPTB: every 4 hours), and its training data includes the teachers' inputs and CPTB's trades.

## What it does every candle

At every 1h candle close (or 4h, if you change the timeframe), the bot:

1. **Pulls fresh market data** from Alpaca: hourly bars (it keeps every one Alpaca has and builds 4h and daily bars from them) and 1-minute bars (5m and 15m are built from those).
2. **Reads the teachers:** CPTB's and PCBP's latest predictions, recorded for later training.
3. **Runs its reality checks.** If any fails, it abstains.
4. **Predicts**, for each coin, the probability that a trade bought now makes money after fees, spread and a small safety margin, within the horizon.
5. **Grades its old predictions** whose horizon has passed, as the trade it would really have taken.
6. **Trades** on Alpaca, once its predictions have proven accurate: buys the strongest signals above the entry threshold (sized by confidence, capped by your spending limits), with an ATR-based stop loss and take profit and an optional trailing stop. It exits early if a signal turns bearish, or at the horizon (rolling the trade forward if the signal is still bullish).
7. **Learns.**

## How it learns

| Loop | Learns from | What changes |
|---|---|---|
| **Market model** (neural network + trees) | Every hourly bar Alpaca has, weighted toward recent data; the market on six candle sizes; the teachers' opinions; its own and CPTB's closed trades once the gate is open | Retrains every 24h. A new model only replaces the live one if it does at least as well on recent data neither trained on (champion vs challenger). |
| **Calibration** | Its own graded predictions | Maps "model says 70%" to what actually happened, so confidence stays honest. |
| **Threshold** | Graded predictions | Auto-tunes the entry threshold to whatever has actually been profitable after fees. |
| **Trade meta-model** | Its own closed trades, once the gate is open | After 30+ trades, learns which kinds of setups lost money and vetoes or shrinks them. |
| **Fill quality** | Every Alpaca fill | Real slippage becomes the trading cost the market model trains with. |

### Predictions first: the gate and the trading lockout

Three checks must all pass:
- **Enough predictions graded:** 300 by default.
- **Real skill on unseen data:** the live model's AUC is 0.55 or more (0.5 is a coin flip).
- **Honest confidence:** on recent predictions, what it said matches what happened within 10 points, and its buy signals aren't overconfident. This is judged on every graded prediction, so a bot that rarely signals can't get stuck behind the gate.

Until they pass:
- **No buying at all**, paper or live (**No trading until predictions prove accurate**, on by default). It keeps predicting, grading and learning from price history; stops, targets and exits still run on anything it holds. Switching to live is refused.
- **No learning from trades** (**Predictions first, then trade data**, on by default): its own trades, CPTB's trades and the losing-setups filter all wait.

The status strip, the Learning tab's "Trade data in learning" line, the Checks tab and the hub overview show what it's still waiting for (for example "Graded predictions: 120 of 300"). Each lock and unlock is logged and alerted. CPTB uses the same gate; PCBP has its own per-coin version.

### The neural network

The market model is a blend of two models (Settings → **Model**: `ensemble`, the default, `neural` or `gbm`):
- **Neural network:** a feed-forward network (multi-layer perceptron) with two hidden layers of 32 and 16 ReLU units, trained with Adam and L2 weight decay. Inputs are median-filled, standardised and clipped at ±5σ.
- **Gradient-boosted trees.**

The network trains one epoch at a time and is checked after every epoch on a validation slice it never trains on. Training stops once validation loss hasn't improved for 20 epochs, keeping the weights from its best epoch. The two are blended in whatever proportion gives the lowest validation loss, and the blend is scored on the most recent data neither has seen; that score decides whether it replaces the live model.

**Learning tab graphs:** training vs validation loss and validation AUC per epoch (live while it trains), and AUC on unseen data for the network, the trees and the blend for every model version. It's scikit-learn's network, so no PyTorch or GPU is needed.

### What the model sees: every candle size

Each prediction gets the bot's **30 inputs from its own candles** (returns, volatility, RSI, MACD, distance from moving averages, volume, time of day, BTC context), **48 from six candle sizes at once** (1m, 5m, 15m, 1h, 4h and 1d: momentum over 1, 4 and 16 candles, volatility, RSI, distance from the 20-candle average, position in the 20-candle range and unusual volume for each, named like `1d_r16` or `1m_vol16`), and the **teachers' inputs**. The bot keeps trading its own size.

- **No peeking:** every size contributes only candles that had fully closed at decision time. A size with a data gap contributes nothing rather than old numbers. Tests check both.
- **1-minute history:** all of it is downloaded from Alpaca (Settings → **1-minute history**, 0 = everything, the default), in the background and resumable. Once it's complete the bot retrains once so the model sees every size. Expect roughly 150–250 MB per coin.
- **Existing models keep working:** a model remembers the inputs it was trained on. A new model only replaces the live one if it scores better on unseen data.

### How predictions are graded

Each prediction is graded as **the trade the bot would really have taken**, simulated hour by hour on Alpaca's hourly candles:

1. **Entry:** the open of the next hour, plus the measured spread or slippage; Alpaca's fee is taken in coin.
2. **Stop loss:** `stop_atr_mult` × ATR below entry, trailing behind the highest high if the trailing stop is on.
3. **Take profit:** `tp_atr_mult` × ATR above entry.
4. **Hour by hour:** a stop hit sells there (at the open if the price gaps through it); a target hit sells there; both in one hour counts as the stop (conservative); neither sells at the horizon's last close.
5. **Exit:** the sell price minus slippage, with the fee charged again.

**Win** means that trade made money after all of that. The model trains on exactly the same simulation (plus a small `min_edge` margin), so what it learns to predict is what gets graded and what it trades.

### Prediction horizon

Settings → **Prediction horizon**: 1 hour to 7 days, in whole candles; it's also the longest the bot holds a trade. **The default is 1 day (24h), decided every hour**: costs of about 0.6% per round trip eat roughly half of a typical 4-hour move but only a small slice of a typical daily one. **The horizon check** in Settings works it out from your Alpaca data and recommends the shortest horizon where costs are at most a quarter of a typical move.

### Training data

- **Price history:** every hourly bar Alpaca has (Settings → **History to learn from**, 0 = everything, the default).
- **Recency:** newer data counts more (Settings → **Recency half-life**, 180 days).
- **Closed trades** (once the gate is open): its own count 3× (paper) or 6× (live); CPTB's count 2× or 4×.
- **Judging the model:** always only on data it has never seen.

### Learning from its Alpaca trades

- A trade counts as a win only if it made money after the fees Alpaca actually charged. Sell fees post at end of day; when they arrive the bot corrects the trade and re-learns.
- Positions you close yourself on Alpaca are booked at Alpaca's fill price and learned from too.
- A run of only losses is still a lesson: the meta-model then rates similar setups at their actual (low) win rate and vetoes them. On paper, about 1 in 5 vetoed setups still trades at half size, so the bot can find out whether it has improved.
- After 10+ fills, the median real slippage (or the quoted spread, whichever is larger) becomes the slippage cost the market model trains with.

### Managing trained models

Every training run is a model version: the newest winner is **champion** (live), the ones it replaced are **retired** (kept for rollback), and challengers that lost are **rejected** (scores only). The Learning tab can **Use** a retired model (rollback, when it matches your current timeframe and horizon), **Delete** one, or **Delete retired models** except the newest N; Settings → **Auto-delete old models** does that after every run. Model files are found by name inside `data/models`, so moving the data folder keeps every model working.

## AI assist (optional)

On the **System** page, an LLM can review each bot's track record and suggest small changes to its trading settings. The bots predict, learn and trade exactly the same with it off.

- **Providers:** [OpenRouter](https://openrouter.ai) (any of its models, listed with prices) or [Z.ai](https://z.ai) (GLM models). A provider and its models only appear once its API key is set, either in the stack (`OPENROUTER_API_KEY`, `ZAI_API_KEY`) or on the System page, where keys are write-only. `ZAI_BASE_URL` switches Z.ai to its GLM Coding Plan endpoint (`https://api.z.ai/api/coding/paas/v4`).
- **What it sees:** aggregate stats only: graded predictions, calibration, closed-trade results, whether trading is locked, current settings. Never keys, account numbers or balances.
- **What it may change, within hard limits:** entry and exit confidence (0.55–0.90, 0.30–0.55), position size (2–15%), max open positions (1–5), stop and take profit (1–4 and 1.5–8 × ATR, take profit above the stop), daily loss limit (1–5%), min edge (0.3–1.5%) and horizon (4–72h). One review can only move a value a limited step. Anything else is discarded and listed as such. Entry confidence is left alone while auto-tune is on.
- **Modes:** *Suggest* (default): you tick the changes to apply. *Auto-apply*: applies only changes that don't add risk, only on bots trading on paper, and never min edge or horizon (those retrain the model). *Off*.
- **Schedule:** every 24 hours by default (6–168), or **Review now**. One request per bot per review.
- **Live information:** with **Reviews search the web** on, the model checks current conditions (news, macro events, sharp moves) before suggesting. The pages it looked at are listed under each review.

### Market context for learning

With **Market context for learning** on, the assist searches the web every few hours (default 4) and records, for each of the Predictions Bot's coins, a news direction (−1 to +1) and the chance of an unusual price shock in the next day (hacks, delistings, ETF decisions, token unlocks, CPI/FOMC), with the sources it used. The master model learns from these as five extra inputs, alongside the teachers' opinions.

- **No made-up news:** a coin's reading only counts if it cites pages the web search really returned. Otherwise it's stored as neutral and marked unverified on the System page.
- **No hindsight:** each reading is stamped with the time it was recorded, and a decision only sees readings recorded before it. Readings older than twice the interval plus an hour count as missing. History starts when you switch it on.
- **It has to earn its place:** the inputs are part of the master's "Does it help?" exam with the teachers (Teachers tab, Advisors on auto), plus a separate comparison for the context alone. While they don't help on unseen data, the model trains without them.
- **Cost:** one search-backed request per interval for all coins (about 6 a day at the default). On OpenRouter, web search is billed per request on top of tokens.


## Alpaca is the source of truth

No numbers about your money are invented. Everything comes from Alpaca through this bot's own API keys:

| What | Where it comes from |
|---|---|
| Capital, cash, buying power | `GET /v2/account` |
| Equity curve | `GET /v2/account/portfolio/history` |
| Positions and unrealized P&L | `GET /v2/positions`, re-synced every 30s; it follows if you sell something yourself |
| Fills and prices | The order's `filled_qty` / `filled_avg_price` |
| Fee rate | Your account's `crypto_tier`, mapped to Alpaca's published taker fees |
| Fees actually charged | Buys: coins received vs filled. Sells: `CFEE` activities, posted at end of day |
| Slippage | Half the bid/ask spread from live quotes, then real fill slippage |
| Daily loss check | Alpaca `equity` vs `last_equity` |
| Tradable coins | `GET /v2/assets?asset_class=crypto` |
| Order history | `GET /v2/orders` |

**The connection (`app/alpaca_client.py`):** trading on `paper-api.alpaca.markets` or `api.alpaca.markets`, data on `data.alpaca.markets/v1beta3/crypto/us`. Market orders with `qty` and `time_in_force=gtc`, rounded to the coin's `min_trade_increment` and checked against `min_order_size`. Each order is polled until done and cancelled after 30 seconds if still working (keeping whatever filled); partly filled sells retry every 30 seconds. Every order has a unique client order ID, so a network retry looks the order up instead of placing it twice. The bot only ever sells the quantity it bought.

## Safety

- **Starts in paper mode** with trading off.
- **No buying until predictions prove accurate.**
- **Account-sized:** each position is at most *max position size* × Alpaca equity, scaled by confidence, within buying power and your spending limits.
- **Spending limits** (Settings; 0 = no limit): total invested at once $2,000, per coin $500 (with per-coin overrides), per trade $500, per rolling 24 hours $2,000. A buy over a limit is trimmed to fit, or skipped if less than $10 of room is left.
- **Live mode** needs your password and a 2FA code, an ACTIVE Alpaca live account with crypto enabled, the predictions gate passing, a proven after-fee edge, and no open bot positions. It starts paused.
- **Daily loss kill switch** (default −5% vs Alpaca's previous close) blocks new trades until reset; the manual kill switch can also sell everything. **Kill all** in the hub stops every bot at once.
- **Spot only:** no leverage or shorting.
- **Your coins stay yours:** positions you opened yourself are never sold.

**Reality checks (hallucination control).** Before every prediction: the newest candle is under 2h old with at most 3 of the last 48 hours missing; no candle moves far beyond the coin's typical size or closes outside its own high/low; the live quote is within 3% of the last candle; fewer than 3 inputs sit outside anything seen in training; the network and the trees are within 25 points of each other. Any failure means the bot **abstains**: the prediction is recorded with the reason and graded later, but never traded on or used to calibrate. If recent signals won far less often than the bot said (30+ signals, 10+ points below stated, z < −2), it recalibrates, raises the threshold, retrains, and pauses live entries until a retrained model passes. On the Checks tab you can flag predictions, exclude trades, mark bad data ranges (re-downloaded and excluded), pause coins, and retrain with corrections.

**Coin picker.** Settings → **Scan all Alpaca coins** scores every tradable coin on a year of data: history, spread, volume, cost share of a typical move, random-entry results, and most important the model's own picks graded as real trades on unseen data. Recommended coins need 300+ days of history, a round-trip spread under 1%, 10+ signals, and picks that made money after costs.

## Going live

1. Paper trade until the predictions gate has passed, the edge check passes, the calibration chart hugs the diagonal, and paper P&L after fees is positive over 50–100+ closed trades and beats simply holding BTC.
2. Open an Alpaca live account for this bot and fund it with only what you're fine losing. Crypto has to be available in your state; **Test live account** will tell you.
3. Add `HUB_ALPACA_LIVE_KEY` / `HUB_ALPACA_LIVE_SECRET` to the stack (locally: `ALPACA_LIVE_KEY` / `ALPACA_LIVE_SECRET`) and redeploy.
4. Close any paper positions, then **Switch to LIVE…** → **Start trading**. Start with a small total spending limit.

## Files

```
deploy/                 The combined stack (stack.yml, stack-git.yml), env template, deploy guide
docker-compose.yml      The same stack from the command line
.github/workflows/      Tests, then the Docker image to GHCR
app/config.py           .env loading
app/db.py               SQLite models + runtime settings (defaults live here); upgrades old databases on start
app/auth.py, totp.py    Users, roles, sessions, 2FA
app/hub.py              Connectors to CPTB and PCBP, overview, validation, Pause/Kill all, monitor
app/hub_api.py          Hub API: users, 2FA, alerts, audit, backups, /api/hub/*, /api/bot/<bot>/*
app/alerts.py           Discord, email and browser alerts, with cooldown
app/audit.py            Audit log (secrets redacted)
app/backups.py          Daily backups and restore CLI
app/migrate_volumes.py  One-time copy of the bots' old volumes into the stack (originals untouched)
app/advisors.py         CPTB + PCBP opinions as hourly inputs, live recording, with/without test
app/teachers.py         CPTB's trades as lessons, the exam, graduation, Teachers tab data
app/alpaca_client.py    Alpaca trading + crypto market-data REST client
app/market_data.py      Hourly bar sync and storage, 4h/1d resampling, latest quotes
app/minutes.py          All 1-minute history: background, resumable download
app/mtf.py              Multi-timeframe view: 48 inputs from 1m-1d candles, no lookahead
app/features.py         Technical + BTC-context features, trade-outcome labels
app/models.py           Neural network, gradient-boosted trees, ensemble blend
app/learner.py          Training, champion/challenger, calibration, threshold, meta-model, predictions gate
app/coinpicker.py       Coin picker
app/reality.py          Reality checks, overconfidence monitor, corrections
app/brokers.py          Alpaca broker (paper/live) + offline simulator
app/engine.py           Main loop: Alpaca sync, predict, grade, trade, risk, trading lockout
app/api.py              This bot's own API (trading, learning, settings)
app/reset_password.py   Password / 2FA reset from the console
app/static/             The dashboard
```

## Tests

`pip install -r requirements-dev.txt && pytest`. They also run before every image build.
- **Hub:** logins, CSRF, 2FA, roles, users, audit, alerts, backups and restore, connectors to CPTB and PCBP.
- **Teachers:** reading both teachers' predictions and trades without lookahead, from older and newer databases, CPTB trades as lessons, the exam and graduation.
- **Trading:** against a strict fake Alpaca: round trips with real fees and slippage, spending limits, kill switch, the trading lockout.
- **Learning:** trade-outcome rules, finding a real pattern on unseen data, not inventing one in noise, the full pipeline, the predictions gate, and the multi-timeframe view.

## Notes

- The Alpaca code was tested against a simulated Alpaca API, not a real account. Run **Run paper trade test** on each bot's Settings first, and watch the first few paper trades.
- Paper fills don't model market impact or queue position, so real results will be a bit worse.
- To start paper trading over, create a fresh paper account on alpaca.markets and swap its keys in.

**Not financial advice. Paper-first by design. Use at your own risk.**
