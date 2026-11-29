"""Bear / median / bull yearly revenue per application, and the three revenue pies.

    python scripts/market_scenarios.py                       # reuse the cached sweep and Monte Carlo
    python scripts/market_scenarios.py --rerun-sweep         # re-run the ND ice-bank coolant sweep (~4 min)
    python scripts/market_scenarios.py --rerun-mc [--space-repo ../In-Space-Cooling-and-Manufacturing]

Inputs: inputs/market_scenarios.toml. Outputs in results/market_scenarios/:
coolant_sweep.json, monte_carlo.json, scenarios.csv, summary.md, revenue_pies.png.

Cold storage comes from the icebank_tea model: for each facility-water temperature, the cheapest reliable
ice-only design for the North Dakota (Fargo) data center, with its plant sized to the worst-hour trim load.
Its sale price is the whole ice pit (thermosiphons, pit, discharge plant) at NOAK cost plus margin.
"""
from __future__ import annotations

import argparse
import csv
import importlib
import json
import math
import sys
import time
import tomllib
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "results" / "market_scenarios"
SCEN = ("Bear", "Median", "Bull")
APPS = ("cold_storage", "wells", "permafrost", "glacier", "space")
NAME = {"cold_storage": "Seasonal cold storage", "wells": "Geothermal wells", "permafrost": "Permafrost",
        "glacier": "Glacier", "space": "In-space cooling"}
COLOR = {"cold_storage": "#2a78d6", "wells": "#eb6834", "permafrost": "#1baf7a", "glacier": "#eda100",
         "space": "#e87ba4"}


# ---------------------------------------------------------------- cold storage: ND coolant sweep (icebank_tea)
def coolant_sweep(cfg: dict, years: int = 12) -> list[dict]:
    """Ice-only best design for case A at each facility-water supply temperature, land charge included."""
    sys.path.insert(0, str(ROOT / "icebank_tea" / "src"))
    from icebank_tea.cases import CASES
    from icebank_tea.costs import CostInputs
    from icebank_tea.run import bau, best, evaluate, grid, make_elec, n_grid, series
    from icebank_tea.store import Physics, simulate
    from icebank_tea.weather import CLIMATES

    ci, phys, out = CostInputs(), Physics(), []
    for s in cfg["sweep_supply_c"]:
        t0 = time.time()
        c = replace(CASES["A"], dc_supply=s, dc_return=s + 10, t_use_max=s - 5, climate=cfg["climate"])
        t, load = series(c, years)
        warm = 184 * 24
        peak = float(load[warm:].max())                 # worst hour over all simulated years, W
        row = dict(supply_c=s, peak_trim_mw=round(peak / 1e6, 1))
        if peak < 1e5:
            row["note"] = "no trim load"
            out.append(row)
            continue
        c = replace(c, peak_w=peak)                     # size both plants to the real worst-hour trim
        b = bau(c, t, load, ci)
        designs, nu = grid(False), n_grid(b, False)
        el = make_elec(c, t, load, ci)
        sim = simulate(designs, nu, t, load, c.t_use_max, CLIMATES[cfg["climate"]].ground_c, phys,
                       partial_backup_w=0.3 * c.peak_w, el=el)
        r = best(evaluate(c, designs, nu, sim, ci, b), "none")
        row.update(bau_cold_mwh=round(b["cold_mwh"]), bau_total_usd_yr=round(b["total"]))
        if r:
            row.update(ratio=round(r["ratio"], 3), total_usd_yr=round(r["total"]), n_units=r["n_units"],
                       depth_m=r["design"]["depth_m"], pitch_m=r["design"]["pitch_m"],
                       ice_capex_usd=round(r["ice_capex"]), land_ha=round(r["land_ha"], 2),
                       land_usd=round(r["land_usd"]), land_usd_yr=round(r["parts"]["land"]))
        row["sec"] = round(time.time() - t0)
        print(json.dumps(row), flush=True)
        out.append(row)
    sys.path.remove(str(ROOT / "icebank_tea" / "src"))
    return out


def cold_storage_revenue(cfg: dict, sweep: list[dict], margin: float) -> tuple[list[float], dict]:
    """$/yr for each scenario, and the sale price per MW of IT at each temperature."""
    by_t = {r["supply_c"]: r for r in sweep}
    price = {}
    for t, r in by_t.items():
        sells = t < cfg["no_sale_at_or_above_c"] and r.get("ratio", 9) < 1.0
        price[t] = r["ice_capex_usd"] * (1 + margin) / cfg["it_mw"] if sells else 0.0
    rev = []
    for gw, adopt, mix in zip(cfg["gw_per_year"], cfg["adoption"], cfg["coolant_mix"]):
        usd_per_mw = sum(share * price[float(t)] for t, share in mix.items())
        rev.append(gw * 1e3 * adopt * usd_per_mw)
    return rev, price


