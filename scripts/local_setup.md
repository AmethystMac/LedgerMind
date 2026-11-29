# Local setup

How to set up LedgerMind on the Linux machine that runs it, start it, and check on it. Written
for a CentOS Stream 9 laptop (GNOME, `dnf`); on another distro, swap in its package manager.

The bot is one long-running process started by hand in `tmux`. There is no auto-restart: if the
machine reboots or the bot stops, start it again yourself. A missing 17:00 report is the sign
that it's down.

Everything the bot keeps lives inside the project folder: `config.toml`, `.env`, `data/` (the
database) and `logs/`.

## 1. Tools

Install git and tmux (needs your password):

```bash
sudo dnf install -y git tmux
```

Install uv for your user (no sudo). It also installs the right Python version later:

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

Open a new terminal afterwards so `uv` is on your `PATH`, then check:

```bash
uv --version
```

## 2. Clock and time zone

The bot works in UTC and pins the daily report to 17:00 Asia/Kolkata itself, so the machine's
time zone doesn't change when anything runs. Setting it to IST just makes `date` and the logs
easier to compare with the report. What matters is that the clock is right:

```bash
timedatectl
```

Look for `System clock synchronized: yes`. To set the time zone (optional):

```bash
sudo timedatectl set-timezone Asia/Kolkata
```

On a machine that dual-boots Windows, `timedatectl` may also say `RTC in local TZ: yes`. That's
Windows' way of keeping the hardware clock, and it's fine as long as the clock is synchronized.

## 3. Get the code

Clone it wherever you like (this guide uses `~/LedgerMind`). If the repository is private, sign
in with a GitHub token or SSH key first.

```bash
git clone https://github.com/AmethystMac/LedgerMind.git ~/LedgerMind
cd ~/LedgerMind
uv sync
```

`uv sync` downloads the Python version the project pins and installs the exact package
versions from `uv.lock`.

Create your settings. The bot refuses to start without `config.toml`:

```bash
cp config.example.toml config.toml
```

API keys go in `.env`. For now the bot needs only a **read-only** Binance API key (it looks up
which on-chain contract each coin has). Create one on Binance with only "Enable Reading" ticked,
then:

```bash
cp .env.example .env
```

and fill in `BINANCE_API_KEY` and `BINANCE_API_SECRET`. Never give this key trading or
withdrawal permission. Check that it works and fill the bot's list of coins:

```bash
uv run python -m ledgermind map-tokens
```

It prints how many Binance coins were matched to a contract on each blockchain in `config.toml`
(`[universe] chains`) and saves them in the database. Running it again just refreshes the list:
coins Binance no longer lists are switched off (kept in the database, but no longer followed),
and so are their pools.
An HTTP 401 error means the key or secret is wrong; a "clock" error means the laptop's time is
off (step 2).

Then find the DEX pools to watch for those coins (no key needed):

```bash
uv run python -m ledgermind find-pools
```

It asks GeckoTerminal for each coin's biggest pool and saves the ones holding at least
`min_liquidity_usd` (`[universe]` in `config.toml`, default $50,000). GeckoTerminal's free API
allows only about 5 calls a minute, so this takes about 5 minutes; run it again to refresh.
It prints how many coins got a pool on each chain, and which coins have none. An HTTP 429 error
means GeckoTerminal is limiting this IP (a VPN exit is a common cause): the bot already waits
and retries a few times, so just try again later.

Check the USDT to rupee rate (no key needed):

```bash
uv run python -m ledgermind fx
```

It prints something like `1 USDT = 92.91 INR (live from CoinGecko, ...)` and saves the rate.
If CoinGecko can't be reached, it prints the last saved rate instead and says how old it is;
a saved rate older than 24 hours (`[fx] max_fallback_age_hours`) isn't used, and you get an
`FX error` saying why.

Every setting you can change is in `config.toml`, one section per area, with a one-line comment
above each. A setting missing from your `config.toml` uses its default; to change a new one,
copy its line from `config.example.toml`. Leave the `[do_not_edit]` section alone.

Always run the bot's commands from the project folder: that's where it looks for
`config.toml`, `.env`, `data/` and `logs/`.

## 4. Keep the machine awake

A sleeping laptop is a stopped bot. Two things put it to sleep: closing the lid, and being idle
on battery. Change both once.

**Closing the lid.** Tell the system to ignore the lid switch, on battery and on mains power:

```bash
sudo mkdir -p /etc/systemd/logind.conf.d
printf '[Login]\nHandleLidSwitch=ignore\nHandleLidSwitchExternalPower=ignore\n' | sudo tee /etc/systemd/logind.conf.d/ledgermind-lid.conf
```

Then reboot (restarting the login service instead can log you out of the desktop). After the
reboot, check it took effect:

```bash
systemd-analyze cat-config systemd/logind.conf | grep HandleLidSwitch
```

