"""Answer controls (Regler, ?regler=1): up to two small sliders or option rows under a chat answer that change one
value of the tool call behind it (threshold, radius, usage, number listed). The answer is then recomputed by
calling the same tool again directly (/api/answer), without the language model, so the numbers stay those of the
chat's own tools.

Which controls an answer gets is decided by a fixed rule per tool (not by the model), in this order:
  1 threshold   2 radius   3 usage   4 top n
A control only appears for a value the call actually used (or one the tool always has, e.g. the radius of
cool_places), so plain answers (one building, one number) get none.

Each control: {"key", "kind": "slider" | "chips", "label", "options": [{"label", "args"}], "value": index}.
An option's args are a patch for the call's args; None removes the argument.
"""
from __future__ import annotations

from .tools import _fold_umlauts

MAX_CONTROLS = 2

_L = {
    "de": {
        "capacity": "Kälteleistung ≥", "demand": "Kältebedarf ≥", "pet": "Hitzebelastung (PET 14 Uhr)",
        "chiller_capacity": "Anlagenleistung ≥", "limit_c": "Innentemperatur über", "days": "an mehr als … Tagen",
        "distance": "Umkreis", "buffer": "Abstand", "network_distance": "Netze im Umkreis",
        "usage": "Nutzung", "top": "Anzahl", "all": "alle",
        "pet_29": "mäßig (≥ 29 °C)", "pet_35": "stark (≥ 35 °C)", "pet_41": "extrem (≥ 41 °C)",
        "u_all": "alle", "u_res": "Wohngebäude", "u_sens": "sensible Gebäude", "u_school": "Schulen", "u_kita": "Kitas",
        "u_hosp": "Krankenhäuser", "u_care": "Pflegeheime", "u_office": "Büro",
    },
    "en": {
        "capacity": "Cooling capacity ≥", "demand": "Cooling demand ≥", "pet": "Heat stress (PET 2 pm)",
        "chiller_capacity": "Unit capacity ≥", "limit_c": "Indoor temperature above", "days": "on more than … days",
        "distance": "Radius", "buffer": "Distance", "network_distance": "Networks within",
        "usage": "Usage", "top": "Number", "all": "all",
        "pet_29": "moderate (≥ 29 °C)", "pet_35": "strong (≥ 35 °C)", "pet_41": "extreme (≥ 41 °C)",
        "u_all": "all", "u_res": "residential", "u_sens": "sensitive buildings", "u_school": "schools", "u_kita": "daycare",
        "u_hosp": "hospitals", "u_care": "care homes", "u_office": "office",
    },
}

USAGE_TOOLS = {"find_buildings", "color_buildings", "aggregate_buildings", "indoor_overheating", "cooling_scenarios",
               "monthly_profile", "density_grid"}

# (label key, args patch): usage_zone_type and building_function exclude each other in a choice
_USAGE_OPTIONS = [
    ("u_all", {"usage_zone_type": None, "building_function": None}),
    ("u_res", {"usage_zone_type": "Wohngebäude", "building_function": None}),
    ("u_sens", {"usage_zone_type": "sensibel", "building_function": None}),
    ("u_school", {"usage_zone_type": None, "building_function": "Schule"}),
    ("u_kita", {"usage_zone_type": None, "building_function": "Kita"}),
    ("u_hosp", {"usage_zone_type": None, "building_function": "Krankenhaus"}),
    ("u_care", {"usage_zone_type": None, "building_function": "Pflegeheim"}),
    ("u_office", {"usage_zone_type": "Bürogebäude", "building_function": None}),
]


def _num(v: float, lang: str, digits: int = 1) -> str:
    s = f"{v:,.{digits}f}".rstrip("0").rstrip(".") if digits else f"{v:,.0f}"
    return s.replace(",", "X").replace(".", ",").replace("X", ".") if lang == "de" else s


def _kw(v: float, lang: str) -> str:
    return f"{_num(v / 1000, lang, 2)} MW" if v >= 1000 else f"{_num(v, lang, 0)} kW"


