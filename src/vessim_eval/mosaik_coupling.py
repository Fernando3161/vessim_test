"""Run edge data center study simulators inside a Vessim environment (E07).

Vessim's optional mosaik backend exposes the mosaik ``World``. Here the *unmodified* edge study
simulators (job queue, scheduler/controller, servers, building, cooling chain) supply the site
demand, while Vessim supplies PV, battery, dispatch, grid connection and recording::

    JobQueue -> Controller -> Hardware -> CRAH -> chiller, pumps      (edge study, kW or W)
                    ^             |          |          |
                    |             +----- power (W, negative) ----> Vessim microgrid
                    |                                                   |
                    +---- state of charge, PV power, grid import <------+   (time-shifted)
                    +---- battery set-point --> SetpointBridge --> Vessim dispatch policy

Vessim microgrids accept one mosaik input only (``power``, W, generation positive) and publish
nested state dictionaries; unit, sign and structure conversions are ``transform`` functions on
the connections. The battery set-point has no mosaik input, so :class:`SetpointBridge` writes
it into the dispatch policy object in-process.
"""

from __future__ import annotations

import contextlib
import functools
import importlib
import io
import json
import subprocess
import sys
import time
import warnings
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Optional
from unittest import mock

import mosaik_api_v3
import pandas as pd
import vessim as vs

from vessim_eval import DATA_DIR, RESULTS_DIR
from vessim_eval.edge_reference import EDGE_DIR, EDGE_PYTHON, load_reference, scenario_config
from vessim_eval.scenarios import BatteryParams, _trace_w, make_battery
from vessim_eval.vessim_models import SetpointPolicy

SITE = "site"
EDGE_STEP_S = 900   # physical step of the edge study

# Edge simulators used by scenario S1.2 (same names as ``SIM_CONFIG`` in ``scenario.py``).
EDGE_SIMULATORS = {
    "JobQueue": "simulators.job_queue:JobQueueSim",
    "Controller": "simulators.controller:ControllerSim",
    "Hardware": "simulators.hardware:HardwareSim",
    "Building": "simulators.building:BuildingSim",
    "CRAH": "simulators.cooling_crah:CRAHSim",
    "TrimChiller": "simulators.cooling_chiller:TrimChillerSim",
    "PumpDC": "simulators.pump_dc:PumpDCSim",
    "PumpChillerEvap": "simulators.pump_chiller_evap:PumpChillerEvapSim",
    "WaterTempStateHolder": "simulators.water_temp_state:WaterTempStateSim",
}


def in_worker_thread(func: Callable) -> Callable:
    """Run ``func`` in its own thread.

    mosaik drives an asyncio event loop itself, which fails in Jupyter because the kernel's main
    thread already runs one ("Cannot run the event loop while another loop is running").
    """
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        with ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(func, *args, **kwargs).result()
    return wrapper


def edge_sim_config(separate_process: Iterable[str] = ()) -> dict:
    """mosaik ``sim_config`` for the edge simulators.

    Simulators named in ``separate_process`` run as their own process in the edge study's
    Python 3.12 environment; the others are imported into this interpreter.
    """
    remote = set(separate_process)
    if str(EDGE_DIR) not in sys.path:
        sys.path.append(str(EDGE_DIR))   # makes the edge package ``simulators`` importable
    return {
        name: ({"cmd": f'"{EDGE_PYTHON.as_posix()}" -m {target.split(":")[0]} %(addr)s',
                "cwd": str(EDGE_DIR), "posix": True} if name in remote else {"python": target})
        for name, target in EDGE_SIMULATORS.items()
    }


def edge_import_check() -> pd.DataFrame:
    """Which edge simulator modules import unmodified in this environment, and why not."""
    edge_sim_config()
    rows = {}
    for path in sorted((EDGE_DIR / "simulators").glob("[!_]*.py")):
        try:
            importlib.import_module(f"simulators.{path.stem}")
            rows[path.stem] = ""
        except ImportError as exc:
            rows[path.stem] = str(exc)
    return pd.Series(rows, name="Missing").to_frame()


