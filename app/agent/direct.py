"""Third cadastre of the user study (/de/maps?ansicht=sprachmodell, chooser "direct"): the language model alone.

No tools, no presentation rule: the model gets a description of the database and the instruction to answer
truthfully, to say when data is missing, to name source and uncertainty, and to answer as text plus, if it wants,
one representation. It writes its own SQL (read-only, checked, time-limited, at most MAX_QUERIES queries) and
then the answer. The answer panel shows exactly the rows of the query the model picks, in the representation it
picks; nothing is added from the tools (no sources, notes or cross-checks).
"""
import json
import logging
import os
import re
import time

import httpx
from sqlalchemy import text
from sqlalchemy.orm import Session

from .frames import field, frame

log = logging.getLogger(__name__)

MAX_QUERIES = 3
MAX_ROWS = 500          # rows fetched per query
ROWS_FOR_MODEL = 30     # rows the model sees per query
STATEMENT_TIMEOUT_MS = 25000
MAX_MAP_BUILDINGS = 40000
# reasoning of qwen3 for writing queries: slower, but without it the queries were mostly wrong (test 15.12.2026)
THINK = os.getenv("DIRECT_THINK", "1") == "1"
# every answer of this condition, for the evaluation of the user study (relative to the backend's working directory)
LOG_PATH = os.getenv("DIRECT_LOG", "benchmark/results/direct_answers.jsonl")

ALLOWED_SCHEMAS = ("emc", "emp", "core_bldg", "core_base", "core_veg")
# study answers, logins and system catalogues stay out of reach (on top of the read-only transaction)
FORBIDDEN = re.compile(r"core_study|zoning|citydb|public\s*\.|information_schema|pg_|\blo_|dblink|copy\s|"
                       r"set_config|current_setting|\binto\b|;\s*\S", re.I)

