"""
Delhi Transit Radar - Live Bus Fleet Tracking
Real-time tracking of Delhi public transit buses (Delhi OTD GTFS-realtime).
Features:
- Continuous 0-360 degree smooth directional bus rotation
- Strict camera tracking lock (pan disabled, pinch/scroll zoom enabled)
- Preserved map scroll/pan position on feed updates
- Mobile-optimized tap & touch targets with instant tooltips
- High-contrast neon radar styling & zero keyboard intrusion
"""

from __future__ import annotations

import base64
import datetime as dt
import html
import math
import os
import re
import threading
import time
from collections import deque

import pandas as pd
import pydeck as pdk
import requests
import streamlit as st
from google.transit import gtfs_realtime_pb2
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# Hand-surveyed road geometry for all three corridors, both carriageways.
# Kept in its own module so new survey points can be pasted in without touching
# application code. If the file is missing the app still runs - it simply falls
# back to the feed's own direction labels and GPS-derived headings.
try:
    import bus_routes as BR
    ROUTES_OK = not BR.VALIDATION_PROBLEMS
    ROUTE_LOAD_ERROR = "; ".join(BR.VALIDATION_PROBLEMS) if BR.VALIDATION_PROBLEMS else ""
except Exception as _route_exc:          # pragma: no cover - defensive
    BR = None
    ROUTES_OK = False
    ROUTE_LOAD_ERROR = f"{type(_route_exc).__name__}: {_route_exc}"

# Official stop list, generated offline by routes/gen_stops.py. Optional in
# exactly the same way the route geometry is: if the module is missing the app
# falls back to manual latitude/longitude entry and loses nothing it had before.
try:
    import bus_stops as BS
    STOPS_OK = bool(getattr(BS, "STOPS", None))
except Exception:                        # pragma: no cover - defensive
    BS = None
    STOPS_OK = False

# =============================================================================
# 1. CONFIGURATION & NEON THEME PALETTE
# =============================================================================

# --- FEED ENDPOINT ----------------------------------------------------------
# December 2026: the Delhi Open Transit Data portal was retired and replaced by
# the Delhi Transport Stack. The old host now answers HTTP 410 Gone - a
# permanent redirect-to-nowhere, which is why the app began reporting
# "Unexpected HTTP status 410. Showing last available data."
#
# Two things changed and BOTH matter:
#   1. the host and path moved to dts-backend.transportstack.in, and
#   2. the key moved out of the query string into an "x-api-key" REQUEST HEADER.
# Sending the key the old way against the new host returns 401, so a URL swap
# alone would not have fixed anything.
FEED_URL = (
    "https://dts-backend.transportstack.in/api/dataset/otd/get-file"
    "?agency=delhi-buses&category=realtime_gtfs&filename=VehiclePositions.pb"
)
LEGACY_FEED_HOST = "otd.delhi.gov.in"
HTTP_HEADERS = {"User-Agent": "Mozilla/5.0 (DelhiTransitRadar)"}

# Transport Stack service APIs (separate keys, same x-api-key header).
ETA_BUS_URL = "https://dts-backend.transportstack.in/api/serviceset/eta-calculator/bus/etas"
ETA_STOP_URL = "https://dts-backend.transportstack.in/api/serviceset/eta-calculator/stop/etas"
JP_STOPS_URL = "https://dts-backend.transportstack.in/api/serviceset/journey-planner/get_stops"

# High-contrast neon color mapping per route:
# 718    -> Electric Neon Green (#00FF66)
# D-068  -> Cyber Neon Blue   (#00E5FF)
# D-9919 -> Vivid Neon Red    (#FF2A6D)
MY_ROUTES = {
    "3753": {
        "route": "D-9919",
        "short": "9919",
        "dir": "Towards Kapashera Border",
        "color": [255, 42, 109],
        "neon": "#FF2A6D",
        "neon_bg": "rgba(255, 42, 109, 0.2)",
        "badge": "🔴",
    },
    "3752": {
        "route": "D-9919",
        "short": "9919",
        "dir": "Towards Dwarka Mor",
        "color": [255, 42, 109],
        "neon": "#FF2A6D",
        "neon_bg": "rgba(255, 42, 109, 0.2)",
        "badge": "🔴",
    },
    "2804": {
        "route": "D-068",
        "short": "068",
        "dir": "Towards Sector 21",
        "color": [0, 229, 255],
        "neon": "#00E5FF",
        "neon_bg": "rgba(0, 229, 255, 0.2)",
        "badge": "🔵",
    },
    "2801": {
        "route": "D-068",
        "short": "068",
        "dir": "Towards Dwarka Mor",
        "color": [0, 229, 255],
        "neon": "#00E5FF",
        "neon_bg": "rgba(0, 229, 255, 0.2)",
        "badge": "🔵",
    },
    "2179": {
        "route": "718",
        "short": "718",
        "dir": "Towards Kapashera Border",
        "color": [0, 255, 102],
        "neon": "#00FF66",
        "neon_bg": "rgba(0, 255, 102, 0.2)",
        "badge": "🟢",
    },
    "2176": {
        "route": "718",
        "short": "718",
        "dir": "Towards Uttam Nagar",
        "color": [0, 255, 102],
        "neon": "#00FF66",
        "neon_bg": "rgba(0, 255, 102, 0.2)",
        "badge": "🟢",
    },
}
ROUTE_NAMES = sorted({v["route"] for v in MY_ROUTES.values()})

# Default map view focused on South-West Delhi corridor
DEFAULT_VIEW = dict(latitude=28.5800, longitude=77.0500, zoom=12.4)

# Free public CARTO vector basemap styles (Zero Mapbox token required)
CARTO_DARK = "https://basemaps.cartocdn.com/gl/dark-matter-gl-style/style.json"
CARTO_LIGHT = "https://basemaps.cartocdn.com/gl/positron-gl-style/style.json"

# Physics / telemetry thresholds
MOVING_KMH = 3.0
JITTER_M = 3.5           # Distance threshold used by the speed / stopped-timer logic
BEARING_MIN_M = 11.0     # Min displacement before a freshly computed heading is trusted
BEARING_SNAP_M = 30.0    # Above this displacement the new heading is taken outright
TRAIL_MIN_M = 15.0       # Minimum distance to append point to trail
TRAIL_MAX_GAP_M = 350.0  # Reset trail if jump exceeds 350m to avoid chords cutting across city
MAX_SANE_KMH = 105.0
MAX_DT_FOR_SPEED_S = 180
SPEED_HOLD_S = 60

# The Transport Stack ETA service answers in ~1.5 s and the GTFS-RT feed it is
# derived from only republishes every ~24 s, so caching for 20 s costs nothing
# in freshness and keeps the 3 s render loop from ever waiting on it.
ETA_TTL_S = 20
# A prediction anchored more than this far in the past is labelled as old.
ETA_STALE_S = 180.0
# Beyond this the anchor timestamp is treated as untrustworthy and no age
# correction is applied, rather than silently deleting the whole stop list.
ETA_MAX_LAG_S = 1800.0
# Allow a little slack before declaring a stop already passed.
ETA_PASSED_MIN = -0.75
STALE_S = 180
STALE_NO_TS_S = 900
TRAIL_POINTS = 35

# Feed cache lifetime.
#
# This MUST stay below the shortest refresh interval the user can select,
# otherwise a poll lands inside the cache window, Streamlit replays the previous
# response, and the map silently shows positions that are one cycle old while
# the header still claims to be live. With the minimum interval at 2 s a 3 s TTL
# guaranteed exactly that. 1.2 s is short enough that every scheduled poll goes
# to the network, and long enough that the extra reruns Streamlit fires for
# widget clicks reuse the in-flight response instead of hammering the API.
FETCH_TTL_S = 1.2
MIN_REFRESH_S = 2
OFFLINE_MISSING_SNAPSHOTS = 3
OFFLINE_GRACE_S = 45
OFFLINE_KEEP_S = 4 * 3600

IST = dt.timezone(dt.timedelta(hours=5, minutes=30), "IST")

# Streamlit renamed `use_container_width=True` to `width="stretch"` and prints
# "will be removed after 2025-12-31" on every call. Streamlit Community Cloud
# upgrades itself, so pick whichever spelling the installed runtime supports
# instead of leaving a time-bomb in a live app.
try:
    _ST_VER = tuple(int(p) for p in st.__version__.split(".")[:2])
except Exception:
    _ST_VER = (1, 40)
WIDE = {"width": "stretch"} if _ST_VER >= (1, 49) else {"use_container_width": True}


# =============================================================================
# 2. DIRECTIONAL SVG BUS ICON GENERATOR
# =============================================================================

def generate_bus_svg_icon(color_hex: str) -> dict:
    """
    Generates a top-down transit bus SVG icon pointing North (0 degrees).
    Deck.gl applies get_angle="icon_angle" - the compass bearing converted to
    deck.gl's counter-clockwise convention by to_icon_angle() - to continuously
    rotate the bus to every single degree (0.0 to 360.0).
    """
    svg = f"""<svg xmlns="http://www.w3.org/2000/svg" width="60" height="60" viewBox="0 0 60 60">
  <rect x="14" y="6" width="32" height="48" rx="8" fill="{color_hex}" fill-opacity="0.28"/>
  <rect x="16" y="8" width="28" height="44" rx="7" fill="#0b1120" stroke="{color_hex}" stroke-width="2.5"/>
  <circle cx="19.5" cy="10" r="2.2" fill="#ffffff"/>
  <circle cx="40.5" cy="10" r="2.2" fill="#ffffff"/>
  <path d="M20 13.5 Q30 12 40 13.5 L39.5 20.5 Q30 21.5 20.5 20.5 Z" fill="{color_hex}" fill-opacity="0.95"/>
  <polygon points="30,24 24,34 30,31.5 36,34" fill="{color_hex}"/>
  <rect x="17" y="24" width="2.5" height="5.5" rx="1" fill="#64748b"/>
  <rect x="40.5" y="24" width="2.5" height="5.5" rx="1" fill="#64748b"/>
  <rect x="17" y="33" width="2.5" height="5.5" rx="1" fill="#64748b"/>
  <rect x="40.5" y="33" width="2.5" height="5.5" rx="1" fill="#64748b"/>
  <rect x="18" y="50" width="4.5" height="2" rx="1" fill="#ef4444"/>
  <rect x="37.5" y="50" width="4.5" height="2" rx="1" fill="#ef4444"/>
</svg>"""
    b64 = base64.b64encode(svg.encode("utf-8")).decode("utf-8")
    return {
        "url": f"data:image/svg+xml;base64,{b64}",
        "width": 60,
        "height": 60,
        "anchorX": 30,
        "anchorY": 30,
    }

# Pre-generate vector icons for each route's neon color
BUS_ICONS = {
    "#00FF66": generate_bus_svg_icon("#00FF66"),  # Route 718 (Neon Green)
    "#00E5FF": generate_bus_svg_icon("#00E5FF"),  # Route D-068 (Neon Blue)
    "#FF2A6D": generate_bus_svg_icon("#FF2A6D"),  # Route D-9919 (Neon Red)
}


# =============================================================================
# 3. HELPER FUNCTIONS & CONTINUOUS BEARING CALCULATIONS
# =============================================================================

def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in metres."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = p2 - p1
    dlmb = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlmb / 2) ** 2
    return 2 * 6371000.0 * math.asin(min(1.0, math.sqrt(a)))


def calc_bearing(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """
    Computes true continuous 0.0 - 360.0 degree forward azimuth heading from point 1 to point 2.
    Ensures every degree of road curvature is accurately tracked.
    """
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dlon = math.radians(lon2 - lon1)
    y = math.sin(dlon) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dlon)
    initial_bearing = math.degrees(math.atan2(y, x))
    return (initial_bearing + 360.0) % 360.0


def angle_delta(from_deg: float, to_deg: float) -> float:
    """Shortest signed rotation from one compass angle to another, in (-180, 180]."""
    return (to_deg - from_deg + 540.0) % 360.0 - 180.0


def blend_bearing(old_deg: float, new_deg: float, weight: float) -> float:
    """
    Circular blend that always travels the short way round, so a heading moving
    through due north (359 -> 2) never swings 357 degrees backwards.
    """
    return (old_deg + angle_delta(old_deg, new_deg) * weight) % 360.0


def is_quantised_bearing(deg: float | None) -> bool:
    """
    True when the feed's own bearing looks like a cheap compass rather than a real
    heading. Several Delhi GPS vendors emit only 0/90/180/270 (or 45-degree steps),
    which is exactly what makes icons appear to snap to a handful of directions.
    Such values are only ever used as a weak seed, never as a live heading.
    """
    if deg is None:
        return True
    return abs(deg - round(deg / 45.0) * 45.0) < 0.01


def to_icon_angle(compass_deg: float) -> float:
    """
    Convert a compass bearing (clockwise from north) into deck.gl's IconLayer
    `getAngle`, which rotates COUNTER-clockwise.

    deck.gl icon-layer-vertex.glsl rotates by mat2(cos, -sin, sin, cos) and then
    flips Y into clip space, so getAngle=+90 points the icon WEST. Feeding a raw
    compass bearing therefore mirrors every bus across the north-south axis:
    east renders as west, north-east renders as north-west, and only due north
    and due south happen to look correct.
    """
    return (360.0 - (compass_deg % 360.0)) % 360.0


_COMPASS_16 = ("N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
               "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW")


def short_state(view: dict) -> str:
    """
    Compact status for the narrow strips (HUD and the on-map callout).

    `status_short` embeds the speed for a moving bus, so pairing it with the
    separate "⚡ nn km/h" tag printed the same number twice and ate a third of
    the width on a phone. The full wording still appears in the detail card.
    """
    stt = view.get("state")
    if stt == "moving":
        return "🟢 Moving"
    if stt == "stale":
        return "📡 No GPS"
    d = (view.get("stopped_for") or "").split(" ")[0]
    return f"🛑 Stopped {d}" if d else "🛑 Stopped"


def generate_chevron_icon(color_hex: str) -> dict:
    """
    Small arrowhead pointing NORTH, for the direction markers on a route line.

    This is an IconLayer sprite rather than a TextLayer glyph on purpose:
    deck.gl builds its text font atlas from a default character set that only
    covers basic ASCII, so a "\u27a4" or "\u25b6" is silently dropped and the
    markers simply never appear. A data-URI SVG has no such limit and stays
    crisp at every zoom.

    Pointing north at angle 0 means to_icon_angle() applies unchanged, exactly
    as it does for the bus sprite.
    """
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="28" height="28" viewBox="0 0 28 28">'
        f'<path d="M14 4 L22.5 23 L14 18.2 L5.5 23 Z" fill="{color_hex}" '
        'stroke="none" stroke-linejoin="round"/>'
        '</svg>'
    )
    return {
        "url": "data:image/svg+xml;base64," + base64.b64encode(svg.encode()).decode(),
        "width": 28,
        "height": 28,
        "anchorY": 14,
        "anchorX": 14,
    }


