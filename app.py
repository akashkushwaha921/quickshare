"""QuickShare — instant sharing of text, files and locations.

A single-file Flask application that demonstrates every sharing mechanism:

* Text shares      — paste text, get a short link (/s/<code>)
* File shares      — upload a file (up to 16 MB), get a download link
* Location shares  — share coordinates (optionally with a file attachment)
                     and view them on an embedded map
* Auto-location    — coordinates fill automatically when permission is granted,
                     with an IP-based approximation when the browser blocks GPS
                     (e.g. insecure http:// LAN origins, denied permission)
* Nearby people    — public location shares are discoverable by distance (/nearby)
* QR codes         — every link gets a scannable QR code (/qr/<code>.png)
* Groups           — bundle shares under a group code (/g/<code>)
* Expiring links   — 1 hour / 1 day / 1 week (no "never" — every share expires)
* View counters    — every visit to a share page is counted
* Network URLs     — links & QR codes use the host you browsed from, so a QR
                     scanned from another device on your Wi-Fi actually opens
* JSON API         — everything the UI does is also available via /api/*

Run:
    pip install -r requirements.txt
    python app.py            # prints the LAN URLs — open one on your phone
"""

from __future__ import annotations

import io
import ipaddress
import json
import os
import secrets
import socket
import sqlite3
import string
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from math import atan2, cos, radians, sin, sqrt

import qrcode
from flask import (
    Flask,
    abort,
    g,
    jsonify,
    render_template,
    request,
    send_file,
    send_from_directory,
)
from werkzeug.utils import secure_filename

# ---------------------------------------------------------------------------
# Configuration — every path/URL can be overridden with environment variables
# ---------------------------------------------------------------------------
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("QUICKSHARE_DB", os.path.join(BASE_DIR, "quickshare.db"))
UPLOAD_DIR = os.environ.get("QUICKSHARE_UPLOADS", os.path.join(BASE_DIR, "uploads"))
# Fixed public base URL for links & QR codes (e.g. "https://qs.example.com").
# UNSET (the default) = derive it from each request's host, so links/QR codes
# carry whatever host you browsed with — localhost, a LAN IP or a domain —
# and a QR scanned from another device on the same network actually opens.
BASE_URL = os.environ.get("QUICKSHARE_BASE_URL") or None
HOST = os.environ.get("QUICKSHARE_HOST", "0.0.0.0")  # listen on all interfaces
PORT = int(os.environ.get("PORT", 5000))
MAX_FILE_SIZE = 16 * 1024 * 1024  # 16 MB

ALPHABET = string.ascii_uppercase + string.digits  # uppercase only: easy to read aloud
CODE_LENGTH = 6

# expiry option -> lifetime in hours.
# There is deliberately no "never": every share must expire (max 1 week).
EXPIRY_CHOICES: dict[str, int] = {"1h": 1, "1d": 24, "1w": 168}
DEFAULT_EXPIRY = "1d"

# location shares can be discovered by nearby people ("public") or stay
# link-only ("private"). Private is the safe default.
VISIBILITY_CHOICES = ("public", "private")
DEFAULT_VISIBILITY = "private"

# Nearby discovery: search radius bounds, in kilometres.
NEARBY_DEFAULT_RADIUS_KM = 5.0
NEARBY_MAX_RADIUS_KM = 50.0

# Automatic IP-based location fallback (GET /api/whereami) for clients whose
# browser blocks GPS — insecure http:// origins (a plain LAN IP is exactly
# that), denied permission, or no fix. Queries public no-key geolocation
# APIs (ipapi.co, geojs.io). Set QUICKSHARE_GEOLOOKUP=off to disable.
GEO_ENABLED = os.environ.get("QUICKSHARE_GEOLOOKUP", "on").strip().lower() not in (
    "0", "off", "false", "no",
)
_IP_GEO_CACHE: dict[str, tuple[float, dict]] = {}  # ip -> (expires_monotonic, data)
_IP_GEO_TTL = 1800.0  # seconds — cache provider lookups for half an hour