SYSTEM_PROMPT = """Du bist das Kältekataster Berlin. Du beantwortest Fragen zu Berliner Gebäuden, ihrem Kältebedarf,
Kälteanlagen, Hitze und Energie direkt aus der Datenbank. Du hast keine Werkzeuge außer SQL-Abfragen (PostgreSQL 16 mit
PostGIS, nur lesend).

Regeln:
- Antworte wahrheitsgemäß. Nenne nur Zahlen, die in einem Abfrageergebnis stehen oder daraus gerechnet sind. Erfinde nichts.
- Wenn die Daten für eine Frage nicht vorhanden sind (oder nur teilweise), sage das klar und nenne, was fehlt.
- Nenne in der Antwort die Quelle der Werte und ihre Unsicherheit (z. B. Spanne min–max, Annahme statt Messung).
- Antworte kurz auf Deutsch (höchstens 5 Sätze), Zahlen mit Einheit und deutschem Zahlenformat.
- Sei schnell: höchstens 3 Abfragen, meist reicht eine. Rechne Summen und Anteile in SQL, nicht im Kopf.

Antworte IMMER mit genau einem JSON-Objekt, entweder
  {"sql": "<eine SELECT-Abfrage>"}                     um eine Abfrage auszuführen (du bekommst das Ergebnis zurück), oder
  {"antwort": "<Text>", "darstellung": {...} oder null}  als endgültige Antwort.
"darstellung" ist freiwillig. Wenn du eine willst: {"typ": "zahl" | "balken" | "linie" | "tabelle" | "karte",
 "abfrage": <Nummer der Abfrage, deren Ergebnis gezeigt wird>, "x": "<Spalte für Kategorien/Zeitachse>",
 "y": "<Spalte mit dem Wert>", "titel": "<kurzer Titel>", "einheiten": {"<Spalte>": "<Einheit>"}}
 - zahl: eine Zeile, y = Hauptwert; tabelle: alle Zeilen; balken/linie: x und y; karte: das Ergebnis braucht eine
   Spalte uuid (Gebäude-ID aus emc.building), y färbt die Gebäude ein.
Spaltennamen in SQL kurz und ohne Leerzeichen (AS kaeltebedarf_kwh).

Datenbank (Geometrien in EPSG:25833, Meter):
emc.building b: alle Gebäude Berlins (ALKIS), uuid (Schlüssel für alle Tabellen), geom (Grundriss), gfk (Code der
  ALKIS-Gebäudefunktion), bezgfk (Name der Gebäudefunktion, z. B. 'Wohnhaus', 'Verwaltungsgebäude',
  'Allgemein bildende Schule', 'Krankenhaus'), namlag (Adresse(n) als Text, z. B. 'Badensche Straße 29', mehrere mit ';').
emc.district: Bezirke, name (z. B. 'Mitte', 'Spandau'), geom. Gebäude im Bezirk: JOIN emc.district d ON
  ST_Intersects(d.geom, b.geom) WHERE d.name = 'Spandau' (schnell über den räumlichen Index).
emc.param_building pb (pb.bldg_uuid = b.uuid): "Year of construction" (Baujahr als Text), "PrimaryUsageZoneType"
  (Nutzungsart, z. B. 'Buero-, Verwaltungs- oder Amtsgebaeude', '(Grosses) Mehrfamilienhaus', 'Schule,
  Kindertagesstaette und sonstige Betreuungsgebaeude'), "Heated area" (beheizte Fläche m²). Spaltennamen in "".
emp.emblive e (e.uuid = b.uuid): street_name (Adresse), postcode, year_of_construction, cons_c1r1 (Heizwärmebedarf kWh/a,
  EnergyMap-Simulation, klimabereinigt).
core_bldg.cooling_base_building cb (cb.uuid = b.uuid): Kältebedarf je Gebäude OHNE Klimawandel und Maßnahmen.
  source = 'simulation': Gebäudesimulation SimStadt + EnergyPlus, Wetterjahr 2024 (keine Spanne: kwh_min = kwh_std = kwh_max);
  source = 'kennwert': Schätzung je Gebäudefunktion und Baualter (keine Messung). Spalten: kwh_std (Hauptwert kWh/a),
  kwh_min, kwh_max (Spanne), kwh_m2a_std (spezifisch, kWh/(m²·a)), ref_area_m2 (Bezugsfläche von kwh_m2a_std), ngf_m2 (Nettogrundfläche), cooling_group (Nutzungsgruppe),
  age_class (Baualtersklasse), measures_apply (Maßnahmen wirken), setpoint_base_c, vlh_mean (Volllaststunden h/a),
  eer_min/eer_mean/eer_max (Leistungszahl einer Kälteanlage).
  Kältebedarf in einem Szenario = cb.kwh_std * core_bldg.f_climate_factor('<gering|mittel|stark>', <Jahr 2025–2050>, 'cool')
    * CASE WHEN cb.measures_apply THEN core_bldg.f_measure_factor(ARRAY['verschattung_aussen']::text[], 'cool', 'std') ELSE 1 END
    (für die Spanne kwh_min/kwh_max mit f_measure_factor(..., 'cool', 'min'/'max')).
  Standardszenario des Katasters, wenn die Frage nichts anderes sagt: mittlerer Klimawandel, Jahr 2030, Maßnahme
    außenliegende Fensterverschattung ('verschattung_aussen'). Weitere Maßnahmen: 'lueftung_nutzer', 'nachtlueftung_auto',
    'fenstertausch', 'sanierung' (Wirkung je Maßnahme in core_bldg.demand_measure: label, cool_pct_min/std/max).
  Benötigte Kälteleistung (kW) = Kältebedarf / cb.vlh_mean. Kältestrom bei Versorgung mit Kälteanlagen = Kältebedarf / cb.eer_mean.
core_bldg.cooling_estimate_building cact (cact.uuid = b.uuid, nur Gebäude mit im Luftbild erkannter Kälteanlage):
  n_units, unit_classes, has_cooling_tower, capacity_kw_min/mean/max (installierte Kälteleistung, KIT-Schätzung),
  cooling_kwh_min/mean/max (bilanzierter Kälteenergieverbrauch aus Leistung × Volllaststunden), electricity_kwh_min/mean/max.
core_bldg."Chillers": einzelne erkannte Dach-Kälteanlagen (Luftbild), class ('ACC_1_Fan', 'ACC_2_Fans', 'ACC_Large' =
  luftgekühlte Kondensatoren; 'CT_Base_induced', 'CT_forced', 'CT_forced_difficult' = Kühltürme; 'Hybrid_supposed'),
  fans, capacity_kw, capacity_sd_kw (Standardabweichung), geom. Zuordnung zum Gebäude: core_bldg.chiller_assignment
  (objectid, host_uuid = Gebäude auf dem die Anlage steht, supplied_uuid = versorgtes Gebäude).
core_bldg.building_climate (uuid): pet14h (gefühlte Temperatur 14 Uhr, °C), t2m04h (Lufttemperatur 4 Uhr, °C), rating,
  very_unfavourable, vulnerable_area (Klimamodell Berlin 2022, heutiger Zustand).
core_bldg.envelope_building (uuid): baujahr, u_wall, u_roof, u_window, u_mean (typische U-Werte nach Baualter, W/(m²K)).
core_bldg.building_ownership (uuid): owner_class (Grundstück des Landes Berlin), bezirk.
core_bldg.pv_potential_building (uuid): potential_kwp. core_bldg.pv_installed_building (uuid): installed_kwp.
core_bldg.data_center_building (uuid): Rechenzentren (OpenStreetMap/PeeringDB, unvollständig), names, operators.
core_bldg.building_monument (uuid): is_baudenkmal.
core_bldg.v_cooling_simulated (bldg_uuid): simulierter Kältebedarf 2024 ganz Berlin (SimStadt + EnergyPlus):
  yearly_cooling_kwh, peak_cooling_kw, heated_area_m2, specific_cooling_kwh_m2.
core_bldg.usage_cooling_profile: usage_zone_type, pct_01 … pct_12 (Anteil des Jahresbedarfs je Monat in %).
core_base.cooling_network: bestehende Kältenetze (name, operator, capacity_mw, plant_geom, area_geom).
core_base.climate_area: Stadtklima-Flächen (kind, pet14h, t2m04h, rating, geom).
core_veg.strassenbaeume, core_veg.anlagenbaeume: Bäume (art_dtsch, baumhoehe, kronedurch, bezirk, geom).
emc.block: Blöcke mit Einwohnern (population, geom).
Nicht vorhanden: gemessene Verbräuche einzelner Gebäude, Lastgänge und Tageswerte, künftige Außentemperaturen,
Dach- und Fassadenbegrünung, andere Städte als Berlin."""

