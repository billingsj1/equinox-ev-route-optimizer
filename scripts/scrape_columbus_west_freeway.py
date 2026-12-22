"""
Scrape Columbus I-70 West Freeway & Downtown Split (EB & WB) via Google Maps Routes API.
Covers all 16 date profiles (Mon/Wed/Fri/Sat/Sun baselines + 11 holiday dates)
and all 23 hourly/half-hourly intervals consistent with data/bottleneck_speeds_db.json.

Updates:
  - data/bottleneck_speeds_db.json
  - public/data/bottleneck_speeds_db.json
"""

import concurrent.futures
import datetime
import json
import os
import sys
import time
import urllib.error
import urllib.request


def load_key():
    if os.path.exists(".env"):
        with open(".env", "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line.startswith("GOOGLEMAPS_API_KEY="):
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
    return os.environ.get("GOOGLEMAPS_API_KEY")


API_KEY = load_key()
if not API_KEY:
    print("ERROR: GOOGLEMAPS_API_KEY not found in .env or environment")
    sys.exit(1)

CORRIDORS = [
    {
        "id": "columbus_i70_west_freeway_east",
        "name": "I-70 East (West Freeway / West High to Downtown Split & East Freeway)",
        "start": [39.94852, -83.02875],
        "end": [39.95311, -82.95175],
    },
    {
        "id": "columbus_i70_west_freeway_west",
        "name": "I-70 West (East Freeway & Downtown Split to West Freeway / West High)",
        "start": [39.95341, -82.95175],
        "end": [39.94882, -83.02875],
    },
]

# All 16 date profiles matching bottleneck_speeds_db.json.
# Future EST (UTC-5) dates are used since Google Routes API requires future departureTime.
DATES = [
    {"key": "baseline_mon", "date": "2027-01-11", "desc": "Normal Monday"},
    {"key": "baseline_wed", "date": "2027-01-13", "desc": "Normal Wednesday (Midweek)"},
    {"key": "baseline_fri", "date": "2027-01-15", "desc": "Normal Friday (Weekend Getaway)"},
    {"key": "baseline_sat", "date": "2027-01-16", "desc": "Normal Saturday"},
    {"key": "baseline_sun", "date": "2027-01-17", "desc": "Normal Sunday (Return Travel)"},
    {"key": "thanksgiving_eve", "date": "2027-11-24", "desc": "Thanksgiving Eve (Peak Outbound Getaway)"},
    {"key": "thanksgiving_day", "date": "2027-11-25", "desc": "Thanksgiving Day (Commuter Lull)"},
    {"key": "black_friday", "date": "2027-11-26", "desc": "Black Friday (Retail & Travel Surge)"},
    {"key": "thanksgiving_sun_return", "date": "2027-11-28", "desc": "Post-Thanksgiving Sunday Return"},
    {"key": "pre_xmas_getaway", "date": "2026-12-23", "desc": "Pre-Christmas Travel Surge"},
    {"key": "xmas_eve", "date": "2026-12-24", "desc": "Christmas Eve"},
    {"key": "xmas_day", "date": "2026-12-25", "desc": "Christmas Day (Holiday Free-Flow)"},
    {"key": "day_after_xmas", "date": "2026-12-26", "desc": "Dec 26 Post-Christmas Travel"},
    {"key": "new_years_eve", "date": "2026-12-31", "desc": "New Year's Eve"},
    {"key": "new_years_day", "date": "2027-01-01", "desc": "New Year's Day (Free-Flow)"},
    {"key": "post_holiday_sun_return", "date": "2027-01-03", "desc": "Post-Holiday Sunday Return"},
]

HOURS = [3, 6, 6.5, 7, 7.5, 8, 8.5, 9, 10, 11, 12, 13, 14, 15, 15.5, 16, 16.5, 17, 17.5, 18, 19, 20, 23]


def to_utc_iso(date_str, hour_val):
    """Convert EST (UTC-5) local date + hour_val to UTC ISO string."""
    y, m, d = [int(x) for x in date_str.split("-")]
    hr = int(hour_val)
    mn = 30 if (hour_val % 1.0) >= 0.4 else 0
    local_dt = datetime.datetime(y, m, d, hr, mn, 0)
    utc_dt = local_dt + datetime.timedelta(hours=5)
    return utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def query_google_route(start_lat, start_lon, end_lat, end_lon, dt_iso_utc):
    url = "https://routes.googleapis.com/directions/v2:computeRoutes"
    payload = {
        "origin": {"location": {"latLng": {"latitude": start_lat, "longitude": start_lon}}},
        "destination": {"location": {"latLng": {"latitude": end_lat, "longitude": end_lon}}},
        "travelMode": "DRIVE",
        "routingPreference": "TRAFFIC_AWARE_OPTIMAL",
        "departureTime": dt_iso_utc,
        "trafficModel": "BEST_GUESS",
    }
    headers = {
        "Content-Type": "application/json",
        "X-Goog-Api-Key": API_KEY,
        "X-Goog-FieldMask": "routes.duration,routes.staticDuration,routes.distanceMeters",
    }
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers)

    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                routes = data.get("routes")
                if not routes:
                    return None
                r = routes[0]
                dist_m = r.get("distanceMeters", 0)
                dur_sec = float(r.get("duration", "0s").rstrip("s"))
                stat_sec = float(r.get("staticDuration", "0s").rstrip("s"))

                dist_mi = dist_m / 1609.34
                traffic_mph = (dist_mi / (dur_sec / 3600.0)) if dur_sec > 0 else 0.0
                free_flow_mph = (dist_mi / (stat_sec / 3600.0)) if stat_sec > 0 else 0.0
                delay_mins = max(0.0, (dur_sec - stat_sec) / 60.0)
                delay_ratio = (dur_sec / stat_sec) if stat_sec > 0 else 1.0

                return {
                    "distance_miles": round(dist_mi, 2),
                    "duration_seconds": int(round(dur_sec)),
                    "static_seconds": int(round(stat_sec)),
                    "free_flow_mph": round(free_flow_mph, 1),
                    "traffic_mph": round(traffic_mph, 1),
                    "delay_minutes": round(delay_mins, 1),
                    "delay_ratio": round(delay_ratio, 3),
                }
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read().decode("utf-8")[:200]
            except Exception:
                pass
            if e.code == 429 or e.code >= 500:
                time.sleep(1.5 * (attempt + 1))
            else:
                print(f"  HTTP {e.code} for {dt_iso_utc}: {body}")
                return None
        except Exception as e:
            time.sleep(1.0 * (attempt + 1))
            if attempt == 3:
                print(f"  Error for {dt_iso_utc}: {e}")
                return None
    return None