CHEVRON_ICONS = {
    "light": generate_chevron_icon("#FFFFFF"),
    "dark": generate_chevron_icon("#0A0E18"),
}


def text_angle_east(compass_deg: float) -> float:
    """
    deck.gl rotation for a glyph that points EAST when unrotated (like the
    chevron used on the route line).

    getAngle is counter-clockwise, and an unrotated "right-pointing" glyph
    already sits at compass 90 degrees, so rotating it CCW by (90 - bearing)
    aims it along the road. This is the sibling of to_icon_angle(), which is for
    the bus SVG - that one points NORTH when unrotated, hence (360 - bearing).
    """
    return (90.0 - float(compass_deg)) % 360.0


def compass_point(deg: float) -> str:
    """Human-readable 16-point compass label for a bearing, e.g. 112.4 -> 'ESE'."""
    return _COMPASS_16[int((deg % 360.0) / 22.5 + 0.5) % 16]


def fmt_ist(ts: float | None) -> str:
    if not ts:
        return "-"
    return dt.datetime.fromtimestamp(ts, IST).strftime("%I:%M:%S %p")


def format_duration(seconds: float) -> str:
    s = max(0, int(seconds))
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    if h:
        return f"{h}h {m:02d}m"
    if m:
        return f"{m}m {sec:02d}s"
    return f"{sec}s"


def effective_speed(feed_kmh: float | None, calc_kmh: float) -> float:
    if feed_kmh is not None and feed_kmh >= 0.5:
        return feed_kmh
    return calc_kmh


def _has(msg, field: str) -> bool:
    try:
        return msg.HasField(field)
    except ValueError:
        return bool(getattr(msg, field, 0))


def fit_view(points: list[tuple[float, float]], fallback: pdk.ViewState) -> pdk.ViewState:
    """Safe bounding box fitting restricted to sensible Delhi NCR coordinates."""
    valid = [p for p in points if 28.2 < p[0] < 29.1 and 76.6 < p[1] < 77.6]
    if not valid:
        return fallback
    lats = [p[0] for p in valid]
    lons = [p[1] for p in valid]
    lat_c = (max(lats) + min(lats)) / 2
    lon_c = (max(lons) + min(lons)) / 2
    lat_span = max(max(lats) - min(lats), 0.012)
    lon_span = max(max(lons) - min(lons), 0.012)

    zoom_lat = math.log2(280.0 / (lat_span * 1.35))
    zoom_lon = math.log2(420.0 / (lon_span * 1.35))
    zoom = min(zoom_lat, zoom_lon)
    zoom = max(11.0, min(15.2, zoom))
    return pdk.ViewState(latitude=lat_c, longitude=lon_c, zoom=round(zoom, 2), pitch=0, bearing=0)


# =============================================================================
# 4. NETWORK INGESTION LAYER
# =============================================================================

class FeedError(Exception):
    pass


@st.cache_resource(show_spinner=False)
def get_http_session() -> requests.Session:
    session = requests.Session()
    retry = Retry(
        total=2,
        backoff_factor=0.3,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=("GET",),
        raise_on_status=False,
    )
    session.mount("https://", HTTPAdapter(max_retries=retry, pool_maxsize=4))
    return session


@st.cache_data(ttl=FETCH_TTL_S, show_spinner=False)
def fetch_feed(api_key: str) -> dict:
    session = get_http_session()
    try:
        # The key travels as a header now, NOT as ?key=. Transport Stack ignores
        # the query parameter entirely and answers 401 if the header is absent.
        resp = session.get(
            FEED_URL,
            headers={**HTTP_HEADERS, "x-api-key": api_key},
            timeout=(3.5, 7.5),
        )
    except requests.exceptions.Timeout:
        raise FeedError("Request timed out - Transport Stack unresponsive") from None
    except requests.exceptions.ConnectionError:
        raise FeedError("Cannot reach dts-backend.transportstack.in") from None
    except requests.exceptions.RequestException as exc:
        raise FeedError(f"Network error ({type(exc).__name__})") from None

    code = resp.status_code
    if code in (401, 403):
        raise FeedError(f"API key rejected (HTTP {code}) - check OTD_API_KEY in Secrets")
    if code == 404:
        raise FeedError("Feed path not found (HTTP 404) - the dataset may have moved again")
    if code == 410:
        # Exactly what killed the app in December 2026. Name the cause instead of
        # leaving a bare status code on screen.
        raise FeedError(
            "HTTP 410 Gone - this endpoint has been retired. The app is pointing at "
            "an old feed host; update FEED_URL to the Delhi Transport Stack gateway."
        )
    if code == 429:
        raise FeedError("Rate-limited (HTTP 429) - increase the refresh interval")
    if code >= 500:
        raise FeedError(f"Transport Stack server error (HTTP {code})")
    if code != 200:
        raise FeedError(f"Unexpected HTTP status {code}")

    feed = gtfs_realtime_pb2.FeedMessage()
    try:
        feed.ParseFromString(resp.content)
    except Exception:
        raise FeedError("Response is not a valid GTFS-realtime feed") from None
    if len(feed.entity) == 0:
        raise FeedError("Feed contains 0 vehicles right now")

    fetched_at = time.time()
    total_vehicles = 0
    max_ts = 0
    found: dict[str, dict] = {}

    for entity in feed.entity:
        if not _has(entity, "vehicle"):
            continue
        veh = entity.vehicle
        total_vehicles += 1
        ts = int(veh.timestamp) if _has(veh, "timestamp") else 0
        max_ts = max(max_ts, ts)

        if not _has(veh, "position"):
            continue
        raw_route = veh.trip.route_id.strip() if _has(veh, "trip") else ""
        if raw_route not in MY_ROUTES:
            continue

        lat, lon = float(veh.position.latitude), float(veh.position.longitude)
        if not (28.0 < lat < 29.5 and 76.5 < lon < 78.0):
            continue

        # STABLE IDENTITY IS MANDATORY.
        # The old fallback was f"route{raw_route}-{len(found)}", i.e. the bus's
        # position in *this* parse. Iteration order is not guaranteed between
        # polls, so such a bus was handed a different identity every 4 seconds:
        # its trail reset, its heading reset, and anything tracking it lost it
        # instantly. A bus with no stable id is better dropped than faked - and
        # in practice the live OTD feed always supplies vehicle.id, so this
        # fallback chain simply never has to invent anything.
        vid = ""
        if _has(veh, "vehicle"):
            vid = (veh.vehicle.id or veh.vehicle.label or "").strip()
        if not vid:
            vid = (entity.id or "").strip()
        if not vid and _has(veh, "trip"):
            vid = (veh.trip.trip_id or "").strip()
        if not vid:
            continue

        rec = {
            "vehicle_id": vid,
            "raw_route": raw_route,
            "lat": lat,
            "lon": lon,
            "ts": ts,
            "speed_ms": float(veh.position.speed) if _has(veh.position, "speed") else None,
            "bearing": float(veh.position.bearing) if _has(veh.position, "bearing") else None,
        }
        old = found.get(vid)
        if old is None or rec["ts"] >= old["ts"]:
            found[vid] = rec

    clock_offset = 0
    if max_ts > 0:
        skew = fetched_at - max_ts
        if abs(abs(skew) - 19800) <= 900:
            clock_offset = 19800 if skew > 0 else -19800
    if clock_offset:
        for rec in found.values():
            if rec["ts"] > 0:
                rec["ts"] += clock_offset

    feed_ts = int(feed.header.timestamp) if _has(feed.header, "timestamp") else 0
    if feed_ts:
        feed_ts += clock_offset

    return {
        "fetched_at": fetched_at,
        "feed_ts": feed_ts,
        "total_vehicles": total_vehicles,
        "vehicles": list(found.values()),
    }


# =============================================================================
# 5. FLEET TRACKER & CONTINUOUS HEADING ENGINE
# =============================================================================

