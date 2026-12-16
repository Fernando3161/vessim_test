# E07 — Mosaik coupling with edge study simulators

- Branch: `exp/e07-mosaik-coupling` (branched from `exp/e06-metrics-recording`, which holds the shared helpers and is
  not yet merged into `main`)
- Notebook: `notebooks/E07_mosaik_coupling.ipynb`
- Date: 2026-12-16
- Vessim: 0.16.0 (PyPI; identical to the source read at commit `3feef2d`), mosaik 3.7.1; edge study at commit `3e8533a`
- Wall time: notebook ≈ 37 s end to end. One validation run outside the notebook took ≈ 6 min (two simulated days with
  the edge scheduler unchanged).

## Question

Can our simulators run inside a Vessim environment? The experiment checks whether the coupling works, in which
direction and with what timing data flows, how much effort it takes, and whether the dependencies of the two projects
conflict.

## Setup

**Site.** Edge study S1.2, 2025-04-01, one day, and the same site with three times the PV area ("PV × 3"). The second
case is needed because the edge battery rule never charges in S1.2 (E01). There are no random numbers; all inputs are
recorded.

**Division of work.** The plan suggested the server model or a stub. All simulators needed for the electrical demand
turned out to be usable, so the whole workload and cooling side of the edge study was coupled:

| Part of the site | Simulated by |
|---|---|
| Job queue, controller, servers, building, air handler (CRAH), chiller, two pumps, water temperature state | 9 edge study simulators, source code unchanged |
| PV, battery (edge parameters), dispatch, grid connection, recording | Vessim, mosaik backend |
| Outdoor temperature, day-ahead price, PV forecast | recorded signals, replayed by a helper simulator |

**Data flow.**

| Direction | Signals | Timing |
|---|---|---|
| Edge → Vessim | electrical demand of six simulators, converted to W and negative sign | same step |
| Vessim → edge controller | battery state of charge, PV power, grid import | one step late, as in `scenario.py` |
| Edge controller → Vessim battery | power set-point | one step late, as in `scenario.py` |

**Job scheduling.** The edge scheduler's slot search takes about 160 s per simulated day (E00). In the notebook the
controller runs, but its solver call returns the start times recorded in the edge study's own run. A second, one-off
run (`python -m vessim_eval.mosaik_coupling`) used the solver unchanged.

**Variants.** All simulators in one process (Python 3.13); one or eight edge simulators as separate processes in the
edge study's environment (Python 3.12); Vessim steps of 15, 5 and 1 min; nine small tests of coupling mistakes.

Code is in `src/vessim_eval/mosaik_coupling.py`. New data files: `e07_edge_s1_2_signals_15min.csv` (60 kB),
`e07_edge_job_releases.csv` (120 kB) and `e07_full_scheduler_summary.csv` (see `data/README.md`).

## Results

### Agreement with the edge study's own run

Largest absolute difference over the day, 15-min values. The reference CSVs are rounded to 10⁻⁶ kW.

| Quantity | S1.2 | S1.2, PV × 3 |
|---|---|---|
| Site demand (kW) | 7 × 10⁻⁷ | 7 × 10⁻⁷ |
| Grid import (kW) | 5 × 10⁻⁷ | 5 × 10⁻⁷ |
| Battery power (kW) | 0 | 3 × 10⁻⁷ |
| Battery state of charge (percentage points) | 0 | 5 × 10⁻⁵ |
| Job start times that differ, scheduler unchanged | 0 of 7 185 | 0 of 7 185 |

The run with the scheduler unchanged gives the same differences as the notebook run.

![Agreement with the edge study](figures/e07_agreement.png)

### Dependencies

| Check | Result |
|---|---|
| Edge simulator modules that import in `.venv` unchanged | 27 of 31. `weather`, `energy_market`, `photovoltaic` and `wind_generator` need packages that are not installed |
| Versions, `.venv` / edge environment | Python 3.13.5 / 3.12.13; mosaik 3.7.1 / 3.7.1; mosaik-api-v3 3.0.16 / 3.0.14; numpy 2.5.4 / 2.4.2 |
| Installing the edge requirements into `.venv` (dry run) | 47 packages to install, including downgrades of numpy, mosaik-api-v3 and requests |
| Installing `vessim[mosaik]` into the edge environment (dry run) | 2 packages (`vessim`, `docopt-ng`), nothing changed |
| PV × 3 case run entirely in the edge environment (Vessim from source, one-off) | same result, 5 × 10⁻⁷ kW |
| Edge simulators as separate Python 3.12 processes, Vessim in Python 3.13 | identical to the in-process run |