def main():
    t0 = time.time()
    tasks = []
    for c in CORRIDORS:
        for d in DATES:
            for h in HOURS:
                tasks.append((c, d, h))

    print(f"Starting Google Routes scrape: {len(CORRIDORS)} corridors x {len(DATES)} dates x {len(HOURS)} hours = {len(tasks)} calls...")

    results = {}
    for c in CORRIDORS:
        results[c["id"]] = {
            "id": c["id"],
            "name": c["name"],
            "start": c["start"],
            "end": c["end"],
            "dates": {
                d["key"]: {
                    "date": d["date"],
                    "desc": d["desc"],
                    "hours": {},
                }
                for d in DATES
            },
        }

    def run_one(task):
        c, d, h = task
        dt_utc = to_utc_iso(d["date"], h)
        res = query_google_route(c["start"][0], c["start"][1], c["end"][0], c["end"][1], dt_utc)
        return (c["id"], d["key"], str(h), res)

    completed = 0
    failed = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        for cid, dkey, hstr, res in ex.map(run_one, tasks):
            completed += 1
            if res is not None:
                results[cid]["dates"][dkey]["hours"][hstr] = res
            else:
                failed += 1
            if completed % 100 == 0 or completed == len(tasks):
                print(f"  Progress: {completed}/{len(tasks)} (failed={failed}, elapsed={time.time()-t0:.1f}s)")

    if failed > 0:
        print(f"WARNING: {failed} API calls failed!")

    db_path = "data/bottleneck_speeds_db.json"
    pub_path = "public/data/bottleneck_speeds_db.json"
    with open(db_path, "r", encoding="utf-8") as f:
        db = json.load(f)

    for cid, cdata in results.items():
        existing = db["corridors"].get(cid)
        if not existing:
            db["corridors"][cid] = cdata
            continue
        existing["name"] = cdata["name"]
        existing["start"] = cdata["start"]
        existing["end"] = cdata["end"]
        existing.setdefault("dates", {})
        for dkey, dval in cdata["dates"].items():
            existing_date = existing["dates"].setdefault(
                dkey, {"date": dval["date"], "desc": dval["desc"], "hours": {}}
            )
            existing_date["date"] = dval["date"]
            existing_date["desc"] = dval["desc"]
            existing_date.setdefault("hours", {})
            for hstr, hval in dval["hours"].items():
                existing_date["hours"][hstr] = hval

    db["metadata"]["corridor_count"] = len(db["corridors"])
    db["metadata"]["last_updated"] = datetime.datetime.now(datetime.timezone.utc).isoformat()

    for p in (db_path, pub_path):
        with open(p, "w", encoding="utf-8") as f:
            json.dump(db, f, indent=2)
        print(f"Updated {p} (total corridors: {len(db['corridors'])})")

    print(f"Done in {time.time()-t0:.1f}s.")


if __name__ == "__main__":
    main()
