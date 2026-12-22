"""
FastAPI application serving the EV Route Optimizer dashboard,
REST endpoints for physics simulation and multi-objective Pareto optimization.
"""
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from typing import Optional, List, Dict, Any
import os

from engine.vehicle import EquinoxEVFWD, PayloadConfig
from engine.weather import WeatherConditions, WeatherService
from engine.weather_engine import WeatherEngine
from engine.energy import EnergySimulator, DrivingProfile
from engine.router import ORSRouter, RoutePath
from engine.station_manager import StationManager
from engine.tolls import TollCalculator, TollPassConfig
from engine.optimizer import MultiObjectiveOptimizer, Itinerary
from datetime import datetime, timedelta
from dataclasses import asdict

app = FastAPI(title="2025 Equinox EV Route Optimizer")

# Serve static files if directory exists
static_dir = os.path.join(os.path.dirname(__file__), "static")
if os.path.exists(static_dir):
    app.mount("/static", StaticFiles(directory=static_dir), name="static")

data_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data")
if os.path.exists(data_dir):
    app.mount("/data", StaticFiles(directory=data_dir), name="data")

vehicle = EquinoxEVFWD()
station_manager = StationManager()
toll_calculator = TollCalculator()
router = ORSRouter()
weather_service = WeatherService()
weather_engine = WeatherEngine(vehicle)
optimizer = MultiObjectiveOptimizer(vehicle, station_manager, toll_calculator)

class OptimizationRequest(BaseModel):
    # Origin & Destination (default Washington PA to Chester Springs / Philly)
    start_lon: float = -80.2462
    start_lat: float = 40.1740
    end_lon: float = -75.6859
    end_lat: float = 40.0748
    
    # Payload toggles
    payload_josh: bool = True
    payload_courtney: bool = True
    payload_asher: bool = True
    payload_arno: bool = True
    payload_gear_lbs: float = 50.0
    
    # Driving & Speed
    speed_offset_mph: float = 5.0
    max_speed_cap_mph: float = 75.0
    initial_soc_pct: float = 100.0
    min_safety_buffer_pct: float = 10.0
    target_arrival_soc_pct: float = 15.0 # Ideal ending charge state (default 15%)
    ideal_time_min_minutes: float = 90.0
    ideal_time_max_minutes: float = 150.0

    # Weather & Departure
    departure_date: Optional[str] = ""
    departure_time: Optional[str] = ""
    manual_weather_override: bool = False
    destination_name: Optional[str] = ""
    weather_mode: str = "manual" # "manual", "historical", "live"
    temperature_f: float = 68.0
    wind_speed_mph: float = 7.0
    wind_direction_deg: float = 270.0 # From West
    road_condition: str = "dry"       # "dry", "wet", "snow_ice"
    cabin_temp_f: float = 70.0
    historical_month: int = 10
    scheduled_departure_preheat: bool = True

    # Tolls & Passes
    has_ezpass: bool = True
    has_nj_green_pass: bool = True
    time_of_day_hour: int = 14
    has_ea_pass: bool = False
    evgo_credit: float = Field(default=0.0, ge=0.0)

def _round_to_next_30m(dt: datetime) -> datetime:
    minutes = dt.minute
    if minutes == 0 and dt.second == 0 and dt.microsecond == 0:
        return dt
    if minutes < 30:
        return dt.replace(minute=30, second=0, microsecond=0)
    else:
        return (dt + timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)

@app.get("/", response_class=HTMLResponse)
@app.get("/api", response_class=HTMLResponse)
@app.get("/api/index", response_class=HTMLResponse)
async def serve_index():
    candidates = [
        os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "public", "index.html"),
        os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "index.html"),
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "templates", "index.html"),
        os.path.join(os.getcwd(), "public", "index.html"),
        os.path.join(os.getcwd(), "index.html"),
    ]
    for p in candidates:
        if os.path.exists(p):
            try:
                with open(p, "r", encoding="utf-8") as f:
                    return HTMLResponse(content=f.read())
            except Exception:
                pass
    return HTMLResponse(content="""<!DOCTYPE html><html><head><title>Equinox EV Route Optimizer</title></head><body style='font-family: sans-serif; background: #0f172a; color: #f8fafc; padding: 2rem; text-align: center;'><h2>Equinox EV Route Optimizer API is active.</h2><p><a href='/' style='color: #10b981;'>Click here to return to dashboard</a></p></body></html>""")

