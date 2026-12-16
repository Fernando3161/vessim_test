# E06 — Metrics, recording and viewer

- Branch: `exp/e06-metrics-recording` (branched from `exp/e05-grid-flexibility`, which holds the shared helpers and is
  not yet merged into `main`)
- Notebook: `notebooks/E06_metrics_recording.ipynb`
- Date: 2026-11-13
- Vessim: 0.16.0 (PyPI; identical to the source read at commit `3feef2d`); edge study at commit `3e8533a`
- Wall time: notebook ≈ 14 s end to end. The 6 recorded runs took 0.07 s of simulation, the 3 failure tests a few
  milliseconds, and the 15 timing runs 1.1 s. No new edge study run was needed.

## Question

Do Vessim's evaluation tools cover the edge study's KPIs (electricity cost, revenue, CO₂, peak, self-consumption)?
The tools are the `Metric` framework, the `Recorder`, the experiment record (`experiment.json` + `timeseries.csv`) and
the viewer (`python -m vessim view`). This report also covers what the record contains, how failed runs appear, and
what recording costs in wall time.

## Setup

**Site.** Edge study S1.2, 2025-04-01, one day at 15-min steps, with the inputs of E01: IT, cooling, building and PV
sampled at each step start from the edge run (`data/e01_edge_s1_2_15min.csv`). The battery is the edge battery
(500 kWh, ±250 kW, 15–90 %, 95 %/95 %).

**Signals**, all passed to Vessim as grid signals:

| Signal | Source |
|---|---|
| `price` (€/kWh) | Day-ahead price recovered from the edge LP columns (as in E02); 10.9–180 €/MWh |
| `export_price` (€/kWh) | Same as `price`. Assumption: export earns the spot price. Only matters in the synthetic PV × 10 case |
| `carbon` (kg/kWh) | German generation mix × IPCC AR5 factors, the method of `external/edge-dc-study/tools/estimate_co2.py`. Fetched once from energy-charts.info `/public_power` (`kpis.fetch_grid_co2_intensity`) into `data/e06_de_grid_co2_intensity_15min.csv` (2.7 kB, 96 UTC slots, 174–500 g/kWh, mean 317 g/kWh) |

The PV feed-in tariff is 6.26 ct/kWh on all generated energy, as in the edge study (`simulators/photovoltaic.py`;
the value is from `financial_results.csv`).

**Configurations.** Each configuration was recorded with `vs.Recorder(output=…)`: built-in metrics, time series
streamed to CSV, and seven KPI metrics.