def environment_versions(packages=("vessim", "mosaik", "mosaik-api-v3", "numpy", "pandas")) -> pd.DataFrame:
    """Python and package versions of this environment and of the edge study's environment."""
    code = ("import importlib.metadata as m, json, platform\n"
            "def v(p):\n try: return m.version(p)\n except m.PackageNotFoundError: return 'not installed'\n"
            f"print(json.dumps({{'Python': platform.python_version(), **{{p: v(p) for p in {packages!r}}}}}))")
    envs = {"This repository (.venv)": sys.executable, "Edge study (.venv-edge)": str(EDGE_PYTHON)}
    return pd.DataFrame({name: json.loads(subprocess.run([exe, "-c", code], capture_output=True, text=True,
                                                         check=True).stdout) for name, exe in envs.items()})


# --------------------------------------------------------------------------------------
# Small helper simulators
# --------------------------------------------------------------------------------------


class SignalReplay(mosaik_api_v3.Simulator):
    """Time-based replay of recorded values: ``signals[attr]`` holds one value per step.

    Replaces the edge weather, market and PV simulators (which need network access) and
    serves as the minimal stub data center (``attr = "e_el_demand"``).
    """

    def __init__(self):
        super().__init__({"type": "time-based", "models": {
            "Replay": {"public": True, "params": ["signals"], "attrs": [], "any_inputs": False}}})
        self.signals: dict[str, list] = {}

    def init(self, sid, time_resolution=1.0, step_size=EDGE_STEP_S, attrs=()):
        self.step_size = step_size
        self.meta["models"]["Replay"]["attrs"] = list(attrs)
        return self.meta

    def create(self, num, model, signals):
        self.signals = signals
        return [{"eid": "replay", "type": model}]

    def step(self, time, inputs, max_advance):
        self.k = time // self.step_size
        return time + self.step_size

    def get_data(self, outputs):
        return {eid: {a: self.signals[a][self.k] for a in attrs} for eid, attrs in outputs.items()}


class SetpointBridge(mosaik_api_v3.Simulator):
    """Write a battery set-point (kW, edge sign: + = discharge) into a ``SetpointPolicy``.

    Needed because Vessim's mosaik entity accepts ``power`` only. The zero ``power`` output is
    connected to the microgrid so that mosaik steps the bridge before Vessim dispatches.
    """

    def __init__(self):
        super().__init__({"type": "time-based", "models": {
            "Bridge": {"public": True, "params": [], "attrs": ["setpoint_kw", "power"]}}})

    def init(self, sid, time_resolution=1.0, policy=None, storage="battery", step_size=EDGE_STEP_S):
        self.policy, self.storage, self.step_size = policy, storage, step_size
        return self.meta

    def create(self, num, model):
        return [{"eid": "bridge", "type": model}]

    def step(self, time, inputs, max_advance):
        value = next(iter(inputs["bridge"]["setpoint_kw"].values()))
        self.policy.setpoints[self.storage] = -1e3 * value   # Vessim: W, + = charging
        return time + self.step_size

    def get_data(self, outputs):
        return {eid: {"power": 0.0} for eid in outputs}


class Probe(mosaik_api_v3.Simulator):
    """Event-based logger: one row of ``{attribute: value}`` per time with new data.

    Needed because Vessim's recorder stores only the sum of all external power inputs.
    """

    def __init__(self):
        super().__init__({"type": "event-based", "models": {
            "Probe": {"public": True, "params": [], "attrs": [], "any_inputs": True}}})

    def init(self, sid, time_resolution=1.0, log=None):
        self.log = log
        return self.meta

    def create(self, num, model):
        return [{"eid": "probe", "type": model}]

    def step(self, time, inputs, max_advance):
        row = self.log.setdefault(time, {})
        for attr, sources in inputs.get("probe", {}).items():
            row[attr] = next(iter(sources.values()))
        return None

    def get_data(self, outputs):
        return {}


class EventDemand(mosaik_api_v3.Simulator):
    """Event-based demand source (W): 5 kW from 0 s, 6 kW from 1 800 s (coupling check only)."""

    def __init__(self):
        super().__init__({"type": "event-based", "models": {
            "Source": {"public": True, "params": [], "attrs": ["power"]}}})

    def create(self, num, model):
        return [{"eid": "source", "type": model}]

    def step(self, time, inputs, max_advance):
        self.power_w = -5e3 if time < 1800 else -6e3
        return 1800 if time < 1800 else None

    def get_data(self, outputs):
        return {"source": {"power": self.power_w}}


