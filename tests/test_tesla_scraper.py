"""
Unit tests for Tesla Supercharger priority wave scraping, request budget,
selected-network filtering, merge preservation, and serverless safety guards.
"""
import asyncio
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

from pipeline.networks.tesla import (
    TESLA_WAVE_SIZE,
    TOU_TEMPLATES_BY_STATE,
    TeslaRequestBudget,
    TeslaSuperchargerAdapter,
    build_priority_tesla_queue,
    get_tou_template_for_state,
    prioritize_tesla_stations,
)
from pipeline.scraper import (
    PricingScraperPipeline,
    _merge_tesla_records,
    _safe_write_json,
    is_serverless_runtime,
)


class TestTeslaPricebookParser(unittest.TestCase):
    def test_tou_pricebooks(self):
        details = {
            "name": "Piscataway, NJ",
            "openToNonTeslas": True,
            "maxPowerKw": 325,
            "effectivePricebooks": [
                {"feeType": "CHARGING", "isTou": True, "vehicleMakeType": "NTSLA", "startTime": "00:00", "endTime": "08:00", "rateBase": 0.45},
                {"feeType": "CHARGING", "isTou": True, "vehicleMakeType": "NTSLA", "startTime": "08:00", "endTime": "23:00", "rateBase": 0.82},
                {"feeType": "CHARGING", "isTou": True, "vehicleMakeType": "TSLA", "startTime": "00:00", "endTime": "08:00", "rateBase": 0.31},
                {"feeType": "CHARGING", "isTou": True, "vehicleMakeType": "TSLA", "startTime": "08:00", "endTime": "23:00", "rateBase": 0.56},
            ],
        }
        parsed = TeslaSuperchargerAdapter.parse_tesla_pricebooks_and_histo(details)
        self.assertEqual(parsed["rate_on"], 0.82)
        self.assertEqual(parsed["rate_off"], 0.45)
        self.assertEqual(parsed["mem_on"], 0.56)
        self.assertEqual(parsed["mem_off"], 0.31)
        self.assertEqual(len(parsed["tou_rates"]), 2)
        self.assertEqual(parsed["power_kw"], 325)
        self.assertTrue(parsed["open_to_non_teslas"])

    def test_occupancy_pricebooks(self):
        details = {
            "name": "Cherry Hill, NJ",
            "openToNonTeslas": True,
            "maxPowerKw": 250,
            "effectivePricebooks": [
                {"feeType": "CHARGING", "isTou": False, "minSiteOccupancy": None, "vehicleMakeType": "NTSLA", "rateBase": 0.72},
                {"feeType": "CHARGING", "isTou": False, "minSiteOccupancy": 0, "vehicleMakeType": "TSLA", "rateBase": 0.34},
                {"feeType": "CHARGING", "isTou": False, "minSiteOccupancy": 20, "vehicleMakeType": "TSLA", "rateBase": 0.48},
            ],
        }
        parsed = TeslaSuperchargerAdapter.parse_tesla_pricebooks_and_histo(details)
        self.assertEqual(parsed["rate_on"], 0.72)
        self.assertEqual(parsed["rate_off"], 0.72)
        self.assertEqual(parsed["mem_on"], 0.48)
        self.assertEqual(parsed["mem_off"], 0.34)
        self.assertEqual(parsed["tou_rates"], [])

    def test_flat_pricebooks(self):
        details = {
            "name": "Somerset, PA",
            "openToNonTeslas": True,
            "maxPowerKw": 250,
            "effectivePricebooks": [
                {"feeType": "CHARGING", "isTou": False, "minSiteOccupancy": None, "vehicleMakeType": "NTSLA", "rateBase": 0.56},
                {"feeType": "CHARGING", "isTou": False, "minSiteOccupancy": None, "vehicleMakeType": "TSLA", "rateBase": 0.41},
            ],
        }
        parsed = TeslaSuperchargerAdapter.parse_tesla_pricebooks_and_histo(details)
        self.assertEqual(parsed["rate_on"], 0.56)
        self.assertEqual(parsed["rate_off"], 0.56)
        self.assertEqual(parsed["mem_on"], 0.41)
        self.assertEqual(parsed["mem_off"], 0.41)