The last `HandleLidSwitch=` and `HandleLidSwitchExternalPower=` lines should say `ignore`.

**Idle on battery.** Run these in a terminal on the laptop's own desktop (not over SSH), because
they're GNOME settings for your user:

```bash
gsettings set org.gnome.settings-daemon.plugins.power sleep-inactive-battery-type 'nothing'
gsettings set org.gnome.settings-daemon.plugins.power sleep-inactive-ac-type 'nothing'
```

The screen still turns off and locks as usual; only suspend is disabled. With the lid closed,
keep the laptop somewhere it can breathe, not in a bag.

Check it once the bot is running (step 5): close the lid for five minutes, open it, and look at
the last heartbeats. There should be one per minute with no gap:

```bash
grep heartbeat logs/ledgermind.log | tail -n 8
```

## 5. Start the bot in tmux

tmux keeps the bot running after you close the terminal or SSH connection.

```bash
cd ~/LedgerMind
tmux new -s ledgermind
```

Inside tmux:

```bash
uv run python -m ledgermind run
```

You'll see a heartbeat line at start and then one every 60 seconds. The bot also refreshes its
coins and pools (the same work as `map-tokens` and `find-pools`) once at start and then every
24 hours: a `universe: ok` line about 5 minutes after start. It also fetches the USDT to rupee
rate at start and every 30 minutes (`[fx] refresh_minutes`): an `fx: ok` line. If CoinGecko is
down, `fx: failed` says so, and the bot keeps using the last rate for up to 24 hours. That needs the Binance key in `.env`;
without it, or if Binance or GeckoTerminal is down, you'll see one `universe: failed` line saying
why, the bot keeps running, and the next day's run tries again. To leave it running, detach
with **Ctrl+B, then D**. To come back later:

```bash
tmux attach -t ledgermind
```

To stop the bot cleanly, attach and press **Ctrl+C**. It finishes what it's doing, logs
"LedgerMind stopped cleanly" and exits. Type `exit` to close the tmux session.

## 6. Check on it

From any other terminal, or over SSH from another device:

```bash
ssh you@laptop-address
cd ~/LedgerMind
uv run python -m ledgermind status
```

`status` only reads the database, so it's safe while the bot runs. It shows the mode, the
database path, the last heartbeat and the last run of each job. A heartbeat from a few seconds
ago means the bot is alive. If `status` says the heartbeat is stale, the bot has stopped.

To check that the laptop can reach Binance (no API key needed, nothing is traded):

```bash
uv run python -m ledgermind market
```

It prints the best bid and ask and the minimum order for BTC, ETH, SOL, JUP and PEPE against
USDT (or the pairs you name, e.g. `market BTCUSDT`). An error such as a timeout or HTTP 418/429
means Binance can't be reached or is limiting this IP; a VPN exit is a common cause.

To find the laptop's address on your home network, run `hostname -I` on it. SSH needs the SSH
server running on the laptop (`sudo systemctl enable --now sshd`).

The full log is in `logs/ledgermind.log` (older ones are `ledgermind.log.1`, `.2`, ...):

```bash
tail -n 50 logs/ledgermind.log
```

## 7. Things that stop the bot

- **Rebooting or shutting down.** After any reboot, including one after `sudo dnf upgrade`,
  start the bot again (step 5). Before installing updates, stop the bot with Ctrl+C first.
- **Booting into Windows.** On a dual-boot laptop the bot only runs while Linux is up. Make sure
  Linux is the default boot entry, so an unplanned restart comes back into it.
- **Running out of battery.** The battery covers short power cuts; a long one shuts the laptop
  down. Keep it plugged in.
- **A VPN.** Turning a VPN on, or switching its server, changes the IP address the bot's
  requests come from. Paper mode doesn't care. Live mode will if the Binance API key is locked
  to one IP. Some sites also block or slow down VPN addresses, so if API calls start failing,
  try with the VPN off first.

## 8. Quick checklist when something looks wrong

1. `uv run python -m ledgermind status`: is the heartbeat recent?
2. `tmux ls`: is the `ledgermind` session still there? `tmux attach -t ledgermind` to see the
   last output.
3. `tail -n 100 logs/ledgermind.log`: look for `ERROR` or a traceback.
4. `uv run python -m ledgermind market`: can the laptop reach Binance?
   `uv run python -m ledgermind map-tokens`: does the API key still work?
   `uv run python -m ledgermind find-pools`: can the laptop reach GeckoTerminal? (slow)
   `uv run python -m ledgermind fx`: can the laptop reach CoinGecko?
5. Restart: Ctrl+C in tmux (if it's still running), then `uv run python -m ledgermind run`.

Don't open the database with the system `sqlite3` tool: on CentOS Stream 9 it's too old for
this schema and reports `malformed database schema`. The database is fine; use `status`, or
Python through uv (`uv run python`), which brings its own newer SQLite.