HELPER_SIMULATORS = {name: {"python": f"vessim_eval.mosaik_coupling:{name}"}
                     for name in ("SignalReplay", "SetpointBridge", "Probe", "EventDemand")}


# --------------------------------------------------------------------------------------
# Connection transforms: edge study units and structure <-> Vessim
# --------------------------------------------------------------------------------------


def kw_demand_to_w(value: float) -> float:
    """Edge demand in kW (positive) -> Vessim external power in W (negative)."""
    return -1e3 * value


def w_demand_to_w(value: float) -> float:
    """Edge cooling-chain demand in W (positive) -> Vessim external power (negative)."""
    return -value


def grid_import_kw(p_grid: float) -> float:
    """Vessim ``p_grid`` (W, + = export) -> edge grid demand (kW, import only)."""
    return max(0.0, -p_grid / 1e3)


def battery_soc(dispatch_states: dict) -> float:
    return dispatch_states["battery"]["soc"]


def pv_power_kw(actor_states: dict) -> float:
    return actor_states["pv"]["power"] / 1e3


# --------------------------------------------------------------------------------------
# Coupled site
# --------------------------------------------------------------------------------------


def load_signals(csv: str = "e07_edge_s1_2_signals_15min.csv", pv_scale: float = 1.0) -> dict:
    """Exogenous edge signals as ``{attribute: [value per 15-min step]}`` (PV scaled linearly)."""
    df = pd.read_csv(DATA_DIR / csv)
    pv_fc = df.filter(like="pv_fc_") * pv_scale
    return {
        "t_air_deg_celsius": df.t_air_c.tolist(),
        "e_el_out": (df.pv_kw * pv_scale).tolist(),
        # empty until the first forecast has reached the edge PV simulator
        "forecast_e_el_out": [[] if pd.isna(row[0]) else list(row)
                              for row in pv_fc.to_numpy().tolist()],
        "feed_in_tariff_eur_ct_per_kwh": df.pv_tariff_ct.tolist(),
        "electricity_price": df.price_eur_per_kwh.tolist(),
        "forecast_electricity_price": df.filter(like="price_fc_").to_numpy().tolist(),
    }


def extract_job_releases(results: dict[str, Path], out_csv: Path) -> pd.DataFrame:
    """Job start times decided by the edge scheduler, one column (s) per edge results folder."""
    cols = {}
    for name, folder in results.items():
        jobs = pd.read_csv(Path(folder) / "jobs_results.csv")
        out = jobs[jobs.event_type.str.startswith("job_out")]
        cols[name] = out.drop_duplicates("job_id").set_index("job_id").time
    df = pd.DataFrame(cols).sort_index().astype("Int64")
    df.to_csv(out_csv, lineterminator="\n")
    return df


def replay_scheduler(releases: pd.Series):
    """Context manager: the edge controller uses recorded start times instead of its solver.

    The greedy slot search takes about 160 s per simulated day (E00). Replacing only the solver
    call keeps everything else of the original controller in the loop: job queue, waiting jobs,
    wake-ups, dispatch, battery rule. Works only while the controller runs in this process.
    """
    starts = releases.dropna().astype(int).to_dict()

    def recorded_schedule(pending_jobs, **_):
        never = 10 ** 9   # jobs the edge run had not started by the end of the day
        return {j["id"]: starts.get(j["id"], never) for j in pending_jobs}, {}, {}, *[None] * 5, 0.0

    edge_sim_config()   # makes ``simulators`` importable
    return mock.patch("simulators.controller.solve_job_scheduling_greedy", recorded_schedule)


@dataclass
class CoupledRun:
    """Result of a coupled run (kW; grid + = import, battery + = discharge)."""

    ts: pd.DataFrame                  # Vessim recorder output on the Vessim step
    events: pd.DataFrame              # probe: edge simulator outputs at every event
    job_starts: pd.Series             # job id -> start time (s)
    metrics: dict                     # Vessim's own recorder metrics of the microgrid
    setup_s: float
    run_s: float
    steps: int
    soc_end: float
    extra: dict = field(default_factory=dict)


