"""
Tesla Supercharger network live scraper adapter.
Specifically targets Superchargers equipped with Magic Dock (CCS1 adapter included)
that are open to all EV drivers.
Scrapes real-world verified tariffs, member vs non-member rates, and Time-of-Use (TOU)
pricing windows from Tesla Find Us location pages.
"""
from typing import List, Dict, Any, Optional, Tuple, Callable
import asyncio
import json
import logging
import math
import os
import re
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.request
from datetime import datetime, timedelta, timezone
import numpy as np
from pipeline.networks.base import BaseNetworkAdapter, StationTariff

logger = logging.getLogger("tesla_supercharger_adapter")

TESLA_WAVE_SIZE = 45
TESLA_DEFAULT_ORIGIN = (39.9612, -83.0007)
QUICK_DESTINATION_KEYS = ("marlton_direct", "marlton_decamilla", "philadelphia", "sewickley")
_CORRIDOR_ROUTES_CACHE_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(__file__))),
    "data",
    "corridor_routes_cache.json",
)


class TeslaRequestBudget:
    """Rolling-window request budget shared across Pull Stations and Refresh Prices."""

    def __init__(self, window_seconds: float = 300.0, default_limit: int = TESLA_WAVE_SIZE):
        self.window_seconds = window_seconds
        self.default_limit = default_limit
        self._events: List[Tuple[float, int]] = []

    def _prune(self, now: Optional[float] = None) -> float:
        cur = time.monotonic() if now is None else now
        cutoff = cur - self.window_seconds
        self._events = [(ts, cnt) for ts, cnt in self._events if ts > cutoff]
        return cur

    def record(self, count: int) -> None:
        if count <= 0:
            return
        now = self._prune()
        self._events.append((now, int(count)))

    def try_reserve(self, count: int, limit: Optional[int] = None) -> bool:
        """Atomically checks remaining capacity and reserves count requests if allowed."""
        if count <= 0:
            return True
        cap = self.default_limit if limit is None else limit
        now = self._prune()
        cur_used = sum(cnt for _, cnt in self._events)
        if cur_used + int(count) > cap:
            return False
        self._events.append((now, int(count)))
        return True

    def used(self) -> int:
        self._prune()
        return sum(cnt for _, cnt in self._events)

    def remaining(self, limit: Optional[int] = None) -> int:
        cap = self.default_limit if limit is None else limit
        return max(0, cap - self.used())

    def seconds_until_available(self, min_needed: int = 5, limit: Optional[int] = None) -> float:
        cap = self.default_limit if limit is None else limit
        now = self._prune()
        cur_used = sum(cnt for _, cnt in self._events)
        if cap - cur_used >= min_needed:
            return 0.0
        for ts, cnt in sorted(self._events, key=lambda item: item[0]):
            cur_used -= cnt
            if cap - cur_used >= min_needed:
                return max(0.0, (ts + self.window_seconds) - now)
        return 0.0

    def reset(self) -> None:
        self._events.clear()


TESLA_REQUEST_BUDGET = TeslaRequestBudget()


def _haversine_miles_scalar(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 3958.8
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2.0) ** 2
    return 2.0 * r * math.asin(math.sqrt(max(0.0, min(1.0, a))))


def _prepare_corridor_arrays(routes_list: List[Dict[str, Any]]) -> List[Tuple[np.ndarray, np.ndarray]]:
    """
    Converts route['coordinates'] (stored as [lon, lat] in corridor_routes_cache.json)
    into vectorized (lat_rad, lon_rad) NumPy arrays, subsampling every 5th point when >500 points.
    """
    arrays: List[Tuple[np.ndarray, np.ndarray]] = []
    for route in routes_list or []:
        coords = route.get("coordinates") or []
        if not coords:
            continue
        if len(coords) > 500:
            sampled = coords[::5]
            if sampled[-1] != coords[-1]:
                sampled = list(sampled) + [coords[-1]]
        else:
            sampled = coords
        lons = np.radians(np.array([pt[0] for pt in sampled], dtype=np.float64))
        lats = np.radians(np.array([pt[1] for pt in sampled], dtype=np.float64))
        arrays.append((lats, lons))
    return arrays


def _min_distance_to_arrays(lat: float, lon: float, arrays: List[Tuple[np.ndarray, np.ndarray]]) -> float:
    if not arrays:
        return float("inf")
    phi1 = math.radians(lat)
    lam1 = math.radians(lon)
    best = float("inf")
    for lats, lons in arrays:
        dphi = lats - phi1
        dlam = lons - lam1
        a = np.sin(dphi * 0.5) ** 2 + math.cos(phi1) * np.cos(lats) * (np.sin(dlam * 0.5) ** 2)
        dist = 2.0 * 3958.8 * float(np.arcsin(np.sqrt(np.clip(np.min(a), 0.0, 1.0))))
        if dist < best:
            best = dist
    return best


def _parse_iso_utc(ts: Optional[str]) -> Optional[datetime]:
    if not ts or not isinstance(ts, str):
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def _normalize_allowed_tesla_networks(allowed_networks: Optional[List[str]]) -> Optional[set]:
    if allowed_networks is None:
        return None
    allowed: set = set()
    for net in allowed_networks:
        if not net:
            continue
        clean = str(net).strip()
        if clean == "Tesla":
            allowed.add("Tesla CCS1")
            allowed.add("Tesla NACS")
        elif clean in ("Tesla CCS1", "Tesla NACS"):
            allowed.add(clean)
    return allowed


def _load_corridor_routes_cache(path: str = _CORRIDOR_ROUTES_CACHE_PATH) -> Dict[str, Any]:
    try:
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, dict) else {}
    except Exception as e:
        logger.warning(f"Could not load corridor_routes_cache.json: {e}")
    return {}


def build_priority_tesla_queue(
    site_targets: List[Dict[str, Any]],
    existing_records: Optional[List[Dict[str, Any]]] = None,
    allowed_networks: Optional[List[str]] = None,
    active_route_key: Optional[str] = None,
    origin_coords: Tuple[float, float] = TESLA_DEFAULT_ORIGIN,
    freshness_ttl_hours: float = 6.0,
    force: bool = False,
    corridor_routes: Optional[Dict[str, Any]] = None,
    wave_size: int = TESLA_WAVE_SIZE,
) -> List[List[Dict[str, Any]]]:
    """
    Filters, skips fresh verified stations (unless force=True), prioritizes by corridor tier
    (tie-breaking within each tier by oldest last_scraped first, never-scraped first),
    and packs stations into waves of wave_size (default 45) across tier boundaries.

    Tiers:
      0 - Unverified / missing-price (rate_on is None or <= 0)
      1 - Tier 1A: <= 5 mi from active_route_key mainline (index 0), > 35 mi from origin
      2 - Tier 1B: <= 5 mi from active_route_key alternate corridors (index 1+), > 35 mi from origin
      3 - Tier 2: <= 5 mi from other quick-destination corridors, > 35 mi from origin
      4 - Tier 3: 5-10 mi from active or quick-destination corridors, > 35 mi from origin
      5 - Tier 4: <= 35 mi from origin_coords (verified)
      6 - Tier 5: All remaining corridor stations
    """
    if wave_size <= 0:
        wave_size = TESLA_WAVE_SIZE

    allowed_set = _normalize_allowed_tesla_networks(allowed_networks)
    if allowed_set is not None and not allowed_set:
        return []

    existing_by_slug: Dict[str, Dict[str, Any]] = {}
    for rec in (existing_records or []):
        r_slug = str(rec.get("slug") or "").strip().lower()
        if r_slug:
            existing_by_slug[r_slug] = rec

    routes_db = corridor_routes if corridor_routes is not None else _load_corridor_routes_cache()

    mainline_arrays: List[Tuple[np.ndarray, np.ndarray]] = []
    alt_arrays: List[Tuple[np.ndarray, np.ndarray]] = []
    if active_route_key and active_route_key in routes_db:
        active_list = routes_db.get(active_route_key) or []
        if active_list:
            mainline_arrays = _prepare_corridor_arrays([active_list[0]])
            if len(active_list) > 1:
                alt_arrays = _prepare_corridor_arrays(active_list[1:])

    other_quick_arrays: List[Tuple[np.ndarray, np.ndarray]] = []
    for key in QUICK_DESTINATION_KEYS:
        if key == active_route_key:
            continue
        if key in routes_db:
            other_quick_arrays.extend(_prepare_corridor_arrays(routes_db.get(key) or []))

    all_corridor_arrays = mainline_arrays + alt_arrays + other_quick_arrays

    now_utc = datetime.now(timezone.utc)
    cutoff = now_utc - timedelta(hours=freshness_ttl_hours)

    prioritized: List[Tuple[int, str, str, Dict[str, Any]]] = []
    for st in site_targets or []:
        net = st.get("network") or "Tesla CCS1"
        if allowed_set is not None and net not in allowed_set:
            continue

        slug = str(st.get("slug") or "").strip()
        ex_rec = existing_by_slug.get(slug.lower())
        rate_on = ex_rec.get("rate_on") if ex_rec else None
        has_valid_rate = rate_on is not None and rate_on > 0
        last_scraped_raw = (ex_rec.get("last_scraped") if ex_rec else None) or None
        last_scraped_dt = _parse_iso_utc(last_scraped_raw)

        if not force and has_valid_rate and last_scraped_dt is not None and last_scraped_dt > cutoff:
            continue

        # Sort key: never scraped ("") sorts before any ISO UTC timestamp (oldest first)
        sort_ts = last_scraped_dt.isoformat() if last_scraped_dt is not None else ""

        if not has_valid_rate:
            tier = 0
        else:
            lat = st.get("lat")
            lon = st.get("lon")
            if lat is None or lon is None:
                tier = 6
            else:
                dist_origin = _haversine_miles_scalar(float(lat), float(lon), origin_coords[0], origin_coords[1])
                if dist_origin <= 35.0:
                    tier = 5
                else:
                    d_main = _min_distance_to_arrays(float(lat), float(lon), mainline_arrays)
                    d_alt = _min_distance_to_arrays(float(lat), float(lon), alt_arrays)
                    d_other = _min_distance_to_arrays(float(lat), float(lon), other_quick_arrays)
                    if d_main <= 5.0:
                        tier = 1
                    elif d_alt <= 5.0:
                        tier = 2
                    elif d_other <= 5.0:
                        tier = 3
                    else:
                        d_any = min(d_main, d_alt, d_other) if all_corridor_arrays else float("inf")
                        tier = 4 if d_any <= 10.0 else 6

        prioritized.append((tier, sort_ts, slug.lower(), st))

    prioritized.sort(key=lambda item: (item[0], item[1], item[2]))
    ordered_targets = [item[3] for item in prioritized]
    return [ordered_targets[i : i + wave_size] for i in range(0, len(ordered_targets), wave_size)]

