#!/usr/bin/env python3
"""
SoilSense server  (v2 - backend + dashboard + OpenPlantbook)

What it does
  - POST /api/report            : the ESP32 units report here (same contract as before)
  - Registers new devices automatically, stores every reading in SQLite (soilsense.db)
  - Looks plants up on OpenPlantbook (ideal soil-moisture range) and caches them locally
  - Serves the dashboard (static/index.html) at http://<laptop-ip>:5000
  - JSON API used by the dashboard: devices, plants, commands, history, settings

Run (from this folder):
  python3 -m venv .venv
  source .venv/bin/activate        # fish shell: source .venv/bin/activate.fish
  pip install -r requirements.txt
  python app.py

OpenPlantbook credentials: paste them in the dashboard (gear icon). They are saved in config.json
next to this file (never sent to the ESP32 or the browser). Alternatively set the environment
variables OPENPLANTBOOK_CLIENT_ID and OPENPLANTBOOK_CLIENT_SECRET.
"""

import json
import os
import socket
import sqlite3
import threading
import time
from urllib.parse import quote

import requests
from flask import Flask, g, jsonify, request, send_from_directory

# ------------------------- settings -------------------------
HOST, PORT = "0.0.0.0", 5000          # 0.0.0.0 = reachable from other devices on your Wi-Fi
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "soilsense.db")
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
ONLINE_WINDOW_S = 20                  # no report for this long = device counts as offline
KEEP_DAYS = 7                         # readings older than this are deleted
WATER_NOW_VALID_S = 30                # a "water now" request expires if the device doesn't pick it up
PLANT_CACHE_DAYS = 7                  # re-fetch a cached plant from OpenPlantbook after this long
OPB_BASE = "https://open.plantbook.io/api/v1"

app = Flask(__name__, static_folder=os.path.join(BASE_DIR, "static"))
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 0     # always serve the latest dashboard file

SCHEMA = """
CREATE TABLE IF NOT EXISTS devices (
    id               TEXT PRIMARY KEY,   -- the ESP32's ID, e.g. A1B2C3
    name             TEXT NOT NULL,      -- friendly name, editable
    plant            TEXT,               -- plant name shown on the device
    target           INTEGER,            -- target moisture % sent to the device
    assigned         INTEGER NOT NULL DEFAULT 0,
    paused           INTEGER NOT NULL DEFAULT 0,
    water_now_until  REAL,               -- time until which a pending "water now" is valid
    first_seen       REAL,
    last_seen        REAL,
    fw               TEXT,
    last_moisture    INTEGER,            -- NULL when the sensor is faulty
    last_raw         INTEGER,
    last_fault       INTEGER,
    last_pump        INTEGER,
    last_rssi        INTEGER,
    last_uptime      INTEGER,
    last_target      INTEGER,            -- the target the device says it is using
    plant_pid        TEXT,               -- OpenPlantbook id of the plant (NULL for custom plants)
    plant_min        INTEGER,            -- plant's ideal moisture range from OpenPlantbook
    plant_max        INTEGER
);
CREATE TABLE IF NOT EXISTS readings (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id  TEXT NOT NULL,
    ts         REAL NOT NULL,
    moisture   INTEGER,
    raw        INTEGER,
    pump       INTEGER,
    fault      INTEGER
);
CREATE INDEX IF NOT EXISTS idx_readings_device_ts ON readings (device_id, ts);
CREATE TABLE IF NOT EXISTS plants (          -- local cache of OpenPlantbook lookups
    pid         TEXT PRIMARY KEY,
    display_pid TEXT,                         -- scientific name
    alias       TEXT,                         -- common name
    min_moist   INTEGER,
    max_moist   INTEGER,
    image_url   TEXT,
    fetched_at  REAL
);
"""

# Columns added after stage 1. Existing databases get them added automatically at startup.
NEW_DEVICE_COLUMNS = {"plant_pid": "TEXT", "plant_min": "INTEGER", "plant_max": "INTEGER"}

DEVICE_SELECT = """SELECT d.*, p.image_url AS plant_image
                   FROM devices d LEFT JOIN plants p ON p.pid = d.plant_pid"""


