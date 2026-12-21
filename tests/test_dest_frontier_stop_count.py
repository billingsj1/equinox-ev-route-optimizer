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

PORT = 8796
CDP = 9296
USER_DATA_DIR = r"C:\temp\chrome_dest_frontier_96"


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
    return (
        f"  {label}: {route.get('total_hours', 0):.3f}h | ${route.get('total_cost', 0):.2f} | "
        f"{len(stops)} stops | direct_from_decamilla={direct_dec} | "
        f"dep={route.get('departure_clock', 'N/A')} | +{route.get('speed_offset')}mph cap {route.get('max_speed_cap')}\n"
        f"    stops: {' -> '.join(stop_names)}"
    )


def assert_soc_bounds(label, route, buffer_pct=10.0, target_pct=10.0):
    stops = route.get("stops", [])
    for idx, stop in enumerate(stops):
        arr_soc = stop.get("arr_soc")
        if arr_soc is None:
            continue
        arr_pct = float(arr_soc)
        stop_name = (stop.get("station") or {}).get("name") or stop.get("name") or "?"
        assert arr_pct >= (buffer_pct - 0.5), (
            f"{label} stop #{idx + 1} ({stop_name}) arr_soc={arr_pct:.2f}% < buffer {buffer_pct:.1f}%"
        )
    final_soc = route.get("final_soc")
    if final_soc is not None:
        final_pct = float(final_soc)
        assert final_pct >= (target_pct - 2.0), (
            f"{label} final_soc={final_pct:.2f}% < target {target_pct:.1f}% - 2.0%"
        )
        assert final_pct >= (buffer_pct - 2.0), (
            f"{label} final_soc={final_pct:.2f}% < buffer {buffer_pct:.1f}% - 2.0%"
        )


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

            # Seed active stations cache
            with open("data/active_stations_cache.json", "r", encoding="utf-8") as f:
                cached_stations = json.load(f)
            await eval_js(
                f"localStorage.setItem('equinox_custom_stations', {json.dumps(json.dumps(cached_stations))});"
            )
            await eval_js("initStationData();")
            total_stations = await eval_js("ALL_STATIONS.length")
            print(f"[INIT] Loaded {total_stations} active stations into browser memory.")

            # =========================================================================
            # TEST 2: Stage 1 destFrontier 3D Dominance Invariant Check
            # =========================================================================
            print("\n--- Test 2: Stage 1 destFrontier 3D Dominance Invariant ---")
            with open("index.html", "r", encoding="utf-8") as f:
                html_src = f.read()
            fn_start = html_src.find("function executeCorridorTreeSearch(")
            assert fn_start != -1, "Could not locate executeCorridorTreeSearch in index.html"
            fn_slice = html_src[fn_start:fn_start + 60000]
            src_check = {
                "hasLbStopsCheck": "df.stopsCount <= curr.stopsCount && df.total_hours <= (lbTotalTime + EPS) && df.total_cost <= (lbTotalCost + EPS)" in fn_slice,
                "hasDomStopsCheck": "df.stopsCount <= curr.stopsCount && df.total_hours <= (total_time + EPS) && df.total_cost <= (total_cost + EPS)" in fn_slice,
                "hasEvictStopsCheck": "!(curr.stopsCount <= df.stopsCount && total_time <= (df.total_hours + EPS) && total_cost <= (df.total_cost + EPS))" in fn_slice,
                "hasPushStopsCount": "stopsCount: curr.stopsCount," in fn_slice,
            }
            print(f"  Source assertions: {src_check}")
            for k, v in src_check.items():
                assert v is True, f"executeCorridorTreeSearch missing required 3D dominance check: {k}"

            sim_check = await eval_js("""(() => {
                const EPS = 1e-9;
                function isPrunedByDest(destFrontier, stopsCount, lbTotalTime, lbTotalCost) {
                    for (let i = 0; i < destFrontier.length; i++) {
                        const df = destFrontier[i];
                        if (df.stopsCount <= stopsCount && df.total_hours <= (lbTotalTime + EPS) && df.total_cost <= (lbTotalCost + EPS)) {
                            return true;
                        }
                    }
                    return false;
                }
                function insertDest(destFrontier, entry) {
                    for (let i = 0; i < destFrontier.length; i++) {
                        const df = destFrontier[i];
                        if (df.stopsCount <= entry.stopsCount && df.total_hours <= (entry.total_hours + EPS) && df.total_cost <= (entry.total_cost + EPS)) {
                            return false;
                        }
                    }
                    let writeIdx = 0;
                    for (let i = 0; i < destFrontier.length; i++) {
                        const df = destFrontier[i];
                        if (!(entry.stopsCount <= df.stopsCount && entry.total_hours <= (df.total_hours + EPS) && entry.total_cost <= (df.total_cost + EPS))) {
                            destFrontier[writeIdx++] = df;
                        }
                    }
                    destFrontier.length = writeIdx;
                    destFrontier.push(entry);
                    return true;
                }

                // Case A: 4-stop enters first; faster & cheaper 5-stop must NOT evict it
                const fA = [];
                insertDest(fA, { id: '4s', stopsCount: 4, total_hours: 12.6, total_cost: 62.0 });
                const fiveInserted = insertDest(fA, { id: '5s', stopsCount: 5, total_hours: 12.4, total_cost: 56.0 });
                const fourSurvivesA = fA.some(x => x.id === '4s');
                const fiveSurvivesA = fA.some(x => x.id === '5s');

                // Case B: 5-stop enters first; slower & pricier 4-stop must NOT be pruned or blocked
                const fB = [];
                insertDest(fB, { id: '5s', stopsCount: 5, total_hours: 12.4, total_cost: 56.0 });
                const fourPrunedByFive = isPrunedByDest(fB, 4, 12.6, 62.0);
                const fourInsertedAfterFive = insertDest(fB, { id: '4s', stopsCount: 4, total_hours: 12.6, total_cost: 62.0 });

                // Case C: 5-stop enters first; faster & cheaper 4-stop MUST evict the 5-stop
                const fC = [];
                insertDest(fC, { id: '5s', stopsCount: 5, total_hours: 12.8, total_cost: 65.0 });
                const betterFourInserted = insertDest(fC, { id: '4s_better', stopsCount: 4, total_hours: 12.5, total_cost: 58.0 });
                const fiveEvictedByBetterFour = !fC.some(x => x.id === '5s') && fC.some(x => x.id === '4s_better');

                // Case D: Equal stop count dominance works like 2D (total_hours, total_cost)
                const fD = [];
                insertDest(fD, { id: '4s_best', stopsCount: 4, total_hours: 12.5, total_cost: 58.0 });
                const worseFourBlocked = !insertDest(fD, { id: '4s_worse', stopsCount: 4, total_hours: 12.7, total_cost: 60.0 });
                const worseFourPruned = isPrunedByDest(fD, 4, 12.7, 60.0);

                return {
                    fiveInserted,
                    fourSurvivesA,
                    fiveSurvivesA,
                    fourPrunedByFive,
                    fourInsertedAfterFive,
                    betterFourInserted,
                    fiveEvictedByBetterFour,
                    worseFourBlocked,
                    worseFourPruned,
                };
            })()""")
            print(f"  3D dominance simulation: {sim_check}")
            assert sim_check["fiveInserted"] is True
            assert sim_check["fourSurvivesA"] is True, "5-stop evicted 4-stop from destFrontier!"
            assert sim_check["fiveSurvivesA"] is True
            assert sim_check["fourPrunedByFive"] is False, "5-stop pruned 4-stop lower bound!"
            assert sim_check["fourInsertedAfterFive"] is True, "5-stop blocked 4-stop insertion!"
            assert sim_check["betterFourInserted"] is True
            assert sim_check["fiveEvictedByBetterFour"] is True, "Faster/cheaper 4-stop failed to evict 5-stop!"
            assert sim_check["worseFourBlocked"] is True, "Equal-stop dominance failed to block worse 4-stop!"
            assert sim_check["worseFourPruned"] is True, "Equal-stop dominance failed to prune worse 4-stop!"
            print("  PASS: destFrontier 3D dominance invariants hold.")

            # =========================================================================
            # TEST 1: Exact sim_1797854454112 End-to-End Reproduction
            # =========================================================================
            print("\n--- Test 1: sim_1797854454112 End-to-End Reproduction ---")
            await eval_js("""(() => {
                window.__capturedFinalPool = null;
                if (!window.__origApplyRouteSelectionFromPool) {
                    window.__origApplyRouteSelectionFromPool = applyRouteSelectionFromPool;
                    applyRouteSelectionFromPool = function(finalPool, fastestNonStop = null) {
                        window.__capturedFinalPool = Array.isArray(finalPool) ? finalPool.slice() : [];
                        return window.__origApplyRouteSelectionFromPool(finalPool, fastestNonStop);
                    };
                }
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
                document.getElementById('maxTimeSlider').value = '150';
                document.getElementById('decamillaStopDuration').value = '3';
                document.getElementById('feedingInterval').value = '0';
                document.getElementById('feedingDuration').value = '0';
                if (typeof updatePhysicsHUD === 'function') updatePhysicsHUD();
            })()""")

            t0 = time.time()
            await eval_js("document.getElementById('searchBtn').click()")
            done = False
            st = None
            for _ in range(480):  # up to 240s
                await asyncio.sleep(0.5)
                st = await eval_js("document.getElementById('auditStatusText')?.innerText")
                if st in ("Optimization Complete", "No Routes Found", "Error"):
                    done = True
                    break
            elapsed = time.time() - t0
            print(f"  Status: {st} in {elapsed:.2f}s")
            assert done and st == "Optimization Complete", f"Simulation did not complete cleanly: {st}"

            summary = await eval_js("""(() => {
                const s1 = window.lastStage1Candidates || [];
                const pool = window.__capturedFinalPool || [];
                const xStops = calculatedResults ? calculatedResults.x_stops : null;
                const yStops = calculatedResults ? calculatedResults.y_stops : null;
                const s1DirectDecX = s1.filter(r => r && Array.isArray(r.stops) && r.stops.length === xStops && r.stops[xStops - 1] && r.stops[xStops - 1].is_decamilla);
                const poolDirectDecX = pool.filter(r => r && Array.isArray(r.stops) && r.stops.length === xStops && r.stops[xStops - 1] && r.stops[xStops - 1].is_decamilla);
                const s1AllX = s1.filter(r => r && Array.isArray(r.stops) && r.stops.length === xStops);
                const s1AllY = s1.filter(r => r && Array.isArray(r.stops) && r.stops.length === yStops);
                const poolAllX = pool.filter(r => r && Array.isArray(r.stops) && r.stops.length === xStops);
                const poolAllY = pool.filter(r => r && Array.isArray(r.stops) && r.stops.length === yStops);
                return {
                    s1_size: s1.length,
                    s1_count_x: s1AllX.length,
                    s1_count_y: s1AllY.length,
                    s1_direct_decamilla_x_count: s1DirectDecX.length,
                    pool_size: pool.length,
                    count_x_stop: poolAllX.length,
                    count_y_stop: poolAllY.length,
                    direct_decamilla_x_count: poolDirectDecX.length,
                    x_stops: xStops,
                    y_stops: yStops,
                    fastest_x: calculatedResults ? calculatedResults.fastest_x : null,
                    fastest_y: calculatedResults ? calculatedResults.fastest_y : null,
                };
            })()""")

            x_stops = summary["x_stops"]
            y_stops = summary["y_stops"]
            print(f"  Stage 1 size: {summary['s1_size']} ({x_stops}-stop: {summary['s1_count_x']}, {y_stops}-stop: {summary['s1_count_y']})")
            print(f"  Direct-from-DeCamilla {x_stops}-stop candidates in Stage 1: {summary['s1_direct_decamilla_x_count']}")
            print(f"  finalPool size: {summary['pool_size']} ({x_stops}-stop: {summary['count_x_stop']}, {y_stops}-stop: {summary['count_y_stop']})")
            print(f"  Direct-from-DeCamilla {x_stops}-stop candidates in finalPool: {summary['direct_decamilla_x_count']}")
            print(f"  x_stops={x_stops}, y_stops={y_stops}")
            print(format_route_summary(f"fastest_x ({x_stops}-stop)", summary["fastest_x"]))
            print(format_route_summary(f"fastest_y ({y_stops}-stop)", summary["fastest_y"]))

            assert isinstance(x_stops, int) and isinstance(y_stops, int) and x_stops < y_stops, (
                f"Expected integer x_stops < y_stops, got x_stops={x_stops}, y_stops={y_stops}"
            )
            assert x_stops == 3, f"Expected x_stops === 3, got {x_stops}"
            assert y_stops == 4, f"Expected y_stops === 4, got {y_stops}"
            assert summary["s1_direct_decamilla_x_count"] > 0, (
                f"Expected direct-from-DeCamilla {x_stops}-stop candidates in Stage 1, got 0!"
            )
            assert summary["direct_decamilla_x_count"] > 0, (
                f"Expected direct-from-DeCamilla {x_stops}-stop candidates in finalPool, got 0!"
            )

            fx = summary["fastest_x"]
            fy = summary["fastest_y"]
            assert fx is not None and len(fx.get("stops", [])) == x_stops, f"Missing or invalid fastest_x {x_stops}-stop route"
            assert bool(fx["stops"][-1].get("is_decamilla")), (
                f"Expected fastest_x ({x_stops}-stop) to go direct from DeCamilla without an extra post-DeCamilla stop!"
            )
            assert fy is not None and len(fy.get("stops", [])) == y_stops, f"Missing or invalid fastest_y {y_stops}-stop route"

            assert_soc_bounds("fastest_x", fx, buffer_pct=10.0, target_pct=10.0)
            assert_soc_bounds("fastest_y", fy, buffer_pct=10.0, target_pct=10.0)

            print("\n================================================================")
            print(">>> ALL destFrontier 3D PARETO REGRESSION TESTS PASSED 100%! <<<")
            print("================================================================")

    finally:
        proc.terminate()


if __name__ == "__main__":
    asyncio.run(run_regression())
