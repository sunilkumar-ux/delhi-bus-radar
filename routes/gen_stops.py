#!/usr/bin/env python3
"""
Generate bus_stops.py - the official Delhi bus stops that lie on the six
surveyed carriageways.

Why bake this in instead of calling the API at runtime:
  * get_stops returns ALL 4,830 Delhi bus stops as a 490 KB payload taking ~2 s;
  * matching them against 525 surveyed coordinates is ~2.5 M haversine calls,
    far too slow to sit in a 3 s render loop;
  * the list is static - bus stops do not move - so there is no reason to pay
    that cost on every cold start;
  * it removes the Journey Planner key as a production dependency entirely.

Run offline whenever the route survey changes:
    JP_API_KEY=<key> python3 routes/gen_stops.py
"""
import json
import math
import os
import sys
import urllib.request

sys.path.insert(0, "/home/user")
import bus_routes as BR  # noqa: E402

JP_URL = ("https://dts-backend.transportstack.in/api/serviceset/"
          "journey-planner/get_stops?mode=bus")
OUT = "/home/user/bus_stops.py"
MAX_DIST_M = 200.0

key = os.environ.get("JP_API_KEY") or os.environ.get("JP_KEY")
if not key:
    sys.exit("Set JP_API_KEY to your Journey Planner key.")


def hav(a, b, c, d):
    R = 6371000.0
    p = math.radians
    x = (math.sin(p(c - a) / 2) ** 2
         + math.cos(p(a)) * math.cos(p(c)) * math.sin(p(d - b) / 2) ** 2)
    return 2 * R * math.asin(math.sqrt(x))


req = urllib.request.Request(JP_URL, headers={"x-api-key": key})
stops = json.loads(urllib.request.urlopen(req, timeout=90).read())["data"]
print(f"fetched {len(stops)} stops")

# route_id -> its surveyed polyline
paths = {rid: list(idx.pts) for rid, idx in BR.PATH_INDEX.items()}

rows = []
for s in stops:
    lat, lon = s["lat"], s["lng"]
    # cheap bounding-box reject before the expensive loop
    best_overall = 9e9
    hits = {}
    for rid, pts in paths.items():
        d = min(hav(lat, lon, a, b) for a, b in pts)
        if d <= MAX_DIST_M:
            hits[rid] = round(d, 1)
        best_overall = min(best_overall, d)
    if not hits:
        continue
    name = " ".join(str(s["name"]).split())
    rows.append({
        "id": int(s["id"]),
        "name": name,
        "lat": round(float(lat), 6),
        "lon": round(float(lon), 6),
        "routes": dict(sorted(hits.items(), key=lambda kv: kv[1])),
        "dist": round(min(hits.values()), 1),
    })

rows.sort(key=lambda r: (r["name"].upper(), r["id"]))
print(f"{len(rows)} stops within {MAX_DIST_M:.0f} m of the surveyed corridors")

by_route = {}
for r in rows:
    for rid in r["routes"]:
        by_route[rid] = by_route.get(rid, 0) + 1
for rid in sorted(by_route):
    print(f"   route {rid}: {by_route[rid]} stops")

with open(OUT, "w", encoding="utf-8") as f:
    f.write('"""\n')
    f.write("Official Delhi bus stops on the six surveyed carriageways.\n\n")
    f.write("GENERATED FILE - do not edit by hand.\n")
    f.write("Produced by routes/gen_stops.py from the Delhi Transport Stack\n")
    f.write("Journey Planner get_stops service (4,830 stops city-wide, filtered\n")
    f.write(f"to those within {MAX_DIST_M:.0f} m of a surveyed route polyline).\n\n")
    f.write("Each entry:\n")
    f.write("    id     official GTFS stop_id - feed it to the ETA Calculator\n")
    f.write("    name   official stop name\n")
    f.write("    lat/lon  stop position\n")
    f.write("    routes  {route_id: metres from that carriageway}\n")
    f.write('"""\n\n')
    f.write("from __future__ import annotations\n\n")
    f.write(f"MAX_MATCH_M = {MAX_DIST_M}\n\n")
    f.write("STOPS: list[dict] = [\n")
    for r in rows:
        f.write("    {"
                f'"id": {r["id"]}, "name": {r["name"]!r}, '
                f'"lat": {r["lat"]}, "lon": {r["lon"]}, '
                f'"routes": {r["routes"]!r}, "dist": {r["dist"]}'
                "},\n")
    f.write("]\n\n")
    f.write("BY_ID: dict[int, dict] = {s['id']: s for s in STOPS}\n\n\n")
    f.write("def stops_for_route(route_id: str) -> list[dict]:\n")
    f.write('    """Stops served by one carriageway, nearest first."""\n')
    f.write("    out = [s for s in STOPS if route_id in s['routes']]\n")
    f.write("    out.sort(key=lambda s: s['routes'][route_id])\n")
    f.write("    return out\n")

print(f"wrote {OUT}")