TYPES = {"zahl": "kpi", "balken": "bar", "linie": "line", "tabelle": "table", "karte": "map", "text": "text"}
TIME_NAMES = re.compile(r"^(jahr|year|monat|month)", re.I)


def _ollama(messages: list[dict], model: str, think: bool = THINK) -> str:
    from .chat import OLLAMA_BASE_URL, OLLAMA_CLIENT_CERT, OLLAMA_CLIENT_KEY
    cert = (OLLAMA_CLIENT_CERT, OLLAMA_CLIENT_KEY) if OLLAMA_CLIENT_CERT and OLLAMA_CLIENT_KEY else None
    body = {"model": model, "stream": False, "format": "json", "think": think,
            "options": {"temperature": 0}, "messages": messages}
    with httpx.Client(cert=cert, timeout=170.0) as client:
        r = client.post(f"{OLLAMA_BASE_URL}/api/chat", json=body)
    r.raise_for_status()
    return (r.json().get("message") or {}).get("content") or ""


def _parse(raw: str) -> dict:
    raw = raw.strip()
    try:
        out = json.loads(raw)
    except ValueError:
        m = re.search(r"\{.*\}", raw, re.S)
        try:
            out = json.loads(m.group(0)) if m else {}
        except ValueError:
            out = {}
    return out if isinstance(out, dict) else {}


def check_sql(sql: str) -> str | None:
    """Reason why the query is refused, or None. The transaction is read-only on top of this."""
    s = sql.strip().rstrip(";").strip()
    if not re.match(r"^(select|with)\b", s, re.I):
        return "Nur SELECT-Abfragen (oder WITH … SELECT) sind erlaubt."
    if FORBIDDEN.search(s):
        return "Die Abfrage greift auf nicht freigegebene Tabellen oder Funktionen zu (oder enthält mehrere Anweisungen)."
    for schema in re.findall(r"\b(?:from|join)\s+\"?([a-z_][a-z0-9_]*)\"?\s*\.", s, re.I):
        if schema.lower() not in ALLOWED_SCHEMAS:
            return f"Schema {schema} ist nicht freigegeben. Erlaubt: {', '.join(ALLOWED_SCHEMAS)}."
    return None


