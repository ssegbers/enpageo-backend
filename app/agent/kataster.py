"""Standardised cooling cadastre (/de/maps?ansicht=kataster): fixed layers, filters and scenarios, no language model.

The side panel sends its whole state (area, scenario, filters, layer, ranking); this module turns it into the same
calls the chat tools make (color_buildings for the map, one key-figure query, the ranking from the coloured values),
so the cadastre and the chat give the same numbers. Proposal: Entwicklung_Kataster/
Kataster_feste_Ansicht_Leiste_Vorschlag_2026-12-15.md (Gerüst = step 1: area, scenario, layer A1, filters usage /
year / capacity, key figures, ranking; step 2: cooling units and urban climate; step 3: scenario comparison,
cooling supply actual / full / full for one usage, building profile; step 4: grouping, comparison of two scenarios
A/B with the difference on the map, prioritisation by a fixed, disclosed rule)."""
from __future__ import annotations

import json
import re

from sqlalchemy import text
from sqlalchemy.orm import Session

from . import cooling
from .analysis import (_BASE, CHILLER_COLOR_METRICS, CHILLER_GROUPS, GROUPS, INDOOR_JOIN, PERIODS, METRICS, PASSIVE, PLACEHOLDER_NOTE,
                       _area_sql, _filter_sql, _indoor_delta, aggregate_buildings, color_buildings, cool_places,
                       cooling_scenarios, heat_stress_map, retrofit_path, street_trees_scenario)
from .frames import field, frame
from .tools import (CHILLER_CAPACITY_NOTE, CHILLER_CLASS_LABEL, COOLING_ACTUAL_NOTE, OWNER_EXPR, _address_uuids, _build_search_geom_expr, district_condition,
                    resolve_place)

# The map shows one main layer at a time (cesiumMap has one result layer); the panel's other map overlays (all
# chillers, trees) are the map's own and can be combined freely.
# Buildings coloured by a value: A cooling demand (assumption), B detected chillers per building, G heat at the building
BUILDING_LAYERS = ("cooling_demand", "cooling_specific", "cooling_capacity", "chiller_capacity", "cooling_actual",
                   "electricity_cooling", "cooling_coverage", "pet_14h", "t_air_04h", "priority")
# E the detected units themselves (roof objects), coloured by a value or their kind
CHILLER_LAYERS = {f"chillers_{m}": m for m in CHILLER_COLOR_METRICS}
# G urban climate areas (climate model 2022, current state): heat by day / night, coolest green spaces nearby
CLIMATE_LAYERS = ("heat_day", "heat_night", "cool_places")
CLIMATE_AREAS = ("settlement", "streets", "green")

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
            # scope berlin: the address alone selects, not also the visible map section (bbox)
            return {"address": q, "scope": "berlin"}, None, notes
        notes.append(f"Ort: {hit[2]}")
        return {"place": q, "scope": "berlin"}, None, notes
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
    v = _num(filters.get("min_pet_14h"))
    if v is not None:
        out["min_pet_14h"] = v
    if filters.get("heat_vulnerable") is True:
        out["heat_vulnerable"] = True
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


# Cooling supply (proposal ② "Kälteversorgung"), one definition for every electricity output of the cadastre:
# actual = only the detected units (estimate), full = every building meets its demand with chillers (assumption),
# full_for = full for one usage group, the actual units elsewhere
SUPPLY_ACTUAL_ELEC = "COALESCE(cact.electricity_kwh_mean, 0)"
SUPPLY_ACTUAL_POWER = "COALESCE(cact.capacity_kw_mean * cact.electricity_kwh_mean / NULLIF(cact.cooling_kwh_mean, 0), 0)"
SUPPLY_LABEL = {"actual": "Ist (erkannte Anlagen)", "full": "Vollversorgung", "full_for": "Vollversorgung nur für"}
SUPPLY_NOTE = ("Kälteversorgung: Ist = nur die im Luftbild erkannten Anlagen (Schätzung); Vollversorgung = jedes Gebäude "
               "deckt seinen Kältebedarf (Annahme) mit Kompressionskälte, Strom = Bedarf / Leistungszahl je Nutzung; "
               "Vollversorgung nur für eine Nutzung = diese voll, alle anderen wie heute. Elektrische Spitzenleistung "
               "als Summe der Gebäude, ohne Gleichzeitigkeit.")


def _usage_sql(db: Session, params: dict, usage: str | None) -> str | None:
    """SQL condition of a quick usage group, its parameters renamed so they cannot clash with the filters'."""
    group = USAGE_GROUPS.get(usage or "")
    if not group:
        return None
    p: dict = {}
    extra = {"data_center": True} if group.get("data_center") else {}
    cond = _filter_sql(p, group.get("usage_zone_type"), None, None, db, group.get("building_function"), None, **extra)
    for k in sorted(p, key=len, reverse=True):
        cond = re.sub(rf":{k}\b", f":su_{k}", cond)
        params[f"su_{k}"] = p[k]
    return f"(true {cond})"


def supply_exprs(db: Session, params: dict, supply: dict | None) -> tuple[str, str, str]:
    """(annual electricity, electric peak power, label) of the chosen cooling supply."""
    sup = supply or {}
    mode = sup.get("mode") if sup.get("mode") in SUPPLY_LABEL else "actual"
    if mode == "full":
        return cooling.ELEC, cooling.POWER, SUPPLY_LABEL["full"]
    cond = _usage_sql(db, params, sup.get("usage")) if mode == "full_for" else None
    if cond is None:
        return SUPPLY_ACTUAL_ELEC, SUPPLY_ACTUAL_POWER, SUPPLY_LABEL["actual"]
    return (f"CASE WHEN {cond} THEN COALESCE({cooling.ELEC}, 0) ELSE {SUPPLY_ACTUAL_ELEC} END",
            f"CASE WHEN {cond} THEN COALESCE({cooling.POWER}, 0) ELSE {SUPPLY_ACTUAL_POWER} END",
            f"{SUPPLY_LABEL['full_for']} {USAGE_LABEL.get(sup.get('usage'), sup.get('usage'))}")


USAGE_LABEL = {"wohnen": "Wohnen", "buero_verwaltung": "Büro und Verwaltung", "schulen_kitas": "Schulen und Kitas",
               "hochschule": "Hochschulen", "krankenhaus": "Krankenhäuser", "pflege": "Pflegeheime",
               "sensibel": "sensible Gebäude", "handel": "Handel", "produktion": "Produktion und Lager",
               "rechenzentren": "Rechenzentren"}


def key_figures(db: Session, bbox: str | None, polygon: dict | None, args: dict, supply: dict | None = None) -> list[dict]:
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
    s_elec, s_power, s_label = supply_exprs(db, params, supply)
    r = db.execute(text(f"SELECT COUNT(*) AS building_count, COUNT(cact.uuid) AS with_chiller, {cols}, "
                        f"SUM({s_elec}) AS supply_elec, SUM({s_power}) AS supply_power, "
                        "AVG(bcl.pet14h) AS pet, AVG(bcl.t2m04h) AS tair, "
                        "COUNT(*) FILTER (WHERE bcl.very_unfavourable OR bcl.vulnerable_area) AS heat_n "
                        f"{_BASE} {join} WHERE 1=1 {where_area} {where_filter}"), params).one()
    out = []
    for k in KPIS:
        f = METRICS[k][1]
        v = getattr(r, k)
        out.append({"name": k, "label": f["label"], "unit": f.get("unit"), "value": round(float(v), 1) if v is not None else None})
    n = r.building_count or 0
    dem, act = r.cooling_demand, r.cooling_actual
    out.append({"name": "supply_elec", "label": f"Kältestrom bei Versorgung: {s_label}", "unit": "kWh/a",
                "value": round(float(r.supply_elec), 1) if r.supply_elec is not None else None, "group": "supply"})
    out.append({"name": "supply_power", "label": f"elektrische Spitzenleistung (Summe) bei Versorgung: {s_label}",
                "unit": "kW", "value": round(float(r.supply_power), 1) if r.supply_power is not None else None,
                "group": "supply"})
    out.append({"name": "coverage", "label": "Deckungsgrad: bilanzierter Verbrauch der erkannten Anlagen je Kältebedarf",
                "unit": "%", "value": round(100 * float(act) / float(dem), 1) if dem and act is not None else None})
    # heat at the buildings (climate model 2022, current state): shown apart from the other figures
    out += [{"name": "heat_share", "label": "Gebäude in hitzebelasteter Lage", "unit": "%", "group": "heat",
             "value": round(100 * r.heat_n / n, 1) if n else None},
            {"name": "heat_pet", "label": "PET 14 Uhr (Mittel der Gebäude)", "unit": "°C", "group": "heat",
             "value": round(float(r.pet), 1) if r.pet is not None else None},
            {"name": "heat_tair", "label": "Luft 4 Uhr (Mittel der Gebäude)", "unit": "°C", "group": "heat",
             "value": round(float(r.tair), 1) if r.tair is not None else None}]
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