# ------------------------- database helpers -------------------------
def get_db():
    """One database connection per request (Flask runs requests in threads)."""
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH, timeout=10)
        g.db.row_factory = sqlite3.Row
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db():
    db = sqlite3.connect(DB_PATH)
    db.execute("PRAGMA journal_mode=WAL")      # lets reads and writes overlap
    db.executescript(SCHEMA)
    existing = {r[1] for r in db.execute("PRAGMA table_info(devices)")}
    for col, decl in NEW_DEVICE_COLUMNS.items():
        if col not in existing:
            db.execute(f"ALTER TABLE devices ADD COLUMN {col} {decl}")
    db.commit()
    db.close()


_last_cleanup = 0.0


def maybe_cleanup(db):
    """Delete old readings, at most once an hour."""
    global _last_cleanup
    now = time.time()
    if now - _last_cleanup < 3600:
        return
    _last_cleanup = now
    db.execute("DELETE FROM readings WHERE ts < ?", (now - KEEP_DAYS * 86400,))


def as_int(value):
    """Return value as int, or None if it isn't a number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value)


def to_pct(value):
    """Any number-like value -> whole percent 0..100, or None."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if v != v:                                      # NaN
        return None
    return max(0, min(100, int(round(v))))


def device_to_dict(row, now):
    seen = row["last_seen"]
    return {
        "id": row["id"],
        "name": row["name"],
        "plant": row["plant"],
        "plant_pid": row["plant_pid"],
        "plant_min": row["plant_min"],
        "plant_max": row["plant_max"],
        "plant_image": row["plant_image"],
        "target": row["target"],
        "assigned": bool(row["assigned"]),
        "paused": bool(row["paused"]),
        "online": bool(seen and now - seen <= ONLINE_WINDOW_S),
        "seconds_since_seen": None if not seen else int(now - seen),
        "moisture": row["last_moisture"],
        "raw": row["last_raw"],
        "fault": bool(row["last_fault"]),
        "pump": bool(row["last_pump"]),
        "rssi": row["last_rssi"],
        "uptime": row["last_uptime"],
        "fw": row["fw"],
        "device_target": row["last_target"],
    }


# ------------------------- the ESP32 endpoint -------------------------
@app.post("/api/report")
def api_report():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="expected a JSON object"), 400

    dev_id = str(data.get("id", "")).strip()
    if not dev_id.isalnum() or len(dev_id) > 16:
        return jsonify(error="bad device id"), 400

    moisture = as_int(data.get("moisture"))          # None when the sensor is faulty
    raw = as_int(data.get("raw"))
    fault = 1 if data.get("fault") else 0
    pump = 1 if data.get("pump") else 0
    now = time.time()

    db = get_db()
    # New device? Register it as "no plant yet". Known device? This line does nothing.
    db.execute(
        "INSERT OR IGNORE INTO devices (id, name, first_seen) VALUES (?, ?, ?)",
        (dev_id, f"Device {dev_id}", now),
    )
    db.execute(
        """UPDATE devices SET last_seen=?, fw=?, last_moisture=?, last_raw=?, last_fault=?,
                              last_pump=?, last_rssi=?, last_uptime=?, last_target=?
           WHERE id=?""",
        (now, str(data.get("fw", ""))[:16], moisture, raw, fault, pump,
         as_int(data.get("rssi")), as_int(data.get("uptime")), as_int(data.get("target")), dev_id),
    )
    db.execute(
        "INSERT INTO readings (device_id, ts, moisture, raw, pump, fault) VALUES (?, ?, ?, ?, ?, ?)",
        (dev_id, now, moisture, raw, pump, fault),
    )
    maybe_cleanup(db)

    row = db.execute(DEVICE_SELECT + " WHERE d.id=?", (dev_id,)).fetchone()
    send_water = bool(row["water_now_until"] and now <= row["water_now_until"])
    if row["water_now_until"]:                      # one-shot: sent once, or expired -> clear it
        db.execute("UPDATE devices SET water_now_until=NULL WHERE id=?", (dev_id,))
    db.commit()

    return jsonify(
        assigned=bool(row["assigned"]),
        plant=row["plant"] or "",
        target=row["target"] or 0,
        paused=bool(row["paused"]),
        water_now=send_water,
    )


# ------------------------- OpenPlantbook -------------------------
class PlantbookError(Exception):
    """kind: not_configured | auth | rate_limit | network | not_found | error"""

    def __init__(self, message, kind="error"):
        super().__init__(message)
        self.kind = kind


_token = {"value": None, "expires": 0.0}
_token_lock = threading.Lock()


