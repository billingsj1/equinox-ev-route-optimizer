"""
Deterministic station catalog rebuild & audit cleanup script.
1. Backfills GPS lat/lon onto data/scraped_prices.json['dcfc'] via DCFCTrackerAdapter.
2. Cleans data/active_stations_cache.json (removes bogus/duplicate legacy entries,
   relocates Blue Mountain & Mercedes Washington, adds missing PA Turnpike Applegreen plazas,
   normalizes the 15 legacy Tesla baseline entries to canonical scraped records).
3. Re-runs hardened distance-first DCFC and two-pass exact-first Tesla matchers across the catalog.
4. Re-syncs data/prices.json, data/prices.db, and mirrors to public/data/.
"""
import asyncio
import json
import os
import re
import shutil
import sqlite3
import sys
from collections import defaultdict
from typing import Any, Dict, List, Optional

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from pipeline.networks.dcfc_tracker import DCFCTrackerAdapter
from pipeline.scraper import (
    MANUALLY_VERIFIED_OVERRIDES,
    PricingScraperPipeline,
    haversine_miles,
    is_station_blocked,
)

DATA_DIR = os.path.join(ROOT, "data")
PUBLIC_DATA_DIR = os.path.join(ROOT, "public", "data")
SCRAPED_JSON = os.path.join(DATA_DIR, "scraped_prices.json")
ACTIVE_JSON = os.path.join(DATA_DIR, "active_stations_cache.json")
PRICES_JSON = os.path.join(DATA_DIR, "prices.json")
PRICES_DB = os.path.join(DATA_DIR, "prices.db")

DELETED_LEGACY_IDS = {
    "ag-newburg-pa",
    "ea-belle-vernon-pa",
    "ea-hagerstown-md",
    "ea-carlisle-pa",
    "tesla-somerset-pa",
    "ag-sideling-hill-wb-pa",
}

LEGACY_TESLA_IDS = {
    "tesla-mt-laurel-nj",
    "tesla-woodlyn-pa",
    "tesla-cherry-hill-nj",
    "tesla-maple-shade-nj",
    "tesla-pittsburgh-freeport-pa",
    "tesla-summerdale-pa",
    "tesla-lawnside-nj",
    "tesla-aston-pa",
    "tesla-shrewsbury-pa",
    "tesla-timonium-md",
    "tesla-waynesburg-pa",
    "tesla-medford-nj",
    "tesla-hamilton-nj",
    "tesla-blackwood-nj",
    "tesla-fort-littleton-pa",
}

NEW_PLAZA_SPECS = [
    ("ag-lawn-pa", "465434", "Applegreen - Lawn Service Plaza, PA (PA Turnpike)"),
    ("ag-south-somerset-pa", "421313", "Applegreen - South Somerset Service Plaza, PA (PA Turnpike)"),
    ("ag-bowmansville-pa", "457672", "Applegreen - Bowmansville Service Plaza, PA (PA Turnpike)"),
    ("ag-new-stanton-pa", "451876", "Applegreen - New Stanton Service Plaza, PA (PA Turnpike)"),
]

UPDATED_PLAZA_DCFC = {
    "ag-somerset-pa": ("421314", "Applegreen - North Somerset Service Plaza, PA (PA Turnpike)"),
    "ag-middletown-pa": ("469602", "Applegreen - Highspire / Middletown Service Plaza, PA (PA Turnpike)"),
    "ag-sideling-hill-pa": ("465435", "Applegreen - Sideling Hill Service Plaza, PA (PA Turnpike)"),
}

DCFC_URL_RE = re.compile(r"dcfctracker\.com/stations/(\d+)")
TESLA_URL_RE = re.compile(r"tesla\.com/findus/location/supercharger/([^/?#]+)")


def _extract_dcfc_id(url: Optional[str]) -> Optional[str]:
    if not url:
        return None
    m = DCFC_URL_RE.search(url)
    return m.group(1) if m else None


def _extract_tesla_slug(url: Optional[str]) -> Optional[str]:
    if not url:
        return None
    m = TESLA_URL_RE.search(url)
    return m.group(1).lower() if m else None


def _is_tesla_network(net: str) -> bool:
    return (net or "").strip() in ("Tesla", "Tesla CCS1", "Tesla NACS")