class TestTeslaRequestBudget(unittest.TestCase):
    def test_rolling_window_budget(self):
        budget = TeslaRequestBudget(window_seconds=300.0, default_limit=45)
        self.assertEqual(budget.used(), 0)
        self.assertEqual(budget.remaining(), 45)

        budget.record(10)
        self.assertEqual(budget.used(), 10)
        self.assertEqual(budget.remaining(), 35)
        self.assertEqual(budget.seconds_until_available(min_needed=5), 0.0)

        budget.record(33)
        self.assertEqual(budget.used(), 43)
        self.assertEqual(budget.remaining(), 2)
        self.assertGreater(budget.seconds_until_available(min_needed=5), 0.0)

        budget.reset()
        self.assertEqual(budget.used(), 0)
        self.assertEqual(budget.remaining(), 45)


class TestPriorityTeslaQueue(unittest.TestCase):
    def _make_site(self, slug, lat, lon, network="Tesla CCS1"):
        return {
            "slug": slug,
            "network": network,
            "lat": lat,
            "lon": lon,
            "name": f"Site {slug}",
            "city": "Test",
            "state": "PA",
            "kw": 250,
            "stalls": 8,
        }

    def test_tier_ordering_and_tie_break(self):
        # Coordinates stored as [lon, lat] matching corridor_routes_cache.json (closely spaced polyline vertices)
        corridors = {
            "marlton_direct": [
                {"coordinates": [[-80.0 + i * 0.05, 40.0] for i in range(41)]},   # mainline (index 0)
                {"coordinates": [[-80.0 + i * 0.05, 41.0] for i in range(41)]},   # alternate (index 1)
            ],
            "philadelphia": [
                {"coordinates": [[-76.0 + i * 0.05, 39.5] for i in range(21)]},   # other quick dest
            ],
        }
        origin = (39.9612, -83.0007)
        now = datetime.now(timezone.utc)
        old_ts = (now - timedelta(hours=24)).isoformat()
        older_ts = (now - timedelta(hours=48)).isoformat()
        fresh_ts = (now - timedelta(hours=1)).isoformat()

        sites = [
            self._make_site("tier5_far", 38.2, -82.0),
            self._make_site("tier4_origin", 40.0, -82.9),          # ~6 mi from origin
            self._make_site("tier3_margin", 40.12, -79.0),         # ~8.3 mi from mainline
            self._make_site("tier2_other", 39.51, -75.5),          # ~0.7 mi from philadelphia
            self._make_site("tier1b_alt", 41.01, -79.0),           # ~0.7 mi from alt
            self._make_site("tier1a_new", 40.01, -79.0),           # ~0.7 mi from mainline (old_ts)
            self._make_site("tier1a_older", 40.01, -79.1),         # ~0.7 mi from mainline (older_ts)
            self._make_site("tier1a_never", 40.01, -79.2),         # ~0.7 mi from mainline (never scraped)
            self._make_site("tier1a_fresh", 40.01, -79.3),         # fresh -> skipped unless force=True
            self._make_site("tier0_unverified", 38.2, -82.5),      # missing rate -> Tier 0
            self._make_site("nacs_only", 40.01, -79.4, network="Tesla NACS"),
        ]
        existing = [
            {"slug": "tier5_far", "rate_on": 0.55, "last_scraped": old_ts},
            {"slug": "tier4_origin", "rate_on": 0.55, "last_scraped": old_ts},
            {"slug": "tier3_margin", "rate_on": 0.55, "last_scraped": old_ts},
            {"slug": "tier2_other", "rate_on": 0.55, "last_scraped": old_ts},
            {"slug": "tier1b_alt", "rate_on": 0.55, "last_scraped": old_ts},
            {"slug": "tier1a_new", "rate_on": 0.55, "last_scraped": old_ts},
            {"slug": "tier1a_older", "rate_on": 0.55, "last_scraped": older_ts},
            {"slug": "tier1a_never", "rate_on": 0.55},
            {"slug": "tier1a_fresh", "rate_on": 0.55, "last_scraped": fresh_ts},
            {"slug": "tier0_unverified", "rate_on": None},
            {"slug": "nacs_only", "rate_on": 0.55, "last_scraped": old_ts},
        ]

        waves = build_priority_tesla_queue(
            site_targets=sites,
            existing_records=existing,
            allowed_networks=["Tesla CCS1"],
            active_route_key="marlton_direct",
            origin_coords=origin,
            freshness_ttl_hours=6.0,
            force=False,
            corridor_routes=corridors,
            wave_size=45,
        )
        self.assertEqual(len(waves), 1)
        ordered = [s["slug"] for s in waves[0]]
        self.assertEqual(
            ordered,
            [
                "tier0_unverified",
                "tier1a_never",
                "tier1a_older",
                "tier1a_new",
                "tier1b_alt",
                "tier2_other",
                "tier3_margin",
                "tier4_origin",
                "tier5_far",
            ],
        )

        # With force=True, fresh station is included
        waves_forced = build_priority_tesla_queue(
            site_targets=sites,
            existing_records=existing,
            allowed_networks=["Tesla CCS1"],
            active_route_key="marlton_direct",
            origin_coords=origin,
            freshness_ttl_hours=6.0,
            force=True,
            corridor_routes=corridors,
            wave_size=45,
        )
        forced_slugs = [s["slug"] for s in waves_forced[0]]
        self.assertIn("tier1a_fresh", forced_slugs)

    def test_wave_packing_45_across_tiers(self):
        sites = [self._make_site(f"s-{i:03d}", 38.5, -81.0) for i in range(100)]
        waves = build_priority_tesla_queue(
            site_targets=sites,
            existing_records=[],
            allowed_networks=None,
            corridor_routes={},
            wave_size=TESLA_WAVE_SIZE,
        )
        self.assertEqual([len(w) for w in waves], [45, 45, 10])