# ---------------------------------------------------------------- permafrost and space: model Monte Carlo
def model_percentiles(root: Path, spec: dict) -> dict:
    """P10 / P50 / P90 of last-year revenue over the model's own input ranges ($/yr)."""
    for m in [k for k in list(sys.modules) if k == "tea" or k.startswith("tea.")]:
        del sys.modules[m]
    sys.path.insert(0, str(root))
    try:
        from tea.framework.uncertainty import monte_carlo, percentile
        from tea.inputs import base_values, load_params
        mod = importlib.import_module(f"tea.{spec['project']}")
        drop = spec.get("drop_streams", [])

        def revenue(v):
            last = mod.run(v).years[-1]
            return last.revenue - sum(last.revenue_by_stream.get(s, 0.0) for s in drop)

        values = []
        for f in spec["inputs"]:
            params = {**load_params(root / "inputs" / "conventions.toml"), **load_params(root / "inputs" / f)}
            values += monte_carlo(params, base_values(params), revenue, draws=spec["draws"])
        return {q: percentile(values, p) for q, p in (("p10", 0.1), ("p50", 0.5), ("p90", 0.9))}
    finally:
        sys.path.remove(str(root))
        for m in [k for k in list(sys.modules) if k == "tea" or k.startswith("tea.")]:
            del sys.modules[m]


# ---------------------------------------------------------------- chart
def pies(rev: dict, line: float, path: Path) -> None:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.patches import Circle, Patch
    from matplotlib.lines import Line2D

    plt.rcParams["font.family"] = ["Liberation Sans", "DejaVu Sans"]
    ink, muted = "#1d2733", "#5f6b78"
    fig = plt.figure(figsize=(4.55, 3.4), dpi=300)
    ax = fig.add_axes([0, 0, 1, 1])
    ax.set_xlim(0, 4.55); ax.set_ylim(0, 3.4); ax.set_aspect("equal"); ax.axis("off")
    totals = [sum(rev[a][i] for a in APPS) for i in range(3)]
    r_max = 0.85
    scale = r_max / math.sqrt(max(totals))
    r_line = scale * math.sqrt(line)
    cx, cy = (0.6, 1.8, 3.6), 1.62
    for i, (x, tot) in enumerate(zip(cx, totals)):
        ax.add_patch(Circle((x, cy), r_line, fill=False, ls=(0, (3, 3)), lw=0.6, ec="#898781"))
        r = scale * math.sqrt(tot)
        a = 90.0
        for app in APPS:
            v = rev[app][i]
            if v <= 0:
                continue
            w = 360 * v / tot
            ax.add_patch(matplotlib.patches.Wedge((x, cy), r, a - w, a, fc=COLOR[app], ec="white", lw=0.6))
            a -= w
        ax.text(x, 0.48, SCEN[i], ha="center", va="center", fontsize=8.5, weight="bold", color=ink)
        label = f"~${tot / 1e9:.1f}B/yr" if tot >= 1e9 else f"~${tot / 1e6:.0f}M/yr"
        ax.text(x, 0.25, label, ha="center", va="center", fontsize=7.5, color=muted)
    ax.text(cx[0], cy + r_line + 0.06, "$1B/yr", ha="center", va="bottom", fontsize=6.5, color=muted)
    handles = [Patch(fc=COLOR[a], label=NAME[a]) for a in APPS]
    handles.append(Line2D([], [], marker="o", ls="", mfc="none", mec="#898781", ms=6, label="$1B/yr line"))
    fig.legend(handles=handles, loc="upper left", bbox_to_anchor=(0.0, 1.0), ncol=3, frameon=False,
               fontsize=6.5, handlelength=1.0, handleheight=1.0, columnspacing=1.2, labelcolor=ink)
    fig.savefig(path, transparent=True)
    plt.close(fig)


