"""
Automated station catalog integrity & matcher regression test suite.
Verifies zero duplicate plug URLs, zero Tesla slug mismatches, zero stale/mismatched
DCFC links, absence of deprecated legacy IDs, mirror parity, and matcher hardening rules.
"""
import json
import os
import re
import unittest
from collections import defaultdict

from pipeline.scraper import PricingScraperPipeline, haversine_miles

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(ROOT, "data")
PUBLIC_DATA_DIR = os.path.join(ROOT, "public", "data")

DEPRECATED_IDS = {
    "ag-newburg-pa",
    "ag-waterfall-pa",
    "ea-belle-vernon-pa",
    "ea-hagerstown-md",
    "ea-carlisle-pa",
    "tesla-somerset-pa",
}

DCFC_URL_RE = re.compile(r"dcfctracker\.com/stations/(\d+)")
TESLA_URL_RE = re.compile(r"tesla\.com/findus/location/supercharger/([^/?#]+)")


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


class TestStationCatalogIntegrity(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(os.path.join(DATA_DIR, "active_stations_cache.json"), "r", encoding="utf-8") as f:
            cls.stations = json.load(f)
        with open(os.path.join(DATA_DIR, "scraped_prices.json"), "r", encoding="utf-8") as f:
            cls.scraped_db = json.load(f)
        cls.dcfc_by_id = {
            str(d.get("dcfc_id")): d
            for d in cls.scraped_db.get("dcfc", [])
            if d.get("dcfc_id")
        }

    def test_deprecated_ids_absent(self):
        found = [s["id"] for s in self.stations if s.get("id") in DEPRECATED_IDS]
        self.assertEqual(found, [], f"Deprecated legacy station IDs still present: {found}")

    def test_no_duplicate_plug_urls(self):
        by_url = defaultdict(list)
        for s in self.stations:
            url = (s.get("plug") or "").strip().lower()
            if url:
                by_url[url].append(s["id"])
        dups = {url: ids for url, ids in by_url.items() if len(ids) > 1}
        self.assertEqual(dups, {}, f"Duplicate plug URLs detected: {dups}")

    def test_tesla_slug_matches_plug_url(self):
        mismatches = []
        for s in self.stations:
            if s.get("network") not in ("Tesla", "Tesla CCS1", "Tesla NACS"):
                continue
            slug = (s.get("tesla_slug") or "").strip().lower()
            url = s.get("plug") or ""
            m = TESLA_URL_RE.search(url)
            if slug and m:
                url_slug = m.group(1).lower()
                if slug != url_slug:
                    mismatches.append((s["id"], slug, url_slug))
        self.assertEqual(mismatches, [], f"Tesla slug vs plug URL mismatches: {mismatches}")

    def test_dcfc_links_state_network_distance(self):
        violations = []
        for s in self.stations:
            m = DCFC_URL_RE.search(s.get("plug") or "")
            if not m:
                continue
            did = m.group(1)
            d = self.dcfc_by_id.get(did)
            if d is None:
                continue

            # State check
            s_state = (s.get("state") or "").strip().upper()
            d_state = (d.get("state") or "").strip().upper()
            if s_state and d_state and s_state != d_state:
                violations.append((s["id"], did, f"state mismatch {s_state} vs {d_state}"))
                continue

            # Network compatibility check
            txt = f"{s.get('name', '')} {s.get('address', '')} {s.get('city', '')}".lower()
            is_pilot = "pilot" in txt or "flying j" in txt
            if not _dcfc_net_compat(s.get("network") or "", d.get("network") or "", is_pilot):
                violations.append((s["id"], did, f"network mismatch {s.get('network')} vs {d.get('network')}"))
                continue

            # Distance check
            if s.get("lat") is not None and s.get("lon") is not None and d.get("lat") is not None and d.get("lon") is not None:
                dist = haversine_miles(s["lat"], s["lon"], d["lat"], d["lon"])
                if dist > 0.50:
                    violations.append((s["id"], did, f"distance {dist:.2f} mi > 0.50 mi"))

        self.assertEqual(violations, [], f"DCFC link integrity violations: {violations}")

    def test_mirror_parity(self):
        for rel in [
            ("data/active_stations_cache.json", "public/data/active_stations_cache.json"),
            ("data/scraped_prices.json", "public/data/scraped_prices.json"),
            ("data/prices.json", "public/data/prices.json"),
            ("data/prices.db", "public/data/prices.db"),
            ("index.html", "public/index.html"),
            ("index.html", "ui/templates/index.html"),
        ]:
            p1 = os.path.join(ROOT, rel[0])
            p2 = os.path.join(ROOT, rel[1])
            with open(p1, "rb") as f1, open(p2, "rb") as f2:
                self.assertEqual(f1.read(), f2.read(), f"Mirror parity mismatch: {rel[0]} vs {rel[1]}")


class TestHardenedMatchers(unittest.TestCase):
    def setUp(self):
        self.pipeline = PricingScraperPipeline()

    def test_turnpike_single_word_does_not_collide(self):
        fake_db = {
            "dcfc": [
                {
                    "dcfc_id": "465434",
                    "network": "applegreen electric",
                    "name": "PA Turnpike - Lawn",
                    "address": "Milepost 258.8 W, 17041",
                    "state": "PA",
                    "price": 0.64,
                    "url": "https://dcfctracker.com/stations/465434",
                }
            ],
            "tesla": [],
            "ionna": [],
        }
        price, url, _ = self.pipeline.match_station_price(
            st_id="ag-bedford-test",
            network="Applegreen",
            state="PA",
            city="Bedford",
            title="Applegreen - Bedford, PA (PA Turnpike)",
            address="",
            lat=40.0210,
            lon=-78.4980,
            usage_cost=None,
            scraped_db=fake_db,
        )
        self.assertIsNone(price)
        self.assertIsNone(url)

    def test_pilot_evgo_does_not_match_electrify_america(self):
        fake_db = {
            "dcfc": [
                {
                    "dcfc_id": "170350",
                    "network": "Electrify America",
                    "name": "Walmart 2790 Hagerstown",
                    "address": "17850 Garland Groh Blvd, Hagerstown, MD",
                    "state": "MD",
                    "price": 0.56,
                    "url": "https://dcfctracker.com/stations/170350",
                }
            ],
            "tesla": [],
            "ionna": [],
        }
        price, url, _ = self.pipeline.match_station_price(
            st_id="ocm-472843",
            network="EVgo",
            state="MD",
            city="Hagerstown",
            title="EVgo Pilot #179 Hagerstown",
            address="17850 Pilot Way, Hagerstown, MD",
            lat=39.6418,
            lon=-77.7200,
            usage_cost=None,
            scraped_db=fake_db,
        )
        self.assertIsNone(price)
        self.assertIsNone(url)

    def test_nearby_tesla_superchargers_match_exact_id_not_first_in_array(self):
        fake_db = {
            "dcfc": [],
            "ionna": [],
            "tesla": [
                {
                    "id": "tesla-paramus-a",
                    "slug": "paramusa",
                    "lat": 40.9180,
                    "lon": -74.0760,
                    "rate_on": 0.45,
                    "url": "https://www.tesla.com/findus/location/supercharger/paramusa",
                },
                {
                    "id": "tesla-paramus-b",
                    "slug": "paramusb",
                    "lat": 40.9230,
                    "lon": -74.0740,
                    "rate_on": 0.59,
                    "url": "https://www.tesla.com/findus/location/supercharger/paramusb",
                },
            ],
        }
        price, url, _ = self.pipeline.match_station_price(
            st_id="tesla-paramus-b",
            network="Tesla NACS",
            state="NJ",
            city="Paramus",
            title="Tesla Supercharger - Paramus B, NJ",
            address="",
            lat=40.9230,
            lon=-74.0740,
            usage_cost=None,
            scraped_db=fake_db,
            tesla_slug="paramusb",
        )
        self.assertEqual(price, 0.59)
        self.assertEqual(url, "https://www.tesla.com/findus/location/supercharger/paramusb")

    def test_dcfc_distance_first_and_hard_rejection(self):
        fake_db = {
            "dcfc": [
                {
                    "dcfc_id": "999001",
                    "network": "Electrify America",
                    "name": "Far Away Exact Name Plaza",
                    "address": "1234 Main St, Bedford, PA",
                    "state": "PA",
                    "lat": 40.5000,
                    "lon": -78.5000,
                    "price": 0.60,
                    "url": "https://dcfctracker.com/stations/999001",
                }
            ],
            "tesla": [],
            "ionna": [],
        }
        price, url, _ = self.pipeline.match_station_price(
            st_id="ea-bedford-far-test",
            network="Electrify America",
            state="PA",
            city="Bedford",
            title="Far Away Exact Name Plaza",
            address="1234 Main St",
            lat=40.0000,
            lon=-78.5000,
            usage_cost=None,
            scraped_db=fake_db,
        )
        self.assertIsNone(price)
        self.assertIsNone(url)

    def test_dcfc_distance_first_selects_nearest_candidate(self):
        fake_db = {
            "dcfc": [
                {
                    "dcfc_id": "999002",
                    "network": "Electrify America",
                    "name": "Farther EA Plaza",
                    "address": "100 Far Rd, Bedford, PA",
                    "state": "PA",
                    "lat": 40.0040,
                    "lon": -78.5000,
                    "price": 0.64,
                    "url": "https://dcfctracker.com/stations/999002",
                },
                {
                    "dcfc_id": "999003",
                    "network": "Electrify America",
                    "name": "Closer EA Plaza",
                    "address": "200 Near Rd, Bedford, PA",
                    "state": "PA",
                    "lat": 40.0005,
                    "lon": -78.5000,
                    "price": 0.56,
                    "url": "https://dcfctracker.com/stations/999003",
                },
            ],
            "tesla": [],
            "ionna": [],
        }
        price, url, _ = self.pipeline.match_station_price(
            st_id="ea-bedford-near-test",
            network="Electrify America",
            state="PA",
            city="Bedford",
            title="Test EA Station",
            address="",
            lat=40.0000,
            lon=-78.5000,
            usage_cost=None,
            scraped_db=fake_db,
        )
        self.assertEqual(price, 0.56)
        self.assertEqual(url, "https://dcfctracker.com/stations/999003")

    def test_station_manager_loads_nested_belmont_tariff(self):
        from engine.station_manager import StationManager
        mgr = StationManager()
        belmont = next((s for s in mgr.stations if s.id == "evgo-pilot-belmont-oh"), None)
        self.assertIsNotNone(belmont, "evgo-pilot-belmont-oh should be loaded by StationManager")
        self.assertAlmostEqual(belmont.rate_on_peak, 0.53, places=2)
        self.assertAlmostEqual(belmont.rate_off_peak, 0.53, places=2)
        self.assertIn("/stations/371850", belmont.plugshare_url)


if __name__ == "__main__":
    unittest.main()