class FleetTracker:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.buses: dict[str, dict] = {}
        self.offline: dict[str, dict] = {}
        self.last_snapshot_at = 0.0
        self.last_ok_wall: float | None = None
        self.last_feed_ts: int | None = None
        self.total_feed_vehicles = 0
        self.last_error: str | None = None

    def record_error(self, msg: str) -> None:
        with self.lock:
            self.last_error = msg

    def update(self, snap: dict) -> bool:
        with self.lock:
            wall = snap["fetched_at"]
            if wall <= self.last_snapshot_at:
                return False
            self.last_snapshot_at = wall
            self.last_ok_wall = wall
            self.last_error = None
            self.last_feed_ts = snap["feed_ts"] or None
            self.total_feed_vehicles = snap["total_vehicles"]

            seen = set()
            for rec in snap["vehicles"]:
                seen.add(rec["vehicle_id"])
                self._apply(rec, wall)
            self._sweep(seen, wall)
            return True

    # ---- map matching -----------------------------------------------------
    def _match(self, st_: dict, lat: float, lon: float, elapsed: float,
               feed_rid: str) -> dict | None:
        """
        Snap a bus to its surveyed corridor and decide which way it is going.

        Returns the match state, or None when route geometry is unavailable.
        """
        if BR is None or not ROUTES_OK:
            return None
        route_key = MY_ROUTES[feed_rid]["route"]
        if route_key not in BR.CORRIDOR_REF:
            return None
        try:
            return BR.match_direction(route_key, lat, lon,
                                      st_.get("match") if st_ else None,
                                      elapsed, fallback_rid=feed_rid)
        except Exception:
            # Geometry must never be able to take the live map down.
            return None

    @staticmethod
    def _adopt_match(st_: dict, m: dict | None, feed_rid: str) -> None:
        """Apply a match result to a tracker entry: direction label + heading."""
        if not m:
            return
        st_["match"] = m
        st_["on_route"] = bool(m.get("on_route"))
        st_["dir_conf"] = float(m.get("conf") or 0.0)
        st_["lateral_m"] = m.get("lateral")

        rid = m.get("dir_rid")
        if rid in MY_ROUTES:
            inf = MY_ROUTES[rid]
            st_["dir_rid"] = rid
            st_["direction"] = inf["dir"]
            # route / colour never change between the two carriageways, but take
            # them from the matched entry anyway so everything stays consistent.
            st_["route"] = inf["route"]
            st_["short"] = inf["short"]
            st_["badge"] = inf["badge"]
            st_["neon"] = inf["neon"]
            st_["neon_bg"] = inf["neon_bg"]
            st_["color"] = inf["color"]
            st_["dir_source"] = "road" if (m.get("conf") or 0) > 0.05 else "feed"
        else:
            st_["dir_rid"] = feed_rid
            st_["dir_source"] = "feed"

        # Heading straight off the surveyed road. This is strictly better than a
        # bearing differenced from two noisy fixes: 12 m of GPS scatter across a
        # 140 m leg is already ~10 degrees of error, and a bus that is stopped or
        # crawling produces no usable bearing at all. Measured against simulated
        # trips on this very geometry the road tangent lands within 5.5 degrees
        # at the 95th percentile, and it is correct the instant a bus appears.
        h = m.get("heading")
        if h is not None and st_.get("on_route"):
            st_["bearing"] = round(float(h) % 360.0, 1)
            st_["bearing_measured"] = True
            st_["bearing_source"] = "road"
            st_["icon_angle"] = st_.get("icon_angle", to_icon_angle(st_["bearing"])) + \
                angle_delta(st_.get("icon_angle", 0.0) % 360.0, to_icon_angle(st_["bearing"]))

    def _apply(self, rec: dict, wall: float) -> None:
        vid = rec["vehicle_id"]
        info = MY_ROUTES[rec["raw_route"]]
        has_ts = rec["ts"] > 0
        self.offline.pop(vid, None)
        st_ = self.buses.get(vid)

        # Initial heading estimate based on route destination.
        # The feed's own bearing is only trusted as a seed when it is NOT snapped
        # to a 45-degree step: several Delhi GPS vendors emit nothing but
        # 0/90/180/270, and seeding from those is a direct cause of buses sitting
        # on cardinal directions until they next move.
        initial_bearing = 190.0 if "Kapashera" in info["dir"] else 20.0
        feed_bearing = rec["bearing"]
        seed_measured = False
        if feed_bearing is not None and 0.0 <= feed_bearing < 360.0 \
                and not is_quantised_bearing(feed_bearing):
            initial_bearing = feed_bearing
            seed_measured = True

        if st_ is None:
            fix_time = rec["ts"] if has_ts else wall
            feed_kmh = rec["speed_ms"] * 3.6 if rec["speed_ms"] is not None else None
            moving = effective_speed(feed_kmh, 0.0) >= MOVING_KMH
            # Snap the very first fix to the road straight away. One fix cannot
            # prove a direction (that needs progress between two of them), so the
            # feed's route_id still supplies the label - but the road's own
            # tangent can replace the old 190/20 degree placeholder heading
            # immediately, which matters because the live Delhi feed ships no
            # bearing field at all.
            first_match = self._match(None, rec["lat"], rec["lon"], 0.0, rec["raw_route"])
            if first_match and first_match.get("on_route") and first_match.get("heading") is not None:
                initial_bearing = float(first_match["heading"]) % 360.0
                seed_measured = True
            self.buses[vid] = {
                "vehicle_id": vid,
                "route": info["route"],
                "short": info["short"],
                "direction": info["dir"],
                "badge": info["badge"],
                "neon": info["neon"],
                "neon_bg": info["neon_bg"],
                "color": info["color"],
                "lat": rec["lat"],
                "lon": rec["lon"],
                "bearing": round(initial_bearing, 1),
                # Unwrapped twin of `bearing` expressed in deck.gl's counter-clockwise
                # convention. It is allowed to run past 360 / below 0 so that WebGL's
                # linear getAngle interpolation always takes the short way round
                # instead of spinning 350 degrees backwards when crossing north.
                "icon_angle": to_icon_angle(initial_bearing),
                "bearing_measured": seed_measured,
                "fix_time": fix_time,
                "has_ts": has_ts,
                "last_seen": wall,
                "missing": 0,
                "speed_feed": feed_kmh,
                "speed_calc": 0.0,
                "interval": 0.0,
                "stop_since": None if moving else fix_time,
                "seen_moving": moving,
                "trail": deque([(rec["lon"], rec["lat"])], maxlen=TRAIL_POINTS),
                "match": first_match,
                "dir_rid": rec["raw_route"],
                "dir_source": "feed",
                "dir_conf": 0.0,
                "on_route": bool(first_match and first_match.get("on_route")),
                "lateral_m": (first_match or {}).get("lateral"),
                "bearing_source": "road" if seed_measured and first_match else "seed",
            }
            return

        # Refresh the route metadata, but NEVER let the feed's own direction
        # label overwrite one the road geometry has already proved. This block
        # runs before the early returns further down, so clobbering here would
        # make a confirmed direction flicker back to the feed's guess on every
        # poll that carried no new fix.
        label_info = info
        held_rid = st_.get("dir_rid")
        if st_.get("dir_source") == "road" and held_rid in MY_ROUTES:
            label_info = MY_ROUTES[held_rid]
        st_.update(
            route=label_info["route"],
            short=label_info["short"],
            direction=label_info["dir"],
            badge=label_info["badge"],
            neon=label_info["neon"],
            neon_bg=label_info["neon_bg"],
            color=label_info["color"],
            missing=0,
            last_seen=wall,
            has_ts=has_ts,
        )

        moved_m = haversine_m(st_["lat"], st_["lon"], rec["lat"], rec["lon"])
        if has_ts:
            fix_time = rec["ts"]
            if fix_time < st_["fix_time"]:
                return
            is_new = fix_time > st_["fix_time"]
        else:
            is_new = moved_m > 0.5
            fix_time = wall if is_new else st_["fix_time"]

        # Tolerate tracker entries created before these fields existed.
        st_.setdefault("icon_angle", to_icon_angle(st_["bearing"]))
        st_.setdefault("bearing_measured", False)

        # ---- Exact continuous 0.0-360.0 degree heading along the road --------
        # The heading is the true forward azimuth from the previous GPS fix to the
        # latest GPS fix, to one decimal place. Below BEARING_MIN_M the apparent
        # movement is mostly GPS noise, so the last good heading is held rather
        # than letting jitter spin the bus to a random direction.
        if moved_m >= BEARING_MIN_M:
            exact_heading = calc_bearing(st_["lat"], st_["lon"], rec["lat"], rec["lon"])
            if moved_m >= BEARING_SNAP_M:
                new_bearing = exact_heading          # long confident leg: take it as-is
            else:
                # Short leg: ease into it so curves read smoothly. blend_bearing
                # goes the short way round, so 359 -> 2 never swings backwards.
                new_bearing = blend_bearing(st_["bearing"], exact_heading, 0.72)
            st_["bearing"] = round(new_bearing, 1)
            st_["bearing_measured"] = True
            st_["icon_angle"] += angle_delta(st_["icon_angle"] % 360.0,
                                             to_icon_angle(st_["bearing"]))
        elif (not st_["bearing_measured"] and feed_bearing is not None
                and 0.0 <= feed_bearing < 360.0 and not is_quantised_bearing(feed_bearing)):
            # No real trajectory measured yet - a genuine fractional feed bearing
            # still beats the route-direction guess.
            st_["bearing"] = round(feed_bearing, 1)
            st_["icon_angle"] += angle_delta(st_["icon_angle"] % 360.0,
                                             to_icon_angle(st_["bearing"]))

        if rec["speed_ms"] is not None:
            st_["speed_feed"] = rec["speed_ms"] * 3.6
        if not is_new:
            return

        dt_s = fix_time - st_["fix_time"]
        if 0 < dt_s <= 300:
            st_["interval"] = dt_s if st_["interval"] <= 0 else 0.7 * st_["interval"] + 0.3 * dt_s

        derived = None
        if moved_m < JITTER_M:
            derived = 0.0
        elif 1.0 <= dt_s <= MAX_DT_FOR_SPEED_S:
            v = moved_m / dt_s * 3.6
            if v <= MAX_SANE_KMH:
                derived = v
        if derived is not None:
            prev = st_["speed_calc"]
            st_["speed_calc"] = derived if (derived == 0.0 or prev <= 0.0) else 0.6 * derived + 0.4 * prev

        # Trail filtering: only append actual street travel, reset if jump > 350m
        if moved_m >= TRAIL_MIN_M:
            if moved_m > TRAIL_MAX_GAP_M:
                st_["trail"].clear()
            st_["trail"].append((rec["lon"], rec["lat"]))

        prev_fix_time = st_["fix_time"]
        st_["lat"], st_["lon"] = rec["lat"], rec["lon"]
        st_["fix_time"] = fix_time

        # ---- map-match this fix ----------------------------------------------
        # Runs only on a genuinely NEW fix (everything above has already returned
        # otherwise), so the progression accumulator never sees the same position
        # twice and cannot be fooled into thinking the bus crept forward.
        elapsed = max(0.0, fix_time - prev_fix_time) or st_.get("interval", 0.0) or 20.0
        self._adopt_match(st_, self._match(st_, rec["lat"], rec["lon"],
                                           elapsed, rec["raw_route"]),
                          rec["raw_route"])

        if effective_speed(st_["speed_feed"], st_["speed_calc"]) >= MOVING_KMH:
            st_["stop_since"] = None
            st_["seen_moving"] = True
        elif st_["stop_since"] is None:
            st_["stop_since"] = fix_time

    def _sweep(self, seen: set, wall: float) -> None:
        for vid in list(self.buses):
            if vid in seen:
                continue
            b = self.buses[vid]
            b["missing"] += 1
            if b["missing"] >= OFFLINE_MISSING_SNAPSHOTS and wall - b["last_seen"] >= OFFLINE_GRACE_S:
                self.offline[vid] = {
                    "vehicle_id": vid,
                    "route": b["route"],
                    "short": b["short"],
                    "direction": b["direction"],
                    "badge": b["badge"],
                    "neon": b["neon"],
                    "neon_bg": b["neon_bg"],
                    "lat": b["lat"],
                    "lon": b["lon"],
                    "last_seen": b["last_seen"],
                    "last_fix": b["fix_time"],
                }
                del self.buses[vid]
        for vid in list(self.offline):
            if wall - self.offline[vid]["last_seen"] > OFFLINE_KEEP_S:
                del self.offline[vid]

    def get_views(self, now: float) -> list[dict]:
        out = []
        with self.lock:
            for b in self.buses.values():
                age = max(0.0, now - b["fix_time"])
                iv = b["interval"]
                stale = age > max(STALE_S if b["has_ts"] else STALE_NO_TS_S, 4 * iv)
                speed = effective_speed(b["speed_feed"], b["speed_calc"])
                if age > max(SPEED_HOLD_S, 2.5 * iv):
                    speed = 0.0

                if stale:
                    state = "stale"
                    status_short = "📡 No GPS"
                    status_text = "📡 Stale GPS Fix"
                elif speed >= MOVING_KMH:
                    state = "moving"
                    status_short = f"🟢 {speed:.1f} km/h"
                    status_text = f"🟢 Moving ({speed:.1f} km/h)"
                else:
                    since = b["stop_since"] if b["stop_since"] is not None else b["fix_time"]
                    stop_dur = format_duration(now - since)
                    state = "stopped"
                    status_short = f"🛑 Stopped ({stop_dur})"
                    status_text = f"🛑 Stopped for {stop_dur}"

                icon_spec = BUS_ICONS.get(b["neon"], BUS_ICONS["#00E5FF"])

                out.append({
                    "vehicle_id": b["vehicle_id"],
                    "route": b["route"],
                    "route_short": b["short"],
                    "direction": b["direction"],
                    "badge": b["badge"],
                    "neon": b["neon"],
                    "neon_bg": b["neon_bg"],
                    "color": list(b["color"]),
                    "lat": b["lat"],
                    "lon": b["lon"],
                    "speed_kmh": round(speed, 1),
                    "state": state,
                    "status_short": status_short,
                    "status_text": status_text,
                    # Bare stop duration, for places too narrow for the full
                    # "Stopped (13m 04s)" wording.
                    "stopped_for": stop_dur if state == "stopped" else "",
                    "bearing": b["bearing"],
                    # True compass heading, clockwise from north, one decimal.
                    "bearing_angle": round(float(b["bearing"]) % 360.0, 1),
                    "heading_text": compass_point(b["bearing"]),
                    # False => the heading is still the route-direction seed and
                    # has never been confirmed by actual movement. The live Delhi
                    # OTD feed ships NO position.bearing at all, so every bus
                    # starts out unmeasured and only earns a real heading once it
                    # has covered BEARING_MIN_M between two fixes.
                    "bearing_measured": bool(b.get("bearing_measured", False)),
                    # Map-matching results: which carriageway the bus is proven
                    # to be travelling, how sure we are, and where the heading
                    # actually came from.
                    "dir_rid": b.get("dir_rid"),
                    "dir_source": b.get("dir_source", "feed"),
                    "dir_conf": round(float(b.get("dir_conf") or 0.0), 2),
                    "on_route": bool(b.get("on_route", False)),
                    "bearing_source": b.get("bearing_source", "gps"),
                    # deck.gl IconLayer angle: counter-clockwise, and deliberately
                    # left unwrapped so getAngle interpolation takes the short path.
                    "icon_angle": round(float(b.get("icon_angle", to_icon_angle(b["bearing"]))), 1),
                    "icon_spec": icon_spec,
                    "age_s": age,
                    "age_text": f"{format_duration(age)} ago",
                    "last_fix_ist": fmt_ist(b["fix_time"]),
                })
        return out

    def get_trail(self, vid: str) -> list[list[float]]:
        with self.lock:
            b = self.buses.get(vid)
            return [list(p) for p in b["trail"]] if b else []

    def get_health(self) -> dict:
        with self.lock:
            return {
                "last_ok_wall": self.last_ok_wall,
                "last_feed_ts": self.last_feed_ts,
                "total_feed_vehicles": self.total_feed_vehicles,
                "last_error": self.last_error,
                "tracked": len(self.buses),
                "offline": len(self.offline),
            }


@st.cache_resource(show_spinner=False)
def get_tracker() -> FleetTracker:
    return FleetTracker()


# =============================================================================
# 6. UI & MOBILE STYLING (NO VIRTUAL KEYBOARD POPUP)
# =============================================================================

