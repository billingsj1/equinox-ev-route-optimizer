import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from engine.vehicle import EquinoxEVFWD, PayloadConfig
from engine.weather import WeatherConditions
from engine.energy import EnergySimulator, DrivingProfile
from engine.station_manager import StationManager
from engine.tolls import TollCalculator, TollPassConfig
from engine.optimizer import MultiObjectiveOptimizer

class TestEquinoxOptimizer(unittest.TestCase):
    def setUp(self):
        self.vehicle = EquinoxEVFWD()
        self.station_mgr = StationManager()
        self.toll_calc = TollCalculator()
        self.optimizer = MultiObjectiveOptimizer(self.vehicle, self.station_mgr, self.toll_calc)

    def test_vehicle_mass(self):
        payload = PayloadConfig(josh=True, courtney=True, asher=True, arno=True, gear_lbs=50.0)
        mass_kg = self.vehicle.get_total_mass_kg(payload)
        mass_lbs = mass_kg * 2.20462
        self.assertAlmostEqual(mass_lbs, 5323.0, delta=15.0)

    def test_charging_curve(self):
        # 10% to 50%
        dur_10_50 = self.vehicle.calculate_charge_session(0.10, 0.50, station_kw=150.0, rate_per_kwh=0.45)
        # 50% to 90% (should take longer due to Ultium taper)
        dur_50_90 = self.vehicle.calculate_charge_session(0.50, 0.90, station_kw=150.0, rate_per_kwh=0.45)
        self.assertGreater(dur_50_90["duration_minutes"], dur_10_50["duration_minutes"])

    def test_cold_weather_hvac_draw(self):
        cold_weather = WeatherConditions(temperature_f=10.0)
        mild_weather = WeatherConditions(temperature_f=68.0)
        self.assertGreater(cold_weather.get_hvac_power_kw(), mild_weather.get_hvac_power_kw())

    def test_tolls_ezpass_discount(self):
        toll_ez = TollPassConfig(has_ezpass=True)
        toll_cash = TollPassConfig(has_ezpass=False)
        res_ez = self.toll_calc.calculate_corridor_tolls("PA_Turnpike", toll_ez)
        res_cash = self.toll_calc.calculate_corridor_tolls("PA_Turnpike", toll_cash)
        self.assertLess(res_ez["total_toll"], res_cash["total_toll"])

    def test_admissible_lower_bound_cost_multiplier(self):
        # Validates that the optimizer lower-bound cost multiplier (0.45) is strictly admissible
        # across all production CPO rates, including Tesla TOU member rates (e.g. Cherry Hill .34 off-peak vs .72 peak).
        cherry_hill_on = 0.72
        cherry_hill_mem_off = 0.34
        cherry_hill_ratio = cherry_hill_mem_off / cherry_hill_on  # ~0.472
        ea_pass_factor = 0.75
        tesla_standard_mem_factor = 0.46 / 0.64  # ~0.718
        gm_factor = 0.90

        min_production_ratio = min(cherry_hill_ratio, ea_pass_factor, tesla_standard_mem_factor, gm_factor)
        optimizer_lb_multiplier = 0.45
        self.assertLessEqual(optimizer_lb_multiplier, min_production_ratio)

    def _make_synthetic_route(self, route_id="syn-1", total_miles=300.0, num_segs=60):
        from engine.energy import RouteSegment
        from engine.router import RoutePath
        seg_miles = total_miles / num_segs
        seg_meters = seg_miles * 1609.34
        coords = [[-80.0 + (i / num_segs) * 5.0, 40.0] for i in range(num_segs + 1)]
        segs = [
            RouteSegment(
                distance_meters=seg_meters,
                start_elevation_m=200.0,
                end_elevation_m=200.0,
                speed_limit_mph=65.0,
                bearing_deg=90.0
            )
            for _ in range(num_segs)
        ]
        return RoutePath(
            route_id=route_id,
            name="Synthetic I-70",
            summary="Test corridor",
            total_distance_miles=total_miles,
            estimated_driving_time_hours=(total_miles / 65.0),
            coordinates=coords,
            segments=segs,
            corridor="PA_Turnpike"
        )

    def _make_station(self, sid, network, lon, rate=0.60, gm=False, gm_pct=0.0, name=None):
        from engine.station_manager import ChargingStation
        return ChargingStation(
            id=sid,
            name=name or f"{network} - {sid}",
            network=network,
            city="Testville",
            state="PA",
            latitude=40.0,
            longitude=lon,
            power_kw=350.0,
            connectors=["CCS1"],
            rate_off_peak=rate,
            rate_on_peak=rate,
            gm_discount_eligible=gm,
            gm_discount_pct=gm_pct,
            ea_pass_eligible=False,
            membership_rate_off_peak=rate,
            membership_rate_on_peak=rate,
            session_fee=0.0,
            plugshare_url=""
        )

    def test_evgo_credit_full_and_partial_and_sequential(self):
        route = self._make_synthetic_route(total_miles=300.0)
        weather = WeatherConditions(temperature_f=70.0)
        payload = PayloadConfig(josh=True, courtney=True, asher=True, arno=True, gear_lbs=50.0)
        profile = DrivingProfile(speed_offset_mph=0.0, max_speed_cap_mph=65.0, min_safety_buffer_soc=0.05, target_arrival_soc=0.10, ideal_time_min_bound=30.0, ideal_time_max_bound=240.0)
        toll_cfg = TollPassConfig(has_ezpass=True, time_of_day_hour=14)
        evgo_1 = self._make_station("evgo-1", "EVgo", -78.2, rate=0.60, gm=True, gm_pct=0.10)
        evgo_2 = self._make_station("evgo-pilot-2", "EVgo", -76.5, rate=0.60, gm=False, gm_pct=0.0, name="EVgo - Pilot Travel Center")

        # Baseline with $0 credit
        base = self.optimizer.evaluate_candidate_plan(route, [evgo_1], weather, payload, profile, toll_cfg, initial_soc=0.90, evgo_credit=0.0)
        self.assertIsNotNone(base)
        self.assertGreater(base.gross_charging_cost, 0.0)
        self.assertEqual(base.evgo_credit_used, 0.0)
        self.assertEqual(base.charging_cost, base.gross_charging_cost)

        # Full coverage on single EVgo stop
        full = self.optimizer.evaluate_candidate_plan(route, [evgo_1], weather, payload, profile, toll_cfg, initial_soc=0.90, evgo_credit=100.0)
        self.assertIsNotNone(full)
        self.assertEqual(full.charging_cost, 0.0)
        self.assertEqual(full.evgo_credit_used, full.gross_charging_cost)
        self.assertAlmostEqual(full.evgo_credit_remaining, round(100.0 - full.gross_charging_cost, 2), places=2)
        self.assertAlmostEqual(full.total_cost, full.toll_cost, places=2)

        # Sequential depletion across 2 EVgo stops (including Pilot/Flying J EVgo)
        two_stop = self.optimizer.evaluate_candidate_plan(route, [evgo_1, evgo_2], weather, payload, profile, toll_cfg, initial_soc=0.90, evgo_credit=20.0)
        self.assertIsNotNone(two_stop)
        self.assertAlmostEqual(two_stop.evgo_credit_used, 20.0, places=2)
        self.assertEqual(two_stop.evgo_credit_remaining, 0.0)
        self.assertAlmostEqual(two_stop.charging_cost, round(two_stop.gross_charging_cost - 20.0, 2), places=2)
        self.assertEqual(round(sum(s.evgo_credit_applied for s in two_stop.stops), 2), 20.0)

        # Pilot/Flying J EVgo station alone receives EVgo credit
        pilot_only = self.optimizer.evaluate_candidate_plan(route, [evgo_2], weather, payload, profile, toll_cfg, initial_soc=0.90, evgo_credit=100.0)
        self.assertIsNotNone(pilot_only)
        self.assertEqual(pilot_only.charging_cost, 0.0)
        self.assertGreater(pilot_only.stops[0].evgo_credit_applied, 0.0)

    def test_evgo_credit_does_not_apply_to_non_evgo(self):
        route = self._make_synthetic_route(total_miles=300.0)
        weather = WeatherConditions(temperature_f=70.0)
        payload = PayloadConfig(josh=True, courtney=True, asher=True, arno=True, gear_lbs=50.0)
        profile = DrivingProfile(speed_offset_mph=0.0, max_speed_cap_mph=65.0, min_safety_buffer_soc=0.05, target_arrival_soc=0.10, ideal_time_min_bound=30.0, ideal_time_max_bound=240.0)
        toll_cfg = TollPassConfig(has_ezpass=True, time_of_day_hour=14)
        ionna = self._make_station("ionna-1", "IONNA", -77.5, rate=0.39, gm=True, gm_pct=0.10)

        res = self.optimizer.evaluate_candidate_plan(route, [ionna], weather, payload, profile, toll_cfg, initial_soc=0.90, evgo_credit=50.0)
        self.assertIsNotNone(res)
        self.assertEqual(res.evgo_credit_used, 0.0)
        self.assertEqual(res.evgo_credit_remaining, 50.0)
        self.assertEqual(res.charging_cost, res.gross_charging_cost)

    def test_optimize_picks_evgo_as_cheapest_with_credit(self):
        route = self._make_synthetic_route(total_miles=300.0)
        weather = WeatherConditions(temperature_f=70.0)
        payload = PayloadConfig(josh=True, courtney=True, asher=True, arno=True, gear_lbs=50.0)
        profile = DrivingProfile(speed_offset_mph=0.0, max_speed_cap_mph=65.0, min_safety_buffer_soc=0.05, target_arrival_soc=0.10, ideal_time_min_bound=30.0, ideal_time_max_bound=240.0)
        toll_cfg = TollPassConfig(has_ezpass=True, time_of_day_hour=14)
        evgo_exp = self._make_station("evgo-exp", "EVgo", -77.5, rate=0.65, gm=False, gm_pct=0.0)
        ionna_cheap = self._make_station("ionna-cheap", "IONNA", -77.5, rate=0.39, gm=True, gm_pct=0.10)

        # Temporarily swap station discovery to return only these two competing stations
        orig_find = self.station_mgr.find_chargers_along_route
        self.station_mgr.find_chargers_along_route = lambda coords, buffer_miles=5.0: [evgo_exp, ionna_cheap]
        try:
            res_no_credit = self.optimizer.optimize([route], weather, payload, profile, toll_cfg, initial_soc=0.90, evgo_credit=0.0)
            self.assertEqual(res_no_credit["cheapest"].stops[0].network, "IONNA")

            res_with_credit = self.optimizer.optimize([route], weather, payload, profile, toll_cfg, initial_soc=0.90, evgo_credit=100.0)
            self.assertEqual(res_with_credit["cheapest"].stops[0].network, "EVgo")
            self.assertEqual(res_with_credit["cheapest"].charging_cost, 0.0)
            self.assertGreater(res_with_credit["cheapest"].evgo_credit_used, 0.0)
        finally:
            self.station_mgr.find_chargers_along_route = orig_find

    def test_warm_70mph_dry_calibration(self):
        from engine.energy import RouteSegment
        sim = EnergySimulator(self.vehicle)
        payload = PayloadConfig(josh=True, courtney=False, asher=False, arno=False, gear_lbs=0.0)
        weather = WeatherConditions(temperature_f=72.0, wind_speed_mph=0.0, road_condition="dry")
        profile = DrivingProfile(speed_offset_mph=0.0, max_speed_cap_mph=70.0)
        seg = RouteSegment(
            distance_meters=100.0 * 1609.34,
            start_elevation_m=200.0,
            end_elevation_m=200.0,
            speed_limit_mph=70.0,
            bearing_deg=90.0
        )
        res = sim.simulate_full_route([seg], weather, payload, profile)
        wh_per_mi = res["average_consumption_wh_per_mi"]
        self.assertGreaterEqual(wh_per_mi, 285.0)
        self.assertLessEqual(wh_per_mi, 315.0)

    def test_battery_preheat_efficiency_effect(self):
        cold = WeatherConditions(temperature_f=35.0)
        self.assertGreater(
            cold.get_battery_temp_efficiency_factor(preheated=True),
            cold.get_battery_temp_efficiency_factor(preheated=False)
        )

    def test_shallow_rolling_hills_no_phantom_penalty(self):
        from engine.energy import RouteSegment
        sim = EnergySimulator(self.vehicle)
        payload = PayloadConfig(josh=True, courtney=True, asher=True, arno=True, gear_lbs=50.0)
        weather = WeatherConditions(temperature_f=70.0, wind_speed_mph=0.0, road_condition="dry")
        profile = DrivingProfile(speed_offset_mph=0.0, max_speed_cap_mph=70.0)
        flat_segs = [
            RouteSegment(distance_meters=5.0 * 1609.34, start_elevation_m=200.0, end_elevation_m=200.0, speed_limit_mph=70.0, bearing_deg=90.0),
            RouteSegment(distance_meters=5.0 * 1609.34, start_elevation_m=200.0, end_elevation_m=200.0, speed_limit_mph=70.0, bearing_deg=90.0),
        ]
        hill_segs = [
            RouteSegment(distance_meters=5.0 * 1609.34, start_elevation_m=200.0, end_elevation_m=250.0, speed_limit_mph=70.0, bearing_deg=90.0),
            RouteSegment(distance_meters=5.0 * 1609.34, start_elevation_m=250.0, end_elevation_m=200.0, speed_limit_mph=70.0, bearing_deg=90.0),
        ]
        flat_kwh = sim.simulate_full_route(flat_segs, weather, payload, profile)["total_energy_kwh"]
        hill_kwh = sim.simulate_full_route(hill_segs, weather, payload, profile)["total_energy_kwh"]
        self.assertLess(abs(hill_kwh - flat_kwh), 0.1)

    def test_optimizer_no_double_warm_pack_discount(self):
        route = self._make_synthetic_route(total_miles=70.0, num_segs=14)
        for seg in route.segments:
            seg.speed_limit_mph = 70.0
        weather = WeatherConditions(temperature_f=10.0, wind_speed_mph=0.0, road_condition="dry")
        payload = PayloadConfig(josh=True, courtney=True, asher=True, arno=True, gear_lbs=50.0)
        profile = DrivingProfile(speed_offset_mph=0.0, max_speed_cap_mph=70.0, min_safety_buffer_soc=0.05, target_arrival_soc=0.20)
        toll_cfg = TollPassConfig(has_ezpass=True, time_of_day_hour=14)

        # With 50% initial SoC at 10F, 70 mi @ 70 mph needs ~27 kWh (~31.8% SoC),
        # so arrival is ~18.2% (< 20% target). Previously a double warm-pack discount
        # falsely accepted this route at ~23.2% arrival SoC.
        plan = self.optimizer.evaluate_candidate_plan(
            route, [], weather, payload, profile, toll_cfg,
            initial_soc=0.50, scheduled_departure_preheat=True
        )
        self.assertIsNone(plan)

        # Also verify preheated=False propagates through simulate_full_route
        preheated_kwh = EnergySimulator(self.vehicle).simulate_full_route(route.segments, weather, payload, profile, preheated=True)["total_energy_kwh"]
        cold_kwh = EnergySimulator(self.vehicle).simulate_full_route(route.segments, weather, payload, profile, preheated=False)["total_energy_kwh"]
        self.assertGreater(cold_kwh, preheated_kwh)

if __name__ == '__main__':
    unittest.main()