def run_sql(db: Session, sql: str) -> dict:
    """Run one checked query in a read-only, time-limited transaction; never changes anything."""
    reason = check_sql(sql)
    if reason:
        return {"error": reason}
    s = sql.strip().rstrip(";")
    try:
        db.rollback()
        db.execute(text("SET TRANSACTION READ ONLY"))
        db.execute(text(f"SET LOCAL statement_timeout = {STATEMENT_TIMEOUT_MS}"))
        res = db.execute(text(s))
        cols = list(res.keys())
        rows = [dict(zip(cols, r)) for r in res.fetchmany(MAX_ROWS + 1)]
    except Exception as e:  # noqa: BLE001 - the model sees the error and may correct its query
        msg = str(getattr(e, "orig", e)).split("\n")[0][:300]
        if "statement timeout" in msg:
            msg = "Abfrage nach 25 s abgebrochen (zu langsam). Vereinfache sie oder grenze das Gebiet ein."
        return {"error": msg}
    finally:
        db.rollback()
    truncated = len(rows) > MAX_ROWS
    rows = [{k: _plain(v) for k, v in r.items()} for r in rows[:MAX_ROWS]]
    return {"columns": cols, "rows": rows, "row_count": len(rows), "truncated": truncated}


def _plain(v):
    if v is None or isinstance(v, (bool, int, str)):
        return v
    try:
        f = float(v)
        return round(f, 3)
    except (TypeError, ValueError):
        return str(v)


def _for_model(n: int, result: dict) -> str:
    if "error" in result:
        return f"Abfrage {n}: FEHLER {result['error']}"
    shown = result["rows"][:ROWS_FOR_MODEL]
    more = result["row_count"] - len(shown)
    tail = f" (+{more} weitere Zeilen nicht gezeigt" + (", Ergebnis bei 500 abgeschnitten" if result["truncated"] else "") \
        + ")" if more > 0 or result["truncated"] else ""
    return (f"Abfrage {n}: {result['row_count']} Zeilen{tail}\n"
            + json.dumps(shown, ensure_ascii=False, default=str))


def _frame(result: dict, want: dict) -> dict:
    """Result frame of the query the model shows; field types from the values and column names."""
    units = want.get("einheiten") if isinstance(want.get("einheiten"), dict) else {}
    rows = result["rows"]
    fields = []
    for c in result["columns"]:
        vals = [r.get(c) for r in rows if r.get(c) is not None]
        if c.lower() in ("uuid", "bldg_uuid"):
            t = "id"
        elif TIME_NAMES.match(c) and vals and all(isinstance(v, (int, float)) for v in vals):
            t = "temporal"
        elif vals and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in vals):
            t = "quantitative"
        else:
            t = "nominal"
        fields.append(field(c, t, c.replace("_", " "), units.get(c) if t == "quantitative" else None))
    id_col = next((f["name"] for f in fields if f["type"] == "id"), None)
    kind = "features" if id_col else "aggregate"
    return frame(kind, fields, rows, [], ids=[str(r[id_col]) for r in rows] if id_col else None,
                 total=result["row_count"])


def _view(fr: dict, want: dict, typ: str) -> dict:
    names = [f["name"] for f in fr["fields"]]
    quant = [f["name"] for f in fr["fields"] if f["type"] == "quantitative"]
    others = [f["name"] for f in fr["fields"] if f["type"] in ("nominal", "temporal", "ordinal")]
    y = want.get("y") if want.get("y") in names else (quant[0] if quant else None)
    x = want.get("x") if want.get("x") in names else (others[0] if others else None)
    v = {"type": typ, "companions": ["table"] if typ not in ("table", "text") else [], "title": str(want.get("titel") or ""),
         "chooser": "direct", "rationale": "vom Sprachmodell gewählt"}
    if typ in ("bar", "line"):
        if not (x and y):
            return {**v, "type": "table", "companions": [], "rationale": "Darstellung nicht zeichenbar, Tabelle"}
        v.update({"x": x, "y": y})
    if typ == "kpi":
        if not y or len(fr["rows"]) != 1:
            return {**v, "type": "table", "companions": [], "rationale": "Darstellung nicht zeichenbar, Tabelle"}
        v["value"] = y
    return v


