"""Standardised cooling cadastre (/de/maps?ansicht=kataster): fixed layers, filters and scenarios, no language model.

The side panel sends its whole state (area, scenario, filters, layer, ranking); this module turns it into the same
calls the chat tools make (color_buildings for the map, one key-figure query, the ranking from the coloured values),
so the cadastre and the chat give the same numbers. Proposal: Entwicklung_Kataster/
Kataster_feste_Ansicht_Leiste_Vorschlag_2026-12-15.md (Gerüst = step 1: area, scenario, layer A1, filters usage /
year / capacity, key figures, ranking)."""
from __future__ import annotations

import json
import re

from sqlalchemy import text
from sqlalchemy.orm import Session

from . import cooling
from .analysis import _BASE, METRICS, _area_sql, _filter_sql, color_buildings
from .frames import field, frame
from .tools import _address_uuids, resolve_place

# Layer A1 (cooling demand, assumption) for now; more layers follow the proposal step by step
LAYERS = ("cooling_demand", "cooling_specific", "cooling_capacity")

# Quick choices of usage: fixed lists, so every user gets the same buildings for "Schulen und Kitas"
USAGE_GROUPS: dict[str, dict] = {
    "wohnen": {"usage_zone_type": "Wohngebaeude"},
    "buero_verwaltung": {"usage_zone_type": "Buero"},
    "schulen_kitas": {"building_function": ["schule", "kita"]},
    "hochschule": {"building_function": ["hochschule"]},
    "krankenhaus": {"building_function": ["krankenhaus"]},
    "pflege": {"building_function": ["pflegeheim"]},
    "sensibel": {"building_function": ["schule", "kita", "krankenhaus", "pflegeheim"]},
    "handel": {"usage_zone_type": "Handelsgebaeude"},
    "produktion": {"usage_zone_type": "Produktions"},
    "rechenzentren": {"data_center": True},
}

# Key figures: one query, the same SQL as aggregate_buildings (analysis.METRICS)
KPIS = ("building_count", "cooling_demand", "cooling_capacity", "electricity_demand_cooling", "chiller_capacity",
        "cooling_actual")
MAX_RADIUS_M = 10000
MAX_TOP_N = 50


def _num(v) -> float | None:
    try:
        return float(v) if v is not None and v != "" else None
    except (TypeError, ValueError):
        return None


def _buffered(db: Session, geom_sql: str, params: dict, radius_m: float) -> dict:
    """GeoJSON (4326) of a geometry (SRID 25833 SQL) buffered by radius_m."""
    params["r"] = max(0.0, min(radius_m, MAX_RADIUS_M))
    g = db.execute(text(f"SELECT ST_AsGeoJSON(ST_Transform(ST_Buffer(({geom_sql}), :r), 4326), 6) AS g"), params).one().g
    return json.loads(g)


def _locate(db: Session, q: str) -> tuple[str, object, str]:
    """('address', building ids, label) or ('place', GeoJSON geometry, label). With a house number the address
    comes first; without one a named place ('Tiergarten' = the park, not Tiergartenstraße), then a street."""
    def address():
        uuids, label = _address_uuids(db, q)
        return ("address", uuids, label) if uuids else None

    def place():
        hit = resolve_place(q)
        return ("place", hit["geometry"], hit["label"]) if hit else None

    order = (address, place) if re.search(r"\d", q) else (place, address)
    for look in order:
        found = look()
        if found:
            return found
    raise LookupError(f"Adresse oder Ort '{q}' wurde in Berlin nicht gefunden")