def _standardize(rec: vs.Recorder) -> pd.DataFrame:
    df = rec.to_df().xs(SITE, level="microgrid")
    out = pd.DataFrame(index=pd.DatetimeIndex(df.index, name="time"))
    out["grid_kw"] = -df["p_grid"].to_numpy() / 1e3
    out["pv_kw"] = (df["actor_states.pv.power"].to_numpy() / 1e3 if "actor_states.pv.power" in df
                    else 0.0)
    out["demand_kw"] = out["pv_kw"] - df["p_delta"].to_numpy() / 1e3   # external power is not itemised
    if "dispatch_states.battery.soc" in df:
        out["battery_kw"] = -df["dispatch_states.battery.current_power"].to_numpy() / 1e3
        out["soc"] = df["dispatch_states.battery.soc"].to_numpy()
    return out


@in_worker_thread
def run_hybrid(scenario: str = "s1_2_battery_pv_large", pv_scale: float = 1.0,
               vessim_step_s: int = EDGE_STEP_S, horizon_s: int = 86_400,
               separate_process: Iterable[str] = (), releases: Optional[pd.Series] = None,
               out_dir: Path = RESULTS_DIR / "E07") -> CoupledRun:
    """Couple the edge workload, scheduler, servers, building and cooling to a Vessim site.

    ``vessim_step_s`` sets the step of the Vessim microgrid and the set-point bridge; the edge
    simulators keep their own 15-min (and event-based) steps. ``releases`` (recorded job
    start times, s) bypasses the slow job solver, see :func:`replay_scheduler`; without it the
    edge controller runs unmodified.
    """
    t0 = time.perf_counter()
    cfg_path = EDGE_DIR / "config" / "scenarios" / scenario / "simulation_config.json"
    cfg = scenario_config(scenario)
    start, dc = cfg["simulation"]["start_datetime"], cfg["data_centers"][0]
    dc_id, hw = dc["id"], dc["hardware"]
    battery = BatteryParams.from_edge_config(dc["battery_config"])
    signals = load_signals(pv_scale=pv_scale)
    out_dir.mkdir(parents=True, exist_ok=True)
    policy, log = SetpointPolicy(("battery",)), {}

    env = vs.Environment(start, step_size=vessim_step_s, backend="mosaik",
                         sim_config={**edge_sim_config(separate_process), **HELPER_SIMULATORS})
    with env, contextlib.redirect_stdout(io.StringIO()):   # edge simulators print on finalize
        w = env.world
        # -- simulators and entities (parameters as in the edge study's scenario.py) --------
        phys = {"step_size": EDGE_STEP_S}
        queue = w.start("JobQueue").JobQueue.create(
            1, jobs_file=str(EDGE_DIR / dc["jobs_file"]), origin_dc=dc_id, duration_s=horizon_s)[0]
        ctrl = w.start("Controller", data_centers_config_file=str(cfg_path), **phys).Controller.create(
            1, flexibility_output_file=str(out_dir / "flexibility_results.csv"))[0]
        servers = w.start("Hardware", **phys).Hardware.create(
            1, **{k: hw[k] for k in ("pool_settings", "base_load", "p_peak_w_per_cpu",
                                     "p_idle_perc_of_peak")})[0]
        building = w.start("Building", **phys).Building.create(
            1, start_date=start, **dc["building_config"])[0]
        crah = w.start("CRAH", **phys).CRAH.create(1, config_data={})[0]
        chiller = w.start("TrimChiller", **phys).TrimChiller.create(
            1, config_data={"initial_u_chiller_0_1": 1.0})[0]
        pump_dc = w.start("PumpDC", **phys).PumpDC.create(1, config_data={})[0]
        pump_evap = w.start("PumpChillerEvap", **phys).PumpChillerEvap.create(1, config_data={})[0]
        water = w.start("WaterTempStateHolder", **phys).WaterTempState.create(1, config_data={})[0]
        replay = w.start("SignalReplay", attrs=list(signals), **phys).Replay(signals=signals)
        bridge = w.start("SetpointBridge", policy=policy, step_size=vessim_step_s).Bridge()
        probe = w.start("Probe", log=log).Probe()

        pv = pd.Series(signals["e_el_out"],
                       index=pd.date_range(start, periods=len(signals["e_el_out"]), freq="15min"))
        env.add_microgrid(name=SITE, actors=[vs.Producer("pv", signal=_trace_w(pv))],
                          dispatchables=[make_battery("losses", battery), vs.GridConnection()],
                          policy=policy)
        rec = env.add_controller(vs.Recorder())
        env.prepare()
        grid = env.entities[SITE]

        # -- edge-internal connections (copied from _connect_site_physics, heat mode none) ---
        route = f"job_out_{dc_id}__{dc_id}"
        w.connect(queue, ctrl, ("job_out", f"job_in_{dc_id}"))
        w.connect(ctrl, servers, (route, "job_in"))
        w.connect(servers, crah, "Q_it_w")
        w.connect(crah, chiller, ("Q_removed_w", "Q_residual_w"), ("T_water_out_c", "T_water_in_c"),
                  "m_dot_water_dc_kg_s")
        w.connect(replay, chiller, ("t_air_deg_celsius", "T_amb_c"))
        w.connect(chiller, water, ("T_water_out_c", "T_water_supply_in_c"), time_shifted=True,
                  initial_data={"T_water_out_c": 15.0})
        w.connect(water, crah, ("T_water_supply_c", "T_water_in_c"))
        w.connect(crah, pump_dc, "V_dot_water_dc_m3_s")
        w.connect(crah, pump_evap, "V_dot_water_dc_m3_s")
        w.connect(replay, building, "t_air_deg_celsius")

        # -- edge -> controller measurements, one step late as in scenario.py -----------------
        def late(src, pair, initial, transform: Callable[[Any], Any] = lambda x: x):
            w.connect(src, ctrl, pair, time_shifted=True, initial_data={pair[0]: initial},
                      transform=transform)

        late(servers, ("utilization", f"utilization_{dc_id}"), 0.0)
        late(building, ("e_el_demand", "building_e_el_demand"), 0.0)
        late(replay, ("forecast_e_el_out", "forecast_pv_power"), [])
        late(replay, ("feed_in_tariff_eur_ct_per_kwh", "pv_feed_in_tariff"), 0.0)
        late(replay, ("electricity_price", "electricity_price"), 0.0)
        late(replay, ("forecast_electricity_price", "forecast_electricity_price"), [])

        # -- edge -> Vessim: electrical demand -----------------------------------------------
        demand = {"it_kw": (servers, "e_el_demand", 1.0), "building_kw": (building, "e_el_demand", 1.0),
                  "fan_kw": (crah, "P_fan_w", 1e-3), "chiller_kw": (chiller, "P_chiller_w", 1e-3),
                  "pump_dc_kw": (pump_dc, "P_pump_dc_w", 1e-3),
                  "pump_evap_kw": (pump_evap, "P_pump_chiller_evap_w", 1e-3)}
        for name, (src, attr, to_kw) in demand.items():
            w.connect(src, grid, (attr, "power"),
                      transform=kw_demand_to_w if to_kw == 1.0 else w_demand_to_w)
            w.connect(src, probe, (attr, name), transform=lambda v, f=to_kw: v * f)
        w.connect(ctrl, probe, (route, "jobs"))

        # -- Vessim -> edge controller, and battery set-point back -----------------------------
        late(grid, ("dispatch_states", "battery_soc"), {"battery": {"soc": battery.soc_init}}, battery_soc)
        late(grid, ("actor_states", "pv_power"), {"pv": {"power": 0.0}}, pv_power_kw)
        late(grid, ("p_grid", "observed_grid_power"), 0.0, grid_import_kw)
        w.connect(ctrl, bridge, ("e_el_set_point", "setpoint_kw"), time_shifted=True,
                  initial_data={"e_el_set_point": 0.0})
        w.connect(ctrl, probe, ("e_el_set_point", "setpoint_kw"))
        w.connect(bridge, grid, "power")

        for sim in (queue, servers):
            w.set_initial_event(sim.sid, time=0)
        t1 = time.perf_counter()
        with replay_scheduler(releases) if releases is not None else contextlib.nullcontext():
            result = env.run(until=horizon_s)
        t2 = time.perf_counter()

    events = pd.DataFrame.from_dict(log, orient="index").sort_index()
    starts = {j["id"]: t for t, batch in events.pop("jobs").dropna().items()
              for j in (batch if isinstance(batch, list) else [batch])}
    events["cooling_kw"] = events[["fan_kw", "chiller_kw", "pump_dc_kw", "pump_evap_kw"]].sum(axis=1)
    return CoupledRun(_standardize(rec), events.ffill(), pd.Series(starts, name="start_s"),
                      dict(rec.metrics["microgrids"][SITE]), t1 - t0, t2 - t1, result.steps,
                      result.states[SITE]["dispatch_states"]["battery"]["soc"])