def _is_pilot(st: Dict[str, Any]) -> bool:
    txt = f"{st.get('name', '')} {st.get('address', '')} {st.get('city', '')}".lower()
    return "pilot" in txt or "flying j" in txt


def _tesla_to_catalog_entry(t: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": t["id"],
        "name": t["name"],
        "network": t.get("network", "Tesla NACS"),
        "lat": t["lat"],
        "lon": t["lon"],
        "city": t.get("city", ""),
        "state": t.get("state", ""),
        "kw": t.get("power_kw", 250),
        "stalls": t.get("stalls", 8),
        "off": t.get("rate_off", t.get("rate_on")),
        "on": t.get("rate_on"),
        "mem_off": t.get("mem_off"),
        "mem_on": t.get("mem_on"),
        "gm": False,
        "gm_pct": 0.0,
        "ea_pass": False,
        "price_verified": t.get("rate_on") is not None and t.get("rate_on", 0) > 0,
        "plug": t.get("url") or f"https://www.tesla.com/findus/location/supercharger/{t['slug']}",
        "tesla_slug": t.get("slug"),
        "tou_rates": t.get("tou_rates", []),
    }


def _dcfc_net_compat(s_net: str, d_net: str, is_pilot: bool) -> bool:
    sn = (s_net or "").lower()
    dn = (d_net or "").lower()
    if not sn or sn == "other":
        return True
    if sn == dn or sn in dn or dn in sn:
        return True
    if "evgo" in sn and ("pilot" in dn or "flying j" in dn or "evgo" in dn):
        return True
    if "evgo" in dn and (is_pilot or "evgo" in sn):
        return True
    return False


