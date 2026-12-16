"""Export the edge study's exogenous signals (weather, day-ahead price, PV and forecasts) once.

Standalone script, run with the *edge study* interpreter from its repository root, because the
weather, market and PV simulators need packages that are not in ``.venv``::

    cd external/edge-dc-study
    ../.venv-edge/Scripts/python.exe ../../src/vessim_eval/edge_signal_export.py OUT.csv

It steps the original ``WeatherSim``, ``PhotovoltaicSim`` and ``EnergyMarketSim`` of scenario
S1.2 by hand for one day (15-min steps) and writes the values the edge controller receives. API
responses come from the request caches of the earlier edge run. The irradiance forecast reaches
the PV simulator one step late and is empty in the first step, as wired in ``scenario.py``.
"""

import json
import sys

sys.path.insert(0, ".")

from simulators.energy_market import EnergyMarketSim  # noqa: E402
from simulators.photovoltaic import PhotovoltaicSim  # noqa: E402
from simulators.weather import WeatherSim  # noqa: E402

CONFIG = "config/scenarios/s1_2_battery_pv_large/simulation_config.json"


def main(out_csv: str, step_s: int = 900) -> None:
    cfg = json.load(open(CONFIG))
    start, site = cfg["simulation"]["start_datetime"], cfg["data_centers"][0]
    loc, pv_cfg = site["location"], site["pv_config"]
    weather, pv, market = WeatherSim(), PhotovoltaicSim(), EnergyMarketSim()
    weather.init("w", time_resolution=1.0, step_size=step_s)
    pv.init("p", time_resolution=1.0, step_size=step_s, start_date=start)
    market.init("m", time_resolution=1.0, step_size=step_s)
    w = weather.create(1, "Weather", **loc, start_date=start, duration_hours=24)[0]["eid"]
    p = pv.create(1, "Photovoltaic", lat=loc["lat"], **pv_cfg)[0]["eid"]
    m = market.create(1, "EnergyMarket", start_date=start, simulation_hours=24)[0]["eid"]
    rows, late_fc = [], []   # scenario.py connects the DNI forecast to the PV time-shifted
    for t in range(0, 86_400, step_s):
        weather.step(t, {}, 86_400)
        market.step(t, {}, 86_400)
        we, me = weather.entities[w], market.entities[m]
        pv.step(t, {p: {"dni_w_per_m2": {"w": we["dni_w_per_m2"]},
                        "forecast_dni_w_per_m2": {"w": late_fc}}}, 86_400)
        late_fc = we["forecast_dni_w_per_m2"]
        pe = pv.entities[p]
        rows.append({
            "time_s": t, "t_air_c": we["t_air_deg_celsius"], "pv_kw": pe["e_el_out"],
            "pv_tariff_ct": pe["feed_in_tariff_eur_ct_per_kwh"],
            "price_eur_per_kwh": me["electricity_price"],
            **{f"pv_fc_{h + 1:02d}_kw": v
               for h, v in enumerate(pe["forecast_e_el_out"] or [float("nan")] * 24)},
            **{f"price_fc_{h:02d}": v for h, v in enumerate(me["forecast_electricity_price"])},
        })
    with open(out_csv, "w", newline="\n") as f:
        f.write(",".join(rows[0]) + "\n")
        for r in rows:
            f.write(",".join(repr(float(v)) for v in r.values()) + "\n")


if __name__ == "__main__":
    main(sys.argv[1])