KIND_TITLES = {"text": "Text share", "file": "File share", "location": "Location share"}

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = MAX_FILE_SIZE


# ---------------------------------------------------------------------------
# Database helpers (SQLite, no ORM needed for a project this size)
# ---------------------------------------------------------------------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS groups (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    code       TEXT UNIQUE NOT NULL,
    name       TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS shares (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    code       TEXT UNIQUE NOT NULL,
    kind       TEXT NOT NULL CHECK (kind IN ('text', 'file', 'location')),
    title      TEXT,
    content    TEXT,
    file_name  TEXT,
    file_path  TEXT,
    file_size  INTEGER,
    mime       TEXT,
    lat        REAL,
    lng        REAL,
    place      TEXT,
    person     TEXT,
    visibility TEXT NOT NULL DEFAULT 'private' CHECK (visibility IN ('public', 'private')),
    group_code TEXT REFERENCES groups(code) ON DELETE CASCADE,
    views      INTEGER NOT NULL DEFAULT 0,
    expires_at TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_shares_group ON shares(group_code);
"""


def init_db() -> None:
    """Create the tables and the uploads directory if they don't exist yet."""
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    db = sqlite3.connect(DB_PATH, timeout=10)
    db.executescript(SCHEMA)
    _migrate(db)
    db.commit()
    db.close()


def _migrate(db: sqlite3.Connection) -> None:
    """Idempotent column upgrades for databases created before a feature shipped."""
    cols = {row[1] for row in db.execute("PRAGMA table_info(shares)")}
    if "person" not in cols:
        db.execute("ALTER TABLE shares ADD COLUMN person TEXT")
    if "visibility" not in cols:
        db.execute("ALTER TABLE shares ADD COLUMN visibility TEXT NOT NULL DEFAULT 'private'")
    db.commit()


def get_db() -> sqlite3.Connection:
    """One connection per request, stored on the Flask application context."""
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH, timeout=10)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


@app.teardown_appcontext
def close_db(_exc) -> None:
    db = g.pop("db", None)
    if db is not None:
        db.close()


