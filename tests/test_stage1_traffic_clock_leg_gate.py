import asyncio
import http.server
import json
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import websockets

sys.stdout.reconfigure(line_buffering=True)

PORT = 8797
CDP = 9297
USER_DATA_DIR = r"C:\temp\chrome_stage1_leg_gate_97"


class SilentHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


def run_server():
    server = http.server.HTTPServer(("127.0.0.1", PORT), SilentHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()


def format_route_summary(label, route):
    if not route:
        return f"  {label}: None"
    stops = route.get("stops", [])
    stop_names = [(s.get("station") or {}).get("name") or s.get("name") or "?" for s in stops]
    direct_dec = len(stops) > 0 and bool(stops[-1].get("is_decamilla"))
    leg_mins_list = []
    for s in stops:
        lm = s["leg_drive_hrs"] * 60.0 if s.get("leg_drive_hrs") is not None else s.get("leg_drive_mins", 0)
        leg_mins_list.append(f"{lm:.1f}m")
    fm = route["final_leg_hrs"] * 60.0 if route.get("final_leg_hrs") is not None else route.get("final_leg_mins", 0)
    leg_mins_list.append(f"{fm:.1f}m")
    return (
        f"  {label}: {route.get('total_hours', 0):.3f}h | ${route.get('total_cost', 0):.2f} | "
        f"{len(stops)} stops | direct_from_decamilla={direct_dec} | "
        f"dep={route.get('departure_clock', 'N/A')} | +{route.get('speed_offset')}mph cap {route.get('max_speed_cap')}\n"
        f"    stops: {' -> '.join(stop_names)}\n"
        f"    legs:  {' | '.join(leg_mins_list)}"
    )


def assert_leg_cap(label, route, max_leg_mins, tol=0.5):
    if not route:
        return
    cap = max_leg_mins + tol
    stops = route.get("stops", [])
    for idx, s in enumerate(stops):
        leg_mins = (
            float(s["leg_drive_hrs"]) * 60.0
            if s.get("leg_drive_hrs") is not None
            else float(s.get("leg_drive_mins") or 0.0)
        )
        name = (s.get("station") or {}).get("name") or s.get("name") or "?"
        assert leg_mins <= cap, (
            f"{label} stop #{idx + 1} ({name}) leg_mins={leg_mins:.2f} > cap {cap:.1f}"
        )
    if len(stops) > 0:
        final_mins = (
            float(route["final_leg_hrs"]) * 60.0
            if route.get("final_leg_hrs") is not None
            else float(route.get("final_leg_mins") or 0.0)
        )
        assert final_mins <= cap, (
            f"{label} final_leg_mins={final_mins:.2f} > cap {cap:.1f}"
        )


async def wait_for_search_completion(eval_js, timeout_sec=300):
    t0 = time.time()
    await eval_js("document.getElementById('searchBtn').click()")
    done = False
    st = None
    ticks = int(timeout_sec * 2)
    for i in range(ticks):
        await asyncio.sleep(0.5)
        st = await eval_js("document.getElementById('auditStatusText')?.innerText")
        if st in ("Optimization Complete", "No Routes Found", "Error"):
            done = True
            break
    elapsed = time.time() - t0
    return done, st, elapsed


async def run_regression():
    run_server()
    shutil.rmtree(USER_DATA_DIR, ignore_errors=True)

    proc = subprocess.Popen([
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        "--headless=new",
        f"--remote-debugging-port={CDP}",
        f"--user-data-dir={USER_DATA_DIR}",
        "--disable-gpu",
        "--no-first-run",
        f"http://127.0.0.1:{PORT}/index.html",
    ])

    try:
        ws_url = None
        for _ in range(60):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{CDP}/json", timeout=2) as resp:
                    tabs = json.loads(resp.read())
                ws_url = next((t["webSocketDebuggerUrl"] for t in tabs if t["type"] == "page"), None)
                if ws_url:
                    break
            except Exception:
                time.sleep(0.1)

        if not ws_url:
            raise RuntimeError("Could not connect to Chrome CDP.")

        async with websockets.connect(ws_url, max_size=None, ping_interval=None, ping_timeout=None) as ws:
            mid = 0

            async def send(method, params=None):
                nonlocal mid
                mid += 1
                await ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
                return mid

            async def call(method, params=None, timeout=30.0):
                req_id = await send(method, params)
                deadline = time.monotonic() + timeout
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError(f"Timed out waiting {timeout:.1f}s for CDP response to {method}")
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
                    except asyncio.TimeoutError as exc:
                        raise TimeoutError(f"Timed out waiting {timeout:.1f}s for CDP response to {method}") from exc
                    msg = json.loads(raw)
                    if msg.get("id") == req_id:
                        return msg.get("result", {})

            async def eval_js(expr):
                res = await call(
                    "Runtime.evaluate",
                    {"expression": expr, "returnByValue": True, "awaitPromise": True},
                )
                return res.get("result", {}).get("value")

            await send("Runtime.enable")
            await asyncio.sleep(2.5)

            with open("data/active_stations_cache.json", "r", encoding="utf-8") as f:
                cached_stations = json.load(f)
            await eval_js(
                f"localStorage.setItem('equinox_custom_stations', {json.dumps(json.dumps(cached_stations))});"
            )
            await eval_js("initStationData();")
            total_stations = await eval_js("ALL_STATIONS.length")
            print(f"[INIT] Loaded {total_stations} active stations into browser memory.")

            # Hook applyRouteSelectionFromPool to capture finalPool
            await eval_js("""(() => {
                window.__capturedFinalPool = null;
                if (!window.__origApplyRouteSelectionFromPool) {
                    window.__origApplyRouteSelectionFromPool = applyRouteSelectionFromPool;
                    applyRouteSelectionFromPool = function(finalPool, fastestNonStop = null) {
                        window.__capturedFinalPool = Array.isArray(finalPool) ? finalPool.slice() : [];
                        return window.__origApplyRouteSelectionFromPool(finalPool, fastestNonStop);
                    };
                }
            })()""")

            # =========================================================================
            # TEST 1: sim_1797854454112 End-to-End Verification (70-130m, +5/+10, 75/80, ±1h dep)
            # =========================================================================
            print("\n--- Test 1: sim_1797854454112 Stage 1 Free-Flow Gate End-to-End ---")
            await eval_js("""(() => {
                window.__capturedFinalPool = null;
                document.getElementById('originAddress').value = '179 S Powell Ave, Columbus, OH 43204 (West High School)';
                document.getElementById('destAddress').value = '270 Conestoga Dr, Marlton, NJ 08053';
                document.getElementById('departureDate').value = '2026-12-23';
                document.getElementById('departureTime').value = '08:00';
                document.getElementById('optimizeDepartureTime').checked = true;
                document.getElementById('speedOffset').value = '10';
                document.getElementById('optimizeSpeedOffset').checked = true;
                document.getElementById('maxSpeedCap').value = '80';
                document.getElementById('optimizeSpeedCap').checked = true;
                document.getElementById('startSocSlider').value = '100';
                document.getElementById('bufferSlider').value = '10';
                document.getElementById('targetArrivalSlider').value = '10';
                document.getElementById('minTimeSlider').value = '70';
                document.getElementById('maxTimeSlider').value = '130';
                document.getElementById('decamillaStopDuration').value = '3.0';
                document.getElementById('feedingInterval').value = '0';
                document.getElementById('feedingDuration').value = '0';
                if (typeof updatePhysicsHUD === 'function') updatePhysicsHUD();
            })()""")

            done, st, elapsed = await wait_for_search_completion(eval_js, timeout_sec=300)
            print(f"  Status: {st} in {elapsed:.2f}s")
            assert done and st == "Optimization Complete", f"Test 1 did not complete cleanly: {st}"

            t1 = await eval_js("""(() => {
                const pool = window.__capturedFinalPool || [];
                const s1 = window.lastStage1Candidates || [];
                const directDec4S1 = s1.filter(r => r && Array.isArray(r.stops) && r.stops.length === 4 && r.stops[3] && r.stops[3].is_decamilla);
                const directDec4Pool = pool.filter(r => r && Array.isArray(r.stops) && r.stops.length === 4 && r.stops[3] && r.stops[3].is_decamilla);
                const nonDirect4Pool = pool.filter(r => r && Array.isArray(r.stops) && r.stops.length === 4 && !(r.stops[3] && r.stops[3].is_decamilla));
                const bestDirectDec4 = directDec4Pool.length
                    ? directDec4Pool.reduce((a, b) => (a.total_hours <= b.total_hours ? a : b))
                    : null;
                const bestNonDirect4 = nonDirect4Pool.length
                    ? nonDirect4Pool.reduce((a, b) => (a.total_hours <= b.total_hours ? a : b))
                    : null;
                return {
                    s1_size: s1.length,
                    s1_direct_dec4_count: directDec4S1.length,
                    pool_size: pool.length,
                    pool_direct_dec4_count: directDec4Pool.length,
                    pool_nondirect4_count: nonDirect4Pool.length,
                    best_direct_dec4: bestDirectDec4,
                    best_nondirect4: bestNonDirect4,
                    x_stops: calculatedResults ? calculatedResults.x_stops : null,
                    y_stops: calculatedResults ? calculatedResults.y_stops : null,
                    fastest_x: calculatedResults ? calculatedResults.fastest_x : null,
                    fastest_y: calculatedResults ? calculatedResults.fastest_y : null,
                    timings: window.lastCalculationTimings || null,
                };
            })()""")

            print(f"  Stage 1 size: {t1['s1_size']} | direct-from-DeCamilla 4-stop in Stage 1: {t1['s1_direct_dec4_count']}")
            print(f"  finalPool size: {t1['pool_size']} | direct-from-DeCamilla 4-stop in finalPool: {t1['pool_direct_dec4_count']} | non-direct 4-stop: {t1['pool_nondirect4_count']}")
            print(f"  x_stops={t1['x_stops']}, y_stops={t1['y_stops']}")
            print(format_route_summary("best_direct_dec4", t1["best_direct_dec4"]))
            print(format_route_summary("best_nondirect4", t1["best_nondirect4"]))
            print(format_route_summary("fastest_x", t1["fastest_x"]))
            print(format_route_summary("fastest_y", t1["fastest_y"]))
            if t1["timings"]:
                print(f"  timings: total={t1['timings'].get('total_sec')}s stages={json.dumps({k: v.get('sec') for k, v in (t1['timings'].get('stages') or {}).items()})}")

            assert t1["s1_direct_dec4_count"] > 0, (
                f"Expected direct-from-DeCamilla 4-stop candidates in Stage 1, got 0!"
            )
            assert t1["pool_direct_dec4_count"] > 0, (
                f"Expected direct-from-DeCamilla 4-stop candidates in finalPool, got 0! "
                f"(Stage 1 count was {t1['s1_direct_dec4_count']})"
            )

            fx = t1["fastest_x"]
            fy = t1["fastest_y"]
            bd4 = t1["best_direct_dec4"]
            bn4 = t1["best_nondirect4"]
            assert fx is not None, "Missing calculatedResults.fastest_x"
            assert fy is not None, "Missing calculatedResults.fastest_y"
            assert bd4 is not None, "Missing best_direct_dec4"
            if bn4 is not None:
                assert float(bd4["total_hours"]) < float(bn4["total_hours"]), (
                    f"Expected best direct-from-DeCamilla 4-stop ({bd4['total_hours']:.3f}h) to beat "
                    f"best non-direct 4-stop ({bn4['total_hours']:.3f}h)"
                )
            assert_leg_cap("fastest_x", fx, max_leg_mins=130.0, tol=0.5)
            assert_leg_cap("fastest_y", fy, max_leg_mins=130.0, tol=0.5)
            assert_leg_cap("best_direct_dec4", bd4, max_leg_mins=130.0, tol=0.5)
            print("  PASS: Test 1 passed all assertions.")

            # =========================================================================
            # TEST 2: Stage 2 Real-Clock max_leg_mins Enforcement (Negative Test)
            # =========================================================================
            print("\n--- Test 2: Stage 2 Real-Clock max_leg_mins Enforcement (max=110m) ---")
            await eval_js("""(() => {
                window.__capturedFinalPool = null;
                document.getElementById('originAddress').value = '179 S Powell Ave, Columbus, OH 43204 (West High School)';
                document.getElementById('destAddress').value = '270 Conestoga Dr, Marlton, NJ 08053';
                document.getElementById('departureDate').value = '2026-12-23';
                document.getElementById('departureTime').value = '08:00';
                document.getElementById('optimizeDepartureTime').checked = false;
                document.getElementById('speedOffset').value = '10';
                document.getElementById('optimizeSpeedOffset').checked = false;
                document.getElementById('maxSpeedCap').value = '80';
                document.getElementById('optimizeSpeedCap').checked = false;
                document.getElementById('startSocSlider').value = '100';
                document.getElementById('bufferSlider').value = '10';
                document.getElementById('targetArrivalSlider').value = '10';
                document.getElementById('minTimeSlider').value = '70';
                document.getElementById('maxTimeSlider').value = '110';
                document.getElementById('decamillaStopDuration').value = '3.0';
                document.getElementById('feedingInterval').value = '0';
                document.getElementById('feedingDuration').value = '0';
                if (typeof updatePhysicsHUD === 'function') updatePhysicsHUD();
            })()""")

            done2, st2, elapsed2 = await wait_for_search_completion(eval_js, timeout_sec=300)
            print(f"  Status: {st2} in {elapsed2:.2f}s")
            assert done2 and st2 == "Optimization Complete", f"Test 2 did not complete cleanly: {st2}"

            t2 = await eval_js("""(() => {
                const pool = window.__capturedFinalPool || [];
                const violations = [];
                const directDec = [];
                for (let i = 0; i < pool.length; i++) {
                    const r = pool[i];
                    if (!r || !Array.isArray(r.stops)) continue;
                    if (r.stops.length > 0 && r.stops[r.stops.length - 1] && r.stops[r.stops.length - 1].is_decamilla) {
                        directDec.push({ stops: r.stops.length, total_hours: r.total_hours, final_leg_hrs: r.final_leg_hrs });
                    }
                    for (let j = 0; j < r.stops.length; j++) {
                        const s = r.stops[j];
                        const lm = (s.leg_drive_hrs != null) ? (s.leg_drive_hrs * 60.0) : (s.leg_drive_mins || 0);
                        if (lm > 110.5) {
                            violations.push({ poolIdx: i, leg: j, mins: lm, name: (s.station && s.station.name) || s.name });
                        }
                    }
                    if (r.stops.length > 0) {
                        const fm = (r.final_leg_hrs != null) ? (r.final_leg_hrs * 60.0) : (r.final_leg_mins || 0);
                        if (fm > 110.5) {
                            violations.push({ poolIdx: i, leg: 'final', mins: fm, name: 'Destination' });
                        }
                    }
                }
                return {
                    pool_size: pool.length,
                    violation_count: violations.length,
                    violations: violations.slice(0, 5),
                    direct_dec_count: directDec.length,
                    direct_dec_sample: directDec.slice(0, 3),
                };
            })()""")

            print(f"  finalPool size: {t2['pool_size']} | leg violations (>110.5m): {t2['violation_count']} | direct-from-DeCamilla: {t2['direct_dec_count']}")
            if t2["violations"]:
                print(f"  sample violations: {t2['violations']}")
            if t2["direct_dec_sample"]:
                print(f"  sample direct-from-DeCamilla: {t2['direct_dec_sample']}")

            assert t2["pool_size"] > 0, "Expected non-empty finalPool for max_leg_mins=110"
            assert t2["violation_count"] == 0, f"Found Stage 2 max_leg_mins violations: {t2['violations']}"
            assert t2["direct_dec_count"] == 0, (
                f"Expected 0 direct-from-DeCamilla routes at max_leg_mins=110, got {t2['direct_dec_count']}"
            )
            print("  PASS: Test 2 passed all assertions.")

            print("\n======================================================================")
            print(">>> ALL STAGE 1 FREE-FLOW GATE & STAGE 2 EXACT CAP TESTS PASSED! <<<")
            print("======================================================================")

    finally:
        proc.terminate()


if __name__ == "__main__":
    asyncio.run(run_regression())