class TestMergeTeslaRecords(unittest.TestCase):
    def test_preserves_verified_on_transient_none_and_appends_new(self):
        existing = [
            {"id": "tesla-a", "slug": "a", "rate_on": 0.65, "rate_off": 0.45, "mem_on": 0.44, "mem_off": 0.30, "tou_rates": [{"start": "00:00", "end": "08:00"}], "last_scraped": "2026-12-01T00:00:00+00:00", "stalls": 12},
        ]
        updated = [
            {"id": "tesla-a", "slug": "a", "rate_on": None, "rate_off": None, "mem_on": None, "mem_off": None, "tou_rates": [], "stalls": 12},
            {"id": "tesla-b", "slug": "b", "rate_on": 0.58, "rate_off": 0.58, "mem_on": 0.42, "mem_off": 0.42, "tou_rates": [], "last_scraped": "2026-12-20T00:00:00+00:00", "stalls": 8},
        ]
        merged = _merge_tesla_records(existing, updated)
        self.assertEqual(len(merged), 2)
        by_slug = {m["slug"]: m for m in merged}
        self.assertEqual(by_slug["a"]["rate_on"], 0.65)
        self.assertEqual(by_slug["a"]["last_scraped"], "2026-12-01T00:00:00+00:00")
        self.assertEqual(by_slug["b"]["rate_on"], 0.58)


class TestSelectedNetworkFiltering(unittest.TestCase):
    def test_unchecked_adapters_are_skipped(self):
        pipeline = PricingScraperPipeline()
        fake_db = {
            "dcfc": [{"network": "Electrify America", "state": "PA", "name": "Cached EA", "price": 0.56, "url": "https://example.com"}],
            "ionna": [{"name": "Cached IONNA", "price": 0.39, "lat": 40.0, "lon": -80.0, "url": "https://example.com"}],
            "mercedes": [{"name": "Cached MB", "price": 0.44, "lat": 40.0, "lon": -80.0, "url": "https://example.com"}],
            "tesla": [{"id": "tesla-15015", "slug": "15015", "network": "Tesla CCS1", "rate_on": 0.70, "rate_off": 0.50}],
        }

        with patch.object(pipeline, "load_scraped_database", return_value=json.loads(json.dumps(fake_db))), \
             patch.object(pipeline, "_save_scraped_database") as mock_save, \
             patch.object(pipeline, "_sync_prices_from_scraped_db", return_value=[]), \
             patch.object(pipeline.dcfc_adapter, "fetch_prices_for_states", new_callable=AsyncMock) as mock_dcfc, \
             patch.object(pipeline.ionna_adapter, "fetch_prices_for_bounding_box", new_callable=AsyncMock) as mock_ionna, \
             patch.object(pipeline.mercedes_adapter, "fetch_prices_for_bounding_box", new_callable=AsyncMock) as mock_mb, \
             patch.object(pipeline.tesla_adapter, "scrape_tesla_wave", new_callable=AsyncMock) as mock_tesla:

            mock_ionna.return_value = []
            res = asyncio.run(pipeline.refresh_prices_wave1(networks=["IONNA"]))
            mock_ionna.assert_awaited_once()
            mock_dcfc.assert_not_awaited()
            mock_mb.assert_not_awaited()
            mock_tesla.assert_not_awaited()

            saved_db = mock_save.call_args[0][0]
            self.assertEqual(len(saved_db["dcfc"]), 1)
            self.assertEqual(len(saved_db["mercedes"]), 1)
            self.assertEqual(len(saved_db["tesla"]), 1)
            self.assertEqual(res["total_queued"], 0)