def _kpi(name: str, label: str, value, unit: str | None = None, integer: bool = False, share=None) -> dict:
    v = None if value is None else (int(value) if integer else round(float(value), 1))
    return {"name": name, "label": label, "unit": unit, "value": v, "integer": integer, "share": share}


def _ranking_frame(rows: list[dict], value_label: str, unit: str | None, sources: list[str], total=None) -> dict:
    """Ranking in one shape for every layer: title, subtitle, value, position (for flying there), kind of object."""
    return frame("features", [field("rank", "ordinal", "Rang"), field("title", "nominal", "Objekt"),
                              field("subtitle", "nominal", "Art"), field("value", "quantitative", value_label, unit)],
                 rows, sources, ids=[str(r["id"]) for r in rows], total=total, notes=[])


def _geojson_extent(features: list[dict]) -> list[float] | None:
    xs, ys = [], []

    def walk(c):
        if isinstance(c, (list, tuple)) and c and isinstance(c[0], (int, float)):
            xs.append(c[0])
            ys.append(c[1])
        elif isinstance(c, (list, tuple)):
            for x in c:
                walk(x)
    for f in features:
        walk((f.get("geometry") or {}).get("coordinates"))
    return [min(xs), min(ys), max(xs), max(ys)] if xs else None


def _area_polygon(db: Session, args: dict, polygon: dict | None) -> tuple[dict | None, list[str] | None, str | None]:
    """For the non-building layers (units, climate areas): the area as (polygon, districts, scope). Postcode, address
    and place become a polygon (buildings of the postcode / at the address with a small margin, the place's shape)."""
    if polygon:
        return polygon, None, None
    if args.get("postcodes"):
        g = db.execute(text("SELECT ST_AsGeoJSON(ST_Transform(ST_Union(ST_Buffer(b.geom, 20)), 4326), 6) AS g "
                            "FROM emc.building b JOIN emp.emblive e ON e.uuid = b.uuid WHERE e.postcode = ANY(:p)"),
                       {"p": [int(p) for p in args["postcodes"]]}).one().g
        if not g:
            raise LookupError("Keine Gebäude mit diesen Postleitzahlen gefunden")
        return json.loads(g), None, None
    if args.get("address"):
        uuids, _ = _address_uuids(db, args["address"])
        return _buffered(db, "SELECT ST_Union(geom) FROM emc.building WHERE uuid = ANY(:u)", {"u": uuids}, 15), None, None
    if args.get("place"):
        hit = resolve_place(args["place"])
        if not hit:
            raise LookupError(f"Ort '{args['place']}' wurde in Berlin nicht gefunden")
        return hit["geometry"], None, None
    return None, args.get("districts"), args.get("scope")


def _buildings(db: Session, layer: str, args: dict, bbox, search_polygon, top_n: int, supply: dict | None = None) -> dict:
    colored = color_buildings(db, bbox, search_polygon, metric=layer, **args)
    if "error" in colored:
        raise LookupError(colored["error"])
    fr = colored["frame"]
    rows = fr["rows"][:top_n]
    pos = _positions(db, [r["bldg_uuid"] for r in rows])
    value_field = next(f for f in fr["fields"] if f["name"] == "value")
    ranking = _ranking_frame(
        [{"rank": r["rank"], "id": r["bldg_uuid"], "kind": "building", "title": r.get("address"),
          "subtitle": r.get("building_function"), "value": r["value"],
          "lon": pos.get(r["bldg_uuid"], (None, None))[0], "lat": pos.get(r["bldg_uuid"], (None, None))[1]} for r in rows],
        value_field["label"], value_field.get("unit"), [s["id"] for s in fr["sources"]], fr.get("total"))
    notes = list(fr.get("notes", [])) + [SUPPLY_NOTE]
    if layer in ("chiller_capacity", "electricity_cooling", "cooling_coverage"):
        notes.append(COOLING_ACTUAL_NOTE)
    if layer == "cooling_coverage":
        notes.append("Deckungsgrad über 100 %: die erkannten Anlagen liefern rechnerisch mehr als der angenommene Bedarf "
                     "des Gebäudes, etwa weil sie Nachbargebäude mitversorgen oder der Bedarf (Annahme) für diese "
                     "Nutzung zu niedrig ist. Nur Gebäude mit erkannter Anlage haben einen Wert.")
    return {
        "extent": _extent(db, [f["properties"]["bldg_uuid"] for f in colored["geojson"]["features"]]),
        "layer": colored["layer"],
        "geojson": {**colored["geojson"], "color_by": None},
        "legend": {"label": value_field["label"], "unit": value_field.get("unit")},
        "kpis": key_figures(db, bbox, search_polygon, args, supply),
        "ranking": ranking,
        "notes": notes,
    }