### Wall time, one simulated day

| Run | Wall time (s) |
|---|---|
| Demand trace, native backend, 15-min / 1-min step | 0.007 / 0.09 |
| Demand trace through a mosaik stub, 15-min / 1-min step | 0.02 / 0.16 |
| Coupled site, one process, 15-min / 1-min step | 2.8 / 3.3 |
| Coupled site, 1 / 8 edge simulators in their own process, 15-min step, including start-up | 4.3 / 6.0 |
| Coupled site, edge scheduler unchanged, 15-min step | 161 (PV × 3), 173 (S1.2) |

The stub and the native backend give the same grid import (largest difference 9 × 10⁻¹³ kW).

### Step size (PV × 3)

The edge simulators change the server load at every job event, on a 30-s grid. Vessim reads the demand at the start of
its step and holds it.

| Vessim step | Grid import, Vessim (kWh) | Grid import, every event (kWh) | Error | Peak import, Vessim / every event (kW) | Battery starts charging |
|---|---|---|---|---|---|
| 15 min | 103 904 | 104 289 | −385 kWh (−0.37 %) | 6 255 / 6 282 | 09:45 |
| 5 min | 104 201 | 104 289 | −87 kWh (−0.08 %) | 6 267 / 6 282 | 09:35 |
| 1 min | 104 284 | 104 289 | −4 kWh | 6 282 / 6 282 | 09:31 |

![Step size](figures/e07_step_size.png)

### Coupling mistakes

Test site: 1 kW Vessim load plus a 5 kW external load (6 kW from minute 30 for the event-based source), four 15-min
steps.

| Mistake | Expected import (kW) | Observed import (kW) | Message |
|---|---|---|---|
| None (correct coupling) | 6, 6, 6, 6 | 6, 6, 6, 6 | — |
| Edge value in kW with positive sign, not converted | 6, 6, 6, 6 | 0.995 in every step | **none** |
| Connection forgotten, site has a Vessim actor | 6, 6, 6, 6 | 1, 1, 1, 1 | **none** |
| Two outputs (5 + 2 kW) of one entity connected to `power` | 8, 8, 8, 8 | 3, 3, 3, 3 | **none** |
| Event-based source, site has a Vessim actor | 6, 6, 7, 7 | 6, 1, 7, 1 | mosaik warning |
| Connection forgotten or event-based source, site has no actor | 5, 5, 5, 5 / 5, 5, 6, 6 | — | Vessim error |
| Set-point connected to the microgrid | not supported | — | Vessim error |
| Feedback without time shift | not allowed | — | mosaik error |

### Effort

| Component | Lines |
|---|---|
| Entities, parameters and connections of the coupled site | 96 |
| Unit, sign and structure conversions (5 functions) | 10 |
| `SetpointBridge`: battery set-point into Vessim's policy | 15 |
| `Probe`: power of each external simulator | 16 |
| `SignalReplay`: weather, price, PV forecast | 17 |
| Changes to edge study or Vessim code | 0 |

## Interpretation

- **The hybrid works and is exact.** The edge study's workload and cooling simulators cannot tell that Vessim has
  replaced their battery, energy supply and grid connection. mosaik's `transform` argument on connections handles units
  and signs, so no adapter simulators are needed for that.
- **Vessim's mosaik interface is narrow.** A microgrid has one input, `power`, in W. Three things follow:
  - *Control is not exposed.* A set-point for a Vessim battery has to reach the dispatch policy as a Python object. The
    bridge works only in Vessim's own process and needs a dummy 0 W connection so that mosaik runs it before Vessim.
  - *Recording is not itemised.* Vessim stores only the sum. Its `energy_consumed` metric is 0 kWh in the S1.2 run,
    although the edge simulators drew 113 384 kWh. Grid import, cost and emissions depend on net grid power and stay
    correct. Any self-consumption or self-sufficiency metric built on actor power (as in E06) would be wrong.
  - *Outputs are nested dictionaries,* so the state of charge has to be picked out by a function on the connection.
