# AEC LAN Dashboard for Aferiy PS240 & Shelly Pro 3EM

A tiny, dependency-free local dashboard for the **Aferiy PS240** (and other **AECC / AEC Cloud**
energy storage systems on the same EMS platform) with optional **Shelly Pro 3EM**
grid metering.

It talks directly to the EMS over the local network on TCP 8080, so there is no cloud
account, no app, and no internet access involved. Everything is read-only: it sends
`Get` JSON requests only.

```
Browser ──HTTP──▶ server.py (this app) ──TCP 8080──▶ AECC EMS master ──▶ storage units
                         └────────────────HTTP─────▶ Shelly Pro 3EM
```

## Features

- Live cards for battery SOC, battery output, PV power, grid-tied output, charging and grid power
- 30-minute power history chart (battery / PV / grid-tied / Shelly grid / EMS meter)
- Per-storage-unit breakdowns under the SOC and battery-output cards
- Schedule and control state: enabled slots, setpoints, SOC limits, EMS mode
- Smart-plug card (e.g. Shelly Plus Plug) and device info (firmware, serial, RSSI)
- **Settings page** to change the storage master IP, the Shelly IP, or turn Shelly off
  (falls back to the EMS's own meter) — saved to `config.json`, applied on the next poll
- Optional extra: the only runtime requirement is Python 3.10+ (standard library only)

## Requirements

- Python **3.10+** (no pip packages needed)
- The EMS must be in **master mode** and reachable on your LAN (default TCP 8080)
- A browser on the same machine, or any machine that can reach the dashboard port

Tested on an **Aferiy PS240** pair with two storage units, firmware **1.4.9.8.601**.
Newer AECC firmware versions document a named-field control API instead of the
numeric-register one used here — see [Compatibility](#compatibility).

## Quick start

```bash
git clone https://github.com/gazcorb/aec-lan-dashboard-for-aferiy-ps240-and-shelly-pro-3em.git
cd aec-lan-dashboard-for-aferiy-ps240-and-shelly-pro-3em
python3 server.py
# open http://localhost:8090
```

On first run the dashboard opens the **Setup** page automatically and asks for:

| Field | Meaning |
|---|---|
| Storage master (EMS) IP | IP of the EMS master on your LAN (default port 8080) |
| Storage master TCP port | Usually 8080 |
| Use Shelly Pro 3EM | Tick if you have a Shelly Pro 3EM feeding the grid measurement |
| Shelly device IP | IP of the Shelly (if enabled) |

Hit **Test connection** to check both without saving, then **Save**.
Settings are stored in `config.json` next to `server.py` (git-ignored).

### Environment variables

| Variable | Default | Purpose |
|---|---|---|
| `PORT` | `8090` | HTTP port the dashboard listens on |
| `HOST` | `0.0.0.0` | Listen address (set `127.0.0.1` to keep it local) |
| `AEC_IP` | `192.168.1.50` | Default storage master IP (used until `config.json` exists) |
| `AEC_PORT` | `8080` | Default storage master port |
| `SHELLY_IP` | `192.168.1.60` | Default Shelly IP |
| `AEC_POLL` | `10` | Poll interval in seconds |
| `AEC_CONFIG` | `./config.json` | Path to the settings file |

## Run it permanently

### systemd (Linux)

```bash
sudo mkdir -p /opt/aec-lan-dashboard
sudo cp server.py index.html /opt/aec-lan-dashboard/
sudo cp contrib/aec-dashboard.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now aec-dashboard
```

`config.json` will live in `/opt/aec-lan-dashboard/` and is written by the Settings page.

### Docker

```bash
docker build -t aec-lan-dashboard .
docker run -d --name aec-dashboard -p 8090:8090 \
  -v aec-dashboard-data:/data \
  aec-lan-dashboard
```

or with Compose:

```bash
docker compose up -d
```

The image runs as an unprivileged user; settings live in the `/data` volume.
Prebuilt images are published to `ghcr.io/gazcorb/aec-lan-dashboard-ps240` on pushes to `main`
and version tags.

## How it works

The app polls three read-only JSON methods on the EMS over TCP 8080:

| Method | What it returns |
|---|---|
| `Get: EnergyParameter` | System summary, storage units, plugs |
| `Get: DeviceManagement` | Serial, firmware, build code, Wi-Fi RSSI |
| `Get: Energycontrolparameters` | EMS mode, SOC limits and the 16 schedule slots |

Frame rules: UTF-8 JSON, one request per line terminated with `\n`, one answer per
request (wait for a full JSON object before sending the next), incrementing `SerialNumber`,
`CommandSource: "HA"`. See [docs/](docs/) in the upstream AECC documentation
(`https://doc.ai-ec.cloud:8443/doc/appEMS-en?language=en`) for the newer named-field variant.

**Unit scaling traps** (also what makes the numbers trustworthy):

- `SSumInfoList` power fields are watts (1 W)
- `Storage_list` powers (`BatteryDischargingPower`, `AcInActivePower`, `PvChargingPower`,
  `AcChargingPower`, `BatteryChargingPower`) are **0.1 W**; `OffGridLoadPower` is 1 W
- `PlugInfoList` power/voltage/current are **0.1** units (`PlugVol` 0.1 V, `PlugActvePower` 0.1 W)

Older firmware (this app's target) does not report per-unit PV, and sometimes drops
back-to-back TCP requests — the poller spaces requests and retries each up to 3 times.

## HTTP API

| Endpoint | Method | Purpose |
|---|---|---|
| `/` | GET | The single-page dashboard |
| `/api/snapshot` | GET | Current snapshot + history ring buffer |
| `/api/settings` | GET | Current settings, defaults and config path |
| `/api/settings` | POST | Validate + save settings (`{"storage_ip","storage_port","shelly_ip","shelly_enabled"}`) |
| `/api/settings/test` | POST | Read-only reachability test of the submitted addresses |

## Compatibility

- Targets the **legacy numeric-register** local protocol (e.g. firmware 1.4.9.8.601 / 1.4.8.x).
  If your unit's `EnergycontrolparametersList` read returns `ControlInfo: {}` and
  `Energycontrolparameters` with `RegControlAddr` works, this is the right build.
- Newer documented firmware (1.4.9.10.1, 1.9.3.10.5, 1.4.9.9.9.4.0) uses named control
  fields (`EnergycontrolparametersList`); those units should still return `EnergyParameter`,
  but control/schedule data is not implemented for that variant yet.
- Read-only: there are no `Set` commands in this app. Changing schedules would be a
  separate feature and is deliberately out of scope here.
- No authentication — run it on a trusted LAN only.

## License

MIT — see [LICENSE](LICENSE).

Not affiliated with AECC, Aferiy (PS240), Shelly or Allterco. Use at your own risk.
