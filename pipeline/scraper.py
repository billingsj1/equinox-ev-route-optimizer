"""
Orchestrator for automated CPO discovery and real station-specific price scraper pipeline.
Discovers stations via Open Charge Map (OCM) in OH, PA, NJ, WV, MD (CCS1 >= 100 kW),
scrapes station-specific pricing from DCFC Tracker, IONNA, Mercedes-Benz HPC, and ChargePoint live endpoints,
persists verified rates with direct inspection URLs, and flags unverified stations for manual entry.
Never uses synthetic flat network tariffs.
"""
import asyncio
import json
import os
import shutil
import sqlite3
import logging
import tempfile
from typing import List, Dict, Any, Optional, Tuple, Callable
from datetime import date, datetime, timezone
import math
import re

from pipeline.networks.chargepoint import ChargePointAdapter
from pipeline.networks.mercedes_benz import MercedesBenzAdapter
from pipeline.networks.ionna import IONNAAdapter
from pipeline.networks.dcfc_tracker import DCFCTrackerAdapter
from pipeline.networks.open_charge_map import OpenChargeMapClient
from pipeline.networks.tesla import (
    TeslaSuperchargerAdapter,
    TESLA_REQUEST_BUDGET,
    TESLA_WAVE_SIZE,
    TOU_NAMED_PRESETS,
    TOU_TEMPLATES_BY_STATE,
    build_priority_tesla_queue,
    prioritize_tesla_stations,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("pricing_pipeline")

DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data")
PRICES_JSON = os.path.join(DATA_DIR, "prices.json")
SCRAPED_PRICES_JSON = os.path.join(DATA_DIR, "scraped_prices.json")
PRICES_DB = os.path.join(DATA_DIR, "prices.db")
ACTIVE_STATIONS_CACHE_JSON = os.path.join(DATA_DIR, "active_stations_cache.json")

CLOUD_SYNC_GIST_OWNER = "billingsj1"
CLOUD_SYNC_GIST_ID = "ee121bf91df4a6f0dbc91627efaa9389"
ACTIVE_CACHE_ALLOWED_KEYS = frozenset({
    "id", "name", "network", "lat", "lon", "city", "state", "kw",
    "off", "on", "mem_off", "mem_on", "gm", "gm_pct", "ea_pass",
    "price_verified", "plug", "ocm_id", "dcfc_id", "tesla_slug",
    "stalls", "tou_rates", "manually_verified", "raw_outlier_price",
})

_DB_COMMIT_LOCK = asyncio.Lock()
_FALLBACK_PATHS: Dict[str, str] = {}


def is_serverless_runtime() -> bool:
    """Returns True when executing in a read-only serverless environment (Vercel / AWS Lambda)."""
    if os.environ.get("VERCEL") or os.environ.get("AWS_LAMBDA_FUNCTION_NAME"):
        return True
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        probe_path = os.path.join(DATA_DIR, f".write_probe_{os.getpid()}")
        with open(probe_path, "w", encoding="utf-8") as f:
            f.write("")
        os.remove(probe_path)
        return False
    except (OSError, PermissionError):
        return True


def _resolve_json_path(path: str) -> str:
    """Returns the active path for a JSON store, preferring a prior /tmp fallback if written."""
    fb = _FALLBACK_PATHS.get(path)
    if fb and os.path.exists(fb):
        return fb
    return path


def _atomic_write_json(target_path: str, payload: Any) -> None:
    """Writes JSON atomically via temp file + fsync + os.replace in the same directory."""
    parent = os.path.dirname(target_path) or "."
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, target_path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _safe_write_json(path: str, payload: Any) -> str:
    """Atomically writes JSON to path, falling back to /tmp/<basename> if filesystem is read-only."""
    try:
        _atomic_write_json(path, payload)
        _FALLBACK_PATHS.pop(path, None)
        return path
    except (OSError, PermissionError) as exc:
        fallback_path = os.path.join(tempfile.gettempdir(), os.path.basename(path))
        logger.warning(f"Could not write {path} ({exc}); falling back to {fallback_path}")
        _atomic_write_json(fallback_path, payload)
        _FALLBACK_PATHS[path] = fallback_path
        return fallback_path


def _parse_utc_ts(ts: Any) -> Optional[datetime]:
    if not ts or not isinstance(ts, str):
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    except Exception:
        return None


def _merge_tesla_records(
    existing_list: List[Dict[str, Any]],
    updated_list: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """
    Merges updated Tesla records into existing_list by slug (fallback id), preserving
    existing verified rate/TOU/last_scraped fields if an update has rate_on=None or an
    older last_scraped timestamp than the stored record.
    """
    merged: List[Dict[str, Any]] = []
    index_by_key: Dict[str, int] = {}

    def _rec_key(rec: Dict[str, Any]) -> str:
        slug = str(rec.get("slug") or "").strip().lower()
        if slug:
            return f"slug:{slug}"
        return f"id:{str(rec.get('id') or '').strip().lower()}"

    for rec in (existing_list or []):
        copy_rec = dict(rec)
        key = _rec_key(copy_rec)
        if key not in ("slug:", "id:"):
            index_by_key[key] = len(merged)
        merged.append(copy_rec)

    for upd in (updated_list or []):
        if not isinstance(upd, dict):
            continue
        key = _rec_key(upd)
        if key in index_by_key:
            idx = index_by_key[key]
            existing = merged[idx]
            new_rec = dict(upd)

            ex_has_rate = existing.get("rate_on") is not None and existing.get("rate_on") > 0
            new_has_rate = new_rec.get("rate_on") is not None and new_rec.get("rate_on") > 0
            ex_dt = _parse_utc_ts(existing.get("last_scraped"))
            new_dt = _parse_utc_ts(new_rec.get("last_scraped"))
            upd_is_older = bool(ex_dt and (new_dt is None or new_dt < ex_dt))

            if ex_has_rate and (not new_has_rate or upd_is_older):
                for field in ("rate_on", "rate_off", "mem_on", "mem_off", "tou_rates", "last_scraped"):
                    if field in existing:
                        new_rec[field] = existing[field]
            elif not new_rec.get("last_scraped") and existing.get("last_scraped"):
                new_rec["last_scraped"] = existing["last_scraped"]
            if not new_rec.get("stalls") and existing.get("stalls"):
                new_rec["stalls"] = existing["stalls"]
            merged[idx] = new_rec
        else:
            copy_upd = dict(upd)
            if key not in ("slug:", "id:"):
                index_by_key[key] = len(merged)
            merged.append(copy_upd)

    return merged


class GistCloudSync:
    """Pushes updated JSON data files to the single unlisted GitHub Gist via `gh` CLI."""

    def __init__(
        self,
        gist_id: Optional[str] = None,
        files_map: Optional[Dict[str, str]] = None,
    ):
        self.gist_id = (
            gist_id
            if gist_id is not None
            else os.environ.get("CLOUD_SYNC_GIST_ID", CLOUD_SYNC_GIST_ID)
        ).strip()
        self.files_map: Dict[str, str] = (
            dict(files_map)
            if files_map is not None
            else {
                "scraped_prices.json": SCRAPED_PRICES_JSON,
                "prices.json": PRICES_JSON,
                "active_stations_cache.json": ACTIVE_STATIONS_CACHE_JSON,
            }
        )
        self._lock = asyncio.Lock()
        self._status: Dict[str, Any] = {
            "syncing": False,
            "last_synced": None,
            "last_error": None,
            "files_synced": [],
            "gist_id": self.gist_id,
        }

    def get_status(self) -> Dict[str, Any]:
        snap = dict(self._status)
        snap["files_synced"] = list(self._status.get("files_synced") or [])
        return snap

    async def sync_files(self, filenames: Optional[List[str]] = None) -> Dict[str, Any]:
        if is_serverless_runtime() or not self.gist_id:
            return self.get_status()

        requested = list(filenames) if filenames is not None else list(self.files_map.keys())
        targets: List[Tuple[str, str]] = []
        for fname in requested:
            local_path = self.files_map.get(fname)
            if local_path:
                resolved = _resolve_json_path(local_path)
                if os.path.exists(resolved):
                    targets.append((fname, resolved))

        if not targets:
            return self.get_status()

        async with self._lock:
            self._status["syncing"] = True
            self._status["last_error"] = None
            synced: List[str] = []
            errors: List[str] = []
            try:
                for fname, local_path in targets:
                    proc = None
                    try:
                        proc = await asyncio.create_subprocess_exec(
                            "gh", "gist", "edit", self.gist_id,
                            "--filename", fname, local_path,
                            stdout=asyncio.subprocess.PIPE,
                            stderr=asyncio.subprocess.PIPE,
                        )
                        _, stderr_bytes = await asyncio.wait_for(proc.communicate(), timeout=45.0)
                        if proc.returncode == 0:
                            synced.append(fname)
                        else:
                            err_text = (stderr_bytes or b"").decode("utf-8", errors="replace").strip()
                            msg = f"{fname}: gh exited {proc.returncode}" + (f" ({err_text})" if err_text else "")
                            logger.warning(f"Gist sync failed for {msg}")
                            errors.append(msg)
                    except asyncio.CancelledError:
                        if proc is not None and proc.returncode is None:
                            try:
                                proc.terminate()
                                await asyncio.wait_for(proc.wait(), timeout=5.0)
                            except (ProcessLookupError, asyncio.TimeoutError):
                                try:
                                    proc.kill()
                                    await proc.wait()
                                except ProcessLookupError:
                                    pass
                        raise
                    except FileNotFoundError:
                        msg = "gh CLI not found on PATH"
                        logger.warning(f"Gist sync skipped: {msg}")
                        errors.append(msg)
                        break
                    except asyncio.TimeoutError:
                        if proc is not None and proc.returncode is None:
                            try:
                                proc.terminate()
                                await asyncio.wait_for(proc.wait(), timeout=5.0)
                            except (ProcessLookupError, asyncio.TimeoutError):
                                try:
                                    proc.kill()
                                    await proc.wait()
                                except ProcessLookupError:
                                    pass
                        msg = f"{fname}: gh gist edit timed out"
                        logger.warning(f"Gist sync failed: {msg}")
                        errors.append(msg)
                    except Exception as exc:
                        msg = f"{fname}: {exc}"
                        logger.warning(f"Gist sync failed for {msg}")
                        errors.append(msg)

                if errors:
                    self._status["last_error"] = "; ".join(errors)
                    if synced:
                        self._status["files_synced"] = synced
                else:
                    self._status["last_synced"] = datetime.now(timezone.utc).isoformat()
                    self._status["files_synced"] = synced
                    self._status["last_error"] = None
            finally:
                self._status["syncing"] = False

            return self.get_status()

    def schedule_sync(self, filenames: Optional[List[str]] = None) -> None:
        if is_serverless_runtime() or not self.gist_id:
            return
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(self.sync_files(filenames))
        except RuntimeError:
            pass


class TeslaBackgroundRefreshManager:
    """Manages a single background asyncio.Task for Waves 2+ of Tesla price refreshes."""

    def __init__(self):
        self._task: Optional[asyncio.Task] = None
        self._status: Dict[str, Any] = {
            "active": False,
            "current_wave": 0,
            "total_waves": 0,
            "scraped_so_far": 0,
            "total_queued": 0,
            "rate_limited": False,
            "last_updated": None,
            "completed": False,
            "serverless": False,
        }

    def get_status(self) -> Dict[str, Any]:
        return dict(self._status)

    async def cancel(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            except Exception as e:
                logger.warning(f"Error cancelling background Tesla refresh task: {e}")
        self._task = None
        self._status["active"] = False

    def start_remaining_waves(
        self,
        pipeline: "PricingScraperPipeline",
        remaining_waves: List[List[Dict[str, Any]]],
        wave1_scraped: int,
        total_queued: int,
        total_waves: int,
        on_wave_saved: Optional[Callable[[], None]] = None,
        cooldown_seconds: float = 70.0,
        on_all_waves_done: Optional[Callable[[], Any]] = None,
    ) -> None:
        self._status = {
            "active": True,
            "current_wave": 1,
            "total_waves": total_waves,
            "scraped_so_far": wave1_scraped,
            "total_queued": total_queued,
            "rate_limited": False,
            "last_updated": datetime.now(timezone.utc).isoformat(),
            "completed": False,
            "serverless": False,
        }

        async def _runner() -> None:
            any_saved = False
            try:
                for offset, wave in enumerate(remaining_waves, start=2):
                    self._status["current_wave"] = offset
                    budget_wait = TESLA_REQUEST_BUDGET.seconds_until_available(min_needed=max(5, len(wave)))
                    wait_secs = max(cooldown_seconds, budget_wait)
                    logger.info(
                        f"Background Tesla refresh: waiting {wait_secs:.0f}s before wave {offset}/{total_waves} ({len(wave)} stations)..."
                    )
                    await asyncio.sleep(wait_secs)

                    wave_res = await pipeline.tesla_adapter.scrape_tesla_wave(
                        wave, existing_records=pipeline.load_scraped_database().get("tesla", [])
                    )
                    wave_records = wave_res.get("records") or []
                    wave_scraped = int(wave_res.get("scraped_count") or 0)
                    if wave_records and wave_scraped > 0:
                        await pipeline._commit_tesla_records(wave_records)
                        any_saved = True
                        if on_wave_saved:
                            try:
                                on_wave_saved()
                            except Exception as cb_err:
                                logger.warning(f"on_wave_saved callback error: {cb_err}")

                    self._status["scraped_so_far"] += wave_scraped
                    self._status["last_updated"] = datetime.now(timezone.utc).isoformat()

                    if wave_res.get("rate_limited"):
                        self._status["rate_limited"] = True
                        logger.warning(
                            f"Background Tesla refresh paused due to Akamai rate limit at wave {offset}/{total_waves}."
                        )
                        break

                self._status["completed"] = True
            except asyncio.CancelledError:
                logger.info("Background Tesla refresh cancelled cleanly; prior waves remain saved.")
                raise
            except Exception as e:
                logger.warning(f"Background Tesla refresh encountered error: {e}")
            finally:
                if any_saved and on_all_waves_done:
                    try:
                        res = on_all_waves_done()
                        if asyncio.iscoroutine(res):
                            await res
                    except Exception as cb_err:
                        logger.warning(f"on_all_waves_done callback error: {cb_err}")
                self._status["active"] = False
                self._status["last_updated"] = datetime.now(timezone.utc).isoformat()

        self._task = asyncio.create_task(_runner())

APPLEGREEN_FIXED_RATE = 0.59

def is_applegreen_station(
    st_id: str = "",
    network: str = "",
    title: str = "",
) -> bool:
    s_id = (st_id or "").strip().lower()
    s_net = (network or "").strip().lower()
    s_title = (title or "").strip().lower()
    return (
        s_net == "applegreen"
        or "applegreen" in s_net
        or s_id.startswith("ag-")
        or "applegreen" in s_title
    )

# Known manually verified station tariffs
MANUALLY_VERIFIED_OVERRIDES = {
    "cp-hancock-md": {"price": 0.40, "url": "https://driver.chargepoint.com/stations/13210691"},
    "ionna-cambridge-oh": {"price": 0.39, "url": "https://www.ionna.com/ev-charging-stations/oh/cambridge/61600-southgate-rd-43725/"},
    "ionna-chester-springs-pa": {"price": 0.35, "url": "https://www.ionna.com/ev-charging-stations/pa/chester-springs/1800-ticonderoga-blvd-19425/"},
    "ionna-frederick-md": {"price": 0.39, "url": "https://www.ionna.com/ev-charging-stations/md/frederick/1390-w-patrick-st-21703/"},
    "ionna-elkton-md": {"price": 0.39, "url": "https://www.ionna.com/ev-charging-stations/md/elkton/1657-elkton-rd-21921/"},
    "mb-washington-pa": {"price": 0.44, "url": "https://mercedesbenzhpc.com/charging-station/pa-washington-the-old-mill/"},
    "evgo-pilot-belmont-oh": {"price": 0.53, "url": "https://dcfctracker.com/stations/371850", "gm_discount_eligible": False},
    "ocm-306630": {"price": 0.53, "url": "https://dcfctracker.com/stations/371850", "gm_discount_eligible": False},
    "evgo-pilot-marengo-oh": {"price": 0.69, "url": "https://dcfctracker.com/stations/347668", "gm_discount_eligible": False},
    "ocm-306512": {"price": 0.69, "url": "https://dcfctracker.com/stations/347668", "gm_discount_eligible": False},
    "ocm-351529": {"price": 0.69, "url": "https://dcfctracker.com/stations/347668", "gm_discount_eligible": False},
    "evgo-farley-nj": {"price": 0.66, "url": "https://dcfctracker.com/stations/228536", "gm_discount_eligible": True},
    "ocm-225139": {"price": 0.66, "url": "https://dcfctracker.com/stations/228536", "gm_discount_eligible": True},
    "evgo-hollinswood-md": {"price": 0.61, "url": "https://dcfctracker.com/stations/322293", "gm_discount_eligible": True},
    "ocm-294317": {"price": 0.61, "url": "https://dcfctracker.com/stations/322293", "gm_discount_eligible": True},
    "cp-potomac-edison-canal-md": {"price": 0.34, "url": "https://dcfctracker.com/stations/300557", "gm_discount_eligible": False},
    "ocm-282416": {"price": 0.34, "url": "https://dcfctracker.com/stations/300557", "gm_discount_eligible": False}
}

# Blacklisted stations (fake OCM entries, permanently/temporarily closed locations, or purged legacy duplicates)
BLOCKED_OCM_IDS = {307653, 285227, 307817} # 307653 = Fake IONNA Huber Heights; 285227 = Menlo Park Mall closed EVgo; 307817 = Myerstown EVgo GM Energy
BLOCKED_STATION_IDS = {
    "ag-newburg-pa",
    "ag-waterfall-pa",
    "ea-belle-vernon-pa",
    "ea-hagerstown-md",
    "ea-carlisle-pa",
    "tesla-somerset-pa",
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

def is_station_blocked(st_id: str, title: str = "", city: str = "", network: str = "", ocm_id: Optional[int] = None) -> bool:
    if ocm_id in BLOCKED_OCM_IDS:
        return True
    if st_id in BLOCKED_STATION_IDS:
        return True
    t = f"{st_id} {title} {city} {network}".lower()
    if "huber heights" in t and "ionna" in t:
        return True
    if "menlo park" in t:
        return True
    if "myerstown" in t:
        return True
    return False

def haversine_miles(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 3958.8
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2.0) ** 2
    return 2.0 * r * math.asin(math.sqrt(max(0.0, min(1.0, a))))

class PricingScraperPipeline:
    def __init__(self, ocm_key: Optional[str] = None):
        self.ocm_client = OpenChargeMapClient(api_key=ocm_key)
        self.chargepoint_adapter = ChargePointAdapter()
        self.mercedes_adapter = MercedesBenzAdapter()
        self.ionna_adapter = IONNAAdapter()
        self.dcfc_adapter = DCFCTrackerAdapter()
        self.tesla_adapter = TeslaSuperchargerAdapter()

    def _init_sqlite_db(self):
        conn = sqlite3.connect(PRICES_DB)
        cursor = conn.cursor()
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS stations (
                id TEXT PRIMARY KEY,
                network TEXT,
                name TEXT,
                city TEXT,
                state TEXT,
                latitude REAL,
                longitude REAL,
                power_kw REAL,
                rate_off_peak REAL,
                rate_on_peak REAL,
                gm_discount_eligible INTEGER,
                ea_pass_eligible INTEGER,
                membership_rate_off_peak REAL,
                membership_rate_on_peak REAL,
                session_fee REAL,
                plugshare_url TEXT,
                price_verified INTEGER DEFAULT 1,
                last_updated TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cursor.execute("PRAGMA table_info(stations)")
        columns = [col[1] for col in cursor.fetchall()]
        if "price_verified" not in columns:
            cursor.execute("ALTER TABLE stations ADD COLUMN price_verified INTEGER DEFAULT 1")
        conn.commit()
        conn.close()

    def _save_to_sqlite(self, stations: List[Dict[str, Any]]):
        self._init_sqlite_db()
        conn = sqlite3.connect(PRICES_DB)
        cursor = conn.cursor()
        for s in stations:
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
                1 if s.get("price_verified", True) else 0
            ))
        conn.commit()
        conn.close()

    def load_scraped_database(self) -> Dict[str, Any]:
        target = _resolve_json_path(SCRAPED_PRICES_JSON)
        if os.path.exists(target):
            with open(target, "r", encoding="utf-8") as f:
                return json.load(f)
        return {"dcfc": [], "ionna": [], "mercedes": [], "tesla": []}

    def load_existing_stations(self) -> Dict[str, Dict[str, Any]]:
        stations = {}
        path = _resolve_json_path(PRICES_JSON)
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                for item in json.load(f):
                    stations[item["id"]] = item
        return stations

    async def _commit_tesla_records(self, wave_records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Reloads latest DB under lock, merges wave_records safely, saves JSON mirrors & syncs prices."""
        async with _DB_COMMIT_LOCK:
            latest_db = self.load_scraped_database()
            latest_db["tesla"] = _merge_tesla_records(latest_db.get("tesla", []), wave_records)
            self._save_scraped_database(latest_db)
            return self._sync_prices_from_scraped_db(latest_db)

    def match_station_price(
        self,
        st_id: str,
        network: str,
        state: str,
        city: str,
        title: str,
        address: str,
        lat: Optional[float],
        lon: Optional[float],
        usage_cost: Optional[str],
        scraped_db: Dict[str, Any],
        tesla_slug: Optional[str] = None,
    ) -> Tuple[Optional[float], Optional[str], Optional[bool]]:
        """
        Matches station against real scraped sources with NO synthetic guessing.
        Returns (price, source_url, gm_eligible) or (None, fallback_url, gm_eligible).
        """
        if is_station_blocked(st_id, title, city, network):
            return None, None, False

        # Applegreen stations are hardcoded to $0.59/kWh and excluded from automatic scrapers/matchers
        if is_applegreen_station(st_id, network, title):
            return None, None, False

        # 1. Check manually verified overrides
        if st_id in MANUALLY_VERIFIED_OVERRIDES:
            ov = MANUALLY_VERIFIED_OVERRIDES[st_id]
            return ov["price"], ov["url"], ov.get("gm_discount_eligible")

        # 2. Check Tesla Magic Dock and NACS real scraped stations (Two-pass exact-first matcher)
        if network in ("Tesla", "Tesla CCS1", "Tesla NACS"):
            s_id_lower = (st_id or "").strip().lower()
            s_slug_lower = (tesla_slug or "").strip().lower()
            tesla_records = scraped_db.get("tesla", [])

            # Pass 1: Exact ID / slug match across all records
            for t in tesla_records:
                t_slug = (t.get("slug") or "").strip().lower()
                t_id = (t.get("id") or "").strip().lower()
                id_match = bool(s_id_lower and ((t_id and s_id_lower == t_id) or (t_slug and s_id_lower == f"tesla-{t_slug}")))
                slug_match = bool(s_slug_lower and ((t_slug and s_slug_lower == t_slug) or (t_id and s_slug_lower == t_id.replace("tesla-", ""))))
                if id_match or slug_match:
                    return t["rate_on"], t.get("url"), False

            # Pass 2: Tight nearest-neighbor fallback ONLY when station has no tesla_slug
            if not s_slug_lower and lat is not None and lon is not None:
                best_t = None
                best_dist = 0.25
                for t in tesla_records:
                    t_lat = t.get("lat")
                    t_lon = t.get("lon")
                    if t_lat is None or t_lon is None:
                        continue
                    dist = haversine_miles(lat, lon, t_lat, t_lon)
                    if dist < best_dist:
                        best_dist = dist
                        best_t = t
                if best_t is not None:
                    return best_t["rate_on"], best_t.get("url"), False

            return None, None, False

        # 3. Check IONNA real scraped stations
        if network == "IONNA" and lat is not None and lon is not None:
            for ion in scraped_db.get("ionna", []):
                if haversine_miles(lat, lon, ion["lat"], ion["lon"]) < 1.0:
                    return ion["price"], ion["url"], True

        # 4. Check DCFC Tracker real scraped stations (Distance-first + hardened text fallback)
        line_clean = (address or "").lower()
        town_clean = (city or "").lower()
        title_clean = (title or "").lower()
        st_upper = (state or "").strip().upper()
        full_st_text = f"{title_clean} {line_clean} {town_clean}"
        is_pilot = "pilot" in full_st_text or "flying j" in full_st_text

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
        raw_tokens = re.findall(r'[a-zA-Z]{4,}', full_st_text)
        tokens = list(dict.fromkeys(t for t in raw_tokens if t not in generic_words))
        st_nums = set(re.findall(r'\b\d{2,5}\b', full_st_text))
        s_net = (network or "").lower()

        def _dcfc_net_compat(d_net: str) -> bool:
            if not s_net or s_net == "other":
                return True
            if s_net == d_net or s_net in d_net or d_net in s_net:
                return True
            if "evgo" in s_net and ("pilot" in d_net or "flying j" in d_net or "evgo" in d_net):
                return True
            if "evgo" in d_net and (is_pilot or "evgo" in s_net):
                return True
            return False

        dcfc_records = scraped_db.get("dcfc", [])

        # Pass 1: GPS distance match (primary)
        best_dist_match = None
        best_dist_miles = float("inf")
        if lat is not None and lon is not None:
            for d in dcfc_records:
                if st_upper and d.get("state") and d.get("state") != st_upper:
                    continue
                d_net = (d.get("network") or "").lower()
                if not _dcfc_net_compat(d_net):
                    continue
                d_lat = d.get("lat")
                d_lon = d.get("lon")
                if d_lat is None or d_lon is None:
                    continue
                dist = haversine_miles(lat, lon, d_lat, d_lon)
                if dist <= 0.35:
                    if dist < best_dist_miles:
                        best_dist_miles = dist
                        best_dist_match = d
                elif dist <= 0.50:
                    d_full = f"{(d.get('name') or '').lower()} {(d.get('address') or '').lower()}"
                    d_nums = set(re.findall(r'\b\d{2,5}\b', d_full))
                    has_token = any(t in d_full for t in tokens)
                    has_num = bool(st_nums.intersection(d_nums))
                    if (has_token or has_num) and dist < best_dist_miles:
                        best_dist_miles = dist
                        best_dist_match = d

        best_match = best_dist_match

        # Pass 2: Hardened text fallback ONLY for DCFC records lacking lat/lon (or when station lacks lat/lon)
        if best_match is None:
            best_score = 0
            for d in dcfc_records:
                if st_upper and d.get("state") and d.get("state") != st_upper:
                    continue
                d_net = (d.get("network") or "").lower()
                if not _dcfc_net_compat(d_net):
                    continue
                d_lat = d.get("lat")
                d_lon = d.get("lon")
                if lat is not None and lon is not None and d_lat is not None and d_lon is not None:
                    # Hard rejection: records with coords > 1.0 mi (or already checked in Pass 1) cannot text-match
                    continue

                d_name = (d.get("name") or "").lower()
                d_addr = (d.get("address") or "").lower()
                d_full = f"{d_name} {d_addr}"

                token_hits = sum(1 for t in tokens if t in d_full)
                d_nums = set(re.findall(r'\b\d{2,5}\b', d_full))
                num_hit = bool(st_nums.intersection(d_nums))
                city_hit = bool(town_clean and len(town_clean) >= 4 and town_clean in d_full)

                qualifies = (num_hit and (token_hits >= 1 or city_hit)) or (token_hits >= 2)
                if not qualifies:
                    continue

                score = token_hits * 3 + (4 if num_hit else 0) + (2 if city_hit else 0)
                if score > best_score and score >= 6:
                    best_score = score
                    best_match = d

        if best_match:
            d_name_l = (best_match.get("name") or "").lower()
            d_net_l = (best_match.get("network") or "").lower()
            is_pilot_site = is_pilot or "pilot" in d_name_l or "pilot" in d_net_l or "flying j" in d_name_l
            gm_eligible = (network in ("EVgo", "IONNA") or "evgo" in d_net_l or "ionna" in d_net_l) and not is_pilot_site
            return best_match["price"], best_match["url"], gm_eligible

        # 5. Check OCM UsageCost field
        if usage_cost:
            m = re.search(r'\$?(\d+\.\d{2})', usage_cost)
            if m:
                val = float(m.group(1))
                if 0.10 <= val <= 1.50:
                    gm_eligible = (network in ("EVgo", "IONNA")) and not is_pilot
                    return val, None, gm_eligible

        return None, None, None

    async def pull_ocm_stations(self, states: List[str] = None) -> List[Dict[str, Any]]:
        existing = self.load_existing_stations()
        ocm_items = await self.ocm_client.discover_chargers_for_states(states=states)
        added_count = 0
        scraped_db = self.load_scraped_database()

        for item in ocm_items:
            addr = item.get("AddressInfo", {})
            lat = addr.get("Latitude")
            lon = addr.get("Longitude")
            if not lat or not lon:
                continue

            matched_id = None
            for ex_id, ex_st in existing.items():
                if haversine_miles(ex_st["latitude"], ex_st["longitude"], lat, lon) < 0.5:
                    matched_id = ex_id
                    break

            title = addr.get("Title", "Station")
            city = addr.get("Town", "")
            ocm_id = item.get("ID")
            op_title = item.get("OperatorInfo", {}).get("Title", "").lower()
            if is_station_blocked(f"ocm-{ocm_id}", title, city, op_title, ocm_id=ocm_id):
                continue

            if matched_id:
                continue

            op_id = item.get("OperatorID")
            op_title = item.get("OperatorInfo", {}).get("Title", "").lower()
            network = "Other"
            gm_perk = False
            ea_pass = False

            if op_id == 3831 or "ionna" in op_title:
                network = "IONNA"
                gm_perk = True
            elif op_id == 3827 or "mercedes" in op_title:
                network = "Mercedes-Benz"
            elif op_id == 3318 or "electrify america" in op_title:
                network = "Electrify America"
                ea_pass = True
            elif op_id == 3516 or "applegreen" in op_title:
                network = "Applegreen"
            elif op_id == 5 or "chargepoint" in op_title:
                network = "ChargePoint"
            elif op_id == 3733 or "francis" in op_title:
                network = "Francis Energy"
            elif op_id in [15, 3252] or "evgo" in op_title:
                network = "EVgo"
                is_pilot = "pilot" in title.lower() or "flying j" in title.lower()
                gm_perk = not is_pilot

            max_kw = 150.0
            for conn in item.get("Connections", []):
                p = conn.get("PowerKW")
                if p and p > max_kw:
                    max_kw = float(p)

            st_id = f"{network.lower().replace(' ', '-')}-{addr.get('ID', item.get('ID'))}"
            city = addr.get("Town", "")
            st_raw = (addr.get("StateOrProvince", "")).strip().upper()
            state_map = {"OH": "OH", "OHIO": "OH", "PA": "PA", "PENNSYLVANIA": "PA", "NJ": "NJ", "NEW JERSEY": "NJ", "WV": "WV", "WEST VIRGINIA": "WV", "MD": "MD", "MARYLAND": "MD"}
            state = state_map.get(st_raw, st_raw[:2] if len(st_raw) >= 2 else st_raw)
            title = addr.get("Title", "Station")
            line1 = addr.get("AddressLine1", "")
            uc = item.get("UsageCost")

            # Try ChargePoint live lookup if ChargePoint
            verified_price: Optional[float] = None
            source_url: Optional[str] = None

            if is_applegreen_station(st_id, network, title):
                verified_price = APPLEGREEN_FIXED_RATE
                gm_perk = False
            elif network == "ChargePoint":
                try:
                    cp_list = await self.chargepoint_adapter.fetch_prices_for_bounding_box(
                        lat - 0.05, lon - 0.05, lat + 0.05, lon + 0.05
                    )
                    for cp in cp_list:
                        if haversine_miles(cp.latitude, cp.longitude, lat, lon) < 0.5:
                            verified_price = cp.rate_on_peak
                            source_url = cp.plugshare_url
                            break
                except Exception:
                    pass

            if verified_price is None:
                verified_price, source_url, matched_gm = self.match_station_price(
                    st_id, network, state, city, title, line1, lat, lon, uc, scraped_db
                )
                if matched_gm is not None:
                    gm_perk = matched_gm

            # Fallback inspection URL
            if not source_url:
                source_url = addr.get("RelatedURL") or f"https://openchargemap.org/site/poi/details/{item.get('ID')}"

            is_verified = (verified_price is not None and float(verified_price) > 0.0)
            if not is_verified:
                continue
            rate_val = float(verified_price)

            if op_id == 23 or "tesla" in op_title:
                has_ccs1 = any(
                    isinstance(c, dict) and c.get("ConnectionTypeID") == 32
                    for c in (item.get("Connections") or [])
                )
                if has_ccs1:
                    network = "Tesla CCS1"
                    connectors = ["NACS", "MagicDock"]
                else:
                    network = "Tesla NACS"
                    connectors = ["NACS"]
            elif network in ("IONNA", "Mercedes-Benz"):
                connectors = ["CCS1", "NACS"]
            else:
                connectors = ["CCS1"]

            # Extract stall count
            num_stalls = item.get("NumberOfPoints")
            if not num_stalls:
                conns = item.get("Connections", [])
                total_q = sum(c.get("Quantity") or 0 for c in conns if isinstance(c, dict))
                num_stalls = total_q if total_q > 0 else 4

            new_station = {
                "id": st_id,
                "name": f"{network} - {title}",
                "network": network,
                "city": city,
                "state": state,
                "latitude": round(lat, 5),
                "longitude": round(lon, 5),
                "power_kw": max_kw,
                "stalls": num_stalls,
                "connectors": connectors,
                "rate_regular": {
                    "off_peak": rate_val,
                    "on_peak": rate_val
                },
                "gm_discount_eligible": gm_perk,
                "gm_discount_pct": 0.10 if gm_perk else 0.0,
                "ea_pass_eligible": ea_pass,
                "membership_rate": {
                    "off_peak": round(rate_val * 0.75, 2) if ea_pass else rate_val,
                    "on_peak": round(rate_val * 0.75, 2) if ea_pass else rate_val
                },
                "session_fee": 0.0,
                "plugshare_url": source_url,
                "price_verified": True,
                "ocm_id": item.get("ID")
            }
            existing[st_id] = new_station
            added_count += 1

        final_list = list(existing.values())
        _safe_write_json(PRICES_JSON, final_list)
        pub_data_dir = os.path.join(os.path.dirname(DATA_DIR), "public", "data")
        if os.path.exists(pub_data_dir):
            _safe_write_json(os.path.join(pub_data_dir, "prices.json"), final_list)
        try:
            self._save_to_sqlite(final_list)
            if os.path.exists(pub_data_dir) and os.path.exists(PRICES_DB):
                shutil.copy2(PRICES_DB, os.path.join(pub_data_dir, "prices.db"))
        except (sqlite3.OperationalError, OSError) as exc:
            logger.warning(f"Skipping SQLite update/mirror (read-only or unavailable): {exc}")

        logger.info(f"Added {added_count} new stations. Total database: {len(final_list)}")
        return final_list

    def _save_scraped_database(self, scraped_db: Dict[str, Any]) -> None:
        try:
            _safe_write_json(SCRAPED_PRICES_JSON, scraped_db)
            pub_scraped = os.path.join(os.path.dirname(DATA_DIR), "public", "data", "scraped_prices.json")
            if os.path.exists(os.path.dirname(pub_scraped)):
                _safe_write_json(pub_scraped, scraped_db)
        except Exception as se:
            logger.warning(f"Error saving updated scraped_prices.json: {se}")

    def _sync_prices_from_scraped_db(self, scraped_db: Dict[str, Any]) -> List[Dict[str, Any]]:
        existing = self.load_existing_stations()
        refreshed_count = 0
        updated_count = 0
        unchanged_count = 0

        for ex in existing.values():
            st_id = ex["id"]
            net = ex.get("network", "Other")
            st = ex.get("state", "")
            city = ex.get("city", "")
            name = ex.get("name", "")
            lat = ex.get("latitude")
            lon = ex.get("longitude")

            old_on = ex.get("rate_regular", {}).get("on_peak")
            old_off = ex.get("rate_regular", {}).get("off_peak")
            old_mem = ex.get("membership_rate", {}).get("on_peak") if isinstance(ex.get("membership_rate"), dict) else None
            old_verified = ex.get("price_verified", False)

            if is_applegreen_station(st_id, net, name):
                new_on = APPLEGREEN_FIXED_RATE
                new_off = APPLEGREEN_FIXED_RATE
                is_changed = (
                    not old_verified
                    or old_on is None
                    or abs((old_on or 0) - new_on) > 0.001
                    or abs((old_off or old_on or 0) - new_off) > 0.001
                    or (old_mem is not None and abs(old_mem - new_on) > 0.001)
                )
                if is_changed:
                    updated_count += 1
                else:
                    unchanged_count += 1
                ex["rate_regular"]["off_peak"] = new_off
                ex["rate_regular"]["on_peak"] = new_on
                if "membership_rate" not in ex or not isinstance(ex["membership_rate"], dict):
                    ex["membership_rate"] = {}
                ex["membership_rate"]["off_peak"] = new_off
                ex["membership_rate"]["on_peak"] = new_on
                ex["gm_discount_eligible"] = False
                ex["gm_discount_pct"] = 0.0
                ex["ea_pass_eligible"] = False
                ex["price_verified"] = True
                refreshed_count += 1
            elif st_id in MANUALLY_VERIFIED_OVERRIDES:
                ov = MANUALLY_VERIFIED_OVERRIDES[st_id]
                new_off = ov.get("price_off_peak", ov["price"])
                new_on = ov["price"]
                new_mem_on = ov.get("mem_price")
                new_mem_off = ov.get("mem_price_off_peak", new_mem_on)

                is_changed = (
                    not old_verified
                    or old_on is None
                    or abs((old_on or 0) - new_on) > 0.001
                    or abs((old_off or old_on or 0) - new_off) > 0.001
                    or (new_mem_on is not None and abs((old_mem or 0) - new_mem_on) > 0.001)
                )
                if is_changed:
                    updated_count += 1
                else:
                    unchanged_count += 1

                ex["rate_regular"]["off_peak"] = new_off
                ex["rate_regular"]["on_peak"] = new_on
                if new_mem_on is not None:
                    if "membership_rate" not in ex or not isinstance(ex["membership_rate"], dict):
                        ex["membership_rate"] = {}
                    ex["membership_rate"]["off_peak"] = new_mem_off
                    ex["membership_rate"]["on_peak"] = new_mem_on
                ex["price_verified"] = True
                if ov.get("url"):
                    ex["plugshare_url"] = ov["url"]
                refreshed_count += 1
            elif net in ("Tesla", "Tesla CCS1", "Tesla NACS"):
                t_match = None
                s_id_lower = (st_id or "").strip().lower()
                s_slug_lower = (ex.get("tesla_slug") or "").strip().lower()
                if not s_slug_lower:
                    m_slug = re.search(r"tesla\.com/findus/location/supercharger/([^/?#]+)", ex.get("plugshare_url") or "")
                    if m_slug:
                        s_slug_lower = m_slug.group(1).strip().lower()
                tesla_records = scraped_db.get("tesla", [])
                # Pass 1: exact ID / slug match
                for t in tesla_records:
                    t_slug = (t.get("slug") or "").strip().lower()
                    t_id = (t.get("id") or "").strip().lower()
                    id_match = bool(s_id_lower and ((t_id and s_id_lower == t_id) or (t_slug and s_id_lower == f"tesla-{t_slug}")))
                    slug_match = bool(s_slug_lower and ((t_slug and s_slug_lower == t_slug) or (t_id and s_slug_lower == t_id.replace("tesla-", ""))))
                    if id_match or slug_match:
                        t_match = t
                        break
                # Pass 2: tight nearest-neighbor fallback ONLY when station has no tesla_slug
                if t_match is None and not s_slug_lower and lat is not None and lon is not None:
                    best_dist = 0.25
                    for t in tesla_records:
                        t_lat = t.get("lat")
                        t_lon = t.get("lon")
                        if t_lat is None or t_lon is None:
                            continue
                        dist = haversine_miles(lat, lon, t_lat, t_lon)
                        if dist < best_dist:
                            best_dist = dist
                            t_match = t
                if t_match and t_match.get("rate_on") is not None and t_match.get("rate_on") > 0:
                    new_on = t_match["rate_on"]
                    new_off = t_match.get("rate_off", new_on)
                    new_mem_on = t_match.get("mem_on", new_on)
                    new_mem_off = t_match.get("mem_off", new_off)

                    is_changed = (
                        not old_verified
                        or old_on is None
                        or abs((old_on or 0) - new_on) > 0.001
                        or abs((old_off or old_on or 0) - new_off) > 0.001
                        or (new_mem_on is not None and abs((old_mem or 0) - new_mem_on) > 0.001)
                    )
                    if is_changed:
                        updated_count += 1
                    else:
                        unchanged_count += 1

                    ex["rate_regular"]["on_peak"] = new_on
                    ex["rate_regular"]["off_peak"] = new_off
                    if "membership_rate" not in ex or not isinstance(ex["membership_rate"], dict):
                        ex["membership_rate"] = {}
                    ex["membership_rate"]["on_peak"] = new_mem_on
                    ex["membership_rate"]["off_peak"] = new_mem_off
                    ex["tou_rates"] = t_match.get("tou_rates") or []
                    ex["price_verified"] = True
                    if t_match.get("url"):
                        ex["plugshare_url"] = t_match["url"]
                    refreshed_count += 1
                else:
                    ex["price_verified"] = False
            else:
                price, url, matched_gm = self.match_station_price(
                    st_id, net, st, city, name, "", lat, lon, None, scraped_db
                )
                if price is not None:
                    new_on = price
                    new_off = price
                    is_changed = (
                        not old_verified
                        or old_on is None
                        or abs((old_on or 0) - new_on) > 0.001
                        or abs((old_off or old_on or 0) - new_off) > 0.001
                    )
                    if is_changed:
                        updated_count += 1
                    else:
                        unchanged_count += 1

                    ex["rate_regular"]["off_peak"] = price
                    ex["rate_regular"]["on_peak"] = price
                    ex["price_verified"] = True
                    if url:
                        ex["plugshare_url"] = url
                    if ex.get("ea_pass_eligible"):
                        ex["membership_rate"]["off_peak"] = round(price * 0.75, 2)
                        ex["membership_rate"]["on_peak"] = round(price * 0.75, 2)
                    elif matched_gm is not None:
                        ex["gm_discount_eligible"] = matched_gm
                    refreshed_count += 1

        final_list = list(existing.values())
        _safe_write_json(PRICES_JSON, final_list)
        pub_data_dir = os.path.join(os.path.dirname(DATA_DIR), "public", "data")
        if os.path.exists(pub_data_dir):
            _safe_write_json(os.path.join(pub_data_dir, "prices.json"), final_list)
        try:
            self._save_to_sqlite(final_list)
            if os.path.exists(pub_data_dir) and os.path.exists(PRICES_DB):
                shutil.copy2(PRICES_DB, os.path.join(pub_data_dir, "prices.db"))
        except (sqlite3.OperationalError, OSError) as e:
            logger.warning(f"Skipping SQLite update/mirror (read-only or unavailable): {e}")
        logger.info(
            f"Price refresh complete: {updated_count} station prices updated/changed, {unchanged_count} unchanged ({refreshed_count} total verified)."
        )
        return final_list

    def _resolve_selected_adapters(self, networks: Optional[List[str]]) -> Dict[str, Any]:
        if networks is None:
            return {
                "run_dcfc": True,
                "run_ionna": True,
                "run_mercedes": True,
                "run_tesla": True,
                "tesla_networks": None,
            }
        selected = {str(n).strip() for n in networks if n and str(n).strip()}
        non_dcfc = {"IONNA", "Mercedes-Benz", "Tesla", "Tesla CCS1", "Tesla NACS", "Applegreen"}
        tesla_nets = [n for n in selected if n in ("Tesla", "Tesla CCS1", "Tesla NACS")]
        return {
            "run_dcfc": bool(selected - non_dcfc),
            "run_ionna": "IONNA" in selected,
            "run_mercedes": "Mercedes-Benz" in selected,
            "run_tesla": bool(tesla_nets),
            "tesla_networks": tesla_nets if tesla_nets else [],
        }

    async def _scrape_non_tesla_selected(self, plan: Dict[str, Any], scraped_db: Dict[str, Any]) -> None:
        if plan["run_dcfc"]:
            try:
                logger.info("Live scraping DCFC Tracker for latest prices across OH, PA, MD, NJ, WV, DE...")
                dcfc_records = await self.dcfc_adapter.fetch_prices_for_states(["pa", "oh", "md", "nj", "wv", "de"])
                if dcfc_records:
                    dcfc_records = await self.dcfc_adapter.enrich_coords(
                        dcfc_records,
                        existing_records=scraped_db.get("dcfc", []),
                    )
                    scraped_db["dcfc"] = dcfc_records
            except Exception as e:
                logger.warning(f"Error live scraping DCFC Tracker: {e}")

        if plan["run_ionna"]:
            try:
                ionna_tariffs = await self.ionna_adapter.fetch_prices_for_bounding_box(38.0, -83.5, 41.5, -73.5)
                ionna_records = [
                    {
                        "name": it.name,
                        "price": it.rate_on_peak,
                        "lat": it.latitude,
                        "lon": it.longitude,
                        "url": it.plugshare_url,
                    }
                    for it in ionna_tariffs
                ]
                if ionna_records:
                    scraped_db["ionna"] = ionna_records
            except Exception as e:
                logger.warning(f"Error live scraping IONNA: {e}")

        if plan["run_mercedes"]:
            try:
                mb_tariffs = await self.mercedes_adapter.fetch_prices_for_bounding_box(38.0, -83.5, 41.5, -73.5)
                mb_records = [
                    {
                        "name": mb.name,
                        "price": mb.rate_on_peak,
                        "lat": mb.latitude,
                        "lon": mb.longitude,
                        "url": mb.plugshare_url,
                    }
                    for mb in mb_tariffs
                ]
                if mb_records:
                    scraped_db["mercedes"] = mb_records
            except Exception as e:
                logger.warning(f"Error live scraping Mercedes: {e}")

    async def scrape_tesla_slugs(self, slugs: List[str]) -> Dict[str, Any]:
        """Targeted live verification for newly discovered Tesla Supercharger slugs."""
        clean_slugs = [str(s).strip() for s in (slugs or []) if str(s).strip()]
        if not clean_slugs:
            return {"scraped_count": 0, "rate_limited": False, "records": [], "remaining_slugs": [], "error": None}

        scraped_db = self.load_scraped_database()
        existing_tesla = scraped_db.get("tesla", [])
        existing_by_slug = {
            str(r.get("slug") or "").strip().lower(): r
            for r in existing_tesla
            if r.get("slug")
        }
        targets = await asyncio.to_thread(
            self.tesla_adapter.discover_corridor_site_targets,
            existing_tesla,
            clean_slugs,
            None,
        )
        found_lower = {str(t.get("slug") or "").lower() for t in targets}
        for sl in clean_slugs:
            sl_lower = sl.lower()
            if sl_lower not in found_lower:
                cached = existing_by_slug.get(sl_lower)
                if cached:
                    targets.append({
                        "slug": cached.get("slug") or sl,
                        "city": cached.get("city", ""),
                        "state": cached.get("state", ""),
                        "name": cached.get("name", f"Tesla Supercharger - {sl}"),
                        "lat": cached.get("lat"),
                        "lon": cached.get("lon"),
                        "kw": cached.get("power_kw", 250),
                        "stalls": cached.get("stalls", 8),
                        "network": cached.get("network", "Tesla NACS"),
                    })
                else:
                    targets.append({
                        "slug": sl,
                        "city": "",
                        "state": "",
                        "name": f"Tesla Supercharger - {sl}",
                        "lat": None,
                        "lon": None,
                        "kw": 250,
                        "stalls": 8,
                        "network": "Tesla NACS",
                    })

        all_records: List[Dict[str, Any]] = []
        total_scraped = 0
        rate_limited = False
        error_msg: Optional[str] = None
        remaining_slugs: List[str] = []

        for start in range(0, len(targets), TESLA_WAVE_SIZE):
            chunk = targets[start : start + TESLA_WAVE_SIZE]
            # Respect shared budget between consecutive targeted waves
            if start > 0:
                budget_wait = TESLA_REQUEST_BUDGET.seconds_until_available(min_needed=min(len(chunk) + 1, TESLA_WAVE_SIZE))
                if budget_wait > 0:
                    remaining_slugs = [t["slug"] for t in targets[start:]]
                    rate_limited = True
                    break
            wave_res = await self.tesla_adapter.scrape_tesla_wave(chunk, existing_records=existing_tesla)
            wave_records = wave_res.get("records") or []
            wave_scraped = int(wave_res.get("scraped_count") or 0)
            total_scraped += wave_scraped
            error_msg = wave_res.get("error") or error_msg
            if wave_records and wave_scraped > 0:
                all_records.extend(wave_records)
                await self._commit_tesla_records(wave_records)
            if wave_res.get("rate_limited"):
                rate_limited = True
                remaining_slugs = [t["slug"] for t in targets[start + TESLA_WAVE_SIZE :]]
                break

        return {
            "scraped_count": total_scraped,
            "rate_limited": rate_limited,
            "records": all_records,
            "remaining_slugs": remaining_slugs,
            "error": error_msg,
        }

    async def refresh_prices_wave1(
        self,
        networks: Optional[List[str]] = None,
        active_route_key: Optional[str] = None,
        origin_coords: Tuple[float, float] = (39.9612, -83.0007),
        force: bool = False,
        include_tesla: bool = False,
    ) -> Dict[str, Any]:
        """
        Runs selected non-Tesla scrapers (skipping Tesla by default so routine price
        refreshes are fast and never launch Chrome). When include_tesla=True, also runs
        Tesla Wave 1 and returns remaining waves for background execution.
        """
        plan = self._resolve_selected_adapters(networks)
        if not include_tesla:
            plan["run_tesla"] = False
            plan["tesla_networks"] = []
        scraped_db = self.load_scraped_database()
        await self._scrape_non_tesla_selected(plan, scraped_db)

        wave1_scraped = 0
        total_queued = 0
        total_waves = 0
        remaining_waves: List[List[Dict[str, Any]]] = []
        rate_limited = False
        error_msg: Optional[str] = None

        if plan["run_tesla"]:
            existing_tesla = scraped_db.get("tesla", [])
            site_targets = await asyncio.to_thread(
                self.tesla_adapter.discover_corridor_site_targets,
                existing_tesla,
                None,
                plan["tesla_networks"],
            )
            waves = build_priority_tesla_queue(
                site_targets=site_targets,
                existing_records=existing_tesla,
                allowed_networks=plan["tesla_networks"],
                active_route_key=active_route_key,
                origin_coords=origin_coords,
                force=force,
                wave_size=TESLA_WAVE_SIZE,
            )
            total_queued = sum(len(w) for w in waves)
            if waves:
                flat_targets = [st for w in waves for st in w]
                # Respect shared 5-minute rolling Akamai budget (e.g. after Pull Stations)
                budget_rem = TESLA_REQUEST_BUDGET.remaining(TESLA_WAVE_SIZE)
                if budget_rem < 5:
                    wait_s = TESLA_REQUEST_BUDGET.seconds_until_available(min_needed=5, limit=TESLA_WAVE_SIZE)
                    if wait_s > 0:
                        logger.info(f"Waiting {wait_s:.1f}s for rolling Tesla Akamai budget before Wave 1...")
                        await asyncio.sleep(wait_s)
                    budget_rem = TESLA_REQUEST_BUDGET.remaining(TESLA_WAVE_SIZE)
                wave1_cap = max(1, min(TESLA_WAVE_SIZE, max(1, budget_rem - 1)))
                wave1 = flat_targets[:wave1_cap]
                leftover = flat_targets[wave1_cap:]
                remaining_waves = [
                    leftover[i : i + TESLA_WAVE_SIZE]
                    for i in range(0, len(leftover), TESLA_WAVE_SIZE)
                ]
                total_waves = 1 + len(remaining_waves)

                logger.info(
                    f"Scraping Tesla Wave 1/{total_waves} ({len(wave1)}/{total_queued} stations, budget_rem={budget_rem})..."
                )
                wave_res = await self.tesla_adapter.scrape_tesla_wave(wave1, existing_records=existing_tesla)
                wave_records = wave_res.get("records") or []
                wave1_scraped = int(wave_res.get("scraped_count") or 0)
                rate_limited = bool(wave_res.get("rate_limited"))
                error_msg = wave_res.get("error")
                if wave_records and wave1_scraped > 0:
                    async with _DB_COMMIT_LOCK:
                        latest_db = self.load_scraped_database()
                        latest_db["dcfc"] = scraped_db.get("dcfc", latest_db.get("dcfc", []))
                        latest_db["ionna"] = scraped_db.get("ionna", latest_db.get("ionna", []))
                        latest_db["mercedes"] = scraped_db.get("mercedes", latest_db.get("mercedes", []))
                        latest_db["tesla"] = _merge_tesla_records(latest_db.get("tesla", []), wave_records)
                        self._save_scraped_database(latest_db)
                        final_list = self._sync_prices_from_scraped_db(latest_db)
                    return {
                        "stations": final_list,
                        "remaining_waves": remaining_waves,
                        "wave1_scraped": wave1_scraped,
                        "total_queued": total_queued,
                        "total_waves": total_waves,
                        "rate_limited": rate_limited,
                        "error": error_msg,
                    }

        async with _DB_COMMIT_LOCK:
            latest_db = self.load_scraped_database()
            if plan["run_dcfc"] and scraped_db.get("dcfc"):
                latest_db["dcfc"] = scraped_db["dcfc"]
            if plan["run_ionna"] and scraped_db.get("ionna"):
                latest_db["ionna"] = scraped_db["ionna"]
            if plan["run_mercedes"] and scraped_db.get("mercedes"):
                latest_db["mercedes"] = scraped_db["mercedes"]
            self._save_scraped_database(latest_db)
            final_list = self._sync_prices_from_scraped_db(latest_db)
        return {
            "stations": final_list,
            "remaining_waves": remaining_waves,
            "wave1_scraped": wave1_scraped,
            "total_queued": total_queued,
            "total_waves": total_waves,
            "rate_limited": rate_limited,
            "error": error_msg,
        }

    async def refresh_prices(
        self,
        networks: Optional[List[str]] = None,
        active_route_key: Optional[str] = None,
        origin_coords: Tuple[float, float] = (39.9612, -83.0007),
        force: bool = False,
    ) -> List[Dict[str, Any]]:
        """Full paced refresh sweep across selected networks (CLI / batch mode)."""
        plan = self._resolve_selected_adapters(networks)
        scraped_db = self.load_scraped_database()
        await self._scrape_non_tesla_selected(plan, scraped_db)

        if plan["run_tesla"]:
            try:
                logger.info("Scraping live Tesla Supercharger tariffs via CDP (priority wave sweep)...")
                existing_tesla = scraped_db.get("tesla", [])
                site_targets = await asyncio.to_thread(
                    self.tesla_adapter.discover_corridor_site_targets,
                    existing_tesla,
                    None,
                    plan["tesla_networks"],
                )
                waves = build_priority_tesla_queue(
                    site_targets=site_targets,
                    existing_records=existing_tesla,
                    allowed_networks=plan["tesla_networks"],
                    active_route_key=active_route_key,
                    origin_coords=origin_coords,
                    force=force,
                    wave_size=TESLA_WAVE_SIZE,
                )
                for idx, wave in enumerate(waves, start=1):
                    if idx > 1:
                        logger.info(f"Waiting 70s Akamai cooldown before Tesla wave {idx}/{len(waves)}...")
                        await asyncio.sleep(70.0)
                    wave_res = await self.tesla_adapter.scrape_tesla_wave(wave, existing_records=existing_tesla)
                    wave_records = wave_res.get("records") or []
                    wave_scraped = int(wave_res.get("scraped_count") or 0)
                    if wave_records and wave_scraped > 0:
                        existing_tesla = _merge_tesla_records(existing_tesla, wave_records)
                        scraped_db["tesla"] = existing_tesla
                        self._save_scraped_database(scraped_db)
                    if wave_res.get("rate_limited"):
                        logger.warning("Stopping Tesla sweep early due to Akamai rate limit.")
                        break
            except Exception as e:
                logger.warning(f"Error live scraping Tesla Superchargers: {e}")

        self._save_scraped_database(scraped_db)
        return self._sync_prices_from_scraped_db(scraped_db)

    async def scrape_tesla_priority_wave1(
        self,
        networks: Optional[List[str]] = None,
        active_route_key: Optional[str] = None,
        origin_coords: Tuple[float, float] = (39.9612, -83.0007),
        force: bool = False,
    ) -> Dict[str, Any]:
        """
        Runs only the Tesla priority/wave scraper (Wave 1 foreground, returning
        remaining waves for background continuation) without touching non-Tesla CPOs.
        """
        if networks is None:
            tesla_nets = ["Tesla CCS1", "Tesla NACS"]
        else:
            selected = {str(n).strip() for n in networks if n and str(n).strip()}
            tesla_nets = []
            if "Tesla" in selected:
                tesla_nets = ["Tesla CCS1", "Tesla NACS"]
            else:
                if "Tesla CCS1" in selected:
                    tesla_nets.append("Tesla CCS1")
                if "Tesla NACS" in selected:
                    tesla_nets.append("Tesla NACS")

        scraped_db = self.load_scraped_database()
        if not tesla_nets:
            return {
                "stations": list(self.load_existing_stations().values()),
                "remaining_waves": [],
                "wave1_scraped": 0,
                "total_queued": 0,
                "total_waves": 0,
                "rate_limited": False,
                "error": "no_tesla_network_selected",
            }

        existing_tesla = scraped_db.get("tesla", [])
        site_targets = await asyncio.to_thread(
            self.tesla_adapter.discover_corridor_site_targets,
            existing_tesla,
            None,
            tesla_nets,
        )
        waves = build_priority_tesla_queue(
            site_targets=site_targets,
            existing_records=existing_tesla,
            allowed_networks=tesla_nets,
            active_route_key=active_route_key,
            origin_coords=origin_coords,
            force=force,
            wave_size=TESLA_WAVE_SIZE,
        )
        total_queued = sum(len(w) for w in waves)
        if not waves:
            return {
                "stations": list(self.load_existing_stations().values()),
                "remaining_waves": [],
                "wave1_scraped": 0,
                "total_queued": 0,
                "total_waves": 0,
                "rate_limited": False,
                "error": None,
            }

        flat_targets = [st for w in waves for st in w]
        budget_rem = TESLA_REQUEST_BUDGET.remaining(TESLA_WAVE_SIZE)
        if budget_rem < 5:
            wait_s = TESLA_REQUEST_BUDGET.seconds_until_available(min_needed=5, limit=TESLA_WAVE_SIZE)
            if wait_s > 0:
                logger.info(f"Waiting {wait_s:.1f}s for rolling Tesla Akamai budget before Wave 1...")
                await asyncio.sleep(wait_s)
            budget_rem = TESLA_REQUEST_BUDGET.remaining(TESLA_WAVE_SIZE)
        wave1_cap = max(1, min(TESLA_WAVE_SIZE, max(1, budget_rem - 1)))
        wave1 = flat_targets[:wave1_cap]
        leftover = flat_targets[wave1_cap:]
        remaining_waves = [
            leftover[i : i + TESLA_WAVE_SIZE]
            for i in range(0, len(leftover), TESLA_WAVE_SIZE)
        ]
        total_waves = 1 + len(remaining_waves)

        logger.info(
            f"Scraping Tesla priority Wave 1/{total_waves} ({len(wave1)}/{total_queued} stations, budget_rem={budget_rem})..."
        )
        wave_res = await self.tesla_adapter.scrape_tesla_wave(wave1, existing_records=existing_tesla)
        wave_records = wave_res.get("records") or []
        wave1_scraped = int(wave_res.get("scraped_count") or 0)
        rate_limited = bool(wave_res.get("rate_limited"))
        error_msg = wave_res.get("error")

        if wave_records and wave1_scraped > 0:
            final_list = await self._commit_tesla_records(wave_records)
        else:
            final_list = list(self.load_existing_stations().values())

        return {
            "stations": final_list,
            "remaining_waves": remaining_waves,
            "wave1_scraped": wave1_scraped,
            "total_queued": total_queued,
            "total_waves": total_waves,
            "rate_limited": rate_limited,
            "error": error_msg,
        }

    def get_tesla_manual_queue(
        self,
        networks: Optional[List[str]] = None,
        active_route_key: Optional[str] = None,
        origin_coords: Tuple[float, float] = (39.9612, -83.0007),
    ) -> Dict[str, Any]:
        """
        Pure local read (no Chrome, no network calls) returning the priority-ordered
        Tesla station queue with tiered staleness and empirical state TOU templates.
        """
        scraped_db = self.load_scraped_database()
        tesla_records = scraped_db.get("tesla", []) or []

        site_targets: List[Dict[str, Any]] = []
        seen_slugs = set()
        records_by_slug: Dict[str, Dict[str, Any]] = {}

        for rec in tesla_records:
            slug = str(rec.get("slug") or "").strip()
            if not slug:
                continue
            slug_l = slug.lower()
            if slug_l in seen_slugs:
                continue
            seen_slugs.add(slug_l)
            records_by_slug[slug_l] = rec
            site_targets.append({
                "slug": slug,
                "id": rec.get("id") or f"tesla-{slug}",
                "name": rec.get("name") or f"Tesla Supercharger - {slug}",
                "city": rec.get("city") or "",
                "state": rec.get("state") or "",
                "lat": rec.get("lat"),
                "lon": rec.get("lon"),
                "kw": rec.get("power_kw") or 250,
                "stalls": rec.get("stalls") or 8,
                "network": rec.get("network") or "Tesla CCS1",
                "url": rec.get("url") or f"https://www.tesla.com/findus/location/supercharger/{slug}",
            })

        # Also include any unverified Tesla stations present in prices.json not yet in scraped_prices.json
        existing_stations = self.load_existing_stations()
        for ex in existing_stations.values():
            net = ex.get("network") or ""
            if net not in ("Tesla", "Tesla CCS1", "Tesla NACS"):
                continue
            slug = str(ex.get("tesla_slug") or "").strip()
            if not slug:
                m_slug = re.search(r"tesla\.com/findus/location/supercharger/([^/?#]+)", ex.get("plugshare_url") or "")
                if m_slug:
                    slug = m_slug.group(1).strip()
            if not slug:
                ex_id = str(ex.get("id") or "")
                if ex_id.startswith("tesla-"):
                    slug = ex_id[len("tesla-"):].strip()
            if not slug:
                continue
            slug_l = slug.lower()
            if slug_l in seen_slugs:
                continue
            seen_slugs.add(slug_l)
            norm_net = "Tesla CCS1" if net == "Tesla" else net
            site_targets.append({
                "slug": slug,
                "id": ex.get("id") or f"tesla-{slug}",
                "name": ex.get("name") or f"Tesla Supercharger - {slug}",
                "city": ex.get("city") or "",
                "state": ex.get("state") or "",
                "lat": ex.get("latitude"),
                "lon": ex.get("longitude"),
                "kw": ex.get("power_kw") or 250,
                "stalls": ex.get("stalls") or 8,
                "network": norm_net,
                "url": ex.get("plugshare_url") or f"https://www.tesla.com/findus/location/supercharger/{slug}",
            })

        allowed_nets = networks
        if allowed_nets is not None:
            cleaned = [str(n).strip() for n in allowed_nets if str(n).strip()]
            allowed_nets = cleaned

        prioritized = prioritize_tesla_stations(
            site_targets=site_targets,
            existing_records=tesla_records,
            allowed_networks=allowed_nets,
            active_route_key=active_route_key,
            origin_coords=origin_coords,
            freshness_ttl_hours=None,
            force=True,
        )

        tier_counts: Dict[str, int] = {}
        stale_or_unverified_count = 0
        queue: List[Dict[str, Any]] = []

        for entry in prioritized:
            st = entry["station"]
            tier = int(entry["tier"])
            tier_key = str(tier)
            tier_counts[tier_key] = tier_counts.get(tier_key, 0) + 1
            if entry["is_stale"] or tier == 0:
                stale_or_unverified_count += 1

            slug = st["slug"]
            rec = records_by_slug.get(slug.lower()) or {}
            queue.append({
                "slug": slug,
                "id": rec.get("id") or st.get("id") or f"tesla-{slug}",
                "name": rec.get("name") or st.get("name") or f"Tesla Supercharger - {slug}",
                "city": rec.get("city") or st.get("city") or "",
                "state": rec.get("state") or st.get("state") or "",
                "network": rec.get("network") or st.get("network") or "Tesla CCS1",
                "url": rec.get("url") or st.get("url") or f"https://www.tesla.com/findus/location/supercharger/{slug}",
                "tier": tier,
                "tier_label": entry["tier_label"],
                "is_stale": bool(entry["is_stale"]),
                "refresh_days": int(entry["refresh_days"]),
                "last_scraped": entry["last_scraped"],
                "rate_on": rec.get("rate_on"),
                "rate_off": rec.get("rate_off"),
                "mem_on": rec.get("mem_on"),
                "mem_off": rec.get("mem_off"),
                "tou_rates": rec.get("tou_rates") or [],
            })

        return {
            "total": len(queue),
            "stale_or_unverified_count": stale_or_unverified_count,
            "tier_counts": tier_counts,
            "tou_templates": {
                "by_state": TOU_TEMPLATES_BY_STATE,
                "presets": TOU_NAMED_PRESETS,
            },
            "queue": queue,
        }

    def save_manual_tesla_price(
        self,
        slug: str,
        is_tou: bool = False,
        rate_on: Optional[float] = None,
        rate_off: Optional[float] = None,
        mem_on: Optional[float] = None,
        mem_off: Optional[float] = None,
        tou_rates: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """
        Validates and saves manual pricing for a single Tesla Supercharger station.
        Preserves non-pricing metadata, stamps last_scraped, and persists atomically
        to data/scraped_prices.json, public/data/scraped_prices.json, prices.json, and SQLite.
        """
        clean_slug = str(slug or "").strip()
        if not clean_slug:
            raise ValueError("Station slug is required.")

        def _validate_rate(val: Any, label: str) -> float:
            if val is None:
                raise ValueError(f"{label} is required.")
            try:
                num = float(val)
            except (TypeError, ValueError):
                raise ValueError(f"{label} must be a valid number.")
            if not math.isfinite(num) or num <= 0.0 or num >= 5.0:
                raise ValueError(f"{label} must be between $0.00 and $5.00/kWh.")
            return round(num, 4)

        normalized_tou: List[Dict[str, Any]] = []
        if is_tou:
            raw_rows = tou_rates or []
            if not raw_rows:
                raise ValueError("TOU mode requires at least one rate window.")
            for idx, row in enumerate(raw_rows, start=1):
                start = str(row.get("start") or "").strip()
                end = str(row.get("end") or "").strip()
                if not start or not end:
                    raise ValueError(f"TOU row {idx} must include start and end times.")
                on_val = _validate_rate(row.get("on"), f"TOU row {idx} non-member rate")
                off_raw = row.get("off")
                off_val = _validate_rate(off_raw, f"TOU row {idx} non-member off-peak rate") if off_raw is not None else on_val
                mem_on_val = _validate_rate(row.get("mem_on"), f"TOU row {idx} member rate")
                mem_off_raw = row.get("mem_off")
                mem_off_val = _validate_rate(mem_off_raw, f"TOU row {idx} member off-peak rate") if mem_off_raw is not None else mem_on_val
                normalized_tou.append({
                    "start": start,
                    "end": end,
                    "on": on_val,
                    "off": off_val,
                    "mem_on": mem_on_val,
                    "mem_off": mem_off_val,
                    "label": str(row.get("label") or "").strip(),
                })
            final_rate_on = max(r["on"] for r in normalized_tou)
            final_rate_off = min(r["off"] for r in normalized_tou)
            final_mem_on = max(r["mem_on"] for r in normalized_tou)
            final_mem_off = min(r["mem_off"] for r in normalized_tou)
        else:
            final_rate_on = _validate_rate(rate_on, "Non-member rate")
            final_rate_off = _validate_rate(rate_off, "Non-member off-peak rate") if rate_off is not None else final_rate_on
            final_mem_on = _validate_rate(mem_on, "Member rate")
            final_mem_off = _validate_rate(mem_off, "Member off-peak rate") if mem_off is not None else final_mem_on
            normalized_tou = []

        now_iso = datetime.now(timezone.utc).isoformat()
        latest_db = self.load_scraped_database()
        tesla_list = list(latest_db.get("tesla") or [])
        slug_lower = clean_slug.lower()
        updated_record: Optional[Dict[str, Any]] = None

        for idx, rec in enumerate(tesla_list):
            if str(rec.get("slug") or "").strip().lower() == slug_lower:
                updated_record = dict(rec)
                updated_record["rate_on"] = final_rate_on
                updated_record["rate_off"] = final_rate_off
                updated_record["mem_on"] = final_mem_on
                updated_record["mem_off"] = final_mem_off
                updated_record["tou_rates"] = normalized_tou
                updated_record["last_scraped"] = now_iso
                tesla_list[idx] = updated_record
                break

        if updated_record is None:
            updated_record = {
                "id": f"tesla-{clean_slug}",
                "network": "Tesla CCS1",
                "name": f"Tesla Supercharger - {clean_slug}",
                "slug": clean_slug,
                "city": "",
                "state": "",
                "lat": None,
                "lon": None,
                "power_kw": 250,
                "stalls": 8,
                "rate_on": final_rate_on,
                "rate_off": final_rate_off,
                "mem_on": final_mem_on,
                "mem_off": final_mem_off,
                "tou_rates": normalized_tou,
                "url": f"https://www.tesla.com/findus/location/supercharger/{clean_slug}",
                "last_scraped": now_iso,
            }
            tesla_list.append(updated_record)

        latest_db["tesla"] = tesla_list
        self._save_scraped_database(latest_db)
        self._sync_prices_from_scraped_db(latest_db)
        return updated_record

    def update_single_station_price(self, station_id: str, new_price: float) -> Optional[Dict[str, Any]]:
        # Update scraped_prices.json if present (e.g. for dcfc stations)
        dcfc_result = None
        scraped_read_path = _resolve_json_path(SCRAPED_PRICES_JSON)
        if os.path.exists(scraped_read_path):
            try:
                with open(scraped_read_path, "r", encoding="utf-8") as f:
                    scraped_data = json.load(f)
                dcfc_id_str = station_id.replace("dcfc-", "")
                for d in scraped_data.get("dcfc", []):
                    if str(d.get("dcfc_id")) == dcfc_id_str or str(d.get("id")) == station_id:
                        d["price"] = new_price
                        d["verified"] = True
                        d["manually_verified"] = True
                        d["verified_date"] = date.today().isoformat()
                        dcfc_result = d
                        break
                if dcfc_result:
                    _safe_write_json(SCRAPED_PRICES_JSON, scraped_data)
                    public_scraped = os.path.join(os.path.dirname(os.path.dirname(SCRAPED_PRICES_JSON)), "public", "data", "scraped_prices.json")
                    if os.path.exists(os.path.dirname(public_scraped)):
                        _safe_write_json(public_scraped, scraped_data)
            except Exception as e:
                logger.warning(f"Could not update {SCRAPED_PRICES_JSON}: {e}")

        existing = self.load_existing_stations()
        if station_id in existing:
            st = existing[station_id]
            st["rate_regular"]["off_peak"] = new_price
            st["rate_regular"]["on_peak"] = new_price
            st["price_verified"] = True
            if st.get("ea_pass_eligible"):
                st["membership_rate"]["off_peak"] = round(new_price * 0.75, 2)
                st["membership_rate"]["on_peak"] = round(new_price * 0.75, 2)
            elif st.get("gm_discount_eligible"):
                st["membership_rate"]["off_peak"] = round(new_price * 0.90, 2)
                st["membership_rate"]["on_peak"] = round(new_price * 0.90, 2)

            final_list = list(existing.values())
            _safe_write_json(PRICES_JSON, final_list)
            pub_data_dir = os.path.join(os.path.dirname(DATA_DIR), "public", "data")
            if os.path.exists(pub_data_dir):
                _safe_write_json(os.path.join(pub_data_dir, "prices.json"), final_list)
            try:
                self._save_to_sqlite(final_list)
                if os.path.exists(pub_data_dir) and os.path.exists(PRICES_DB):
                    shutil.copy2(PRICES_DB, os.path.join(pub_data_dir, "prices.db"))
            except (sqlite3.OperationalError, OSError) as e:
                logger.warning(f"Skipping SQLite update/mirror (read-only or unavailable): {e}")
            return st
        return dcfc_result

    def save_active_stations_cache(
        self,
        incoming_stations: List[Dict[str, Any]],
        active_cache_path: Optional[str] = None,
        public_data_dir: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Safely merges browser-discovered stations into active_stations_cache.json with:
          1. Field whitelist (strips transient UI/routing/map keys).
          2. Safety floor (rejects < 50 stations or < 80% of existing count).
          3. Merge-by-ID preserving existing fields not supplied by incoming payload.
          4. Mirror parity to public/data/active_stations_cache.json.
          5. Upsert of brand-new >=100 kW station IDs into prices.json + prices.db (and mirrors).
        """
        if not isinstance(incoming_stations, list) or len(incoming_stations) == 0:
            raise ValueError("Incoming stations payload must be a non-empty list.")

        cache_path = active_cache_path or ACTIVE_STATIONS_CACHE_JSON
        pub_dir = (
            public_data_dir
            if public_data_dir is not None
            else os.path.join(os.path.dirname(DATA_DIR), "public", "data")
        )

        existing_list: List[Dict[str, Any]] = []
        resolved_cache = _resolve_json_path(cache_path)
        if os.path.exists(resolved_cache):
            with open(resolved_cache, "r", encoding="utf-8") as f:
                loaded = json.load(f)
                if isinstance(loaded, list):
                    existing_list = loaded

        min_floor = 50
        if existing_list:
            min_floor = max(min_floor, math.ceil(len(existing_list) * 0.80))

        if len(incoming_stations) < min_floor:
            raise ValueError(
                f"Rejected active stations cache payload: {len(incoming_stations)} stations is below safety floor ({min_floor})."
            )

        sanitized: List[Dict[str, Any]] = []
        for raw in incoming_stations:
            if not isinstance(raw, dict):
                continue
            sid = str(raw.get("id") or "").strip()
            lat = raw.get("lat")
            lon = raw.get("lon")
            if not sid:
                continue
            try:
                lat_f = float(lat)
                lon_f = float(lon)
                if not (math.isfinite(lat_f) and math.isfinite(lon_f)):
                    continue
            except (TypeError, ValueError):
                continue

            clean = {k: v for k, v in raw.items() if k in ACTIVE_CACHE_ALLOWED_KEYS}
            clean["id"] = sid
            clean["lat"] = lat_f
            clean["lon"] = lon_f
            sanitized.append(clean)

        if len(sanitized) < min_floor:
            raise ValueError(
                f"Rejected active stations cache payload: only {len(sanitized)} valid stations after sanitization (safety floor: {min_floor})."
            )

        merged: List[Dict[str, Any]] = []
        index_by_id: Dict[str, int] = {}
        for ex in existing_list:
            if not isinstance(ex, dict):
                continue
            copy_ex = dict(ex)
            ex_id = str(copy_ex.get("id") or "").strip()
            if ex_id:
                index_by_id[ex_id] = len(merged)
            merged.append(copy_ex)

        added = 0
        for st in sanitized:
            sid = st["id"]
            if sid in index_by_id:
                idx = index_by_id[sid]
                updated = dict(merged[idx])
                updated.update(st)
                merged[idx] = updated
            else:
                index_by_id[sid] = len(merged)
                merged.append(st)
                added += 1

        _safe_write_json(cache_path, merged)
        if pub_dir and os.path.exists(pub_dir):
            _safe_write_json(os.path.join(pub_dir, "active_stations_cache.json"), merged)

        # Backend parity: upsert brand-new >=100 kW station IDs into prices.json + prices.db
        existing_prices = self.load_existing_stations()
        prices_upserted = 0
        for st in merged:
            sid = str(st.get("id") or "").strip()
            if not sid or sid in existing_prices:
                continue
            try:
                kw = float(st.get("kw") or 0.0)
            except (TypeError, ValueError):
                kw = 0.0
            if kw < 100.0:
                continue

            network = str(st.get("network") or "Other")
            if is_applegreen_station(sid, network, str(st.get("name") or "")):
                off_f = APPLEGREEN_FIXED_RATE
                on_f = APPLEGREEN_FIXED_RATE
                gm_ok = False
                gm_pct = 0.0
                ea_pass = False
                mem_off = APPLEGREEN_FIXED_RATE
                mem_on = APPLEGREEN_FIXED_RATE
                price_verified_val = True
                if network == "Tesla CCS1":
                    connectors = ["NACS", "MagicDock"]
                elif network == "Tesla NACS":
                    connectors = ["NACS"]
                elif network in ("IONNA", "Mercedes-Benz"):
                    connectors = ["CCS1", "NACS"]
                else:
                    connectors = ["CCS1"]
            else:
                off_val = st.get("off")
                on_val = st.get("on")
                if off_val is None and on_val is None:
                    continue
                try:
                    off_f = float(off_val) if off_val is not None else float(on_val)
                    on_f = float(on_val) if on_val is not None else off_f
                except (TypeError, ValueError):
                    continue
                if off_f <= 0.0 and on_f <= 0.0:
                    continue
                if off_f <= 0.0:
                    off_f = on_f
                if on_f <= 0.0:
                    on_f = off_f

                if network == "Tesla CCS1":
                    connectors = ["NACS", "MagicDock"]
                elif network == "Tesla NACS":
                    connectors = ["NACS"]
                elif network in ("IONNA", "Mercedes-Benz"):
                    connectors = ["CCS1", "NACS"]
                else:
                    connectors = ["CCS1"]

                gm_ok = bool(st.get("gm", False))
                try:
                    gm_pct = float(st.get("gm_pct", 0.0) or 0.0)
                except (TypeError, ValueError):
                    gm_pct = 0.0
                ea_pass = bool(st.get("ea_pass", False))

                mem_off = st.get("mem_off")
                mem_on = st.get("mem_on")
                if mem_off is None:
                    if ea_pass and off_f > 0:
                        mem_off = round(off_f * 0.75, 2)
                    elif gm_ok and off_f > 0:
                        mem_off = round(off_f * (1.0 - (gm_pct or 0.10)), 2)
                    else:
                        mem_off = off_f
                if mem_on is None:
                    if ea_pass and on_f > 0:
                        mem_on = round(on_f * 0.75, 2)
                    elif gm_ok and on_f > 0:
                        mem_on = round(on_f * (1.0 - (gm_pct or 0.10)), 2)
                    else:
                        mem_on = on_f
                price_verified_val = bool(st.get("price_verified", False))

            existing_prices[sid] = {
                "id": sid,
                "name": str(st.get("name") or sid),
                "network": network,
                "city": str(st.get("city") or ""),
                "state": str(st.get("state") or ""),
                "latitude": float(st["lat"]),
                "longitude": float(st["lon"]),
                "power_kw": kw,
                "connectors": connectors,
                "rate_regular": {
                    "off_peak": off_f,
                    "on_peak": on_f,
                },
                "gm_discount_eligible": gm_ok,
                "gm_discount_pct": gm_pct,
                "ea_pass_eligible": ea_pass,
                "membership_rate": {
                    "off_peak": float(mem_off),
                    "on_peak": float(mem_on),
                },
                "session_fee": 0.0,
                "plugshare_url": str(st.get("plug") or ""),
                "price_verified": price_verified_val,
            }
            prices_upserted += 1

        prices_written_path = PRICES_JSON
        if prices_upserted > 0:
            final_list = list(existing_prices.values())
            prices_written_path = _safe_write_json(PRICES_JSON, final_list)
            if pub_dir and os.path.exists(pub_dir):
                _safe_write_json(os.path.join(pub_dir, "prices.json"), final_list)
            try:
                self._save_to_sqlite(final_list)
                if pub_dir and os.path.exists(pub_dir) and os.path.exists(PRICES_DB):
                    shutil.copy2(PRICES_DB, os.path.join(pub_dir, "prices.db"))
            except (sqlite3.OperationalError, OSError) as exc:
                logger.warning(f"Skipping SQLite update/mirror (read-only or unavailable): {exc}")

        return {
            "count": len(merged),
            "added": added,
            "prices_upserted": prices_upserted,
            "prices_path": prices_written_path,
        }


if __name__ == "__main__":
    pipeline = PricingScraperPipeline()
    asyncio.run(pipeline.refresh_prices())
