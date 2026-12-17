# Deploying all three bots as one stack

One stack runs everything, and **one dashboard** controls it all:

| Service | What it is | Reachable from |
|---|---|---|
| `hub` | **Predictions Bot + the dashboard for all three bots.** The only container on Traefik. | `https://BOT_DOMAIN/` |
| `cptb` | CPTB crypto bot, headless | only the hub, over the private `bots` network |
| `pcbp` | PCBP: its own image, running the same engine as CPTB, with its own data, Alpaca account and key, headless | only the hub, over the private `bots` network |
| `migrate` | Runs once before the bots start: brings existing data across | (exits when done) |

- **One login, one dashboard.** CPTB and PCBP have no pages, no password logins and no published ports. The hub's server talks to them over the private `bots` network with a shared key per bot (`CPTB_TOKEN`, `PCBP_TOKEN`) and tells each bot which hub user acted, so their own logs say who did what. Browsers only ever talk to the hub and never see those keys.
- **Users and roles.** *Admins* control everything. *Viewers* see everything but can't change anything. Every account must set up an authenticator app (2FA) at first sign-in.
- **Alerts** go to Discord, email and the browser: a bot going down or coming back, kill switches, paper/live changes, trades, errors, failing checks and backups.
- **Audit log:** every sign-in and every change, with who, from where, and the result. Passwords, codes and keys are never written to it.
- **Daily backups** of all three bots, kept for 14 days by default.

