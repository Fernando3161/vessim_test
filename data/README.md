# Data

Small input traces used by the notebooks. Generated once; notebooks never fetch data online.

| File | Source | How it was produced |
|------|--------|---------------------|
| `e01_edge_s1_2_15min.csv` | Edge study `s1_2_battery_pv_large`, 2025-04-01, 1 day (edge commit `3e8533a`) | `scenario.py` run in `external/.venv-edge`, then `vessim_eval.edge_reference.extract_reference(..., step_s=900)` |
| `e01_edge_s1_2_pv_x3_15min.csv` | Same scenario with `pv_config.area_m2 = 15000` (3x) | Same procedure; config written to `external/configs-e01/s1_2_pv_x3.json` |
| `e03_edge_jobs_60_OL_20.csv` | Edge study job trace `config/aggregated_jobs_60_OL_20.json` (used by S1.2; 7 279 jobs, one day) | `vessim_eval.workload.extract_jobs(...)`: keeps `job_id`, `arrival_s`, `cpu` (3 decimals), `runtime_s`, `delay_tolerant`, `max_delay_s`; drops RAM and spatial-flexibility fields (all migration fields are 0 in this trace) |
| `e04_edge_s1_2_cooling_15min.csv` | Edge study S1.2 run of E01 (`results/e01_s1_2`, heat mode `none`) | `vessim_eval.thermal.extract_thermal_reference(..., step_s=900)`: IT power, outdoor temperature and cooling-chain components (chiller, CRAH fan, two pumps, heat removed) at the start of each 15-min step, plus the step-mean IT power |
| `e04_edge_s2_2_heat_15min.csv` | Edge study `s2_2_waste_heat_warm`, 2025-04-04, 1 day (edge commit `3e8533a`, run once in `external/.venv-edge`, 161 s) | Same function: cooling chain plus heat pump (power, COP, source temperatures), hot-water tank temperatures and protection flag, district-heating demand, heat accepted by the network and heat-exchanger output |
| `e05_edge_s1_2_flexibility_15min.csv` | Edge study S1.2 run of E01 (`results/e01_s1_2/flexibility_results.csv`, 1.4 MB, 2 555 scheduler calls at horizon step 0) | `vessim_eval.flexibility.extract_edge_band(..., start="2025-04-01")`: keeps horizon step 0, converts each band to offsets from `p_grid_ref` (job, MPC battery, offline-optimal battery; down and up, kW), adds the horizon-step-1 reference (`p_ref_h1_kw`), averages per 15 min and counts the calls (`n_calls`) |
| `e06_de_grid_co2_intensity_15min.csv` | energy-charts.info `/public_power`, Germany, 2025-04-01 (UTC), fetched once on 2026-11-13 | `vessim_eval.kpis.fetch_grid_co2_intensity(...)`: generation mix weighted with the IPCC AR5 life-cycle factors of the edge study's `tools/estimate_co2.py` (average, not marginal intensity), 96 × 15 min, column `co2_g_per_kwh` (gCO₂e/kWh) |
| `e07_edge_s1_2_signals_15min.csv` | Original edge study `WeatherSim`, `PhotovoltaicSim` and `EnergyMarketSim` for S1.2, 2025-04-01, with the API responses cached by the E01 run (no network) | `src/vessim_eval/edge_signal_export.py`, run once in `external/.venv-edge`: outdoor temperature, PV power (kW), feed-in tariff (ct/kWh), day-ahead price (€/kWh) and the 24-h PV and price forecasts the edge controller receives; full precision |
| `e07_edge_job_releases.csv` | Edge study runs of E01 (`results/e01_s1_2`, `results/e01_s1_2_pv_x3`, `jobs_results.csv`) | `vessim_eval.mosaik_coupling.extract_job_releases(...)`: start time (s) of each of the 7 185 jobs started within the day, one column per run |
| `e07_full_scheduler_summary.csv` | Coupled Vessim + edge simulators with the edge scheduler unchanged (about 6 min) | `python -m vessim_eval.mosaik_coupling`: largest differences to the E01 edge runs, job start times that differ, wall time |

Column conventions (all power in kW):

- `*_kw`: value at the start of each 15-min step (what the edge study's grid accounting uses).
- `*_mean_kw`: time-weighted mean over the step (edge results are event-based, mostly 30 s).
- `grid_import_kw` positive = import; `battery_out_kw` and `lp_battery_setpoint_kw` positive = discharge.
- `soc`, `lp_soc`: state of charge at the start of the step (fraction).
- `lp_*`: offline-optimal battery schedule computed by the edge study (`battery_optimal_results.csv`).