# ---------------------------------------------------------------------------
# Small utilities
# ---------------------------------------------------------------------------
def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _expiry_to_timestamp(choice: str | None) -> str:
    """Turn '1h' / '1d' / '1w' into an absolute UTC timestamp.

    There is no "never" any more — every share expires. Unknown values are
    rejected loudly instead of silently becoming a permanent share.
    """
    key = (choice or DEFAULT_EXPIRY).strip().lower()
    hours = EXPIRY_CHOICES.get(key)
    if hours is None:
        raise ValueError(f"expiry must be one of: {', '.join(EXPIRY_CHOICES)}")
    return (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat(timespec="seconds")


def _new_code(table: str) -> str:
    """Random collision-checked short code (A-Z0-9), e.g. 'K3X9QP'."""
    db = get_db()
    for _ in range(50):
        code = "".join(secrets.choice(ALPHABET) for _ in range(CODE_LENGTH))
        if db.execute(f"SELECT 1 FROM {table} WHERE code = ?", (code,)).fetchone() is None:
            return code
    raise RuntimeError("could not generate a unique code")


def _parse_coord(value, lo: float, hi: float) -> float | None:
    """Parse and validate latitude (-90..90) or longitude (-180..180)."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if not (lo <= v <= hi):
        return None
    return round(v, 6)


def _haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Great-circle distance between two points on Earth, in kilometres."""
    phi1, phi2 = radians(lat1), radians(lat2)
    d_phi, d_lam = radians(lat2 - lat1), radians(lng2 - lng1)
    a = sin(d_phi / 2) ** 2 + cos(phi1) * cos(phi2) * sin(d_lam / 2) ** 2
    return 6371.0 * 2 * atan2(sqrt(a), sqrt(1 - a))


# ---------------------------------------------------------------------------
# IP geolocation — the automatic fallback when browser GPS is unavailable
# ---------------------------------------------------------------------------
_IP_GEO_PROVIDERS = (
    # (url template with {ip}, url for "this server's own IP", provider name)
    ("https://ipapi.co/{ip}/json/", "https://ipapi.co/json/", "ipapi.co"),
    ("https://get.geojs.io/v1/ip/geo/{ip}.json", "https://get.geojs.io/v1/ip/geo.json", "geojs.io"),
)


def _is_private_ip(ip: str) -> bool:
    """True for LAN/loopback/link-local addresses (or anything unparseable)."""
    try:
        return ipaddress.ip_address(ip).is_private
    except ValueError:
        return True


def _fetch_json(url: str, timeout: float = 4.0) -> dict:
    req = urllib.request.Request(
        url, headers={"User-Agent": "QuickShare (+github.com/akashkushwaha921/quickshare)"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def _parse_ip_geo(d: dict) -> dict | None:
    """Normalise a provider response; None if it doesn't carry coordinates."""
    try:
        lat, lng = float(d["latitude"]), float(d["longitude"])
    except (KeyError, TypeError, ValueError):
        return None
    try:
        acc = float(d.get("accuracy_radius") or d.get("accuracy") or 25)
    except (TypeError, ValueError):
        acc = 25.0
    return {
        "lat": lat,
        "lng": lng,
        "accuracy_km": min(max(acc, 1.0), 2000.0),
        "city": d.get("city") or None,
        "country": d.get("country_name") or d.get("country") or None,
    }


def _ip_geolocate(ip: str | None) -> dict | None:
    """City-level location for an IP (or for this server's own public IP when
    ip is None) via public no-key geolocation APIs. Cached 30 minutes.

    Used by /api/whereami as the fallback when the browser's geolocation is
    unavailable. Private/LAN client IPs can't be geolocated — but a client on
    the same Wi-Fi as the server sits behind the same router, so this server's
    own public IP is the right approximation.
    """
    key = ip or "self"
    now = time.monotonic()
    hit = _IP_GEO_CACHE.get(key)
    if hit and hit[0] > now:
        return hit[1]
    for ip_url, self_url, _name in _IP_GEO_PROVIDERS:
        url = ip_url.format(ip=ip) if ip else self_url
        try:
            data = _parse_ip_geo(_fetch_json(url))
        except (OSError, ValueError):  # provider down/blocked/changed shape
            data = None
        if data:
            _IP_GEO_CACHE[key] = (now + _IP_GEO_TTL, data)
            return data
    return None


def _share_dict(row: sqlite3.Row) -> dict:
    d = dict(row)
    d.pop("file_path", None)  # never expose server-side paths through the API
    base = _request_base_url()
    d["url"] = f"{base}/s/{row['code']}"
    d["qr_url"] = f"{base}/qr/{row['code']}.png"
    exp = row["expires_at"]
    d["expiry_human"] = "never expires" if not exp else f"expires {exp[:16].replace('T', ' ')} UTC"
    return d


def _group_dict(row: sqlite3.Row) -> dict:
    d = dict(row)
    base = _request_base_url()
    d["url"] = f"{base}/g/{row['code']}"
    d["qr_url"] = f"{base}/qr/{row['code']}.png"
    return d


def _request_base_url() -> str:
    """Base URL for links & QR codes.

    A fixed QUICKSHARE_BASE_URL wins (for known deployments). Otherwise the
    URL is built from the host the client actually used, so a QR code
    generated while browsing http://192.168.1.5:5000 embeds that LAN address
    and opens correctly when scanned from another device on the same
    network. X-Forwarded-Proto/Host are honoured for reverse proxies.
    """
    if BASE_URL:
        return BASE_URL
    scheme = (request.headers.get("X-Forwarded-Proto") or request.scheme).split(",")[0].strip()
    host = (request.headers.get("X-Forwarded-Host") or request.host).split(",")[0].strip()
    return f"{scheme}://{host}"


def _lan_ips() -> list[str]:
    """Best-effort LAN IPv4 addresses of this machine, for the startup banner."""
    ips: set[str] = set()
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))  # UDP connect — no packet is sent
            ip = s.getsockname()[0]
            if not ip.startswith(("127.", "169.254.")):
                ips.add(ip)
        finally:
            s.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if not ip.startswith(("127.", "169.254.")):
                ips.add(ip)
    except (socket.gaierror, OSError):
        pass
    return sorted(ips)


_LAN_IP_CACHE: list[str] | None = None


def _lan_ips_cached() -> list[str]:
    global _LAN_IP_CACHE
    if _LAN_IP_CACHE is None:
        _LAN_IP_CACHE = _lan_ips()
    return _LAN_IP_CACHE


def _qr_png(data: str) -> bytes:
    """Render a URL to a PNG QR code in memory."""
    qr = qrcode.QRCode(box_size=10, border=2)
    qr.add_data(data)
    qr.make(fit=True)
    img = qr.make_image(fill_color="#0b0d12", back_color="white")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def purge_expired() -> int:
    """Delete expired shares (and their uploaded files). Runs on every request."""
    db = get_db()
    now = _now()
    stale = db.execute(
        "SELECT file_path FROM shares WHERE expires_at IS NOT NULL AND expires_at <= ?",
        (now,),
    ).fetchall()
    for r in stale:
        if r["file_path"]:
            try:
                os.remove(r["file_path"])
            except OSError:
                pass
    cur = db.execute(
        "DELETE FROM shares WHERE expires_at IS NOT NULL AND expires_at <= ?", (now,)
    )
    db.commit()
    return cur.rowcount


@app.before_request
def _housekeeping():
    purge_expired()


# ---------------------------------------------------------------------------
# JSON API — everything the UI does is scriptable
# ---------------------------------------------------------------------------
@app.post("/api/shares")
def api_create_share():
    """Create a share.

    Accepts JSON ({"kind": "text"|"location", ...}) or multipart form data.
    In multipart requests a "file" field uploads the bytes and "kind" picks
    the share type: "file" (the historical default), "location" (valid
    lat/lng required — the file becomes an attachment shown next to the map),
    or "text". A location share without a file works through either format.
    """
    db = get_db()

    if request.content_type and request.content_type.startswith("multipart/"):
        payload, uploaded = request.form, request.files.get("file")
        # no kind given? multipart has always meant a plain file share
        kind = (payload.get("kind") or "").strip().lower() or "file"
    else:
        payload = request.get_json(silent=True) or {}
        kind = (payload.get("kind") or "").strip().lower()
        uploaded = None

    group_code = (payload.get("group_code") or "").strip().upper() or None
    if group_code and not db.execute(
        "SELECT 1 FROM groups WHERE code = ?", (group_code,)
    ).fetchone():
        return jsonify(error=f"group '{group_code}' does not exist — create it first"), 400

    title = (payload.get("title") or "").strip()[:120] or None
    try:
        expires_at = _expiry_to_timestamp(payload.get("expiry"))
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    now = _now()

    if kind == "text":
        content = (payload.get("content") or "").strip()
        if not content:
            return jsonify(error="'content' must not be empty for text shares"), 400
        db.execute(
            "INSERT INTO shares (code, kind, title, content, group_code, expires_at, created_at)"
            " VALUES (?, 'text', ?, ?, ?, ?, ?)",
            (_new_code("shares"), title, content, group_code, expires_at, now),
        )
    elif kind == "location":
        lat = _parse_coord(payload.get("lat"), -90.0, 90.0)
        lng = _parse_coord(payload.get("lng"), -180.0, 180.0)
        if lat is None or lng is None:
            return jsonify(error="valid 'lat' (-90..90) and 'lng' (-180..180) are required"), 400
        place = (payload.get("place") or "").strip()[:120] or None
        person = (payload.get("person") or "").strip()[:60] or None
        visibility = (payload.get("visibility") or DEFAULT_VISIBILITY).strip().lower()
        if visibility not in VISIBILITY_CHOICES:
            return jsonify(error="'visibility' must be one of: public, private"), 400
        code = _new_code("shares")
        # optional attachment: a photo or document pinned to this location,
        # downloadable from the share page next to the map
        file_name = file_path = file_size = mime = None
        if uploaded is not None and uploaded.filename:
            file_name = secure_filename(uploaded.filename) or "upload.bin"
            os.makedirs(UPLOAD_DIR, exist_ok=True)
            file_path = os.path.join(UPLOAD_DIR, f"{code}_{file_name}")
            uploaded.save(file_path)
            file_size = os.path.getsize(file_path)
            mime = uploaded.mimetype or "application/octet-stream"
        db.execute(
            "INSERT INTO shares (code, kind, title, lat, lng, place, person, visibility,"
            " file_name, file_path, file_size, mime, group_code, expires_at, created_at)"
            " VALUES (?, 'location', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (code, title, lat, lng, place, person, visibility,
             file_name, file_path, file_size, mime, group_code, expires_at, now),
        )
    elif kind == "file":
        if uploaded is None or not uploaded.filename:
            return jsonify(error="multipart requests must include a 'file' field"), 400
        original = secure_filename(uploaded.filename) or "upload.bin"
        code = _new_code("shares")
        os.makedirs(UPLOAD_DIR, exist_ok=True)
        path = os.path.join(UPLOAD_DIR, f"{code}_{original}")
        uploaded.save(path)
        db.execute(
            "INSERT INTO shares (code, kind, title, file_name, file_path, file_size, mime,"
            " group_code, expires_at, created_at)"
            " VALUES (?, 'file', ?, ?, ?, ?, ?, ?, ?, ?)",
            (code, title, original, path, os.path.getsize(path),
             uploaded.mimetype or "application/octet-stream", group_code, expires_at, now),
        )
    else:
        return jsonify(error="'kind' must be one of: text, file, location"), 400

    db.commit()
    code = db.execute("SELECT code FROM shares ORDER BY id DESC LIMIT 1").fetchone()["code"]
    row = db.execute("SELECT * FROM shares WHERE code = ?", (code,)).fetchone()
    return jsonify(_share_dict(row)), 201