def _kwh(v: float, lang: str) -> str:
    return f"{_num(v / 1e6, lang, 1)} GWh/a" if v >= 1e6 else f"{_num(v / 1000, lang, 0)} MWh/a"


def _m(v: float, lang: str) -> str:
    return f"{_num(v / 1000, lang, 1)} km" if v >= 1000 else f"{_num(v, lang, 0)} m"


def _slider(key: str, label: str, param: str, stops: list[float], current, fmt, lang: str) -> dict | None:
    """Slider over fixed stops; a current value between stops is added as its own stop."""
    try:
        cur = float(current)
    except (TypeError, ValueError):
        return None
    vals = sorted(set(stops) | {cur})
    cast = int if all(float(v).is_integer() for v in vals) else float
    return {"key": key, "kind": "slider", "label": label,
            "options": [{"label": fmt(v, lang), "args": {param: cast(v)}} for v in vals],
            "value": vals.index(cur)}


def _chips(key: str, label: str, options: list[tuple[str, dict]], args: dict) -> dict | None:
    """Option row; the option whose patch matches the call is selected (a value the row does not offer is added)."""
    def same(patch: dict) -> bool:
        return all(_norm(args.get(k)) == _norm(v) for k, v in patch.items())
    opts = [{"label": lbl, "args": patch} for lbl, patch in options]
    idx = next((i for i, o in enumerate(opts) if same(o["args"])), None)
    if idx is None:
        return None
    return {"key": key, "kind": "chips", "label": label, "options": opts, "value": idx}


def _norm(v):
    if v is None or v == "" or v == []:
        return None
    if isinstance(v, str):
        return _fold_umlauts(v).strip().lower()
    return v


def _usage(args: dict, t: dict) -> dict | None:
    uz, bf = args.get("usage_zone_type"), args.get("building_function")
    if not (uz or bf):
        return None
    options = [(t[k], p) for k, p in _USAGE_OPTIONS]
    known = any(all(_norm(args.get(k)) == _norm(v) for k, v in p.items()) for _, p in _USAGE_OPTIONS)
    if not known:  # the call's own wording first, so the answer shown stays selectable
        options.insert(1, (str(bf or uz), {"usage_zone_type": uz if not bf else None, "building_function": bf}))
    return _chips("usage", t["usage"], options, args)


def _top(key_param: str, args: dict, stops: list[int], t: dict, default: int | None) -> dict | None:
    cur = args.get(key_param, default)
    if cur is None:
        return None
    try:
        cur = int(cur)
    except (TypeError, ValueError):
        return None
    vals = sorted(set(stops) | {cur})
    return {"key": "top", "kind": "chips", "label": t["top"],
            "options": [{"label": str(v), "args": {key_param: v}} for v in vals], "value": vals.index(cur)}