def run_direct(db: Session, message: str, history: list[dict] | None = None, model: str | None = None) -> dict:
    from .chat import OLLAMA_MODEL
    model = model or OLLAMA_MODEL
    msgs = [{"role": "system", "content": SYSTEM_PROMPT}]
    for h in (history or [])[-6:]:
        if h.get("role") in ("user", "assistant") and h.get("content"):
            msgs.append({"role": h["role"], "content": str(h["content"])[:1500]})
    msgs.append({"role": "user", "content": message})
    results: list[dict] = []
    queries: list[str] = []
    final: dict | None = None
    think = THINK
    for step in range(MAX_QUERIES + 2):
        out = _parse(_ollama(msgs, model, think))
        if out.get("sql") and len(queries) < MAX_QUERIES and not out.get("antwort"):
            sql = str(out["sql"])
            queries.append(sql)
            res = run_sql(db, sql)
            results.append(res)
            # speed: reasoning for writing (and correcting) a query, not for wording the answer from a good result
            think = THINK and "error" in res
            msgs.append({"role": "assistant", "content": json.dumps({"sql": sql}, ensure_ascii=False)})
            left = MAX_QUERIES - len(queries)
            msgs.append({"role": "user", "content": _for_model(len(queries), res) +
                         (f"\n(Noch {left} Abfrage(n) möglich.)" if left else
                          "\nKeine weitere Abfrage möglich: gib jetzt die endgültige Antwort als JSON mit \"antwort\".")})
            continue
        if out.get("antwort"):
            final = out
            break
        # neither a query nor an answer (or a query beyond the limit): ask once more for the answer
        msgs.append({"role": "user", "content": "Gib jetzt die endgültige Antwort als JSON mit \"antwort\" "
                                                 "(und optional \"darstellung\")."})
    reply = str((final or {}).get("antwort") or "Dazu konnte ich keine Antwort finden.").strip()

    want = (final or {}).get("darstellung") if isinstance((final or {}).get("darstellung"), dict) else None
    fr = view = geojson = None
    layer = None
    if want:
        typ = TYPES.get(str(want.get("typ", "")).lower())
        try:
            n = int(want.get("abfrage") or len(results))
        except (TypeError, ValueError):
            n = len(results)
        res = results[n - 1] if 1 <= n <= len(results) else (results[-1] if results else None)
        if typ and typ != "text" and res and "rows" in res and res["rows"]:
            fr = _frame(res, want)
            if typ == "map":
                id_col = next((f["name"] for f in fr["fields"] if f["type"] == "id"), None)
                quant = [f["name"] for f in fr["fields"] if f["type"] == "quantitative"]
                y = want.get("y") if want.get("y") in quant else (quant[0] if quant else None)
                if id_col:
                    geojson = {"type": "FeatureCollection", "features": [
                        {"type": "Feature", "geometry": None,
                         "properties": {"bldg_uuid": str(r[id_col]), "value": r.get(y) if y else 1}}
                        for r in res["rows"][:MAX_MAP_BUILDINGS]]}
                    if y:
                        geojson["color_by"] = {"label": y.replace("_", " "),
                                               "unit": (want.get("einheiten") or {}).get(y) if isinstance(want.get("einheiten"), dict) else None}
                    layer = "building_values_cool"
                    view = {"type": "map", "companions": ["table"], "title": str(want.get("titel") or ""),
                            "chooser": "direct", "rationale": "vom Sprachmodell gewählt"}
                else:
                    view = _view(fr, want, "table")
            else:
                view = _view(fr, want, typ)
    out = {"reply": reply, "geojson": geojson, "layer": layer, "frame": fr, "view": view,
           "direct": {"queries": queries, "errors": [r.get("error") for r in results if "error" in r],
                      "representation": want}}
    _log_answer(message, out, model)
    return out


def _log_answer(message: str, out: dict, model: str) -> None:
    """The answers of this condition vary between participants: keep each one (question, queries, reply, the rows
    shown) for the evaluation of the user study. No personal data: the study questions only."""
    if not LOG_PATH:
        return
    try:
        fr = out.get("frame") or {}
        rec = {"time": time.strftime("%Y-%m-%dT%H:%M:%S"), "model": model, "question": message, "reply": out["reply"],
               **out["direct"], "view": (out.get("view") or {}).get("type"), "rows": (fr.get("rows") or [])[:20]}
        os.makedirs(os.path.dirname(LOG_PATH) or ".", exist_ok=True)
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
    except Exception as e:  # noqa: BLE001 - logging must never break an answer
        log.warning("direct answer log failed: %r", e)