class TestServerlessSafety(unittest.TestCase):
    def test_is_serverless_env_flags(self):
        with patch.dict(os.environ, {"VERCEL": "1"}, clear=False):
            self.assertTrue(is_serverless_runtime())
        with patch.dict(os.environ, {"VERCEL": "", "AWS_LAMBDA_FUNCTION_NAME": "fn"}, clear=False):
            self.assertTrue(is_serverless_runtime())

    def test_safe_write_json_falls_back_to_tmp(self):
        target = os.path.join(os.path.sep, "readonly_test_dir", "non_writable_test_prices.json")
        real_open = open
        real_makedirs = os.makedirs

        def fake_makedirs(path, *args, **kwargs):
            if "readonly_test_dir" in str(path):
                raise PermissionError("Read-only filesystem")
            return real_makedirs(path, *args, **kwargs)

        def fake_open(path, *args, **kwargs):
            if path == target and args and "w" in args[0]:
                raise PermissionError("Read-only filesystem")
            return real_open(path, *args, **kwargs)

        with patch("os.makedirs", side_effect=fake_makedirs), patch("builtins.open", side_effect=fake_open):
            written_path = _safe_write_json(target, {"ok": True})
        self.assertTrue(os.path.exists(written_path))
        self.assertEqual(os.path.dirname(written_path), tempfile.gettempdir())
        with open(written_path, "r", encoding="utf-8") as f:
            self.assertEqual(json.load(f), {"ok": True})
        os.remove(written_path)

    def test_fastapi_serverless_501_guards(self):
        from fastapi.testclient import TestClient
        import ui.app as app_module

        client = TestClient(app_module.app)
        with patch.object(app_module, "is_serverless_runtime", return_value=True):
            r1 = client.post("/api/stations/refresh-prices", json={"networks": ["IONNA"]})
            self.assertEqual(r1.status_code, 501)
            self.assertEqual(r1.json()["status"], "unsupported_runtime")

            r2 = client.post("/api/stations/scrape-tesla", json={"slugs": ["452453"]})
            self.assertEqual(r2.status_code, 501)
            self.assertEqual(r2.json()["status"], "unsupported_runtime")

            r3 = client.get("/api/stations/refresh-status")
            self.assertEqual(r3.status_code, 200)
            self.assertEqual(r3.json(), {"active": False, "serverless": True})

            r4 = client.post("/api/stations/scrape-tesla-wave", json={"networks": ["Tesla CCS1"]})
            self.assertEqual(r4.status_code, 501)
            self.assertEqual(r4.json()["status"], "unsupported_runtime")

            r5 = client.post("/api/stations/manual-tesla-price", json={"slug": "452453", "is_tou": False, "rate_on": 0.55, "mem_on": 0.40})
            self.assertEqual(r5.status_code, 501)
            self.assertEqual(r5.json()["status"], "unsupported_runtime")


