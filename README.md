# ⚡ QuickShare

**Share text, files and locations in seconds — one short link, a QR code, an expiry and (optionally) a group.**
**See who's around you with public locations on the 🧭 [People nearby](#-people-nearby) page.**

A tiny, single-file Flask app that implements every sharing mechanism end-to-end: short codes, QR generation,
expiring links with automatic cleanup, share groups, view counters, embedded maps, nearby-people discovery
and a full JSON API.

![Python](https://img.shields.io/badge/python-3.9%2B-blue)
![Flask](https://img.shields.io/badge/flask-3.x-green)
![Tests](https://img.shields.io/badge/tests-41%20passed-brightgreen)
![License](https://img.shields.io/badge/license-MIT-yellow)

🔗 **Live demo: [quickshare-esz7.zai-ai.site](https://quickshare-esz7.zai-ai.site)** — full app, no setup.
Demo data (shares & uploads) is temporary and resets when the server restarts.

---

## ✨ Screenshots

| Home — create text, file or location shares | Share created — link + QR in one click |
|:---:|:---:|
| ![Home](screenshots/01-home.png) | ![Share created](screenshots/02-share-created.png) |

| Text share with view counter | Location share with embedded OpenStreetMap | Group page with QR + member shares |
|:---:|:---:|:---:|
| ![Text share](screenshots/03-text-share.png) | ![Location share](screenshots/04-location-share.png) | ![Group page](screenshots/05-group-page.png) |

---

## 🔧 Every mechanism, explained

| Mechanism | Where in the code | How it works |
|---|---|---|
| **Short codes** | `_new_code()` in `app.py` | 6-char `A–Z0–9` code from `secrets`, collision-checked against SQLite — easy to read aloud, safe to guess-proof |
| **Text shares** | `POST /api/shares` | Stored in SQLite, rendered fully escaped on `/s/<code>` (XSS-safe) |
| **File shares** | multipart `POST /api/shares` | 16 MB cap (`MAX_CONTENT_LENGTH`), `secure_filename`, stored as `<code>_<name>`, streamed back via `send_from_directory` |
| **Location shares** | `kind: "location"` | Latitude/longitude validated (−90…90 / −180…180), rendered on an **OpenStreetMap embed** (no API key needed) + Google Maps deep link |
| **Location + file** | multipart `kind=location` + `file` | A location share can carry a **file attachment** (photo of the meeting point, venue map, doc) — the share page shows the map **and** a download box, and Nearby entries get a 📎 |
| **Public / private locations** | `visibility` field | Every location share is `public` (listed on the Nearby page) or `private` (link-only, never listed). Private is the default |
| **People nearby** | `/nearby`, `/api/nearby` | All *public* location shares within 1–50 km of you, sorted by haversine distance — with an optional display name (`person`) |
| **Automatic location** | `static/app.js` + `/api/whereami` | Coordinates fill **automatically** when location permission is already granted; on the Nearby page the search then runs by itself. Where the browser blocks GPS — plain `http://` LAN origins, denied permission, no fix — an **IP-based approximation** (`/api/whereami`) is used instead |
| **Browser geolocation** | `static/app.js` | One-tap “Use my current location” fills lat/lng via `navigator.geolocation` (±metres accuracy, permission-aware error messages) |
| **Network-friendly URLs** | `_request_base_url()` in `app.py` | Links & QR codes are built from the host you browsed with (localhost, LAN IP, domain — `X-Forwarded-*` honoured) instead of a hardcoded `localhost`, so a QR scanned from another device on the same Wi-Fi opens correctly; the server listens on all interfaces and prints its LAN URLs at startup |
| **QR codes** | `GET /qr/<code>.png` | Generated on the fly with `qrcode` — works for both shares **and** groups |
| **Groups** | `/api/groups`, `/g/<code>` | Create a group → get a code → attach any share via `group_code` → group page lists everything |
| **Expiring links** | `expiry` field + `purge_expired()` | 1 hour / 1 day / 1 week — **no “never” option**: every share expires (max 1 week), and unknown expiry values are rejected. Expired shares **and their uploaded files** are deleted automatically on every request |
| **View counter** | `GET /s/<code>` | Incremented on every page visit, shown with share metadata |
| **JSON API** | `/api/*` | Everything the UI does is scriptable with `curl` |

## 🚀 Quick start

```bash
git clone https://github.com/akashkushwaha921/quickshare.git
cd quickshare
pip install -r requirements.txt
python app.py
# the banner prints every URL the app is reachable at —
# open one of the "same Wi-Fi/LAN" ones on your phone
```

## 📱 Scanning the QR from another device (same Wi-Fi)

A QR code that encodes `http://localhost:5000/...` only works on the machine running the
server — on a phone, `localhost` means *the phone*. QuickShare fixes this on both ends:

* the server **listens on all interfaces** (`0.0.0.0`; set `QUICKSHARE_HOST=127.0.0.1` to keep it local-only);
* links & QR codes embed **the host you browsed from**, not a hardcoded localhost.

So: run `python app.py`, open the printed LAN URL (e.g. `http://192.168.1.5:5000`) on your
laptop, create a share — the QR now encodes `http://192.168.1.5:5000/s/<code>` and scanning
it from any device on the same network opens the share there. `GET /health` returns the
same list of reachable URLs as JSON. Behind a reverse proxy or tunnel? `X-Forwarded-Proto`
/ `X-Forwarded-Host` are honoured, or pin a fixed URL with `QUICKSHARE_BASE_URL`.

## 📍 Location, permissions & the automatic fallback

Getting your location in a browser has rules, so QuickShare handles the whole ladder:

1. **Already granted?** Coordinates fill in **automatically** when the page loads — no click
   needed (via the Permissions API). On the Nearby page the search then runs by itself.
2. **Secure origin (HTTPS or localhost)?** The button gives precise GPS with clear error
   messages for denied / unavailable / timed-out requests.
3. **Plain `http://` LAN origin — the common phone-on-Wi-Fi case?** Browsers block GPS
   entirely there (this is why “Use my current location” seemingly does nothing on
   `http://192.168.1.5:5000`). QuickShare then falls back **automatically** to
   `GET /api/whereami`: the server resolves a city-level **IP-based location** (± tens of km)
   and clearly labels it as approximate. A LAN client shares the server's public IP — same
   router, same city — so the fallback is right for exactly this deployment.

Serve QuickShare over HTTPS (or browse via `localhost`) for metre-level GPS. The IP fallback
queries public no-key geolocation APIs (ipapi.co, geojs.io), caches results for 30 minutes,
never logs or stores your IP, and can be turned off entirely:

```bash
QUICKSHARE_GEOLOOKUP=off python app.py    # disables /api/whereami
```

## 🖥️ API reference

### Create a share — text
```bash
curl -s -X POST http://localhost:5000/api/shares \
     -H 'Content-Type: application/json' \
     -d '{"kind":"text","content":"hello from curl","title":"my note","expiry":"1d"}'
```

### Create a share — location
```bash
curl -s -X POST http://localhost:5000/api/shares \
     -H 'Content-Type: application/json' \
     -d '{"kind":"location","lat":12.9716,"lng":77.5946,"place":"Bangalore"}'
```

### Create a share — location, discoverable in Nearby
```bash
curl -s -X POST http://localhost:5000/api/shares \
     -H 'Content-Type: application/json' \
     -d '{"kind":"location","lat":12.9716,"lng":77.5946,"place":"Cubbon Park",
          "person":"Akash","visibility":"public","expiry":"1h"}'
```

`visibility` is `private` (default — link-only, never listed) or `public` (listed on the Nearby page until the share expires). `person` is an optional display name shown to people nearby.

### Create a share — location **with a file attachment**
```bash
curl -s -X POST http://localhost:5000/api/shares \
     -F kind=location -F lat=12.9716 -F lng=77.5946 -F place="Cubbon Park" \
     -F person="Akash" -F visibility=public -F expiry=1h \
     -F file=@meeting-point.jpg
```

The attachment (up to 16 MB, any type) appears next to the map on the share page with its own
download button — perfect for “meet me here, here's what the place looks like” shares. It is
deleted together with the share on expiry or deletion. (Multipart requests without a `kind`
still mean a plain file share, as before.)

### 🧭 People nearby
```bash
# everyone sharing a public location within 5 km of a point, nearest first
curl -s "http://localhost:5000/api/nearby?lat=12.9716&lng=77.5946&radius_km=5"
# → [{ "code": "…", "person": "Akash", "place": "Cubbon Park", "distance_km": 0.42, … }]
```

The `/nearby` page wraps the same call with geolocation + a radius picker. Private location shares are never listed — they open only through their own link. Entries carrying a file attachment show 📎 next to the place.

### Create a share — file
```bash
curl -s -X POST http://localhost:5000/api/shares -F file=@report.pdf -F expiry=1w
```

### Groups
```bash
curl -s -X POST http://localhost:5000/api/groups -H 'Content-Type: application/json' -d '{"name":"Weekend trip"}'
curl -s http://localhost:5000/api/groups/<code>        # group + all its shares
curl -s http://localhost:5000/api/shares?group=<code>  # shares filtered by group
```

### Other endpoints
| Method | Path | Purpose |
|---|---|---|
| `GET` | `/api/shares` | 50 most recent shares |
| `GET` | `/api/shares/<code>` | one share (JSON) |
| `DELETE` | `/api/shares/<code>` | delete share + its file |
| `GET` | `/api/nearby?lat&lng&radius_km` | public location shares near a point, sorted by distance |
| `GET` | `/api/whereami` | your approximate (IP-based) location — the automatic GPS fallback |
| `GET` | `/nearby` | People-nearby search page (HTML) |
| `GET` | `/s/<code>` | share page (HTML) |
| `GET` | `/s/<code>/download` | file download (file shares **and** location attachments) |
| `GET` | `/g/<code>` | group page (HTML) |
| `GET` | `/qr/<code>.png` | QR code PNG (share or group) |
| `GET` | `/health` | health check + list of reachable URLs |

## ⚙️ Configuration

| Environment variable | Default | Purpose |
|---|---|---|
| `QUICKSHARE_DB` | `./quickshare.db` | SQLite database path |
| `QUICKSHARE_UPLOADS` | `./uploads` | Uploaded file storage |
| `QUICKSHARE_BASE_URL` | *unset* | Pin a fixed public base URL for links & QR codes (e.g. `https://qs.example.com`). Unset = derive it from each request's host, so QR codes work across your LAN |
| `QUICKSHARE_HOST` | `0.0.0.0` | Network interface to bind (`127.0.0.1` = local-only) |
| `QUICKSHARE_GEOLOOKUP` | `on` | IP-geolocation fallback (`/api/whereami`) — set `off` to disable |
| `PORT` | `5000` | HTTP port |

## 🗂️ Project structure

```
quickshare/
├── app.py               # entire backend: routes, API, QR, expiry, SQLite
├── requirements.txt
├── conftest.py          # pytest bootstrap (temp DB/uploads)
├── tests/
│   └── test_api.py      # 16 end-to-end tests
├── scripts/
│   └── screenshot.py    # Playwright: regenerates all README screenshots
├── templates/
│   ├── base.html
│   ├── index.html       # tabs: text / file / location
│   ├── nearby.html      # 🧭 people-nearby search page
│   ├── share.html       # text · file · map views
│   ├── group.html
│   └── 404.html
├── static/
│   ├── style.css
│   └── app.js           # tabs, geolocation, groups, recents, nearby
└── screenshots/         # captured UI screenshots
```

## ✅ Testing

```bash
pip install pytest
pytest -q
```

```
.........................................                                [100%]
41 passed in 0.85s
```

Covers: text round-trips, location validation, QR output, group flows, file upload/download,
location shares with file attachments (page, download, nearby listing), the `/api/whereami`
IP fallback (public vs LAN client IPs, provider failure, disabled flag), expired-link cleanup,
deletion, the recent-shares listing, nearby public/private filtering and
radius limits, rejection of the removed “never”/unknown expiry values, and request-host-derived
URLs (LAN host, fixed `QUICKSHARE_BASE_URL`, forwarded headers).

## 📸 Regenerating the screenshots

```bash
pip install playwright && playwright install chromium
python app.py &                  # keep the app running
python scripts/screenshot.py     # writes screenshots/*.png
```

## 🔒 Notes

* This is a **demo project**: share codes are capability tokens — anyone with the code can open the share.
  Add authentication and rate limiting before running it publicly.
* The server listens on **all interfaces** by default (that is what makes scanned QR codes work
  from phones on your Wi-Fi). Anyone on the same network can reach it — set
  `QUICKSHARE_HOST=127.0.0.1` if you only want local access.
* Expired shares are purged lazily (on the next request after expiry) together with their uploaded files.
* There is **no unlimited lifetime**: every new share expires (1 hour / 1 day / 1 week). Databases created
  before this change keep their old permanent rows, but no new ones can be created.
* Nearby privacy: only *public* location shares are ever listed on `/nearby`; the default is private,
  and a public share stops being listed the moment it expires.

## 👨‍💻 Developed by

Built by **Akash Kushwaha** ([@akashkushwaha921](https://github.com/akashkushwaha921)) & **Gopal**.

Contributions are welcome — open an issue or a pull request.

## 🗺️ Roadmap

Progress is tracked on the GitHub project board — every mechanism is a real issue:

**[⚡ QuickShare — Roadmap & Mechanisms](https://github.com/users/akashkushwaha921/projects/2)**

- ✅ **Done** — all 13 shipped mechanisms (short codes, text/file/location shares, QR, groups,
  expiry, nearby, auto-location, attachments, tests) plus the merged PRs that built them.
- 📋 **Todo** — upcoming work: authentication, rate limiting, password-protected shares,
  Docker deployment, share analytics, drag-and-drop uploads, nearby moderation.


## 📄 License

[MIT](LICENSE)