Files:
- `deploy/stack.yml`: Portainer **Web editor**, all three from published images (recommended)
- `deploy/stack-git.yml`: Portainer **Repository** stack; the hub is built from this repo
  - With **Re-pull image** on, only CPTB's and PCBP's images are pulled; the hub is rebuilt from the repo on every deploy. (Before this fix, re-pull failed with "pull access denied for predictions-bot". If you'd rather never build on the server, use `deploy/stack.yml`, which pulls `ghcr.io/xs-t/predictions-bot`.)
- `docker-compose.yml`: the same from the command line
- `deploy/stack.env.example`: every variable, with explanations

---

## Images

| Service | Image | Built from |
|---|---|---|
| `hub`, `migrate` | `ghcr.io/xs-t/predictions-bot:latest` | this repo, `main` |
| `cptb` | `ghcr.io/xs-t/crypto-bot:latest` | XS-T/CPTB, `master` |
| `pcbp` | `ghcr.io/xs-t/pcbp:latest` | XS-T/PCBP, `main` |

Each repo's GitHub Action runs its tests first, then publishes `:latest` from the default branch; pull requests only do a test build. After merging a change in any repo, wait for its Action to finish (green tick), then update the stack with **Re-pull image** ticked. Override any image with `HUB_IMAGE`, `CPTB_IMAGE` or `PCBP_IMAGE`.

Use images from the same period. The hub reads CPTB's and PCBP's data and model formats, so a much older CPTB or PCBP image may show as not answering or as failing checks.

---

## Moving from separate stacks (your existing data)

Your data lives in the bots' old volumes (CPTB's is usually `<stack name>_crypto-bot-data`; PCBP's is the one holding its `bot.db` and `models/model_<number>.joblib`). The `migrate` step copies each one into this stack **once**:

- **The originals are never changed.** They're mounted read-only, so they stay as a backup until you delete them yourself.
- **Databases are copied consistently.** It uses SQLite's own backup method, then checks the copy table by table, row counts included. Other files keep their owner and permissions.
- **Nothing half-copied is ever used.** The copy is built in a temporary folder and only moved into place once it's complete and checked. If anything fails, the bots don't start, the log says why, and the next deploy tries again from scratch.
- **It never overwrites.** If this stack's volume for a bot already has data, it's left exactly as it is, so redeploying is always safe.
- **It won't copy from a running bot.** If the old CPTB or PCBP still looks active (files changed in the last two minutes), it stops with a message, because two copies of a bot must never trade at the same time.
- **PCBP runs the same engine as CPTB.** Its volume must hold that bot's data (`bot.db`, `secret.key`, `models/*.joblib`). Files the old 1-minute PCBP program wrote (`journal.jsonl`, `models/model_BTCUSD.json` and the like) are moved into `.pcbp-1min-program/` inside the same volume: kept, never deleted, and never read. Data sitting one folder down (`data/bot.db`) is moved to the top. An old volume that holds only 1-minute program files isn't copied.
- **A record of each migration** is kept in the hub's volume and shown on the dashboard's **System** page.

Steps:
1. **Note the old volume names:** Portainer → **Volumes**.
2. **Stop the old CPTB and PCBP stacks** (and the Predictions Bot's, if you ran it on its own). Use **Stop**, or remove the stack **without** removing its volumes.
3. **Wait two minutes,** so the activity check sees they've stopped.
4. **Deploy this stack** with `OLD_CPTB_VOLUME` (and `OLD_HUB_VOLUME` if needed) set. `OLD_PCBP_VOLUME` already defaults to `pcbp_data`.
5. **Check the result** on the dashboard's System page, or in the `migrate` container's logs: each bot should say `copied … files`, `kept existing data` or `fresh start`.

**Inside each bot, existing data upgrades itself:**
- **CPTB and the Predictions Bot** add any missing database columns on start and keep all rows. Existing models keep working on the inputs they were trained on.
- **PCBP** is the same: its October-onward predictions, graded results and models all load. Its old champion keeps predicting on the inputs it was trained on. If the newer code grades wins differently from when that model was trained, the first training run replaces it (it stays under Retired, with **Use** to switch back).
- **Existing hub accounts** become admins and are asked to set up 2FA at their next sign-in.

**Prefer to keep using an old volume in place?** Set `CPTB_VOLUME=<old name>` (or `PCBP_VOLUME=<old name>`). The migrate step sees data there and leaves it alone (apart from setting aside 1-minute program files in PCBP's).

**PCBP's history only in a zip** (a backup with `bot.db`, `secret.key` and `models/` at its top): load it into a new volume and point `OLD_PCBP_VOLUME` at it. This only fills an empty or 1-minute-only PCBP volume; one that already has a `bot.db` is kept.
```
docker volume create pcbp_history
docker run --rm -u 0 -v pcbp_history:/v -v /path/to/BackupData.zip:/b.zip:ro ghcr.io/xs-t/predictions-bot:latest \
  python -c "import zipfile; zipfile.ZipFile('/b.zip').extractall('/v')"
```

**Rolling back:** stop this stack and start the old one again. Its volume was never touched.

---

## Deploy (Portainer + Traefik)

1. **Alpaca:** each trading bot needs its own paper account (CPTB, PCBP and the Predictions Bot). In Alpaca's account menu, open another paper account for each and generate keys there.
2. **Keys between the bots:** make two random values, 32+ characters each, for example `openssl rand -hex 32` twice. They go in `CPTB_TOKEN` and `PCBP_TOKEN`.
3. **Images:** a private repo's image needs Portainer to have a GHCR login (Registries → Add registry → `ghcr.io`, your GitHub user, a classic token with `read:packages`), or the package made public. **"unauthorized"** on deploy means an image couldn't be pulled: check the name first, then the login.
4. **Portainer:** Stacks → Add stack → **Web editor** → paste `deploy/stack.yml`.
5. **Environment variables:** upload a filled-in `deploy/stack.env.example`. Required: `BOT_DOMAIN`, `HUB_ADMIN_PASSWORD`, `CPTB_TOKEN`, `PCBP_TOKEN`, `CPTB_ALPACA_PAPER_KEY/SECRET`, `HUB_ALPACA_PAPER_KEY/SECRET`, `PCBP_ALPACA_KEY_ID/SECRET`. `PCBP_IMAGE` stays `ghcr.io/xs-t/pcbp:latest`: PCBP's repo now builds the new engine into that image (the 1-minute program is on its `legacy-1min-program` branch).
6. **Deploy.** `migrate` runs and exits, then the three bots start.
7. **Open `https://BOT_DOMAIN/`,** sign in as `HUB_ADMIN_USER` / `HUB_ADMIN_PASSWORD`, and set up 2FA when asked. Then:
   - **Overview** should show all three bots answering.
   - **"Is each bot's trading and learning working?"** lists every check per bot.
   - **Alerts** page: add your Discord webhook and/or email, and press **Send a test alert**.
   - **Users** page: add accounts for anyone else (viewer or admin).
   - **System** page: press **Back up now** once to confirm backups work.
   - **Each bot's Settings:** press **Run paper trade test** to confirm orders reach Alpaca.

**What the first days look like:**
- **Downloads:** each bot fetches every hourly bar Alpaca has (PCBP only the hours since its last run), train, then download all 1-minute history in the background (roughly 150–250 MB per coin, per bot) and retrain once it's done. The status strip on each bot's page shows progress.
- **No trades at first is normal.** Every bot is locked until its predictions prove accurate: 300+ graded predictions with AUC 0.55+ and honest confidence (days to weeks on hourly and 4-hour candles; PCBP already has 2,000+ graded, so for it the model's skill decides). The overview shows each bot as "locked" with what it's waiting for, and you get an alert when one unlocks.
- **The Teachers tab** uses PCBP's history from the first training run; CPTB's part says "not enough data" until CPTB has predicted for a while.

Match these to your Traefik:

| Variable | Default | How to find yours |
|---|---|---|
| `BOT_DOMAIN` | (required) | A DNS name pointing at your Traefik host |
| `TRAEFIK_NETWORK` | `traefik` | `docker network ls`; the network your Traefik container is on |
| `TRAEFIK_ENTRYPOINT` | `websecure` | Traefik static config: the HTTPS entrypoint |
| `TRAEFIK_CERTRESOLVER` | `letsencrypt` | Traefik static config: `certificatesResolvers.<name>` |

**What protects it:**
- HTTPS only, with HSTS, a strict Content-Security-Policy, no framing, and secure, same-site-only cookies.
- 2FA on every account, with each code usable once. Sign-ins are rate-limited per IP using the real client IP from Traefik.
- Viewers can't change anything, enforced on the server, not just hidden in the page. Switching a bot to live needs the person's password and a fresh 2FA code.
- The bots have no published ports and no login of their own. Only the hub, holding the right key, can reach their APIs.
- Containers run as non-root users, with all Linux capabilities dropped, no privilege escalation, and memory limits.

---

## Running it

**Updating:** set `PULL_POLICY=always` (or tick **Re-pull image**) and **Update the stack**. `migrate` runs again, sees the data already there, and does nothing. Your settings, models, users and alerts are kept.

**Logs:** Portainer → Containers → `predictions-bot`, the stack's `cptb` and `pcbp` containers, and `migrate`. Every change is also on the dashboard's **Audit** page.

**Memory:** each bot trains on every candle size and keeps all of Alpaca's 1-minute history, so CPTB and PCBP need about **2 GB** each and the hub **3 GB** (`CPTB_MEM_LIMIT`, `PCBP_MEM_LIMIT`, `HUB_MEM_LIMIT`). Older copies of `stack.env.example` set `PCBP_MEM_LIMIT=512m` for the 1-minute program; if your stack's variables still say that, change it to `2g`. A container over its limit is killed and restarted, which shows up as "isn't reachable" now and then. Each bot's Checks tab has a **Memory** check (limit, peak use, uptime), and the hub alerts when a bot restarts.

**"PCBP/CPTB isn't reachable" now and then:** the hub retries a dropped connection or a restarting bot for about a second before showing an error. If it still shows, look at that bot's **Memory** check and container log (Portainer → Containers → the bot → **Logs**; a restart from running out of memory shows as `OOMKilled` under **Inspect**). "Didn't answer within …s" means it was too busy, usually while training.

**AI assist (optional):** set `OPENROUTER_API_KEY` and/or `ZAI_API_KEY` in the stack (or enter them on the System page), then pick the provider and model there. A provider's models only show once its key is set. See "AI assist" in the main README for what it may change.

**Locked out?**
- **Forgot the password:** Containers → `predictions-bot` → Console → `python -m app.reset_password NEW_PASSWORD` (resets the first admin).
- **Lost the phone with the 2FA app:** another admin resets your 2FA on the Users page. If you're the only admin: Console → `python -m app.reset_password NEW_PASSWORD --reset-2fa`.

**Incident checklist** (a bot misbehaves, or an alert you don't expect):
1. **Stop it:** **Kill all** in the top bar stops new trades on every bot at once; use **Stop + sell everything** to close positions too.
2. **Look:** check the alert's bot page, its Checks tab, its Logs, and the Audit page for recent changes.
3. **Fix and resume:** reset each bot's kill switch on its own page, then start trading again.

---

## Backups

- **What:** every day at `backup_hour` (default 03:00, the container's `TZ`), the hub copies all three bots' data into the `bots_backups` volume, one folder per run: `hub.tar.gz`, `cptb.tar.gz`, `pcbp.tar.gz` and `manifest.json`.
- **How it copies safely:** databases are copied with SQLite's backup method while the bots run, then integrity-checked.
- **Retention:** backups older than `backup_keep_days` (default 14) are deleted, but the newest three are always kept.
- **Settings and status:** the dashboard's System page shows every backup, lets you download each file, and sets the schedule. A failed backup sends an error alert.
- **Off the server:** copy them elsewhere too, e.g. `docker run --rm -v bots_backups:/b -v $PWD:/out alpine cp -r /b /out`. A backup on the same disk doesn't protect you from losing the disk.
- **CPTB's session key** (`secret.key`) can't be read by the hub and isn't backed up. It's only used for logins, which CPTB no longer has in this stack.

### Restoring a backup

1. In Portainer, **stop the stack** (all bots must be stopped, or the restore would race a running bot).
2. Find the backup's name on the System page (e.g. `2026-12-11_030000`).
3. Run, once per bot you want to restore (`hub`, `cptb` or `pcbp`):
   ```
   docker run --rm -u 0 -v bots_backups:/backups:ro -v bots_cptb_data:/target \
     ghcr.io/xs-t/predictions-bot:latest python -m app.backups restore 2026-12-11_030000 cptb /target
   ```
   Use the volume that matches the bot: `bots_hub_data`, `bots_cptb_data` or `bots_pcbp_data`.
4. **Start the stack.**

The restore moves the volume's current contents into `.pre-restore-<time>/` inside the same volume first, so a restore can itself be undone. Delete that folder once you're happy.

Keys entered as Portainer stack variables are stored in Portainer's database and visible to anyone with access to the stack. Don't add live keys until you're ready.