@in_worker_thread
def run_stub(ref: pd.DataFrame, backend: str, vessim_step_s: int = EDGE_STEP_S) -> tuple[pd.Series, float]:
    """Edge demand trace (IT, building, cooling) with PV; grid import (kW) and wall time (s).

    ``"native"`` uses three Vessim consumers; ``"mosaik"`` feeds the same numbers through a
    :class:`SignalReplay` stub, which is the smallest possible external data center.
    """
    loads = {k: ref[k] for k in ("it_kw", "building_kw", "cooling_kw")}
    actors = [vs.Producer("pv", signal=_trace_w(ref.pv_kw))]
    if backend == "native":
        actors += [vs.Consumer(k, signal=_trace_w(s)) for k, s in loads.items()]
    t0 = time.perf_counter()
    with vs.Environment(ref.index[0], step_size=vessim_step_s, backend=backend,
                        sim_config=HELPER_SIMULATORS if backend == "mosaik" else None) as env:
        env.add_microgrid(name=SITE, actors=actors, dispatchables=[vs.GridConnection()])
        rec = env.add_controller(vs.Recorder())
        if backend == "mosaik":
            # One summed output: several attributes of one entity would overwrite each other
            # at the single ``power`` input (see coupling_checks).
            stub = env.world.start("SignalReplay", attrs=["e_el_demand"]).Replay(
                signals={"e_el_demand": sum(loads.values()).tolist()})
            env.prepare()
            env.world.connect(stub, env.entities[SITE], ("e_el_demand", "power"),
                              transform=kw_demand_to_w)
        env.run(until=len(ref) * EDGE_STEP_S)
    return _standardize(rec)["grid_kw"], time.perf_counter() - t0