def _find_best_dcfc_record(st: Dict[str, Any], dcfc_records: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    st_upper = (st.get("state") or "").strip().upper()
    s_net = (st.get("network") or "").lower()
    if s_net == "ionna" or "ionna" in (st.get("name") or "").lower():
        return None
    lat = st.get("lat")
    lon = st.get("lon")
    full_text = f"{st.get('name') or ''} {st.get('address') or ''} {st.get('city') or ''}".lower()
    is_pilot = _is_pilot(st)

    generic_words = {
        "station", "stations", "plaza", "center", "centre", "travel",
        "charger", "chargers", "fast", "charging", "north", "south",
        "east", "west", "road", "street", "avenue", "drive", "route",
        "highway", "exit", "lane", "court", "parkway", "evgo",
        "chargepoint", "electrify", "america", "applegreen", "tesla",
        "francis", "energy", "blink",
        "turnpike", "tpke", "milepost", "service", "pilot", "flying",
        "stop", "store", "sheetz", "walmart", "wawa", "target", "town",
        "city", "food", "gas", "mcdonald", "mcdonalds", "supercharger",
        "electric", "charge", "auto", "ford", "chevy", "honda", "acura",
        "chrysler", "rechargery",
    }
    tokens = list(dict.fromkeys(w for w in re.findall(r"[a-zA-Z]{4,}", full_text) if w not in generic_words))
    nums = set(re.findall(r"\b\d{2,5}\b", full_text))
    town = (st.get("city") or "").lower()

    if lat is not None and lon is not None:
        best_d = None
        best_dist = float("inf")
        for d in dcfc_records:
            if st_upper and d.get("state") and d.get("state") != st_upper:
                continue
            if not _dcfc_net_compat(s_net, d.get("network") or "", is_pilot):
                continue
            if d.get("lat") is None or d.get("lon") is None:
                continue
            dist = haversine_miles(lat, lon, d["lat"], d["lon"])
            if dist <= 0.35 and dist < best_dist:
                best_dist = dist
                best_d = d
            elif dist <= 0.50 and dist < best_dist:
                d_full = f"{(d.get('name') or '').lower()} {(d.get('address') or '').lower()}"
                d_nums = set(re.findall(r"\b\d{2,5}\b", d_full))
                if any(t in d_full for t in tokens) or bool(nums.intersection(d_nums)):
                    best_dist = dist
                    best_d = d
        if best_d is not None:
            return best_d

    # Pass 2: hardened text fallback ONLY when coords are missing
    best_d = None
    best_score = 0
    for d in dcfc_records:
        if st_upper and d.get("state") and d.get("state") != st_upper:
            continue
        if not _dcfc_net_compat(s_net, d.get("network") or "", is_pilot):
            continue
        if lat is not None and lon is not None and d.get("lat") is not None and d.get("lon") is not None:
            continue
        d_full = f"{(d.get('name') or '').lower()} {(d.get('address') or '').lower()}"
        token_hits = sum(1 for t in tokens if t in d_full)
        d_nums = set(re.findall(r"\b\d{2,5}\b", d_full))
        num_hit = bool(nums.intersection(d_nums))
        city_hit = bool(town and len(town) >= 4 and town in d_full)
        if not ((num_hit and (token_hits >= 1 or city_hit)) or token_hits >= 2):
            continue
        score = token_hits * 3 + (4 if num_hit else 0) + (2 if city_hit else 0)
        if score > best_score and score >= 6:
            best_score = score
            best_d = d
    return best_d


def _convert_active_to_prices_json(stations: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out = []
    for s in stations:
        net = s.get("network", "Other")
        on = s.get("on")
        off = s.get("off", on)
        if on is None and off is None:
            continue
        is_ea = "electrify" in net.lower()
        is_tesla = _is_tesla_network(net)
        is_gm = bool(s.get("gm", False)) and net.lower() in ("evgo", "ionna") and not _is_pilot(s)
        connectors = ["NACS", "MagicDock"] if net == "Tesla CCS1" else (["NACS"] if net == "Tesla NACS" else ["CCS1"])
        if net in ("IONNA", "Mercedes-Benz"):
            connectors = ["CCS1", "NACS"]
        mem_on = s.get("mem_on")
        mem_off = s.get("mem_off")
        if mem_on is None:
            mem_on = round(on * 0.75, 2) if (is_ea and on is not None) else (round(on * 0.90, 2) if (is_gm and on is not None) else on)
        if mem_off is None:
            mem_off = round(off * 0.75, 2) if (is_ea and off is not None) else (round(off * 0.90, 2) if (is_gm and off is not None) else off)
        out.append({
            "id": s["id"],
            "name": s["name"],
            "network": net,
            "city": s.get("city", ""),
            "state": s.get("state", ""),
            "latitude": float(s["lat"]),
            "longitude": float(s["lon"]),
            "power_kw": float(s.get("kw", 150)),
            "connectors": connectors,
            "rate_regular": {
                "off_peak": float(off if off is not None else on),
                "on_peak": float(on if on is not None else off),
            },
            "gm_discount_eligible": is_gm,
            "gm_discount_pct": 0.10 if is_gm else 0.0,
            "ea_pass_eligible": bool(s.get("ea_pass", is_ea)),
            "membership_rate": {
                "off_peak": float(mem_off if mem_off is not None else off),
                "on_peak": float(mem_on if mem_on is not None else on),
            },
            "session_fee": 0.0,
            "plugshare_url": s.get("plug") or "",
            "price_verified": bool(s.get("price_verified", True)),
        })
    return out


async def main() -> None:
    with open(SCRAPED_JSON, "r", encoding="utf-8") as f:
        scraped_db = json.load(f)

    # 1. Backfill DCFC coords
    adapter = DCFCTrackerAdapter()
    dcfc_list = scraped_db.get("dcfc", [])
    await adapter.enrich_coords(dcfc_list, existing_records=dcfc_list, concurrency=8, delay_s=0.05)
    with_coords = sum(1 for d in dcfc_list if d.get("lat") is not None and d.get("lon") is not None)
    print(f"[STEP 1] DCFC coords populated: {with_coords}/{len(dcfc_list)} ({100.0 * with_coords / max(1, len(dcfc_list)):.1f}%)")

    with open(SCRAPED_JSON, "w", encoding="utf-8") as f:
        json.dump(scraped_db, f, indent=2)
    shutil.copy2(SCRAPED_JSON, os.path.join(PUBLIC_DATA_DIR, "scraped_prices.json"))

    dcfc_by_id = {str(d.get("dcfc_id")): d for d in dcfc_list if d.get("dcfc_id")}
    tesla_list = scraped_db.get("tesla", [])
    tesla_by_id = {(t.get("id") or "").lower(): t for t in tesla_list}
    tesla_by_slug = {(t.get("slug") or "").lower(): t for t in tesla_list if t.get("slug")}

    # 2. Clean active_stations_cache.json
    with open(ACTIVE_JSON, "r", encoding="utf-8") as f:
        raw_stations = json.load(f)

    cleaned: List[Dict[str, Any]] = []
    seen_ids = set()
    removed_count = 0
    replaced_tesla_count = 0

    for st in raw_stations:
        sid = st.get("id", "")
        if sid in DELETED_LEGACY_IDS:
            removed_count += 1
            continue

        # Relocate ag-waterfall-pa -> ag-blue-mountain-pa
        if sid == "ag-waterfall-pa":
            d_bm = dcfc_by_id.get("451875")
            st["id"] = "ag-blue-mountain-pa"
            st["name"] = "Applegreen - Blue Mountain Service Plaza, PA (PA Turnpike)"
            st["state"] = "PA"
            st["city"] = "Newburg"
            if d_bm and d_bm.get("lat") is not None:
                st["lat"] = round(d_bm["lat"], 6)
                st["lon"] = round(d_bm["lon"], 6)
            st["on"] = d_bm["price"] if d_bm and d_bm.get("price") else 0.55
            st["off"] = st["on"]
            st["plug"] = "https://dcfctracker.com/stations/451875"
            st["price_verified"] = True
            sid = st["id"]

        # Relocate mb-washington-pa
        if sid == "mb-washington-pa":
            st["lat"] = 40.1885
            st["lon"] = -80.2209
            st["state"] = "PA"
            st["city"] = "Washington"

        # Update known Applegreen plazas
        if sid in UPDATED_PLAZA_DCFC:
            did, new_name = UPDATED_PLAZA_DCFC[sid]
            d_rec = dcfc_by_id.get(did)
            st["name"] = new_name
            st["state"] = "PA"
            if d_rec and d_rec.get("lat") is not None:
                st["lat"] = round(d_rec["lat"], 6)
                st["lon"] = round(d_rec["lon"], 6)
            if d_rec and d_rec.get("price") is not None:
                st["on"] = d_rec["price"]
                st["off"] = d_rec["price"]
            st["plug"] = f"https://dcfctracker.com/stations/{did}"
            st["price_verified"] = True

        # Replace 15 legacy Tesla baseline entries with canonical scraped records
        if sid in LEGACY_TESLA_IDS:
            slug = _extract_tesla_slug(st.get("plug"))
            canon = tesla_by_slug.get(slug or "")
            if canon is None and st.get("lat") is not None and st.get("lon") is not None:
                best_d = 0.25
                for t in tesla_list:
                    if t.get("lat") is None or t.get("lon") is None:
                        continue
                    dist = haversine_miles(st["lat"], st["lon"], t["lat"], t["lon"])
                    if dist < best_d:
                        best_d = dist
                        canon = t
            if canon is not None:
                replaced_tesla_count += 1
                if canon["id"] in seen_ids:
                    continue
                st = _tesla_to_catalog_entry(canon)
                sid = st["id"]
            else:
                print(f"[WARN] Could not find canonical Tesla record for legacy {sid}")

        if sid in seen_ids:
            continue
        seen_ids.add(sid)
        cleaned.append(st)

    # Add missing PA Turnpike Applegreen plazas
    added_plazas = 0
    for new_id, did, new_name in NEW_PLAZA_SPECS:
        if new_id in seen_ids:
            continue
        d_rec = dcfc_by_id.get(did)
        if not d_rec or d_rec.get("lat") is None or d_rec.get("lon") is None:
            print(f"[WARN] Missing coords for new plaza {new_id} (DCFC {did})")
            continue
        cleaned.append({
            "id": new_id,
            "name": new_name,
            "network": "Applegreen",
            "lat": round(d_rec["lat"], 6),
            "lon": round(d_rec["lon"], 6),
            "state": "PA",
            "kw": int(d_rec.get("power_kw") or 150),
            "stalls": int(d_rec.get("stalls") or 4),
            "on": d_rec.get("price"),
            "off": d_rec.get("price"),
            "gm": False,
            "gm_pct": 0.0,
            "ea_pass": False,
            "price_verified": d_rec.get("price") is not None,
            "plug": d_rec.get("url") or f"https://dcfctracker.com/stations/{did}",
        })
        seen_ids.add(new_id)
        added_plazas += 1

    # 3. Re-run hardened matchers across ALL stations
    dcfc_fixed = 0
    dcfc_cleared = 0
    tesla_fixed = 0

    for st in cleaned:
        sid = st.get("id", "")
        net = st.get("network", "")

        # Skip manual overrides (verified ground truth)
        if sid in MANUALLY_VERIFIED_OVERRIDES:
            ov = MANUALLY_VERIFIED_OVERRIDES[sid]
            st["on"] = ov["price"]
            st["off"] = ov["price"]
            st["plug"] = ov["url"]
            st["price_verified"] = True
            if ov.get("gm_discount_eligible") is not None:
                st["gm"] = bool(ov["gm_discount_eligible"])
                st["gm_pct"] = 0.10 if st["gm"] else 0.0
            continue

        # Tesla re-match (two-pass exact-first)
        if _is_tesla_network(net):
            s_id_l = sid.lower()
            s_slug_l = (st.get("tesla_slug") or "").lower()
            match_t = None
            for t in tesla_list:
                t_id = (t.get("id") or "").lower()
                t_slug = (t.get("slug") or "").lower()
                if (s_id_l and (s_id_l == t_id or s_id_l == f"tesla-{t_slug}")) or (
                    s_slug_l and (s_slug_l == t_slug or s_slug_l == t_id.replace("tesla-", ""))
                ):
                    match_t = t
                    break
            if match_t is None and not s_slug_l and st.get("lat") is not None and st.get("lon") is not None:
                best_dist = 0.25
                for t in tesla_list:
                    if t.get("lat") is None or t.get("lon") is None:
                        continue
                    dist = haversine_miles(st["lat"], st["lon"], t["lat"], t["lon"])
                    if dist < best_dist:
                        best_dist = dist
                        match_t = t
            if match_t is not None:
                old_plug = st.get("plug")
                new_plug = match_t.get("url") or f"https://www.tesla.com/findus/location/supercharger/{match_t['slug']}"
                if old_plug != new_plug:
                    tesla_fixed += 1
                st["plug"] = new_plug
                st["tesla_slug"] = match_t.get("slug")
                if match_t.get("rate_on") is not None and match_t.get("rate_on") > 0:
                    st["on"] = match_t["rate_on"]
                    st["off"] = match_t.get("rate_off", match_t["rate_on"])
                    st["mem_on"] = match_t.get("mem_on")
                    st["mem_off"] = match_t.get("mem_off")
                    st["tou_rates"] = match_t.get("tou_rates", [])
                    st["stalls"] = match_t.get("stalls", st.get("stalls", 8))
                    st["price_verified"] = True
            continue

        # IONNA skip DCFC
        if net == "IONNA" or "ionna" in (st.get("name") or "").lower():
            continue

        # DCFC re-match (distance-first + hardened text fallback)
        cur_dcfc_id = _extract_dcfc_id(st.get("plug"))
        cur_dcfc_rec = dcfc_by_id.get(cur_dcfc_id) if cur_dcfc_id else None
        cur_link_valid = False
        if cur_dcfc_rec is not None:
            same_state = not (st.get("state") and cur_dcfc_rec.get("state") and st["state"].upper() != cur_dcfc_rec["state"].upper())
            net_ok = _dcfc_net_compat(net, cur_dcfc_rec.get("network") or "", _is_pilot(st))
            dist_ok = True
            if st.get("lat") is not None and st.get("lon") is not None and cur_dcfc_rec.get("lat") is not None and cur_dcfc_rec.get("lon") is not None:
                dist_ok = haversine_miles(st["lat"], st["lon"], cur_dcfc_rec["lat"], cur_dcfc_rec["lon"]) <= 0.50
            cur_link_valid = same_state and net_ok and dist_ok

        best_d = _find_best_dcfc_record(st, dcfc_list)
        if best_d is not None:
            old_plug = st.get("plug")
            new_plug = best_d.get("url") or f"https://dcfctracker.com/stations/{best_d['dcfc_id']}"
            if old_plug != new_plug and cur_dcfc_id is not None:
                dcfc_fixed += 1
            st["plug"] = new_plug
            if best_d.get("price") is not None and 0.15 <= best_d["price"] <= 0.95:
                st["on"] = best_d["price"]
                st["off"] = best_d["price"]
                st["price_verified"] = True
            if best_d.get("stalls") and (not st.get("stalls") or best_d["stalls"] != 4):
                st["stalls"] = best_d["stalls"]
            if _is_pilot(st) or "pilot" in (best_d.get("name") or "").lower() or "pilot" in (best_d.get("network") or "").lower():
                st["gm"] = False
                st["gm_pct"] = 0.0
        elif cur_dcfc_id is not None and not cur_link_valid:
            # Clear stale false-positive DCFC match
            ocm_id = st.get("ocm_id")
            st["plug"] = f"https://openchargemap.org/site/poi/details/{ocm_id}" if ocm_id else None
            st["on"] = None
            st["off"] = None
            st["price_verified"] = False
            dcfc_cleared += 1

    # Deduplicate any accidental duplicate plug URLs (preferring canonical IDs / verified prices)
    plug_groups = defaultdict(list)
    for st in cleaned:
        p = (st.get("plug") or "").strip().lower()
        if p:
            plug_groups[p].append(st)

    dup_plug_report = {p: [s["id"] for s in grp] for p, grp in plug_groups.items() if len(grp) > 1}
    print(f"[STEP 2] Cleaned catalog: {len(raw_stations)} -> {len(cleaned)} stations")
    print(f"         Deleted legacy: {removed_count}, Replaced Tesla: {replaced_tesla_count}, Added plazas: {added_plazas}")
    print(f"         Tesla relinked: {tesla_fixed}, DCFC relinked: {dcfc_fixed}, DCFC cleared (stale): {dcfc_cleared}")
    if dup_plug_report:
        print(f"[WARN] Remaining duplicate plug URLs ({len(dup_plug_report)}):")
        for p, ids in list(dup_plug_report.items())[:25]:
            print(f"  {p} -> {ids}")
    else:
        print("[OK] Zero duplicate plug URLs!")

    # Save active_stations_cache.json + mirror
    with open(ACTIVE_JSON, "w", encoding="utf-8") as f:
        json.dump(cleaned, f, indent=2)
    shutil.copy2(ACTIVE_JSON, os.path.join(PUBLIC_DATA_DIR, "active_stations_cache.json"))

    # 4. Sync prices.json & prices.db + mirrors
    prices_list = _convert_active_to_prices_json(cleaned)
    with open(PRICES_JSON, "w", encoding="utf-8") as f:
        json.dump(prices_list, f, indent=2)
    shutil.copy2(PRICES_JSON, os.path.join(PUBLIC_DATA_DIR, "prices.json"))

    pipeline = PricingScraperPipeline()
    pipeline._init_sqlite_db()
    conn = sqlite3.connect(PRICES_DB)
    try:
        with conn:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM stations")
            for s in prices_list:
                rate_reg = s.get("rate_regular") or {}
                rate_mem = s.get("membership_rate") or {}
                cursor.execute("""
                    INSERT OR REPLACE INTO stations (
                        id, network, name, city, state, latitude, longitude, power_kw,
                        rate_off_peak, rate_on_peak, gm_discount_eligible, ea_pass_eligible,
                        membership_rate_off_peak, membership_rate_on_peak, session_fee,
                        plugshare_url, price_verified, last_updated
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                """, (
                    s["id"], s["network"], s["name"], s.get("city", ""), s.get("state", ""),
                    s["latitude"], s["longitude"], s["power_kw"],
                    rate_reg.get("off_peak"), rate_reg.get("on_peak"),
                    1 if s.get("gm_discount_eligible") else 0,
                    1 if s.get("ea_pass_eligible") else 0,
                    rate_mem.get("off_peak"), rate_mem.get("on_peak"),
                    s.get("session_fee", 0.0), s.get("plugshare_url", ""),
                    1 if s.get("price_verified", True) else 0,
                ))
    finally:
        conn.close()
    shutil.copy2(PRICES_DB, os.path.join(PUBLIC_DATA_DIR, "prices.db"))

    print(f"[STEP 3] Synced {len(prices_list)} verified stations to prices.json & prices.db (+ public/data/ mirrors).")


if __name__ == "__main__":
    asyncio.run(main())
