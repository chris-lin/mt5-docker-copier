# MT5 & Futures Docker Copier Hub

## Overview

A lightweight, low-latency copy trading hub running on Linux via Docker, Wine, and Python. It bridges headless **MetaTrader 5 (MT5)** instances with **Futures Prop Firms** (**Tradovate** & **TradingView**), letting you copy trades across multiple CFD brokers (Vantage, Exness, FTMO, FundedNext) and Futures accounts (Tradeify, Apex, Lucid Trading, Topstep) from a single mobile-friendly Web Dashboard.

---

## Architecture & Key Features

* **Headless MT5 Docker Engine**: Runs Master and Slave MT5 terminals inside minimal Linux containers via Wine (no X11/GUI required), with one-click dual-side account switching (`👤 Accounts`) and hot-swappable broker profile presets.
* **4-Way Bidirectional Copy Trading (MT5 ↔ Futures)**: Routes **MT5 → MT5**, **MT5 → Futures**, **Tradovate / TradingView → MT5**, and **TradingView Webhook → MT5** in parallel, with anti-self-loop protection and net-position (`netPos`) layering for scale-ins, partial closes, and reversals.
* **Direct Tradovate Integration & Multi-Account Sync**: Connects directly to Tradovate REST & real-time WebSocket (`< 0.1s` push, zero REST polling quota) with `$0` bridge fees. Supports multiple independent logins (e.g., Tradeify + Apex) via 1-click browser bookmarklet sync, automatic 35-minute token renewal, live token health badges, and webhook adapters (`Standard`, `TradersPost`, `PickMyTrade`).
* **Automatic Front-Month Contract Rollover**: Configure root or continuous symbols (`MNQ`, `MGC`, `MBT`, `MNQ1!`, `MGC1!`) to auto-resolve the active front-month contract via Tradovate API (with CME/COMEX roll-calendar fallback), while pinning opened contracts per ticket so trades spanning rollover day still close cleanly.
* **Flexible Symbol Mapping & Lot Sizing**: Decoupled broker symbol mapping, source-symbol priority lot rules, strict integer-contract futures whitelists, and wildcard futures-to-CFD reverse mapping.
* **Execution Safeguards**: Proportional partial close synchronization (`PARTIAL`) with dual-anchor tracking, Stealth SL/TP (`0;0` on open to avoid cross-broker quote rejections), and restart idempotency guards against duplicate entries.
* **Web Dashboard & VPS Monitor**: Zero-dependency desktop/mobile UI (`http://127.0.0.1:8080`, Basic Auth) with live EA/token status, hot-reloadable `.config/` JSON settings, automatic backups, and a lightweight 5s-cached VPS load bar.

---

## Repository Structure

```text
mt5-docker-copier/
├── .gitignore
├── README.md
├── CHANGELOG.md                   # Release history (v1.0 -> v3.3)
├── docker-compose.yml.example     # Docker Compose template
├── setup_firewall.sh              # Automated host firewall configuration
├── search_servers.sh              # Headless broker server search automation
├── copier_hub.py                  # Python TCP routing hub & Web Dashboard (v3.3)
├── futures_copier.py              # Multi-Prop Futures Copier & TradingView/Tradovate Master engine
├── vps_monitor.py                 # Zero-dependency 5s cached VPS resource monitor
├── .config/                       # Runtime JSON configurations (auto-seeded from config_templates/)
├── config_templates/              # Tracked configuration templates
│   ├── symbol_map.example.json    # Template for symbol_map.json
│   ├── lot_rules.example.json     # Template for lot_rules.json
│   ├── presets.example.json       # Template for multi-broker profile presets
│   ├── accounts.example.json      # Template for Master/Slave MT5 credentials
│   ├── futures_copier.example.json# Template for Multi-Prop Futures parallel copier
│   ├── mt5-server.ini.example     # MT5 startup config template
│   └── common.ini.example         # Global MT5 flags (AllowDllImport, ExpertsEnable)
├── web/
│   ├── index.html                 # Dashboard HTML layout
│   ├── style.css                  # Responsive desktop & mobile stylesheet
│   └── app.js                     # Dashboard frontend application logic
├── mql5/
│   ├── VantageSender.mq5          # Master Sender EA (Winsock-based)
│   └── FTMOReceiver.mq5           # Slave Receiver EA (Winsock + Dual-Anchor Tracking)
└── tests/
    └── test_web_api.py            # Automated unit test suite
```