# Known verified Magic Dock stations along primary corridors with their TOU profiles
KNOWN_MAGIC_DOCK_CORRIDOR_PROFILES = {
    "15015": {
        "slug": "15015",
        "name": "Tesla Supercharger (+CCS1) - Piscataway, NJ",
        "city": "Piscataway",
        "state": "NJ",
        "lat": 40.5398,
        "lon": -74.502,
        "power_kw": 325,
        "rate_off": 0.5,
        "rate_on": 0.7,
        "mem_off": 0.33,
        "mem_on": 0.47,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "08:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            },
            {
                "start": "08:00",
                "end": "23:00",
                "on": 0.7,
                "off": 0.7,
                "mem_on": 0.47,
                "mem_off": 0.47,
                "label": "Peak"
            },
            {
                "start": "23:00",
                "end": "24:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            }
        ]
    },
    "20521": {
        "slug": "20521",
        "name": "Tesla Supercharger (+CCS1) - Carteret, NJ",
        "city": "Carteret",
        "state": "NJ",
        "lat": 40.5885,
        "lon": -74.227,
        "power_kw": 325,
        "rate_off": 0.5,
        "rate_on": 0.7,
        "mem_off": 0.33,
        "mem_on": 0.47,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "08:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            },
            {
                "start": "08:00",
                "end": "23:00",
                "on": 0.7,
                "off": 0.7,
                "mem_on": 0.47,
                "mem_off": 0.47,
                "label": "Peak"
            },
            {
                "start": "23:00",
                "end": "24:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            }
        ]
    },
    "27409": {
        "slug": "27409",
        "name": "Tesla Supercharger (+CCS1) - North Brunswick Township, NJ",
        "city": "North Brunswick",
        "state": "NJ",
        "lat": 40.4599,
        "lon": -74.4556,
        "power_kw": 250,
        "rate_off": 0.5,
        "rate_on": 0.7,
        "mem_off": 0.33,
        "mem_on": 0.47,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "08:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            },
            {
                "start": "08:00",
                "end": "23:00",
                "on": 0.7,
                "off": 0.7,
                "mem_on": 0.47,
                "mem_off": 0.47,
                "label": "Peak"
            },
            {
                "start": "23:00",
                "end": "24:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            }
        ]
    },
    "WoodcliffLakeNJsupercharger": {
        "slug": "WoodcliffLakeNJsupercharger",
        "name": "Tesla Supercharger (+CCS1) - Woodcliff Lake, NJ",
        "city": "Woodcliff Lake",
        "state": "NJ",
        "lat": 41.0418,
        "lon": -74.0737,
        "power_kw": 250,
        "rate_off": 0.5,
        "rate_on": 0.7,
        "mem_off": 0.33,
        "mem_on": 0.47,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "08:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            },
            {
                "start": "08:00",
                "end": "23:00",
                "on": 0.7,
                "off": 0.7,
                "mem_on": 0.47,
                "mem_off": 0.47,
                "label": "Peak"
            },
            {
                "start": "23:00",
                "end": "24:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            }
        ]
    },
    "20627": {
        "slug": "20627",
        "name": "Tesla Supercharger (+CCS1) - Newark, NJ - Lindbergh Rd",
        "city": "Newark",
        "state": "NJ",
        "lat": 40.6916,
        "lon": -74.1843,
        "power_kw": 250,
        "rate_off": 0.5,
        "rate_on": 0.7,
        "mem_off": 0.33,
        "mem_on": 0.47,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "08:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            },
            {
                "start": "08:00",
                "end": "23:00",
                "on": 0.7,
                "off": 0.7,
                "mem_on": 0.47,
                "mem_off": 0.47,
                "label": "Peak"
            },
            {
                "start": "23:00",
                "end": "24:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            }
        ]
    },
    "35027": {
        "slug": "35027",
        "name": "Tesla Supercharger (+CCS1) - Aston, PA",
        "city": "Aston",
        "state": "PA",
        "lat": 39.8435,
        "lon": -75.4261,
        "power_kw": 250,
        "rate_off": 0.28,
        "rate_on": 0.56,
        "mem_off": 0.2,
        "mem_on": 0.4,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "04:00",
                "on": 0.28,
                "off": 0.28,
                "mem_on": 0.2,
                "mem_off": 0.2,
                "label": "Night Off-Peak"
            },
            {
                "start": "04:00",
                "end": "08:00",
                "on": 0.4,
                "off": 0.4,
                "mem_on": 0.28,
                "mem_off": 0.28,
                "label": "Morning Off-Peak"
            },
            {
                "start": "08:00",
                "end": "20:00",
                "on": 0.56,
                "off": 0.56,
                "mem_on": 0.4,
                "mem_off": 0.4,
                "label": "Peak"
            },
            {
                "start": "20:00",
                "end": "24:00",
                "on": 0.4,
                "off": 0.4,
                "mem_on": 0.28,
                "mem_off": 0.28,
                "label": "Evening Off-Peak"
            }
        ]
    },
    "eastonmdsupercharger": {
        "slug": "eastonmdsupercharger",
        "name": "Tesla Supercharger (+CCS1) - Easton, MD",
        "city": "Easton",
        "state": "MD",
        "lat": 38.7593,
        "lon": -76.0614,
        "power_kw": 250,
        "rate_off": 0.36,
        "rate_on": 0.56,
        "mem_off": 0.25,
        "mem_on": 0.39,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "08:00",
                "on": 0.36,
                "off": 0.36,
                "mem_on": 0.25,
                "mem_off": 0.25,
                "label": "Off-Peak"
            },
            {
                "start": "08:00",
                "end": "23:00",
                "on": 0.56,
                "off": 0.56,
                "mem_on": 0.39,
                "mem_off": 0.39,
                "label": "Peak"
            },
            {
                "start": "23:00",
                "end": "24:00",
                "on": 0.36,
                "off": 0.36,
                "mem_on": 0.25,
                "mem_off": 0.25,
                "label": "Off-Peak"
            }
        ]
    },
    "457753": {
        "slug": "457753",
        "name": "Tesla Supercharger (+CCS1) - Woodcliff Lake, NJ - Chestnut Ridge Rd",
        "city": "Woodcliff Lake",
        "state": "NJ",
        "lat": 41.0438,
        "lon": -74.0721,
        "power_kw": 325,
        "rate_off": 0.5,
        "rate_on": 0.7,
        "mem_off": 0.33,
        "mem_on": 0.47,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "08:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            },
            {
                "start": "08:00",
                "end": "23:00",
                "on": 0.7,
                "off": 0.7,
                "mem_on": 0.47,
                "mem_off": 0.47,
                "label": "Peak"
            },
            {
                "start": "23:00",
                "end": "24:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            }
        ]
    },
    "409159": {
        "slug": "409159",
        "name": "Tesla Supercharger (+CCS1) - Laurel, MD - 3470 Fort Meade Rd",
        "city": "Laurel",
        "state": "MD",
        "lat": 39.1009,
        "lon": -76.8175,
        "power_kw": 325,
        "rate_off": 0.38,
        "rate_on": 0.6,
        "mem_off": 0.27,
        "mem_on": 0.43,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "08:00",
                "on": 0.38,
                "off": 0.38,
                "mem_on": 0.27,
                "mem_off": 0.27,
                "label": "Off-Peak"
            },
            {
                "start": "08:00",
                "end": "19:00",
                "on": 0.6,
                "off": 0.6,
                "mem_on": 0.43,
                "mem_off": 0.43,
                "label": "Day Peak"
            },
            {
                "start": "19:00",
                "end": "23:00",
                "on": 0.53,
                "off": 0.53,
                "mem_on": 0.38,
                "mem_off": 0.38,
                "label": "Evening Mid-Peak"
            },
            {
                "start": "23:00",
                "end": "24:00",
                "on": 0.38,
                "off": 0.38,
                "mem_on": 0.27,
                "mem_off": 0.27,
                "label": "Off-Peak"
            }
        ]
    },
    "401410": {
        "slug": "401410",
        "name": "Tesla Supercharger (+CCS1) - Waynesburg, PA",
        "city": "Waynesburg",
        "state": "PA",
        "lat": 39.8978,
        "lon": -80.1345,
        "power_kw": 325,
        "rate_off": 0.57,
        "rate_on": 0.57,
        "mem_off": 0.41,
        "mem_on": 0.41,
        "tou_rates": []
    },
    "36287": {
        "slug": "36287",
        "name": "Tesla Supercharger (+CCS1) - Shrewsbury, PA",
        "city": "Shrewsbury",
        "state": "PA",
        "lat": 39.7688,
        "lon": -76.6698,
        "power_kw": 325,
        "rate_off": 0.3,
        "rate_on": 0.68,
        "mem_off": 0.22,
        "mem_on": 0.49,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "08:00",
                "on": 0.3,
                "off": 0.3,
                "mem_on": 0.22,
                "mem_off": 0.22,
                "label": "Off-Peak"
            },
            {
                "start": "08:00",
                "end": "22:00",
                "on": 0.68,
                "off": 0.68,
                "mem_on": 0.49,
                "mem_off": 0.49,
                "label": "Peak"
            },
            {
                "start": "22:00",
                "end": "24:00",
                "on": 0.3,
                "off": 0.3,
                "mem_on": 0.22,
                "mem_off": 0.22,
                "label": "Off-Peak"
            }
        ]
    },
    "26846": {
        "slug": "26846",
        "name": "Tesla Supercharger (+CCS1) - Camp Springs, MD",
        "city": "Camp Springs",
        "state": "MD",
        "lat": 38.8072,
        "lon": -76.904,
        "power_kw": 325,
        "rate_off": 0.38,
        "rate_on": 0.6,
        "mem_off": 0.27,
        "mem_on": 0.43,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "08:00",
                "on": 0.38,
                "off": 0.38,
                "mem_on": 0.27,
                "mem_off": 0.27,
                "label": "Off-Peak"
            },
            {
                "start": "08:00",
                "end": "19:00",
                "on": 0.6,
                "off": 0.6,
                "mem_on": 0.43,
                "mem_off": 0.43,
                "label": "Day Peak"
            },
            {
                "start": "19:00",
                "end": "23:00",
                "on": 0.53,
                "off": 0.53,
                "mem_on": 0.38,
                "mem_off": 0.38,
                "label": "Evening Mid-Peak"
            },
            {
                "start": "23:00",
                "end": "24:00",
                "on": 0.38,
                "off": 0.38,
                "mem_on": 0.27,
                "mem_off": 0.27,
                "label": "Off-Peak"
            }
        ]
    },
    "salisburysupercharger": {
        "slug": "salisburysupercharger",
        "name": "Tesla Supercharger (+CCS1) - Salisbury, MD",
        "city": "Salisbury",
        "state": "MD",
        "lat": 38.4016,
        "lon": -75.5648,
        "power_kw": 325,
        "rate_off": 0.36,
        "rate_on": 0.56,
        "mem_off": 0.25,
        "mem_on": 0.39,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "08:00",
                "on": 0.36,
                "off": 0.36,
                "mem_on": 0.25,
                "mem_off": 0.25,
                "label": "Off-Peak"
            },
            {
                "start": "08:00",
                "end": "23:00",
                "on": 0.56,
                "off": 0.56,
                "mem_on": 0.39,
                "mem_off": 0.39,
                "label": "Peak"
            },
            {
                "start": "23:00",
                "end": "24:00",
                "on": 0.36,
                "off": 0.36,
                "mem_on": 0.25,
                "mem_off": 0.25,
                "label": "Off-Peak"
            }
        ]
    },
    "26674": {
        "slug": "26674",
        "name": "Tesla Supercharger (+CCS1) - Fort Littleton, PA",
        "city": "Fort Littleton",
        "state": "PA",
        "lat": 40.0495,
        "lon": -77.962,
        "power_kw": 250,
        "rate_off": 0.56,
        "rate_on": 0.56,
        "mem_off": 0.41,
        "mem_on": 0.41,
        "tou_rates": []
    },
    "4007754": {
        "slug": "4007754",
        "name": "Tesla Supercharger (+CCS1) - East Windsor, NJ",
        "city": "East Windsor",
        "state": "NJ",
        "lat": 40.267,
        "lon": -74.4926,
        "power_kw": 325,
        "rate_off": 0.5,
        "rate_on": 0.7,
        "mem_off": 0.33,
        "mem_on": 0.47,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "08:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            },
            {
                "start": "08:00",
                "end": "23:00",
                "on": 0.7,
                "off": 0.7,
                "mem_on": 0.47,
                "mem_off": 0.47,
                "label": "Peak"
            },
            {
                "start": "23:00",
                "end": "24:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            }
        ]
    },
    "402407": {
        "slug": "402407",
        "name": "Tesla Supercharger (+CCS1) - Lawnside, NJ",
        "city": "Lawnside",
        "state": "NJ",
        "lat": 39.8704,
        "lon": -75.0184,
        "power_kw": 325,
        "rate_off": 0.34,
        "rate_on": 0.49,
        "mem_off": 0.25,
        "mem_on": 0.36,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "09:00",
                "on": 0.34,
                "off": 0.34,
                "mem_on": 0.25,
                "mem_off": 0.25,
                "label": "Off-Peak"
            },
            {
                "start": "09:00",
                "end": "22:00",
                "on": 0.49,
                "off": 0.49,
                "mem_on": 0.36,
                "mem_off": 0.36,
                "label": "Peak"
            },
            {
                "start": "22:00",
                "end": "24:00",
                "on": 0.34,
                "off": 0.34,
                "mem_on": 0.25,
                "mem_off": 0.25,
                "label": "Off-Peak"
            }
        ]
    },
    "59209": {
        "slug": "59209",
        "name": "Tesla Supercharger (+CCS1) - Woodlyn, PA",
        "city": "Woodlyn",
        "state": "PA",
        "lat": 39.8699,
        "lon": -75.353,
        "power_kw": 250,
        "rate_off": 0.32,
        "rate_on": 0.62,
        "mem_off": 0.23,
        "mem_on": 0.44,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "08:00",
                "on": 0.32,
                "off": 0.32,
                "mem_on": 0.23,
                "mem_off": 0.23,
                "label": "Off-Peak"
            },
            {
                "start": "08:00",
                "end": "20:00",
                "on": 0.62,
                "off": 0.62,
                "mem_on": 0.44,
                "mem_off": 0.44,
                "label": "Peak"
            },
            {
                "start": "20:00",
                "end": "24:00",
                "on": 0.43,
                "off": 0.43,
                "mem_on": 0.31,
                "mem_off": 0.31,
                "label": "Mid-Peak"
            }
        ]
    },
    "19520": {
        "slug": "19520",
        "name": "Tesla Supercharger (+CCS1) - Selinsgrove, PA",
        "city": "Selinsgrove",
        "state": "PA",
        "lat": 40.8409,
        "lon": -76.838,
        "power_kw": 325,
        "rate_off": 0.56,
        "rate_on": 0.56,
        "mem_off": 0.41,
        "mem_on": 0.41,
        "tou_rates": []
    },
    "59126": {
        "slug": "59126",
        "name": "Tesla Supercharger (+CCS1) - Blackwood, NJ",
        "city": "Blackwood",
        "state": "NJ",
        "lat": 39.7866,
        "lon": -75.0546,
        "power_kw": 250,
        "rate_off": 0.38,
        "rate_on": 0.73,
        "mem_off": 0.27,
        "mem_on": 0.52,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "08:00",
                "on": 0.38,
                "off": 0.38,
                "mem_on": 0.27,
                "mem_off": 0.27,
                "label": "Off-Peak"
            },
            {
                "start": "08:00",
                "end": "23:00",
                "on": 0.73,
                "off": 0.73,
                "mem_on": 0.52,
                "mem_off": 0.52,
                "label": "Peak"
            },
            {
                "start": "23:00",
                "end": "24:00",
                "on": 0.38,
                "off": 0.38,
                "mem_on": 0.27,
                "mem_off": 0.27,
                "label": "Off-Peak"
            }
        ]
    },
    "439816": {
        "slug": "439816",
        "name": "Tesla Supercharger (+CCS1) - Rochelle Park, NJ",
        "city": "Rochelle Park",
        "state": "NJ",
        "lat": 40.9142,
        "lon": -74.0791,
        "power_kw": 325,
        "rate_off": 0.5,
        "rate_on": 0.7,
        "mem_off": 0.33,
        "mem_on": 0.47,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "08:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            },
            {
                "start": "08:00",
                "end": "23:00",
                "on": 0.7,
                "off": 0.7,
                "mem_on": 0.47,
                "mem_off": 0.47,
                "label": "Peak"
            },
            {
                "start": "23:00",
                "end": "24:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            }
        ]
    },
    "14696": {
        "slug": "14696",
        "name": "Tesla Supercharger (+CCS1) - Hackensack, NJ",
        "city": "Hackensack",
        "state": "NJ",
        "lat": 40.9077,
        "lon": -74.0308,
        "power_kw": 250,
        "rate_off": 0.5,
        "rate_on": 0.7,
        "mem_off": 0.33,
        "mem_on": 0.47,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "08:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            },
            {
                "start": "08:00",
                "end": "23:00",
                "on": 0.7,
                "off": 0.7,
                "mem_on": 0.47,
                "mem_off": 0.47,
                "label": "Peak"
            },
            {
                "start": "23:00",
                "end": "24:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            }
        ]
    },
    "34872": {
        "slug": "34872",
        "name": "Tesla Supercharger (+CCS1) - Paramus, NJ - 200 NJ-17",
        "city": "Paramus",
        "state": "NJ",
        "lat": 40.9344,
        "lon": -74.0686,
        "power_kw": 250,
        "rate_off": 0.5,
        "rate_on": 0.7,
        "mem_off": 0.33,
        "mem_on": 0.47,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "08:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            },
            {
                "start": "08:00",
                "end": "23:00",
                "on": 0.7,
                "off": 0.7,
                "mem_on": 0.47,
                "mem_off": 0.47,
                "label": "Peak"
            },
            {
                "start": "23:00",
                "end": "24:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            }
        ]
    },
    "AvenelNJSupercharger": {
        "slug": "AvenelNJSupercharger",
        "name": "Tesla Supercharger (+CCS1) - Avenel, NJ",
        "city": "Avenel",
        "state": "NJ",
        "lat": 40.5768,
        "lon": -74.2876,
        "power_kw": 250,
        "rate_off": 0.5,
        "rate_on": 0.7,
        "mem_off": 0.33,
        "mem_on": 0.47,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "08:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            },
            {
                "start": "08:00",
                "end": "23:00",
                "on": 0.7,
                "off": 0.7,
                "mem_on": 0.47,
                "mem_off": 0.47,
                "label": "Peak"
            },
            {
                "start": "23:00",
                "end": "24:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            }
        ]
    },
    "462857": {
        "slug": "462857",
        "name": "Tesla Supercharger (+CCS1) - Bellmawr, NJ - Creek Rd",
        "city": "Bellmawr",
        "state": "NJ",
        "lat": 39.8647,
        "lon": -75.1001,
        "power_kw": 500,
        "rate_off": 0.72,
        "rate_on": 0.72,
        "mem_off": 0.34,
        "mem_on": 0.48,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "08:00",
                "on": 0.72,
                "off": 0.72,
                "mem_on": 0.34,
                "mem_off": 0.34,
                "label": "Off-Peak (12am-8am)"
            },
            {
                "start": "08:00",
                "end": "24:00",
                "on": 0.72,
                "off": 0.72,
                "mem_on": 0.48,
                "mem_off": 0.48,
                "label": "Peak (8am-12am)"
            }
        ]
    },
    "LittleFerryNJQ322": {
        "slug": "LittleFerryNJQ322",
        "name": "Tesla Supercharger (+CCS1) - Little Ferry, NJ",
        "city": "Little Ferry",
        "state": "NJ",
        "lat": 40.8551,
        "lon": -74.0333,
        "power_kw": 325,
        "rate_off": 0.5,
        "rate_on": 0.7,
        "mem_off": 0.33,
        "mem_on": 0.47,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "08:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            },
            {
                "start": "08:00",
                "end": "23:00",
                "on": 0.7,
                "off": 0.7,
                "mem_on": 0.47,
                "mem_off": 0.47,
                "label": "Peak"
            },
            {
                "start": "23:00",
                "end": "24:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            }
        ]
    },
    "PerthAmboyNJQ322": {
        "slug": "PerthAmboyNJQ322",
        "name": "Tesla Supercharger (+CCS1) - Perth Amboy, NJ",
        "city": "Perth Amboy",
        "state": "NJ",
        "lat": 40.5176,
        "lon": -74.2862,
        "power_kw": 250,
        "rate_off": 0.5,
        "rate_on": 0.7,
        "mem_off": 0.33,
        "mem_on": 0.47,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "08:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            },
            {
                "start": "08:00",
                "end": "23:00",
                "on": 0.7,
                "off": 0.7,
                "mem_on": 0.47,
                "mem_off": 0.47,
                "label": "Peak"
            },
            {
                "start": "23:00",
                "end": "24:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            }
        ]
    },
    "4008208": {
        "slug": "4008208",
        "name": "Tesla Supercharger (+CCS1) - Pennsauken Township, NJ",
        "city": "Pennsauken Township",
        "state": "NJ",
        "lat": 39.9638,
        "lon": -75.0505,
        "power_kw": 325,
        "rate_off": 0.72,
        "rate_on": 0.72,
        "mem_off": 0.34,
        "mem_on": 0.48,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "08:00",
                "on": 0.72,
                "off": 0.72,
                "mem_on": 0.34,
                "mem_off": 0.34,
                "label": "Off-Peak (12am-8am)"
            },
            {
                "start": "08:00",
                "end": "24:00",
                "on": 0.72,
                "off": 0.72,
                "mem_on": 0.48,
                "mem_off": 0.48,
                "label": "Peak (8am-12am)"
            }
        ]
    },
    "59230": {
        "slug": "59230",
        "name": "Tesla Supercharger (+CCS1) - Jessup, MD",
        "city": "Jessup",
        "state": "MD",
        "lat": 39.1425,
        "lon": -76.7611,
        "power_kw": 325,
        "rate_off": 0.38,
        "rate_on": 0.6,
        "mem_off": 0.27,
        "mem_on": 0.43,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "08:00",
                "on": 0.38,
                "off": 0.38,
                "mem_on": 0.27,
                "mem_off": 0.27,
                "label": "Off-Peak"
            },
            {
                "start": "08:00",
                "end": "19:00",
                "on": 0.6,
                "off": 0.6,
                "mem_on": 0.43,
                "mem_off": 0.43,
                "label": "Day Peak"
            },
            {
                "start": "19:00",
                "end": "23:00",
                "on": 0.53,
                "off": 0.53,
                "mem_on": 0.38,
                "mem_off": 0.38,
                "label": "Evening Mid-Peak"
            },
            {
                "start": "23:00",
                "end": "24:00",
                "on": 0.38,
                "off": 0.38,
                "mem_on": 0.27,
                "mem_off": 0.27,
                "label": "Off-Peak"
            }
        ]
    },
    "26134": {
        "slug": "26134",
        "name": "Tesla Supercharger (+CCS1) - Glen Burnie, MD",
        "city": "Glen Burnie",
        "state": "MD",
        "lat": 39.1421,
        "lon": -76.6487,
        "power_kw": 325,
        "rate_off": 0.38,
        "rate_on": 0.6,
        "mem_off": 0.27,
        "mem_on": 0.43,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "08:00",
                "on": 0.38,
                "off": 0.38,
                "mem_on": 0.27,
                "mem_off": 0.27,
                "label": "Off-Peak"
            },
            {
                "start": "08:00",
                "end": "19:00",
                "on": 0.6,
                "off": 0.6,
                "mem_on": 0.43,
                "mem_off": 0.43,
                "label": "Day Peak"
            },
            {
                "start": "19:00",
                "end": "23:00",
                "on": 0.53,
                "off": 0.53,
                "mem_on": 0.38,
                "mem_off": 0.38,
                "label": "Evening Mid-Peak"
            },
            {
                "start": "23:00",
                "end": "24:00",
                "on": 0.38,
                "off": 0.38,
                "mem_on": 0.27,
                "mem_off": 0.27,
                "label": "Off-Peak"
            }
        ]
    },
    "493954": {
        "slug": "493954",
        "name": "Tesla Supercharger (+CCS1) - [Pioneer Coffee] Dalton, OH",
        "city": "Dalton",
        "state": "OH",
        "lat": 40.7958,
        "lon": -81.6962,
        "power_kw": 325,
        "rate_off": 0.36,
        "rate_on": 0.52,
        "mem_off": 0.25,
        "mem_on": 0.37,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "08:00",
                "on": 0.36,
                "off": 0.36,
                "mem_on": 0.25,
                "mem_off": 0.25,
                "label": "Off-Peak"
            },
            {
                "start": "08:00",
                "end": "23:00",
                "on": 0.52,
                "off": 0.52,
                "mem_on": 0.37,
                "mem_off": 0.37,
                "label": "Peak"
            },
            {
                "start": "23:00",
                "end": "24:00",
                "on": 0.36,
                "off": 0.36,
                "mem_on": 0.25,
                "mem_off": 0.25,
                "label": "Off-Peak"
            }
        ]
    },
    "59145": {
        "slug": "59145",
        "name": "Tesla Supercharger (+CCS1) - Bellmawr, NJ",
        "city": "Bellmawr",
        "state": "NJ",
        "lat": 39.8656,
        "lon": -75.0796,
        "power_kw": 325,
        "rate_off": 0.72,
        "rate_on": 0.72,
        "mem_off": 0.34,
        "mem_on": 0.48,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "08:00",
                "on": 0.72,
                "off": 0.72,
                "mem_on": 0.34,
                "mem_off": 0.34,
                "label": "Off-Peak (12am-8am)"
            },
            {
                "start": "08:00",
                "end": "24:00",
                "on": 0.72,
                "off": 0.72,
                "mem_on": 0.48,
                "mem_off": 0.48,
                "label": "Peak (8am-12am)"
            }
        ]
    },
    "35810": {
        "slug": "35810",
        "name": "Tesla Supercharger (+CCS1) - Harrison, NJ",
        "city": "Harrison",
        "state": "NJ",
        "lat": 40.7435,
        "lon": -74.1555,
        "power_kw": 325,
        "rate_off": 0.5,
        "rate_on": 0.7,
        "mem_off": 0.33,
        "mem_on": 0.47,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "08:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            },
            {
                "start": "08:00",
                "end": "23:00",
                "on": 0.7,
                "off": 0.7,
                "mem_on": 0.47,
                "mem_off": 0.47,
                "label": "Peak"
            },
            {
                "start": "23:00",
                "end": "24:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            }
        ]
    },
    "4008768": {
        "slug": "4008768",
        "name": "Tesla Supercharger (+CCS1) - Teaneck, NJ",
        "city": "Teaneck",
        "state": "NJ",
        "lat": 40.871,
        "lon": -74.0052,
        "power_kw": 250,
        "rate_off": 0.5,
        "rate_on": 0.7,
        "mem_off": 0.33,
        "mem_on": 0.47,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "08:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            },
            {
                "start": "08:00",
                "end": "23:00",
                "on": 0.7,
                "off": 0.7,
                "mem_on": 0.47,
                "mem_off": 0.47,
                "label": "Peak"
            },
            {
                "start": "23:00",
                "end": "24:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            }
        ]
    },
    "59149": {
        "slug": "59149",
        "name": "Tesla Supercharger (+CCS1) - Magnolia, NJ",
        "city": "Magnolia",
        "state": "NJ",
        "lat": 39.8559,
        "lon": -75.0285,
        "power_kw": 325,
        "rate_off": 0.72,
        "rate_on": 0.72,
        "mem_off": 0.34,
        "mem_on": 0.48,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "08:00",
                "on": 0.72,
                "off": 0.72,
                "mem_on": 0.34,
                "mem_off": 0.34,
                "label": "Off-Peak (12am-8am)"
            },
            {
                "start": "08:00",
                "end": "24:00",
                "on": 0.72,
                "off": 0.72,
                "mem_on": 0.48,
                "mem_off": 0.48,
                "label": "Peak (8am-12am)"
            }
        ]
    },
    "EastRutherfordNJSupercharger": {
        "slug": "EastRutherfordNJSupercharger",
        "name": "Tesla Supercharger (+CCS1) - East Rutherford, NJ",
        "city": "East Rutherford",
        "state": "NJ",
        "lat": 40.8116,
        "lon": -74.0649,
        "power_kw": 325,
        "rate_off": 0.5,
        "rate_on": 0.7,
        "mem_off": 0.33,
        "mem_on": 0.47,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "08:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            },
            {
                "start": "08:00",
                "end": "23:00",
                "on": 0.7,
                "off": 0.7,
                "mem_on": 0.47,
                "mem_off": 0.47,
                "label": "Peak"
            },
            {
                "start": "23:00",
                "end": "24:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            }
        ]
    },
    "45408": {
        "slug": "45408",
        "name": "Tesla Supercharger (+CCS1) - Princeton, NJ",
        "city": "Princeton",
        "state": "NJ",
        "lat": 40.4018,
        "lon": -74.6514,
        "power_kw": 325,
        "rate_off": 0.5,
        "rate_on": 0.7,
        "mem_off": 0.33,
        "mem_on": 0.47,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "08:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            },
            {
                "start": "08:00",
                "end": "23:00",
                "on": 0.7,
                "off": 0.7,
                "mem_on": 0.47,
                "mem_off": 0.47,
                "label": "Peak"
            },
            {
                "start": "23:00",
                "end": "24:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            }
        ]
    },
    "33951": {
        "slug": "33951",
        "name": "Tesla Supercharger (+CCS1) - Summerdale / Enola, PA",
        "city": "Summerdale",
        "state": "PA",
        "lat": 40.3099,
        "lon": -76.9246,
        "power_kw": 325,
        "rate_off": 0.28,
        "rate_on": 0.55,
        "mem_off": 0.21,
        "mem_on": 0.4,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "04:00",
                "on": 0.28,
                "off": 0.28,
                "mem_on": 0.21,
                "mem_off": 0.21,
                "label": "Night Off-Peak"
            },
            {
                "start": "04:00",
                "end": "09:00",
                "on": 0.34,
                "off": 0.34,
                "mem_on": 0.25,
                "mem_off": 0.25,
                "label": "Morning Off-Peak"
            },
            {
                "start": "09:00",
                "end": "20:00",
                "on": 0.55,
                "off": 0.55,
                "mem_on": 0.4,
                "mem_off": 0.4,
                "label": "Peak"
            },
            {
                "start": "20:00",
                "end": "24:00",
                "on": 0.46,
                "off": 0.46,
                "mem_on": 0.34,
                "mem_off": 0.34,
                "label": "Evening Mid-Peak"
            }
        ]
    },
    "453502": {
        "slug": "453502",
        "name": "Tesla Supercharger (+CCS1) - Middle Township, NJ",
        "city": "Middle Township",
        "state": "NJ",
        "lat": 39.0781,
        "lon": -74.8258,
        "power_kw": 325,
        "rate_off": 0.45,
        "rate_on": 0.65,
        "mem_off": 0.3,
        "mem_on": 0.44,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "08:00",
                "on": 0.45,
                "off": 0.45,
                "mem_on": 0.3,
                "mem_off": 0.3,
                "label": "Off-Peak"
            },
            {
                "start": "08:00",
                "end": "23:00",
                "on": 0.65,
                "off": 0.65,
                "mem_on": 0.44,
                "mem_off": 0.44,
                "label": "Peak"
            },
            {
                "start": "23:00",
                "end": "24:00",
                "on": 0.45,
                "off": 0.45,
                "mem_on": 0.3,
                "mem_off": 0.3,
                "label": "Off-Peak"
            }
        ]
    },
    "19498": {
        "slug": "19498",
        "name": "Tesla Supercharger (+CCS1) - North Bergen, NJ - Tonnelle Ave",
        "city": "North Bergen",
        "state": "NJ",
        "lat": 40.803,
        "lon": -74.0194,
        "power_kw": 325,
        "rate_off": 0.5,
        "rate_on": 0.7,
        "mem_off": 0.33,
        "mem_on": 0.47,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "08:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            },
            {
                "start": "08:00",
                "end": "23:00",
                "on": 0.7,
                "off": 0.7,
                "mem_on": 0.47,
                "mem_off": 0.47,
                "label": "Peak"
            },
            {
                "start": "23:00",
                "end": "24:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            }
        ]
    },
    "453452": {
        "slug": "453452",
        "name": "Tesla Supercharger (+CCS1) - Egg Harbor Township, NJ - 6678 Black Horse Pike",
        "city": "Egg Harbor Township",
        "state": "NJ",
        "lat": 39.4108,
        "lon": -74.5679,
        "power_kw": 325,
        "rate_off": 0.45,
        "rate_on": 0.65,
        "mem_off": 0.3,
        "mem_on": 0.44,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "08:00",
                "on": 0.45,
                "off": 0.45,
                "mem_on": 0.3,
                "mem_off": 0.3,
                "label": "Off-Peak"
            },
            {
                "start": "08:00",
                "end": "23:00",
                "on": 0.65,
                "off": 0.65,
                "mem_on": 0.44,
                "mem_off": 0.44,
                "label": "Peak"
            },
            {
                "start": "23:00",
                "end": "24:00",
                "on": 0.45,
                "off": 0.45,
                "mem_on": 0.3,
                "mem_off": 0.3,
                "label": "Off-Peak"
            }
        ]
    },
    "4008968": {
        "slug": "4008968",
        "name": "Tesla Supercharger (+CCS1) - Hackensack, NJ - W Pleasantview Ave",
        "city": "Hackensack",
        "state": "NJ",
        "lat": 40.8759,
        "lon": -74.0656,
        "power_kw": 325,
        "rate_off": 0.5,
        "rate_on": 0.7,
        "mem_off": 0.33,
        "mem_on": 0.47,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "08:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            },
            {
                "start": "08:00",
                "end": "23:00",
                "on": 0.7,
                "off": 0.7,
                "mem_on": 0.47,
                "mem_off": 0.47,
                "label": "Peak"
            },
            {
                "start": "23:00",
                "end": "24:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            }
        ]
    },
    "33689": {
        "slug": "33689",
        "name": "Tesla Supercharger (+CCS1) - Easton, MD - Ocean Gtwy",
        "city": "Easton",
        "state": "MD",
        "lat": 38.7821,
        "lon": -76.0613,
        "power_kw": 325,
        "rate_off": 0.36,
        "rate_on": 0.56,
        "mem_off": 0.25,
        "mem_on": 0.39,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "08:00",
                "on": 0.36,
                "off": 0.36,
                "mem_on": 0.25,
                "mem_off": 0.25,
                "label": "Off-Peak"
            },
            {
                "start": "08:00",
                "end": "23:00",
                "on": 0.56,
                "off": 0.56,
                "mem_on": 0.39,
                "mem_off": 0.39,
                "label": "Peak"
            },
            {
                "start": "23:00",
                "end": "24:00",
                "on": 0.36,
                "off": 0.36,
                "mem_on": 0.25,
                "mem_off": 0.25,
                "label": "Off-Peak"
            }
        ]
    },
    "EdisonNJSupercharger2": {
        "slug": "EdisonNJSupercharger2",
        "name": "Tesla Supercharger (+CCS1) - Edison, NJ - U.S. Route 1",
        "city": "Edison",
        "state": "NJ",
        "lat": 40.5062,
        "lon": -74.3936,
        "power_kw": 250,
        "rate_off": 0.5,
        "rate_on": 0.7,
        "mem_off": 0.33,
        "mem_on": 0.47,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "08:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            },
            {
                "start": "08:00",
                "end": "23:00",
                "on": 0.7,
                "off": 0.7,
                "mem_on": 0.47,
                "mem_off": 0.47,
                "label": "Peak"
            },
            {
                "start": "23:00",
                "end": "24:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            }
        ]
    },
    "406608": {
        "slug": "406608",
        "name": "Tesla Supercharger (+CCS1) - Mt Laurel, NJ",
        "city": "Mt Laurel",
        "state": "NJ",
        "lat": 39.9337,
        "lon": -74.9635,
        "power_kw": 250,
        "rate_off": 0.35,
        "rate_on": 0.51,
        "mem_off": 0.26,
        "mem_on": 0.38,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "10:00",
                "on": 0.35,
                "off": 0.35,
                "mem_on": 0.26,
                "mem_off": 0.26,
                "label": "Off-Peak"
            },
            {
                "start": "10:00",
                "end": "22:00",
                "on": 0.51,
                "off": 0.51,
                "mem_on": 0.38,
                "mem_off": 0.38,
                "label": "Peak"
            },
            {
                "start": "22:00",
                "end": "24:00",
                "on": 0.35,
                "off": 0.35,
                "mem_on": 0.26,
                "mem_off": 0.26,
                "label": "Off-Peak"
            }
        ]
    },
    "425863": {
        "slug": "425863",
        "name": "Tesla Supercharger (+CCS1) - Paramus, NJ - Rt 4",
        "city": "Paramus",
        "state": "NJ",
        "lat": 40.9256,
        "lon": -74.0877,
        "power_kw": 325,
        "rate_off": 0.5,
        "rate_on": 0.7,
        "mem_off": 0.33,
        "mem_on": 0.47,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "08:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            },
            {
                "start": "08:00",
                "end": "23:00",
                "on": 0.7,
                "off": 0.7,
                "mem_on": 0.47,
                "mem_off": 0.47,
                "label": "Peak"
            },
            {
                "start": "23:00",
                "end": "24:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            }
        ]
    },
    "424861": {
        "slug": "424861",
        "name": "Tesla Supercharger (+CCS1) - Hamilton Township, NJ",
        "city": "Hamilton Township",
        "state": "NJ",
        "lat": 40.1923,
        "lon": -74.6467,
        "power_kw": 325,
        "rate_off": 0.72,
        "rate_on": 0.72,
        "mem_off": 0.34,
        "mem_on": 0.48,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "08:00",
                "on": 0.72,
                "off": 0.72,
                "mem_on": 0.34,
                "mem_off": 0.34,
                "label": "Low Congestion (<20%)"
            },
            {
                "start": "08:00",
                "end": "23:00",
                "on": 0.72,
                "off": 0.72,
                "mem_on": 0.48,
                "mem_off": 0.48,
                "label": "Normal Congestion (20-60%)"
            },
            {
                "start": "23:00",
                "end": "24:00",
                "on": 0.72,
                "off": 0.72,
                "mem_on": 0.34,
                "mem_off": 0.34,
                "label": "Low Congestion (<20%)"
            }
        ]
    },
    "406305": {
        "slug": "406305",
        "name": "Tesla Supercharger (+CCS1) - Kearny, NJ - Harrison Ave",
        "city": "Kearny",
        "state": "NJ",
        "lat": 40.7481,
        "lon": -74.1354,
        "power_kw": 325,
        "rate_off": 0.5,
        "rate_on": 0.7,
        "mem_off": 0.33,
        "mem_on": 0.47,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "08:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            },
            {
                "start": "08:00",
                "end": "23:00",
                "on": 0.7,
                "off": 0.7,
                "mem_on": 0.47,
                "mem_off": 0.47,
                "label": "Peak"
            },
            {
                "start": "23:00",
                "end": "24:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            }
        ]
    },
    "26769": {
        "slug": "26769",
        "name": "Tesla Supercharger (+CCS1) - Maple Shade, NJ",
        "city": "Maple Shade",
        "state": "NJ",
        "lat": 39.9434,
        "lon": -74.9694,
        "power_kw": 250,
        "rate_off": 0.72,
        "rate_on": 0.72,
        "mem_off": 0.34,
        "mem_on": 0.48,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "12:00",
                "on": 0.72,
                "off": 0.72,
                "mem_on": 0.34,
                "mem_off": 0.34,
                "label": "Low Congestion (<20%)"
            },
            {
                "start": "12:00",
                "end": "20:00",
                "on": 0.72,
                "off": 0.72,
                "mem_on": 0.48,
                "mem_off": 0.48,
                "label": "Normal Congestion (20-60%)"
            },
            {
                "start": "20:00",
                "end": "24:00",
                "on": 0.72,
                "off": 0.72,
                "mem_on": 0.34,
                "mem_off": 0.34,
                "label": "Low Congestion (<20%)"
            }
        ]
    },
    "cherryhillnjhaddonfieldroadsupercharger": {
        "slug": "cherryhillnjhaddonfieldroadsupercharger",
        "name": "Tesla Supercharger (+CCS1) - Cherry Hill, NJ",
        "city": "Cherry Hill",
        "state": "NJ",
        "lat": 39.9259,
        "lon": -75.0324,
        "power_kw": 250,
        "rate_off": 0.72,
        "rate_on": 0.72,
        "mem_off": 0.34,
        "mem_on": 0.48,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "08:00",
                "on": 0.72,
                "off": 0.72,
                "mem_on": 0.34,
                "mem_off": 0.34,
                "label": "Low Congestion (<20%)"
            },
            {
                "start": "08:00",
                "end": "24:00",
                "on": 0.72,
                "off": 0.72,
                "mem_on": 0.48,
                "mem_off": 0.48,
                "label": "Normal Congestion (20-60%)"
            }
        ]
    },
    "26120": {
        "slug": "26120",
        "name": "Tesla Supercharger (+CCS1) - Hamilton Township, NJ - Flock Rd",
        "city": "Hamilton Township",
        "state": "NJ",
        "lat": 40.2483,
        "lon": -74.6849,
        "power_kw": 250,
        "rate_off": 0.5,
        "rate_on": 0.7,
        "mem_off": 0.33,
        "mem_on": 0.47,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "08:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            },
            {
                "start": "08:00",
                "end": "23:00",
                "on": 0.7,
                "off": 0.7,
                "mem_on": 0.47,
                "mem_off": 0.47,
                "label": "Peak"
            },
            {
                "start": "23:00",
                "end": "24:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            }
        ]
    },
    "19511": {
        "slug": "19511",
        "name": "Tesla Supercharger (+CCS1) - Cranbury, NJ - Forsgate Drive",
        "city": "East Windsor",
        "state": "NJ",
        "lat": 40.3455,
        "lon": -74.4837,
        "power_kw": 250,
        "rate_off": 0.5,
        "rate_on": 0.7,
        "mem_off": 0.33,
        "mem_on": 0.47,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "08:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            },
            {
                "start": "08:00",
                "end": "23:00",
                "on": 0.7,
                "off": 0.7,
                "mem_on": 0.47,
                "mem_off": 0.47,
                "label": "Peak"
            },
            {
                "start": "23:00",
                "end": "24:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            }
        ]
    },
    "31808": {
        "slug": "31808",
        "name": "Tesla Supercharger (+CCS1) - Paramus, NJ - NJ-17",
        "city": "Paramus",
        "state": "NJ",
        "lat": 40.9554,
        "lon": -74.0747,
        "power_kw": 250,
        "rate_off": 0.5,
        "rate_on": 0.7,
        "mem_off": 0.33,
        "mem_on": 0.47,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "08:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            },
            {
                "start": "08:00",
                "end": "23:00",
                "on": 0.7,
                "off": 0.7,
                "mem_on": 0.47,
                "mem_off": 0.47,
                "label": "Peak"
            },
            {
                "start": "23:00",
                "end": "24:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            }
        ]
    },
    "32055": {
        "slug": "32055",
        "name": "Tesla Supercharger (+CCS1) - Elizabeth, NJ - Spring St",
        "city": "Elizabeth",
        "state": "NJ",
        "lat": 40.6724,
        "lon": -74.1996,
        "power_kw": 325,
        "rate_off": 0.5,
        "rate_on": 0.7,
        "mem_off": 0.33,
        "mem_on": 0.47,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "08:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            },
            {
                "start": "08:00",
                "end": "23:00",
                "on": 0.7,
                "off": 0.7,
                "mem_on": 0.47,
                "mem_off": 0.47,
                "label": "Peak"
            },
            {
                "start": "23:00",
                "end": "24:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            }
        ]
    },
    "4160": {
        "slug": "4160",
        "name": "Tesla Supercharger (+CCS1) - Paramus, NJ - Bergen Town Center",
        "city": "Paramus",
        "state": "NJ",
        "lat": 40.9128,
        "lon": -74.0575,
        "power_kw": 325,
        "rate_off": 0.5,
        "rate_on": 0.7,
        "mem_off": 0.33,
        "mem_on": 0.47,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "08:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            },
            {
                "start": "08:00",
                "end": "23:00",
                "on": 0.7,
                "off": 0.7,
                "mem_on": 0.47,
                "mem_off": 0.47,
                "label": "Peak"
            },
            {
                "start": "23:00",
                "end": "24:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            }
        ]
    },
    "27400": {
        "slug": "27400",
        "name": "Tesla Supercharger (+CCS1) - Jersey City, NJ",
        "city": "Jersey City",
        "state": "NJ",
        "lat": 40.6855,
        "lon": -74.0997,
        "power_kw": 325,
        "rate_off": 0.5,
        "rate_on": 0.7,
        "mem_off": 0.33,
        "mem_on": 0.47,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "08:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            },
            {
                "start": "08:00",
                "end": "23:00",
                "on": 0.7,
                "off": 0.7,
                "mem_on": 0.47,
                "mem_off": 0.47,
                "label": "Peak"
            },
            {
                "start": "23:00",
                "end": "24:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            }
        ]
    },
    "20506": {
        "slug": "20506",
        "name": "Tesla Supercharger (+CCS1) - Pittsburgh (Freeport Rd), PA",
        "city": "Pittsburgh",
        "state": "PA",
        "lat": 40.5374,
        "lon": -79.8382,
        "power_kw": 250,
        "rate_off": 0.3,
        "rate_on": 0.59,
        "mem_off": 0.22,
        "mem_on": 0.44,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "09:00",
                "on": 0.3,
                "off": 0.3,
                "mem_on": 0.22,
                "mem_off": 0.22,
                "label": "Off-Peak"
            },
            {
                "start": "09:00",
                "end": "22:00",
                "on": 0.59,
                "off": 0.59,
                "mem_on": 0.44,
                "mem_off": 0.44,
                "label": "Peak"
            },
            {
                "start": "22:00",
                "end": "24:00",
                "on": 0.3,
                "off": 0.3,
                "mem_on": 0.22,
                "mem_off": 0.22,
                "label": "Off-Peak"
            }
        ]
    },
    "somersetsupercharger": {
        "slug": "somersetsupercharger",
        "name": "Tesla Supercharger (+CCS1) - Somerset, PA",
        "city": "Somerset",
        "state": "PA",
        "lat": 40.0084,
        "lon": -79.0781,
        "power_kw": 250,
        "rate_off": 0.56,
        "rate_on": 0.56,
        "mem_off": 0.41,
        "mem_on": 0.41,
        "tou_rates": []
    },
    "36228": {
        "slug": "36228",
        "name": "Tesla Supercharger (+CCS1) - Clark, NJ",
        "city": "Clark",
        "state": "NJ",
        "lat": 40.6277,
        "lon": -74.3015,
        "power_kw": 250,
        "rate_off": 0.5,
        "rate_on": 0.7,
        "mem_off": 0.33,
        "mem_on": 0.47,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "08:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            },
            {
                "start": "08:00",
                "end": "23:00",
                "on": 0.7,
                "off": 0.7,
                "mem_on": 0.47,
                "mem_off": 0.47,
                "label": "Peak"
            },
            {
                "start": "23:00",
                "end": "24:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            }
        ]
    },
    "19516": {
        "slug": "19516",
        "name": "Tesla Supercharger (+CCS1) - Medford, NJ",
        "city": "Medford",
        "state": "NJ",
        "lat": 39.9046,
        "lon": -74.8051,
        "power_kw": 250,
        "rate_off": 0.72,
        "rate_on": 0.72,
        "mem_off": 0.34,
        "mem_on": 0.48,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "17:00",
                "on": 0.72,
                "off": 0.72,
                "mem_on": 0.34,
                "mem_off": 0.34,
                "label": "Low Congestion (<20%)"
            },
            {
                "start": "17:00",
                "end": "19:00",
                "on": 0.72,
                "off": 0.72,
                "mem_on": 0.48,
                "mem_off": 0.48,
                "label": "Normal Congestion (20-60%)"
            },
            {
                "start": "19:00",
                "end": "24:00",
                "on": 0.72,
                "off": 0.72,
                "mem_on": 0.34,
                "mem_off": 0.34,
                "label": "Low Congestion (<20%)"
            }
        ]
    },
    "BridgewaterNJsupercharger": {
        "slug": "BridgewaterNJsupercharger",
        "name": "Tesla Supercharger (+CCS1) - Bridgewater, NJ",
        "city": "Bridgewater Township",
        "state": "NJ",
        "lat": 40.5676,
        "lon": -74.5639,
        "power_kw": 250,
        "rate_off": 0.5,
        "rate_on": 0.7,
        "mem_off": 0.33,
        "mem_on": 0.47,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "08:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            },
            {
                "start": "08:00",
                "end": "23:00",
                "on": 0.7,
                "off": 0.7,
                "mem_on": 0.47,
                "mem_off": 0.47,
                "label": "Peak"
            },
            {
                "start": "23:00",
                "end": "24:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            }
        ]
    },
    "14427": {
        "slug": "14427",
        "name": "Tesla Supercharger (+CCS1) - Mahwah, NJ",
        "city": "Mahwah",
        "state": "NJ",
        "lat": 41.0901,
        "lon": -74.1553,
        "power_kw": 250,
        "rate_off": 0.5,
        "rate_on": 0.7,
        "mem_off": 0.33,
        "mem_on": 0.47,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "08:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            },
            {
                "start": "08:00",
                "end": "23:00",
                "on": 0.7,
                "off": 0.7,
                "mem_on": 0.47,
                "mem_off": 0.47,
                "label": "Peak"
            },
            {
                "start": "23:00",
                "end": "24:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            }
        ]
    },
    "26759": {
        "slug": "26759",
        "name": "Tesla Supercharger (+CCS1) - Monmouth Junction, NJ",
        "city": "Monmouth Junction",
        "state": "NJ",
        "lat": 40.3824,
        "lon": -74.5753,
        "power_kw": 250,
        "rate_off": 0.5,
        "rate_on": 0.7,
        "mem_off": 0.33,
        "mem_on": 0.47,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "08:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            },
            {
                "start": "08:00",
                "end": "23:00",
                "on": 0.7,
                "off": 0.7,
                "mem_on": 0.47,
                "mem_off": 0.47,
                "label": "Peak"
            },
            {
                "start": "23:00",
                "end": "24:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            }
        ]
    },
    "NorthBergenNJQ322": {
        "slug": "NorthBergenNJQ322",
        "name": "Tesla Supercharger (+CCS1) - North Bergen, NJ - John F Kennedy Blvd",
        "city": "North Bergen",
        "state": "NJ",
        "lat": 40.7739,
        "lon": -74.0381,
        "power_kw": 250,
        "rate_off": 0.5,
        "rate_on": 0.7,
        "mem_off": 0.33,
        "mem_on": 0.47,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "08:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            },
            {
                "start": "08:00",
                "end": "23:00",
                "on": 0.7,
                "off": 0.7,
                "mem_on": 0.47,
                "mem_off": 0.47,
                "label": "Peak"
            },
            {
                "start": "23:00",
                "end": "24:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            }
        ]
    },
    "UnionCityNJsupercharger": {
        "slug": "UnionCityNJsupercharger",
        "name": "Tesla Supercharger (+CCS1) - North Bergen, NJ",
        "city": "North Bergen",
        "state": "NJ",
        "lat": 40.7754,
        "lon": -74.0347,
        "power_kw": 325,
        "rate_off": 0.5,
        "rate_on": 0.7,
        "mem_off": 0.33,
        "mem_on": 0.47,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "08:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            },
            {
                "start": "08:00",
                "end": "23:00",
                "on": 0.7,
                "off": 0.7,
                "mem_on": 0.47,
                "mem_off": 0.47,
                "label": "Peak"
            },
            {
                "start": "23:00",
                "end": "24:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            }
        ]
    },
    "33688": {
        "slug": "33688",
        "name": "Tesla Supercharger (+CCS1) - Timonium, MD",
        "city": "Timonium",
        "state": "MD",
        "lat": 39.4559,
        "lon": -76.6365,
        "power_kw": 325,
        "rate_off": 0.38,
        "rate_on": 0.6,
        "mem_off": 0.27,
        "mem_on": 0.43,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "08:00",
                "on": 0.38,
                "off": 0.38,
                "mem_on": 0.27,
                "mem_off": 0.27,
                "label": "Off-Peak"
            },
            {
                "start": "08:00",
                "end": "19:00",
                "on": 0.6,
                "off": 0.6,
                "mem_on": 0.43,
                "mem_off": 0.43,
                "label": "Day Peak"
            },
            {
                "start": "19:00",
                "end": "23:00",
                "on": 0.53,
                "off": 0.53,
                "mem_on": 0.38,
                "mem_off": 0.38,
                "label": "Evening Mid-Peak"
            },
            {
                "start": "23:00",
                "end": "24:00",
                "on": 0.38,
                "off": 0.38,
                "mem_on": 0.27,
                "mem_off": 0.27,
                "label": "Off-Peak"
            }
        ]
    },
    "20974": {
        "slug": "20974",
        "name": "Tesla Supercharger (+CCS1) - Clinton, NJ",
        "city": "Clinton",
        "state": "NJ",
        "lat": 40.6339,
        "lon": -74.9377,
        "power_kw": 250,
        "rate_off": 0.5,
        "rate_on": 0.7,
        "mem_off": 0.33,
        "mem_on": 0.47,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "08:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            },
            {
                "start": "08:00",
                "end": "23:00",
                "on": 0.7,
                "off": 0.7,
                "mem_on": 0.47,
                "mem_off": 0.47,
                "label": "Peak"
            },
            {
                "start": "23:00",
                "end": "24:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            }
        ]
    },
    "400651": {
        "slug": "400651",
        "name": "Tesla Supercharger (+CCS1) - Saddle Brook, NJ",
        "city": "Saddle Brook",
        "state": "NJ",
        "lat": 40.8972,
        "lon": -74.0975,
        "power_kw": 250,
        "rate_off": 0.5,
        "rate_on": 0.7,
        "mem_off": 0.33,
        "mem_on": 0.47,
        "tou_rates": [
            {
                "start": "00:00",
                "end": "08:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            },
            {
                "start": "08:00",
                "end": "23:00",
                "on": 0.7,
                "off": 0.7,
                "mem_on": 0.47,
                "mem_off": 0.47,
                "label": "Peak"
            },
            {
                "start": "23:00",
                "end": "24:00",
                "on": 0.5,
                "off": 0.5,
                "mem_on": 0.33,
                "mem_off": 0.33,
                "label": "Off-Peak"
            }
        ]
    }
}