| Run ID | Configuration |
|---|---|
| `grid_only` | No PV, no battery (the edge study's S0.1 "bare baseline" idea, on the same load) |
| `pv` | PV, no battery |
| `pv_battery_greedy` | PV + `SimpleBattery`, Vessim's `DefaultDispatchPolicy` |
| `pv_battery_edge_rule` | PV + loss-aware battery, the edge battery rule as a controller (E01) |
| `pv_battery_lp` | PV + loss-aware battery, replaying the edge study's offline-optimal (cost) schedule |
| `pv_x10_battery_greedy` | Synthetic: PV × 10 (5.9 MW peak), so that the site exports at midday and the export metrics are exercised |

**KPI metrics** (`kpi_metrics()`):

| Metric | Class | Scope |
|---|---|---|
| `electricity_import_cost` | Vessim `ElectricityImportCost` | microgrid |
| `electricity_export_revenue` | Vessim `ElectricityExportRevenue` | microgrid |
| `grid_import_emissions` | Vessim `GridImportEmissions` | microgrid |
| `net_grid_emissions` | custom `NetGridEmissions` (export credited, the edge study's convention) | microgrid |
| `self_consumption` | custom `SelfConsumption` (1 − export / generation) | microgrid |
| `self_sufficiency` | custom `SelfSufficiency` (1 − import / consumption) | microgrid |
| `pv_feed_in_revenue` | custom `GenerationRevenue` (tariff × all generation, the edge study's convention) | actor `pv` |

Vessim also records six physical metrics per microgrid by default: energy produced and consumed, grid import and
export, and peak import and export. The first two are also recorded per actor.

**Further tests:**

- paired savings against `grid_only`, attached after the run with `ExperimentResult.add_metric`;
- a hand-written `vessim.study` v2 index, opened in the viewer and exported as a static report;
- the edge study's own totals for the day written as a seventh, summary-only `vessim.experiment` record;
- two failure cases:
  - an import limit of 5 000 kW, below the 6 255 kW peak, so demand cannot be met;
  - a dispatch policy whose state gains a key during the run, recorded to CSV and in memory;
- recorder overhead at 1-min steps, best of three runs per setting.

**Custom code:**

| Component | Lines |
|---|---|
| `SelfConsumption` + `SelfSufficiency` (shared base `_EnergyShare`) | 22 |
| `GenerationRevenue` (actor-scoped) | 9 |
| `NetGridEmissions` | 9 |
| `add_savings` (paired savings via `add_metric`) | 17 |
| `write_study` (study index) | 10 |
| `edge_record` (edge totals as a Vessim record) | 19 |

Code lives in `src/vessim_eval/kpis.py`. `scenarios.run_site` was extended without changing its defaults: an optional
battery, extra grid signals and a caller-supplied recorder.

## Results

### Metrics against a manual calculation and against the edge study

All metric values (Vessim reports Wh and W; converted here to kWh and kW):

| KPI | Grid only | PV | PV + battery, Vessim default | PV + battery, edge rule | PV + battery, edge optimal schedule | PV × 10 + battery (synthetic) |
|---|---|---|---|---|---|---|
| Import cost (€) | 10 591.83 | 10 462.64 | 10 446.35 | 10 462.64 | 10 455.30 | 9 333.02 |
| Export revenue (€) | 0 | 0 | 0 | 0 | 0 | 77.12 |
| PV feed-in revenue, all generation (€) | 0 | 202.00 | 202.00 | 202.00 | 202.00 | 2 020.04 |
| Grid import emissions (kgCO₂e) | 35 673.6 | 35 072.1 | 34 984.7 | 35 072.1 | 35 055.3 | 30 168.6 |
| Net grid emissions (kgCO₂e) | 35 673.6 | 35 072.1 | 34 984.7 | 35 072.1 | 35 055.3 | 29 553.7 |
| Grid import (kWh) | 113 384 | 110 158 | 109 983 | 110 158 | 110 198 | 84 439 |
| Peak grid import (kW) | 6 255.3 | 6 255.3 | 6 255.3 | 6 255.3 | 6 005.3 | 6 255.3 |
| Self-consumption (%) | — (none: no generation) | 100 | 100 | 100 | 100 | 89.2 |
| Self-sufficiency (%) | 0 | 2.85 | 3.00 | 2.85 | 2.81 | 25.5 |

The manual pandas calculation from the recorded time series gives the same values for every metric and every run
(largest relative difference 0).

Comparison with the edge study's own outputs (`external/edge-dc-study/results/e01_s1_2/financial_results.csv`) and
its CO₂ method:

| KPI | Edge study output | Vessim metric, edge-rule run | Difference |
|---|---|---|---|
| Electricity cost (€) | 10 462.636 | 10 462.636 | 2 × 10⁻⁶ |
| PV feed-in revenue (€) | 202.004 | 202.004 | 6 × 10⁻⁸ |
| CO₂, net, 15-min grid × intensity (kg) | 35 072.095 (method applied to the edge 15-min series) | 35 072.095 | 3 × 10⁻⁷ |
| Electricity cost, offline-optimal schedule (€) | 10 455.302 | 10 455.302 (Vessim schedule replay) | 4 × 10⁻⁹ |
| Job revenue (€) | 317 692.89 | not expressible | — |
| Heat revenue (€) | 0 (S1.2 has no heat recovery) | not expressible | — |

![KPIs per configuration](figures/e06_kpis.png)

![Cumulative cost and savings](figures/e06_cumulative.png)

### The experiment record

| Part of the record | Content in this experiment |
|---|---|
| `config.environment` | start, step size, backend, mode |
| `config.microgrids.site.actors` | name, type (`Consumer` / `Producer`) and `"signal": "Trace()"`. No data, no file, no description |
| `config.microgrids.site.dispatchables` | class and `config()`: `SimpleBattery` capacity, min SOC, C-rate (**no initial SOC**); our `EfficiencyBattery` its limits and efficiencies (also no initial SOC); `GridConnection` limits, ramps, initial power, connected |
| `config.microgrids.site.policy` | class and its `state()` at start, for example `SetpointPolicy`, `setpoint_battery: 0.0` |
| Controllers | **not recorded**: the edge-rule controller and its parameters do not appear |
| `config.microgrids.site.grid_signals` | names only (`"price": "Trace()"`); values per step are in the time series |
| `parameters` | free JSON from the user (here label, PV scale, battery model, control) |
| `execution` | status, start/end, wall time, steps, simulated duration |
| `metrics` / `metric_definitions` | value + unit + description + assumptions, in run / microgrid / actor scope |
| `timeseries.csv` | 17 columns: net and grid power, every actor's power, the policy state, battery SOC / charge / power, grid power and connection flag, every grid signal |

Size: about 27 kB per run-day (8.3–8.8 kB JSON + 15.9–21.0 kB CSV), against 6.2 MB for the edge study's results
folder for the same day. The edge folder also holds jobs (2.4 MB), per-event measurements (1.7 MB), flexibility bands
(1.4 MB) and finances (0.7 MB).

### Failed runs

| Case | What happens | Record |
|---|---|---|
| Import limit 5 000 kW | `RuntimeError: Unmet demand of 592315 W` at 03:30 | `status: failed`, 14 steps, partial metrics (import cost 1 170.46 €); the viewer catalog skips it with "Run import_cap_5000kw is not completed" |
| Policy state gains a key during the run, CSV recording | `ValueError: dict contains fields not in fieldnames: 'policy_state.setpoint_battery'` at the 2nd step | `status: failed`, 2 steps |
| Same, in-memory recording | completes | `status: completed`, 96 steps |

### Viewer

`python -m vessim view results/E06/study` loaded all 7 records (6 Vessim runs and the imported edge record) with no
errors. `--export` wrote a static report (19 files, 1.53 MB) in 0.6 s.

![Vessim viewer, Results page](figures/e06_viewer_results.png)

*Results page with import cost selected. The edge study's own run (summary-only record) sits next to the Vessim runs.
The viewer warns that "metric definitions or durations differ" because the edge record's descriptions differ. Taken
with headless Chrome; the time-series page could not be captured headlessly (it stayed on "Loading"), but its data
endpoint served the CSVs.*

### Recorder overhead (one day, 1-min steps = 1 440 steps, PV site without battery, best of 3)

| Recorder setting | Wall time (s) | Steps per second | Overhead |
|---|---|---|---|
| No recorder | 0.037 | 39 000 | — |
| Built-in metrics only | 0.064 | 22 400 | +75 % |
| Built-in + 7 custom metrics | 0.075 | 19 200 | +105 % |
| Time series in memory, no metrics | 0.060 | 23 900 | +64 % |
| Everything, CSV on disk | 0.115 | 12 500 | +213 % |

## Interpretation

- **The metric framework is exact and matches the edge study to rounding.** Cost, PV revenue, CO₂ and the
  optimal-schedule cost agree with the edge study's own numbers to within 3 × 10⁻⁶. The edge study's grid accounting
  is itself sampled every 15 min (`physical_step_minutes` defaults to 15 in `scenario.py`, and
  `power_grid_connection.py` multiplies the grid power at the step start by the step
  length), so a 15-min Vessim run reproduces it exactly.
- **Vessim's built-in conventions are cleaner than the edge study's.**
  - `ElectricityExportRevenue` pays exported energy only. The edge study pays the EEG tariff on all PV and wind
    generation, and its own `tools/summarize_results.py` warns that this overstates revenue.
  - `GridImportEmissions` counts import only. The edge study nets export against import. With exports, the two differ
    (PV × 10: 30 169 vs 29 554 kgCO₂e, 2 %).

  Either edge convention is a 9-line custom metric. The point is to state the convention, which the record now
  stores in each metric's description and assumptions.
- **Custom metrics are easy; cross-run and time-resolved results are not built in.**
  - Four custom metrics took 40 lines, including one at actor scope.
  - Metrics keep only an end value, so cumulative curves had to be rebuilt from the time series. That was easy because
    the recorder stores the grid signals per step.
  - The edge study's main result is a saving against a baseline on the same day. Vessim has no cross-run metric;
    `add_metric` after the run is the intended route and took 17 lines.
  - The study index that groups runs for the viewer has no library writer; Vessim's is in `examples/_common.py`.
- **The record is compact, validated and honest about failures.**
  - Every record states its status. A failed run keeps its partial metrics but is excluded from the viewer.
  - In the edge study, a failed run leaves partial CSVs that look like any other result.
  - Records are about 230 times smaller than the edge results folder, but they hold much less: no jobs, no
    flexibility bands.
- **Provenance is the weak point of the record.**
  - Inputs appear only as `Trace()`, and controllers are absent. The edge-rule run and the optimal-schedule run differ
    in the record only through the user `parameters` (and the policy state).
  - The battery's initial SOC is not recorded.
  - A record therefore cannot recreate a run. The edge study's `scenario_config.json` is a more complete description
    of a scenario, though not of the data either.
- **The CSV recorder crashes when the set of recorded keys changes.** The header is taken from the first row, so any
  actor, dispatchable or policy whose `state()` gains a key later stops the run. This hit our own `SetpointPolicy`
  from E01/E02, which had only ever been recorded in memory. The fix on our side was to give the policy a fixed set of
  keys from the start; Vessim could instead write the union of keys or reject the change with a clearer error.
- **The viewer is the strongest part of H5.**
  - It reads custom and post-hoc metrics with their units, compares configurations and overlays time series.
  - It warns when metric definitions differ, and exports a static report that opens without Vessim.
  - Because the format is plain JSON with a single validator, the edge study's own totals could be imported as a
    record in 19 lines and compared in the same table.
  - The edge study's Streamlit dashboard (`visualize.py`) shows one results folder at a time.
- **Overhead does not matter at our scale.** Full CSV recording triples the wall time of a bare run, but that is
  0.12 s per simulated day at 1-min steps (about 45 s for a year).
- **Site results** (the KPIs, not the tooling):
  - PV saves 129 € and 602 kgCO₂e against grid only on this day.
  - The battery adds 16 € under Vessim's default policy, which simply empties the 50 % initial charge; the metrics do
    not value the change in stored energy (the same caveat as E02). The offline-optimal schedule adds 7 € and cuts the
    peak by 250 kW.
  - The edge battery rule never charges at this site, so it equals PV only (E01).
  - Self-consumption is 100 % because nothing is exported, which makes it a meaningless KPI for S1.2.
  - The job revenue in the edge run (317 693 €) is 30 times the electricity cost and has no Vessim counterpart without
    a workload model (E03).

## Hypotheses

- **H5 (experiment tooling is stronger): confirmed for metrics, recording and the viewer; partial for the record's
  provenance.**
  - Exact, unit-aware, documented metrics that are cheap to extend.
  - Run status, and failed runs excluded from analysis.
  - A compact, validated record format and a study-level viewer with static export.

  None of this exists in the edge study, which uses event CSVs, offline scripts and a single-run dashboard. Not
  supported: cross-run metrics, time-resolved metrics, and recording inputs and controllers. The CSV schema bug is a
  robustness gap. The live / software-in-the-loop part of H5 is left to E10.
- **Side result for H4 (cleaner energy-side abstractions): supported.** Export-only revenue and import-only emissions
  are the cleaner defaults, and the edge study's own summary script notes the revenue problem.

## Implications for the edge data center study

- **Adopt:**
  - **Metric definitions with unit, description and assumptions,** stored next to the value. The edge study's
    feed-in-revenue convention would have been visible in such a definition.
  - **A run status in every results folder** (`completed` / `failed`), so batch scripts like
    `tools/summarize_results.py` cannot silently mix in partial runs.
  - **Write a `vessim.experiment` summary record for each edge run.** It is about 20 lines (`kpis.edge_record`) and
    gives the edge study Vessim's viewer for its batch runs (scenarios × objectives × seasons × days) at no
    dependency cost beyond `vessim`. Adding a 15-min `timeseries.csv` would enable the time-series page.
- **Fix in the edge study:** apply the feed-in tariff to exported energy only, or report both conventions. In S1.2
  nothing is exported, so all 202 € of "revenue" is generation that the site consumed itself.
- **Ignore:** Vessim's recorder as a replacement for the edge study's detailed logs. Jobs, flexibility bands and
  per-event finances are outside its scope, and its record does not describe inputs or controllers.
- **Positioning argument:** the edge study's evaluation value lies in its domain KPIs (job revenue, flexibility,
  heat). Vessim's lies in a clean, generic evaluation pipeline. A hybrid would take the edge simulators for the KPIs
  and Vessim's record format and viewer for the study level.

## Limitations of this experiment

- One day, one site, 15-min steps. The KPI agreement is exact because both tools sample at the same 15-min points; at
  other step sizes the agreement would depend on how the inputs are interpolated (E02).
- The CO₂ intensity is average, not marginal, and the slots are aligned in UTC like the edge study's. The export price
  in the synthetic case is the spot price, an assumption.
- The PV × 10 case is synthetic; the real site never exports, so the export-related metrics were tested only there.
- The viewer was checked through its catalog API, the static export and one headless screenshot of the Results page.
  The time-series page was not captured headlessly, and interactive use was not tested.
- Overhead was measured on one laptop with three repetitions. The values vary by about 10 % between runs.
- Vessim's live mode and the `run_batch` study format (for large studies) were not tested.