def _chillers(db: Session, metric: str, opts: dict, args: dict, bbox, search_polygon, top_n: int) -> dict:
    """Detected rooftop units of the area, coloured by a value or their kind (same features as color_chillers, plus
    the kind and capacity filters and key figures of the cadastre)."""
    polygon, districts, scope = _area_polygon(db, args, search_polygon)
    expr, label, unit = CHILLER_COLOR_METRICS[metric]
    params: dict = {"cap": 3000, "top": top_n}
    cond = []
    if districts:
        cond.append(district_condition(districts, params, "c.geom"))
    elif polygon:
        cond.append(f"ST_Intersects(c.geom, {_build_search_geom_expr(polygon, None, params)})")
    elif scope != "berlin" and bbox:
        min_lon, min_lat, max_lon, max_lat = (float(v) for v in bbox.split(","))
        params.update({"min_lon": min_lon, "min_lat": min_lat, "max_lon": max_lon, "max_lat": max_lat})
        cond.append("c.geom && ST_Transform(ST_MakeEnvelope(:min_lon, :min_lat, :max_lon, :max_lat, 4326), 25833)")
    if opts.get("group") in CHILLER_GROUPS:
        cond.append(CHILLER_GROUPS[opts["group"]])
    if _num(opts.get("min_capacity_kw")) is not None:
        cond.append("c.capacity_kw >= :min_cap")
        params["min_cap"] = _num(opts["min_capacity_kw"])
    where = ("WHERE " + " AND ".join(cond)) if cond else ""
    st = db.execute(text(f"""
        SELECT count(*) AS n, SUM(c.capacity_kw) AS cap,
               count(*) FILTER (WHERE {CHILLER_GROUPS['cooling_tower']}) AS towers,
               count(*) FILTER (WHERE {CHILLER_GROUPS['air_cooled']}) AS air,
               count(*) FILTER (WHERE {CHILLER_GROUPS['hybrid']}) AS hybrid,
               ST_XMin(e) AS x0, ST_YMin(e) AS y0, ST_XMax(e) AS x1, ST_YMax(e) AS y1
        FROM (SELECT c.*, ST_Transform(ST_SetSRID(ST_Extent(c.geom) OVER (), 25833), 4326) AS e
              FROM core_bldg."Chillers" c {where}) c
        GROUP BY e"""), params).first()
    # same assignment as the building layers (kaelte_ist_schaetzung.py: unit -> supplied building, also a neighbour)
    n_bldg = db.execute(text(f"""SELECT count(DISTINCT a.supplied_uuid) AS n FROM core_bldg."Chillers" c
                                 JOIN core_bldg.chiller_assignment a USING (objectid) {where}"""), params).one().n
    rows = db.execute(text(f"""
        SELECT c.objectid, c.class, {expr} AS v, r.placement, c.fans, c.capacity_kw, c.capacity_sd_kw, c.shape_area,
               ST_AsGeoJSON(COALESCE(r.geom, ST_Force3D(ST_Transform(c.geom, 4326))), 7) AS geom
        FROM core_bldg."Chillers" c LEFT JOIN core_bldg.chiller_3d r USING (objectid)
        {where} ORDER BY c.capacity_kw DESC NULLS LAST LIMIT :cap"""), params).all()
    categorical = metric == "chiller_class"
    order = "c.capacity_kw" if categorical else expr
    top = db.execute(text(f"""
        SELECT c.objectid, c.class, c.capacity_kw, {expr} AS v,
               ST_X(ST_Transform(ST_PointOnSurface(c.geom), 4326)) AS lon, ST_Y(ST_Transform(ST_PointOnSurface(c.geom), 4326)) AS lat,
               -- address: the supplied building's, else the nearest addressed building within 50 m; two
               -- subqueries so that each can use its index (an OR between them makes PostGIS scan every building)
               COALESCE(
                 (SELECT CASE WHEN b.namlag LIKE '%' || COALESCE(b.hnr, '') THEN b.namlag ELSE concat_ws(' ', b.namlag, b.hnr) END FROM core_bldg.chiller_assignment a JOIN emc.building b ON b.uuid = a.supplied_uuid
                  WHERE a.objectid = c.objectid AND b.namlag IS NOT NULL),
                 (SELECT CASE WHEN b.namlag LIKE '%' || COALESCE(b.hnr, '') THEN b.namlag ELSE concat_ws(' ', b.namlag, b.hnr) END FROM emc.building b WHERE b.namlag IS NOT NULL AND ST_DWithin(b.geom, c.geom, 50)
                  ORDER BY b.geom <-> c.geom LIMIT 1)) AS addr,
               (SELECT kg.gfk_name FROM emc.building b JOIN core_bldg.kww_gfk_mapping kg ON kg.gfk = b.gfk
                WHERE ST_Intersects(b.geom, ST_PointOnSurface(c.geom)) LIMIT 1) AS fn
        FROM (SELECT * FROM core_bldg."Chillers" c {where} ORDER BY {order} DESC NULLS LAST LIMIT :top) c
        ORDER BY {order} DESC NULLS LAST"""), params).all()
    val = (lambda r: CHILLER_CLASS_LABEL.get(r.v, r.v)) if categorical else \
        (lambda r: round(float(r.v), 1) if r.v is not None else None)
    features = [{"type": "Feature", "geometry": json.loads(r.geom),
                 "properties": {"objectid": r.objectid, "class": getattr(r, "class"), "fans": r.fans,
                                "capacity_kw": r.capacity_kw, "capacity_sd_kw": r.capacity_sd_kw,
                                "shape_area": r.shape_area, "placement": r.placement, "value": val(r)}} for r in rows]
    n = st.n if st else 0
    kpis = [
        _kpi("chiller_count", "erkannte Kälteanlagen", n, None, integer=True),
        _kpi("chiller_buildings", "davon versorgte Gebäude", n_bldg, None, integer=True),
        _kpi("chiller_capacity", "installierte Kälteleistung (Summe, Schätzung)", st.cap if st else None, "kW"),
        _kpi("towers", "davon Kühltürme", st.towers if st else 0, None, integer=True,
             share=round(100 * st.towers / n, 1) if n else None),
        _kpi("air_cooled", "davon luftgekühlt", st.air if st else 0, None, integer=True,
             share=round(100 * st.air / n, 1) if n else None),
        _kpi("hybrid", "davon Hybridkühler (vermutet)", st.hybrid if st else 0, None, integer=True,
             share=round(100 * st.hybrid / n, 1) if n else None),
    ]
    rank_label, rank_unit = ("Kälteleistung (KIT-Schätzung)", "kW") if categorical else (label, unit or None)
    ranking = _ranking_frame(
        [{"rank": k + 1, "id": r.objectid, "kind": "point", "title": r.addr or r.fn or None,
          "subtitle": CHILLER_CLASS_LABEL.get(getattr(r, "class"), getattr(r, "class")),
          "value": round(float(r.capacity_kw if categorical else r.v), 1) if (r.capacity_kw if categorical else r.v) is not None else None,
          "lon": round(r.lon, 6), "lat": round(r.lat, 6)} for k, r in enumerate(top)],
        rank_label, rank_unit, ["chillers"], n)
    notes = [f"{len(rows)} von {n} Anlagen auf der Karte" + (" (größte nach Leistung)" if n > len(rows) else "") + ".",
             "Kälteanlagen aus Luftbildern erkannt. Versorgte Gebäude: die Anlage wird dem Gebäude mit der größten "
             "Überdeckung zugeordnet, steht sie auf einem unbeheizten Nebengebäude, dem nächsten beheizten Gebäude; "
             "die Zuordnung ist noch nicht validiert.",
             CHILLER_CAPACITY_NOTE]
    return {
        "extent": [round(v, 6) for v in (st.x0, st.y0, st.x1, st.y1)] if st and st.x0 is not None else None,
        "layer": "chillers",
        "geojson": {"type": "FeatureCollection", "features": features, "color_by": {"label": label, "unit": unit}},
        "legend": {"label": label, "unit": unit or None},
        "kpis": kpis,
        "ranking": ranking,
        "notes": notes,
    }


def _climate(db: Session, layer: str, opts: dict, area: dict, args: dict, bbox, search_polygon, top_n: int) -> dict:
    if layer == "cool_places":
        kind = area.get("kind")
        call: dict = {"top_n": top_n}
        if kind in ("address", "radius"):
            q = (area.get("query") or "").strip()
            hit = _locate(db, q)
            call["address" if hit[0] == "address" else "place"] = q
            if kind == "radius":
                call["max_distance_m"] = _num(area.get("radius_m")) or 2000
        elif kind == "drawn" and search_polygon:
            call["polygon"] = search_polygon
        elif kind != "view":
            raise LookupError("Kühle Orte brauchen einen Ausgangspunkt: bitte Adresse oder Ort, Umkreis, "
                              "Kartenausschnitt oder eine Zeichnung als Gebiet wählen")
        res = cool_places(db, bbox, call.pop("polygon", None), **call)
        if "error" in res:
            raise LookupError(res["error"])
        fr = res["frame"]
        rows = fr["rows"]
        ranking = _ranking_frame(
            [{"rank": r["rank"], "id": r["block"], "kind": "point", "title": "Grünfläche, " + f"{r['distance_m']:,}".replace(",", ".") + " m entfernt",
              "subtitle": r.get("rating"), "value": r["pet_14h"], "lon": r["lon"], "lat": r["lat"]} for r in rows],
            "Wärmebelastung am Tag (PET 14 Uhr)", "°C", ["climate_model"], len(rows))
        kpis = [_kpi("places", "kühle Grün- und Freiflächen gefunden", len(rows), None, integer=True),
                _kpi("coolest", "kühlste Fläche (PET 14 Uhr)", min((r["pet_14h"] for r in rows), default=None), "°C"),
                _kpi("nearest", "nächste davon", min((r["distance_m"] for r in rows), default=None), "m", integer=True)]
        return {"extent": _geojson_extent(res["geojson"]["features"]), "layer": res["layer"],
                "geojson": res["geojson"], "legend": {"label": "kühle Orte: PET 14 Uhr", "unit": "°C"},
                "kpis": kpis, "ranking": ranking, "notes": fr.get("notes", [])}

    polygon, districts, scope = _area_polygon(db, args, search_polygon)
    areas = [a for a in (opts.get("areas") or ["settlement"]) if a in CLIMATE_AREAS] or ["settlement"]
    night = layer == "heat_night"
    res = heat_stress_map(db, bbox, polygon, time="night" if night else "day", areas=areas,
                          vulnerable_only=bool(opts.get("vulnerable_only")), top_n=top_n, districts=districts, scope=scope)
    if "error" in res:
        raise LookupError(res["error"])
    fr = res["frame"]
    st = fr.get("stats") or {}
    t1, t2 = ("19 °C", "20 °C") if night else ("35 °C (stark)", "41 °C (extrem)")
    kpis = [_kpi("areas", "Flächen im Gebiet", st.get("areas", 0), None, integer=True),
            _kpi("mean", "flächengewichtetes Mittel", st.get("mean"), "°C"),
            _kpi("max", "höchster Wert", st.get("max"), "°C"),
            _kpi("share1", f"Flächenanteil über {t1}", st.get("share_strong"), "%"),
            _kpi("share2", f"Flächenanteil über {t2}", st.get("share_extreme"), "%")]
    value_field = next(f for f in fr["fields"] if f["name"] == "value")
    ranking = _ranking_frame(
        [{"rank": r["rank"], "id": f"{r['block']}-{r['rank']}", "kind": "point", "title": f"{r['area_type']} {r['block']}",
          "subtitle": r.get("rating"), "value": r["value"], "lon": r["lon"], "lat": r["lat"]} for r in fr["rows"]],
        value_field["label"], "°C", ["climate_model"], fr.get("total"))
    return {"extent": _geojson_extent(res["geojson"]["features"]), "layer": res["layer"], "geojson": res["geojson"],
            "legend": {"label": value_field["label"], "unit": "°C"}, "kpis": kpis, "ranking": ranking,
            "notes": fr.get("notes", [])}