def read_config():
    """Returns (client_id, client_secret, source). Environment variables win over config.json."""
    cid = os.environ.get("OPENPLANTBOOK_CLIENT_ID", "")
    sec = os.environ.get("OPENPLANTBOOK_CLIENT_SECRET", "")
    if cid and sec:
        return cid, sec, "env"
    try:
        with open(CONFIG_PATH) as f:
            cfg = json.load(f)
        return str(cfg.get("client_id", "")), str(cfg.get("client_secret", "")), "file"
    except (FileNotFoundError, ValueError, OSError):
        return "", "", "none"


def save_config(cid, secret):
    tmp = CONFIG_PATH + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)   # only you can read it
    with os.fdopen(fd, "w") as f:
        json.dump({"client_id": cid, "client_secret": secret}, f)
    os.replace(tmp, CONFIG_PATH)


def request_token(cid, secret):
    """Ask OpenPlantbook for an access token. Returns (token, seconds_valid)."""
    try:
        r = requests.post(
            f"{OPB_BASE}/token/",
            data={"grant_type": "client_credentials", "client_id": cid, "client_secret": secret},
            timeout=8,
        )
    except requests.RequestException as exc:
        raise PlantbookError("Can't reach OpenPlantbook (is the laptop online?)", "network") from exc
    if r.status_code in (400, 401, 403):
        raise PlantbookError("OpenPlantbook rejected the client ID / secret", "auth")
    if r.status_code == 429:
        raise PlantbookError("OpenPlantbook rate limit reached, try again in a bit", "rate_limit")
    if not r.ok:
        raise PlantbookError(f"OpenPlantbook token error (HTTP {r.status_code})")
    try:
        body = r.json()
        return body["access_token"], int(body.get("expires_in", 3600))
    except (ValueError, KeyError, TypeError) as exc:
        raise PlantbookError("Unexpected reply from OpenPlantbook") from exc


def get_token(force=False):
    cid, secret, _src = read_config()
    if not cid or not secret:
        raise PlantbookError("OpenPlantbook credentials are not set (gear icon, top right)", "not_configured")
    with _token_lock:
        if not force and _token["value"] and time.time() < _token["expires"] - 60:
            return _token["value"]
        token, valid_for = request_token(cid, secret)
        _token.update(value=token, expires=time.time() + valid_for)
        return token


def opb_get(path, params=None):
    r = None
    for attempt in (1, 2):
        token = get_token(force=(attempt == 2))
        try:
            r = requests.get(OPB_BASE + path, params=params,
                             headers={"Authorization": f"Bearer {token}"}, timeout=8)
        except requests.RequestException as exc:
            raise PlantbookError("Can't reach OpenPlantbook (is the laptop online?)", "network") from exc
        if r.status_code == 401 and attempt == 1:
            continue                                  # token expired: get a fresh one and retry once
        break
    if r.status_code == 429:
        raise PlantbookError("OpenPlantbook rate limit reached, try again in a bit", "rate_limit")
    if r.status_code == 404:
        raise PlantbookError("Plant not found on OpenPlantbook", "not_found")
    if r.status_code in (401, 403):
        raise PlantbookError("OpenPlantbook rejected the client ID / secret", "auth")
    if not r.ok:
        raise PlantbookError(f"OpenPlantbook error (HTTP {r.status_code})")
    try:
        return r.json()
    except ValueError as exc:
        raise PlantbookError("Unexpected reply from OpenPlantbook") from exc


def plant_to_dict(row, source, warning=None):
    lo, hi = row["min_moist"], row["max_moist"]
    return {
        "pid": row["pid"],
        "display_pid": row["display_pid"],
        "alias": row["alias"],
        "name": row["alias"] or row["display_pid"] or row["pid"],
        "min": lo,
        "max": hi,
        "image_url": row["image_url"],
        "suggested_target": (lo + hi + 1) // 2 if lo is not None and hi is not None else None,
        "source": source,                             # "openplantbook" or "cache"
        "warning": warning,
    }