CUSTOM_CSS = """
<style>
/* Clean dark transit theme */
.stApp {
    background-color: #080d1a;
    color: #f1f5f9;
}
header[data-testid="stHeader"] {
    background-color: transparent !important;
}

/* ---- Selectbox: no caret, no text selection, FULL tap target -------------
   The original rule put pointer-events:none on the combobox input to stop the
   Android keyboard. Measured in a real browser, that did two things, and only
   one of them was intended:
     - it did NOT stop the keyboard (the listbox still moves focus to the input
       programmatically when it opens), and
     - it killed the tap target: only the ~16px chevron at the far right still
       opened the list, so tapping the middle of the control did nothing at all.
   Keeping the caret/selection suppression and stretching the chevron button
   across the whole control restores a full-width, thumb-sized hit area.      */
div[data-testid="stSelectbox"] input {
    pointer-events: none !important;
    caret-color: transparent !important;
    user-select: none !important;
    -webkit-user-select: none !important;
}
div[data-testid="stSelectbox"] div[role="group"] { position: relative; }
div[data-testid="stSelectbox"] div[role="group"] > button {
    position: absolute !important;
    top: 0; left: 0; right: 0; bottom: 0;
    width: 100% !important;
    height: 100% !important;
    display: flex !important;
    align-items: center !important;
    justify-content: flex-end !important;
    background: transparent !important;
    border: none !important;
}

/* App Header */
.app-header-strip {
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 2px 0 6px 0;
    margin-bottom: 6px;
    border-bottom: 1px solid rgba(255, 255, 255, 0.08);
}
.app-brand-title {
    font-size: 1.25rem;
    font-weight: 800;
    letter-spacing: -0.5px;
    background: linear-gradient(90deg, #00E5FF, #00FF66);
    -webkit-background-clip: text;
    -webkit-text-fill-color: transparent;
}
.app-feed-meta {
    font-size: 0.72rem;
    color: #94a3b8;
    background: rgba(255, 255, 255, 0.05);
    padding: 3px 8px;
    border-radius: 12px;
}

/* Compact 3-Pill Stats Bar */
.stats-strip {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    margin: 4px 0 8px 0;
}
.stat-pill {
    flex: 1;
    background: rgba(18, 26, 43, 0.9);
    border: 1px solid rgba(255, 255, 255, 0.08);
    border-radius: 10px;
    padding: 6px 4px;
    display: flex;
    align-items: center;
    justify-content: center;
    gap: 6px;
}
.stat-dot {
    width: 7px;
    height: 7px;
    border-radius: 50%;
}
.dot-active { background: #00E5FF; box-shadow: 0 0 6px #00E5FF; }
.dot-moving { background: #00FF66; box-shadow: 0 0 6px #00FF66; }
.dot-stopped { background: #FFAB00; box-shadow: 0 0 6px #FFAB00; }
.stat-val {
    font-size: 1.05rem;
    font-weight: 800;
    line-height: 1;
}
.stat-lbl {
    font-size: 0.7rem;
    font-weight: 600;
    text-transform: uppercase;
    color: #94a3b8;
}
.stat-active .stat-val { color: #00E5FF; }
.stat-moving .stat-val { color: #00FF66; }
.stat-stopped .stat-val { color: #FFAB00; }

/* Tracking HUD Card */
.hud-strip {
    background: linear-gradient(135deg, rgba(15, 23, 42, 0.95), rgba(24, 33, 53, 0.9));
    border: 1px solid rgba(0, 229, 255, 0.35);
    border-radius: 10px;
    padding: 8px 12px;
    margin: 4px 0 8px 0;
    box-shadow: 0 4px 16px rgba(0, 0, 0, 0.4);
}
.hud-top-line {
    display: flex;
    align-items: center;
    gap: 8px;
    flex-wrap: wrap;
    margin-bottom: 6px;
}
.route-badge {
    padding: 2px 8px;
    border-radius: 5px;
    font-weight: 800;
    font-size: 0.82rem;
    letter-spacing: 0.5px;
}
.plate-num {
    font-family: monospace;
    font-size: 1rem;
    font-weight: 800;
    color: #ffffff;
}
.dir-sub {
    font-size: 0.8rem;
    color: #94a3b8;
}
.hud-metrics-row {
    display: flex;
    align-items: center;
    gap: 12px;
    flex-wrap: wrap;
    font-size: 0.85rem;
    font-weight: 700;
}
.speed-tag { color: #00E5FF; }

/* High-Density Fleet Row */
.fleet-row-card {
    background: rgba(18, 26, 43, 0.8);
    border: 1px solid rgba(255, 255, 255, 0.08);
    border-radius: 8px;
    padding: 6px 10px;
    margin-bottom: 6px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
}
.fleet-row-card.is-active-target {
    border-color: #00E5FF;
    background: rgba(0, 229, 255, 0.08);
}
.fleet-meta-left {
    display: flex;
    align-items: center;
    gap: 7px;
    /* nowrap: a long destination must truncate, not spill onto a second line
       and double the height of every single row. */
    flex-wrap: nowrap;
    overflow: hidden;
    min-width: 0;
}
.fleet-meta-left > * { flex: 0 0 auto; }
.fleet-meta-left .dir-sub {
    flex: 0 1 auto;
    min-width: 0;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
}

/* ---- Compact fleet list --------------------------------------------------
   Streamlit stacks st.columns vertically on narrow screens, which is exactly
   what made each bus occupy two tall rows on a phone. Forcing nowrap on these
   specific horizontal blocks keeps the Track button inline. Colours are
   deliberately untouched.                                                   */
.st-key-fleetlist div[data-testid="stHorizontalBlock"],
.st-key-hudrow div[data-testid="stHorizontalBlock"] {
    flex-wrap: nowrap !important;
    gap: 6px !important;
    align-items: center !important;
}
.st-key-fleetlist div[data-testid="stColumn"],
.st-key-hudrow div[data-testid="stColumn"] {
    min-width: 0 !important;
    flex-shrink: 1 !important;
}
.st-key-fleetlist div[data-testid="stColumn"]:last-child,
.st-key-hudrow div[data-testid="stColumn"]:last-child {
    flex: 0 0 auto !important;
    width: auto !important;
}
.st-key-fleetlist [data-testid="stVerticalBlock"] { gap: 0 !important; }
.st-key-fleetlist .fleet-row-card { margin-bottom: 4px; padding: 4px 8px; }
.st-key-fleetlist div[data-testid="stButton"] > button {
    padding: 2px 8px !important;
    min-height: 28px !important;
    height: 28px !important;
    font-size: 0.85rem !important;
}
/* Pan-lock chip + stop button in the tracking HUD row */
.st-key-pan_lock_btn button {
    background: rgba(0, 229, 255, 0.10) !important;
    border: 1px solid rgba(0, 229, 255, 0.45) !important;
    color: #7fe9ff !important;
    font-size: 0.78rem !important;
    font-weight: 700 !important;
    white-space: nowrap !important;
    padding: 2px 10px !important;
    min-height: 30px !important;
    width: 100% !important;
}
.st-key-pan_lock_btn button:hover,
.st-key-pan_lock_btn button:focus,
.st-key-pan_lock_btn button:active {
    background: rgba(0, 229, 255, 0.20) !important;
    border-color: #00E5FF !important;
    color: #ffffff !important;
}
.st-key-stop_track_btn button {
    background: rgba(148, 163, 184, 0.12) !important;
    border: 1px solid rgba(148, 163, 184, 0.3) !important;
    color: #cbd5e1 !important;
    min-height: 30px !important;
    padding: 2px 10px !important;
}
.hud-lost {
    color: #FFAB00;
    font-weight: 700;
}

/* ---- Narrow phones: claw back vertical space --------------------------
   Same colours, just a tighter header so the map starts higher up.       */
@media (max-width: 480px) {
    .app-header-strip { flex-wrap: nowrap; gap: 8px; }
    .app-brand-title { font-size: 1.02rem; white-space: nowrap; }
    .app-feed-meta { font-size: 0.64rem; text-align: right; }
    .block-container { padding-top: 2.2rem !important; }
    .hud-strip { padding: 6px 10px; }
    .hud-metrics-row { font-size: 0.78rem; gap: 9px; }
    .hud-top-line { gap: 6px; margin-bottom: 4px; }
    .hud-top-line .dir-sub { font-size: 0.72rem; }
    .st-key-pan_lock_btn button { font-size: 0.72rem !important; padding: 2px 6px !important; }
    .tap-head { padding-right: 126px; }
    /* "Active Fleet (16 Live Buses)" wrapped onto two tall lines */
    h3 { font-size: 1.02rem !important; white-space: nowrap; margin-bottom: 4px !important; }
    .st-key-fleetlist .plate-num { font-size: 0.86rem; }
    .st-key-fleetlist .route-badge { font-size: 0.74rem; padding: 2px 6px; }
    .st-key-fleetlist .fleet-status-pill { font-size: 0.66rem; }
    .st-key-fleetlist .dir-sub { font-size: 0.72rem; }
}
.fleet-status-pill {
    padding: 2px 6px;
    border-radius: 10px;
    font-size: 0.72rem;
    font-weight: 700;
}
.pill-moving { background: rgba(0, 255, 102, 0.15); color: #00FF66; }
.pill-stopped { background: rgba(255, 171, 0, 0.15); color: #FFAB00; }
.pill-stale { background: rgba(148, 163, 184, 0.15); color: #94A3B8; }

/* Small buttons styling */
div[data-testid="stButton"] > button {
    border-radius: 6px !important;
    padding: 3px 8px !important;
    font-size: 0.8rem !important;
    font-weight: 600 !important;
    min-height: 32px !important;
}

/* Deck.gl Tooltip mobile overrides */
.deck-tooltip {
    pointer-events: none !important;
    z-index: 999999 !important;
    max-width: 280px !important;
    white-space: normal !important;
}

/* Tap-to-inspect detail card (the touch-friendly replacement for hover) */
.tap-card {
    background: linear-gradient(135deg, rgba(15, 23, 42, 0.97), rgba(24, 33, 53, 0.93));
    border: 1px solid rgba(0, 229, 255, 0.35);
    border-radius: 12px;
    padding: 12px 14px;
    margin: 10px 0 6px 0;
    box-shadow: 0 6px 22px rgba(0, 0, 0, 0.5);
}
.tap-head {
    display: flex;
    align-items: center;
    gap: 8px;
    flex-wrap: wrap;
    margin-bottom: 6px;
    /* Reserve the top-right corner for the floating Track / close controls. */
    padding-right: 132px;
    min-height: 26px;
}
.tap-est {
    font-size: 0.68rem;
    font-weight: 700;
    color: #94a3b8;
    border: 1px solid rgba(148, 163, 184, 0.35);
    border-radius: 4px;
    padding: 0 4px;
    margin-left: 4px;
}
.tap-trend {
    font-size: 0.72rem;
    font-weight: 700;
    color: #94a3b8;
    margin-left: 4px;
}

/* ---- Floating controls inside the tap-detail card -----------------------
   Streamlit >=1.39 stamps a `st-key-<key>` class onto every keyed element, so
   the card container and its two buttons can be targeted precisely without
   relying on DOM order. Both buttons are taken out of flow, which is why they
   add no height to the card at all.                                        */
.st-key-tapcard { position: relative; }
.st-key-tapcard .st-key-tap_track_btn {
    position: absolute;
    top: 20px;
    right: 56px;
    width: auto !important;
    z-index: 6;
}
.st-key-tapcard .st-key-tap_close_btn {
    position: absolute;
    top: 20px;
    right: 16px;
    width: auto !important;
    z-index: 6;
}
/* Route sits directly under Track, exactly as asked. */
.st-key-tapcard .st-key-tap_route_btn {
    position: absolute;
    top: 52px;
    right: 56px;
    width: auto !important;
    z-index: 6;
}
.st-key-tapcard .st-key-tap_pan_btn {
    position: absolute;
    top: 52px;
    right: 16px;
    width: auto !important;
    z-index: 6;
}

/* ---- On-map callout ------------------------------------------------------
   The tapped bus is always re-centred, so the viewport centre IS the bus. That
   makes a box pinned just under the centre reliably "directly below the bus"
   without Python ever needing to know the screen position of anything - and it
   can never be clipped by the edge of the phone, which was the whole problem
   with deck.gl's own tooltip following the finger.                           */
.st-key-mapwrap { position: relative; }
/* Zero the flex gap so the wrapper's height is exactly the map's height - the
   absolute children contribute none, so 50% then lands on the map's centre. */
.st-key-mapwrap [data-testid="stVerticalBlock"] { gap: 0 !important; }
.st-key-mapwrap .st-key-onmapcard {
    position: absolute;
    left: 50%;
    top: calc(50% + 26px);
    transform: translateX(-50%);
    width: 336px;
    max-width: calc(100% - 20px);
    z-index: 20;
    pointer-events: none;      /* never steal a tap meant for the map */
}
.st-key-mapwrap .onmap-card {
    width: 100%;
    box-sizing: border-box;
    padding: 9px 112px 9px 12px;
    background: rgba(11, 15, 25, 0.95);
    border: 1px solid rgba(0, 229, 255, 0.42);
    border-radius: 10px;
    box-shadow: 0 10px 28px rgba(0, 0, 0, 0.72);
    backdrop-filter: blur(9px);
    -webkit-backdrop-filter: blur(9px);
    font-size: 12px;
    line-height: 1.42;
}
.st-key-mapwrap .onmap-head {
    display: flex; align-items: center; gap: 6px; margin-bottom: 3px;
}
.st-key-mapwrap .onmap-plate {
    font-family: monospace; font-weight: 800; font-size: 13px; color: #fff;
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
}
.st-key-mapwrap .onmap-dir { font-weight: 700; font-size: 12px; margin-bottom: 2px; }
.st-key-mapwrap .onmap-metrics { color: #00E5FF; font-weight: 700; font-size: 12px; }
.st-key-mapwrap .onmap-sub { color: #94a3b8; font-size: 10.5px; margin-top: 1px; }
.st-key-mapwrap .st-key-map_track_btn,
.st-key-mapwrap .st-key-map_route_btn,
.st-key-mapwrap .st-key-map_close_btn {
    position: absolute;
    left: 50%;
    width: auto !important;
    z-index: 21;
    pointer-events: auto;
}
.st-key-mapwrap .st-key-map_track_btn { top: calc(50% + 33px); transform: translateX(56px); }
.st-key-mapwrap .st-key-map_route_btn { top: calc(50% + 65px); transform: translateX(56px); }
.st-key-mapwrap .st-key-map_close_btn { top: calc(50% + 33px); transform: translateX(134px); }
.st-key-map_close_btn button {
    background: rgba(148, 163, 184, 0.14) !important;
    border: 1px solid rgba(148, 163, 184, 0.45) !important;
    color: #cbd5e1 !important;
    font-size: 0.72rem !important;
    padding: 2px 7px !important;
    min-height: 26px !important;
    height: 26px !important;
    border-radius: 6px !important;
}
/* ---- Track / Route pills -------------------------------------------------
   Styled like the route badge next to them: a translucent tint of the accent
   colour, a bright 1px border and bright text - NOT a solid slab of colour.  */
.st-key-tap_track_btn button,
.st-key-map_track_btn button {
    background: rgba(255, 235, 77, 0.16) !important;
    border: 1px solid #FFE14D !important;
    color: #FFE14D !important;
    font-weight: 800 !important;
    font-size: 0.72rem !important;
    letter-spacing: 0.2px;
    padding: 2px 9px !important;
    min-height: 26px !important;
    height: 26px !important;
    border-radius: 6px !important;
    box-shadow: 0 0 10px rgba(255, 235, 77, 0.22) !important;
    white-space: nowrap;
}
.st-key-tap_track_btn button:hover, .st-key-tap_track_btn button:focus,
.st-key-tap_track_btn button:active,
.st-key-map_track_btn button:hover, .st-key-map_track_btn button:focus,
.st-key-map_track_btn button:active {
    background: rgba(255, 235, 77, 0.30) !important;
    border-color: #FFF27A !important;
    color: #FFF8C2 !important;
    box-shadow: 0 0 15px rgba(255, 235, 77, 0.45) !important;
}
.st-key-tap_route_btn button,
.st-key-map_route_btn button {
    background: rgba(255, 255, 255, 0.13) !important;
    border: 1px solid rgba(255, 255, 255, 0.85) !important;
    color: #FFFFFF !important;
    font-weight: 800 !important;
    font-size: 0.72rem !important;
    letter-spacing: 0.2px;
    padding: 2px 9px !important;
    min-height: 26px !important;
    height: 26px !important;
    border-radius: 6px !important;
    box-shadow: 0 0 10px rgba(255, 255, 255, 0.20) !important;
    white-space: nowrap;
}
.st-key-tap_route_btn button:hover, .st-key-tap_route_btn button:focus,
.st-key-tap_route_btn button:active,
.st-key-map_route_btn button:hover, .st-key-map_route_btn button:focus,
.st-key-map_route_btn button:active {
    background: rgba(255, 255, 255, 0.26) !important;
    border-color: #FFFFFF !important;
    box-shadow: 0 0 15px rgba(255, 255, 255, 0.42) !important;
}
.st-key-tap_route_btn button:disabled,
.st-key-map_route_btn button:disabled {
    opacity: 0.35 !important;
}
.st-key-tap_pan_btn button {
    background: rgba(0, 229, 255, 0.10) !important;
    border: 1px solid rgba(0, 229, 255, 0.45) !important;
    color: #7fe9ff !important;
    font-size: 0.72rem !important;
    padding: 2px 7px !important;
    min-height: 26px !important;
    height: 26px !important;
    border-radius: 6px !important;
}
.st-key-tap_close_btn button {
    background: rgba(148, 163, 184, 0.12) !important;
    border: 1px solid rgba(148, 163, 184, 0.3) !important;
    color: #cbd5e1 !important;
    font-size: 0.72rem !important;
    padding: 2px 8px !important;
    min-height: 26px !important;
    height: 26px !important;
    border-radius: 6px !important;
}
.tap-dir {
    font-size: 0.95rem;
    font-weight: 800;
    margin-bottom: 8px;
}
.tap-grid {
    display: flex;
    flex-direction: column;
    gap: 2px;
}
.tap-row {
    display: flex;
    justify-content: space-between;
    gap: 12px;
    padding: 3px 0;
    border-bottom: 1px dashed rgba(148, 163, 184, 0.14);
}
.tap-row:last-child { border-bottom: none; }
.tap-k { color: #94a3b8; font-size: 0.78rem; }
.tap-v {
    color: #e2e8f0;
    font-size: 0.80rem;
    font-weight: 700;
    text-align: right;
}
/* ---- arrivals board for the chosen stop ---- */
.arr-board {
    background: rgba(18, 26, 43, 0.72);
    border: 1px solid rgba(148, 163, 184, 0.20);
    border-radius: 10px;
    padding: 6px 10px;
}
.arr-row {
    display: flex;
    align-items: center;
    gap: 10px;
    padding: 5px 0;
    border-bottom: 1px dashed rgba(148, 163, 184, 0.14);
}
.arr-row:last-child { border-bottom: none; }
.arr-route {
    flex: 0 0 auto;
    min-width: 62px;
    text-align: center;
    font-weight: 800;
    font-size: 0.76rem;
    border: 1px solid;
    border-radius: 5px;
    padding: 1px 6px;
}
.arr-plate {
    flex: 1 1 auto;
    color: #cbd5e1;
    font-size: 0.78rem;
    font-weight: 600;
    letter-spacing: 0.02em;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
}
.arr-eta {
    flex: 0 0 auto;
    font-size: 0.80rem;
    font-weight: 800;
    text-align: right;
}
/* ---- live ETA block (Transport Stack ETA Calculator) ---- */
.eta-head {
    margin-top: 9px;
    padding-top: 7px;
    border-top: 1px solid rgba(148, 163, 184, 0.22);
    color: #cbd5e1;
    font-size: 0.72rem;
    font-weight: 800;
    letter-spacing: 0.04em;
    text-transform: uppercase;
}
/* Stop names are long and user-supplied; clamp to one line so a verbose
   name can never stretch the card past the map edge. */
.eta-stop {
    max-width: 62%;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
}
</style>
"""