def resolve_area(db: Session, area: dict, polygon: dict | None) -> tuple[dict, dict | None, list[str]]:
    """Panel area -> (tool arguments, search polygon, notes). Raises LookupError for an unknown address/place."""
    kind = area.get("kind") or "view"
    notes: list[str] = []
    if kind == "berlin":
        return {"scope": "berlin"}, None, notes
    if kind == "district":
        names = [d for d in (area.get("districts") or []) if d]
        return ({"districts": names} if names else {}), None, notes
    if kind == "postcode":
        codes = [str(p).strip() for p in (area.get("postcodes") or []) if str(p).strip().isdigit()]
        return ({"postcodes": codes} if codes else {}), None, notes
    if kind == "address":
        q = (area.get("query") or "").strip()
        if not q:
            return {}, None, notes
        hit = _locate(db, q)
        if hit[0] == "address":
            notes.append(f"Adresse: {hit[2]}")
            return {"address": q}, None, notes
        notes.append(f"Ort: {hit[2]}")
        return {"place": q}, None, notes
    if kind == "radius":
        q = (area.get("query") or "").strip()
        radius = _num(area.get("radius_m")) or 1000
        if not q:
            return {}, None, notes
        params: dict = {}
        kind_, value, label = _locate(db, q)
        if kind_ == "address":
            params["u"] = value
            geom = "SELECT ST_Union(geom) FROM emc.building WHERE uuid = ANY(:u)"
        else:
            params["g"] = json.dumps(value)
            geom = "SELECT ST_Transform(ST_SetSRID(ST_GeomFromGeoJSON(:g), 4326), 25833)"
        notes.append(f"Umkreis {radius / 1000:.1f} km um {label}".replace(".", ","))
        return {}, _buffered(db, geom, params, radius), notes
    if kind == "drawn" and polygon:
        buffer = _num(area.get("buffer_m"))
        if polygon.get("type") != "Polygon":
            if not buffer:
                raise LookupError("Für einen gezeichneten Punkt oder eine Linie bitte einen Puffer in Metern angeben")
            params = {"g": json.dumps(polygon)}
            return {}, _buffered(db, "SELECT ST_Transform(ST_SetSRID(ST_GeomFromGeoJSON(:g), 4326), 25833)", params,
                                 buffer), notes
        return {}, polygon, notes
    return {}, None, notes  # visible map section


def filter_args(filters: dict) -> dict:
    """Panel filters -> tool arguments (the same names the chat tools take)."""
    out: dict = {}
    group = USAGE_GROUPS.get(filters.get("usage") or "")
    if group:
        out.update(group)
    for key, arg in (("min_year", "min_year_built"), ("max_year", "max_year_built")):
        v = _num(filters.get(key))
        if v is not None:
            out[arg] = int(v)
    for key in ("min_cooling_capacity_kw", "max_cooling_capacity_kw", "min_cooling_demand", "max_cooling_demand"):
        v = _num(filters.get(key))
        if v is not None:
            out[key] = v
    if filters.get("has_chiller") in (True, False):
        out["has_chiller"] = filters["has_chiller"]
    if filters.get("owner") == "land_berlin":
        out["owner"] = "land_berlin"
    return out


def scenario_args(sc: dict) -> dict:
    out: dict = {}
    if sc.get("climate") in cooling.CLIMATES:
        out["climate"] = sc["climate"]
    if _num(sc.get("year")) is not None:
        out["year"] = int(_num(sc["year"]))
    if isinstance(sc.get("measures"), list):
        out["measures"] = [m for m in sc["measures"] if m in cooling.MEASURES]
    if _num(sc.get("setpoint")) in cooling.SETPOINTS:
        out["setpoint"] = _num(sc["setpoint"])
    return out


def key_figures(db: Session, bbox: str | None, polygon: dict | None, args: dict) -> list[dict]:
    """All key figures of the filtered buildings in one query."""
    a = dict(args)
    sc = cooling.scenario(a.pop("climate", None), a.pop("year", None), a.pop("measures", None), a.pop("setpoint", None))
    params: dict = {}
    cooling.bind(db, params, sc)
    join, where_area = _area_sql(params, bbox, polygon, a.pop("districts", None), a.pop("scope", None), False,
                                 a.pop("postcodes", None))
    where_filter = _filter_sql(params, a.pop("usage_zone_type", None), a.pop("min_year_built", None),
                               a.pop("max_year_built", None), db, a.pop("building_function", None), None, **a)
    cols = ", ".join(f"{METRICS[k][0]} AS {k}" for k in KPIS if k != "building_count")
    r = db.execute(text(f"SELECT COUNT(*) AS building_count, COUNT(cact.uuid) AS with_chiller, {cols} "
                        f"{_BASE} {join} WHERE 1=1 {where_area} {where_filter}"), params).one()
    out = []
    for k in KPIS:
        f = METRICS[k][1]
        v = getattr(r, k)
        out.append({"name": k, "label": f["label"], "unit": f.get("unit"), "value": round(float(v), 1) if v is not None else None})
    n = r.building_count or 0
    out.insert(1, {"name": "with_chiller", "label": "davon mit erkannter Kälteanlage", "unit": "Gebäude",
                   "value": r.with_chiller, "share": round(100 * r.with_chiller / n, 1) if n else None})
    return out