@app.get("/api/plants/search")
def api_plant_search():
    q = request.args.get("q", "").strip()
    if len(q) < 3:
        return jsonify(results=[], source="none", warning=None)
    try:
        data = opb_get("/plant/search", {"alias": q, "limit": 10})
        raw = data.get("results", []) if isinstance(data, dict) else data
        results = [
            {"pid": p.get("pid"), "display_pid": p.get("display_pid"), "alias": p.get("alias")}
            for p in raw[:10] if isinstance(p, dict) and p.get("pid")
        ]
        return jsonify(results=results, source="openplantbook", warning=None)
    except PlantbookError as exc:
        # Offline / not configured / rate-limited: fall back to plants looked up before
        like = f"%{q}%"
        rows = get_db().execute(
            "SELECT * FROM plants WHERE display_pid LIKE ? OR alias LIKE ? LIMIT 10", (like, like)
        ).fetchall()
        results = [{"pid": r["pid"], "display_pid": r["display_pid"], "alias": r["alias"]} for r in rows]
        return jsonify(results=results, source="cache", warning=str(exc), kind=exc.kind)


@app.get("/api/plants/detail")
def api_plant_detail():
    pid = request.args.get("pid", "").strip()
    if not pid:
        return jsonify(error="pid is required"), 400
    db = get_db()
    row = db.execute("SELECT * FROM plants WHERE pid=?", (pid,)).fetchone()
    if row and time.time() - (row["fetched_at"] or 0) < PLANT_CACHE_DAYS * 86400:
        return jsonify(plant_to_dict(row, "cache"))
    try:
        d = opb_get(f"/plant/detail/{quote(pid, safe='')}/")
    except PlantbookError as exc:
        if row:                                       # stale cache is better than nothing
            return jsonify(plant_to_dict(row, "cache", warning=str(exc)))
        status = {"not_found": 404, "not_configured": 503}.get(exc.kind, 502)
        return jsonify(error=str(exc), kind=exc.kind), status
    if not isinstance(d, dict):
        return jsonify(error="Unexpected reply from OpenPlantbook"), 502
    db.execute(
        "INSERT OR REPLACE INTO plants (pid, display_pid, alias, min_moist, max_moist, image_url, fetched_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (d.get("pid") or pid, d.get("display_pid"), d.get("alias"),
         to_pct(d.get("min_soil_moist")), to_pct(d.get("max_soil_moist")),
         d.get("image_url"), time.time()),
    )
    db.commit()
    row = db.execute("SELECT * FROM plants WHERE pid=?", (d.get("pid") or pid,)).fetchone()
    return jsonify(plant_to_dict(row, "openplantbook"))


# ------------------------- settings (OpenPlantbook credentials) -------------------------
@app.get("/api/settings")
def api_settings():
    cid, sec, src = read_config()
    return jsonify(openplantbook={
        "configured": bool(cid and sec),
        "client_id_hint": (cid[:4] + "...") if len(cid) > 4 else "",
        "source": src,                                # the secret itself is never sent to the browser
    })


@app.post("/api/settings/openplantbook")
def api_settings_save():
    data = request.get_json(silent=True) or {}
    cid = str(data.get("client_id", "")).strip()
    sec = str(data.get("client_secret", "")).strip()
    if not cid or not sec:
        return jsonify(error="Enter both the client ID and the secret"), 400
    try:
        token, valid_for = request_token(cid, sec)    # prove they work before saving
    except PlantbookError as exc:
        return jsonify(error=str(exc), kind=exc.kind), 400
    save_config(cid, sec)
    with _token_lock:
        _token.update(value=token, expires=time.time() + valid_for)
    return jsonify(ok=True)


@app.delete("/api/settings/openplantbook")
def api_settings_delete():
    try:
        os.remove(CONFIG_PATH)
    except FileNotFoundError:
        pass
    with _token_lock:
        _token.update(value=None, expires=0.0)
    return jsonify(ok=True)


# ------------------------- API for the dashboard -------------------------
@app.get("/api/devices")
def api_devices():
    now = time.time()
    rows = get_db().execute(DEVICE_SELECT + " ORDER BY d.first_seen").fetchall()
    return jsonify([device_to_dict(r, now) for r in rows])


@app.get("/api/devices/<dev_id>")
def api_device(dev_id):
    row = get_db().execute(DEVICE_SELECT + " WHERE d.id=?", (dev_id,)).fetchone()
    if row is None:
        return jsonify(error="unknown device"), 404
    return jsonify(device_to_dict(row, time.time()))