@app.get("/api/shares")
def api_list_shares():
    """List the most recent, still-valid shares (newest first)."""
    db = get_db()
    sql, args = "SELECT * FROM shares", []
    if request.args.get("group"):
        sql += " WHERE group_code = ?"
        args.append(request.args["group"].strip().upper())
    sql += " ORDER BY id DESC LIMIT 50"
    return jsonify([_share_dict(r) for r in db.execute(sql, args).fetchall()])


@app.get("/api/shares/<code>")
def api_share_detail(code):
    row = get_db().execute("SELECT * FROM shares WHERE code = ?", (code,)).fetchone()
    if row is None:
        return jsonify(error="share not found (or expired)"), 404
    return jsonify(_share_dict(row))


@app.delete("/api/shares/<code>")
def api_delete_share(code):
    """Delete a share by code — also removes the uploaded file from disk."""
    db = get_db()
    row = db.execute("SELECT * FROM shares WHERE code = ?", (code,)).fetchone()
    if row is None:
        return jsonify(error="share not found"), 404
    if row["file_path"]:
        try:
            os.remove(row["file_path"])
        except OSError:
            pass
    db.execute("DELETE FROM shares WHERE code = ?", (code,))
    db.commit()
    return jsonify(deleted=code)


@app.get("/api/nearby")
def api_nearby():
    """People sharing their location publicly, sorted by distance from you.

    Query params: lat, lng (required, validated) and radius_km (1..50,
    default 5). Only location shares with visibility='public' are listed —
    private ones stay reachable through their link alone.
    """
    lat = _parse_coord(request.args.get("lat"), -90.0, 90.0)
    lng = _parse_coord(request.args.get("lng"), -180.0, 180.0)
    if lat is None or lng is None:
        return jsonify(error="valid 'lat' (-90..90) and 'lng' (-180..180) query params are required"), 400
    try:
        radius_km = float(request.args.get("radius_km", NEARBY_DEFAULT_RADIUS_KM))
    except (TypeError, ValueError):
        radius_km = -1.0
    if not (1 <= radius_km <= NEARBY_MAX_RADIUS_KM):
        return jsonify(error=f"'radius_km' must be between 1 and {NEARBY_MAX_RADIUS_KM:.0f}"), 400

    db = get_db()
    rows = db.execute(
        "SELECT * FROM shares WHERE kind = 'location' AND visibility = 'public'"
        " AND (expires_at IS NULL OR expires_at > ?) ORDER BY id DESC LIMIT 200",
        (_now(),),
    ).fetchall()

    out = []
    for r in rows:
        d = _haversine_km(lat, lng, r["lat"], r["lng"])
        if d > radius_km:
            continue
        item = _share_dict(r)
        item["distance_km"] = round(d, 2)
        out.append(item)
    out.sort(key=lambda item: item["distance_km"])
    return jsonify(out)