def _positions(db: Session, uuids: list[str]) -> dict:
    if not uuids:
        return {}
    rows = db.execute(text("SELECT uuid, ST_X(p) AS lon, ST_Y(p) AS lat FROM (SELECT uuid, ST_Transform("
                           "ST_PointOnSurface(geom), 4326) AS p FROM emc.building WHERE uuid = ANY(:u)) s"), {"u": uuids}).all()
    return {r.uuid: (round(r.lon, 6), round(r.lat, 6)) for r in rows}


def _extent(db: Session, uuids: list[str]) -> list[float] | None:
    """[min_lon, min_lat, max_lon, max_lat] of the coloured buildings, so the map can fly to a new area."""
    if not uuids:
        return None
    r = db.execute(text("SELECT ST_XMin(e) AS x0, ST_YMin(e) AS y0, ST_XMax(e) AS x1, ST_YMax(e) AS y1 FROM ("
                        "SELECT ST_Transform(ST_SetSRID(ST_Extent(geom), 25833), 4326) AS e FROM emc.building "
                        "WHERE uuid = ANY(:u)) s"), {"u": uuids}).one()
    return [round(v, 6) for v in (r.x0, r.y0, r.x1, r.y1)] if r.x0 is not None else None


def run_kataster(db: Session, state: dict, bbox: str | None, polygon: dict | None) -> dict:
    area_args, search_polygon, notes = resolve_area(db, state.get("area") or {}, polygon)
    args = {**area_args, **scenario_args(state.get("scenario") or {}), **filter_args(state.get("filters") or {})}
    layer = state.get("layer") if state.get("layer") in LAYERS else "cooling_demand"
    top_n = max(1, min(int(_num((state.get("ranking") or {}).get("top_n")) or 10), MAX_TOP_N))

    colored = color_buildings(db, bbox, search_polygon, metric=layer, **args)
    if "error" in colored:
        raise LookupError(colored["error"])
    fr = colored["frame"]
    kpis = key_figures(db, bbox, search_polygon, args)

    rows = fr["rows"][:top_n]
    pos = _positions(db, [r["bldg_uuid"] for r in rows])
    for r in rows:
        r["lon"], r["lat"] = pos.get(r["bldg_uuid"], (None, None))
    value_field = next(f for f in fr["fields"] if f["name"] == "value")
    ranking = frame("features", [field("rank", "ordinal", "Rang"), field("address", "nominal", "Adresse"),
                                 field("building_function", "nominal", "Gebäudefunktion (ALKIS)"), value_field],
                    rows, [s["id"] for s in fr["sources"]], ids=[r["bldg_uuid"] for r in rows], total=fr.get("total"), notes=[])
    extent = _extent(db, [f["properties"]["bldg_uuid"] for f in colored["geojson"]["features"]])
    return {
        "extent": extent,
        "layer": colored["layer"],
        "geojson": {**colored["geojson"], "color_by": None},
        "legend": {"label": value_field["label"], "unit": value_field.get("unit")},
        "kpis": kpis,
        "ranking": ranking,
        "scenario": cooling.label(cooling.scenario(args.get("climate"), args.get("year"), args.get("measures"),
                                                   args.get("setpoint"))),
        "area_polygon": search_polygon,
        "notes": notes + fr.get("notes", []),
    }