# label -> (PV scale, column of e07_edge_job_releases.csv, edge reference of E01)
COUPLED_CASES = {
    "S1.2": (1.0, "s1_2_release_s", "e01_edge_s1_2_15min.csv"),
    "S1.2, PV × 3": (3.0, "pv_x3_release_s", "e01_edge_s1_2_pv_x3_15min.csv"),
}


def agreement_with_edge(run: CoupledRun, ref: pd.DataFrame) -> dict:
    """Largest absolute differences to the edge study's own run (15-min values)."""
    demand = ref.it_kw + ref.building_kw + ref.cooling_kw
    return {
        "Max. difference, site demand (kW)": (run.ts.demand_kw - demand).abs().max(),
        "Max. difference, grid import (kW)": (run.ts.grid_kw - ref.grid_import_kw).abs().max(),
        "Max. difference, battery power (kW)": (run.ts.battery_kw - ref.battery_net_out_kw).abs().max(),
        # the edge recorder logs the state of charge at the end of the step
        "Max. difference, state of charge (%)": (run.ts.soc.shift(-1) - ref.soc).abs().max() * 100,
    }


@in_worker_thread
def _mini_site(connect: Callable, with_actor: bool = True) -> tuple[str, str]:
    """Run 1 h (4 x 15 min) with a 1 kW Vessim load and an external source.

    Returns the observed grid import (or the error) and how the mistake is signalled.
    """
    try:
        with warnings.catch_warnings(record=True) as caught, \
                vs.Environment("2025-04-01", step_size=EDGE_STEP_S, backend="mosaik",
                               sim_config=HELPER_SIMULATORS) as env:
            warnings.simplefilter("always")
            stub = env.world.start("SignalReplay", attrs=["a_kw", "b_kw"]).Replay(
                signals={"a_kw": [5.0] * 4, "b_kw": [2.0] * 4})
            event = env.world.start("EventDemand").Source()
            env.add_microgrid(name=SITE, actors=[vs.Consumer("load", 1e3)] if with_actor else [],
                              dispatchables=[vs.GridConnection()])
            rec = env.add_controller(vs.Recorder())
            env.prepare()
            connect(env.world, stub, event, env.entities[SITE])
            env.world.set_initial_event(event.sid, time=0)
            env.run(until=3600)
        imports = -rec.to_df()["p_grid"] / 1e3
        signal = "mosaik warning" if any("non-persistent" in str(w.message) for w in caught) else "none"
        return ", ".join(f"{v:g}" for v in imports), signal
    except Exception as exc:  # noqa: BLE001 - the error is the result
        return "no result", f"{type(exc).__name__}: {' '.join(str(exc).split())[:70]}"