MANUAL_STOP_LABEL = "— enter coordinates manually —"


def _build_stop_labels() -> tuple[list[str], dict[str, dict]]:
    """
    Human-readable picker labels for the official stops.

    Delhi reuses the same stop name for both carriageways and sometimes for
    several poles at one junction, so the stop_id is appended to keep every
    label unique - a duplicate label would make the selectbox ambiguous and
    silently snap the user to the wrong pole.
    """
    if not STOPS_OK:
        return [], {}
    labels, by_label, seen = [], {}, {}
    for st_ in BS.STOPS:
        base = st_["name"].strip() or f"Stop {st_['id']}"
        if len(base) > 54:
            base = base[:53].rstrip() + "\u2026"
        seen[base] = seen.get(base, 0) + 1
        label = f"{base}  ·  #{st_['id']}"
        labels.append(label)
        by_label[label] = st_
    return labels, by_label


STOP_LABELS, STOP_BY_LABEL = _build_stop_labels()


TRACKED_SHORTS = frozenset(i["short"] for i in MY_ROUTES.values())


def is_tracked_route(route_desc: str) -> bool:
    """
    Does an ETA-service route label name one of the six services this app tracks?

    Not a plain startswith. The feed and the ETA service disagree on prefixes:
    the app's own short codes are "718", "9919" and "068", while the ETA service
    labels the DIMTS cluster services "D-9919" and "D-068" (the same convention
    the Journey Planner uses - it returned "D-5403"). A naive
    "D-9919".startswith("9919") is False, so the two cluster routes would never
    have been highlighted.

    The operator prefix is stripped first, then a digit-boundary check stops
    "7188" from matching "718".
    """
    core = re.sub(r"^[A-Z]+[-_ ]", "", str(route_desc or "").strip().upper())
    for short in TRACKED_SHORTS:
        sh = short.upper()
        if core == sh:
            return True
        if core.startswith(sh) and not core[len(sh):len(sh) + 1].isdigit():
            return True
    return False


def stop_route_text(stop: dict) -> str:
    """Which of the tracked services call at this stop, nearest carriageway first."""
    names = []
    for rid in stop.get("routes", {}):
        info = MY_ROUTES.get(rid)
        if info:
            tag = f'{info["short"]} {info["dir"]}'
            if tag not in names:
                names.append(tag)
    return " · ".join(names) if names else "nearby route"


def _lookup_key(names: tuple[str, ...]) -> tuple[str | None, str]:
    """First matching key from Streamlit secrets, then the environment."""
    for n in names:
        try:
            v = st.secrets.get(n)
            if v:
                return str(v).strip(), "secrets"
        except Exception:
            pass
    for n in names:
        v = os.environ.get(n)
        if v:
            return v.strip(), "environment"
    return None, "missing"


def resolve_api_key() -> tuple[str | None, str]:
    # OTD_API_KEY is kept as the primary name so an existing deployment keeps
    # working after only the key VALUE is swapped for the Transport Stack one.
    key, src = _lookup_key(("OTD_API_KEY", "TRANSPORT_STACK_KEY", "GTFS_RT_KEY"))
    if key:
        return key, src
    typed = st.sidebar.text_input(
        "🔑 GTFS-RT API Key", type="password",
        help="Delhi Transport Stack key for the Delhi Buses GTFS-RT feed. "
             "Sent as the x-api-key header. Safe for this session.")
    return (typed.strip() or None), "sidebar"


def resolve_eta_key() -> str | None:
    """
    Key for the ETA Calculator service.

    This is a DIFFERENT key from the GTFS-RT one - Transport Stack issues one
    key per approved service. Entirely optional: with no key the app behaves
    exactly as before, it simply cannot show arrival times.
    """
    key, _ = _lookup_key(("ETA_API_KEY", "ETA_CALCULATOR_KEY"))
    return key


@st.cache_data(ttl=ETA_TTL_S, show_spinner=False)
def fetch_bus_eta(vehicle_id: str, api_key: str) -> dict | None:
    """
    Upcoming stops and arrival times for one bus, from the Transport Stack
    ETA Calculator service.

    Returns {"stops": [...], "lag_s": float, "stale": bool} or None. It NEVER
    raises: the live map must keep working whether or not this optional extra
    is reachable.

    THE AGE CORRECTION IS NOT OPTIONAL. Measured against the live service:
    the ETA pipeline is roughly 3-4 MINUTES behind the GTFS-RT feed. While the
    realtime feed was serving fixes 36 s old, the ETA replies for the same
    buses carried a vehicle_timestamp 215-220 s old - and every "eta" value is
    counted from THAT moment, not from now. Rendering the raw numbers would
    announce "Dwarka Sec 8 Metro - 1 min" for a stop the bus went past three
    minutes ago. So each ETA has the reply's own age subtracted, and stops that
    resolve to the past are dropped rather than shown as imminent.

    Other behaviour confirmed by live testing:
      * ~1.5 s to answer - far too slow for the 3 s render loop, hence the
        cache and the fact it is only ever called for the ONE tapped bus;
      * a vehicle the service does not index returns HTTP 502 wrapping an
        upstream 400, not an empty 200;
      * the key is service-scoped: the GTFS-RT key returns 401 here.
    """
    if not vehicle_id or not api_key:
        return None
    try:
        resp = get_http_session().get(
            ETA_BUS_URL,
            params={"vehicle_id": vehicle_id},
            headers={**HTTP_HEADERS, "x-api-key": api_key},
            timeout=(3.5, 6.0),
        )
        if resp.status_code != 200:
            return None
        rows = (resp.json() or {}).get("data") or []
    except Exception:
        return None
    if not rows:
        return None

    now = time.time()
    # Age of the position the service based these predictions on.
    stamps = [int(r["vehicle_timestamp"]) for r in rows
              if str(r.get("vehicle_timestamp") or "").strip().isdigit()]
    anchor = max(stamps) if stamps else 0
    lag_s = max(0.0, now - anchor) if anchor else 0.0
    # Guard against a clock that is wildly out rather than deleting every stop.
    lag_min = (lag_s / 60.0) if lag_s < ETA_MAX_LAG_S else 0.0

    out: list[dict] = []
    for r in rows:
        try:
            name = str(r.get("upcoming_stop_name") or "").strip()
            raw = r.get("eta")
            if not name or raw is None:
                continue
            corrected = float(raw) - lag_min
            if corrected < ETA_PASSED_MIN:        # the bus is already past it
                continue
            out.append({
                "stop": " ".join(name.split()),   # collapse the feed's ragged whitespace
                "eta_min": corrected,
                "n_between": int(r.get("stops_in_btw") or 0),
            })
        except (TypeError, ValueError):
            continue
    if not out:
        return None
    out.sort(key=lambda d: (d["n_between"], d["eta_min"]))
    return {"stops": out, "lag_s": lag_s, "stale": lag_s > ETA_STALE_S}


@st.cache_data(ttl=ETA_TTL_S, show_spinner=False)
def fetch_stop_arrivals(stop_id: int, api_key: str) -> dict | None:
    """
    Buses approaching one stop, from the ETA Calculator.

    Shape differs from the per-vehicle endpoint: {"buses": [{route_desc,
    route_long_name, etas: [{eta, vehicle_id, timestamp, agency, ac}]}],
    "stop": {...}}. Returns {"rows": [...], "stop_name": str} or None.

    The same age correction as fetch_bus_eta applies and for the same reason -
    each eta is counted from its own `timestamp`, not from now, and that
    pipeline runs minutes behind the live feed. I measured eta=-1 min coming
    back from this endpoint on a real stop, which is only explicable as a
    prediction anchored in the past. Arrivals that resolve to the past are
    dropped instead of being shown as imminent.
    """
    if not stop_id or not api_key:
        return None
    try:
        resp = get_http_session().get(
            ETA_STOP_URL,
            params={"stop_id": int(stop_id)},
            headers={**HTTP_HEADERS, "x-api-key": api_key},
            timeout=(3.5, 6.0),
        )
        if resp.status_code != 200:
            return None
        body = resp.json() or {}
    except Exception:
        return None

    now = time.time()
    rows: list[dict] = []
    for bus in (body.get("buses") or []):
        desc = str(bus.get("route_desc") or bus.get("route_long_name") or "").strip()
        for e in (bus.get("etas") or []):
            try:
                raw = e.get("eta")
                if raw is None:
                    continue
                ts = int(e.get("timestamp") or 0)
                lag = (now - ts) / 60.0 if 0 < (now - ts) < ETA_MAX_LAG_S else 0.0
                mins = float(raw) - lag
                if mins < ETA_PASSED_MIN:
                    continue
                rows.append({
                    "route": desc or "?",
                    "vehicle_id": str(e.get("vehicle_id") or "").strip(),
                    "eta_min": mins,
                    "agency": str(e.get("agency") or "").strip(),
                })
            except (TypeError, ValueError):
                continue
    if not rows:
        return None
    rows.sort(key=lambda r: r["eta_min"])
    name = str(((body.get("stop") or {}).get("name") or "")).strip()
    return {"rows": rows, "stop_name": " ".join(name.split())}


def eta_rows_html(payload: dict | None, neon: str, limit: int = 4) -> str:
    """Render the next few stops as rows for the tap card."""
    if not payload or not payload.get("stops"):
        return ""
    rows = []
    for i, e in enumerate(payload["stops"][:limit]):
        mins = e["eta_min"]
        if mins < 0.75:
            when = "arriving"
        elif mins < 1.5:
            when = "1 min"
        else:
            when = f"{int(round(mins))} min"
        style = f"color:{neon};font-weight:700;" if i == 0 else ""
        label = html.escape(e["stop"])
        if len(label) > 44:
            label = label[:43].rstrip() + "\u2026"
        rows.append(
            f'<div class="tap-row"><span class="tap-k eta-stop">{"\u25b8 " if i == 0 else ""}{label}</span>'
            f'<span class="tap-v" style="{style}">{when}</span></div>'
        )
    # Be honest about how old the prediction is - it is a slower pipeline than
    # the map dot the user is looking at.
    lag = payload.get("lag_s") or 0.0
    note = ""
    if payload.get("stale"):
        note = f' <span class="tap-est">· {int(lag // 60)}m old</span>'
    elif lag >= 60:
        note = f' <span class="tap-est">· {int(lag)}s old</span>'
    return (f'<div class="eta-head">\U0001f68f Next stops · live ETA{note}</div>'
            + "".join(rows))


def rerun_fragment() -> None:
    try:
        st.rerun(scope="fragment")
    except Exception:
        st.rerun()


# ---------------------------------------------------------------------------
# Tracking state.
#
# TARGET_KEY is now PLAIN session state - it is deliberately NOT the key of any
# widget any more. That one change kills an entire class of bug.
#
# WHY: Streamlit serialises a selectbox's value as its *formatted label string*
# (SelectboxSerde.serialize -> format_func(value)) and deserialises it with
#     option_index = formatted_option_to_option_index.get(ui_value)
#     return self.options[option_index] if option_index is not None else ui_value
# The final `else ui_value` is the trap. The old picker's label embedded the bus's
# live speed - "D-068 - DL1PD7776 -> Towards Dwarka Mor (36.8 km/h)" - which
# changes on literally every 4-second poll. So the label the browser echoed back
# no longer existed in the rebuilt options map, the lookup missed, and Streamlit
# wrote the stale LABEL into st.session_state["target_bus"]. From that moment
# `next(v for v in views if v["vehicle_id"] == target_id)` could never match,
# the HUD vanished and the app printed the label verbatim inside
# "Bus <label> is not reporting right now" - permanently, because every later
# poll re-fed the corrupted value through the same path.
# No widget owns this key now, so no serde ever touches it.
TARGET_KEY = "target_bus"
TAPPED_KEY = "tapped_bus"
PANLOCK_KEY = "pan_lock"
# vehicle_id whose surveyed route is drawn on the map (None = no route shown)
ROUTE_KEY = "route_vid"
# Zoom used when the camera snaps to a bus you have just tapped.
TAP_ZOOM = 15.4
# Last good view-dict of the tracked bus, so a dropped GPS fix does not yank the
# camera and the HUD away mid-journey.
TRACK_SNAP_KEY = "_target_snapshot"
TRACK_LOST_AT_KEY = "_target_lost_at"
PANLOCK_PREV_KEY = "_pan_lock_prev"
# Delhi's feed is genuinely patchy - gaps of 1-3 minutes are normal in traffic.
# Hold the lock through that instead of dumping the user back to free roam.
TRACK_AUTO_RELEASE_S = 300.0


def start_track(vid: str) -> None:
    """Begin (or switch) tracking. Never touches TAPPED_KEY."""
    if not vid or vid == "None":
        return
    st.session_state[TARGET_KEY] = vid
    st.session_state[TRACK_SNAP_KEY] = None
    st.session_state[TRACK_LOST_AT_KEY] = None


def stop_track() -> None:
    """Release the camera lock. Never touches TAPPED_KEY."""
    st.session_state[TARGET_KEY] = "None"
    st.session_state[TRACK_SNAP_KEY] = None
    st.session_state[TRACK_LOST_AT_KEY] = None


def toggle_track(vid: str) -> None:
    """
    on_click callback for every Track control.

    Deliberately leaves TAPPED_KEY alone: the tap-detail card must stay exactly
    as it is when its Track button is pressed. Streamlit runs callbacks BEFORE
    the rerun, so the rest of the script sees the new value immediately.
    """
    if st.session_state.get(TARGET_KEY, "None") == vid:
        stop_track()
    else:
        start_track(vid)


def toggle_pan_lock() -> None:
    """Flip the camera between 'glued to the bus' and 'free to pan'."""
    st.session_state[PANLOCK_KEY] = not bool(st.session_state.get(PANLOCK_KEY, True))


def toggle_route(vid: str) -> None:
    """
    Show / hide the surveyed road the bus is driving.

    Stores the VEHICLE id, not the route id, so that if the bus reaches its
    terminus and turns round, the drawn line follows it onto the other
    carriageway instead of staying stuck on the leg it has just finished.
    Never touches TAPPED_KEY, so the detail card stays open.
    """
    st.session_state[ROUTE_KEY] = None if st.session_state.get(ROUTE_KEY) == vid else vid