def run_kataster(db: Session, state: dict, bbox: str | None, polygon: dict | None) -> dict:
    area = state.get("area") or {}
    area_args, search_polygon, notes = resolve_area(db, area, polygon)
    args = {**area_args, **scenario_args(state.get("scenario") or {}), **filter_args(state.get("filters") or {})}
    layer = state.get("layer")
    top_n = max(1, min(int(_num((state.get("ranking") or {}).get("top_n")) or 10), MAX_TOP_N))
    if layer in CHILLER_LAYERS:
        out = _chillers(db, CHILLER_LAYERS[layer], state.get("chillers") or {}, area_args, bbox, search_polygon, top_n)
    elif layer in CLIMATE_LAYERS:
        out = _climate(db, layer, state.get("climate") or {}, area, area_args, bbox, search_polygon, top_n)
    elif layer == "street_trees":
        out = _trees(db, state.get("trees") or {}, area, area_args, args, polygon, bbox)
    elif (state.get("ab") or {}).get("on"):
        out = _ab(db, args, scenario_args(state["ab"].get("scenario") or {}), state["ab"].get("quantity"), bbox,
                  search_polygon, top_n)
    elif layer == "priority":
        out = _priority(db, args, bbox, search_polygon, top_n)
        # the strip under the map (demand, heat) needs the area's key figures, which the priority list leaves out
        out["strip_kpis"] = [x for x in key_figures(db, bbox, search_polygon, args)
                             if x["name"] in ("cooling_demand", "heat_share", "heat_pet", "heat_tair")]
    else:
        out = _buildings(db, layer if layer in BUILDING_LAYERS else "cooling_demand", args, bbox, search_polygon, top_n,
                         (state.get("scenario") or {}).get("supply"))
    out["notes"] = notes + out["notes"]
    out.setdefault("scenario", cooling.label(cooling.scenario(args.get("climate"), args.get("year"),
                                                              args.get("measures"), args.get("setpoint"))))
    return out


# ------------------------------------------------------------------------------------------------------------
# Step 3: scenario comparison (proposal ⑤ "Szenariovergleich", "Zeitverlauf") and building profile (⑥)
# ------------------------------------------------------------------------------------------------------------
COMPARE_BY = ("years", "climates", "measures", "setpoints", "supply")


def run_compare(db: Session, state: dict, bbox: str | None, polygon: dict | None) -> dict:
    """Compare scenarios for the panel's buildings (area + filters): years (one line per climate), climates, measures
    (each alone and all together), set-points, all with cooling demand or electricity; or the cooling supply
    (actual / full / full for one usage) with electricity and electric peak power."""
    cmp_ = state.get("compare") or {}
    by = cmp_.get("by") if cmp_.get("by") in COMPARE_BY else "years"
    area_args, search_polygon, notes = resolve_area(db, state.get("area") or {}, polygon)
    sc = scenario_args(state.get("scenario") or {})
    flt = filter_args(state.get("filters") or {})
    if by == "supply":
        return _compare_supply(db, bbox, search_polygon, {**area_args, **sc, **flt},
                               (state.get("scenario") or {}).get("supply") or {}, notes)
    quantity = "electricity" if cmp_.get("quantity") == "electricity" else "demand"
    if by == "measures":
        sc["measures"] = []  # all measures, each alone and all together, against "without measures"
    args = {**area_args, **flt}
    if by == "years":
        sc.pop("year", None)
        if cmp_.get("all_climates", True):
            sc.pop("climate", None)
    fr = cooling_scenarios(db, bbox, search_polygon, compare=by, quantity=quantity, **sc, **args)
    if by == "measures":  # the measure's key next to its label, for the panel's measure cards
        keys = {label: key for key, label in cooling.MEASURE_LABEL.items()}
        for r in fr["rows"]:
            r["measure"] = keys.get(r.get("scenario"))
    return {"by": by, "quantity": quantity, "kind": fr["kind"], "fields": fr["fields"], "rows": fr["rows"],
            "notes": notes + fr.get("notes", []) + [cooling.DEMAND_NOTE]}


def _compare_supply(db: Session, bbox, polygon, args: dict, supply: dict, notes: list[str]) -> dict:
    a = dict(args)
    sc = cooling.scenario(a.pop("climate", None), a.pop("year", None), a.pop("measures", None), a.pop("setpoint", None))
    params: dict = {}
    cooling.bind(db, params, sc)
    join, where_area = _area_sql(params, bbox, polygon, a.pop("districts", None), a.pop("scope", None), False,
                                 a.pop("postcodes", None))
    where_filter = _filter_sql(params, a.pop("usage_zone_type", None), a.pop("min_year_built", None),
                               a.pop("max_year_built", None), db, a.pop("building_function", None), None, **a)
    variants = [("actual", {"mode": "actual"}), ("full", {"mode": "full"})]
    if supply.get("mode") == "full_for" and supply.get("usage") in USAGE_GROUPS:
        variants.insert(1, ("full_for", supply))
    cols = []
    labels = []
    for k, (key, sup) in enumerate(variants):
        e, p, label = supply_exprs(db, params, sup)
        cols.append(f"SUM({e}) AS e{k}, SUM({p}) AS p{k}")
        labels.append(label)
    r = db.execute(text(f"SELECT {', '.join(cols)} {_BASE} {join} WHERE 1=1 {where_area} {where_filter}"), params).one()
    rows = []
    for k, label in enumerate(labels):
        e, p = getattr(r, f"e{k}"), getattr(r, f"p{k}")
        rows.append({"scenario": label, "value": round(float(e or 0) / 1000, 1),
                     "power_kw": round(float(p or 0), 1)})
    ref = rows[0]["value"]
    for row in rows:
        row["change_pct"] = round(100 * (row["value"] - ref) / ref, 1) if ref else None
    fields = [field("scenario", "nominal", "Kälteversorgung"),
              field("value", "quantitative", "Kältestrom", "MWh/a"),
              field("power_kw", "quantitative", "elektrische Spitzenleistung (Summe)", "kW"),
              field("change_pct", "quantitative", f"Änderung gegenüber {rows[0]['scenario']}", "%")]
    return {"by": "supply", "quantity": "electricity", "kind": "aggregate", "fields": fields, "rows": rows,
            "notes": notes + [SUPPLY_NOTE, cooling.note(sc), COOLING_ACTUAL_NOTE]}


def _series(db: Session, base: dict, uuid: str) -> list[dict]:
    """Cooling demand of one building 2025-2050 for every climate (MWh/a, min/std/max)."""
    groups = db.execute(text("""
        SELECT cb.measures_apply AS ma, cb.setpoint_base_c AS sb, cb.kwh_min AS s_min, cb.kwh_std AS s_std,
               cb.kwh_max AS s_max, 1 AS n
        FROM core_bldg.cooling_base_building cb WHERE cb.uuid = :u"""), {"u": uuid}).all()
    if not groups:
        return []
    out = []
    for cl in cooling.CLIMATES:
        for y in range(2025, 2051, 5):
            f = cooling.bind(db, {}, {**base, "climate": cl, "year": y})
            out.append({"climate": cl, "year": y,
                        **{b: round(cooling.total(groups, f, b) / 1000, 1) for b in ("min", "std", "max")}})
    return out


