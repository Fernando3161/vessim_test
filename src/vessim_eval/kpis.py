"""E06: evaluation KPIs as Vessim metrics, manual reference calculations, experiment records.

Sign conventions: Vessim's ``p_grid`` is positive for export (W); report frames use kW with
positive = import. Prices are in €/kWh for Vessim metrics (grid signals), €/MWh in plots.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Optional, Sequence
from urllib.parse import urlencode
from urllib.request import urlopen

import numpy as np
import pandas as pd
import vessim as vs

from vessim_eval.scenarios import BatteryParams, SiteInputs, run_site

# IPCC AR5 median life-cycle factors (gCO2e/kWh), copied from the edge study's
# external/edge-dc-study/tools/estimate_co2.py so the intensity follows its method.
EMISSION_FACTORS_G_PER_KWH = {
    "Hydro Run-of-River": 24, "Hydro water reservoir": 24, "Hydro pumped storage": 24,
    "Biomass": 230, "Waste": 230, "Fossil brown coal / lignite": 820, "Fossil hard coal": 820,
    "Fossil coal-derived gas": 820, "Fossil oil": 650, "Fossil gas": 490, "Geothermal": 38,
    "Nuclear": 12, "Wind offshore": 12, "Wind onshore": 11, "Solar": 48, "Others": 490,
}


def fetch_grid_co2_intensity(day: str, out_csv: Path, country: str = "de") -> pd.DataFrame:
    """One-off download: generation-mix CO2 intensity for one day at 15 min (UTC slots).

    Same source and weighting as the edge study (energy-charts.info ``/public_power`` ×
    IPCC AR5 factors, average not marginal). Run once; notebooks read the CSV.
    """
    end = (date.fromisoformat(day) + timedelta(days=1)).isoformat()
    url = "https://api.energy-charts.info/public_power?" + urlencode(
        {"country": country, "start": day, "end": end})
    with urlopen(url, timeout=120) as resp:
        raw = json.load(resp)
    unix = np.array(raw["unix_seconds"], dtype=float)
    num, den = np.zeros(len(unix)), np.zeros(len(unix))
    for p in raw["production_types"]:
        if p["name"] in EMISSION_FACTORS_G_PER_KWH:
            g = np.clip(np.array([np.nan if v is None else v for v in p["data"]], float), 0, None)
            g = np.nan_to_num(g)
            num += g * EMISSION_FACTORS_G_PER_KWH[p["name"]]
            den += g
    t = pd.to_datetime(unix, unit="s", utc=True).tz_localize(None)
    s = pd.Series(num / den, index=t, name="co2_g_per_kwh")
    s = s[(s.index >= pd.Timestamp(day)) & (s.index < pd.Timestamp(end))]
    df = s.round(2).to_frame()
    df.index.name = "time"
    df.to_csv(out_csv)
    return df


# --------------------------------------------------------------------------------------
# Custom metrics (Vessim Metric API)
# --------------------------------------------------------------------------------------


def _actor_powers(state: dict) -> list[float]:
    return [a.get("power", 0.0) for a in state["actor_states"].values()]


class _EnergyShare(vs.Metric):
    """1 − part / whole over the run; None when the whole is zero."""

    def start(self, environment) -> None:
        super().start(environment)
        self.part_wh = self.whole_wh = 0.0

    def finalize(self) -> Optional[float]:
        return None if self.whole_wh <= 0 else 1.0 - min(self.part_wh, self.whole_wh) / self.whole_wh


class SelfConsumption(_EnergyShare):
    """Share of on-site generation used on site (incl. battery charging): 1 − export / generation."""

    def __init__(self, microgrid: str):
        super().__init__("1", microgrid=microgrid,
                         description="Share of on-site generation not exported")

    def step(self, now, states, duration):
        s = states[self.microgrid]
        self.part_wh += max(0.0, s["p_grid"]) * duration / 3600
        self.whole_wh += sum(max(0.0, p) for p in _actor_powers(s)) * duration / 3600


class SelfSufficiency(_EnergyShare):
    """Share of on-site demand not covered by grid import: 1 − import / consumption."""

    def __init__(self, microgrid: str):
        super().__init__("1", microgrid=microgrid,
                         description="Share of on-site consumption not imported from the grid")

    def step(self, now, states, duration):
        s = states[self.microgrid]
        self.part_wh += max(0.0, -s["p_grid"]) * duration / 3600
        self.whole_wh += sum(max(0.0, -p) for p in _actor_powers(s)) * duration / 3600


class GenerationRevenue(vs.Metric):
    """Feed-in tariff paid on all generated energy of one producer (edge study EEG model)."""

    def __init__(self, microgrid: str, actor: str, tariff_eur_per_kwh: float):
        super().__init__("EUR", microgrid=microgrid, actor=actor,
                         description="Generated energy times a fixed feed-in tariff",
                         assumptions={"tariff_eur_per_kwh": tariff_eur_per_kwh})
        self.tariff = tariff_eur_per_kwh

    def step(self, now, states, duration):
        power = states[self.microgrid]["actor_states"][self.actor].get("power", 0.0)
        self.value += max(0.0, power) * duration / 3.6e6 * self.tariff


class NetGridEmissions(vs.Metric):
    """Net grid exchange times carbon intensity; export offsets import (edge study method)."""

    def __init__(self, microgrid: str, carbon_intensity: str):
        super().__init__("kgCO2e", microgrid=microgrid,
                         description="Net grid import times carbon intensity, export credited",
                         assumptions={"factor_signal": carbon_intensity})
        self.signal = carbon_intensity

    def step(self, now, states, duration):
        s = states[self.microgrid]
        self.value += -s["p_grid"] * duration / 3.6e6 * s["grid_signals"][self.signal]


def kpi_metrics(microgrid: str = "site", pv_tariff_eur_per_kwh: float = 0.0626) -> dict:
    """Vessim built-in cost/revenue/emission metrics plus the four custom ones above."""
    return {
        "electricity_import_cost": vs.ElectricityImportCost(microgrid, "price"),
        "electricity_export_revenue": vs.ElectricityExportRevenue(microgrid, "export_price"),
        "grid_import_emissions": vs.GridImportEmissions(microgrid, "carbon"),
        "net_grid_emissions": NetGridEmissions(microgrid, "carbon"),
        "self_consumption": SelfConsumption(microgrid),
        "self_sufficiency": SelfSufficiency(microgrid),
        "pv_feed_in_revenue": GenerationRevenue(microgrid, "pv", pv_tariff_eur_per_kwh),
    }


# --------------------------------------------------------------------------------------
# Manual reference calculation (pandas) from a standardized time series
# --------------------------------------------------------------------------------------


def manual_kpis(df: pd.DataFrame, signals: pd.DataFrame, step_s: int,
                pv_tariff_eur_per_kwh: float = 0.0626) -> pd.Series:
    """Same KPIs as :func:`kpi_metrics`, computed directly from the recorded frame.

    ``df``: standardized run (``grid_kw`` + = import, ``pv_kw``, ``demand_kw``).
    ``signals``: ``price``, ``export_price`` (€/kWh) and ``carbon`` (kg/kWh) forward-filled
    onto the run index.
    """
    dt_h = step_s / 3600
    sig = signals.reindex(df.index, method="ffill")
    imp, exp = df["grid_kw"].clip(lower=0), (-df["grid_kw"]).clip(lower=0)
    gen, dem = df["pv_kw"].clip(lower=0), df["demand_kw"]
    e = lambda s: float(s.sum() * dt_h)  # noqa: E731  kWh
    return pd.Series({
        "electricity_import_cost": e(imp * sig["price"]),
        "electricity_export_revenue": e(exp * sig["export_price"]),
        "grid_import_emissions": e(imp * sig["carbon"]),
        "net_grid_emissions": e(df["grid_kw"] * sig["carbon"]),
        "self_consumption": 1 - e(exp) / e(gen) if e(gen) > 0 else np.nan,
        "self_sufficiency": 1 - e(imp) / e(dem),
        "pv.pv_feed_in_revenue": e(df["pv_kw"].clip(lower=0)) * pv_tariff_eur_per_kwh,
        "grid_import": e(imp) * 1e3,           # Wh, like Vessim's built-in metric
        "grid_export": e(exp) * 1e3,
        "peak_grid_import": float(imp.max()) * 1e3,  # W
    })


# --------------------------------------------------------------------------------------
# Recorded runs, studies and the viewer
# --------------------------------------------------------------------------------------


@dataclass
class Variant:
    """One recorded configuration of the reference site."""

    run_id: str
    label: str
    pv_scale: float = 1.0
    battery: bool = True
    battery_model: str = "simple"
    control: str = "greedy"


def signal_traces(signals: pd.DataFrame) -> dict:
    """Grid signals for Vessim: one Trace per column (values as given, held over each step,
    last value repeated to the end of its step like the load traces)."""
    from vessim_eval.scenarios import _trace_w
    return {c: _trace_w(signals[c], scale=1.0) for c in signals}


def run_recorded(v: Variant, site: SiteInputs, battery: BatteryParams, signals: pd.DataFrame,
                 out_dir: Optional[Path], schedule_kw: Optional[pd.Series] = None,
                 pv_tariff_eur_per_kwh: float = 0.0626, timeseries: bool = True,
                 stable_policy_state: bool = True):
    """Run one variant with a Recorder (built-in + custom metrics); return (frame, recorder, wall)."""
    s = SiteInputs(site.it_kw, site.building_kw, site.cooling_kw, site.pv_kw * v.pv_scale,
                   site.hardware_base_load_kw, site.cooling_overhead)
    rec = vs.Recorder(out_dir / v.run_id if out_dir else None, run_id=v.run_id,
                      timeseries=timeseries,
                      custom_metrics=kpi_metrics(pv_tariff_eur_per_kwh=pv_tariff_eur_per_kwh),
                      parameters={"label": v.label, "pv_scale": v.pv_scale,
                                  "battery": v.battery, "battery_model": v.battery_model,
                                  "control": v.control,
                                  "battery_capacity_kwh": battery.capacity_kwh if v.battery else 0})
    df, wall = run_site(s, battery if v.battery else None, battery_model=v.battery_model,
                        control=v.control, schedule_discharge_kw=schedule_kw,
                        extra_signals=signal_traces(signals), recorder=rec,
                        stable_policy_state=stable_policy_state)
    return df, rec, wall


def flat_metrics(result: vs.ExperimentResult, microgrid: str = "site") -> pd.Series:
    """Microgrid-, actor- and run-scoped metrics of one record as one flat Series."""
    m = result.metrics
    out = dict(m["run"])
    out.update(m["microgrids"].get(microgrid, {}))
    for actor, values in m["actors"].get(microgrid, {}).items():
        out.update({f"{actor}.{k}": v for k, v in values.items()})
    return pd.Series(out, name=result.run_id, dtype=float)


def write_study(root: Path, study_id: str, name: str, groups: Sequence[tuple[str, str, list]],
                description: str = "") -> Path:
    """Write a ``vessim.study`` v2 index (Vessim ships this only as an example helper)."""
    doc = {"format": "vessim.study", "schema_version": 2, "study_id": study_id, "name": name,
           "description": description, "run_parameters": [],
           "configurations": [{"configuration_id": cid, "name": label,
                               "runs": [{"path": f"{r}/experiment.json"} for r in runs]}
                              for cid, label, runs in groups]}
    path = root / "study.json"
    path.write_text(json.dumps(doc, indent=2) + "\n")
    return path


def export_viewer(source: Path, dest: Path) -> subprocess.CompletedProcess:
    """``python -m vessim view <source> --export <dest>`` (static, no server)."""
    return subprocess.run([sys.executable, "-m", "vessim", "view", str(source), "--export",
                           str(dest)], capture_output=True, text=True, timeout=120)


def _site_env(site: SiteInputs, step_s: int, dispatchables: list,
              signals: pd.DataFrame) -> vs.Environment:
    """Reference-site environment with static traces and the KPI grid signals."""
    from vessim_eval.scenarios import _trace_w
    env = vs.Environment(sim_start=site.start, step_size=step_s)
    env.add_microgrid(name="site", actors=[
        vs.Consumer("it", signal=_trace_w(site.it_kw)),
        vs.Consumer("cooling", signal=_trace_w(site.cooling_kw)),
        vs.Consumer("building", signal=_trace_w(site.building_kw)),
        vs.Producer("pv", signal=_trace_w(site.pv_kw))],
        dispatchables=dispatchables, grid_signals=signal_traces(signals))
    return env


def failed_record(out_dir: Path, site: SiteInputs, import_limit_kw: float,
                  signals: pd.DataFrame) -> tuple[Optional[str], vs.ExperimentResult]:
    """A run that violates a grid import limit: what does the record say afterwards?"""
    rec = vs.Recorder(out_dir, run_id=out_dir.name, custom_metrics=kpi_metrics())
    env = _site_env(site, site.step_s, [vs.GridConnection(max_import=import_limit_kw * 1e3)],
                    signals)
    env.add_controller(rec)
    error = None
    try:
        env.run(until=site.horizon_s)
    except RuntimeError as exc:
        error = str(exc)
    finally:
        env.close()
    return error, rec.result


RECORDER_MODES = {
    "No recorder": None,
    "Built-in metrics only": dict(timeseries=False),
    "Built-in + custom metrics": dict(timeseries=False, custom=True),
    "Time series in memory": dict(metrics=False),
    "Everything, CSV on disk": dict(custom=True, disk=True),
}


def recorder_overhead(site: SiteInputs, signals: pd.DataFrame, out_dir: Path,
                      step_s: int = 60, repeats: int = 3) -> pd.DataFrame:
    """Wall time of one day of the PV site (no battery) at ``step_s`` per recorder setting
    (best of ``repeats``)."""

    def once(opts: Optional[dict]) -> float:
        env = _site_env(site, step_s, [vs.GridConnection()], signals)
        if opts is not None:
            o = dict(opts)
            disk, custom = o.pop("disk", False), o.pop("custom", False)
            if disk:
                shutil.rmtree(out_dir, ignore_errors=True)
            env.add_controller(vs.Recorder(out_dir if disk else None,
                                           custom_metrics=kpi_metrics() if custom else None, **o))
        t0 = time.perf_counter()
        env.run(until=site.horizon_s)
        wall = time.perf_counter() - t0
        env.close()
        return wall

    rows = []
    for name, opts in RECORDER_MODES.items():
        wall = min(once(opts) for _ in range(repeats))
        rows.append({"Recorder setting": name, "Wall time (s)": wall,
                     "Steps per second": site.horizon_s / step_s / wall})
    out = pd.DataFrame(rows).set_index("Recorder setting")
    out["Overhead vs. no recorder (%)"] = (out["Wall time (s)"] / out["Wall time (s)"].iloc[0]
                                           - 1) * 100
    return out


def add_savings(root: Path, run_ids: Sequence[str], baseline: str,
                microgrid: str = "site") -> pd.DataFrame:
    """Attach paired savings vs. a baseline run to each saved record (``add_metric``)."""
    base = vs.ExperimentResult.load(root / baseline).metrics["microgrids"][microgrid]
    rows = {}
    for run_id in run_ids:
        r = vs.ExperimentResult.load(root / run_id)
        g = r.metrics["microgrids"][microgrid]
        for name, key, unit in (("cost_saving", "electricity_import_cost", "EUR"),
                                ("emission_saving", "net_grid_emissions", "kgCO2e"),
                                ("peak_reduction", "peak_grid_import", "W")):
            r.add_metric(f"{name}_vs_{baseline}", base[key] - g[key], unit, microgrid=microgrid,
                         description=f"{key} of run '{baseline}' minus this run (same day)",
                         assumptions={"baseline_run_id": baseline})
        r.save(root / run_id / "experiment.json")
        rows[run_id] = {k: v for k, v in r.metrics["microgrids"][microgrid].items()
                        if k.endswith(f"_vs_{baseline}")}
    return pd.DataFrame(rows).T


def record_inventory(result: vs.ExperimentResult, microgrid: str = "site") -> pd.DataFrame:
    """What the experiment record says about each component (from ``config``)."""
    mg = result.config["microgrids"][microgrid]
    rows = [("Environment", "", json.dumps(result.config["environment"]))]
    rows += [("Actor", a["name"], json.dumps({k: v for k, v in a.items() if k != "name"}))
             for a in mg["actors"]]
    rows += [("Dispatchable", d["name"], json.dumps({k: v for k, v in d.items() if k != "name"}))
             for d in mg["dispatchables"]]
    rows += [("Policy", mg["policy"]["type"], json.dumps(mg["policy"]))]
    rows += [("Grid signal", k, json.dumps(v)) for k, v in (mg["grid_signals"] or {}).items()]
    rows += [("Parameters (user)", "", json.dumps(result.parameters))]
    return pd.DataFrame(rows, columns=["Section", "Name", "Recorded content"])


def record_sizes(root: Path) -> pd.DataFrame:
    """Size of each run directory's files (kB)."""
    rows = []
    for f in sorted(root.glob("*/*")):
        if f.is_file():
            rows.append({"Run": f.parent.name, "File": f.name, "Size (kB)": f.stat().st_size / 1e3})
    return pd.DataFrame(rows)