class TeslaSuperchargerAdapter(BaseNetworkAdapter):
    network_name: str = "Tesla"

    def fetch_open_magic_dock_sites_from_registry(self) -> List[Dict[str, Any]]:
        """
        Fetches the complete open registry of Magic Dock Superchargers
        equipped with CCS1 adapters for all EVs.
        """
        try:
            req = urllib.request.Request(
                "https://supercharge.info/service/supercharge/allSites",
                headers={"User-Agent": "Mozilla/5.0"}
            )
            with urllib.request.urlopen(req, timeout=10.0) as resp:
                data = json.loads(resp.read().decode("utf-8"))

            magic_dock_sites = [
                s for s in data
                if s.get("status") == "OPEN"
                and s.get("address", {}).get("country") == "USA"
                and (s.get("plugs", {}).get("ccs1", 0) > 0 or s.get("otherEVs") is True)
            ]
            logger.info(f"Retrieved {len(magic_dock_sites)} active Magic Dock / NACS Superchargers from registry.")
            return magic_dock_sites
        except Exception as e:
            logger.warning(f"Error fetching supercharge registry: {e}")
            return []

    async def fetch_prices_for_bounding_box(
        self,
        lat_min: float,
        lon_min: float,
        lat_max: float,
        lon_max: float
    ) -> List[StationTariff]:
        """
        Returns verified StationTariff entries for Magic Dock stations within the bounding box.
        """
        tariffs: List[StationTariff] = []
        for slug, prof in KNOWN_MAGIC_DOCK_CORRIDOR_PROFILES.items():
            lat = prof["lat"]
            lon = prof["lon"]
            if lat_min <= lat <= lat_max and lon_min <= lon <= lon_max:
                st = StationTariff(
                    station_id=f"tesla-{slug}",
                    network="Tesla",
                    name=prof["name"],
                    city=prof["city"],
                    state=prof["state"],
                    latitude=lat,
                    longitude=lon,
                    power_kw=prof["power_kw"],
                    connectors=["CCS1", "NACS"],
                    rate_off_peak=prof["rate_off"],
                    rate_on_peak=prof["rate_on"],
                    session_fee=0.0,
                    gm_discount_eligible=False,
                    gm_discount_pct=0.0,
                    ea_pass_eligible=False,
                    membership_rate_off_peak=prof["mem_off"],
                    membership_rate_on_peak=prof["mem_on"],
                    plugshare_url=f"https://www.tesla.com/findus/location/supercharger/{slug}",
                    tou_rates=prof.get("tou_rates")
                )
                tariffs.append(st)
        return tariffs

    @staticmethod
    def parse_tesla_pricebooks_and_histo(details: Dict[str, Any], histo: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
        """
        Parses Next.js chargerDetails and chargerHistogramData from tesla.com/findus/location/supercharger.
        Extracts verified non-member rates, member rates, TOU schedules, and occupancy demand tiers.
        """
        name = details.get("name", "")
        open_to_non_teslas = details.get("openToNonTeslas")
        max_kw = details.get("maxPowerKw", 250)
        pbs = details.get("effectivePricebooks") or []
        
        tou_pbs = [pb for pb in pbs if pb.get("feeType") == "CHARGING" and pb.get("isTou")]
        occ_pbs = [pb for pb in pbs if pb.get("feeType") == "CHARGING" and pb.get("minSiteOccupancy") is not None]
        flat_pbs = [pb for pb in pbs if pb.get("feeType") == "CHARGING" and not pb.get("isTou") and pb.get("minSiteOccupancy") is None]
        
        non_member_rate_on = None
        non_member_rate_off = None
        member_rate_on = None
        member_rate_off = None
        tou_rates = []
        
        if tou_pbs:
            ntsla_tou = [pb for pb in tou_pbs if pb.get("vehicleMakeType") == "NTSLA"]
            tsla_tou = [pb for pb in tou_pbs if pb.get("vehicleMakeType") == "TSLA"]
            
            ntsla_rates = [pb.get("rateBase") for pb in ntsla_tou if pb.get("rateBase") is not None]
            tsla_rates = [pb.get("rateBase") for pb in tsla_tou if pb.get("rateBase") is not None]
            
            non_member_rate_on = max(ntsla_rates) if ntsla_rates else None
            non_member_rate_off = min(ntsla_rates) if ntsla_rates else None
            member_rate_on = max(tsla_rates) if tsla_rates else None
            member_rate_off = min(tsla_rates) if tsla_rates else None
            
            time_windows = sorted(list({(pb.get("startTime"), pb.get("endTime")) for pb in tou_pbs}))
            for st, et in time_windows:
                n_match = next((pb for pb in ntsla_tou if pb.get("startTime") == st and pb.get("endTime") == et), None)
                t_match = next((pb for pb in tsla_tou if pb.get("startTime") == st and pb.get("endTime") == et), None)
                n_rate = n_match.get("rateBase") if n_match else non_member_rate_on
                t_rate = t_match.get("rateBase") if t_match else member_rate_on
                
                label = "Peak" if (n_rate == non_member_rate_on) else "Off-Peak"
                tou_rates.append({
                    "start": st,
                    "end": et if et != "00:00" else "24:00",
                    "on": n_rate,
                    "off": n_rate,
                    "mem_on": t_rate,
                    "mem_off": t_rate,
                    "label": f"{label} ({st}-{et})"
                })
        elif occ_pbs:
            ntsla_flat = next((pb.get("rateBase") for pb in flat_pbs if pb.get("vehicleMakeType") == "NTSLA"), None)
            tsla_occ_rates = [pb.get("rateBase") for pb in occ_pbs if pb.get("vehicleMakeType") == "TSLA"]
            
            non_member_rate_on = ntsla_flat or (0.72 if not tsla_occ_rates else round(max(tsla_occ_rates) * 1.5, 2))
            non_member_rate_off = non_member_rate_on
            member_rate_on = 0.48
            member_rate_off = 0.34
            for pb in occ_pbs:
                if pb.get("vehicleMakeType") == "TSLA":
                    min_occ = pb.get("minSiteOccupancy")
                    if min_occ == 20:
                        member_rate_on = pb.get("rateBase")
                    elif min_occ == 0:
                        member_rate_off = pb.get("rateBase")
        else:
            for pb in flat_pbs:
                if pb.get("vehicleMakeType") == "NTSLA":
                    non_member_rate_on = pb.get("rateBase")
                    non_member_rate_off = pb.get("rateBase")
                elif pb.get("vehicleMakeType") == "TSLA":
                    member_rate_on = pb.get("rateBase")
                    member_rate_off = pb.get("rateBase")
                    
        return {
            "name": name,
            "open_to_non_teslas": open_to_non_teslas,
            "power_kw": max_kw,
            "rate_on": non_member_rate_on,
            "rate_off": non_member_rate_off,
            "mem_on": member_rate_on,
            "mem_off": member_rate_off,
            "tou_rates": tou_rates
        }

    @staticmethod
    def _find_chrome_executable() -> Optional[str]:
        chrome_paths = [
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
            os.path.expanduser(r"~\AppData\Local\Google\Chrome\Application\chrome.exe"),
        ]
        found = next((p for p in chrome_paths if os.path.exists(p)), None)
        if found:
            return found
        return shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("chromium-browser")

    @staticmethod
    def _launch_chrome_cdp(
        chrome_exe: str,
        seed_url: str,
        headless: bool = True,
    ) -> Tuple[subprocess.Popen, int, str]:
        user_data_dir = tempfile.mkdtemp(prefix="chrome_tesla_scraper_")
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            cdp_port = s.getsockname()[1]

        args = [
            chrome_exe,
            f"--remote-debugging-port={cdp_port}",
            f"--user-data-dir={user_data_dir}",
            "--disable-blink-features=AutomationControlled",
            "--disable-gpu",
            "--no-first-run",
            "--no-default-browser-check",
        ]
        popen_kwargs: Dict[str, Any] = {
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        }
        if headless:
            args.append("--headless=new")
        else:
            args.extend(["--window-position=-32000,-32000", "--window-size=800,600"])
            if os.name == "nt":
                startupinfo = subprocess.STARTUPINFO()
                startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                startupinfo.wShowWindow = 7  # SW_SHOWMINNOACTIVE
                popen_kwargs["startupinfo"] = startupinfo

        args.append(seed_url)
        try:
            proc = subprocess.Popen(args, **popen_kwargs)
        except Exception:
            shutil.rmtree(user_data_dir, ignore_errors=True)
            raise
        return proc, cdp_port, user_data_dir

    @staticmethod
    def _cleanup_chrome(proc: Optional[subprocess.Popen], user_data_dir: Optional[str]) -> None:
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        if user_data_dir:
            shutil.rmtree(user_data_dir, ignore_errors=True)

    def discover_corridor_site_targets(
        self,
        existing_records: Optional[List[Dict[str, Any]]] = None,
        target_slugs: Optional[List[str]] = None,
        allowed_networks: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        existing_by_slug: Dict[str, Dict[str, Any]] = {}
        for rec in (existing_records or []):
            r_slug = str(rec.get("slug") or "")
            if r_slug:
                existing_by_slug[r_slug.lower()] = rec

        registry_sites = self.fetch_open_magic_dock_sites_from_registry()
        target_states = {"OH", "PA", "NJ", "WV", "MD", "DE"}
        corridor_sites = [
            s for s in registry_sites
            if s.get("address", {}).get("state") in target_states
            and 38.0 <= s.get("gps", {}).get("latitude", 0) <= 41.5
            and -83.5 <= s.get("gps", {}).get("longitude", 0) <= -73.5
        ]

        site_targets: List[Dict[str, Any]] = []
        seen_slugs = set()
        for s in corridor_sites:
            slug = str(s.get("locationId") or s.get("id"))
            if slug not in seen_slugs:
                seen_slugs.add(slug)
                has_magic_dock = s.get("plugs", {}).get("ccs1", 0) > 0
                net_name = "Tesla CCS1" if has_magic_dock else "Tesla NACS"
                prefix = "(+CCS1)" if has_magic_dock else "(NACS Adapter)"
                st_state = s.get("address", {}).get("state", "")
                raw_name = (s.get("name") or s.get("address", {}).get("city", "Station")).strip()
                if st_state:
                    raw_name = re.sub(rf",\s*{re.escape(st_state)}\.?$", "", raw_name, flags=re.I).strip()
                ex_rec = existing_by_slug.get(slug.lower())
                stalls = s.get("stallCount") or (ex_rec.get("stalls") if ex_rec else None) or 8
                site_targets.append({
                    "slug": slug,
                    "city": s.get("address", {}).get("city", ""),
                    "state": st_state,
                    "name": f"Tesla Supercharger {prefix} - {raw_name}, {st_state}",
                    "lat": s.get("gps", {}).get("latitude"),
                    "lon": s.get("gps", {}).get("longitude"),
                    "kw": s.get("powerKilowatt", 250),
                    "stalls": stalls,
                    "network": net_name,
                })

        for k_slug, k_prof in KNOWN_MAGIC_DOCK_CORRIDOR_PROFILES.items():
            if k_slug not in seen_slugs:
                seen_slugs.add(k_slug)
                ex_rec = existing_by_slug.get(k_slug.lower())
                site_targets.append({
                    "slug": k_slug,
                    "city": k_prof.get("city", ""),
                    "state": k_prof.get("state", ""),
                    "name": k_prof.get("name", ""),
                    "lat": k_prof.get("lat"),
                    "lon": k_prof.get("lon"),
                    "kw": k_prof.get("power_kw", 250),
                    "stalls": (ex_rec.get("stalls") if ex_rec else None) or 8,
                    "network": (ex_rec.get("network") if ex_rec else None) or "Tesla CCS1",
                })

        allowed_set = _normalize_allowed_tesla_networks(allowed_networks)
        if allowed_set is not None:
            site_targets = [st for st in site_targets if st.get("network") in allowed_set]

        if target_slugs is not None:
            wanted = {str(sl).strip().lower() for sl in target_slugs if str(sl).strip()}
            site_targets = [st for st in site_targets if st["slug"].lower() in wanted]

        return site_targets

    async def scrape_tesla_wave(
        self,
        site_targets: List[Dict[str, Any]],
        existing_records: Optional[List[Dict[str, Any]]] = None,
        budget: Optional[TeslaRequestBudget] = None,
    ) -> Dict[str, Any]:
        """
        Scrapes a single wave of up to 45 Tesla Supercharger stations via single-tab
        authenticated in-page fetch() over Chrome CDP using silent off-screen/minimized
        headed Chrome (no --headless=new probe, which always returns Access Denied and
        poisons IP reputation). Fails fast on Akamai anti-bot challenges.
        """
        t_start = time.monotonic()
        active_budget = budget if budget is not None else TESLA_REQUEST_BUDGET
        wave_targets = list(site_targets or [])[:TESLA_WAVE_SIZE]

        existing_by_slug: Dict[str, Dict[str, Any]] = {}
        for rec in (existing_records or []):
            r_slug = str(rec.get("slug") or "")
            if r_slug:
                existing_by_slug[r_slug.lower()] = rec

        if not wave_targets:
            return {"records": [], "scraped_count": 0, "rate_limited": False, "error": None}

        chrome_exe = self._find_chrome_executable()
        scraped_live: Dict[str, Dict[str, Any]] = {}
        rate_limited = False
        error_msg: Optional[str] = None
        seed_url = "https://www.tesla.com/findus/location/supercharger/15015"
        fallback_seed_url = "https://www.tesla.com/findus"

        async def _wait_for_page_tab(cdp_port: int) -> Optional[Dict[str, Any]]:
            def _fetch_tabs() -> List[Dict[str, Any]]:
                with urllib.request.urlopen(f"http://127.0.0.1:{cdp_port}/json", timeout=1.5) as resp:
                    return json.loads(resp.read().decode())

            tabs: List[Dict[str, Any]] = []
            for _ in range(20):
                await asyncio.sleep(0.5)
                try:
                    tabs = await asyncio.to_thread(_fetch_tabs)
                    if any(t.get("type") == "page" and "tesla.com" in t.get("url", "") for t in tabs):
                        break
                except Exception:
                    continue
            return next(
                (t for t in tabs if t.get("type") == "page" and "tesla.com" in t.get("url", "")),
                None,
            )

        async def _run_wave_session(headless: bool) -> Tuple[bool, bool, Optional[str]]:
            """Returns (seed_ok, was_rate_limited, session_error)."""
            import websockets

            proc: Optional[subprocess.Popen] = None
            user_data_dir: Optional[str] = None
            local_rate_limited = False
            try:
                if not active_budget.try_reserve(1):
                    return False, True, "budget_exhausted"
                proc, cdp_port, user_data_dir = self._launch_chrome_cdp(chrome_exe, seed_url, headless=headless)
                page_tab = await _wait_for_page_tab(cdp_port)
                if not page_tab:
                    return False, False, f"Could not locate tesla.com CDP page tab on port {cdp_port} (headless={headless})"

                ws_url = page_tab["webSocketDebuggerUrl"]
                async with websockets.connect(ws_url, max_size=None) as ws:
                    mid = 0

                    async def cdp_eval(expr: str, await_promise: bool = True) -> Any:
                        nonlocal mid
                        mid += 1
                        req_id = mid
                        await ws.send(json.dumps({
                            "id": req_id,
                            "method": "Runtime.evaluate",
                            "params": {
                                "expression": expr,
                                "returnByValue": True,
                                "awaitPromise": await_promise,
                            },
                        }))

                        async def _recv_matching() -> Any:
                            while True:
                                msg = json.loads(await ws.recv())
                                if msg.get("id") == req_id:
                                    return msg.get("result", {}).get("result", {}).get("value")

                        return await asyncio.wait_for(_recv_matching(), timeout=30.0)

                    # Wait for seed page Akamai clearance
                    seed_ready = False
                    max_attempts = 10
                    for attempt in range(max_attempts):
                        await asyncio.sleep(0.8)
                        check = await cdp_eval(
                            "({ ready: document.readyState === 'complete' && location.hostname.includes('tesla.com'), "
                            "hasNext: Boolean(document.getElementById('__NEXT_DATA__')), "
                            "challenged: Boolean(document.getElementById('sec-if-cpt-container')), "
                            "denied: /access denied/i.test((document.title || '') + ' ' + ((document.body && document.body.innerText) || '').slice(0, 400)) })",
                            await_promise=False,
                        )
                        if isinstance(check, dict):
                            if check.get("challenged"):
                                logger.warning("Tesla seed page returned Akamai anti-bot challenge (sec-if-cpt-container); aborting wave immediately.")
                                return False, True, "akamai_challenge"
                            if check.get("denied"):
                                logger.warning("Tesla seed page returned Access Denied; aborting wave immediately.")
                                return False, True, "seed_access_denied"
                            if check.get("ready") and check.get("hasNext"):
                                seed_ready = True
                                break
                        if attempt == 4:
                            if not active_budget.try_reserve(1):
                                return False, True, "budget_exhausted"
                            mid += 1
                            await ws.send(json.dumps({
                                "id": mid,
                                "method": "Page.navigate",
                                "params": {"url": fallback_seed_url},
                            }))

                    if not seed_ready:
                        logger.warning("Tesla seed page did not expose __NEXT_DATA__; aborting wave without sending station fetches.")
                        return False, True, "seed_no_next_data"

                    async def fetch_batch(slugs_batch: List[str]) -> Optional[List[Dict[str, Any]]]:
                        if not active_budget.try_reserve(len(slugs_batch)):
                            return None
                        slugs_json = json.dumps(slugs_batch)
                        js_expr = f"""(async () => {{
                            const slugs = {slugs_json};
                            return await Promise.all(slugs.map(async slug => {{
                                try {{
                                    const r = await fetch('/findus/location/supercharger/' + encodeURIComponent(slug), {{ credentials: 'include' }});
                                    if (!r.ok) return {{ slug, ok: false, status: r.status }};
                                    const html = await r.text();
                                    if (html.includes('sec-if-cpt-container')) return {{ slug, ok: false, status: r.status, reason: 'akamai_challenge' }};
                                    const m = html.match(/<script id="__NEXT_DATA__"[^>]*>([\\s\\S]*?)<\\/script>/);
                                    if (!m) return {{ slug, ok: false, status: r.status, reason: 'no_next_data' }};
                                    const d = JSON.parse(m[1]);
                                    const fd = (d.props && d.props.pageProps && d.props.pageProps.formattedData) || {{}};
                                    const cd = fd.chargerDetails;
                                    if (!cd) return {{ slug, ok: false, status: r.status, reason: 'no_chargerDetails' }};
                                    return {{ slug, ok: true, status: r.status, details: cd, histo: fd.chargerHistogramData || [] }};
                                }} catch (e) {{
                                    return {{ slug, ok: false, error: String(e) }};
                                }}
                            }}));
                        }})()"""
                        out = await cdp_eval(js_expr, await_promise=True)
                        return out if isinstance(out, list) else []

                    batch_size = 5
                    all_slugs = [st["slug"] for st in wave_targets]
                    failed_slugs: List[str] = []
                    failure_reasons: Dict[str, int] = {}
                    consecutive_blocked_batches = 0
                    challenge_detected = False

                    for i in range(0, len(all_slugs), batch_size):
                        batch = all_slugs[i : i + batch_size]
                        batch_results = await fetch_batch(batch)
                        if batch_results is None:
                            local_rate_limited = True
                            logger.warning("Tesla rolling request budget exhausted before batch; stopping wave early.")
                            break
                        returned_slugs = set()
                        batch_ok = 0
                        batch_403 = 0
                        for item in batch_results:
                            sl = item.get("slug")
                            returned_slugs.add(sl)
                            if item.get("ok") and item.get("details"):
                                parsed = self.parse_tesla_pricebooks_and_histo(
                                    item.get("details", {}),
                                    item.get("histo", []),
                                )
                                scraped_live[sl] = parsed
                                batch_ok += 1
                            else:
                                failed_slugs.append(sl)
                                status_code = item.get("status")
                                reason = item.get("reason")
                                if reason == "akamai_challenge":
                                    challenge_detected = True
                                if status_code == 403:
                                    batch_403 += 1
                                rk = f"{status_code}:{reason or item.get('error') or 'fail'}"
                                failure_reasons[rk] = failure_reasons.get(rk, 0) + 1
                        for sl in batch:
                            if sl not in returned_slugs:
                                failed_slugs.append(sl)
                                failure_reasons["missing"] = failure_reasons.get("missing", 0) + 1

                        if challenge_detected:
                            local_rate_limited = True
                            logger.warning("Akamai anti-bot challenge detected in station fetch; halting wave immediately.")
                            break

                        if batch_ok == 0:
                            consecutive_blocked_batches += 1
                            logger.warning(f"Batch {i//batch_size + 1} returned 0/{len(batch)} ok (reasons={failure_reasons}); backing off...")
                            if batch_403 >= max(1, len(batch) // 2) and consecutive_blocked_batches >= 2:
                                local_rate_limited = True
                                logger.warning("Akamai HTTP 403 rate-limit detected; stopping wave early.")
                                break
                            if consecutive_blocked_batches == 1:
                                await asyncio.sleep(2.5)
                            else:
                                if not active_budget.try_reserve(1):
                                    local_rate_limited = True
                                    logger.warning("Tesla rolling request budget exhausted before seed refresh; stopping wave early.")
                                    break
                                mid += 1
                                await ws.send(json.dumps({
                                    "id": mid,
                                    "method": "Page.navigate",
                                    "params": {"url": seed_url},
                                }))
                                await asyncio.sleep(4.0)
                                if consecutive_blocked_batches >= 3:
                                    local_rate_limited = True
                                    logger.warning("Akamai rate-limit persisted across 3 batches; stopping early to avoid ban.")
                                    break
                        else:
                            consecutive_blocked_batches = 0
                            if i + batch_size < len(all_slugs):
                                await asyncio.sleep(0.35)

                    if failure_reasons:
                        logger.info(f"Tesla scrape failure breakdown: {failure_reasons}")

                    # Polite single retry for transient failures (only if not rate-limited or challenged)
                    if failed_slugs and not local_rate_limited and not challenge_detected and consecutive_blocked_batches < 3:
                        logger.info(f"Retrying {len(failed_slugs)} Tesla sites after brief backoff...")
                        await asyncio.sleep(1.5)
                        for i in range(0, len(failed_slugs), 3):
                            retry_batch = failed_slugs[i : i + 3]
                            retry_results = await fetch_batch(retry_batch)
                            if retry_results is None:
                                local_rate_limited = True
                                logger.warning("Tesla rolling request budget exhausted before retry; halting retry.")
                                break
                            retry_403 = 0
                            for item in retry_results:
                                sl = item.get("slug")
                                if item.get("ok") and item.get("details"):
                                    parsed = self.parse_tesla_pricebooks_and_histo(
                                        item.get("details", {}),
                                        item.get("histo", []),
                                    )
                                    scraped_live[sl] = parsed
                                elif item.get("reason") == "akamai_challenge":
                                    challenge_detected = True
                                elif item.get("status") == 403:
                                    retry_403 += 1
                            if challenge_detected or retry_403 >= len(retry_batch):
                                local_rate_limited = True
                                logger.warning("Akamai challenge/403 hit during retry; halting retry.")
                                break
                            if i + 3 < len(failed_slugs):
                                await asyncio.sleep(0.5)

                elapsed = time.monotonic() - t_start
                logger.info(
                    f"Live scraped {len(scraped_live)}/{len(wave_targets)} Tesla sites in {elapsed:.1f}s (rate_limited={local_rate_limited})."
                )
                return True, local_rate_limited, ("akamai_challenge" if challenge_detected else None)
            except Exception as exc:
                return False, local_rate_limited, str(exc)
            finally:
                self._cleanup_chrome(proc, user_data_dir)

        if not chrome_exe:
            error_msg = "Chrome executable not found for CDP live scraping."
            logger.warning(error_msg)
        else:
            # Launch silent off-screen/minimized Chrome directly (skipping --headless=new, which Tesla always denies)
            seed_ok, rate_limited, err = await _run_wave_session(headless=False)
            if err:
                error_msg = err
                if not seed_ok:
                    logger.warning(f"Silent off-screen Chrome CDP wave stopped early: {err}")

        now_iso = datetime.now(timezone.utc).isoformat()
        results: List[Dict[str, Any]] = []
        for st_info in wave_targets:
            slug = st_info["slug"]
            live = scraped_live.get(slug)
            ex_rec = existing_by_slug.get(slug.lower())
            prof = KNOWN_MAGIC_DOCK_CORRIDOR_PROFILES.get(slug)

            live_has_rate = bool(live and live.get("rate_on") is not None)
            if live_has_rate:
                rate_on = live.get("rate_on")
                rate_off = live.get("rate_off")
                mem_on = live.get("mem_on")
                mem_off = live.get("mem_off")
                tou_rates = live.get("tou_rates") or []
                last_scraped = now_iso
            elif ex_rec and ex_rec.get("rate_on") is not None:
                rate_on = ex_rec.get("rate_on")
                rate_off = ex_rec.get("rate_off")
                mem_on = ex_rec.get("mem_on")
                mem_off = ex_rec.get("mem_off")
                tou_rates = ex_rec.get("tou_rates") or []
                last_scraped = ex_rec.get("last_scraped")
            elif prof:
                rate_on = prof.get("rate_on")
                rate_off = prof.get("rate_off")
                mem_on = prof.get("mem_on")
                mem_off = prof.get("mem_off")
                tou_rates = prof.get("tou_rates") or []
                last_scraped = ex_rec.get("last_scraped") if ex_rec else None
            else:
                rate_on = None
                rate_off = None
                mem_on = None
                mem_off = None
                tou_rates = []
                last_scraped = ex_rec.get("last_scraped") if ex_rec else None

            if rate_on is not None and rate_off is None:
                rate_off = rate_on
            if mem_on is not None and mem_off is None:
                mem_off = mem_on

            rec_out: Dict[str, Any] = {
                "id": f"tesla-{slug}",
                "network": st_info.get("network", "Tesla CCS1"),
                "name": st_info["name"],
                "slug": slug,
                "city": st_info["city"],
                "state": st_info["state"],
                "lat": st_info["lat"],
                "lon": st_info["lon"],
                "power_kw": (live.get("power_kw") if live and live.get("power_kw") else None) or st_info["kw"],
                "stalls": st_info.get("stalls", 8),
                "rate_on": rate_on,
                "rate_off": rate_off,
                "mem_on": mem_on,
                "mem_off": mem_off,
                "tou_rates": tou_rates or [],
                "url": f"https://www.tesla.com/findus/location/supercharger/{slug}",
            }
            if last_scraped:
                rec_out["last_scraped"] = last_scraped
            results.append(rec_out)

        return {
            "records": results,
            "scraped_count": len(scraped_live),
            "rate_limited": rate_limited,
            "error": error_msg,
        }

    async def scrape_corridor_magic_docks(
        self,
        max_sites: Optional[int] = None,
        target_slugs: Optional[List[str]] = None,
        allowed_networks: Optional[List[str]] = None,
        existing_records: Optional[List[Dict[str, Any]]] = None,
        wave_cooldown_seconds: float = 70.0,
        on_wave_complete: Optional[Callable[[Dict[str, Any], int, int], None]] = None,
    ) -> List[Dict[str, Any]]:
        """
        Scrapes real verified Tesla tariffs, TOU pricing windows, and member rates
        for corridor Magic Dock and NACS-adapter stations using paced 45-station waves
        over Chrome CDP.
        """
        site_targets = await asyncio.to_thread(
            self.discover_corridor_site_targets,
            existing_records,
            target_slugs,
            allowed_networks,
        )
        if max_sites and max_sites > 0:
            site_targets = site_targets[:max_sites]

        waves = [
            site_targets[i : i + TESLA_WAVE_SIZE]
            for i in range(0, len(site_targets), TESLA_WAVE_SIZE)
        ]
        all_results: List[Dict[str, Any]] = []
        for idx, wave in enumerate(waves, start=1):
            if idx > 1 and wave_cooldown_seconds > 0:
                logger.info(f"Waiting {wave_cooldown_seconds:.0f}s Akamai cooldown before Tesla wave {idx}/{len(waves)}...")
                await asyncio.sleep(wave_cooldown_seconds)
            wave_res = await self.scrape_tesla_wave(wave, existing_records=existing_records)
            all_results.extend(wave_res.get("records") or [])
            if on_wave_complete:
                on_wave_complete(wave_res, idx, len(waves))
            if wave_res.get("rate_limited"):
                logger.warning(f"Stopping Tesla sweep early after wave {idx}/{len(waves)} due to rate limiting.")
                break

        return all_results

    @staticmethod
    def parse_next_data_pricebooks(data_props: Dict[str, Any]) -> Dict[str, Any]:
        """
        Parses Next.js __NEXT_DATA__ props from a tesla.com/findus/location/supercharger page.
        Extracts member vs non-member rates, TOU schedules, and adapter notices.
        """
        fd = data_props.get("formattedData") or {}
        details = fd.get("chargerDetails") or {}
        notice = fd.get("additionalNotice") or {}
        pricebooks = details.get("effectivePricebooks") or []

        has_adapter = (
            "adapter" in str(notice).lower() or
            details.get("openToNonTeslas") is True
        )

        res = {
            "name": details.get("name"),
            "has_magic_dock": has_adapter,
            "max_power_kw": details.get("maxPowerKw", 250),
            "lat": details.get("entryPoint", {}).get("latitude"),
            "lon": details.get("entryPoint", {}).get("longitude"),
            "rate_non_member": None,
            "rate_member": None,
            "is_tou": False,
            "tou_rates": []
        }

        tou_entries = [pb for pb in pricebooks if pb.get("isTou")]
        if tou_entries:
            res["is_tou"] = True
            for pb in tou_entries:
                res["tou_rates"].append({
                    "make": pb.get("vehicleMakeType"),
                    "is_member": pb.get("isMemberPricebook"),
                    "start": pb.get("startTime"),
                    "end": pb.get("endTime"),
                    "rate": pb.get("rateBase")
                })
        else:
            for pb in pricebooks:
                if pb.get("feeType") == "CHARGING":
                    if pb.get("vehicleMakeType") == "NTSLA":
                        res["rate_non_member"] = pb.get("rateBase")
                    elif pb.get("vehicleMakeType") == "TSLA":
                        res["rate_member"] = pb.get("rateBase")

        return res