def _overheating(db: Session, base: dict, uuid: str, th: int = 30, nd: int = 10) -> list[dict]:
    """Indoor overheating without cooling per measure combination (placeholder numbers, like indoor_overheating)."""
    combos = [[]] + [[m] for m in cooling.MEASURES] + [PASSIVE, PASSIVE + ["sanierung"]]
    out = []
    for ms in combos:
        params = {"th": th, "u": uuid, "d": _indoor_delta(db, {**base, "measures": ms})}
        r = db.execute(text(f"""SELECT il.days_over AS days, il.hours_over_26 AS h26, il.max_op_c AS mx
                                FROM emc.building b {INDOOR_JOIN} WHERE b.uuid = :u"""), params).first()
        if r is None:
            return []
        if len(ms) >= len(PASSIVE):
            name = "alle passiven Maßnahmen" + (" + Sanierung der Hülle" if "sanierung" in ms else "")
        else:
            name = " + ".join(cooling.MEASURE_LABEL[m] for m in ms) or "ohne Maßnahmen"
        out.append({"measures": name, "days_over": r.days, "hours_over_26": r.h26,
                    "max_op_c": round(float(r.mx), 1) if r.mx is not None else None,
                    "natural_enough": (r.days or 0) <= nd})
    return out


def building_profile(db: Session, uuid: str, scenario_state: dict) -> dict:
    """Everything the cadastre knows about one building, in the active scenario (proposal ⑥ Steckbrief)."""
    sa = scenario_args(scenario_state or {})
    sc = cooling.scenario(sa.get("climate"), sa.get("year"), sa.get("measures"), sa.get("setpoint"))
    params: dict = {"u": uuid}
    cooling.bind(db, params, sc)
    r = db.execute(text(f"""
        SELECT b.uuid, b.namlag, b.hnr, kg.gfk_name AS building_function, pb."PrimaryUsageZoneType" AS usage_zone_type,
               pb."Year of construction" AS year_built, cb.age_class, cb.ngf_m2, cb.source AS cooling_source,
               {OWNER_EXPR} AS owner, COALESCE(bm.is_baudenkmal, false) AS monument,
               env.u_mean, env.u_wall, env.u_window, env.u_roof,
               {cooling.ANNUAL} AS demand, {cooling.ANNUAL_MIN} AS demand_min, {cooling.ANNUAL_MAX} AS demand_max,
               {cooling.ANNUAL} / NULLIF({cooling.AREA}, 0) AS demand_specific,
               {cooling.CAPACITY} AS capacity_kw, {cooling.POWER} AS power_kw,
               {cooling.ELEC} AS elec, {cooling.ELEC_MIN} AS elec_min, {cooling.ELEC_MAX} AS elec_max,
               cb.measures_apply,
               cact.capacity_kw_mean AS chiller_kw, cact.capacity_kw_min AS chiller_kw_min, cact.capacity_kw_max AS chiller_kw_max,
               cact.cooling_kwh_mean AS actual, cact.cooling_kwh_min AS actual_min, cact.cooling_kwh_max AS actual_max,
               cact.electricity_kwh_mean AS actual_elec, cact.check_flags AS chiller_check,
               pvp.potential_kwp AS pv_kwp, pvi.installed_kwp AS pv_installed_kwp,
               e.cons_c2r2 AS heating, bcl.pet14h AS pet_14h, bcl.t2m04h AS t_air_04h,
               dcb.names AS data_center,
               (SELECT round(ST_Distance(n.area_geom, b.geom)) FROM core_base.cooling_network n
                ORDER BY n.area_geom <-> b.geom LIMIT 1) AS net_dist,
               (SELECT n.name FROM core_base.cooling_network n ORDER BY n.area_geom <-> b.geom LIMIT 1) AS net_name,
               ST_X(ST_Transform(ST_PointOnSurface(b.geom), 4326)) AS lon, ST_Y(ST_Transform(ST_PointOnSurface(b.geom), 4326)) AS lat
        {_BASE} WHERE b.uuid = :u"""), params).first()
    if r is None:
        raise LookupError("Gebäude nicht gefunden")
    sim = db.execute(text("""SELECT yearly_cooling_kwh, specific_cooling_kwh_m2, peak_cooling_kw
                             FROM core_bldg.v_cooling_simulated WHERE bldg_uuid = :u"""), {"u": uuid}).first()

    def f(v, d=1):
        return round(float(v), d) if v is not None else None

    address = r.namlag if r.namlag and r.hnr and r.namlag.endswith(r.hnr) else \
        " ".join(x for x in (r.namlag, r.hnr) if x) or None
    # PV yield as a rough annual figure: 900 kWh per kWp (Berlin, roof potential, assumption)
    pv_kwh = float(r.pv_kwp) * 900 if r.pv_kwp else None
    notes = [cooling.note(sc), cooling.DEMAND_NOTE]
    if not r.measures_apply:
        notes.append("Prozesskälte (Rechenzentrum, Kühlhaus): Maßnahmen und Solltemperatur wirken hier nicht.")
    if r.chiller_kw is not None:
        notes.append(COOLING_ACTUAL_NOTE)
    if pv_kwh:
        notes.append("PV-Ertrag grob mit 900 kWh je kWp und Jahr (Annahme); nur Jahreswerte, ob PV die Kühlung "
                     "tagsüber deckt, zeigt erst ein Lastgang.")
    oh = _overheating(db, sc, uuid)
    if oh:
        notes.append(f"Überhitzung ohne Kühlung: Tage über 30 °C Raumtemperatur; „reicht“ = höchstens 10 Tage. "
                     f"{PLACEHOLDER_NOTE}")
    return {
        "uuid": r.uuid, "lon": f(r.lon, 6), "lat": f(r.lat, 6),
        "scenario": cooling.label(sc),
        "master": {"address": address, "building_function": r.building_function, "usage_zone_type": r.usage_zone_type,
                   "year_built": r.year_built, "age_class": r.age_class, "area_m2": f(r.ngf_m2, 0),
                   "owner": r.owner, "monument": bool(r.monument), "data_center": r.data_center,
                   "u_mean": f(r.u_mean, 2), "u_wall": f(r.u_wall, 2), "u_window": f(r.u_window, 2),
                   "u_roof": f(r.u_roof, 2)},
        "demand": {"source": r.cooling_source, "annual": f(r.demand), "min": f(r.demand_min), "max": f(r.demand_max),
                   "specific": f(r.demand_specific), "capacity_kw": f(r.capacity_kw), "power_kw": f(r.power_kw),
                   "elec": f(r.elec), "elec_min": f(r.elec_min), "elec_max": f(r.elec_max)},
        "series": _series(db, sc, uuid),
        "overheating": oh,
        "chiller": None if r.chiller_kw is None else {
            "capacity_kw": f(r.chiller_kw), "capacity_min": f(r.chiller_kw_min), "capacity_max": f(r.chiller_kw_max),
            "actual": f(r.actual), "actual_min": f(r.actual_min), "actual_max": f(r.actual_max),
            "elec": f(r.actual_elec), "check": r.chiller_check},
        "energy": {"pv_kwp": f(r.pv_kwp), "pv_kwh": f(pv_kwh, 0), "pv_installed_kwp": f(r.pv_installed_kwp),
                   "heating": f(r.heating), "pet_14h": f(r.pet_14h), "t_air_04h": f(r.t_air_04h)},
        "network": {"name": r.net_name, "distance_m": f(r.net_dist, 0)} if r.net_name else None,
        "simulation": None if sim is None else {"annual": f(sim.yearly_cooling_kwh),
                                                "specific": f(sim.specific_cooling_kwh_m2),
                                                "peak_kw": f(sim.peak_cooling_kw)},
        "notes": notes,
    }


