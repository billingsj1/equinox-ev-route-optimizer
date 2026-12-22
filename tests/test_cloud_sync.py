"""
Unit tests for GitHub Gist cloud sync, save-active-cache safety guards,
serverless 501 endpoint guards, and StationManager serverless Gist fetch/fallback.
"""
import asyncio
import json
import os
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from engine.station_manager import StationManager
from pipeline.scraper import GistCloudSync, PricingScraperPipeline
import ui.app as app_module


def _make_station(idx: int, **extra):
    base = {
        "id": f"st-{idx}",
        "name": f"Station {idx}",
        "network": "Electrify America",
        "lat": 40.0 + idx * 0.001,
        "lon": -80.0 - idx * 0.001,
        "city": "Pittsburgh",
        "state": "PA",
        "kw": 150,
        "off": 0.48,
        "on": 0.48,
        "gm": False,
        "gm_pct": 0.0,
        "ea_pass": True,
        "price_verified": True,
        "plug": f"https://example.com/{idx}",
        "stalls": 4,
    }
    base.update(extra)
    return base


class TestGistCloudSync(unittest.TestCase):
    def test_sync_files_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            p1 = os.path.join(tmp, "prices.json")
            with open(p1, "w", encoding="utf-8") as f:
                json.dump([], f)

            sync = GistCloudSync(gist_id="abc123", files_map={"prices.json": p1})
            mock_proc = MagicMock()
            mock_proc.returncode = 0
            mock_proc.communicate = AsyncMock(return_value=(b"", b""))

            with patch("pipeline.scraper.is_serverless_runtime", return_value=False), \
                 patch("asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=mock_proc) as mock_exec:
                status = asyncio.run(sync.sync_files(["prices.json"]))

            mock_exec.assert_called_once()
            self.assertFalse(status["syncing"])
            self.assertIsNotNone(status["last_synced"])
            self.assertIsNone(status["last_error"])
            self.assertEqual(status["files_synced"], ["prices.json"])

    def test_sync_files_nonzero_exit_records_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            p1 = os.path.join(tmp, "prices.json")
            with open(p1, "w", encoding="utf-8") as f:
                json.dump([], f)

            sync = GistCloudSync(gist_id="abc123", files_map={"prices.json": p1})
            mock_proc = MagicMock()
            mock_proc.returncode = 1
            mock_proc.communicate = AsyncMock(return_value=(b"", b"network down"))

            with patch("pipeline.scraper.is_serverless_runtime", return_value=False), \
                 patch("asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=mock_proc):
                status = asyncio.run(sync.sync_files(["prices.json"]))

            self.assertFalse(status["syncing"])
            self.assertIsNotNone(status["last_error"])
            self.assertIn("network down", status["last_error"])

    def test_sync_files_missing_gh_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            p1 = os.path.join(tmp, "prices.json")
            with open(p1, "w", encoding="utf-8") as f:
                json.dump([], f)

            sync = GistCloudSync(gist_id="abc123", files_map={"prices.json": p1})
            with patch("pipeline.scraper.is_serverless_runtime", return_value=False), \
                 patch("asyncio.create_subprocess_exec", new_callable=AsyncMock, side_effect=FileNotFoundError()):
                status = asyncio.run(sync.sync_files(["prices.json"]))

            self.assertFalse(status["syncing"])
            self.assertIn("gh CLI not found", status["last_error"])

    def test_sync_files_serverless_noop(self):
        sync = GistCloudSync(gist_id="abc123", files_map={"prices.json": "missing.json"})
        with patch("pipeline.scraper.is_serverless_runtime", return_value=True), \
             patch("asyncio.create_subprocess_exec", new_callable=AsyncMock) as mock_exec:
            status = asyncio.run(sync.sync_files())

        mock_exec.assert_not_called()
        self.assertIsNone(status["last_synced"])


class TestSaveActiveStationsCache(unittest.TestCase):
    def test_whitelist_merge_floor_mirror_and_prices_upsert(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = os.path.join(tmp, "data")
            pub_dir = os.path.join(tmp, "public", "data")
            os.makedirs(data_dir)
            os.makedirs(pub_dir)

            cache_path = os.path.join(data_dir, "active_stations_cache.json")
            prices_path = os.path.join(data_dir, "prices.json")
            db_path = os.path.join(data_dir, "prices.db")

            existing = [_make_station(i) for i in range(60)]
            with open(cache_path, "w", encoding="utf-8") as f:
                json.dump(existing, f)
            with open(prices_path, "w", encoding="utf-8") as f:
                json.dump([], f)

            pipeline = PricingScraperPipeline()

            with patch("pipeline.scraper.PRICES_JSON", prices_path), \
                 patch("pipeline.scraper.PRICES_DB", db_path), \
                 patch("pipeline.scraper.DATA_DIR", data_dir):
                # Safety floor rejects tiny payload (< 50)
                with self.assertRaises(ValueError):
                    pipeline.save_active_stations_cache(
                        existing[:10],
                        active_cache_path=cache_path,
                        public_data_dir=pub_dir,
                    )

                # Safety floor rejects < 80% of existing (45 < 48)
                with self.assertRaises(ValueError):
                    pipeline.save_active_stations_cache(
                        existing[:45],
                        active_cache_path=cache_path,
                        public_data_dir=pub_dir,
                    )

                # Valid payload with transient UI keys + new Tesla CCS1, Tesla NACS, and unverified null-price stations
                incoming = [
                    _make_station(i, _routeDist=12.3, amenities={"food": 2}, markerRef="drop_me")
                    for i in range(60)
                ]
                incoming.append(
                    _make_station(
                        99,
                        id="tesla-new-site",
                        network="Tesla CCS1",
                        kw=250,
                        off=0.41,
                        on=0.58,
                        _tempFlag=True,
                    )
                )
                incoming.append(
                    _make_station(
                        100,
                        id="tesla-nacs-only",
                        network="Tesla NACS",
                        kw=250,
                        off=0.42,
                        on=0.55,
                    )
                )
                incoming.append(
                    _make_station(
                        101,
                        id="unknown-tariff-site",
                        network="Electrify America",
                        kw=150,
                        off=None,
                        on=None,
                        price_verified=False,
                    )
                )
                res = pipeline.save_active_stations_cache(
                    incoming,
                    active_cache_path=cache_path,
                    public_data_dir=pub_dir,
                )

            self.assertEqual(res["count"], 63)
            self.assertEqual(res["added"], 3)
            self.assertEqual(res["prices_upserted"], 62)
            self.assertEqual(res["prices_path"], prices_path)

            with open(cache_path, "r", encoding="utf-8") as f:
                saved_local = json.load(f)
            with open(os.path.join(pub_dir, "active_stations_cache.json"), "r", encoding="utf-8") as f:
                saved_pub = json.load(f)

            self.assertEqual(saved_local, saved_pub)
            for rec in saved_local:
                self.assertNotIn("_routeDist", rec)
                self.assertNotIn("amenities", rec)
                self.assertNotIn("markerRef", rec)
                self.assertNotIn("_tempFlag", rec)

            with open(prices_path, "r", encoding="utf-8") as f:
                saved_prices = json.load(f)
            new_entry = next(s for s in saved_prices if s["id"] == "tesla-new-site")
            self.assertEqual(new_entry["connectors"], ["NACS", "MagicDock"])
            self.assertEqual(new_entry["power_kw"], 250.0)
            nacs_entry = next(s for s in saved_prices if s["id"] == "tesla-nacs-only")
            self.assertEqual(nacs_entry["connectors"], ["NACS"])
            self.assertFalse(any(s["id"] == "unknown-tariff-site" for s in saved_prices))


class TestServerlessEndpointGuards(unittest.TestCase):
    def test_501_guards_when_serverless(self):
        with patch.object(app_module, "is_serverless_runtime", return_value=True):
            r1 = asyncio.run(app_module.pull_ocm_stations(app_module.PullOcmRequest()))
            r2 = asyncio.run(
                app_module.update_single_price(
                    app_module.UpdatePriceRequest(station_id="x", price=0.50)
                )
            )
            r3 = asyncio.run(app_module.sync_cloud_endpoint())
            r4 = asyncio.run(
                app_module.save_active_cache_endpoint(
                    app_module.SaveActiveCacheRequest(stations=[])
                )
            )
            status_resp = asyncio.run(app_module.get_sync_status())

        self.assertEqual(r1.status_code, 501)
        self.assertEqual(r2.status_code, 501)
        self.assertEqual(r3.status_code, 501)
        self.assertEqual(r4.status_code, 501)
        self.assertTrue(status_resp["serverless"])


class TestStationManagerGistFetch(unittest.TestCase):
    def test_serverless_gist_fetch_uses_ttl_cache_and_fallback(self):
        sample_remote = [
            {
                "id": "gist-station-1",
                "name": "Gist Station",
                "network": "IONNA",
                "city": "Cambridge",
                "state": "OH",
                "latitude": 40.0,
                "longitude": -81.5,
                "power_kw": 350.0,
                "connectors": ["CCS1"],
                "rate_regular": {"off_peak": 0.35, "on_peak": 0.35},
                "gm_discount_eligible": True,
                "gm_discount_pct": 0.1,
                "ea_pass_eligible": False,
                "membership_rate": {"off_peak": 0.32, "on_peak": 0.32},
                "session_fee": 0.0,
                "plugshare_url": "https://example.com",
            }
        ]

        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps(sample_remote).encode("utf-8")
        mock_resp.__enter__.return_value = mock_resp
        mock_resp.__exit__.return_value = False

        with patch("engine.station_manager._is_serverless_env", return_value=True), \
             patch("engine.station_manager.urllib.request.urlopen", return_value=mock_resp) as mock_open:
            sm = StationManager()
            self.assertEqual(len(sm.stations), 1)
            self.assertEqual(sm.stations[0].id, "gist-station-1")
            self.assertEqual(mock_open.call_count, 1)

            # Second load within TTL should hit in-memory cache without re-fetching
            sm.load_stations()
            self.assertEqual(mock_open.call_count, 1)

        # Fallback to local data/prices.json when Gist fetch raises
        with patch("engine.station_manager._is_serverless_env", return_value=True), \
             patch("engine.station_manager.urllib.request.urlopen", side_effect=OSError("offline")):
            sm_fb = StationManager()
            self.assertGreater(len(sm_fb.stations), 100)


class TestHardeningGuards(unittest.TestCase):
    def test_atomic_safe_write_json_leaves_no_tmp_files(self):
        from pipeline.scraper import _FALLBACK_PATHS, _safe_write_json

        with tempfile.TemporaryDirectory() as tmp:
            target = os.path.join(tmp, "out.json")
            written = _safe_write_json(target, {"ok": True})
            self.assertEqual(written, target)
            with open(target, "r", encoding="utf-8") as f:
                self.assertEqual(json.load(f), {"ok": True})
            leftovers = [n for n in os.listdir(tmp) if n.startswith(".tmp_")]
            self.assertEqual(leftovers, [])
            self.assertNotIn(target, _FALLBACK_PATHS)

    def test_station_manager_skips_null_and_zero_tariffs(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "prices.json")
            data = [
                {
                    "id": "null-rate",
                    "name": "Null Rate",
                    "network": "Electrify America",
                    "city": "A",
                    "state": "PA",
                    "latitude": 40.0,
                    "longitude": -80.0,
                    "power_kw": 150.0,
                    "connectors": ["CCS1"],
                    "rate_regular": {"off_peak": None, "on_peak": None},
                },
                {
                    "id": "zero-rate",
                    "name": "Zero Rate",
                    "network": "Electrify America",
                    "city": "B",
                    "state": "PA",
                    "latitude": 40.1,
                    "longitude": -80.1,
                    "power_kw": 150.0,
                    "connectors": ["CCS1"],
                    "rate_regular": {"off_peak": 0.0, "on_peak": 0.0},
                },
                {
                    "id": "valid-rate",
                    "name": "Valid Rate",
                    "network": "IONNA",
                    "city": "C",
                    "state": "OH",
                    "latitude": 40.2,
                    "longitude": -80.2,
                    "power_kw": 350.0,
                    "connectors": ["CCS1", "NACS"],
                    "rate_regular": {"off_peak": 0.39, "on_peak": 0.39},
                    "membership_rate": {"off_peak": None, "on_peak": 0.35},
                },
            ]
            with open(p, "w", encoding="utf-8") as f:
                json.dump(data, f)

            sm = StationManager(data_file_path=p)
            self.assertEqual([s.id for s in sm.stations], ["valid-rate"])
            self.assertEqual(sm.stations[0].membership_rate_off_peak, 0.39)
            self.assertEqual(sm.stations[0].membership_rate_on_peak, 0.35)

    def test_pull_ocm_skips_unverified_and_mirrors_public_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = os.path.join(tmp, "data")
            pub_dir = os.path.join(tmp, "public", "data")
            os.makedirs(data_dir)
            os.makedirs(pub_dir)
            prices_path = os.path.join(data_dir, "prices.json")
            db_path = os.path.join(data_dir, "prices.db")
            with open(prices_path, "w", encoding="utf-8") as f:
                json.dump([], f)

            pipeline = PricingScraperPipeline()
            fake_poi = [
                {
                    "ID": 999001,
                    "OperatorID": 3318,
                    "OperatorInfo": {"Title": "Electrify America"},
                    "AddressInfo": {
                        "ID": 999001,
                        "Title": "Unverified EA",
                        "Town": "Pittsburgh",
                        "StateOrProvince": "PA",
                        "Latitude": 40.44,
                        "Longitude": -79.99,
                    },
                    "Connections": [{"PowerKW": 150, "Quantity": 4}],
                },
                {
                    "ID": 999002,
                    "OperatorID": 23,
                    "OperatorInfo": {"Title": "Tesla"},
                    "AddressInfo": {
                        "ID": 999002,
                        "Title": "Verified Tesla NACS",
                        "Town": "Cranberry",
                        "StateOrProvince": "PA",
                        "Latitude": 40.69,
                        "Longitude": -80.11,
                    },
                    "Connections": [{"PowerKW": 250, "Quantity": 8, "ConnectionTypeID": 27}],
                },
            ]

            def fake_match(st_id, network, state, city, title, line1, lat, lon, uc, scraped_db):
                if "999002" in st_id:
                    return (0.45, "https://example.com/tesla", False)
                return (None, None, None)

            with patch("pipeline.scraper.DATA_DIR", data_dir), \
                 patch("pipeline.scraper.PRICES_JSON", prices_path), \
                 patch("pipeline.scraper.PRICES_DB", db_path), \
                 patch.object(pipeline.ocm_client, "discover_chargers_for_states", new_callable=AsyncMock, return_value=fake_poi), \
                 patch.object(pipeline, "load_scraped_database", return_value={}), \
                 patch.object(pipeline, "match_station_price", side_effect=fake_match):
                result = asyncio.run(pipeline.pull_ocm_stations(states=["PA"]))

            self.assertEqual(len(result), 1)
            self.assertEqual(result[0]["network"], "Tesla NACS")
            self.assertEqual(result[0]["connectors"], ["NACS"])
            with open(os.path.join(pub_dir, "prices.json"), "r", encoding="utf-8") as f:
                self.assertEqual(json.load(f), result)

    def test_reload_station_manager_follows_fallback_and_resets(self):
        from pipeline.scraper import _FALLBACK_PATHS

        orig_path = app_module.station_manager.data_file_path
        try:
            with tempfile.TemporaryDirectory() as tmp:
                fb_path = os.path.join(tmp, "prices.json")
                with open(fb_path, "w", encoding="utf-8") as f:
                    json.dump([
                        {
                            "id": "fb-station",
                            "name": "Fallback",
                            "network": "IONNA",
                            "city": "X",
                            "state": "OH",
                            "latitude": 40.0,
                            "longitude": -81.0,
                            "power_kw": 350.0,
                            "connectors": ["CCS1"],
                            "rate_regular": {"off_peak": 0.39, "on_peak": 0.39},
                        }
                    ], f)

                _FALLBACK_PATHS[app_module.PRICES_JSON] = fb_path
                try:
                    app_module._reload_station_manager()
                    self.assertEqual(app_module.station_manager.data_file_path, fb_path)
                    self.assertEqual([s.id for s in app_module.station_manager.stations], ["fb-station"])
                finally:
                    _FALLBACK_PATHS.pop(app_module.PRICES_JSON, None)

                app_module._reload_station_manager()
                self.assertEqual(app_module.station_manager.data_file_path, app_module.PRICES_JSON)
        finally:
            app_module.station_manager.data_file_path = orig_path
            app_module.station_manager.load_stations()

    def test_update_single_station_price_reads_fallback_scraped_store(self):
        from pipeline.scraper import _FALLBACK_PATHS

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = os.path.join(tmp, "data")
            pub_dir = os.path.join(tmp, "public", "data")
            os.makedirs(data_dir)
            os.makedirs(pub_dir)
            canonical_scraped = os.path.join(data_dir, "scraped_prices.json")
            fb_scraped = os.path.join(tmp, "fallback_scraped_prices.json")
            prices_path = os.path.join(data_dir, "prices.json")

            with open(canonical_scraped, "w", encoding="utf-8") as f:
                json.dump({"dcfc": [{"dcfc_id": 1, "price": 0.40}, {"dcfc_id": 2, "price": 0.42}]}, f)
            with open(fb_scraped, "w", encoding="utf-8") as f:
                json.dump({"dcfc": [{"dcfc_id": 1, "price": 0.51, "verified": True}, {"dcfc_id": 2, "price": 0.42}]}, f)
            with open(prices_path, "w", encoding="utf-8") as f:
                json.dump([], f)

            pipeline = PricingScraperPipeline()
            _FALLBACK_PATHS[canonical_scraped] = fb_scraped
            try:
                with patch("pipeline.scraper.DATA_DIR", data_dir), \
                     patch("pipeline.scraper.SCRAPED_PRICES_JSON", canonical_scraped), \
                     patch("pipeline.scraper.PRICES_JSON", prices_path):
                    pipeline.update_single_station_price("dcfc-2", 0.55)
            finally:
                _FALLBACK_PATHS.pop(canonical_scraped, None)

            with open(canonical_scraped, "r", encoding="utf-8") as f:
                saved = json.load(f)
            by_id = {d["dcfc_id"]: d["price"] for d in saved["dcfc"]}
            self.assertEqual(by_id[1], 0.51)
            self.assertEqual(by_id[2], 0.55)


if __name__ == "__main__":
    unittest.main()