def cumulative(df: pd.DataFrame, signals: pd.DataFrame, step_s: int) -> pd.DataFrame:
    """Cumulative import cost (€) and net grid emissions (kgCO2e, export credited) at the end
    of each step: the trajectories of ``electricity_import_cost`` and ``net_grid_emissions``."""
    sig = signals.reindex(df.index, method="ffill")
    e_kwh = df["grid_kw"] * step_s / 3600
    return pd.DataFrame({"cost_eur": (e_kwh.clip(lower=0) * sig["price"]).cumsum(),
                         "co2_kg": (e_kwh * sig["carbon"]).cumsum()})


def edge_record(root: Path, run_id: str, label: str, sim_start: str, step_s: int,
                metrics: dict[str, tuple[float, str, str]], source: str) -> vs.ExperimentResult:
    """Write totals computed by the edge study as a summary-only ``vessim.experiment`` record.

    ``metrics``: name -> (value, unit, description), all at microgrid scope ("site").
    No time series (``timeseries=None``); the viewer then compares the summaries only.
    """
    names = {"site": {k: v for k, (v, _, _) in metrics.items()}}
    defs = {"site": {k: {"unit": u, "description": d, "assumptions": {"source": source}}
                     for k, (_, u, d) in metrics.items()}}
    result = vs.ExperimentResult(
        run_id=run_id,
        config={"environment": {"name": "edge-dc-study", "sim_start": sim_start,
                                "step_size": step_s, "backend": "mosaik", "mode": "study"},
                "microgrids": {"site": {"source": source}}},
        parameters={"label": label, "source": source},
        execution={"status": "completed", "start": None, "end": None, "wall_time": None,
                   "steps": None, "simulated_duration": 86400.0, "until": 86400.0,
                   "last_time": None},
        metrics={"run": {}, "microgrids": names, "actors": {"site": {}}},
        metric_definitions={"run": {}, "microgrids": defs, "actors": {"site": {}}},
        timeseries=None)
    result.save(root / run_id / "experiment.json")
    return result