- **Three mistakes give plausible but wrong numbers without a message.**
  - The overwritten input is the most likely one for us. mosaik keeps one value per source entity and input, and the
    edge battery, for example, has separate charge and discharge outputs.
  - A simple check catches all of them: compare the summed external demand with Vessim's net power after each new
    coupling.
- **A finer Vessim step costs little and is more accurate.** The 1-min step adds 0.5 s per simulated day. The 15-min
  error is not specific to Vessim: the edge study's grid accounting also samples every 15 min, and its S1.2 import
  (110 158 kWh) is 376 kWh below the event-based value.
- **The edge battery rule is tied to its 15-min step.** It limits charging to the power that would fill the battery in
  15 min. When Vessim applies it every minute, charging starts 14 min earlier but then tapers off towards full.
- **The exact comparison exposed a stale forecast in the edge study.**
  - `scenario.py` passes the weather forecast to the PV simulator one step late, and the PV forecast to the controller
    one step late again. The scheduler reads entry *h* as "*h* hours from now", but the forecast is 15–30 min old.
  - A first version of this coupling passed the weather forecast without delay. That changed the start of 177 (S1.2)
    and 175 (PV × 3) of 7 185 jobs, and the site demand by up to 33 and 48 kW. Whether a current forecast gives a better
    schedule was not evaluated.
- **Jupyter needs a workaround.** mosaik runs its own event loop, which fails inside a notebook cell ("Cannot run the
  event loop while another loop is running"). Running each simulation in a worker thread solves it. The Vessim
  documentation does not mention this.

## Hypotheses

- **H6 (Vessim can host our models through mosaik): confirmed, with limits on control and recording.**
  - Nine edge simulators, including the scheduler, ran unchanged in a Vessim environment, with two-way data flow and
    results equal to the edge study's own.
  - The limits are the single `power` input, set-points only through an in-process bridge, and external loads missing
    from Vessim's records.
- **Side result for H1 and H2 (no workload or thermal model):** both gaps can be closed by coupling instead of
  re-implementing. E03 and E04 needed simplified custom actors for the same purpose.
- **Side result for H7 (fast by default):** the mosaik backend adds less than 0.1 s per simulated day for a trivial
  external load. The edge scheduler dominates the wall time, as in E00.

## Implications for the edge data center study

- **Adopt (medium effort): use Vessim as the energy layer inside the edge study.**
  - It would replace `battery_storage.py`, `energy_supply.py` and `power_grid_connection.py`, and bring dispatch
    policies, grid limits (E05), and metrics and the viewer (E06).
  - Install Vessim into the edge environment, not the other way round: that adds two packages and changes none.
  - Workload, scheduling, cooling and heat recovery stay as they are.
- **Check in the edge study:** the PV and wind forecasts that reach the scheduler are 15–30 min old. Either remove one
  of the two delays or shift the forecast index. The effect on cost or peak should be measured first.
- **Consider:** shorter grid accounting steps. Demand changes every 30 s, and 15-min sampling understates import by
  0.3–0.4 % and peak by 27 kW on this day.
- **Positioning argument:** Vessim's documentation suggests coupling a data-center simulator for job scheduling. The
  edge study's simulators fill that role; its scheduler, cooling chain and flexibility bands have no Vessim counterpart.
- **Possible upstream suggestions:** a set-point input for dispatchables, recording of external power per source, and an
  error when an external input is missing.

## Limitations of this experiment

- One day and one site. Waste-heat scenarios (S2.x), wind, and the multi-site scenarios with network delays were not
  coupled.
- Weather, price and PV forecast were replayed, not simulated. They come from the original edge simulators and the
  cached responses of the earlier edge run.
- In the notebook, the scheduler's decisions are replayed. The validation with the scheduler unchanged covers the
  15-min step only. At finer steps the job schedule could differ slightly, because the controller would see PV power at
  a different time.
- The controller and the set-point bridge always ran in Vessim's process. The other eight simulators were also tested in
  separate processes.
- The run in the edge environment used Vessim from the source folder; the installation itself was only a dry run.
- Wall times are single runs on one laptop and vary by about 20 %.