# ---------------------------------------------------------------- main
def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--rerun-sweep", action="store_true", help="re-run the ND ice-bank coolant sweep")
    ap.add_argument("--rerun-mc", action="store_true", help="re-run the permafrost (and space) Monte Carlo")
    ap.add_argument("--space-repo", type=Path, help="path to In-Space-Cooling-and-Manufacturing (with --rerun-mc)")
    ap.add_argument("--years", type=int, default=12, help="synthetic weather years in the sweep")
    a = ap.parse_args(argv)
    with open(ROOT / "inputs" / "market_scenarios.toml", "rb") as f:
        cfg = tomllib.load(f)
    OUT.mkdir(parents=True, exist_ok=True)
    margin = cfg["meta"]["margin"]

    sweep_path = OUT / "coolant_sweep.json"
    if a.rerun_sweep or not sweep_path.exists():
        sweep_path.write_text(json.dumps(coolant_sweep(cfg["cold_storage"], a.years), indent=1) + "\n")
    sweep = json.loads(sweep_path.read_text())

    mc_path = OUT / "monte_carlo.json"
    mc = json.loads(mc_path.read_text()) if mc_path.exists() else {}
    if a.rerun_mc or "permafrost" not in mc:
        mc["permafrost"] = model_percentiles(ROOT, cfg["permafrost"])
        mc["permafrost"]["source"] = "tea/thermosyphon_platform.py, glacier grants removed"
    if a.space_repo and (a.rerun_mc or "space" not in mc):
        mc["space"] = model_percentiles(a.space_repo.resolve(), cfg["space"])
        mc["space"]["source"] = "In-Space-Cooling-and-Manufacturing tea/space_radiators.py, both spin rates pooled"
    if "space" not in mc:
        sys.exit("No space Monte Carlo on record: pass --rerun-mc --space-repo PATH")
    mc_path.write_text(json.dumps(mc, indent=1) + "\n")

    cold, price = cold_storage_revenue(cfg["cold_storage"], sweep, margin)
    w, g = cfg["wells"], cfg["glacier"]
    rev = dict(cold_storage=cold,
               wells=[n * w["usd_per_well"] for n in w["wells_per_year"]],
               permafrost=[mc["permafrost"][q] for q in ("p10", "p50", "p90")],
               glacier=[n * g["usd_per_unit"] for n in g["units_per_year"]],
               space=[mc["space"][q] for q in ("p10", "p50", "p90")])
    rev = {k: [max(0.0, x) for x in v] for k, v in rev.items()}
    totals = [sum(rev[k][i] for k in APPS) for i in range(3)]

    with open(OUT / "scenarios.csv", "w", newline="") as f:
        wr = csv.writer(f)
        wr.writerow(["application", *[s.lower() + "_usd_yr" for s in SCEN]])
        for k in APPS:
            wr.writerow([k, *[round(x) for x in rev[k]]])
        wr.writerow(["total", *[round(x) for x in totals]])

    line = cfg["meta"]["big_enough_usd_yr"]
    pies(rev, line, OUT / "revenue_pies.png")

    m = lambda x: f"${x / 1e6:,.0f}M" if x < 1e9 else f"${x / 1e9:.2f}B"
    L = ["# Market scenarios: yearly revenue at full scale (~2041)\n",
         "Generated by `python scripts/market_scenarios.py` from `inputs/market_scenarios.toml`.\n",
         "![Revenue pies](revenue_pies.png)\n",
         "| Application | Bear | Median | Bull |", "|---|---|---|---|"]
    L += [f"| {NAME[k]} | {' | '.join(m(x) for x in rev[k])} |" for k in APPS]
    L += [f"| **Total** | {' | '.join('**' + m(x) + '**' for x in totals)} |",
          f"\nScenarios that clear the ${line / 1e9:.0f}B/yr line: "
          + (", ".join(s for s, t in zip(SCEN, totals) if t >= line) or "none") + ".\n",
          "## Seasonal cold storage: North Dakota ice-only pit by facility-water temperature\n",
          "Cheapest reliable ice-only design for a 100 MW data center in Fargo, plant sized to the worst-hour trim. "
          "Ratio = ice-bank annual cost / chiller annual cost, land under the pit included. "
          f"Sale = whole ice pit at NOAK cost + {margin:.0%}.\n",
          "| Supply °C | Ratio | Units | Depth | Land | Land cost | Ice-pit capex | Sale per MW IT |",
          "|---|---|---|---|---|---|---|---|"]
    for r in sweep:
        if "ratio" not in r:
            L.append(f"| {r['supply_c']:.0f} | {r.get('note', 'no feasible design')} | | | | | | |")
            continue
        L.append(f"| {r['supply_c']:.0f} | {r['ratio']:.2f} | {r['n_units']:,} | {r['depth_m']:.0f} m | "
                 f"{r['land_ha']:.1f} ha | ${r['land_usd'] / 1e6:.2f}M (${r['land_usd_yr'] / 1e3:,.0f}k/yr) | "
                 f"${r['ice_capex_usd'] / 1e6:.1f}M | "
                 + (f"${price[r['supply_c']] / 1e3:,.0f}k |" if price[r['supply_c']] else "no sale |"))
    c = cfg["cold_storage"]
    L += ["\nScenario inputs: " + "; ".join(
          f"{s} {gw:g} GW/yr x {ad:.0%} adoption, mix {', '.join(f'{v:.0%} at {t} °C' for t, v in mx.items())}"
          for s, gw, ad, mx in zip(SCEN, c["gw_per_year"], c["adoption"], c["coolant_mix"]))
          + f". Sites at {c['no_sale_at_or_above_c']:.0f} °C or warmer do not buy.\n",
          "## Other applications\n",
          f"- **Wells:** {w['wells_per_year']} wells/yr x ${w['usd_per_well'] / 1e6:.2f}M.",
          f"- **Glacier:** {g['units_per_year']} units/yr x ${g['usd_per_unit'] / 1e3:.0f}k (hardware + install).",
          f"- **Permafrost:** P10 / P50 / P90 of {mc['permafrost']['source']}.",
          f"- **Space:** P10 / P50 / P90 of {mc['space']['source']}.",
          "\nThe bull pie adds every application's best case together; the chance of all of them at once is far "
          "lower than any single P90.\n"]
    (OUT / "summary.md").write_text("\n".join(L))
    print("\n".join(L))


if __name__ == "__main__":
    main()