def coupling_checks() -> pd.DataFrame:
    """What happens with common coupling mistakes: expected grid import vs. observed result."""
    to_w = {"transform": kw_demand_to_w}
    cases = {
        "Correct: 5 kW source, unit and sign converted": (
            "6, 6, 6, 6", lambda w, s, e, g: w.connect(s, g, ("a_kw", "power"), **to_w), True),
        "No conversion (edge kW, demand positive)": (
            "6, 6, 6, 6", lambda w, s, e, g: w.connect(s, g, ("a_kw", "power")), True),
        "Connection forgotten, site has a Vessim actor": (
            "6, 6, 6, 6", lambda w, s, e, g: None, True),
        "Connection forgotten, site has no actor": (
            "5, 5, 5, 5", lambda w, s, e, g: None, False),
        "Two outputs (5 + 2 kW) of one entity to power": (
            "8, 8, 8, 8",
            lambda w, s, e, g: (w.connect(s, g, ("a_kw", "power"), **to_w),
                                w.connect(s, g, ("b_kw", "power"), **to_w)), True),
        "Event-based source, site has a Vessim actor": (
            "6, 6, 7, 7", lambda w, s, e, g: w.connect(e, g, "power"), True),
        "Event-based source, site has no actor": (
            "5, 5, 6, 6", lambda w, s, e, g: w.connect(e, g, "power"), False),
        "Set-point sent to the microgrid entity": (
            "not supported", lambda w, s, e, g: w.connect(s, g, ("a_kw", "policy_state")), True),
        "Feedback loop without time shift": (
            "not allowed", lambda w, s, e, g: (w.connect(e, g, "power"), w.connect(g, e, ("p_grid", "power"))),
            True),
    }
    rows = {}
    for name, (expected, connect, with_actor) in cases.items():
        observed, signal = _mini_site(connect, with_actor)
        rows[name] = {"Expected grid import (kW)": expected, "Observed grid import (kW)": observed,
                      "Error or warning": signal}
    return pd.DataFrame(rows).T


def true_import(run: CoupledRun, horizon_s: int = 86_400) -> pd.Series:
    """Grid import (kW) on a 30-s grid from the probe's edge events and Vessim's PV and battery.

    Edge demand is held between events, so this is the demand at the resolution at which the edge
    simulators change it (30 s). PV and battery are held over each Vessim step.
    """
    t = pd.Index(range(0, horizon_s, 30))
    demand = run.events[["it_kw", "building_kw", "cooling_kw"]].sum(axis=1)
    demand = demand.reindex(demand.index.union(t)).ffill().loc[t]
    demand.index = run.ts.index[0] + pd.to_timedelta(t, unit="s")
    supply = (run.ts.pv_kw + run.ts.battery_kw).reindex(demand.index, method="ffill")
    return demand - supply


SUMMARY_CSV = "e07_full_scheduler_summary.csv"


def validate_full_scheduler(out_csv: Path = DATA_DIR / SUMMARY_CSV) -> pd.DataFrame:
    """One-off check (about 6 min): coupled runs with the edge controller and solver unmodified.

    Compares job start times, grid import and battery with the edge study's own runs of E01.
    """
    releases = pd.read_csv(DATA_DIR / "e07_edge_job_releases.csv", index_col=0)
    rows = {}
    for label, (scale, col, csv) in COUPLED_CASES.items():
        ref, run = load_reference(csv), run_hybrid(pv_scale=scale)
        edge = releases[col].dropna()
        rows[label] = {**agreement_with_edge(run, ref), "Jobs started": len(run.job_starts),
                       "Jobs with a different start time": int(
                           (run.job_starts.reindex(edge.index) != edge).sum()),
                       "Wall time (s)": run.run_s}
    df = pd.DataFrame(rows).T
    df.to_csv(out_csv, lineterminator="\n")
    return df


if __name__ == "__main__":
    print(validate_full_scheduler().T)