def clear_tapped() -> None:
    st.session_state[TAPPED_KEY] = None


# =============================================================================
# 7. MAIN APPLICATION
# =============================================================================

def main() -> None:
    st.set_page_config(layout="wide", page_title="Delhi Transit Radar", page_icon="🚍")
    st.markdown(CUSTOM_CSS, unsafe_allow_html=True)

    if "view_state" not in st.session_state:
        st.session_state.view_state = pdk.ViewState(pitch=0, bearing=0, **DEFAULT_VIEW)
    if TARGET_KEY not in st.session_state:
        st.session_state[TARGET_KEY] = "None"
    if TAPPED_KEY not in st.session_state:
        st.session_state[TAPPED_KEY] = None
    if PANLOCK_KEY not in st.session_state:
        st.session_state[PANLOCK_KEY] = True
    if ROUTE_KEY not in st.session_state:
        st.session_state[ROUTE_KEY] = None
    if TRACK_SNAP_KEY not in st.session_state:
        st.session_state[TRACK_SNAP_KEY] = None
    if TRACK_LOST_AT_KEY not in st.session_state:
        st.session_state[TRACK_LOST_AT_KEY] = None
    if PANLOCK_PREV_KEY not in st.session_state:
        st.session_state[PANLOCK_PREV_KEY] = True
    if "view_initialized" not in st.session_state:
        st.session_state.view_initialized = False

    # ---------------- Sidebar Controls ----------------
    sb = st.sidebar
    sb.markdown("### 🗺️ Radar Settings")
    map_theme_choice = sb.radio("Map Style:", ["Dark Neon (Night)", "Light Street (Day)"], index=0)
    map_style_url = CARTO_DARK if "Dark" in map_theme_choice else CARTO_LIGHT

    selected_route = sb.selectbox("Filter Route:", ["All Routes"] + ROUTE_NAMES)

    follow_zoom = sb.slider("Follow Zoom (When Locked):", 12.0, 17.5, 15.0, 0.2)
    show_trail = sb.toggle("🧵 Show Movement Trail", value=True)

    sb.divider()
    sb.markdown("### ⏱️ Refresh Rate")
    auto_refresh = sb.toggle("Live Auto-Refresh", value=True)
    refresh_rate = int(sb.number_input(
        "Interval (seconds):", min_value=MIN_REFRESH_S, max_value=60, value=3,
        help="How often the app asks the OTD server for new positions. The feed "
             "is a request/response API with no push channel, so this interval IS "
             "the worst-case delay between a bus reporting and the map moving. "
             "The response cache is deliberately shorter than the minimum "
             "interval, so no poll is ever answered from stale data.",
    ))
    if sb.button("🔄 Refresh Now", **WIDE):
        st.rerun()

    sb.divider()
    sb.markdown("### 📍 My Stop (Optional)")
    use_my_stop = sb.toggle(
        "Calculate Distance to My Stop",
        value=False,
        help="Great-circle (crow-flies) distance between the bus and your stop. "
             "It is NOT the road distance the bus still has to drive, and it is "
             "not an ETA. Road distance would need a routing engine or the full "
             "Delhi GTFS shapes file (~124 MB), neither of which fits here.",
    )
    # ---- Official stop picker -------------------------------------------
    # Typing raw latitude and longitude is not something a passenger can do.
    # bus_stops.py carries the 179 official Delhi stops that actually sit on
    # the six surveyed carriageways, so the stop can be chosen by NAME - and a
    # real stop_id is what unlocks live arrivals from the ETA Calculator.
    #
    # The options are PLAIN STATIC STRINGS and there is deliberately no
    # format_func. In Phase 2 a selectbox whose format_func embedded live speed
    # leaked its rendered label back into session_state (SelectboxSerde ends
    # `return ui_value`), which permanently broke the target match. Stop names
    # never change between reruns, so this picker cannot reproduce that.
    sel_stop = None
    if STOPS_OK and use_my_stop:
        chosen = sb.selectbox(
            "Pick your stop",
            options=[MANUAL_STOP_LABEL] + STOP_LABELS,
            index=0,
            key="stop_pick",
            help="Official Delhi stops on your six routes. Choosing one fills in "
                 "the coordinates and switches on live arrivals.",
        )
        sel_stop = STOP_BY_LABEL.get(chosen)
    elif use_my_stop and not STOPS_OK:
        sb.caption("Stop list unavailable - enter coordinates manually.")

    if use_my_stop and sel_stop is None:
        sb.caption("📏 Straight-line distance, not road distance. "
                   "Real road distance is typically 1.3–1.6× this.")

    if sel_stop is not None:
        # Show the real position but keep the widgets read-only, so the number
        # inputs can never drift out of step with the chosen stop.
        sb.number_input("Latitude", value=float(sel_stop["lat"]), format="%.5f",
                        disabled=True, key="lat_locked")
        sb.number_input("Longitude", value=float(sel_stop["lon"]), format="%.5f",
                        disabled=True, key="lon_locked")
        my_lat, my_lon = float(sel_stop["lat"]), float(sel_stop["lon"])
        sb.caption(f"🚏 Stop ID {sel_stop['id']} · on {stop_route_text(sel_stop)}")
    else:
        my_lat = sb.number_input("Latitude", value=28.6190, format="%.5f",
                                 disabled=not use_my_stop)
        my_lon = sb.number_input("Longitude", value=77.0321, format="%.5f",
                                 disabled=not use_my_stop)

    sb.divider()
    api_key, _ = resolve_api_key()
    eta_key = resolve_eta_key()
    if not api_key:
        st.error("🔑 OTD API Key required. Enter your Delhi Open Transit Data API key in the sidebar or `.streamlit/secrets.toml`.")
        st.stop()

    tracker = get_tracker()

    # ---------------- Live Fragment (Self-Updating) ----------------
    def live_view() -> None:
        # 1. Ingest Data
        error_msg = None
        snapshot = None
        try:
            snapshot = fetch_feed(api_key)
        except FeedError as exc:
            error_msg = str(exc)
        except Exception as exc:
            error_msg = f"Network issue: {type(exc).__name__}"

        if snapshot is not None:
            tracker.update(snapshot)
        else:
            tracker.record_error(error_msg or "Unknown error")

        now = time.time()
        health = tracker.get_health()
        all_views = tracker.get_views(now)

        # Filter by chosen route
        views = [v for v in all_views if selected_route in ("All Routes", v["route"])]
        views.sort(key=lambda v: (v["route"], v["direction"], v["vehicle_id"]))

        # Distance calculation.
        #
        # haversine_m is a GREAT-CIRCLE (straight-line) distance - the direct
        # crow-flies gap between the bus and your stop. It is NOT the distance the
        # bus still has to drive: that would need either a routing engine (OSRM /
        # Google Directions) or the GTFS shapes.txt geometry for these routes, and
        # the full Delhi static GTFS is ~124 MB unzipped, which will not fit in a
        # free Streamlit Cloud container. Road distance in Dwarka typically runs
        # 1.3-1.6x the straight line. The UI now says "straight-line" so the number
        # is never mistaken for an ETA, and pairs it with a cheap but genuinely
        # useful signal: is the bus pointing toward your stop or away from it?
        if use_my_stop:
            for v in all_views:
                v["dist_km"] = round(haversine_m(v["lat"], v["lon"], my_lat, my_lon) / 1000, 2)
                brg_to_stop = calc_bearing(v["lat"], v["lon"], my_lat, my_lon)
                off = abs(angle_delta(v["bearing_angle"], brg_to_stop))
                if not v.get("bearing_measured") or v["state"] != "moving":
                    v["stop_trend"] = ""
                elif off <= 55.0:
                    v["stop_trend"] = "↘ approaching"
                elif off >= 125.0:
                    v["stop_trend"] = "↗ moving away"
                else:
                    v["stop_trend"] = "→ crossing"

        # 2. Header Bar
        last_time_str = fmt_ist(health["last_ok_wall"]) if health["last_ok_wall"] else "Connecting..."
        feed_info = f"{health['total_feed_vehicles']} buses in Delhi" if health['total_feed_vehicles'] else "Live Radar"
        # Be honest about latency instead of implying the map is instantaneous:
        # show how old the newest data actually is.
        if health["last_ok_wall"]:
            age_poll = max(0.0, now - health["last_ok_wall"])
            feed_info += f" · {format_duration(age_poll)} old"
        header_html = (
            f'<div class="app-header-strip">'
            f'<div class="app-brand-title">🚍 Delhi Transit Radar</div>'
            f'<div class="app-feed-meta">Updated {last_time_str} IST · {feed_info}</div>'
            f'</div>'
        )
        st.markdown(header_html, unsafe_allow_html=True)

        if health["last_error"]:
            st.warning(f"⚠️ Feed connection alert: {health['last_error']}. Showing last available data.")

        # 3. Compact 3-Pill Stats Bar
        n_move = sum(v["state"] == "moving" for v in views)
        n_stop = sum(v["state"] == "stopped" for v in views)
        stats_html = (
            f'<div class="stats-strip">'
            f'<div class="stat-pill stat-active"><span class="stat-dot dot-active"></span><span class="stat-val">{len(views)}</span><span class="stat-lbl">Active</span></div>'
            f'<div class="stat-pill stat-moving"><span class="stat-dot dot-moving"></span><span class="stat-val">{n_move}</span><span class="stat-lbl">Moving</span></div>'
            f'<div class="stat-pill stat-stopped"><span class="stat-dot dot-stopped"></span><span class="stat-val">{n_stop}</span><span class="stat-lbl">Stopped</span></div>'
            f'</div>'
        )
        st.markdown(stats_html, unsafe_allow_html=True)

        # 4. Resolve the tracked bus.
        #
        # The dropdown is gone (it ate vertical space, popped the Android
        # keyboard, and its serde silently corrupted the tracking state - see the
        # long note next to TARGET_KEY). Tracking is now driven purely by the
        # Track buttons, with `target_bus` held as ordinary session state.
        target_id = st.session_state.get(TARGET_KEY, "None")

        # Resolve against the UNFILTERED fleet. Looking it up in the
        # route-filtered list meant that merely changing "Filter Route:" made the
        # app believe the tracked bus had gone off the air.
        live_target = (
            next((v for v in all_views if v["vehicle_id"] == target_id), None)
            if target_id != "None" else None
        )

        target_info = None
        target_lost_s = 0.0
        if live_target is not None:
            target_info = live_target
            st.session_state[TRACK_SNAP_KEY] = live_target
            st.session_state[TRACK_LOST_AT_KEY] = None
        elif target_id != "None":
            # The bus missed a few polls. Real Delhi coverage drops out for a
            # minute or two all the time, so hold the lock on the last known fix
            # rather than throwing the user back to free roam. Only give up after
            # TRACK_AUTO_RELEASE_S of total silence.
            snap = st.session_state.get(TRACK_SNAP_KEY)
            if snap and snap.get("vehicle_id") == target_id:
                if st.session_state.get(TRACK_LOST_AT_KEY) is None:
                    st.session_state[TRACK_LOST_AT_KEY] = now
                target_lost_s = max(0.0, now - float(st.session_state[TRACK_LOST_AT_KEY]))
                if target_lost_s >= TRACK_AUTO_RELEASE_S:
                    stop_track()
                    target_id = "None"
                else:
                    target_info = snap
            else:
                stop_track()
                target_id = "None"

        tracking = target_info is not None
        signal_lost = tracking and live_target is None

        # 5. Telemetry HUD + compact pan-lock / stop controls
        if tracking:
            dist_txt = (
                f'<span style="color:#00E5FF;">📍 {target_info["dist_km"]} km to stop</span>'
                if (use_my_stop and "dist_km" in target_info) else ""
            )
            lost_txt = (
                f'<span class="hud-lost">📡 signal lost {format_duration(target_lost_s)}</span>'
                if signal_lost else ""
            )
            # status_short already embeds the speed for a moving bus, so putting it
            # next to the ⚡ speed tag printed "⚡ 16.0 km/h  🟢 16.0 km/h" - the same
            # number twice, eating a third of the strip on a phone. "Stopped
            # (13m 04s)" is likewise too long for a 250px column and pushed the
            # strip onto a third line, so the HUD keeps only the headline figure.
            # The tap card still shows the full, unabbreviated wording.
            state_txt = short_state(target_info)
            with st.container(key="hudrow"):
                hud_col_info, hud_col_lock, hud_col_btn = st.columns(
                    [1, 0.26, 0.17], vertical_alignment="center"
                )
                with hud_col_info:
                    hud_html = (
                        f'<div class="hud-strip">'
                        f'<div class="hud-top-line">'
                        f'<span class="route-badge" style="background:{target_info["neon_bg"]};color:{target_info["neon"]};border:1px solid {target_info["neon"]};">{target_info["route"]}</span>'
                        f'<span class="plate-num">{target_info["vehicle_id"]}</span>'
                        f'<span class="dir-sub">➔ {target_info["direction"]}</span>'
                        f'</div>'
                        f'<div class="hud-metrics-row">'
                        f'<span class="speed-tag">⚡ {target_info["speed_kmh"]} km/h</span>'
                        f'<span>{state_txt}</span>'
                        f'{dist_txt}{lost_txt}'
                        f'</div>'
                        f'</div>'
                    )
                    st.markdown(hud_html, unsafe_allow_html=True)
                with hud_col_lock:
                    # A button, not st.toggle: a toggle renders its caption as a
                    # separate label node that truncates to "🔒 Pa..." in a narrow
                    # phone column, and drags a (?) help icon along with it. A
                    # button owns its text, so it can be kept on one line.
                    locked_now = bool(st.session_state.get(PANLOCK_KEY, True))
                    st.button(
                        "🔒 Pan" if locked_now else "🔓 Pan",
                        key="pan_lock_btn",
                        help=("Map panning is LOCKED to the bus — tap to pan freely "
                              "(zoom always works)")
                        if locked_now else
                        ("Map panning is FREE — tap to re-lock the camera onto the bus"),
                        on_click=toggle_pan_lock,
                    )
                with hud_col_btn:
                    st.button("✕", key="stop_track_btn", help="Stop tracking",
                              on_click=stop_track)

        # 6. Map Viewport & Camera Controller
        # - Tracking + Pan Lock ON : camera glued to the bus; dragging disabled,
        #                            every zoom gesture still allowed.
        # - Tracking + Pan Lock OFF: bus stays tracked (HUD, trail, reticle) but
        #                            the camera is handed back to the user.
        # - Free Roam              : user's own map position is preserved and is
        #                            never reset by a refresh.
        pan_locked = bool(st.session_state.get(PANLOCK_KEY, True))

        # ---- FOCUS -----------------------------------------------------------
        # The camera's subject is the tracked bus if there is one, otherwise the
        # bus whose detail card is open. Centring a merely-tapped bus is what
        # fixes the old complaint that the info box ran off the right-hand edge
        # of the phone: if the bus is always in the middle of the viewport, a box
        # drawn directly beneath the middle is always fully on screen, whatever
        # corner of the map the bus was in when it was tapped.
        tapped_pre = st.session_state.get(TAPPED_KEY)
        focus_info = target_info
        focus_zoom = follow_zoom
        if focus_info is None and tapped_pre:
            focus_info = next((v for v in all_views if v["vehicle_id"] == tapped_pre), None)
            focus_zoom = max(TAP_ZOOM, float(getattr(st.session_state.view_state, "zoom", 0) or 0))
            focus_zoom = min(focus_zoom, 17.5)

        # Unlocking must not teleport the map. Seed the free camera with wherever
        # the locked camera currently is, so the handover is seamless.
        if st.session_state.get(PANLOCK_PREV_KEY, True) != pan_locked:
            if not pan_locked and focus_info is not None:
                st.session_state.view_state = pdk.ViewState(
                    latitude=focus_info["lat"], longitude=focus_info["lon"],
                    zoom=focus_zoom, pitch=0, bearing=0,
                )
                st.session_state.view_initialized = True
            st.session_state[PANLOCK_PREV_KEY] = pan_locked

        # The on-map callout is anchored to the centre of the viewport, so it may
        # only be drawn while Python is the authority on where the centre is.
        centred_on_focus = focus_info is not None and pan_locked

        if centred_on_focus:
            view_state = pdk.ViewState(
                latitude=focus_info["lat"],
                longitude=focus_info["lon"],
                zoom=focus_zoom,
                pitch=0,
                bearing=0,
            )
            map_view = pdk.View(
                type="MapView",
                controller={
                    "dragPan": False,
                    "dragRotate": False,
                    "scrollZoom": True,
                    "touchZoom": True,
                    "doubleClickZoom": True,
                    "keyboard": False,
                },
            )
        else:
            # Free Roam: calculate fit_view ONLY ONCE on initial load to preserve user's map scroll
            if not st.session_state.view_initialized and views:
                st.session_state.view_state = fit_view([(v["lat"], v["lon"]) for v in views], st.session_state.view_state)
                st.session_state.view_initialized = True

            view_state = st.session_state.view_state
            map_view = pdk.View(
                type="MapView",
                controller=True,
            )

        # 7. PyDeck Radar Map Layers (Continuous Rotations, Accurate Trails, Mobile Touch Hit-Targets)
        layers = []

        # Smooth WebGL transitions (slides position & heading across updates).
        # ScatterplotLayer has no getAngle attribute, so handing it a getAngle
        # transition makes deck.gl's attribute manager complain; position-only
        # transitions are used for those layers.
        layer_transitions = {
            "getPosition": {"duration": 2200, "type": "interpolation"},
        }
        icon_transitions = {
            "getPosition": {"duration": 2200, "type": "interpolation"},
            "getAngle": {"duration": 900, "type": "interpolation"},
        }

        # ---- Surveyed route overlay ------------------------------------------
        # Drawn first so every bus, trail and reticle sits on top of it.
        #
        # Colour: the line has to read as "neon" against BOTH basemaps, so it is
        # not a fixed colour - on the dark map it is white with a white halo, on
        # the light map it is near-black with a dark halo. Three stacked
        # PathLayers (wide soft halo, mid band, thin bright core) is what gives
        # it the glow; a single flat stroke looks like a raw debug line.
        # A drawn route belongs to a bus you are either inspecting or tracking.
        # Without this, dismissing the card left the line on screen with no
        # control anywhere to turn it off - the Hide button lives in the card.
        route_vid = st.session_state.get(ROUTE_KEY)
        if route_vid and route_vid not in (target_id, tapped_pre):
            st.session_state[ROUTE_KEY] = None
            route_vid = None
        route_rid = None
        route_owner = None
        if route_vid and BR is not None and ROUTES_OK:
            route_owner = next((v for v in all_views if v["vehicle_id"] == route_vid), None)
            if route_owner:
                route_rid = route_owner.get("dir_rid")
            if route_rid not in getattr(BR, "SMOOTHED", {}):
                route_rid = None

        if route_rid:
            dark_map = "Dark" in map_theme_choice
            if dark_map:
                halo, core = [255, 255, 255, 48], [255, 255, 255, 245]
                dot_fill, dot_line = [255, 255, 255, 235], [10, 14, 24, 255]
            else:
                halo, core = [10, 14, 24, 52], [10, 14, 24, 245]
                dot_fill, dot_line = [10, 14, 24, 240], [255, 255, 255, 255]

            # Two stacked strokes, not three: a soft wide halo and a bright thin
            # core are enough for the neon look, and every extra layer is work
            # the browser has to redo on each auto-refresh.
            path_data = [{"path": BR.SMOOTHED[route_rid]}]
            for i, (col, w, wmin, wmax) in enumerate(
                ((halo, 22.0, 9, 22), (core, 5.0, 2.5, 6)),
            ):
                layers.append(pdk.Layer(
                    "PathLayer",
                    id=f"route-line-{i}",
                    data=path_data,
                    get_path="path",
                    get_color=col,
                    get_width=w,
                    width_units="meters",
                    width_min_pixels=wmin,
                    width_max_pixels=wmax,
                    cap_rounded=True,
                    joint_rounded=True,
                    pickable=False,
                ))

            # Direction chevrons: a route line alone does not say which way the
            # bus travels, and these two carriageways overlap almost exactly.
            chevs = BR.CHEVRONS.get(route_rid) or []
            if chevs:
                chev_icon = CHEVRON_ICONS["light" if dark_map else "dark"]
                layers.append(pdk.Layer(
                    "IconLayer",
                    id="route-chevrons",
                    data=[{"lon": c["lon"], "lat": c["lat"],
                           "a": to_icon_angle(c["brg"]), "ic": chev_icon} for c in chevs],
                    get_icon="ic",
                    get_position="[lon, lat]",
                    get_angle="a",
                    get_size=17,
                    size_scale=1,
                    billboard=True,
                    opacity=0.9,
                    pickable=False,
                ))

            # Terminals: hollow ring where this leg starts, solid dot where it ends.
            t_start, t_end = BR.TERMINALS[route_rid]
            opp_rid = BR.DIRECTION_PAIR.get(route_rid)
            from_name = MY_ROUTES.get(opp_rid, {}).get("dir", "").replace("Towards ", "") or "Start"
            to_name = MY_ROUTES.get(route_rid, {}).get("dir", "").replace("Towards ", "") or "End"
            layers.append(pdk.Layer(
                "ScatterplotLayer",
                id="route-terminals",
                data=[{"lon": t_start[1], "lat": t_start[0], "r": 26.0, "fill": [0, 0, 0, 0]},
                      {"lon": t_end[1], "lat": t_end[0], "r": 30.0, "fill": dot_fill}],
                get_position="[lon, lat]",
                get_fill_color="fill",
                get_line_color=dot_fill,
                get_radius="r",
                radius_min_pixels=6,
                radius_max_pixels=13,
                stroked=True,
                filled=True,
                line_width_min_pixels=2,
                pickable=False,
            ))
            layers.append(pdk.Layer(
                "TextLayer",
                id="route-terminal-labels",
                data=[{"lon": t_start[1], "lat": t_start[0], "t": from_name.upper()},
                      {"lon": t_end[1], "lat": t_end[0], "t": to_name.upper()}],
                get_position="[lon, lat]",
                get_text="t",
                get_color=dot_fill,
                get_size=11,
                get_pixel_offset=[0, -20],
                get_alignment_baseline="'center'",
                get_text_anchor="'middle'",
                background=True,
                get_background_color=[11, 15, 25, 210] if dark_map else [255, 255, 255, 225],
                background_padding=[5, 2, 5, 2],
                pickable=False,
            ))

        # Accurate Movement Trail (Follows actual street trajectory, resets on jumps)
        if show_trail and target_info:
            trail_coords = tracker.get_trail(target_info["vehicle_id"])
            if len(trail_coords) >= 2:
                layers.append(pdk.Layer(
                    "PathLayer",
                    id="motion-trail",
                    data=[{"path": trail_coords}],
                    get_path="path",
                    get_color=[255, 235, 59, 230],
                    get_width=5,
                    width_min_pixels=3,
                    width_max_pixels=6,
                ))

        # The map draws the filtered fleet PLUS the tracked bus. Without this, a
        # route filter could centre the camera on a bus that was not drawn, and
        # tapping the reticle picked nothing at all.
        render_views = views
        if target_info is not None and not any(
            v["vehicle_id"] == target_info["vehicle_id"] for v in views
        ):
            render_views = views + [target_info]

        if render_views:
            df_views = pd.DataFrame(render_views)

            # Layer A: Generous Mobile Touch Hit-Target (Enables effortless click & hold on phone screen)
            layers.append(pdk.Layer(
                "ScatterplotLayer",
                id="touch-hitbox",
                data=df_views,
                get_position="[lon, lat]",
                get_fill_color=[0, 0, 0, 1],
                get_radius=30,
                radius_min_pixels=28,
                radius_max_pixels=40,
                pickable=True,
                # Streamlit turns on auto-highlight for pickable layers when
                # selections are enabled; deck.gl's default highlight is an opaque
                # navy disc that would sit on top of the bus. Replace it with a
                # soft cyan halo so a tap reads as a deliberate selection glow.
                auto_highlight=True,
                highlight_color=[0, 229, 255, 60],
                transitions=layer_transitions,
            ))

            # Layer B: Top-Down Directional Bus Icons (Rotates to every single degree: 0.0 to 360.0)
            layers.append(pdk.Layer(
                "IconLayer",
                id="bus-icons",
                data=df_views,
                get_icon="icon_spec",
                get_position="[lon, lat]",
                get_size=36,
                # deck.gl rotates icons COUNTER-clockwise, so the clockwise compass
                # bearing is pre-converted in icon_angle. Feeding the raw bearing
                # here mirrors every bus across the north-south axis.
                get_angle="icon_angle",
                size_scale=1,
                billboard=True,
                pickable=True,
                auto_highlight=True,
                highlight_color=[255, 255, 255, 70],
                transitions=icon_transitions,
            ))

            # Layer C: Floating Route Badge Above Each Bus
            layers.append(pdk.Layer(
                "TextLayer",
                id="route-labels",
                data=df_views,
                get_position="[lon, lat]",
                get_text="route_short",
                get_color=[255, 255, 255, 255],
                get_size=11,
                get_alignment_baseline="'center'",
                get_text_anchor="'middle'",
                get_pixel_offset=[0, -26],
                background=True,
                get_background_color=[11, 15, 25, 220],
                transitions=layer_transitions,
            ))

        # Target Radar Ring (Centered on tracked bus)
        if target_info:
            df_target = pd.DataFrame([{"lat": target_info["lat"], "lon": target_info["lon"]}])
            layers.append(pdk.Layer(
                "ScatterplotLayer",
                id="target-reticle",
                data=df_target,
                get_position="[lon, lat]",
                get_fill_color=[255, 235, 59, 35],
                get_line_color=[255, 235, 59, 255],
                line_width_min_pixels=3,
                get_radius=30,
                radius_min_pixels=22,
                radius_max_pixels=36,
                stroked=True,
                filled=True,
                transitions=layer_transitions,
            ))

        # My Stop Marker
        if use_my_stop:
            df_stop = pd.DataFrame([{"lat": my_lat, "lon": my_lon, "label": "📍 My Stop"}])
            layers.append(pdk.Layer(
                "ScatterplotLayer",
                id="my-stop-pin",
                data=df_stop,
                get_position="[lon, lat]",
                get_fill_color=[0, 229, 255, 220],
                get_line_color=[255, 255, 255, 255],
                line_width_min_pixels=2,
                get_radius=16,
                radius_min_pixels=10,
                radius_max_pixels=18,
                stroked=True,
                filled=True,
            ))

        # Hover tooltip (desktop pointers only - deck.gl tooltips are driven by
        # onHover, which touchscreens never fire. The tap-to-inspect panel below
        # the map is what makes this work on a phone.)
        map_tooltip = {
            "html": (
                '<div style="font-family: -apple-system, BlinkMacSystemFont, Segoe UI, Roboto, sans-serif; font-size: 13px; line-height: 1.45; color: #fff; padding: 2px;">'
                '<div style="display: flex; align-items: center; gap: 6px; margin-bottom: 4px;">'
                '<span style="background: {neon_bg}; color: {neon}; border: 1px solid {neon}; padding: 1px 6px; border-radius: 4px; font-weight: 800; font-size: 12px;">{route}</span>'
                '<span style="font-family: monospace; font-weight: 700; font-size: 13px; color: #fff;">{vehicle_id}</span>'
                '</div>'
                '<div style="color: #cbd5e1; font-size: 12px; margin-bottom: 3px;">🏁 <b>{direction}</b></div>'
                '<div style="font-weight: 700; color: #00E5FF; font-size: 12px;">⚡ {speed_kmh} km/h · {status_short}</div>'
                '<div style="color: #94a3b8; font-size: 11px; margin-top: 2px;">🧭 Heading {bearing_angle}° {heading_text} · fix {last_fix_ist}</div>'
                '</div>'
            ),
            "style": {
                "backgroundColor": "rgba(11, 15, 25, 0.96)",
                "backdropFilter": "blur(10px)",
                "border": "1px solid rgba(0, 229, 255, 0.4)",
                "borderRadius": "8px",
                "padding": "10px 14px",
                "boxShadow": "0 8px 24px rgba(0, 0, 0, 0.7)",
                "pointerEvents": "none",
                "zIndex": "999999",
            },
        }

        # Render PyDeck Map with CARTO Dark Tiles & Strict/Free Viewport Controller.
        # on_select="rerun" turns the map into a real input widget, so a finger TAP
        # (which never produces a hover event, and therefore never produced a
        # deck.gl tooltip) is reported back to Python and drives the detail panel
        # underneath. Every layer carries an explicit id, which Streamlit requires
        # for selections to stay stable across reruns.
        # The chart lives in a keyed container so the on-map callout can be
        # absolutely positioned over it further down. Streamlit lets the same
        # container be reopened later in the script, which is what makes it
        # possible to draw that callout AFTER the tap selection has been read.
        map_wrap = st.container(key="mapwrap")
        show_onmap = bool(centred_on_focus and tapped_pre and focus_info
                          and focus_info["vehicle_id"] == tapped_pre)
        with map_wrap:
            map_event = st.pydeck_chart(
                pdk.Deck(
                    layers=layers,
                    initial_view_state=view_state,
                    views=[map_view],
                    map_style=map_style_url,
                    # Suppress deck's own hover tooltip while the on-map callout
                    # is up, otherwise a tap paints two overlapping panels.
                    tooltip=None if show_onmap else map_tooltip,
                ),
                **WIDE,
                key="radar_map",
                on_select="rerun",
                selection_mode="single-object",
            )

        # ---- Tap-to-inspect: resolve whichever bus the user touched -----------
        picked_vid = None
        try:
            sel = getattr(map_event, "selection", None)
            objs = {}
            if isinstance(sel, dict):
                objs = sel.get("objects") or {}
            elif sel is not None:
                objs = getattr(sel, "objects", None) or {}
            for layer_id in ("bus-icons", "touch-hitbox"):
                rows = objs.get(layer_id) or []
                if rows:
                    picked_vid = str(rows[0].get("vehicle_id") or "").strip() or None
                    break
        except Exception:
            picked_vid = None

        # React to CHANGES in the map selection, not to its standing value.
        # The chart keeps its selection across the auto-refresh reruns, so acting
        # on the standing value would make the "Close" button useless - the card
        # would immediately reopen on the next refresh. Comparing against the
        # previous run also means tapping empty map space clears the card.
        if picked_vid != st.session_state.get("_map_sel_prev", "\x00"):
            st.session_state["_map_sel_prev"] = picked_vid
            st.session_state[TAPPED_KEY] = picked_vid
            # The viewport for THIS run was computed before the map was drawn,
            # so it is still centred wherever it was. Re-run once so the camera
            # snaps onto the bus that was just tapped and the callout underneath
            # the crosshair lines up with it. `_recentred_for` makes this fire
            # exactly once per newly tapped bus - never a loop.
            if picked_vid and st.session_state.get("_recentred_for") != picked_vid:
                st.session_state["_recentred_for"] = picked_vid
                st.session_state[PANLOCK_KEY] = True
                rerun_fragment()
            if not picked_vid:
                st.session_state["_recentred_for"] = None

        tapped_id = st.session_state.get(TAPPED_KEY)
        # Resolved against the unfiltered fleet for the same reason as the target:
        # changing the route filter must not blank out a card you just opened.
        tapped = next((v for v in all_views if v["vehicle_id"] == tapped_id), None) if tapped_id else None

        # ---- On-map callout, anchored under the centred bus -------------------
        # Only drawn when Python is authoritative about the viewport centre (the
        # camera is locked onto this very bus), because its position is computed
        # from that assumption. With panning unlocked the map can be anywhere, so
        # the callout is hidden and the panel below the map carries the detail.
        if show_onmap and tapped and tapped["vehicle_id"] == tapped_pre:
            route_on = (st.session_state.get(ROUTE_KEY) == tapped["vehicle_id"])
            tracked_on = (target_id == tapped["vehicle_id"])
            est = "" if tapped.get("bearing_measured") else " est."
            with map_wrap, st.container(key="onmapcard"):
                # The callout needs its OWN keyed container. Dropping the raw
                # markdown straight into map_wrap put it inside a Streamlit
                # stElementContainer, which carries position:relative and is
                # zero-height - so "top: 50%" resolved against nothing and the
                # box landed below the map instead of on it.
                st.markdown(
                    f'<div class="onmap-card">'
                    f'<div class="onmap-head">'
                    f'<span class="route-badge" style="background:{tapped["neon_bg"]};'
                    f'color:{tapped["neon"]};border:1px solid {tapped["neon"]};">{tapped["route"]}</span>'
                    f'<span class="onmap-plate">{tapped["vehicle_id"]}</span>'
                    f'</div>'
                    f'<div class="onmap-dir" style="color:{tapped["neon"]};">🏁 {tapped["direction"]}</div>'
                    f'<div class="onmap-metrics">⚡ {tapped["speed_kmh"]} km/h · {short_state(tapped)}</div>'
                    f'<div class="onmap-sub">🧭 {tapped["bearing_angle"]}° {tapped["heading_text"]}{est}'
                    f' · fix {tapped["last_fix_ist"]}</div>'
                    f'</div>',
                    unsafe_allow_html=True,
                )
            with map_wrap:
                st.button(
                    "🎯 Tracking" if tracked_on else "🎯 Track",
                    key="map_track_btn",
                    help="Stop tracking this bus" if tracked_on else "Lock the camera on this bus",
                    on_click=toggle_track, args=(tapped["vehicle_id"],),
                )
                st.button(
                    "✕",
                    key="map_close_btn",
                    help="Close",
                    on_click=clear_tapped,
                )
                st.button(
                    "🛣 Route" if not route_on else "🛣 Hide",
                    key="map_route_btn",
                    help="Hide the route line" if route_on
                         else f"Show the road this bus drives: {tapped['direction']}",
                    disabled=not (ROUTES_OK and tapped.get("dir_rid")),
                    on_click=toggle_route, args=(tapped["vehicle_id"],),
                )

        if tapped:
            dist_line = ""
            if use_my_stop and "dist_km" in tapped:
                trend = tapped.get("stop_trend", "")
                trend_html = f'<span class="tap-trend">{trend}</span>' if trend else ""
                dist_line = (
                    f'<div class="tap-row">'
                    f'<span class="tap-k">Straight-line to my stop</span>'
                    f'<span class="tap-v">{tapped["dist_km"]} km {trend_html}</span></div>'
                )

            # Say so when the arrow is still a route-direction guess rather than a
            # heading confirmed by movement. The live OTD feed carries no bearing
            # field whatsoever, so this is the normal state for a bus that has not
            # moved since it was first seen.
            if tapped.get("bearing_measured"):
                heading_v = f'{tapped["bearing_angle"]}° {tapped["heading_text"]}'
            else:
                heading_v = f'{tapped["bearing_angle"]}° {tapped["heading_text"]} <span class="tap-est">est.</span>'

            is_tracked = (target_id == tapped["vehicle_id"])
            route_shown = (st.session_state.get(ROUTE_KEY) == tapped["vehicle_id"])

            # Live arrival times for THIS bus only. Cached for ETA_TTL_S, so an
            # open card costs at most one request per 20 s no matter how often
            # the map rerenders. Any failure returns None and the card simply
            # renders without the block, exactly as it did before.
            eta_html = ""
            if eta_key:
                eta_html = eta_rows_html(
                    fetch_bus_eta(tapped["vehicle_id"], eta_key), tapped["neon"])
            dir_row = ""
            if tapped.get("dir_source") == "road":
                dir_row = ('<div class="tap-row"><span class="tap-k">Direction confirmed by</span>'
                           '<span class="tap-v">🛣 road match</span></div>')
            elif ROUTES_OK:
                dir_row = ('<div class="tap-row"><span class="tap-k">Direction confirmed by</span>'
                           '<span class="tap-v">📡 feed <span class="tap-est">unconfirmed</span></span></div>')
            with st.container(key="tapcard"):
                st.markdown(
                    f'<div class="tap-card" style="border-color:{tapped["neon"]}55;">'
                    f'<div class="tap-head">'
                    f'<span class="route-badge" style="background:{tapped["neon_bg"]};color:{tapped["neon"]};border:1px solid {tapped["neon"]};">{tapped["route"]}</span>'
                    f'<span class="plate-num">{tapped["vehicle_id"]}</span>'
                    f'</div>'
                    f'<div class="tap-dir" style="color:{tapped["neon"]};">➔ {tapped["direction"]}</div>'
                    f'<div class="tap-grid">'
                    f'<div class="tap-row"><span class="tap-k">Route number</span><span class="tap-v">{tapped["route_short"]}</span></div>'
                    f'<div class="tap-row"><span class="tap-k">Bus number</span><span class="tap-v">{tapped["vehicle_id"]}</span></div>'
                    f'<div class="tap-row"><span class="tap-k">Status</span><span class="tap-v">{tapped["status_text"]}</span></div>'
                    f'<div class="tap-row"><span class="tap-k">Speed</span><span class="tap-v">{tapped["speed_kmh"]} km/h</span></div>'
                    f'<div class="tap-row"><span class="tap-k">Heading</span><span class="tap-v">{heading_v}</span></div>'
                    f'<div class="tap-row"><span class="tap-k">Last GPS fix</span><span class="tap-v">{tapped["last_fix_ist"]} IST · {tapped["age_text"]}</span></div>'
                    f'{dir_row}'
                    f'{dist_line}'
                    f'{eta_html}'
                    f'</div></div>',
                    unsafe_allow_html=True,
                )
                # Both controls are absolutely positioned into the card's empty
                # top-right corner by CSS, so they cost no extra vertical space.
                # on_click runs BEFORE the rerun and neither callback touches
                # TAPPED_KEY, so pressing Track leaves this card exactly where it
                # is - only an actual tap on empty map space dismisses it.
                st.button(
                    "🎯 Tracking" if is_tracked else "🎯 Track",
                    key="tap_track_btn",
                    help="Stop tracking this bus" if is_tracked else "Lock the camera on this bus",
                    on_click=toggle_track,
                    args=(tapped["vehicle_id"],),
                )
                st.button(
                    "🛣 Hide" if route_shown else "🛣 Route",
                    key="tap_route_btn",
                    help="Hide the route line" if route_shown
                         else f"Show the exact road this bus drives: {tapped['direction']}",
                    disabled=not (ROUTES_OK and tapped.get("dir_rid")),
                    on_click=toggle_route,
                    args=(tapped["vehicle_id"],),
                )
                st.button("✕", key="tap_close_btn", help="Close", on_click=clear_tapped)
                # Same state as the HUD's pan button, reachable while a card is
                # open but nothing is being tracked (the HUD is hidden then).
                st.button(
                    "🔒" if pan_locked else "🔓",
                    key="tap_pan_btn",
                    help=("Map is locked on this bus - tap to pan freely"
                          if pan_locked else
                          "Map panning is free - tap to re-centre and lock onto this bus"),
                    on_click=toggle_pan_lock,
                )
        elif tapped_id:
            # Bus was tapped but has since dropped off the feed entirely.
            st.caption(f"ℹ️ Bus {tapped_id} is no longer reporting.")

        # 7b. Live arrivals board for the chosen stop.
        #
        # Only rendered when the user has actually picked an official stop AND
        # an ETA key is configured, so it costs nothing - no widget, no request,
        # no vertical space - for anyone not using it.
        if sel_stop is not None and eta_key:
            board = fetch_stop_arrivals(sel_stop["id"], eta_key)
            title = html.escape(board["stop_name"] if board and board.get("stop_name")
                                else sel_stop["name"])
            st.markdown(f"### 🚏 Arrivals at {title}")
            if not board:
                st.caption("No arrivals predicted for this stop right now. "
                           "The ETA service does not index every stop or every bus.")
            else:
                cells = []
                for r in board["rows"][:8]:
                    rt = html.escape(r["route"])[:14]
                    # Highlight the services this app actually tracks.
                    colour = "#00FF66" if is_tracked_route(r["route"]) else "#94a3b8"
                    mins = r["eta_min"]
                    when = ("arriving" if mins < 0.75
                            else "1 min" if mins < 1.5 else f"{int(round(mins))} min")
                    plate = html.escape(r["vehicle_id"])[:12]
                    cells.append(
                        f'<div class="arr-row">'
                        f'<span class="arr-route" style="color:{colour};border-color:{colour}55;">{rt}</span>'
                        f'<span class="arr-plate">{plate}</span>'
                        f'<span class="arr-eta" style="color:{colour};">{when}</span>'
                        f"</div>")
                st.markdown(f'<div class="arr-board">{"".join(cells)}</div>',
                            unsafe_allow_html=True)
                st.caption("Green = a service this radar tracks. Predictions come from "
                           "the Transport Stack ETA Calculator, which runs a few minutes "
                           "behind the live map.")

        # 8. High-Density Active Fleet List (Compact, 1-tap track)
        #
        # Compaction is done three ways, all in CSS so not one colour changes:
        #   1. the row's horizontal block is forced to flex-wrap:nowrap, so the
        #      Track button stays on the SAME line on a phone instead of being
        #      stacked underneath (that stacking is what doubled the height of
        #      every entry and caused the endless scrolling);
        #   2. the metadata line itself is nowrap + ellipsis, so a long
        #      destination truncates instead of wrapping to a second line;
        #   3. once the list is long it goes inside a fixed-height scroll pane,
        #      so the fleet never pushes the rest of the page off the screen.
        st.markdown(f"### 🚍 Active Fleet ({len(views)} Live Buses)")
        if views:
            fleet_box = (
                st.container(height=340, key="fleetlist")
                if len(views) > 5 else st.container(key="fleetlist")
            )
            with fleet_box:
                for b in views:
                    is_this_tracked = (b["vehicle_id"] == target_id)
                    card_active_class = "is-active-target" if is_this_tracked else ""
                    pill_class = f"pill-{b['state']}"

                    dist_text = f"<span style='color:#00E5FF; font-weight:700; font-size:0.75rem;'>📍 {b['dist_km']} km</span>" if (use_my_stop and "dist_km" in b) else ""

                    # "Towards Kapashera Border" truncates to a useless "Towa..."
                    # in the width a phone can spare. Dropping the redundant
                    # "Towards " prefix (the ➔ already says it) buys 8 characters
                    # and turns it into "Kapashera Bo...", which is actually readable.
                    short_dir = b["direction"]
                    if short_dir.startswith("Towards "):
                        short_dir = short_dir[len("Towards "):]

                    col_row_info, col_row_btn = st.columns([1, 0.3], vertical_alignment="center")
                    with col_row_info:
                        row_html = (
                            f'<div class="fleet-row-card {card_active_class}">'
                            f'<div class="fleet-meta-left">'
                            f'<span class="route-badge" style="background:{b["neon_bg"]};color:{b["neon"]};border:1px solid {b["neon"]};">{b["route"]}</span>'
                            f'<span class="plate-num">{b["vehicle_id"]}</span>'
                            f'<span class="fleet-status-pill {pill_class}">{b["status_short"]}</span>'
                            f'<span class="dir-sub">➔ {short_dir}</span>'
                            f'{dist_text}'
                            f'</div>'
                            f'</div>'
                        )
                        st.markdown(row_html, unsafe_allow_html=True)

                    with col_row_btn:
                        st.button(
                            "🔒" if is_this_tracked else "🎯",
                            key=f"btn_track_{b['vehicle_id']}",
                            help="Stop tracking" if is_this_tracked else f"Track {b['vehicle_id']}",
                            on_click=toggle_track,
                            args=(b["vehicle_id"],),
                        )
        else:
            st.info("No active buses detected on selected route right now.")

    # ---------------- Fragment Execution ----------------
    fragment = getattr(st, "fragment", None) or getattr(st, "experimental_fragment", None)
    if fragment is not None:
        fragment(run_every=refresh_rate if auto_refresh else None)(live_view)()
    else:
        live_view()
        if auto_refresh:
            time.sleep(refresh_rate)
            st.rerun()


if __name__ == "__main__":
    main()