class TestSplitScrapeAndManualPricing(unittest.TestCase):
    def _make_site(self, slug, lat, lon, network="Tesla CCS1", state="PA"):
        return {
            "slug": slug,
            "network": network,
            "lat": lat,
            "lon": lon,
            "name": f"Site {slug}",
            "city": "Test",
            "state": state,
            "kw": 250,
            "stalls": 8,
        }

    def test_prioritize_tesla_stations_tiered_staleness(self):
        corridors = {
            "marlton_direct": [
                {"coordinates": [[-80.0 + i * 0.05, 40.0] for i in range(41)]},
            ],
        }
        origin = (39.9612, -83.0007)
        now = datetime.now(timezone.utc)
        stale_8d = (now - timedelta(days=8)).isoformat()
        fresh_2d = (now - timedelta(days=2)).isoformat()
        distant_10d = (now - timedelta(days=10)).isoformat()

        sites = [
            self._make_site("distant_fresh_10d", 38.2, -82.0),   # Tier 6, 14d threshold -> fresh
            self._make_site("tier1_fresh_2d", 40.01, -79.0),     # Tier 1, 7d threshold -> fresh
            self._make_site("tier1_stale_8d", 40.01, -79.1),     # Tier 1, 7d threshold -> STALE
            self._make_site("tier0_unverified", 38.2, -82.5),    # Tier 0 -> always first
        ]
        existing = [
            {"slug": "distant_fresh_10d", "rate_on": 0.55, "last_scraped": distant_10d},
            {"slug": "tier1_fresh_2d", "rate_on": 0.55, "last_scraped": fresh_2d},
            {"slug": "tier1_stale_8d", "rate_on": 0.55, "last_scraped": stale_8d},
            {"slug": "tier0_unverified", "rate_on": None},
        ]

        ordered = prioritize_tesla_stations(
            site_targets=sites,
            existing_records=existing,
            allowed_networks=["Tesla CCS1"],
            active_route_key="marlton_direct",
            origin_coords=origin,
            corridor_routes=corridors,
        )
        slugs = [e["station"]["slug"] for e in ordered]
        self.assertEqual(
            slugs,
            ["tier0_unverified", "tier1_stale_8d", "tier1_fresh_2d", "distant_fresh_10d"],
        )
        self.assertTrue(ordered[0]["is_stale"])
        self.assertTrue(ordered[1]["is_stale"])
        self.assertFalse(ordered[2]["is_stale"])
        self.assertFalse(ordered[3]["is_stale"])

    def test_tou_templates_by_state(self):
        self.assertEqual(len(get_tou_template_for_state("MD")), 4)
        self.assertEqual(get_tou_template_for_state("PA")[1]["end"], "20:00")
        for st in ("DE", "NJ", "OH"):
            tmpl = get_tou_template_for_state(st)
            self.assertEqual(len(tmpl), 3)
            self.assertEqual(tmpl[1]["end"], "23:00")
        self.assertIn("MD", TOU_TEMPLATES_BY_STATE)

    def test_refresh_prices_skips_tesla_by_default(self):
        pipeline = PricingScraperPipeline()
        fake_db = {
            "dcfc": [],
            "ionna": [],
            "mercedes": [],
            "tesla": [{"id": "tesla-15015", "slug": "15015", "network": "Tesla CCS1", "rate_on": 0.70, "rate_off": 0.50}],
        }
        with patch.object(pipeline, "load_scraped_database", return_value=fake_db), \
             patch.object(pipeline, "_save_scraped_database"), \
             patch.object(pipeline, "_sync_prices_from_scraped_db", return_value=[]), \
             patch.object(pipeline.tesla_adapter, "discover_corridor_site_targets") as mock_disc, \
             patch.object(pipeline.tesla_adapter, "scrape_tesla_wave", new_callable=AsyncMock) as mock_tesla:
            res = asyncio.run(pipeline.refresh_prices_wave1(networks=["Tesla CCS1", "Tesla NACS"]))
            mock_disc.assert_not_called()
            mock_tesla.assert_not_awaited()
            self.assertEqual(res["total_queued"], 0)

    def test_manual_tesla_save_validation_tou_derivation_and_dual_write(self):
        import pipeline.scraper as scraper_mod

        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = os.path.join(tmpdir, "data")
            pub_data_dir = os.path.join(tmpdir, "public", "data")
            os.makedirs(data_dir, exist_ok=True)
            os.makedirs(pub_data_dir, exist_ok=True)
            scraped_path = os.path.join(data_dir, "scraped_prices.json")
            prices_path = os.path.join(data_dir, "prices.json")
            pub_scraped_path = os.path.join(pub_data_dir, "scraped_prices.json")

            seed_db = {
                "dcfc": [],
                "ionna": [],
                "mercedes": [],
                "tesla": [
                    {
                        "id": "tesla-test1",
                        "slug": "test1",
                        "network": "Tesla CCS1",
                        "name": "Tesla Test 1",
                        "city": "Test",
                        "state": "MD",
                        "lat": 39.0,
                        "lon": -76.9,
                        "power_kw": 325,
                        "stalls": 16,
                        "rate_on": None,
                        "rate_off": None,
                        "mem_on": None,
                        "mem_off": None,
                        "tou_rates": [],
                        "url": "https://www.tesla.com/findus/location/supercharger/test1",
                    }
                ],
            }
            with open(scraped_path, "w", encoding="utf-8") as f:
                json.dump(seed_db, f)
            with open(prices_path, "w", encoding="utf-8") as f:
                json.dump([
                    {
                        "id": "tesla-test1",
                        "network": "Tesla CCS1",
                        "name": "Tesla Test 1",
                        "city": "Test",
                        "state": "MD",
                        "latitude": 39.0,
                        "longitude": -76.9,
                        "power_kw": 325,
                        "rate_regular": {"on_peak": None, "off_peak": None},
                        "membership_rate": {"on_peak": None, "off_peak": None},
                        "price_verified": False,
                    }
                ], f)

            pipeline = PricingScraperPipeline()
            with patch.object(scraper_mod, "DATA_DIR", data_dir), \
                 patch.object(scraper_mod, "SCRAPED_PRICES_JSON", scraped_path), \
                 patch.object(scraper_mod, "PRICES_JSON", prices_path), \
                 patch.object(pipeline, "_save_to_sqlite"):

                with self.assertRaises(ValueError):
                    pipeline.save_manual_tesla_price(slug="test1", is_tou=False, rate_on=-0.1, mem_on=0.3)

                saved = pipeline.save_manual_tesla_price(
                    slug="test1",
                    is_tou=True,
                    tou_rates=[
                        {"start": "00:00", "end": "08:00", "on": 0.38, "mem_on": 0.27, "label": "Off-Peak"},
                        {"start": "08:00", "end": "24:00", "on": 0.60, "mem_on": 0.43, "label": "Peak"},
                    ],
                )
                self.assertEqual(saved["rate_on"], 0.60)
                self.assertEqual(saved["rate_off"], 0.38)
                self.assertEqual(saved["mem_on"], 0.43)
                self.assertEqual(saved["mem_off"], 0.27)
                self.assertEqual(saved["stalls"], 16)
                self.assertEqual(saved["power_kw"], 325)
                self.assertTrue(bool(saved.get("last_scraped")))

                self.assertTrue(os.path.exists(pub_scraped_path))
                with open(scraped_path, "r", encoding="utf-8") as f1, open(pub_scraped_path, "r", encoding="utf-8") as f2:
                    self.assertEqual(json.load(f1), json.load(f2))

                # Switch back to Flat clears tou_rates
                flat_saved = pipeline.save_manual_tesla_price(
                    slug="test1",
                    is_tou=False,
                    rate_on=0.52,
                    mem_on=0.37,
                )
                self.assertEqual(flat_saved["tou_rates"], [])
                self.assertEqual(flat_saved["rate_on"], 0.52)
                self.assertEqual(flat_saved["rate_off"], 0.52)

    def test_tesla_queue_endpoint_no_chrome(self):
        from fastapi.testclient import TestClient
        import ui.app as app_module

        client = TestClient(app_module.app)
        with patch.object(TeslaSuperchargerAdapter, "scrape_tesla_wave", new_callable=AsyncMock) as mock_scrape:
            resp = client.get("/api/stations/tesla-queue?networks=Tesla%20CCS1")
            self.assertEqual(resp.status_code, 200)
            data = resp.json()
            self.assertIn("queue", data)
            self.assertIn("tou_templates", data)
            self.assertIn("by_state", data["tou_templates"])
            self.assertIn("presets", data["tou_templates"])
            self.assertGreater(data["total"], 0)
            self.assertIn("tier_label", data["queue"][0])
            mock_scrape.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