---

## Configuration Reference

### `symbol_map.json`
Maps source broker symbol names to target broker symbol names:

```json
{
  "NAS100.r": "US100.cash",
  "NAS100": "US100.cash",
  "XAUUSD247": "XAUUSD",
  "XAUUSD.tv": "XAUUSD",
  "US30.r": "US30.cash",
  "GER40.r": "GER40.cash"
}
```

### `lot_rules.json`
Defines lot conversion logic. The engine checks **`SourceSymbol` first**, then falls back to **`TargetSymbol`**. Within a matched rule, evaluation priority is: `fixed_lot` -> `lot_map` -> `multiplier` -> `default_multiplier`.

```json
{
  "default_multiplier": 1.0,
  "min_lot": 0.01,

  "rules": {
    "XAUUSD247": {
      // Source-symbol specific override (e.g., 0.25x for XAUUSD247 -> XAUUSD)
      "multiplier": 0.25
    },
    "XAUUSD.tv": {
      // Source-symbol specific override (e.g., 25x for mini-contract XAUUSD.tv -> XAUUSD)
      "multiplier": 25.0
    },
    "XAUUSD": {
      // Target-symbol fallback (applies when trading regular XAUUSD)
      "multiplier": 1.0
    },
    "US100.cash": {
      // Exact ladder matching: "SourceLot": TargetLot
      "lot_map": {
        "0.1": 0.2,
        "0.2": 0.4,
        "0.5": 1.0,
        "1.0": 2.0
      },
      "default_multiplier": 1.0
    },
    "EURUSD": {
      // Fixed lot size regardless of master volume
      "fixed_lot": 0.5
    }
  }
}
```

---

## Step-by-Step Setup Guide

### 1. Prepare MT5 Installation Folders
Copy an existing, initialized Windows MT5 terminal installation into two local directories:

```bash
mkdir -p vantage_data ftmo_data
cp -r /path/to/windows/mt5/* vantage_data/
cp -r /path/to/windows/mt5/* ftmo_data/
```

### 2. Configure MT5 Terminal Settings

#### `mt5-server.ini`
Place a tailored `mt5-server.ini` inside each instance's root folder.

Example for FTMO (`ftmo_data/mt5-server.ini`):
```ini
[Common]
Server=FTMO-Demo
Login=YOUR_LOGIN
Password=YOUR_PASSWORD
News=0
Experts=1

[Experts]
Enabled=1
AllowLiveTrading=1
AllowDllImport=1

[StartUp]
Expert=FTMOReceiver
Symbol=XAUUSD
Period=M1
EnableTrading=1
```
*(Repeat configuration for `vantage_data/mt5-server.ini` with `Expert=VantageSender` and Vantage broker credentials).*

#### `common.ini`
Ensure `common.ini` in each data directory enables DLLs and Automated Trading:

```ini
[Common]
News=0
Experts=1
AllowDllImport=1
ExpertsEnable=1
```

### 3. Compile and Deploy EAs
1. Open MetaEditor on Windows.
2. Compile `mql5/VantageSender.mq5` to produce `VantageSender.ex5`.
3. Compile `mql5/FTMOReceiver.mq5` to produce `FTMOReceiver.ex5`.
4. Deploy the compiled binaries:
   ```bash
   cp VantageSender.ex5 vantage_data/MQL5/Experts/
   cp FTMOReceiver.ex5 ftmo_data/MQL5/Experts/
   ```

### 4. Configure Host Firewall
Allow incoming traffic from internal Docker bridge interfaces (`docker0` and `br-+`):

```bash
chmod +x setup_firewall.sh
sudo ./setup_firewall.sh
```

### 5. Start Docker Containers
Prepare your `docker-compose.yml` from `docker-compose.yml.example`, then build and run:

```bash
docker build -t mt5-headless .
docker compose up -d
```

#### Discover Broker Servers (`search_servers.sh`)
> [!IMPORTANT]
> If you want to connect to a specific broker's server, please make sure to search for the broker server first (e.g., `./search_servers.sh Vantage`), otherwise MT5 might fail to connect.
>
> In headless mode, MT5 requires broker network endpoints and server definitions to be cached in `servers.dat`. When connecting to a broker for the first time, use `search_servers.sh` while the container is running to trigger GUI-based server search automation via Xvfb:
>
> ```bash
> # Copy script into container (if not already mounted)
> docker cp search_servers.sh mt5_vantage:/mt5/
>
> # Run server discovery for the target broker
> docker exec -it mt5_vantage ./search_servers.sh Vantage
> ```
> *(Repeat for FTMO or other brokers as needed, e.g., `docker exec -it mt5_ftmo ./search_servers.sh FTMO`).*


