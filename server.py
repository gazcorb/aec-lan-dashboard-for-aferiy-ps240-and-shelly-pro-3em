#!/usr/bin/env python3
"""AEC Cloud LAN dashboard backend (read-only).

Polls an AFERIY/AECC EMS master on TCP 8080 via the legacy register protocol
(firmware 1.4.8.601 / 1.4.9.8.601) and serves a single-page dashboard.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import socket
import threading
import time
import urllib.request
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DEVICE_IP = os.environ.get("AEC_IP", "192.168.1.50")
DEVICE_PORT = int(os.environ.get("AEC_PORT", "8080"))
SHELLY_IP = os.environ.get("SHELLY_IP", "192.168.1.60")
HTTP_PORT = int(os.environ.get("PORT", "8090"))
POLL_SECONDS = float(os.environ.get("AEC_POLL", "10"))
HOST = os.environ.get("HOST", "0.0.0.0")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.environ.get("AEC_CONFIG", os.path.join(BASE_DIR, "config.json"))

DEFAULT_CONFIG = {
    "storage_ip": DEVICE_IP,
    "storage_port": DEVICE_PORT,
    "shelly_ip": SHELLY_IP,
    "shelly_enabled": True,
}
CONFIG_LOCK = threading.Lock()
WAKE = threading.Event()
_HOST_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9\-.]{0,253}[A-Za-z0-9])?$")


def valid_host(value) -> bool:
    if not isinstance(value, str):
        return False
    v = value.strip()
    if not v or len(v) > 255:
        return False
    try:
        ipaddress.ip_address(v)
        return True
    except ValueError:
        pass
    labels = v.rstrip(".").split(".")
    if all(label.isdigit() for label in labels):
        return False  # dotted-numeric that is not a valid IPv4 address
    return bool(_HOST_RE.match(v))


def normalize_config(data: dict) -> dict:
    """Validate a settings payload; raises ValueError with a readable message."""
    if not isinstance(data, dict):
        raise ValueError("body must be a JSON object")
    storage_ip = str(data.get("storage_ip", "")).strip()
    if not valid_host(storage_ip):
        raise ValueError("storage_ip must be an IPv4 address or hostname")
    try:
        storage_port = int(data.get("storage_port", 8080))
    except (TypeError, ValueError):
        raise ValueError("storage_port must be a number")
    if not (1 <= storage_port <= 65535):
        raise ValueError("storage_port must be 1-65535")
    shelly_enabled = bool(data.get("shelly_enabled", True))
    shelly_ip = str(data.get("shelly_ip", "")).strip()
    if shelly_enabled and not valid_host(shelly_ip):
        raise ValueError("shelly_ip must be an IPv4 address or hostname when Shelly is enabled")
    if shelly_ip and not valid_host(shelly_ip):
        raise ValueError("shelly_ip must be an IPv4 address or hostname")
    return {
        "storage_ip": storage_ip,
        "storage_port": storage_port,
        "shelly_ip": shelly_ip,
        "shelly_enabled": shelly_enabled,
    }


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    try:
        with open(CONFIG_PATH, encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        return cfg
    try:
        cfg.update(normalize_config({**cfg, **raw}))
    except ValueError:
        pass
    return cfg


CONFIG = load_config()


def get_config() -> dict:
    with CONFIG_LOCK:
        return dict(CONFIG)

CONTROL_REGS = [
    3000, 3019, 3020, 3021, 3022, 3023, 3024, 3030,
    3031, 3032, 3033, 3034, 3035, 3036, 3037, 3038, 3039,
] + list(range(3003, 3019))


def _request(cfg: dict, payload: dict, deadline: float = 6.0) -> dict:
    """One connection, one request, read until a complete JSON object parses."""
    dec = json.JSONDecoder()
    sock = socket.create_connection((cfg["storage_ip"], cfg["storage_port"]), timeout=4.0)
    try:
        sock.sendall((json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8"))
        buf = b""
        t0 = time.time()
        while time.time() - t0 < deadline:
            try:
                sock.settimeout(max(0.2, deadline - (time.time() - t0)))
                chunk = sock.recv(65536)
            except socket.timeout:
                break
            if not chunk:
                break
            buf += chunk
            try:
                obj, _ = dec.raw_decode(buf.decode("utf-8", "replace").lstrip())
                return obj
            except ValueError:
                continue
        raise TimeoutError(f"no complete JSON ({len(buf)} bytes)")
    finally:
        try:
            sock.close()
        except OSError:
            pass


_serial = 0
_serial_lock = threading.Lock()


def _next_serial() -> int:
    global _serial
    with _serial_lock:
        _serial = (_serial % 100000) + 1
        return _serial


def _get(cfg: dict, method: str, extra: dict | None = None, deadline: float = 6.0, attempts: int = 3) -> dict | None:
    last: Exception | None = None
    for i in range(attempts):
        try:
            return _request(
                cfg,
                {
                    "Get": method,
                    "SerialNumber": _next_serial(),
                    "CommandSource": "HA",
                    **(extra or {}),
                },
                deadline=deadline,
            )
        except Exception as exc:  # noqa: BLE001
            last = exc
            time.sleep(0.6)
    raise last  # type: ignore[misc]


def _num(v, default=None):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _http_json(url: str, timeout: float = 3.0):
    with _NO_PROXY_OPENER.open(urllib.request.Request(url, headers={"Accept": "application/json"}), timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def poll_shelly(cfg: dict) -> dict:
    shelly_ip = cfg["shelly_ip"]
    status = _http_json(f"http://{shelly_ip}/rpc/Shelly.GetStatus")
    info = _http_json(f"http://{shelly_ip}/rpc/Shelly.GetDeviceInfo")
    em = status.get("em:0") or next((v for k, v in status.items() if k.startswith("em:")), {})
    ed = status.get("emdata:0") or next((v for k, v in status.items() if k.startswith("emdata:")), {})
    total = _num(em.get("total_act_power"))
    phases = []
    for ph in ("a", "b", "c"):
        phases.append(
            {
                "phase": ph.upper(),
                "w": _num(em.get(f"{ph}_act_power")),
                "v": _num(em.get(f"{ph}_voltage")),
                "a": _num(em.get(f"{ph}_current")),
                "pf": _num(em.get(f"{ph}_pf")),
            }
        )
    import_wh = _num(ed.get("total_act"))
    export_wh = _num(ed.get("total_act_ret"))
    return {
        "ts": time.time(),
        "total_w": total,
        "phases": phases,
        "freq_hz": _num(em.get("c_freq")) or _num(em.get("a_freq")),
        "import_kwh": None if import_wh is None else import_wh / 1000.0,
        "export_kwh": None if export_wh is None else export_wh / 1000.0,
        "mac": info.get("mac"),
        "fw": info.get("ver"),
        "model": info.get("model"),
    }


def _parse_slot(raw: str) -> dict:
    parts = str(raw).split(",")
    try:
        enable = int(parts[0]) == 1
        start, end = parts[1], parts[2]
        power = int(parts[3])
        field5 = int(parts[4])
        mode = int(parts[5])
        max_soc = int(parts[9]) if len(parts) > 9 else None
        min_soc = int(parts[10]) if len(parts) > 10 else None
    except (IndexError, ValueError):
        return {"raw": raw, "error": True}
    return {
        "enable": enable,
        "start": start,
        "end": end,
        "power_w": power,
        "field5": field5,
        "mode": mode,
        "max_soc": max_soc,
        "min_soc": min_soc,
        "raw": raw,
    }


def poll_once(cfg: dict) -> dict:
    errors: list[str] = []
    ep = None
    dm = None
    cp = None

    try:
        ep = _get(cfg, "EnergyParameter")
    except Exception as exc:  # noqa: BLE001
        errors.append(f"EnergyParameter: {type(exc).__name__}: {exc}")
    time.sleep(0.4)
    if ep:
        try:
            dm = _get(cfg, "DeviceManagement", {"RegDeviceManagementAddr": [2, 8, 9, 20, 21, 76]}, deadline=4.0)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"DeviceManagement: {type(exc).__name__}: {exc}")
        time.sleep(0.4)
        try:
            cp = _get(cfg, "Energycontrolparameters", {"RegControlAddr": CONTROL_REGS})
        except Exception as exc:  # noqa: BLE001
            errors.append(f"Energycontrolparameters: {type(exc).__name__}: {exc}")

    grid = None
    if cfg.get("shelly_enabled"):
        try:
            grid = poll_shelly(cfg)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"Shelly: {type(exc).__name__}: {exc}")

    snap: dict = {"ts": time.time(), "errors": errors}
    if grid:
        snap["grid"] = grid

    if ep:
        summary = ep.get("SSumInfoList") or {}
        snap["summary"] = {
            "meter_w": _num(summary.get("MeterTotalActivePower")),
            "pv_w": _num(summary.get("TotalPVPower")),
            "battery_out_w": _num(summary.get("TotalBatteryOutputPower")),
            "grid_out_w": _num(summary.get("TotalGridOutputPower")),
            "backup_w": _num(summary.get("TotalBackUpPower")),
            "soc": _num(summary.get("AverageBatteryAverageSOC")),
            "charge_w": _num(summary.get("TotalChargePower")),
            "smart_load_w": _num(summary.get("TotalSmartLoadElectricalPower")),
            "control_enable": summary.get("ControlEnableStatus"),
        }
        storage = []
        for item in ep.get("Storage_list") or []:
            storage.append(
                {
                    "dev": item.get("DevAddr"),
                    "sn": item.get("StorageSN"),
                    "status": item.get("StorageStatus"),
                    "soc": item.get("BatterySoc"),
                    "discharge_w": _div10(item.get("BatteryDischargingPower")),
                    "ac_in_w": _div10(item.get("AcInActivePower")),
                    "pv_chg_w": _div10(item.get("PvChargingPower")),
                    "ac_chg_w": _div10(item.get("AcChargingPower")),
                    "battery_chg_w": _div10(item.get("BatteryChargingPower")),
                    "offgrid_w": _num(item.get("OffGridLoadPower")),
                    "pv_strings": item.get("PvStringCount"),
                }
            )
        snap["storage"] = storage

        plugs = []
        for item in ep.get("PlugInfoList") or []:
            plugs.append(
                {
                    "sn": item.get("PlugSN"),
                    "name": "Shelly Plus Plug UK" if item.get("lsThirdParty") == 1 and item.get("FansDevType") == 200 else None,
                    "status": item.get("PlugStatus"),
                    "power_w": _div10(item.get("PlugActvePower")),
                    "voltage_v": _div10(item.get("PlugVol")),
                    "current_a": _div10(item.get("PlugCurrent")),
                    "rated_w": _div10(item.get("PlugRatePower")),
                    "energy": item.get("PlugElectricity"),
                    "third_party": item.get("lsThirdParty"),
                }
            )
        snap["plugs"] = plugs

    if dm:
        info = dm.get("ControlInfo") or {}
        snap["device"] = {
            "serial": info.get("8"),
            "firmware": info.get("21"),
            "reg2": info.get("2"),
            "reg9": info.get("9"),
            "build": info.get("20"),
            "rssi_dbm": info.get("76"),
        }

    if cp:
        c = cp.get("ControlInfo") or {}
        slots = []
        for reg in range(3003, 3019):
            raw = c.get(str(reg))
            if raw is None:
                continue
            slot = _parse_slot(raw)
            slot["reg"] = reg
            slots.append(slot)
        snap["control"] = {
            "ems_enabled": c.get("3000") == "1",
            "schedule_mode": c.get("3020"),
            "ai_charge": c.get("3021") == "1",
            "ai_discharge": c.get("3022") == "1",
            "min_soc": _num(c.get("3023")),
            "max_soc": _num(c.get("3024")),
            "custom_mode": c.get("3030") == "1",
            "max_feed_w": _num(c.get("3039")),
            "limit_string": c.get("3036"),
            "reg3037": c.get("3037"),
            "slots": slots,
        }
    return snap


def _div10(v):
    n = _num(v)
    return None if n is None else n / 10.0


STATE_LOCK = threading.Lock()
STATE: dict = {
    "ok": False,
    "last_good": None,
    "snapshot": None,
    "history": deque(maxlen=2160),  # 10s * 2160 = 6 h
    "started": time.time(),
}


def _compact(snap: dict) -> dict:
    s = snap.get("summary") or {}
    return {
        "t": int(snap["ts"]),
        "batt": s.get("battery_out_w"),
        "pv": s.get("pv_w"),
        "grid": s.get("grid_out_w"),
        "meter": s.get("meter_w"),
        "grid_live": (snap.get("grid") or {}).get("total_w"),
        "soc": s.get("soc"),
    }


def poller() -> None:
    while True:
        t0 = time.time()
        cfg = get_config()
        try:
            snap = poll_once(cfg)
        except Exception as exc:  # noqa: BLE001
            snap = {"ts": time.time(), "errors": [f"{type(exc).__name__}: {exc}"]}
        with STATE_LOCK:
            STATE["snapshot"] = snap
            STATE["ok"] = bool(snap.get("summary"))
            if snap.get("summary"):
                STATE["last_good"] = snap["ts"]
                STATE["history"].append(_compact(snap))
        WAKE.wait(timeout=max(1.0, POLL_SECONDS - (time.time() - t0)))
        WAKE.clear()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):  # quiet
        pass

    def _send(self, code: int, body: bytes, ctype: str):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json_body(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length", "0") or 0)
        except ValueError:
            length = 0
        raw = self.rfile.read(min(length, 65536)) if length > 0 else b"{}"
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise ValueError("body must be valid JSON")
        if not isinstance(data, dict):
            raise ValueError("body must be a JSON object")
        return data

    def do_GET(self):  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path == "/api/snapshot":
            cfg = get_config()
            with STATE_LOCK:
                data = {
                    "ok": STATE["ok"],
                    "last_good": STATE["last_good"],
                    "started": STATE["started"],
                    "device_ip": cfg["storage_ip"],
                    "shelly_ip": cfg["shelly_ip"],
                    "shelly_enabled": cfg["shelly_enabled"],
                    "configured": os.path.exists(CONFIG_PATH),
                    "poll_seconds": POLL_SECONDS,
                    "snapshot": STATE["snapshot"],
                    "history": list(STATE["history"]),
                }
            self._send(200, json.dumps(data).encode("utf-8"), "application/json")
            return
        if path == "/api/settings":
            self._send(200, json.dumps({"settings": get_config(), "defaults": DEFAULT_CONFIG, "config_path": CONFIG_PATH, "configured": os.path.exists(CONFIG_PATH)}).encode("utf-8"), "application/json")
            return
        if path in ("/", "/index.html"):
            try:
                with open(os.path.join(BASE_DIR, "index.html"), "rb") as fh:
                    self._send(200, fh.read(), "text/html; charset=utf-8")
            except OSError:
                self._send(404, b"index.html missing", "text/plain")
            return
        self._send(404, b"not found", "text/plain")

    def do_POST(self):  # noqa: N802
        path = self.path.split("?", 1)[0]
        try:
            body = self._json_body()
        except ValueError as exc:
            self._send(400, json.dumps({"error": str(exc)}).encode("utf-8"), "application/json")
            return
        if path == "/api/settings":
            try:
                cfg = normalize_config(body)
            except ValueError as exc:
                self._send(400, json.dumps({"error": str(exc)}).encode("utf-8"), "application/json")
                return
            try:
                tmp = CONFIG_PATH + ".tmp"
                with open(tmp, "w", encoding="utf-8") as fh:
                    json.dump(cfg, fh, indent=2)
                    fh.write("\n")
                os.replace(tmp, CONFIG_PATH)
            except OSError as exc:
                self._send(500, json.dumps({"error": f"could not save config: {exc}"}).encode("utf-8"), "application/json")
                return
            with CONFIG_LOCK:
                CONFIG.clear()
                CONFIG.update(cfg)
            with STATE_LOCK:
                STATE["history"].clear()
                STATE["snapshot"] = None
                STATE["ok"] = False
            WAKE.set()
            self._send(200, json.dumps({"saved": True, "settings": cfg}).encode("utf-8"), "application/json")
            return
        if path == "/api/settings/test":
            try:
                cand = normalize_config({**DEFAULT_CONFIG, **body})
            except ValueError as exc:
                self._send(400, json.dumps({"error": str(exc)}).encode("utf-8"), "application/json")
                return
            result: dict = {"storage": None, "shelly": None}
            try:
                s = socket.create_connection((cand["storage_ip"], cand["storage_port"]), timeout=4.0)
                s.close()
                result["storage"] = {"ok": True, "detail": f"TCP {cand['storage_ip']}:{cand['storage_port']} reachable"}
            except Exception as exc:  # noqa: BLE001
                result["storage"] = {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}
            if cand["shelly_enabled"]:
                try:
                    info = _http_json(f"http://{cand['shelly_ip']}/rpc/Shelly.GetDeviceInfo", timeout=4.0)
                    result["shelly"] = {"ok": True, "detail": f"{info.get('model', 'Shelly')} fw {info.get('ver', '?')} ({info.get('id', '')})"}
                except Exception as exc:  # noqa: BLE001
                    result["shelly"] = {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}
            else:
                result["shelly"] = {"ok": True, "detail": "disabled (grid falls back to EMS meter)"}
            self._send(200, json.dumps(result).encode("utf-8"), "application/json")
            return
        self._send(404, b"not found", "text/plain")


def main() -> None:
    threading.Thread(target=poller, daemon=True).start()
    srv = ThreadingHTTPServer((HOST, HTTP_PORT), Handler)
    cfg = get_config()
    print(f"aec dashboard on http://{HOST}:{HTTP_PORT} -> storage {cfg['storage_ip']}:{cfg['storage_port']} shelly {cfg['shelly_ip']} ({'on' if cfg['shelly_enabled'] else 'off'})", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
