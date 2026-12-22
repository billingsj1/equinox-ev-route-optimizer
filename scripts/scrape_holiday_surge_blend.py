"""
Scrape Google Maps Routes API (TRAFFIC_AWARE_OPTIMAL, PESSIMISTIC) across all 58 corridors
for 3 surge day-of-week profiles (Wed, Fri, Sun) x 23 hours = 4,002 calls,
then blend in travel-time (duration) space with existing BEST_GUESS speeds
using empirical time-of-day weights (0% overnight/AM, 20% midday 10a-2p,
30% peak afternoon 3p-6p, 15% 7p; scaled by 0.35x on free-flow rural corridors)
for the 5 pre-/post-holiday travel surge profiles:
  - pre_xmas_getaway (Wed)
  - thanksgiving_eve (Wed)
  - black_friday (Fri)
  - thanksgiving_sun_return (Sun)
  - post_holiday_sun_return (Sun)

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

# 3 unique future EST (UTC-5) dates representing Wed, Fri, Sun surge days
SURGE_DAY_QUERIES = {
    "wed": {
        "date": "2026-12-23",
        "target_keys": ["pre_xmas_getaway", "thanksgiving_eve"],
    },
    "fri": {
        "date": "2027-01-15",
        "target_keys": ["black_friday"],
    },
    "sun": {
        "date": "2027-01-03",
        "target_keys": ["thanksgiving_sun_return", "post_holiday_sun_return"],
    },
}

HOURS = [3, 6, 6.5, 7, 7.5, 8, 8.5, 9, 10, 11, 12, 13, 14, 15, 15.5, 16, 16.5, 17, 17.5, 18, 19, 20, 23]


def to_utc_iso(date_str, hour_val):
    y, m, d = [int(x) for x in date_str.split("-")]
    hr = int(hour_val)
    mn = 30 if (hour_val % 1.0) >= 0.4 else 0
    local_dt = datetime.datetime(y, m, d, hr, mn, 0)
    utc_dt = local_dt + datetime.timedelta(hours=5)
    return utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def query_pessimistic(start_lat, start_lon, end_lat, end_lon, dt_iso_utc):
    url = "https://routes.googleapis.com/directions/v2:computeRoutes"
    payload = {
        "origin": {"location": {"latLng": {"latitude": start_lat, "longitude": start_lon}}},
        "destination": {"location": {"latLng": {"latitude": end_lat, "longitude": end_lon}}},
        "travelMode": "DRIVE",
        "routingPreference": "TRAFFIC_AWARE_OPTIMAL",
        "departureTime": dt_iso_utc,
        "trafficModel": "PESSIMISTIC",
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
                spd = (dist_mi / (dur_sec / 3600.0)) if dur_sec > 0 else 0.0
                return {
                    "distance_miles": round(dist_mi, 2),
                    "duration_seconds": int(round(dur_sec)),
                    "static_seconds": int(round(stat_sec)),
                    "pessimistic_mph": round(spd, 1),
                }
        except urllib.error.HTTPError as e:
            if e.code == 429 or e.code >= 500:
                time.sleep(1.5 * (attempt + 1))
            else:
                body = ""
                try:
                    body = e.read().decode("utf-8")[:160]
                except Exception:
                    pass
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
    db_path = "data/bottleneck_speeds_db.json"
    pub_path = "public/data/bottleneck_speeds_db.json"
    cache_path = ".scratch/pessimistic_surge_cache.json"
    os.makedirs(".scratch", exist_ok=True)

    with open(db_path, "r", encoding="utf-8") as f:
        db = json.load(f)

    cache = {}
    if os.path.exists(cache_path):
        try:
            with open(cache_path, "r", encoding="utf-8") as f:
                cache = json.load(f)
        except Exception:
            cache = {}

    corridors = list(db["corridors"].values())
    tasks = []
    for c in corridors:
        cid = c["id"]
        for dtag, dinfo in SURGE_DAY_QUERIES.items():
            for h in HOURS:
                ck = f"{cid}|{dtag}|{h}"
                if ck not in cache:
                    tasks.append((cid, c["start"], c["end"], dtag, dinfo["date"], h, ck))

    total_expected = len(corridors) * len(SURGE_DAY_QUERIES) * len(HOURS)
    print(f"Total slots: {total_expected} | Cached: {total_expected - len(tasks)} | To query: {len(tasks)}")

    def run_one(task):
        cid, start, end, dtag, date_str, h, ck = task
        dt_utc = to_utc_iso(date_str, h)
        res = query_pessimistic(start[0], start[1], end[0], end[1], dt_utc)
        return ck, res

    completed = 0
    failed = 0
    if tasks:
        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as ex:
            for ck, res in ex.map(run_one, tasks):
                completed += 1
                if res is not None:
                    cache[ck] = res
                else:
                    failed += 1
                if completed % 250 == 0 or completed == len(tasks):
                    with open(cache_path, "w", encoding="utf-8") as f:
                        json.dump(cache, f)
                    print(f"  Progress: {completed}/{len(tasks)} (failed={failed}, elapsed={time.time()-t0:.1f}s)")

    # Time-of-day empirical blend weights (w = fraction toward PESSIMISTIC in duration space),
    # calibrated against Google's real holiday overrides (xmas_eve vs baseline_wed):
    #   - Overnight & morning commuter window (3a, 6a-9a, 8p-11p): 0.00 (pure BEST_GUESS)
    #   - Midday getaway build-up (10a-2p):                        0.20
    #   - Peak afternoon getaway (3p-6p incl. half-hours):         0.30
    #   - Early evening taper (7p):                                0.15
    # Rural / free-flow corridors (daily peak BEST_GUESS delay_ratio <= 1.08) scale w by 0.35x
    # so crash/weather outliers in PESSIMISTIC don't artificially slow open rural interstates.
    def get_hour_weight(h_val):
        if 10.0 <= h_val <= 14.5:
            return 0.20
        if 15.0 <= h_val <= 18.5:
            return 0.30
        if 19.0 <= h_val < 20.0:
            return 0.15
        return 0.0

    blended_count = 0
    for c in corridors:
        cid = c["id"]
        dates_map = c.get("dates", {})
        # Measure corridor's empirical peak congestion in baseline BEST_GUESS
        peak_delay_ratio = 1.0
        for bk in ("baseline_mon", "baseline_wed", "baseline_fri", "baseline_sun"):
            for hv in dates_map.get(bk, {}).get("hours", {}).values():
                dr = hv.get("delay_ratio", 1.0)
                if dr > peak_delay_ratio:
                    peak_delay_ratio = dr
        corridor_scale = 1.0 if peak_delay_ratio > 1.08 else 0.35

        for dtag, dinfo in SURGE_DAY_QUERIES.items():
            for tkey in dinfo["target_keys"]:
                if tkey not in dates_map:
                    continue
                hours_map = dates_map[tkey].get("hours", {})
                for h in HOURS:
                    hstr = str(h)
                    if hstr not in hours_map:
                        continue
                    ck = f"{cid}|{dtag}|{h}"
                    pess = cache.get(ck)
                    if not pess or pess.get("pessimistic_mph", 0) <= 0:
                        continue

                    entry = hours_map[hstr]
                    dist_mi = entry["distance_miles"]
                    dur_bg = entry.get("best_guess_duration_seconds", entry["duration_seconds"])
                    bg_mph = entry.get("best_guess_mph", entry["traffic_mph"])
                    stat_sec = entry["static_seconds"]

                    pess_mph = pess["pessimistic_mph"]
                    dur_pess_norm = (dist_mi / max(1.0, pess_mph)) * 3600.0
                    eff_pess_dur = max(dur_bg, dur_pess_norm)

                    w = get_hour_weight(float(h)) * corridor_scale
                    blended_dur = int(round((1.0 - w) * dur_bg + w * eff_pess_dur))

                    blended_mph = round((dist_mi / (blended_dur / 3600.0)), 1) if blended_dur > 0 else bg_mph
                    blended_delay = round(max(0.0, (blended_dur - stat_sec) / 60.0), 1)
                    blended_ratio = round(blended_dur / max(1, stat_sec), 3)

                    entry["best_guess_mph"] = bg_mph
                    entry["best_guess_duration_seconds"] = dur_bg
                    entry["pessimistic_mph"] = pess_mph
                    entry["blend_weight"] = round(w, 3)
                    entry["duration_seconds"] = blended_dur
                    entry["traffic_mph"] = blended_mph
                    entry["delay_minutes"] = blended_delay
                    entry["delay_ratio"] = blended_ratio
                    entry["model"] = "EMPIRICAL_TOD_BEST_GUESS_PESSIMISTIC"
                    blended_count += 1

    db["metadata"]["surge_blend_note"] = (
        "pre_xmas_getaway, thanksgiving_eve, black_friday, thanksgiving_sun_return, "
        "and post_holiday_sun_return blended in duration space from Google Routes "
        "BEST_GUESS + PESSIMISTIC using time-of-day weights (0% overnight/AM, 20% midday 10a-2p, "
        "30% peak afternoon 3p-6p, 15% 7p) scaled by 0.35x on free-flow rural corridors."
    )
    db["metadata"]["last_updated"] = datetime.datetime.now(datetime.timezone.utc).isoformat()

    for p in (db_path, pub_path):
        with open(p, "w", encoding="utf-8") as f:
            json.dump(db, f, indent=2)
        print(f"Updated {p} (blended entries: {blended_count})")

    print(f"Done in {time.time()-t0:.1f}s (failed={failed}).")


if __name__ == "__main__":
    main()