# ------------------------------------------------------------------------------------------------------------
# Step 4: grouping (proposal ⑤ "Gruppieren"), scenario A/B with the difference on the map (②), prioritisation (⑤)
# ------------------------------------------------------------------------------------------------------------
def _where(db: Session, params: dict, bbox, polygon, args: dict) -> tuple[str, str, dict]:
    """(join, where, scenario) of the panel's buildings: area + filters, scenario factors bound into params."""
    a = dict(args)
    sc = cooling.scenario(a.pop("climate", None), a.pop("year", None), a.pop("measures", None), a.pop("setpoint", None))
    cooling.bind(db, params, sc)
    join, where_area = _area_sql(params, bbox, polygon, a.pop("districts", None), a.pop("scope", None), False,
                                 a.pop("postcodes", None))
    where_filter = _filter_sql(params, a.pop("usage_zone_type", None), a.pop("min_year_built", None),
                               a.pop("max_year_built", None), db, a.pop("building_function", None), None, **a)
    return join, f"{where_area} {where_filter}", sc


def _address(namlag: str | None, hnr: str | None) -> str | None:
    if namlag and hnr and namlag.endswith(hnr):
        return namlag
    return " ".join(x for x in (namlag, hnr) if x) or None


def _ranked(db: Session, rows: list, value_of, subtitle_of) -> list[dict]:
    pos = _positions(db, [r.uuid for r in rows])
    return [{"rank": k + 1, "id": r.uuid, "kind": "building", "title": _address(r.namlag, r.hnr),
             "subtitle": subtitle_of(r), "value": value_of(r),
             "lon": pos.get(r.uuid, (None, None))[0], "lat": pos.get(r.uuid, (None, None))[1]} for k, r in enumerate(rows)]


# --- grouping -------------------------------------------------------------------------------------------------
GROUP_BY = ("usage_type", "building_function", "district", "postcode", "planning_area", "construction_period",
            "plot_owner", "monument")
GROUP_METRICS = ("cooling_demand", "cooling_specific", "cooling_capacity", "electricity_demand_cooling",
                 "chiller_capacity", "cooling_actual", "building_count", "heated_area", "pet_14h")
SUMMABLE = {"cooling_demand", "cooling_capacity", "electricity_demand_cooling", "chiller_capacity", "cooling_actual",
            "building_count", "heated_area"}
MAX_GROUPS = 25        # one grouping: the largest groups, the rest summed up as "übrige"
MAX_GROUPS_OUTER = 8   # two groupings: the largest outer groups ...
MAX_GROUPS_INNER = 6   # ... and in each the largest inner groups
# usage types are stored without umlauts; whole words only, so "Feuerwehr" stays as it is
_READABLE = (("Gebaeude", "Gebäude"), ("gebaeude", "gebäude"), ("Buero", "Büro"), ("fuer", "für"),
             ("staette", "stätte"), ("Grosses", "Großes"))


def readable(v) -> str:
    v = "unbekannt" if v is None else str(v)
    for a, b in _READABLE:
        v = v.replace(a, b)
    return v


def _fold(rows: list[dict], limit: int, summable: bool, rest_label: str) -> list[dict]:
    if len(rows) <= limit:
        return rows
    keep, rest = rows[: limit - 1], rows[limit - 1:]
    if not summable:
        return keep
    return keep + [{"label": rest_label.format(n=len(rest)), "value": sum(r["value"] or 0 for r in rest),
                    "count": sum(r["count"] for r in rest), "rest": True}]


def run_group(db: Session, state: dict, bbox: str | None, polygon: dict | None) -> dict:
    """The panel's buildings grouped by one or two attributes, one value per group (aggregate_buildings)."""
    g = state.get("group") or {}
    by = [x for x in (g.get("by") or []) if x in GROUP_BY][:2] or ["usage_type"]
    if len(by) == 2 and by[0] == by[1]:
        by = by[:1]
    metric = g.get("metric") if g.get("metric") in GROUP_METRICS else "cooling_demand"
    area_args, search_polygon, notes = resolve_area(db, state.get("area") or {}, polygon)
    args = {**area_args, **scenario_args(state.get("scenario") or {}), **filter_args(state.get("filters") or {})}
    res = aggregate_buildings(db, bbox, search_polygon, metric=metric, group_by=by, **args)
    if "error" in res:
        raise LookupError(res["error"])
    fr = res.get("frame", res)
    mfield = METRICS[metric][1]
    summable = metric in SUMMABLE
    flat = [{"outer": readable(r.get(by[0])), "inner": readable(r.get(by[1])) if len(by) > 1 else None,
             "value": r.get(metric), "value_min": r.get(f"{metric}_min"), "value_max": r.get(f"{metric}_max"),
             "count": r.get("building_count", 0)} for r in fr["rows"]]
    total = sum(r["value"] or 0 for r in flat) if summable else None
    ordered = by[0] == "construction_period"  # keep the order of the periods
    if len(by) == 1:
        rows = [{"label": r["outer"], "value": r["value"], "value_min": r["value_min"], "value_max": r["value_max"],
                 "count": r["count"]} for r in flat]
        if not ordered:
            rows.sort(key=lambda r: -(r["value"] or 0))
        rows = _fold(rows, MAX_GROUPS, summable, "übrige ({n} Gruppen)")
    else:
        outer: dict[str, dict] = {}
        for r in flat:
            o = outer.setdefault(r["outer"], {"label": r["outer"], "value": 0.0, "count": 0, "children": []})
            o["children"].append({"label": r["inner"], "value": r["value"], "count": r["count"]})
            o["count"] += r["count"]
            o["value"] += (r["value"] or 0) if summable else 0
        rows = list(outer.values())
        if not summable:  # outer value: the building-weighted mean of the inner groups (specific values, PET)
            for o in rows:
                n = sum(c["count"] for c in o["children"] if c["value"] is not None)
                o["value"] = (sum((c["value"] or 0) * c["count"] for c in o["children"]) / n) if n else None
        if not ordered:
            rows.sort(key=lambda r: -(r["value"] or 0))
        periods = [p[0] for p in PERIODS] + ["unbekannt"]
        for o in rows:
            if by[1] == "construction_period":  # periods in their order, not by value
                o["children"].sort(key=lambda c: periods.index(c["label"]) if c["label"] in periods else len(periods))
            else:
                o["children"].sort(key=lambda c: -(c["value"] or 0))
            o["children"] = _fold(o["children"], 99 if by[1] == "construction_period" else MAX_GROUPS_INNER, summable,
                                  "übrige ({n})")
        rows = _fold(rows, MAX_GROUPS_OUTER, summable, "übrige ({n} Gruppen)")
    for r in rows:
        r["share"] = round(100 * (r["value"] or 0) / total, 1) if total else None
        for c in r.get("children", []):
            c["share"] = round(100 * (c["value"] or 0) / total, 1) if total else None
    labels = {k: GROUPS[k][1]["label"] for k in by}
    out_notes = notes + list(fr.get("notes", []))
    if metric not in SUMMABLE:
        out_notes.append("Mittelwerte je Gruppe; bei zwei Gruppierungen ist der Wert der äußeren Gruppe das nach Zahl "
                         "der Gebäude gewichtete Mittel ihrer Teilgruppen. Anteile gibt es nur für Summen.")
    if metric in ("cooling_demand", "cooling_specific", "cooling_capacity", "electricity_demand_cooling"):
        out_notes.append(cooling.DEMAND_NOTE)
    return {"by": by, "by_labels": [labels[k] for k in by], "metric": metric, "label": mfield["label"],
            "unit": mfield.get("unit"), "summable": summable, "total": total, "groups": fr.get("total"),
            "rows": rows, "notes": out_notes}


# --- scenario A/B ---------------------------------------------------------------------------------------------
AB_QUANTITIES = {"demand": (cooling.ANNUAL, "Kältebedarf", "kWh/a"),
                 "electricity": (cooling.ELEC, "Kältestrom bei Deckung des Bedarfs", "kWh/a"),
                 "capacity": (cooling.CAPACITY, "benötigte Kälteleistung", "kW")}
AB_MIN_CHANGE = 0.5  # buildings whose value changes by less (kWh/a or kW) count as unchanged


