# Deploy the trading system to DigitalOcean

This guide brings up a fresh, single-operator installation at a hostname you own. One always-on Ubuntu server runs the repository’s four Docker Compose services. Caddy handles HTTPS and the operator password, FastAPI serves the React dashboard and runs the strategy workers, and PostgreSQL stores strategy state, journals, and archived minutes. A `refresher` service publishes the daily QQQ and XSP backtest reports (see step 7). You can verify the deployment before supplying any broker credentials.

## 1. Create the server, firewall, and DNS record

1. In DigitalOcean, choose **Create → Droplets → Ubuntu 24.04 LTS → Basic → Regular SSD**. Start with **2 vCPUs, 4 GiB RAM, 80 GiB disk**. The listed price is **$24/month** for the VM, before backups or domain costs. This is a starting size for one operator. [Create a Droplet](https://docs.digitalocean.com/products/droplets/how-to/create/) · [Droplet pricing](https://www.digitalocean.com/pricing/droplets)
2. Select **SSH key** authentication and add your Mac’s public key. If you need a key, run `ssh-keygen -t ed25519` on the Mac, then copy the contents of the resulting `.pub` file. Create the Droplet and copy its public IPv4 address. [DigitalOcean SSH keys](https://docs.digitalocean.com/products/droplets/how-to/add-ssh-keys/)
3. Under **Networking → Firewalls**, create a firewall and attach it to this Droplet. Allow inbound TCP **22** from your own public IP, and TCP **80** and **443** from the internet. Leave outbound traffic allowed for certificate issuance, market data, and package downloads. Ports **8000** and **5432** stay private. Caddy’s password protects both the dashboard and the trading API. [Cloud firewall setup](https://docs.digitalocean.com/products/networking/firewalls/how-to/create/)
4. At your domain’s DNS provider, create an **A** record for `trade` pointing to the Droplet’s IPv4. The commands below use `trade.example.com` as a placeholder. Use a DNS-only record for setup. If that hostname already has an AAAA record, it must point to this server’s working IPv6 address. On your Mac, run `dig +short A trade.example.com` with your hostname and confirm the result matches the Droplet. [DNS records](https://docs.digitalocean.com/products/networking/dns/how-to/manage-records/) · [Caddy automatic HTTPS](https://caddyserver.com/docs/automatic-https)

## 2. Install Docker and get the project

On your **Mac**, replace `YOUR_DROPLET_IP` and connect over SSH.

```bash
ssh root@YOUR_DROPLET_IP
```

Run the remaining setup commands **on the Droplet**. These packages come from Ubuntu 24.04’s repositories. Docker will build both the frontend and the backend. [Docker Engine package](https://packages.ubuntu.com/noble-updates/docker.io) · [Compose package](https://packages.ubuntu.com/noble-updates/docker-compose-v2) · [Buildx package](https://packages.ubuntu.com/noble-updates/docker-buildx)

```bash
apt-get update
apt-get install -y docker.io docker-buildx docker-compose-v2 git curl openssl nano
systemctl enable --now docker
docker compose version
```

For a public repository, clone it over HTTPS.

```bash
git clone --branch main https://github.com/karanpatel05/kesha-capitals.git /opt/trading-system
```

For a private repository, generate a key **on the fresh Droplet** with `ssh-keygen -t ed25519` and accept the default path. Add the contents of `~/.ssh/id_ed25519.pub` to the GitHub repository under **Settings → Deploy keys → Add deploy key**. Leave write access unchecked. Then clone with the SSH command below. [GitHub deploy keys](https://docs.github.com/en/authentication/connecting-to-github-with-ssh/managing-deploy-keys)

```bash
git clone --branch main git@github.com:karanpatel05/kesha-capitals.git /opt/trading-system
```

## 3. Create the two settings files

From the new checkout, generate a hash of the password you want to use in your browser. Enter the password at Caddy’s prompt, save the password in your password manager, and copy the resulting hash. [Caddy password hashing](https://caddyserver.com/docs/command-line#caddy-hash-password)

```bash
cd /opt/trading-system
docker run --rm -it caddy:2-alpine caddy hash-password
```

Run this block **once on a fresh install**. Enter your actual hostname without `https://`, then paste the full hash, including its first dollar sign. The single quotes written around the hash preserve its dollar signs. The block generates independent secrets for the app and database. Keep these values when updating an existing deployment. [Compose environment file syntax](https://docs.docker.com/compose/how-tos/environment-variables/variable-interpolation/#env-file-syntax)

```bash
umask 077
read -rp 'Dashboard hostname: ' trading_domain
read -rp 'Paste the Caddy password hash: ' trading_hash
(
  set -C
  cat > .env <<EOF
SITE_ADDRESS=$trading_domain
BASIC_AUTH_USER=operator
BASIC_AUTH_HASH='$trading_hash'
APP_SECRET_KEY=$(openssl rand -hex 32)
POSTGRES_PASSWORD=$(openssl rand -hex 32)
EOF
)
```

Create `backend/.env` as a regular file **before** starting Compose. The app reads and writes this file. The explicit `false` holds order transmission off during setup. The application default is `true` when this setting is absent.

```bash
(
  set -C
  cat > backend/.env <<'EOF'
ENABLE_LIVE_ORDERS=false
APCA_API_BASE_URL=https://paper-api.alpaca.markets
APCA_API_KEY_ID=
APCA_API_SECRET_KEY=
TT_PROVIDER_SECRET=
TT_REFRESH_TOKEN=
TT_ACCOUNT_NUMBER=
EOF
)
chmod 600 .env backend/.env
```

## 4. Enable public HTTPS, persistent storage, and automatic restarts

The shipped Caddyfile uses `tls internal` for localhost. Make a server-local copy that omits that directive and preserves Basic Auth and the reverse proxy. Caddy will request and renew a browser-trusted certificate for your domain. The Compose override below mounts this copy, makes the report refresh commands available in the backend, and restarts the services after a reboot. The shipped Compose file already mounts `backend/data_cache` into both the backend and the `refresher`, so the backtest reports persist on the server. [Caddy automatic HTTPS](https://caddyserver.com/docs/automatic-https) · [Docker restart policies](https://docs.docker.com/engine/containers/start-containers-automatically/)

```bash
cd /opt/trading-system
sed '/^[[:space:]]*tls internal[[:space:]]*$/d' deploy/Caddyfile > deploy/Caddyfile.public
mkdir -p backend/data_cache
cat > docker-compose.override.yml <<'EOF'
services:
  postgres:
    restart: unless-stopped
  backend:
    restart: unless-stopped
    volumes:
      - ./backend/scripts:/app/scripts:ro
  caddy:
    restart: unless-stopped
    volumes:
      - ./deploy/Caddyfile.public:/etc/caddy/Caddyfile:ro
EOF
```

### Copy the backtest history from the Mac (before the first start)

`backend/data_cache/` is not in Git. Copy it once from the Mac, so the backtest pages
start with their full history.

- **XSP needs it. Copy the whole folder (about 140 MB).**
  - XSP can't start without `xsp_full_bt/spot_5m.csv`, or the original 5-minute export
    `xsp_5mins_3years.csv` (`XSP_5M_CSV`). The app keeps only about six trading days of
    XSP bars, so a first run on the server can't rebuild them.
  - Without the rest of the folder (`xsp_full_bt/days`, `xsp_bt_alpaca/days`,
    `settle.json`), the refresh re-downloads about three years of option bars, and the
    older days lose their official settlement values.
- **QQQ can rebuild** from Alpaca's historical data on their first run, but
  copying is faster.

On your **Mac**, from the repository folder (replace the hostname):

```bash
rsync -av backend/data_cache/ root@trade.example.com:/opt/trading-system/backend/data_cache/
```

### The Backtests tab (strategy comparison)

The tab shows one published file, `backend/data_cache/strategy_comparison/snapshot.json`.
The full copy above includes it. The nightly job adds each session to it at the close + 90
min (`scripts/refresh_comparison_backtest.py`). The server never reads the research folder,
and neither does the job: it uses the rules in `backend/scripts/comparison_rules.py`. A rule
changed in the research folder reaches the tab only when someone ports it here.

- **First time, in this order:** (1) the app must already show each strategy's notes and
  dates on the tab, or a paused strategy would look like the others; (2) install the checked
  seed once: `python -m scripts.refresh_comparison_backtest --install-seed FILE`. The job
  does nothing until then; (3) restart the refresh service, which reads its list of jobs
  only when it starts. On the Mac:
  `launchctl kickstart -k gui/$(id -u)/com.tradingsystem.backtest-refresh`.
  On the server: `docker compose restart refresher`.
- **A day with missing market data** is left out and named on the tab. It is tried again for
  five sessions and never estimated. One missing XSP bar may come from SPX / 10 (how XSP is
  defined), only when the result doesn't depend on its exact value, and the tab says so.
- **"Updates are paused" on a strategy** means a past day's result no longer matches. Its
  numbers stay as they were, and it gets no new days until a person looks. The log says
  which day, with both results. Find out why, then run `--accept STRATEGY` to take the new
  result and carry on.
- **"Couldn't be checked again"** means a past day's prices are no longer complete. The
  result is kept. It clears by itself if a later check matches, or with `--accept STRATEGY`.
- **"REFUSED" in the log** means the results the job started from were changed outside it.
  It writes nothing until `history.json` is put right.
- **To look without writing:** `--check`.
- **To change the note under a strategy's name:** `--set-note STRATEGY "TEXT"`. It shows at the
  next publish, and no result changes. One line, up to 300 characters, and no account figures:
  everyone who can open the tab reads it. It writes at once, so it can't be used with `--check`.

To publish by hand instead, on your **Mac** (the next nightly run replaces this with its own
history, so use it only before the seed is installed):

1. Rebuild the data in the research folder: `python3 Dashboard/build_dashboard_data.py`.
2. Publish the snapshot from an up-to-date checkout of this repository. `--check` validates
   and writes nothing. If anything is wrong, the old snapshot stays. `--cache-dir` is the
   `data_cache` folder the app on this Mac serves from.

   ```bash
   cd backend
   python -m scripts.publish_strategy_comparison /path/to/Research/Dashboard --check
   python -m scripts.publish_strategy_comparison /path/to/Research/Dashboard --cache-dir /path/to/data_cache
   ```

3. Copy that one folder to the server (replace the path and hostname):

   ```bash
   rsync -av /path/to/data_cache/strategy_comparison root@trade.example.com:/opt/trading-system/backend/data_cache/
   ```

No restart is needed: the next time the tab opens, it shows the new data. Before the first
publish, it says "Not published yet".

## 5. Start the stack and verify access

```bash
docker compose config --quiet
docker compose up -d --build
docker compose ps
```

Wait for PostgreSQL to show `healthy` and for `backend` and `caddy` to show `Up`. The backend creates its database tables on first startup. On your **Mac**, replace the example hostname in the following commands.

```bash
curl -sS -o /dev/null -w '%{http_code}\n' https://trade.example.com/health
curl --fail --show-error --user operator https://trade.example.com/health
```

The first command should print **401**. The second prompts for your dashboard password and should return JSON with **`"status":"ok"`**, **`"broker":"alpaca-paper"`**, and **`"live_orders_enabled":false`**. Open the same hostname in your browser and sign in as `operator`. The dashboard should load with trusted HTTPS and show **Simulated** routing. Provider cards can show disconnected while keys are blank.

If the certificate check fails, verify DNS, firewall ports 80/443, and the public Caddyfile mount. A `502` means Caddy is reachable but the backend is unavailable. On the Droplet, use `docker compose logs --tail=100 caddy backend postgres` to find the failing service.

## 6. Connect data and the paper account

On the **Droplet**, run `nano /opt/trading-system/backend/.env`. Enter the Tastytrade OAuth provider secret and refresh token for market data. The Tastytrade account number is optional. For the paper broker, enter the **Alpaca paper** key ID and secret and keep the existing paper API URL. Save the file. To reload credentials, recreate the backend so it mounts the edited file.

```bash
cd /opt/trading-system
docker compose up -d --no-deps --force-recreate backend
```

Open **Connections → Test connection** on each provider card. A healthy `/health` response checks the application process. The two connection tests check your actual provider credentials.

**Moving from an existing Mac installation?** The new PostgreSQL database starts empty. Your local SQLite journal, strategy allocations, open-session records, and broker ownership ledger require a separate migration if you need continuity. Before enabling paper routing, resolve any open orders or positions with the existing runner, then stop the Mac strategy workers and any external QQQ paper runner that shares this account. The cloud instance cannot detect a process on your Mac.

Keep **one backend container and one Uvicorn worker**. The backend starts and resumes strategy workers in-process. When you intend to transmit paper orders, use the routing switch in **Connections**, then configure and activate the desired strategy in **Strategies**. This project routes orders only to Alpaca paper. Tastytrade supplies data.

## 7. Daily backtest refreshes (the `refresher` service)

The `refresher` service runs the three report refreshes on the server, replacing the
Mac's single `com.tradingsystem.backtest-refresh` LaunchAgent, which runs the same loop. It uses the backend's image, with the scripts mounted from
`./backend/scripts`. It starts with `docker compose up -d` and restarts after a reboot.

- **Schedule.** `deploy/backtest-refresher.sh` runs one loop per job (QQQ, XSP, the Backtests tab; SPY is retired, ADR-0013):
  1. once at container start, then daily at **06:15 ET** (it works in New York time
     itself), it runs `python -m scripts.refresh_<job>_backtest --scheduled`;
  2. each run catches up through the previous session, then waits and publishes the
     current one: QQQ at the close + 60 min, XSP at the close + 75 min (after
     the XSP fly's settlement read), the Backtests tab at the close + 90 min. XSP also does no work from 08:30 ET (60 minutes before the
     open) until the close + 75 min;
  3. a failed run retries every 30 minutes (`REFRESH_RETRY_SECONDS`).

  `REFRESH_JOBS` picks the jobs (default `qqq xsp comparison`).
- **Data only.** The refresher reads Alpaca's historical data and the running app's
  market bars. It places no orders, uses a throwaway database, never writes `.env`
  (mounted read-only), and has no `TS_LIVE_SERVICE`. It writes only the report files
  in `backend/data_cache/`, which the app serves. Both services set
  `HISTORY_CACHE_DIR=/app/data_cache`, and the refresher also sets
  `TZ=America/New_York`. Keep these if you edit the override.
- **XSP reads bars from the app** at `XSP_APP_URL=http://backend:8000`, the backend's
  name inside the Compose network, so it never opens a second Tastytrade session. The
  backend's host-name guard must accept that name: the shipped Compose file sets
  `ALLOWED_HOSTS: ${SITE_ADDRESS:-localhost},backend`. If you override `ALLOWED_HOSTS`
  on this server, keep `backend` in the list and use this server's own names, not the
  Mac's. The name only resolves inside the Compose network.

**Check it after the first start:**

```bash
docker compose logs --tail=50 refresher
docker compose exec -T refresher python -c "import httpx; r = httpx.get('http://backend:8000/api/market/bars', params={'symbol': 'XSP', 'interval': '5m'}); b = r.json(); print(r.status_code, len(b.get('bars') or []), b.get('detail') or b.get('note'))"
```

The log shows each job starting, finishing and its next run at 06:15 ET. The second
command prints the status, the number of bars and any message:
- **`200` and a number above 0:** working.
- **`400 … Untrusted Host header`:** `backend` is missing from `ALLOWED_HOSTS`.
- **`200 0` with a note:** the feed returned no bars. Connect Tastytrade (step 6) and
  check again.

## After deployment

- **Back up the database.** On the Droplet, run the commands below from `/opt/trading-system`. Keep an encrypted copy off the VM, together with both `.env` files, the Compose override, public Caddyfile, and any reports you need. Docker’s `pgdata` volume survives normal updates. `docker compose down -v` deletes it.

  ```bash
  umask 077
  mkdir -p /root/trading-backups
  docker compose exec -T postgres pg_dump -U trading -d trading -Fc \
    > "/root/trading-backups/trading-$(date -u +%Y%m%dT%H%M%SZ).dump"
  ```

- **Update the app.** Choose a time with no active trading session and back up first. Run `git pull --ff-only` in `/opt/trading-system`. Regenerate `deploy/Caddyfile.public` with the `sed` command from step 4. Run `docker compose up -d --build`, then `docker compose exec -T caddy caddy reload --config /etc/caddy/Caddyfile --adapter caddyfile`. Repeat the HTTPS and Connections checks. Keep the existing `.env` files and the same project directory.
- **Backtest reports.** The `refresher` service (step 7) publishes the QQQ and XSP reports daily. The history comes from the one-time copy of `backend/data_cache/` in step 4. To run one by hand: `docker compose exec -T refresher python -m scripts.refresh_xsp_backtest` (or `refresh_qqq_backtest`). On a trading day, a manual XSP run between 08:30 ET (60 minutes before the open) and 75 minutes after the close prints "Inside the XSP quiet window" and exits. It prints "already running" if the scheduled loop is running that job. The one-minute market archive runs inside the backend automatically when data is connected.