def controls_for(tool: str | None, args: dict | None, lang: str = "de") -> list[dict]:
    """The controls for one tool call, most useful first, at most MAX_CONTROLS."""
    if not tool or not isinstance(args, dict):
        return []
    lang = "en" if (lang or "de").lower().startswith("en") else "de"
    t = _L[lang]
    has = lambda k: args.get(k) not in (None, "", [])  # noqa: E731
    out: list[dict | None] = []

    # 1 threshold
    if tool == "find_buildings":
        if has("min_cooling_capacity_kw"):
            out.append(_slider("capacity", t["capacity"], "min_cooling_capacity_kw",
                               [50, 100, 250, 500, 1000, 2000, 3000, 5000, 10000], args["min_cooling_capacity_kw"], _kw, lang))
        if has("min_cooling_demand"):
            out.append(_slider("demand", t["demand"], "min_cooling_demand",
                               [50_000, 100_000, 250_000, 500_000, 1_000_000, 2_500_000, 5_000_000],
                               args["min_cooling_demand"], _kwh, lang))
        if has("min_pet_14h"):
            out.append(_chips("pet", t["pet"], [(t["pet_29"], {"min_pet_14h": 29}), (t["pet_35"], {"min_pet_14h": 35}),
                                                (t["pet_41"], {"min_pet_14h": 41})], args)
                       or _slider("pet", t["pet"], "min_pet_14h", [29, 35, 41], args["min_pet_14h"],
                                  lambda v, _l: f"≥ {_num(v, _l, 0)} °C", lang))
    elif tool == "find_chillers" and has("min_capacity_kw"):
        out.append(_slider("chiller_capacity", t["chiller_capacity"], "min_capacity_kw",
                           [10, 25, 50, 100, 250, 500, 1000], args["min_capacity_kw"], _kw, lang))
    elif tool == "indoor_overheating":
        out.append(_chips("limit_c", t["limit_c"],
                          [(f"{c} °C", {"threshold_c": c}) for c in (26, 28, 30, 32)], {"threshold_c": 30, **args}))
        if not args.get("compare_measures"):
            out.append(_slider("days", t["days"], "min_days", [1, 5, 10, 20, 30, 50], args.get("min_days", 10),
                               lambda v, _l: _num(v, _l, 0), lang))

    # 2 radius
    if tool == "find_buildings" and has("near_place") and has("max_distance_m"):
        out.append(_slider("distance", t["distance"], "max_distance_m", [500, 1000, 2000, 3000, 5000, 10000],
                           args["max_distance_m"], _m, lang))
    if tool in ("find_buildings", "find_chillers", "find_trees", "find_parcels") and has("buffer_distance_m"):
        out.append(_slider("buffer", t["buffer"], "buffer_distance_m", [10, 25, 50, 100, 250, 500, 1000],
                           args["buffer_distance_m"], _m, lang))
    if tool == "cool_places":
        out.append(_slider("distance", t["distance"], "max_distance_m", [500, 1000, 2000, 5000, 10000, 15000],
                           args.get("max_distance_m", 2000), _m, lang))
    if tool == "existing_networks":
        out.append(_slider("distance", t["network_distance"], "max_distance_m", [0, 250, 500, 1000, 2000, 5000],
                           args.get("max_distance_m", 500), _m, lang))

    # 3 usage
    if tool in USAGE_TOOLS:
        out.append(_usage(args, t))

    # 4 top n
    if tool == "find_buildings" and has("sort_by") and has("limit") and int(args["limit"]) <= 100:
        out.append(_top("limit", args, [10, 25, 50, 100], t, None))
    elif tool == "find_chillers" and has("limit") and int(args["limit"]) <= 100:
        out.append(_top("limit", args, [10, 25, 50, 100], t, None))
    elif tool in ("heat_stress_map", "indoor_overheating"):
        out.append(_top("top_n", args, [10, 20, 50, 100], t, 20))
    elif tool == "cool_places":
        out.append(_top("top_n", args, [3, 5, 10, 20], t, 5))
    elif tool == "aggregate_buildings" and has("top_n"):
        out.append(_top("top_n", args, [5, 10, 15, 25], t, None))

    return [c for c in out if c][:MAX_CONTROLS]


_NOUN = {"buildings": ("Gebäude", "buildings"), "building_values_cool": ("Gebäude", "buildings"),
         "building_values_warm": ("Gebäude", "buildings"), "chillers": ("Kälteanlagen", "chillers"),
         "trees": ("Bäume", "trees"), "parcels": ("Flurstücke", "parcels")}


# tools whose frame total is the number of matches (elsewhere, e.g. indoor_overheating, it counts every building
# assessed, which would read as a hit count)
_COUNTING_TOOLS = {"find_buildings", "find_chillers", "find_trees", "find_parcels", "cool_places"}


def summary(frame: dict | None, layer: str | None, lang: str = "de", tool: str | None = None) -> str | None:
    """Short result line shown next to the controls after a change, e.g. '6 Gebäude'."""
    if tool not in _COUNTING_TOOLS or not isinstance(frame, dict) or frame.get("kind") != "features":
        return None
    en = (lang or "de").lower().startswith("en")
    noun = _NOUN.get(layer or "", ("Treffer", "results"))[1 if en else 0]
    total = frame.get("total")
    if total is None:
        return None
    return f"{_num(total, 'en' if en else 'de', 0)} {noun}"