def _ab(db: Session, args: dict, args_b: dict, quantity: str | None, bbox, polygon, top_n: int) -> dict:
    """Two scenarios of the same buildings (area + filters from A): per building B - A on the map, sums as key
    figures, the largest changes as ranking. B takes year, climate, measures and set-point of its own."""
    q = quantity if quantity in AB_QUANTITIES else "demand"
    expr, qlabel, unit = AB_QUANTITIES[q]
    params: dict = {"cap": 40000, "eps": AB_MIN_CHANGE}
    join, where, sc_a = _where(db, params, bbox, polygon, args)
    sc_b = cooling.scenario(args_b.get("climate"), args_b.get("year"), args_b.get("measures"), args_b.get("setpoint"))
    pb: dict = {}
    cooling.bind(db, pb, sc_b)
    expr_b = expr
    for k in sorted(pb, key=len, reverse=True):
        expr_b = re.sub(rf":{k}\b", f":{k}_b", expr_b)
        params[f"{k}_b"] = pb[k]
    a, b = f"COALESCE({expr}, 0)", f"COALESCE({expr_b}, 0)"
    t = db.execute(text(f"""
        SELECT COUNT(*) AS n, SUM({a}) AS sa, SUM({b}) AS sb,
               COUNT(*) FILTER (WHERE {b} - {a} > :eps) AS up, COUNT(*) FILTER (WHERE {b} - {a} < -:eps) AS down
        {_BASE} {join} WHERE {expr} IS NOT NULL {where}"""), params).one()
    sa, sb = float(t.sa or 0), float(t.sb or 0)
    saving = t.up == 0 and t.down > 0  # B only lowers: show the saving A - B, positive, on the cool ramp
    diff = f"({a} - {b})" if saving else f"({b} - {a})"
    rows = db.execute(text(f"""
        SELECT b.uuid, {diff} AS d, {a} AS va, {b} AS vb, b.namlag, b.hnr, kg.gfk_name AS bf
        {_BASE} {join}
        WHERE {expr} IS NOT NULL AND abs({diff}) > :eps {where}
        ORDER BY {diff} DESC LIMIT :cap"""), params).all()
    vlabel = f"{'Einsparung A − B' if saving else 'Änderung B − A'}: {qlabel}"
    features = [{"type": "Feature", "geometry": None, "properties": {"bldg_uuid": r.uuid, "value": round(float(r.d), 1)}}
                for r in rows]
    top = rows[:top_n]
    ranking = _ranking_frame(_ranked(db, top, lambda r: round(float(r.d), 1),
                                     lambda r: " · ".join(x for x in (r.bf, f"A {_short(float(r.va), unit)} → "
                                                                              f"B {_short(float(r.vb), unit)}") if x)),
                             vlabel, unit, ["cooling_mockup"], len(rows))
    label_a, label_b = cooling.label(sc_a), cooling.label(sc_b)
    kpis = [_kpi("building_count", "Gebäude mit Wert", t.n, "Gebäude", integer=True),
            _kpi("ab_a", f"A: {qlabel}", sa, unit), _kpi("ab_b", f"B: {qlabel}", sb, unit),
            _kpi("ab_diff", f"Änderung B − A", sb - sa, unit),
            _kpi("ab_pct", "Änderung in Prozent", round(100 * (sb - sa) / sa, 1) if sa else None, "%"),
            _kpi("ab_up", "Gebäude mit höherem Wert in B", t.up, "Gebäude", integer=True,
                 share=round(100 * t.up / t.n, 1) if t.n else None),
            _kpi("ab_down", "Gebäude mit niedrigerem Wert in B", t.down, "Gebäude", integer=True,
                 share=round(100 * t.down / t.n, 1) if t.n else None)]
    notes = [f"Szenario A: {label_a}.", f"Szenario B: {label_b}.",
             f"Karte: {vlabel} je Gebäude; Gebäude mit einer Änderung unter {AB_MIN_CHANGE} {unit} bleiben grau"
             + (f" ({len(rows)} von {t.n} eingefärbt, Obergrenze erreicht)" if len(rows) == params["cap"] else "") + ".",
             cooling.note(sc_a), cooling.DEMAND_NOTE,
             "Die Kälteversorgung (Ist / Voll) wirkt im A/B-Vergleich nicht; verglichen werden Bedarf, Kältestrom bei "
             "Deckung des Bedarfs oder benötigte Leistung."]
    return {
        "extent": _extent(db, [r.uuid for r in rows[:2000]]),
        "layer": "building_values_cool" if saving else "building_values_warm",
        "geojson": {"type": "FeatureCollection", "features": features, "color_by": None},
        "legend": {"label": vlabel, "unit": unit},
        "kpis": kpis,
        "ranking": ranking,
        "notes": notes,
        "scenario": f"A: {label_a} · B: {label_b}",
    }


def _short(v: float, unit: str) -> str:
    if unit == "kWh/a" and abs(v) >= 1e6:
        return f"{v / 1e6:.1f} GWh/a".replace(".", ",")
    if unit == "kWh/a" and abs(v) >= 1e3:
        return f"{v / 1e3:.0f} MWh/a"
    if unit == "kW" and abs(v) >= 1e3:
        return f"{v / 1e3:.1f} MW".replace(".", ",")
    return f"{v:.0f} {unit}"


# --- prioritisation -------------------------------------------------------------------------------------------
# A fixed, disclosed rule (proposal ⑤, F31): one point per criterion, all weighted equally until the weights are
# set professionally. Ties: more overheating days first, then the larger cooling demand.
PRIORITY_DAYS = 10   # overheating: more than this many days above PRIORITY_TH without cooling
PRIORITY_TH = 30
PRIORITY_CRITERIA = (("sensitive", "sensible Nutzung"), ("heat", "hitzebelastete Lage"),
                     ("no_chiller", "keine Kälteanlage erkannt"), ("overheating", "Überhitzung ohne Kühlung"))
# weights fixed 15.12.2026 (Steffi): the use and the overheating weigh most; a missing unit applies to 99 % of
# Berlin's buildings and only orders buildings of the same use and site
PRIORITY_WEIGHTS = {"sensitive": 3, "overheating": 3, "heat": 2, "no_chiller": 1}
PRIORITY_MAX = sum(PRIORITY_WEIGHTS.values())
PRIORITY_CLASSES = ((6, "hoch (6–9 Punkte)"), (4, "mittel (4–5 Punkte)"), (1, "niedrig (1–3 Punkte)"))
PRIORITY_RULE = ("Priorisierung nach fester Regel mit Gewichten (höchstens 9 Punkte): sensible Nutzung 3 Punkte "
                 "(Schule, Kita, Krankenhaus, Pflegeheim; ALKIS-Gebäudefunktion); Überhitzung ohne Kühlung 3 Punkte "
                 f"(mehr als {PRIORITY_DAYS} Tage über {PRIORITY_TH} °C im gewählten Szenario, Platzhalterwerte); "
                 "hitzebelastete Lage 2 Punkte (sehr ungünstige Wärmebelastung tags und nachts oder klimatisch "
                 "vulnerabler Bereich, Planungshinweiskarte Stadtklima 2022); keine Kälteanlage im Luftbild erkannt "
                 "1 Punkt. Stufen: hoch 6–9, mittel 4–5, niedrig 1–3 Punkte. Bei gleicher Punktzahl zuerst mehr "
                 "Überhitzungstage, dann höherer Kältebedarf. Gezeigt werden Gebäude mit mindestens einem Punkt.")


