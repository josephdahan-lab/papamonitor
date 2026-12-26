# papaMonitor

Lightweight system monitor for Raspberry Pi (and other Debian-based Linux).
Tracks temperature, CPU, memory, disk, WiFi signal, and network connectivity
with email alerts and a real-time web dashboard.

Designed to run alongside [PapaFrame](https://github.com/josephdahan-lab/papaframe)
but works standalone on any Pi or Linux box.

## Features

- **Temperature** — warning and critical thresholds, throttle detection
- **CPU** — usage percentage and load average
- **Memory & Swap** — usage tracking with configurable alert threshold
- **Disk** — root partition usage with two-tier alerts
- **WiFi** — signal strength monitoring with optional watchdog (auto-restarts
  the interface when the router stops responding)
- **Boot classification** — detects clean reboot, power loss, kernel crash, or
  power issues from the previous boot's journal
- **Uptime records** — keeps how long every boot stayed up (`uptimes.tsv`) and
  shows the longest ones, and where the running boot ranks, on the dashboard
- **Email alerts** — via msmtp with per-issue cooldown to avoid spam
- **Web dashboard** — dark-themed, auto-refreshing, mobile-friendly UI on port 8088
  with live stats, historical charts, and a settings editor

## Requirements

- Raspberry Pi (any model) or Debian/Ubuntu Linux
- Python 3 (no pip packages needed — stdlib only)
- msmtp (for email alerts — optional)

## Installation

### 1. Clone the repo

```bash
cd ~
git clone https://github.com/josephdahan-lab/papamonitor.git
cd papamonitor
```

### 2. Configure email (optional)

Skip this step if you don't want email alerts — you can enable them later
from the web dashboard.

Create the msmtp config:

```bash
sudo nano /etc/msmtprc
```

Example for Gmail:

```
defaults
auth           on
tls            on
tls_trust_file /etc/ssl/certs/ca-certificates.crt
logfile        /var/log/msmtp.log

account        default
host           smtp.gmail.com
port           587
from           your-email@gmail.com
user           your-email@gmail.com
password       your-app-password
```

> **Note:** Gmail requires an [App Password](https://myaccount.google.com/apppasswords)
> if you have 2FA enabled. Regular passwords won't work.

Lock down permissions:

```bash
sudo touch /var/log/msmtp.log
sudo chgrp $(id -gn) /etc/msmtprc /var/log/msmtp.log
sudo chmod 640 /etc/msmtprc
sudo chmod 660 /var/log/msmtp.log
```

The monitor runs as your user, so your group must be able to read the file. With
`chmod 600` for root only, a test with `sudo` works but no alert is ever sent
(`monitor.log` then says "account default not found").

Test it:

```bash
echo "Test from papamonitor" | msmtp your-email@example.com
```

### 3. Review thresholds (optional)

Each host keeps its settings in `monitor.conf`, its own file that is not in
git, so pulling a new version never changes them. It starts as a copy of
`monitor.conf.example` (the defaults below): `setup.sh` creates it, and so does
any script that finds it missing. To change the defaults before installing:

```bash
cp monitor.conf.example monitor.conf
nano monitor.conf
```

| Setting | Default | Description |
|---------|---------|-------------|
| `TEMP_WARN` | 70°C | Temperature warning threshold |
| `TEMP_CRIT` | 80°C | Temperature critical threshold |
| `MEM_WARN` | 90% | Memory usage alert |
| `DISK_WARN` | 85% | Disk usage warning |
| `DISK_CRIT` | 95% | Disk usage critical |
| `CPU_LOAD_WARN` | 0.9 | Load average per core |
| `WIFI_WARN` | -75 dBm | WiFi signal alert |
| `INTERVAL` | 60s | Polling interval |
| `EXTRA_SERVICES` | empty | Services specific to this host, `name\|[host:]port\|health_path\|restart_command` separated by `;`. Shown on the dashboard and checked by the watchdog; with no restart command it only alerts. With `host:port` the service is on another machine and is only alerted on (e.g. `MaxiStreams\|maxistreams:80\|/` on precision) |
| `EMAIL_TO` | admin@dahan.fr | Alert recipient (**change this**) |

All settings can also be changed live from the web dashboard's Settings card.

### 4. Run the installer

```bash
sudo bash setup.sh
```

This will:
- Install msmtp (if not already installed)
- Enable persistent journaling (needed for boot classification)
- Install and start three systemd services
- Set up daily log rotation

### 5. Verify

```bash
sudo systemctl status papamonitor
sudo systemctl status papamonitor-web
```

Open the dashboard: **http://\<pi-ip\>:8088**

## Services

| Service | Type | Description |
|---------|------|-------------|
| `papamonitor` | always-on | Runs `monitor.sh` in a loop — checks all metrics every `INTERVAL` seconds |
| `papamonitor-web` | always-on | Python web dashboard on port 8088 |
| `papamonitor-boot-check` | one-shot | Runs at boot — classifies the previous shutdown (clean reboot, power loss, crash) and sends an alert if unexpected |

## Usage

```bash
# Check service status
sudo systemctl status papamonitor

# View live monitor log
tail -f ~/papamonitor/monitor.log

# Restart after config changes (or just wait — monitor.conf is
# re-read every loop automatically)
sudo systemctl restart papamonitor

# Stop everything
sudo systemctl stop papamonitor papamonitor-web

# Disable on boot
sudo systemctl disable papamonitor papamonitor-web papamonitor-boot-check
```

## Uninstall

```bash
sudo systemctl stop papamonitor papamonitor-web papamonitor-boot-check
sudo systemctl disable papamonitor papamonitor-web papamonitor-boot-check
sudo rm /etc/systemd/system/papamonitor*.service
sudo rm /etc/logrotate.d/pi-monitor
sudo systemctl daemon-reload
```

## Monitored Services

The dashboard tracks status and uptime for these services:

| Service | Port | Type |
|---|---|---|
| Jellyfin | 8096 | Docker |
| Immich | 2283 | Docker |
| PapaBackup | 9999 | Python |
| PapaMonitor | 8088 | Python |
| PapaStuff | 80 | Node.js |
| PapaStreams | 3000 | Node.js |
| PapaBookmarks | 6001 | Node.js |
| PapaFrame | 8000 | N/A (not on all hosts) |

## Service Watchdog

The watchdog (`watchdog.sh`) runs every 2 minutes via `papawatchdog.timer` (it is not called from `monitor.sh`: that unit's capability bounding set blocks `sudo`, so restarts would fail). For each service it:

1. Skips services whose install path is missing on this host, then checks the HTTP health endpoint
2. If down, attempts restart (up to 2 retries)
3. Sends email alert if recovery fails

`setup.sh` installs the timer; to install it by hand:
```bash
sudo cp papawatchdog.service papawatchdog.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now papawatchdog.timer
```

## Outside services and pages

The watchdog above only knows whether the apps on this server run. `outside.py` (hourly, `papaoutside.timer`) looks after the rest, for the Papa apps that are installed here:

- **Outside services, every hour** (some every 6 or 24 hours, to be polite): asks each one for one small thing, with the request the app itself makes, and checks that the answer is *right*. OpenStreetMap once answered `200 OK` with a picture that said "Access blocked", so an answer alone proves nothing.
- **The real pages, once a day** (after 11:00 UTC) and within an hour after a file of an app changed: `pagecheck/check.js` logs in as somebody who may only look, opens the main page of each app in a real browser, and looks for refused or missing pictures, files that don't load, errors and parts that stay empty. It blocks everything that would change something or start the radio.

Two failures in a row send one email, and another one says that it works again. When nothing at all answers, it is our own internet and no service is judged. Nothing is restarted. The results are on the dashboard, under *Outside services and pages*.

```bash
python3 outside.py --now       # check everything now, print it, remember nothing, send nothing
python3 outside.py --pages     # the same, with the pages
python3 -m unittest test_outside
```

To watch another service, write a small function in `outside.py` and add a line to `SERVICES`; for another page, a line in `PAGES` in `pagecheck/check.js`.

The page check is optional (Node, about 300 MB for the browser) and runs only where it is set up:

```bash
cd pagecheck && npm install && npm run setup
node account.js                # makes the PapaLogin account "pagecheck"; its password goes to ~/.config/papamonitor/pagecheck.json
```

**Limits:** it tests one example per service. Instagram, TikTok and Facebook are not watched: they may refuse one video and allow the next. An app added to PapaLogin later is closed to `pagecheck` until `account.js` runs again.

## File structure

```
papamonitor/
├── setup.sh                      # Installer (run with sudo)
├── monitor.sh                    # Main monitor loop
├── monitor.conf.example          # Default settings (in git)
├── monitor.conf                  # This host's settings (not in git, made from the example)
├── web.py                        # Web dashboard server
├── watchdog.sh                   # Service health checker with auto-restart
├── papawatchdog.service          # Watchdog systemd unit
├── papawatchdog.timer            # Watchdog 2-minute timer
├── outside.py                    # Hourly check of outside services, emails (test_outside.py: its tests)
├── pagecheck/                    # Daily look at the real pages in a browser
├── papaoutside.service, .timer   # Their systemd unit and hourly timer
├── boot_check.sh                 # Boot classifier
├── uptimes.py                    # Uptime records (uptimes.tsv), longest uptimes
├── logrotate.conf                # Log rotation template
├── papamonitor.service           # systemd unit templates
├── papamonitor-web.service       #   (paths patched by setup.sh)
└── papamonitor-boot-check.service
```

## Changelog

### v3.1 (2026-12-26)
- Checks the outside services that the apps need every hour and the real pages every day, with an email after two failures in a row and a list on the dashboard

### v3.0 (2026-12-24)
- Shared login of the Papa apps (PapaLogin); changing the settings needs *manage*
- Settings are checked before saving: they are read by shell scripts, so no value can hold shell syntax
- Statistics about three times faster: services checked at the same time, fewer programs started, one answer shared for 5 seconds
- Watchdog asks each app's `/api/health` and also watches PapaRecipes, PapaSecurity and PapaLogin

### v2.8 (2026-12-06)
- `monitor.conf` is no longer in git, so pulls never overwrite a host's settings (until now each host's edits conflicted with the committed copy, which also carried precision's `EXTRA_SERVICES`). The defaults ship as `monitor.conf.example`; `setup.sh`, `monitor.sh`, `watchdog.sh` and `boot_check.sh` create `monitor.conf` from it when missing. **Upgrading a checkout:** copy `monitor.conf` aside, `git checkout -- monitor.conf`, pull, then copy it back (the pull deletes the tracked file)
- The per-loop uptime record is done in awk inside `monitor.sh` instead of starting Python every minute (0.9 s of CPU each time on a Pi Zero); `uptimes.py` still imports the journal's boots once at startup
- logrotate config: `su <user> <group>` in both blocks, so root's logrotate rotates these logs as their owner. Without it, logrotate skips logs in a group-writable directory (the default for a cloned repo) and `logrotate.service` fails every day on Debian / Raspberry Pi OS (Ubuntu sets a global `su` and was not affected). Re-run `setup.sh`, or reinstall `/etc/logrotate.d/pi-monitor`, to apply it

### v2.7 (2026-12-06)
- Uptime records: `monitor.sh` keeps one line per boot in `uptimes.tsv` (boot id, start, last seen, kernel), updated every loop, so a boot keeps the uptime it reached even after a crash or power loss. At startup it imports every boot the journal still has (with its kernel), which also sets the exact end of the previous boot; once in the file, boots outlive journal rotation. The import needs `journalctl --list-boots -o json` (works on precision, systemd 255); where that is not supported it is skipped and records start from the first run
- New **Longest Uptimes** card: the 10 longest boots, the running boot's rank and how long until it beats the record. `python3 uptimes.py top` prints the same list in a terminal

### v2.6 (2026-11-24)
- `EXTRA_SERVICES` accepts `host:port` to watch a service on another machine, e.g. `MaxiStreams|maxistreams:80|/` on precision. The dashboard links to that host and shows no PID or uptime; the watchdog alerts only, after waiting 30s for the other host's own watchdog to restart it

### v2.5 (2026-11-21)
- New `EXTRA_SERVICES` setting in `monitor.conf` for services that only exist on one host (e.g. MaxiStreams on maxistreams). They appear on the dashboard and the watchdog checks them; without a restart command it alerts instead of restarting

### v2.4 (2026-10-07)
- Fix crash loop on ethernet-only hosts: `get_wifi_iface` returned non-zero with no wireless interface, which tripped `set -e` and made `monitor.sh` exit on every start (Sep 27 – Oct 2 on precision)
- Service watchdog runs only from `papawatchdog.timer` (the monitor unit's capability bounding set blocks `sudo`, so restarts from `monitor.sh` always failed); `setup.sh` now installs the timer
- Watchdog checks each service's health endpoint, skips services not installed on the host, and polls up to 30s after a restart; Jellyfin restarts via systemd
- `papamonitor.service` grants `CAP_NET_RAW` so `ping` works under the bounding set

### v2.3 (2026-09-06)
- Added PapaBookmarks service monitoring (port 6001)
- Immich health check now uses `/api/server/ping` instead of `/`

### v2.2 (2026-07-22)
- Watchdog now restarts PapaStuff and PapaStreams via `systemctl restart` instead of spawning background processes (fixes cgroup kill issue where systemd killed restarted services when the watchdog oneshot exited)
- Removed broken standalone `papastream-watchdog.service` (wrong path, pgrep pattern didn't match after `exec`)

### v2.1 (2026-07-09)
- Added PapaStreams service monitoring (port 3000)
- Service names are clickable links to their web UI
- Services show N/A based on install path detection, not port status

### v2.0 (2026-07-08)
- Added service status and uptime monitoring to the dashboard
- Added service watchdog with automatic restart and email alerts
- Added PapaFrame service tracking (N/A for hosts without it)
- Docker services show container uptime via `docker inspect`
- Native services show PID and process uptime
- Watchdog runs every 2 minutes via systemd timer
- Services that aren't installed show as N/A instead of DOWN

### v1.0
- Initial release with system monitoring, charts, boot history, alerts, and web-editable settings