def _load_env_keys():
    keys = {
        "tomtom": os.environ.get("TOMTOM_API_KEY", "").strip(),
        "here": os.environ.get("HERE_API_KEY", "").strip()
    }
    # If not present in environment variables, check local .env
    if not keys["tomtom"] or not keys["here"]:
        env_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), ".env")
        if os.path.exists(env_path):
            try:
                with open(env_path, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if line and not line.startswith("#") and "=" in line:
                            k, v = line.split("=", 1)
                            k = k.strip()
                            v = v.strip()
                            if k == "TOMTOM_API_KEY" and not keys["tomtom"]:
                                keys["tomtom"] = v
                            elif k == "HERE_API_KEY" and not keys["here"]:
                                keys["here"] = v
            except Exception:
                pass
    return keys

@app.get("/api/keys")
async def get_api_keys():
    """
    Returns API keys stored securely in environment variables (Vercel) or local .env.
    """
    keys = _load_env_keys()
    return JSONResponse({
        "status": "ok",
        "has_tomtom": bool(keys["tomtom"]),
        "has_here": bool(keys["here"]),
        "tomtom_api_key": keys["tomtom"],
        "here_api_key": keys["here"]
    })

@app.get("/api/stations")
async def get_stations():
    """
    Returns all verified chargers currently loaded in the database.
    """
    if is_serverless_runtime():
        station_manager.load_stations()
    return [
        {
            "id": s.id,
            "name": s.name,
            "network": s.network,
            "city": s.city,
            "state": s.state,
            "latitude": s.latitude,
            "longitude": s.longitude,
            "power_kw": s.power_kw,
            "rate_off_peak": s.rate_off_peak,
            "rate_on_peak": s.rate_on_peak,
            "gm_discount_eligible": s.gm_discount_eligible,
            "ea_pass_eligible": s.ea_pass_eligible,
            "membership_rate_off_peak": s.membership_rate_off_peak,
            "membership_rate_on_peak": s.membership_rate_on_peak,
            "session_fee": s.session_fee,
            "plugshare_url": s.plugshare_url
        }
        for s in station_manager.stations
    ]

@app.post("/api/optimize")
async def run_optimization(req: OptimizationRequest):
    # 1. Payload
    payload = PayloadConfig(
        josh=req.payload_josh,
        courtney=req.payload_courtney,
        asher=req.payload_asher,
        arno=req.payload_arno,
        gear_lbs=req.payload_gear_lbs
    )

    # 2. Driving Profile
    profile = DrivingProfile(
        speed_offset_mph=req.speed_offset_mph,
        max_speed_cap_mph=req.max_speed_cap_mph,
        min_safety_buffer_soc=req.min_safety_buffer_pct / 100.0,
        target_arrival_soc=req.target_arrival_soc_pct / 100.0,
        ideal_time_min_bound=req.ideal_time_min_minutes,
        ideal_time_max_bound=req.ideal_time_max_minutes
    )

    # 3. Weather
    now = datetime.now()
    dep_date = now.date()
    if req.departure_date and req.departure_date.strip():
        try:
            dep_date = datetime.strptime(req.departure_date.strip(), "%Y-%m-%d").date()
        except Exception:
            pass

    if req.departure_time and req.departure_time.strip():
        try:
            parsed_time = datetime.strptime(req.departure_time.strip(), "%H:%M").time()
            dep_dt = datetime.combine(dep_date, parsed_time)
        except Exception:
            dep_dt = _round_to_next_30m(datetime.combine(dep_date, now.time()))
    else:
        dep_dt = _round_to_next_30m(datetime.combine(dep_date, now.time()))

    route_weather_report = None
    if not req.manual_weather_override:
        dest_key = req.destination_name or ""
        try:
            route_weather_report = await weather_engine.get_route_weather_report(
                destination_key_or_name=dest_key or "st_onge",
                departure_dt=dep_dt,
                custom_coordinates=[[req.start_lon, req.start_lat], [req.end_lon, req.end_lat]],
                speed_offset_mph=req.speed_offset_mph,
                max_cap_mph=req.max_speed_cap_mph
            )
            weather = WeatherConditions(
                temperature_f=route_weather_report.summary["avg_temp_f"],
                wind_speed_mph=float(route_weather_report.summary.get("max_headwind_mph", 0.0) or route_weather_report.summary.get("max_tailwind_mph", 5.0)),
                wind_direction_deg=270.0,
                road_condition="wet" if route_weather_report.summary.get("wet_road_pct", 0) > 25.0 else ("snow_ice" if route_weather_report.summary.get("snow_ice_road_pct", 0) > 10.0 else "dry"),
                cabin_temp_f=req.cabin_temp_f,
                mode=route_weather_report.mode
            )
        except Exception as e:
            route_weather_report = None

    if not route_weather_report:
        if req.weather_mode == "live":
            weather = await weather_service.get_live_weather(
                lat=req.start_lat,
                lon=req.start_lon,
                cabin_temp_f=req.cabin_temp_f
            )
        elif req.weather_mode == "historical":
            weather = weather_service.get_historical_weather(
                month=req.historical_month,
                cabin_temp_f=req.cabin_temp_f
            )
        else:
            weather = WeatherConditions(
                temperature_f=req.temperature_f,
                wind_speed_mph=req.wind_speed_mph,
                wind_direction_deg=req.wind_direction_deg,
                road_condition=req.road_condition,
                cabin_temp_f=req.cabin_temp_f,
                mode="manual"
            )

    # 4. Tolls
    toll_config = TollPassConfig(
        has_ezpass=req.has_ezpass,
        has_nj_green_pass=req.has_nj_green_pass,
        time_of_day_hour=req.time_of_day_hour
    )

    # 5. Fetch alternative routes
    routes = await router.get_routes([req.start_lon, req.start_lat], [req.end_lon, req.end_lat], target_count=3)

    # 6. Run Pareto optimization
    initial_soc = req.initial_soc_pct / 100.0
    results = optimizer.optimize(
        routes=routes,
        weather=weather,
        payload=payload,
        profile=profile,
        toll_config=toll_config,
        initial_soc=initial_soc,
        weather_report=route_weather_report,
        scheduled_departure_preheat=req.scheduled_departure_preheat,
        evgo_credit=req.evgo_credit
    )

    def serialize_itin(itin: Itinerary) -> Dict[str, Any]:
        return {
            "itinerary_type": itin.itinerary_type,
            "route_name": itin.route_name,
            "route_id": itin.route_id,
            "total_distance_miles": itin.total_distance_miles,
            "driving_time_hours": itin.driving_time_hours,
            "charging_time_hours": itin.charging_time_hours,
            "total_time_hours": itin.total_time_hours,
            "charging_cost": itin.charging_cost,
            "gross_charging_cost": itin.gross_charging_cost,
            "evgo_credit_used": itin.evgo_credit_used,
            "evgo_credit_remaining": itin.evgo_credit_remaining,
            "toll_cost": itin.toll_cost,
            "total_cost": itin.total_cost,
            "pareto_score": itin.pareto_score,
            "final_arrival_soc": itin.final_arrival_soc,
            "membership_recommendations": itin.membership_recommendations,
            "stops": [
                {
                    "station_id": s.station.id,
                    "name": s.station.name,
                    "network": s.network,
                    "power_kw": s.station.power_kw,
                    "arrival_soc": s.arrival_soc,
                    "target_soc": s.target_soc,
                    "energy_added_kwh": s.energy_added_kwh,
                    "charge_duration_minutes": s.charge_duration_minutes,
                    "charging_cost": s.charging_cost,
                    "gross_charging_cost": s.gross_charging_cost,
                    "evgo_credit_applied": s.evgo_credit_applied,
                    "rate_per_kwh": s.rate_per_kwh,
                    "plugshare_url": s.plugshare_url,
                    "latitude": s.station.latitude,
                    "longitude": s.station.longitude
                }
                for s in itin.stops
            ],
            "soc_waypoints": itin.soc_waypoint_profile
        }

    routes_geojson = [
        {
            "route_id": r.route_id,
            "name": r.name,
            "summary": r.summary,
            "distance_miles": r.total_distance_miles,
            "coordinates": r.coordinates
        }
        for r in routes
    ]

    return {
        "vehicle_total_mass_lbs": round(vehicle.get_total_mass_kg(payload) * 2.20462, 1),
        "vehicle_total_mass_kg": round(vehicle.get_total_mass_kg(payload), 1),
        "weather_summary": {
            "temp_f": weather.temperature_f,
            "wind_speed_mph": weather.wind_speed_mph,
            "wind_direction_deg": weather.wind_direction_deg,
            "road_condition": weather.road_condition,
            "hvac_kw": round(weather.get_hvac_power_kw(), 2),
            "battery_eff_factor": round(weather.get_battery_temp_efficiency_factor(), 2)
        },
        "itineraries": {
            "fastest": serialize_itin(results["fastest"]),
            "cheapest": serialize_itin(results["cheapest"]),
            "balanced": serialize_itin(results["balanced"])
        },
        "routes": routes_geojson,
        "route_weather": asdict(route_weather_report) if route_weather_report else None
    }


from pipeline.scraper import (
    GistCloudSync,
    PRICES_JSON,
    PricingScraperPipeline,
    TeslaBackgroundRefreshManager,
    _DB_COMMIT_LOCK,
    _resolve_json_path,
    is_serverless_runtime,
)

import asyncio
bg_refresh_manager = TeslaBackgroundRefreshManager()
cloud_sync = GistCloudSync()
_refresh_admission_lock = asyncio.Lock()


def _reload_station_manager(written_path: Optional[str] = None) -> None:
    target_path = (
        written_path
        if (written_path and os.path.exists(written_path))
        else _resolve_json_path(PRICES_JSON)
    )
    if target_path and os.path.exists(target_path):
        station_manager.data_file_path = target_path
    station_manager.load_stations()

class UpdatePriceRequest(BaseModel):
    station_id: str
    price: float

class PullOcmRequest(BaseModel):
    api_key: Optional[str] = "3e165280-87eb-4a3d-8741-7d80903bb87b"
    states: Optional[List[str]] = ["OH", "PA", "NJ", "WV", "MD"]

class RefreshPricesRequest(BaseModel):
    networks: Optional[List[str]] = None
    active_route_key: Optional[str] = None
    origin_lat: float = 39.9612
    origin_lon: float = -83.0007
    force: bool = False
    include_tesla: bool = False

class TouRateRow(BaseModel):
    start: str
    end: str
    on: float
    off: Optional[float] = None
    mem_on: float
    mem_off: Optional[float] = None
    label: str = ""

class ManualTeslaPriceRequest(BaseModel):
    slug: str
    is_tou: bool = False
    rate_on: Optional[float] = None
    rate_off: Optional[float] = None
    mem_on: Optional[float] = None
    mem_off: Optional[float] = None
    tou_rates: List[TouRateRow] = Field(default_factory=list)

class ScrapeTeslaRequest(BaseModel):
    slugs: List[str] = Field(default_factory=list)

class SyncCloudRequest(BaseModel):
    files: Optional[List[str]] = None

class SaveActiveCacheRequest(BaseModel):
    stations: List[Dict[str, Any]] = Field(default_factory=list)

_SERVERLESS_UNSUPPORTED_PAYLOAD = {
    "status": "unsupported_runtime",
    "message": "Live scraping requires local execution via start.bat or python run.py",
}

@app.post("/api/stations/pull-ocm")
async def pull_ocm_stations(req: PullOcmRequest):
    if is_serverless_runtime():
        return JSONResponse(status_code=501, content=_SERVERLESS_UNSUPPORTED_PAYLOAD)
    pipeline = PricingScraperPipeline(ocm_key=req.api_key)
    updated = await pipeline.pull_ocm_stations(states=req.states)
    _reload_station_manager()
    cloud_sync.schedule_sync(["scraped_prices.json", "prices.json"])
    return {"status": "ok", "count": len(updated), "stations": updated}

@app.post("/api/stations/refresh-prices")
async def refresh_prices(req: Optional[RefreshPricesRequest] = None):
    if is_serverless_runtime():
        return JSONResponse(status_code=501, content=_SERVERLESS_UNSUPPORTED_PAYLOAD)

    body = req or RefreshPricesRequest()
    async with _refresh_admission_lock:
        await bg_refresh_manager.cancel()
        pipeline = PricingScraperPipeline()
        result = await pipeline.refresh_prices_wave1(
            networks=body.networks,
            active_route_key=body.active_route_key,
            origin_coords=(body.origin_lat, body.origin_lon),
            force=body.force,
            include_tesla=body.include_tesla,
        )
        _reload_station_manager()
        cloud_sync.schedule_sync(["scraped_prices.json", "prices.json"])

        remaining_waves = result.get("remaining_waves") or []
        background_active = bool(remaining_waves) and not bool(result.get("rate_limited"))
        if background_active:
            bg_refresh_manager.start_remaining_waves(
                pipeline=pipeline,
                remaining_waves=remaining_waves,
                wave1_scraped=int(result.get("wave1_scraped") or 0),
                total_queued=int(result.get("total_queued") or 0),
                total_waves=int(result.get("total_waves") or 1),
                on_wave_saved=_reload_station_manager,
                on_all_waves_done=lambda: cloud_sync.schedule_sync(["scraped_prices.json", "prices.json"]),
            )

    stations = result.get("stations") or []
    return {
        "status": "ok",
        "count": len(stations),
        "stations": stations,
        "wave1_scraped": int(result.get("wave1_scraped") or 0),
        "total_queued": int(result.get("total_queued") or 0),
        "total_waves": int(result.get("total_waves") or 0),
        "background_active": background_active,
        "rate_limited": bool(result.get("rate_limited")),
        "error": result.get("error"),
    }

@app.get("/api/stations/refresh-status")
async def refresh_status():
    if is_serverless_runtime():
        return {"active": False, "serverless": True}
    return bg_refresh_manager.get_status()

@app.post("/api/stations/refresh-cancel")
async def refresh_cancel():
    await bg_refresh_manager.cancel()
    return {"status": "cancelled", **bg_refresh_manager.get_status()}

@app.post("/api/stations/scrape-tesla-wave")
async def scrape_tesla_wave_endpoint(req: Optional[RefreshPricesRequest] = None):
    if is_serverless_runtime():
        return JSONResponse(status_code=501, content=_SERVERLESS_UNSUPPORTED_PAYLOAD)

    body = req or RefreshPricesRequest()
    async with _refresh_admission_lock:
        await bg_refresh_manager.cancel()
        pipeline = PricingScraperPipeline()
        result = await pipeline.scrape_tesla_priority_wave1(
            networks=body.networks,
            active_route_key=body.active_route_key,
            origin_coords=(body.origin_lat, body.origin_lon),
            force=body.force,
        )
        _reload_station_manager()
        if int(result.get("wave1_scraped") or 0) > 0:
            cloud_sync.schedule_sync(["scraped_prices.json", "prices.json"])

        remaining_waves = result.get("remaining_waves") or []
        background_active = bool(remaining_waves) and not bool(result.get("rate_limited"))
        if background_active:
            bg_refresh_manager.start_remaining_waves(
                pipeline=pipeline,
                remaining_waves=remaining_waves,
                wave1_scraped=int(result.get("wave1_scraped") or 0),
                total_queued=int(result.get("total_queued") or 0),
                total_waves=int(result.get("total_waves") or 1),
                on_wave_saved=_reload_station_manager,
                on_all_waves_done=lambda: cloud_sync.schedule_sync(["scraped_prices.json", "prices.json"]),
            )

    stations = result.get("stations") or []
    return {
        "status": "ok",
        "count": len(stations),
        "stations": stations,
        "wave1_scraped": int(result.get("wave1_scraped") or 0),
        "total_queued": int(result.get("total_queued") or 0),
        "total_waves": int(result.get("total_waves") or 0),
        "background_active": background_active,
        "rate_limited": bool(result.get("rate_limited")),
        "error": result.get("error"),
    }

@app.get("/api/stations/tesla-queue")
async def get_tesla_queue(
    networks: Optional[str] = None,
    active_route_key: Optional[str] = None,
    origin_lat: float = 39.9612,
    origin_lon: float = -83.0007,
):
    net_list: Optional[List[str]] = None
    if networks is not None:
        net_list = [part.strip() for part in networks.split(",") if part.strip()]
    pipeline = PricingScraperPipeline()
    return pipeline.get_tesla_manual_queue(
        networks=net_list,
        active_route_key=active_route_key,
        origin_coords=(origin_lat, origin_lon),
    )

@app.post("/api/stations/manual-tesla-price")
async def save_manual_tesla_price_endpoint(req: ManualTeslaPriceRequest):
    if is_serverless_runtime():
        return JSONResponse(status_code=501, content=_SERVERLESS_UNSUPPORTED_PAYLOAD)

    pipeline = PricingScraperPipeline()
    try:
        async with _DB_COMMIT_LOCK:
            updated_record = pipeline.save_manual_tesla_price(
                slug=req.slug,
                is_tou=req.is_tou,
                rate_on=req.rate_on,
                rate_off=req.rate_off,
                mem_on=req.mem_on,
                mem_off=req.mem_off,
                tou_rates=[r.model_dump() for r in req.tou_rates],
            )
    except ValueError as exc:
        return JSONResponse(status_code=400, content={"status": "error", "message": str(exc)})
    _reload_station_manager()
    return {"status": "ok", "record": updated_record}

@app.post("/api/stations/scrape-tesla")
async def scrape_tesla_targets(req: ScrapeTeslaRequest):
    if is_serverless_runtime():
        return JSONResponse(status_code=501, content=_SERVERLESS_UNSUPPORTED_PAYLOAD)

    pipeline = PricingScraperPipeline()
    res = await pipeline.scrape_tesla_slugs(req.slugs)
    _reload_station_manager()
    scraped_count = int(res.get("scraped_count") or 0)
    if scraped_count > 0:
        cloud_sync.schedule_sync(["scraped_prices.json", "prices.json"])
    return {
        "status": "ok",
        "scraped_count": scraped_count,
        "rate_limited": bool(res.get("rate_limited")),
        "records": res.get("records") or [],
        "error": res.get("error"),
    }

@app.post("/api/stations/update-price")
async def update_single_price(req: UpdatePriceRequest):
    if is_serverless_runtime():
        return JSONResponse(status_code=501, content=_SERVERLESS_UNSUPPORTED_PAYLOAD)
    pipeline = PricingScraperPipeline()
    st = pipeline.update_single_station_price(req.station_id, req.price)
    if st:
        _reload_station_manager()
        cloud_sync.schedule_sync(["scraped_prices.json", "prices.json"])
        return {"status": "ok", "station": st}
    return JSONResponse(status_code=404, content={"status": "error", "message": "Station not found"})

@app.get("/api/stations/sync-status")
async def get_sync_status():
    if is_serverless_runtime():
        return {
            "serverless": True,
            "syncing": False,
            "last_synced": None,
            "last_error": None,
            "files_synced": [],
        }
    return {"serverless": False, **cloud_sync.get_status()}

@app.post("/api/stations/sync-cloud")
async def sync_cloud_endpoint(req: Optional[SyncCloudRequest] = None):
    if is_serverless_runtime():
        return JSONResponse(status_code=501, content=_SERVERLESS_UNSUPPORTED_PAYLOAD)
    body = req or SyncCloudRequest()
    status = await cloud_sync.sync_files(body.files)
    return {
        "status": "ok" if not status.get("last_error") else "error",
        **status,
    }

@app.post("/api/stations/save-active-cache")
async def save_active_cache_endpoint(req: SaveActiveCacheRequest):
    if is_serverless_runtime():
        return JSONResponse(status_code=501, content=_SERVERLESS_UNSUPPORTED_PAYLOAD)
    pipeline = PricingScraperPipeline()
    try:
        async with _DB_COMMIT_LOCK:
            res = pipeline.save_active_stations_cache(req.stations)
    except ValueError as exc:
        return JSONResponse(status_code=400, content={"status": "error", "message": str(exc)})
    if res["prices_upserted"] > 0:
        _reload_station_manager(res.get("prices_path"))
    files = ["active_stations_cache.json"] + (["prices.json"] if res["prices_upserted"] > 0 else [])
    cloud_sync.schedule_sync(files)
    return {"status": "ok", **res}

# =========================================================================
# WEATHER ENGINE PREVIEW ENDPOINTS (PHASE 2)
# =========================================================================

class WeatherPreviewRequest(BaseModel):
    destination: str = "st_onge" # "st_onge", "billings", "decamilla", or custom name
    departure_date: str = ""     # "YYYY-MM-DD"
    departure_time: str = ""     # "HH:MM" e.g. "08:30"
    custom_coordinates: Optional[List[List[float]]] = None
    origin_name: str = "West High School (Columbus, OH)"
    destination_name: Optional[str] = None

def _round_to_next_30m(dt: datetime) -> datetime:
    minutes = dt.minute
    if minutes == 0 and dt.second == 0 and dt.microsecond == 0:
        return dt
    if minutes < 30:
        return dt.replace(minute=30, second=0, microsecond=0)
    else:
        return (dt + timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)

@app.get("/weather-preview", response_class=HTMLResponse)
@app.get("/weather", response_class=HTMLResponse)
async def serve_weather_preview():
    candidates = [
        os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "public", "weather_preview.html"),
        os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "weather_preview.html"),
        os.path.join(os.getcwd(), "public", "weather_preview.html"),
        os.path.join(os.getcwd(), "weather_preview.html"),
    ]
    for p in candidates:
        if os.path.exists(p):
            try:
                with open(p, "r", encoding="utf-8") as f:
                    return HTMLResponse(content=f.read())
            except Exception:
                pass
    return HTMLResponse(content="<h2>Weather Engine Preview Dashboard loading...</h2>")

@app.post("/api/weather/preview")
async def get_weather_preview(req: WeatherPreviewRequest):
    now = datetime.now()
    
    # Parse date
    dep_date = now.date()
    if req.departure_date and req.departure_date.strip():
        try:
            dep_date = datetime.strptime(req.departure_date.strip(), "%Y-%m-%d").date()
        except Exception:
            pass

    # Parse time
    if req.departure_time and req.departure_time.strip():
        try:
            parsed_time = datetime.strptime(req.departure_time.strip(), "%H:%M").time()
            dep_dt = datetime.combine(dep_date, parsed_time)
        except Exception:
            dep_dt = _round_to_next_30m(datetime.combine(dep_date, now.time()))
    else:
        dep_dt = _round_to_next_30m(datetime.combine(dep_date, now.time()))

    report = await weather_engine.get_route_weather_report(
        destination_key_or_name=req.destination,
        departure_dt=dep_dt,
        custom_coordinates=req.custom_coordinates,
        origin_name=req.origin_name,
        destination_name=req.destination_name
    )

    return asdict(report)