@app.post("/api/devices/<dev_id>/assign")
def api_assign(dev_id):
    """Body: {"plant": "Tomato", "target": 60, "pid": "...", "min": 20, "max": 65}  (pid/min/max optional)"""
    data = request.get_json(silent=True) or {}
    plant = str(data.get("plant", "")).strip()[:40]
    target = as_int(data.get("target"))
    if not plant or target is None or not 1 <= target <= 100:
        return jsonify(error="need a plant name and a target between 1 and 100"), 400
    pid = str(data.get("pid") or "")[:120] or None
    lo, hi = to_pct(data.get("min")), to_pct(data.get("max"))
    if lo is not None and hi is not None and lo > hi:
        lo, hi = hi, lo
    db = get_db()
    cur = db.execute(
        "UPDATE devices SET plant=?, target=?, assigned=1, plant_pid=?, plant_min=?, plant_max=? WHERE id=?",
        (plant, target, pid, lo, hi, dev_id),
    )
    db.commit()
    if cur.rowcount == 0:
        return jsonify(error="unknown device"), 404
    return jsonify(ok=True)


@app.post("/api/devices/<dev_id>/unassign")
def api_unassign(dev_id):
    db = get_db()
    cur = db.execute(
        "UPDATE devices SET plant=NULL, target=NULL, assigned=0, plant_pid=NULL, plant_min=NULL, plant_max=NULL"
        " WHERE id=?", (dev_id,))
    db.commit()
    return (jsonify(ok=True), 200) if cur.rowcount else (jsonify(error="unknown device"), 404)


@app.post("/api/devices/<dev_id>/command")
def api_command(dev_id):
    """Body: {"action": "water" | "pause" | "resume"}"""
    action = (request.get_json(silent=True) or {}).get("action")
    db = get_db()
    if action == "water":
        cur = db.execute("UPDATE devices SET water_now_until=? WHERE id=?",
                         (time.time() + WATER_NOW_VALID_S, dev_id))
    elif action == "pause":
        cur = db.execute("UPDATE devices SET paused=1 WHERE id=?", (dev_id,))
    elif action == "resume":
        cur = db.execute("UPDATE devices SET paused=0 WHERE id=?", (dev_id,))
    else:
        return jsonify(error="action must be water, pause or resume"), 400
    db.commit()
    return (jsonify(ok=True), 200) if cur.rowcount else (jsonify(error="unknown device"), 404)


@app.post("/api/devices/<dev_id>/rename")
def api_rename(dev_id):
    name = str((request.get_json(silent=True) or {}).get("name", "")).strip()[:40]
    if not name:
        return jsonify(error="name can't be empty"), 400
    db = get_db()
    cur = db.execute("UPDATE devices SET name=? WHERE id=?", (name, dev_id))
    db.commit()
    return (jsonify(ok=True), 200) if cur.rowcount else (jsonify(error="unknown device"), 404)


@app.delete("/api/devices/<dev_id>")
def api_delete(dev_id):
    """Removes the device and its history. If the unit is still powered it re-appears as a new device."""
    db = get_db()
    db.execute("DELETE FROM readings WHERE device_id=?", (dev_id,))
    cur = db.execute("DELETE FROM devices WHERE id=?", (dev_id,))
    db.commit()
    return (jsonify(ok=True), 200) if cur.rowcount else (jsonify(error="unknown device"), 404)


RANGES = {"1h": 3600, "24h": 86400, "7d": 7 * 86400}


@app.get("/api/devices/<dev_id>/history")
def api_history(dev_id):
    secs = RANGES.get(request.args.get("range", "1h"))
    if secs is None:
        return jsonify(error="range must be 1h, 24h or 7d"), 400
    rows = get_db().execute(
        "SELECT ts, moisture, pump FROM readings WHERE device_id=? AND ts>=? ORDER BY ts",
        (dev_id, time.time() - secs),
    ).fetchall()
    step = max(1, len(rows) // 1000)                # keep it to ~1000 points so charts stay fast
    return jsonify([{"ts": r["ts"], "moisture": r["moisture"], "pump": bool(r["pump"])} for r in rows[::step]])


# ------------------------- dashboard -------------------------
@app.get("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


def lan_ip():
    """The laptop's address on your Wi-Fi (no traffic is sent; this just asks the OS which interface it would use)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return "localhost"
    finally:
        s.close()


if __name__ == "__main__":
    init_db()
    ip = lan_ip()
    print("=" * 60)
    print(f" SoilSense is running")
    print(f"   Dashboard (laptop or phone):  http://{ip}:{PORT}")
    print(f"   Server address for the ESP32: {ip}:{PORT}")
    print("=" * 60)
    app.run(host=HOST, port=PORT, threaded=True)
