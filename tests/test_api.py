"""End-to-end tests for QuickShare — API, pages, QR, groups, expiry, files.

Run:  pytest -q
"""

import io
import sqlite3

import pytest

import app as app_module
from app import DB_PATH, app


@pytest.fixture()
def client():
    app.config["TESTING"] = True
    with app.test_client() as c:
        yield c


def _text(client, **kw):
    payload = {"kind": "text", "content": kw.pop("content", "hello world"), **kw}
    return client.post("/api/shares", json=payload)


# ---------------------------------------------------------------- basics
def test_health(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.get_json()["status"] == "ok"


def test_home_page(client):
    r = client.get("/")
    assert r.status_code == 200
    assert b"QuickShare" in r.data


# ---------------------------------------------------------------- text shares
def test_text_share_roundtrip(client):
    r = _text(client, content="print('hi')", title="snippet")
    assert r.status_code == 201
    body = r.get_json()
    assert len(body["code"]) == 6
    assert body["url"].endswith(f"/s/{body['code']}")

    page = client.get(f"/s/{body['code']}")
    assert page.status_code == 200
    assert b"print(" in page.data

    # view counter incremented by the page visit
    detail = client.get(f"/api/shares/{body['code']}").get_json()
    assert detail["views"] >= 1


def test_empty_text_rejected(client):
    r = client.post("/api/shares", json={"kind": "text", "content": "   "})
    assert r.status_code == 400


def test_unknown_kind_rejected(client):
    r = client.post("/api/shares", json={"kind": "video"})
    assert r.status_code == 400


# ---------------------------------------------------------------- QR codes
def test_qr_is_png(client):
    code = _text(client).get_json()["code"]
    r = client.get(f"/qr/{code}.png")
    assert r.status_code == 200
    assert r.mimetype == "image/png"
    assert len(r.data) > 100


def test_qr_unknown_code_404(client):
    assert client.get("/qr/ZZZZZZ.png").status_code == 404


# ---------------------------------------------------------------- locations
def test_location_share_with_map(client):
    r = client.post(
        "/api/shares",
        json={"kind": "location", "lat": 12.9716, "lng": 77.5946, "place": "Bangalore"},
    )
    assert r.status_code == 201
    body = r.get_json()
    assert body["lat"] == 12.9716 and body["lng"] == 77.5946

    page = client.get(f"/s/{body['code']}")
    assert page.status_code == 200
    assert b"openstreetmap.org/export/embed" in page.data
    assert b"google.com/maps" in page.data


def test_location_validation(client):
    assert client.post("/api/shares", json={"kind": "location", "lat": 999, "lng": 0}).status_code == 400
    assert client.post("/api/shares", json={"kind": "location", "lat": "abc", "lng": 0}).status_code == 400


def _loc(client, lat, lng, **kw):
    payload = {"kind": "location", "lat": lat, "lng": lng, **kw}
    return client.post("/api/shares", json=payload)


# ---------------------------------------------------------------- nearby people
def test_nearby_lists_public_locations_only(client):
    # public share with a person name, private share nearby, and a text share
    _loc(client, 12.9716, 77.5946, visibility="public", person="Akash", place="Cubbon Park")
    _loc(client, 12.9721, 77.5941, visibility="private", person="Gopal")
    _text(client, content="not a location")

    r = client.get("/api/nearby?lat=12.9716&lng=77.5946&radius_km=5")
    assert r.status_code == 200
    items = r.get_json()
    assert len(items) == 1
    it = items[0]
    assert it["person"] == "Akash"
    assert it["visibility"] == "public"
    assert it["place"] == "Cubbon Park"
    assert it["distance_km"] == 0.0
    assert it["url"].endswith(f"/s/{it['code']}")


def test_nearby_radius_filters_far_people(client):
    # 0.1° of latitude ≈ 11.1 km north of the query point
    _loc(client, 0.1, 0.0, visibility="public", person="Far Away")
    assert client.get("/api/nearby?lat=0&lng=0&radius_km=5").get_json() == []
    items = client.get("/api/nearby?lat=0&lng=0&radius_km=25").get_json()
    assert len(items) == 1
    assert 10 <= items[0]["distance_km"] <= 12
    assert items[0]["person"] == "Far Away"


def test_nearby_rejects_bad_params(client):
    assert client.get("/api/nearby").status_code == 400
    assert client.get("/api/nearby?lat=999&lng=0").status_code == 400
    assert client.get("/api/nearby?lat=0&lng=0&radius_km=100").status_code == 400
    assert client.get("/api/nearby?lat=0&lng=0&radius_km=abc").status_code == 400


def test_nearby_page_renders(client):
    r = client.get("/nearby")
    assert r.status_code == 200
    assert b"nearby" in r.data


def test_visibility_defaults_to_private(client):
    body = _loc(client, -33.8688, 151.2093, place="Sydney").get_json()
    assert body["visibility"] == "private"
    assert body["person"] is None


def test_invalid_visibility_rejected(client):
    assert _loc(client, 12.9716, 77.5946, visibility="friends").status_code == 400


# ---------------------------------------------------------------- location + file
def test_location_share_with_file_attachment(client):
    """A location share can carry a file — the "share files by location" flow."""
    r = client.post(
        "/api/shares",
        data={
            "kind": "location", "lat": "12.9716", "lng": "77.5946",
            "place": "Cubbon Park", "person": "Akash", "visibility": "public",
            "file": (io.BytesIO(b"meeting-point-photo"), "pin.png"),
        },
        content_type="multipart/form-data",
    )
    assert r.status_code == 201
    body = r.get_json()
    assert body["kind"] == "location"
    assert body["lat"] == 12.9716 and body["lng"] == 77.5946
    assert body["place"] == "Cubbon Park"
    assert body["file_name"] == "pin.png"
    assert body["file_size"] == len(b"meeting-point-photo")
    assert "file_path" not in body  # server paths never leak

    # the share page shows the map AND the attachment
    page = client.get(f"/s/{body['code']}")
    assert page.status_code == 200
    assert b"openstreetmap.org/export/embed" in page.data
    assert b"pin.png" in page.data
    assert b"Download attachment" in page.data

    # and the attachment downloads with the original file name
    dl = client.get(f"/s/{body['code']}/download")
    assert dl.status_code == 200
    assert dl.data == b"meeting-point-photo"
    assert "pin.png" in dl.headers["Content-Disposition"]


def test_nearby_shows_location_attachments(client):
    client.post(
        "/api/shares",
        data={
            "kind": "location", "lat": "10", "lng": "10",
            "person": "Akash", "visibility": "public",
            "file": (io.BytesIO(b"venue-map"), "venue.png"),
        },
        content_type="multipart/form-data",
    )
    items = client.get("/api/nearby?lat=10&lng=10&radius_km=5").get_json()
    assert len(items) == 1
    assert items[0]["file_name"] == "venue.png"
    assert items[0]["kind"] == "location"


def test_location_multipart_without_file_still_works(client):
    r = client.post(
        "/api/shares",
        data={"kind": "location", "lat": "0", "lng": "0", "place": "Null Island"},
        content_type="multipart/form-data",
    )
    assert r.status_code == 201
    body = r.get_json()
    assert body["kind"] == "location"
    assert body["file_name"] is None


def test_location_attachment_requires_valid_coords(client):
    # bad coordinates are rejected BEFORE the file is stored — no orphans
    r = client.post(
        "/api/shares",
        data={"kind": "location", "lat": "999", "lng": "0",
              "file": (io.BytesIO(b"orphan?"), "x.bin")},
        content_type="multipart/form-data",
    )
    assert r.status_code == 400


# ---------------------------------------------------------------- groups
def test_group_flow(client):
    g = client.post("/api/groups", json={"name": "Trip to Goa"}).get_json()
    assert g["url"].endswith(f"/g/{g['code']}")

    r = _text(client, content="boarding pass 42", title="Boarding pass", group_code=g["code"])
    assert r.status_code == 201

    # unknown group codes are rejected
    assert _text(client, group_code="ZZZZZZ").status_code == 400

    page = client.get(f"/g/{g['code']}")
    assert page.status_code == 200
    assert b"Boarding pass" in page.data

    detail = client.get(f"/api/groups/{g['code']}").get_json()
    assert detail["share_count"] == 1
    assert detail["shares"][0]["group_code"] == g["code"]


def test_group_requires_name(client):
    assert client.post("/api/groups", json={"name": "  "}).status_code == 400


# ---------------------------------------------------------------- files
def test_file_share_roundtrip(client):
    r = client.post(
        "/api/shares",
        data={"title": "notes", "expiry": "1d", "file": (io.BytesIO(b"PDF-ish bytes"), "notes.txt")},
        content_type="multipart/form-data",
    )
    assert r.status_code == 201
    body = r.get_json()
    assert body["kind"] == "file"
    assert body["file_name"] == "notes.txt"
    assert body["file_size"] == 13
    assert "file_path" not in body  # server paths never leak through the API

    dl = client.get(f"/s/{body['code']}/download")
    assert dl.status_code == 200
    assert dl.data == b"PDF-ish bytes"
    assert "notes.txt" in dl.headers["Content-Disposition"]


def test_file_share_requires_file(client):
    r = client.post("/api/shares", data={"expiry": "1d"}, content_type="multipart/form-data")
    assert r.status_code == 400


# ---------------------------------------------------------------- expiry is bounded
def test_never_expiry_is_rejected(client):
    # the "unlimited timeout" option is gone — every share must expire
    assert _text(client, expiry="never").status_code == 400
    r = client.post(
        "/api/shares",
        data={"expiry": "never", "file": (io.BytesIO(b"x"), "f.txt")},
        content_type="multipart/form-data",
    )
    assert r.status_code == 400


def test_unknown_expiry_rejected_instead_of_silent_forever(client):
    # regression guard: junk expiry values used to silently become "never"
    assert _text(client, expiry="2h").status_code == 400


def test_share_gets_default_expiry(client):
    body = _text(client).get_json()
    assert body["expires_at"]  # omitted expiry now means 1 day, not "never"


# ---------------------------------------------------------------- expiry
def test_expired_shares_disappear(client):
    code = _text(client).get_json()["code"]
    assert client.get(f"/s/{code}").status_code == 200

    # force the share to be expired directly in the database
    conn = sqlite3.connect(DB_PATH)
    conn.execute("UPDATE shares SET expires_at = '2000-01-01T00:00:00+00:00' WHERE code = ?", (code,))
    conn.commit()
    conn.close()

    assert client.get(f"/s/{code}").status_code == 404
    assert client.get(f"/api/shares/{code}").status_code == 404


# ---------------------------------------------------------------- delete
def test_delete_share(client):
    code = _text(client).get_json()["code"]
    assert client.delete(f"/api/shares/{code}").status_code == 200
    assert client.get(f"/s/{code}").status_code == 404
    assert client.delete(f"/api/shares/{code}").status_code == 404


# ---------------------------------------------------------------- listing
def test_recent_listing(client):
    _text(client, content="item one")
    _text(client, content="item two")
    items = client.get("/api/shares").get_json()
    contents = [i["content"] for i in items if i["kind"] == "text"]
    assert "item one" in contents and "item two" in contents


# ---------------------------------------------------------------- network-friendly URLs
def test_urls_follow_the_host_the_client_used(client, monkeypatch):
    """QR codes must not embed a hardcoded localhost — that only works on
    the machine running the server. Browsing via a LAN IP has to produce
    LAN-IP links so scanning the QR from another device opens it."""
    monkeypatch.setattr(app_module, "BASE_URL", None)
    r = client.post(
        "/api/shares",
        json={"kind": "text", "content": "lan test"},
        headers={"Host": "192.168.1.5:5000"},
    )
    body = r.get_json()
    assert body["url"] == f"http://192.168.1.5:5000/s/{body['code']}"
    assert body["qr_url"] == f"http://192.168.1.5:5000/qr/{body['code']}.png"

    # QR endpoint + share page use the same host
    assert client.get(f"/qr/{body['code']}.png", headers={"Host": "192.168.1.5:5000"}).status_code == 200
    page = client.get(f"/s/{body['code']}", headers={"Host": "192.168.1.5:5000"})
    assert b"http://192.168.1.5:5000/s/" in page.data


def test_fixed_base_url_env_wins(client, monkeypatch):
    monkeypatch.setattr(app_module, "BASE_URL", "https://qs.example.com")
    body = _text(client).get_json()
    assert body["url"] == f"https://qs.example.com/s/{body['code']}"
    assert body["qr_url"].startswith("https://qs.example.com/qr/")


def test_forwarded_headers_respected(client, monkeypatch):
    monkeypatch.setattr(app_module, "BASE_URL", None)
    r = client.post(
        "/api/shares",
        json={"kind": "text", "content": "proxy"},
        headers={"X-Forwarded-Proto": "https", "X-Forwarded-Host": "share.example.com"},
    )
    body = r.get_json()
    assert body["url"] == f"https://share.example.com/s/{body['code']}"


def test_request_base_url_resolution(monkeypatch):
    monkeypatch.setattr(app_module, "BASE_URL", None)
    with app_module.app.test_request_context("/", base_url="http://10.1.2.3:9000"):
        assert app_module._request_base_url() == "http://10.1.2.3:9000"
    with app_module.app.test_request_context("/"):
        assert app_module._request_base_url() == "http://localhost"


def test_health_lists_reachable_urls(client):
    urls = client.get("/health").get_json()["urls"]
    assert f"http://127.0.0.1:{app_module.PORT}" in urls
    assert all(u.startswith("http://") for u in urls)


# ---------------------------------------------------------------- automatic location
def test_whereami_returns_ip_location(client, monkeypatch):
    monkeypatch.setattr(app_module, "_ip_geolocate", lambda ip: {
        "lat": 12.97, "lng": 77.59, "accuracy_km": 25,
        "city": "Bengaluru", "country": "India",
    })
    r = client.get("/api/whereami")
    assert r.status_code == 200
    body = r.get_json()
    assert body["source"] == "ip"
    assert body["lat"] == 12.97 and body["lng"] == 77.59
    assert body["city"] == "Bengaluru"
    assert 0 < body["accuracy_km"] <= 2000


def test_whereami_lan_client_geolocates_server_ip(client, monkeypatch):
    """A LAN client sits behind the same router as the server — its public
    location IS the server's, so private IPs fall back to the 'self' lookup."""
    seen = {}

    def fake(ip):
        seen["ip"] = ip
        return {"lat": 1.0, "lng": 2.0, "accuracy_km": 25, "city": None, "country": None}

    monkeypatch.setattr(app_module, "_ip_geolocate", fake)
    r = client.get("/api/whereami", headers={"X-Forwarded-For": "192.168.1.7"})
    assert r.status_code == 200
    assert seen["ip"] is None


def test_whereami_public_client_ip_used(client, monkeypatch):
    seen = {}

    def fake(ip):
        seen["ip"] = ip
        return {"lat": 1.0, "lng": 2.0, "accuracy_km": 25, "city": None, "country": None}

    monkeypatch.setattr(app_module, "_ip_geolocate", fake)
    assert client.get("/api/whereami", headers={"X-Forwarded-For": "8.8.8.8, 10.0.0.1"}).status_code == 200
    assert seen["ip"] == "8.8.8.8"


def test_whereami_provider_failure(client, monkeypatch):
    monkeypatch.setattr(app_module, "_ip_geolocate", lambda ip: None)
    r = client.get("/api/whereami")
    assert r.status_code == 503
    assert "error" in r.get_json()


def test_whereami_disabled(client, monkeypatch):
    monkeypatch.setattr(app_module, "GEO_ENABLED", False)
    assert client.get("/api/whereami").status_code == 503


def test_private_ip_detection():
    assert app_module._is_private_ip("192.168.1.5") is True
    assert app_module._is_private_ip("10.0.0.1") is True
    assert app_module._is_private_ip("127.0.0.1") is True
    assert app_module._is_private_ip("::1") is True
    assert app_module._is_private_ip("8.8.8.8") is False
    assert app_module._is_private_ip("not-an-ip") is True


def test_parse_ip_geo_shapes():
    good = {"latitude": "12.97", "longitude": 77.59, "city": "Bengaluru"}
    d = app_module._parse_ip_geo(good)
    assert d["lat"] == 12.97 and d["lng"] == 77.59 and d["city"] == "Bengaluru"
    assert 1 <= d["accuracy_km"] <= 2000  # missing accuracy -> sane default
    assert app_module._parse_ip_geo({"latitude": "?"}) is None
    assert app_module._parse_ip_geo({}) is None