### 6. Start the TCP Bridge
Launch the central router on the host machine:

```bash
python3 copier_hub.py
```

Once the containers start up, you will see `[CONNECTED]` events from both the Vantage sender (port 9001) and the FTMO receiver (port 9002).

### 7. Access Web Dashboard (Live Monitoring & Dynamic Config)
`copier_hub.py` includes a built-in web management interface running on `http://127.0.0.1:8080`.

You can access the dashboard securely using either of the following two methods:

#### Method A: Local Access via SSH Tunnel (Recommended for Desktop)
Forward port `8080` from your VPS to your local computer:

```bash
ssh -L 8080:127.0.0.1:8080 user@YOUR_VPS_IP
```

Then open your local browser at:
```text
http://localhost:8080
```

#### Method B: Remote Access on Any Device via Cloudflare Tunnel (Recommended for Mobile)
To securely access and configure the dashboard from any smartphone, tablet, or external computer without exposing ports to the public internet:
1. Connect `127.0.0.1:8080` using Cloudflare Zero Trust Tunnels to your custom domain (e.g., `copier.your-domain.com`).
2. Access `https://copier.your-domain.com` directly from any mobile browser (iOS Safari, Android Chrome).
3. The interface features touch-optimized cards, decimal keypads, iOS auto-zoom prevention, and PWA "Add to Home Screen" support.

* **Default Credentials**:
  * Username: `admin`
  * Password: `admin123` *(changeable in the dashboard's "Security" tab or via `WEB_USER` / `WEB_PASS` env variables)*
* **Key Capabilities**:
  * **Real-time Status Badges**: Live indicators showing whether `copier_hub.py` is running, which Master/Slave accounts are currently active, and whether EAs are connected.
  * **Active Profile Switcher Bar**: One-click switching (`⚡ Apply Profile`) and saving (`💾 Save Preset`) of `(symbol_map + lot_rules)` broker presets (`Vantage -> FTMO`, `Vantage -> FundedNext`, `Exness -> FTMO`, `Exness -> FundedNext`).
  * **Dual-Side MT5 Account Switcher**: Dedicated **`👤 Accounts`** tab to manage and switch both **Master (Sender)** and **Slave (Receiver)** MT5 accounts (`⚡ Switch & Restart`), automatically updating `mt5-server.ini`, applying linked profile presets, and restarting the target Docker container.
  * **Multi-Prop Futures & Universal Master Tab**: Dedicated **`🚀 Futures Copier`** tab to manage multiple Futures Prop Firm accounts (**Tradeify**, **Lucid Trading**, **Topstep**, **Apex**) with independent per-account token health badges, automatic front-month contract rollover (`MNQ`, `MGC`, `MBT` -> live `↳ Auto` preview), 1-click **`🔖 ⚡ Sync Tradovate to Copier`** smart account matching (`POST /api/tradovate-sync`), and the **Real-Time Tradovate Master WebSocket Stream** or `POST /api/master-webhook`.
  * **Visual Configuration & Hot-Reload**: Add, edit, and delete symbol mappings (`.config/symbol_map.json`), lot sizing rules (`.config/lot_rules.json`), and futures rules (`.config/futures_copier.json`) with immediate in-memory hot-reload and automatic timestamped backups in `backups/`.
  * **Live Activity Console**: Stream real-time trade signals (`OPEN`, `PARTIAL`, `CLOSE`) and connection logs.

---

## Verification & Monitoring

* **Run Automated Unit Tests**:
  ```bash
  python3 -m unittest discover -s tests -v
  ```
* **View Python Hub Logs**: Inspect connection status, volume mapping calculations, and dispatched execution commands in real time directly from the terminal running `copier_hub.py`.
* **View Container Logs**:
  ```bash
  docker compose logs -f
  ```
* **Verify MT5 Execution**: Inspect terminal trade history and journal logs within `ftmo_data/MQL5/Logs/` or directly from your MT5 mobile application.


## License

MIT License - see LICENSE file for details.