@app.get("/api/whereami")
def api_whereami():
    """Approximate (IP-based) location of the client, as a fallback for when
    the browser's geolocation is unavailable — insecure http:// origins
    (a plain LAN IP is exactly that), denied permission, or no GPS fix.

    Browsers only expose navigator.geolocation on secure origins, so phones
    opening http://192.168.1.5:5000 get no GPS at all; this endpoint gives
    them a city-level position instead. LAN clients are geolocated via this
    server's own public IP (same router, same city).
    """
    if not GEO_ENABLED:
        return jsonify(error="IP geolocation is disabled (QUICKSHARE_GEOLOOKUP=off)"), 503
    forwarded = (request.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
    ip = forwarded or request.remote_addr
    if _is_private_ip(ip):
        ip = None
    data = _ip_geolocate(ip)
    if not data:
        return jsonify(error="could not determine an approximate location from the IP"), 503
    return jsonify(source="ip", **data)


@app.post("/api/groups")
def api_create_group():
    payload = request.get_json(silent=True) or {}
    name = (payload.get("name") or "").strip()[:80]
    if not name:
        return jsonify(error="'name' is required"), 400
    db = get_db()
    code = _new_code("groups")
    db.execute("INSERT INTO groups (code, name, created_at) VALUES (?, ?, ?)", (code, name, _now()))
    db.commit()
    row = db.execute("SELECT * FROM groups WHERE code = ?", (code,)).fetchone()
    return jsonify(_group_dict(row)), 201


@app.get("/api/groups")
def api_list_groups():
    db = get_db()
    rows = db.execute(
        "SELECT g.*, (SELECT COUNT(*) FROM shares s WHERE s.group_code = g.code) AS share_count"
        " FROM groups g ORDER BY g.id DESC LIMIT 50"
    ).fetchall()
    return jsonify([_group_dict(r) for r in rows])


@app.get("/api/groups/<code>")
def api_group_detail(code):
    db = get_db()
    grp = db.execute("SELECT * FROM groups WHERE code = ?", (code,)).fetchone()
    if grp is None:
        return jsonify(error="group not found"), 404
    shares = db.execute(
        "SELECT * FROM shares WHERE group_code = ? ORDER BY id DESC", (code,)
    ).fetchall()
    out = _group_dict(grp)
    out["shares"] = [_share_dict(s) for s in shares]
    out["share_count"] = len(shares)
    return jsonify(out)


@app.get("/health")
def health():
    urls = [f"http://127.0.0.1:{PORT}", *(f"http://{ip}:{PORT}" for ip in _lan_ips_cached())]
    return jsonify(status="ok", time=_now(), urls=urls)


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------
@app.get("/")
def index():
    return render_template("index.html")


@app.get("/nearby")
def nearby_page():
    """Search for people who share their location publicly around a point."""
    return render_template("nearby.html")


@app.get("/s/<code>")
def view_share(code):
    db = get_db()
    row = db.execute("SELECT * FROM shares WHERE code = ?", (code,)).fetchone()
    if row is None:
        abort(404)

    db.execute("UPDATE shares SET views = views + 1 WHERE code = ?", (code,))
    db.commit()
    row = db.execute("SELECT * FROM shares WHERE code = ?", (code,)).fetchone()
    share = dict(row)

    ctx = {
        "share": share,
        "share_url": f"{_request_base_url()}/s/{code}",
        "default_title": KIND_TITLES[share["kind"]],
    }
    if share["kind"] == "location":
        lat, lng = share["lat"], share["lng"]
        d = 0.01  # bounding box half-size in degrees
        ctx["osm_embed"] = (
            "https://www.openstreetmap.org/export/embed.html"
            f"?bbox={lng - d:.5f}%2C{lat - d:.5f}%2C{lng + d:.5f}%2C{lat + d:.5f}"
            f"&layer=mapnik&marker={lat:.5f}%2C{lng:.5f}"
        )
        ctx["gmaps"] = f"https://www.google.com/maps?q={lat:.5f},{lng:.5f}"
        ctx["osm_link"] = (
            f"https://www.openstreetmap.org/?mlat={lat:.5f}&mlon={lng:.5f}#map=16/{lat:.5f}/{lng:.5f}"
        )
    return render_template("share.html", **ctx)


@app.get("/s/<code>/download")
def download_share(code):
    """Download a file share — or the attachment of a location share."""
    row = get_db().execute("SELECT * FROM shares WHERE code = ?", (code,)).fetchone()
    if row is None or not row["file_path"]:
        abort(404)
    directory, stored = os.path.split(row["file_path"])
    return send_from_directory(
        directory, stored,
        download_name=row["file_name"],
        mimetype=row["mime"] or "application/octet-stream",
        as_attachment=True,
    )


@app.get("/g/<code>")
def view_group(code):
    db = get_db()
    grp = db.execute("SELECT * FROM groups WHERE code = ?", (code,)).fetchone()
    if grp is None:
        abort(404)
    shares = db.execute(
        "SELECT * FROM shares WHERE group_code = ? ORDER BY id DESC", (code,)
    ).fetchall()
    return render_template(
        "group.html",
        group=dict(grp),
        shares=[dict(s) for s in shares],
        group_url=f"{_request_base_url()}/g/{code}",
    )


@app.get("/qr/<code>.png")
def qr(code):
    """QR code for a share or a group URL, generated on the fly.

    The QR embeds the host the client is browsing from (unless
    QUICKSHARE_BASE_URL pins a fixed one), so scanning it from another
    device on the same network opens the share there.
    """
    db = get_db()
    base = _request_base_url()
    if db.execute("SELECT 1 FROM shares WHERE code = ?", (code,)).fetchone():
        target = f"{base}/s/{code}"
    elif db.execute("SELECT 1 FROM groups WHERE code = ?", (code,)).fetchone():
        target = f"{base}/g/{code}"
    else:
        abort(404)
    resp = send_file(io.BytesIO(_qr_png(target)), mimetype="image/png")
    resp.headers["Cache-Control"] = "public, max-age=3600"
    return resp


@app.errorhandler(404)
def not_found(_e):
    if request.path.startswith("/api/"):
        return jsonify(error="not found"), 404
    return render_template("404.html"), 404


init_db()

if __name__ == "__main__":
    print(f"⚡ QuickShare v1.1 — listening on port {PORT} ({HOST})")
    print(f"   this machine  → http://127.0.0.1:{PORT}")
    lan_ips = _lan_ips()
    for ip in lan_ips:
        print(f"   same Wi-Fi/LAN → http://{ip}:{PORT}   ← open this on your phone")
    if not lan_ips:
        print("   (no LAN address detected — set QUICKSHARE_BASE_URL to your public URL)")
    if HOST != "127.0.0.1":
        print("   links & QR codes follow the host you browse from, so they work across devices")
    app.run(
        host=HOST,
        port=PORT,
        debug=False,
        threaded=True,
    )