def _priority(db: Session, args: dict, bbox, polygon, top_n: int) -> dict:
    params: dict = {"cap": 40000, "th": PRIORITY_TH, "nd": PRIORITY_DAYS}
    join, where, sc = _where(db, params, bbox, polygon, args)
    params["d"] = _indoor_delta(db, sc)
    sens = _usage_sql(db, params, "sensibel")
    indoor = INDOOR_JOIN.replace("    JOIN", "    LEFT JOIN")
    crit = {"sensitive": f"COALESCE({sens}, false)",
            "heat": "COALESCE(bcl.very_unfavourable OR bcl.vulnerable_area, false)",
            "no_chiller": "cact.uuid IS NULL",
            "overheating": "COALESCE(il.days_over > :nd, false)"}
    score = " + ".join(f"({c})::int * {PRIORITY_WEIGHTS[k]}" for k, c in crit.items())
    inner = f"""
        SELECT b.uuid, b.namlag, b.hnr, kg.gfk_name AS bf, {cooling.ANNUAL} AS dem, il.days_over AS days,
               {", ".join(f"{c} AS {k}" for k, c in crit.items())}, {score} AS score
        {_BASE} {indoor} {join}
        WHERE {cooling.ANNUAL} IS NOT NULL {where}"""
    t = db.execute(text(f"""SELECT COUNT(*) AS n, {", ".join(f"COUNT(*) FILTER (WHERE {k}) AS {k}" for k in crit)},
                                   {", ".join(f"COUNT(*) FILTER (WHERE score >= {lo} AND score < {hi}) AS c{lo}"
                                              for lo, hi in ((6, 99), (4, 6), (1, 4)))}
                            FROM ({inner}) x"""), params).one()
    rows = db.execute(text(f"""SELECT * FROM ({inner}) x WHERE score > 0
                               ORDER BY score DESC, days DESC NULLS LAST, dem DESC NULLS LAST LIMIT :cap"""),
                      params).all()
    labels = dict(PRIORITY_CRITERIA)

    def reasons(r) -> str:
        out = [(labels[k] if k != "overheating" else f"{r.days} Tage über {PRIORITY_TH} °C")
               + f" (+{PRIORITY_WEIGHTS[k]})" for k in crit if getattr(r, k)]
        return " · ".join([r.bf] + out if r.bf else out)
    # three classes, not numbers: the map's quantile classes do not fit a few whole-number steps
    def cls(score: int) -> str:
        return next(name for lo, name in PRIORITY_CLASSES if score >= lo)
    features = [{"type": "Feature", "geometry": None,
                 "properties": {"bldg_uuid": r.uuid, "value": cls(int(r.score))}} for r in rows]
    ranking = _ranking_frame(_ranked(db, rows[:top_n], lambda r: int(r.score), reasons), f"Priorität (Punkte von {PRIORITY_MAX})",
                             "Punkte", ["alkis_function", "climate_model", "chillers", "indoor_mockup"], len(rows))
    n = t.n or 0
    kpis = [_kpi("building_count", "Gebäude im Gebiet", n, "Gebäude", integer=True)]
    kpis += [_kpi(f"prio_{k}", f"Kriterium {labels[k]} (+{PRIORITY_WEIGHTS[k]})", getattr(t, k), "Gebäude", integer=True,
                  share=round(100 * getattr(t, k) / n, 1) if n else None) for k in crit]
    kpis += [_kpi(f"prio_c{lo}", f"Stufe {name}", getattr(t, f"c{lo}"), "Gebäude", integer=True,
                  share=round(100 * getattr(t, f"c{lo}") / n, 1) if n else None) for lo, name in PRIORITY_CLASSES]
    return {
        "extent": _extent(db, [r.uuid for r in rows[:2000]]),
        "layer": "building_values_warm",
        "geojson": {"type": "FeatureCollection", "features": features, "color_by": {"label": "Priorität (Stufe)"}},
        "legend": {"label": "Priorität (Stufe)", "unit": None},
        "kpis": kpis,
        "ranking": ranking,
        "notes": [PRIORITY_RULE, PLACEHOLDER_NOTE, cooling.note(sc), COOLING_ACTUAL_NOTE],
    }


# ------------------------------------------------------------------------------------------------------------
# Step 5: retrofit path (proposal ⑤ "Sanierungspfad", F45) and new street trees (G5, F43, F4); both placeholders
# ------------------------------------------------------------------------------------------------------------
def run_path(db: Session, state: dict, bbox: str | None, polygon: dict | None) -> dict:
    """Cooling demand of the area year by year with and without a retrofit path (retrofit_path). The area sets the
    total; the filters and the path's own choice (state-owned or all, order) pick the buildings retrofitted."""
    p = state.get("path") or {}
    area_args, search_polygon, notes = resolve_area(db, state.get("area") or {}, polygon)
    sc = scenario_args(state.get("scenario") or {})
    sc.pop("year", None)
    flt = filter_args(state.get("filters") or {})
    flt.pop("owner", None)  # the path's own choice of buildings decides
    # retrofit_path takes no construction-year filter (it would clash with its own arguments)
    if flt.pop("min_year_built", None) is not None or flt.pop("max_year_built", None) is not None:
        notes.append("Der Baujahr-Filter wirkt beim Sanierungspfad nicht; die übrigen Filter wählen die Gebäude aus.")
    owner = "land_berlin" if p.get("owner", "land_berlin") == "land_berlin" else "alle"
    res = retrofit_path(db, bbox, search_polygon, interval_years=_num(p.get("interval_years")),
                        per_step=_num(p.get("per_step")), start_year=_num(p.get("start_year")),
                        end_year=_num(p.get("end_year")), order="oldest" if p.get("order") == "oldest" else None,
                        owner=owner, **sc, **area_args, **flt)
    if "error" in res:
        raise LookupError(res["error"])
    fr = res["frame"]
    plan = res["summary_for_llm"]["renovated_buildings"]
    pos = _positions(db, [b["bldg_uuid"] for b in plan])
    for b in plan:
        b["lon"], b["lat"] = pos.get(b["bldg_uuid"], (None, None))
    n_notes = [n.replace("(alle, ", "(alle Gebäude, ") for n in fr.get("notes", [])]
    return {"rows": fr["rows"], "plan": plan, "query": fr.get("query", {}),
            "notes": notes + n_notes + [cooling.DEMAND_NOTE]}


def _trees(db: Session, opts: dict, area: dict, area_args: dict, args: dict, polygon: dict | None, bbox) -> dict:
    """New street trees every n metres along a drawn line, a street (name, optionally in the chosen district) or
    at an address / place (street_trees_scenario); the map shows the trees and the buildings they shade."""
    street = (opts.get("street") or "").strip() or None
    drawn = polygon if area.get("kind") == "drawn" else None
    if not (street or drawn or area_args.get("address") or area_args.get("place")):
        raise LookupError("Für neue Straßenbäume bitte eine Straße eingeben, im Gebiet eine Adresse oder einen Ort "
                          "wählen oder eine Linie entlang der Straße zeichnen.")
    res = street_trees_scenario(db, bbox, drawn, street=street, spacing_m=_num(opts.get("spacing_m")),
                                districts=area_args.get("districts") if street else None,
                                address=None if street or drawn else area_args.get("address"),
                                place=None if street or drawn else area_args.get("place"),
                                climate=args.get("climate"), year=args.get("year"), setpoint=args.get("setpoint"))
    if "error" in res:
        raise LookupError(res["error"])
    s = res["summary_for_llm"]
    fr = res["frame"]
    save = s["saving_mwh_a"]
    kpis = [_kpi("new_trees", "neue Straßenbäume", s["new_trees"], "Bäume", integer=True),
            _kpi("existing_trees", "Bäume, die dort schon stehen", s["existing_trees_nearby"], "Bäume", integer=True),
            _kpi("shaded", "Gebäude mit beschatteter Fassade", s["shaded_buildings"], "Gebäude", integer=True),
            _kpi("shaded_demand", "Kältebedarf dieser Gebäude ohne neue Bäume", s["cooling_demand_shaded_mwh_a"] * 1000,
                 "kWh/a"),
            # saving_mwh_a: positive = less demand (min/std/max in MWh/a)
            _kpi("tree_saving", f"weniger Kältebedarf durch Verschattung ({s['saving_pct_std']} %, Spanne "
                                f"{save['min']:.0f} bis {save['max']:.0f} MWh/a)", save["std"] * 1000, "kWh/a"),
            _kpi("air_cooling", "Abkühlung der Umgebungsluft (Platzhalter)", s["air_cooling_k"], "K")]
    rows = [{"rank": k + 1, "id": f"street-{k}", "kind": "street", "title": r["street"], "subtitle": None,
             "value": r["new_trees"], "lon": None, "lat": None} for k, r in enumerate(s["per_street"])]
    trees = [f for f in res["geojson"]["features"] if f.get("geometry")]
    return {
        "extent": _geojson_extent(trees),
        "layer": res["layer"],
        "geojson": {**res["geojson"], "color_by": None},
        "legend": {"label": "Szenario neue Straßenbäume", "unit": None},
        "kpis": kpis,
        "ranking": _ranking_frame(rows, "neue Bäume", "Bäume", [x["id"] for x in fr["sources"]], len(rows)),
        "notes": list(fr.get("notes", [])),
        "scenario": cooling.label(cooling.scenario(args.get("climate"), args.get("year"), None, args.get("setpoint"))),
    }

