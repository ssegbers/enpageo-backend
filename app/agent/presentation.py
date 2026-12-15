"""Choosing how an answer is shown: map, bar, line, sunburst, table or text (the paper's research question).

Two choosers produce the same view spec, so they can be scored against the same expert ground truth:
  rule   condition (a) of the benchmark: looks only at the shape of the result frame (frames.shape), never at the
         question.
  model  condition (c), the paper's main method: the language model picks the representation from the question and
         a description of the frame's shape in words (describe_frame, MODEL_SYSTEM_PROMPT); build_view turns the
         wish into a view the frontend can draw, and falls back to the rule when the wish cannot be drawn from the
         frame (logged in the view as fallback). Version 2 of the prompt (12.12.2026), after the error analysis of
         the first benchmark run: description of the interface and of each representation, frame shape in words
         without technical fields.
  map_table  the fixed comparison condition (d).

View spec (what the frontend renders):
  type       map | bar | line | sunburst | table | kpi | text  (main representation)
  companions further representations offered next to it. 148 of the 165 expert ratings named two or more, with the
             table the most named overall (98) but rarely first (10), so the table is usually a companion.
  x, y       field names for bar/line (x: category or month, y: value)
  rows       optional rows for a bar instead of the frame's rows (the largest groups, or value + cross-check)
  fields     optional field definitions for those rows when they are not frame fields
  series     optional field splitting bar/line into several series
  hierarchy  grouping fields outer -> inner for sunburst
  value      value field for sunburst / kpi
  title      short heading
  chooser    which variant decided ("rule", "model", "map_table")
  rationale  one sentence why, logged for the evaluation
"""
import json

from .frames import shape

MAX_BAR_SHOWN = 15  # a bar chart shows at most this many groups (the largest); the table keeps all of them
MAX_LINE_SERIES = 8
VIEWS = ("map", "bar", "line", "sunburst", "table", "kpi", "text")
CHECK_FIELD = "cooling_actual"  # cross-check from detected chillers next to a demand value (analysis.CHECKS)


def _fields(fr, *types):
    return [f for f in fr["fields"] if f["type"] in types]


def _field(fr, name):
    return next((f for f in fr["fields"] if f["name"] == name), None)


def _title(value_field, group_fields):
    if not group_fields:
        return value_field["label"]
    return f"{value_field['label']} nach " + " und ".join(g["label"] for g in group_fields)


def _num(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _bar(view: dict, fr: dict, group: dict, value: dict, groups_for_title: list | None = None) -> dict:
    """Bar over groups; more than MAX_BAR_SHOWN groups -> the largest ones (the table keeps all)."""
    v = {**view, "type": "bar", "companions": ["table"], "x": group["name"], "y": value["name"],
         "title": _title(value, groups_for_title if groups_for_title is not None else [group]),
         "rationale": "Vergleich von Gruppen -> Balkendiagramm"}
    rows = fr["rows"]
    if len(rows) > MAX_BAR_SHOWN:
        v["rows"] = sorted(rows, key=lambda r: -_num(r.get(value["name"])))[:MAX_BAR_SHOWN]
        v["title"] += f" (die {MAX_BAR_SHOWN} größten von {len(rows)})"
        v["rationale"] = "viele Gruppen -> Balkendiagramm der größten, alle in der Tabelle"
    return v


def _check_bar(view: dict, fr: dict) -> dict | None:
    """One demand value with its cross-check from detected chillers (same unit) -> two bars."""
    quantitative = _fields(fr, "quantitative")
    check = _field(fr, CHECK_FIELD)
    if not quantitative or not check or not fr["rows"]:
        return None
    main, row = quantitative[0], fr["rows"][0]
    if main["name"] == CHECK_FIELD or main.get("unit") != check.get("unit") or row.get(main["name"]) is None \
            or row.get(CHECK_FIELD) is None:
        return None
    return {**view, "type": "bar", "companions": ["kpi", "table"], "x": "item", "y": "value",
            "rows": [{"item": main["label"], "value": row[main["name"]]},
                     {"item": check["label"], "value": row[CHECK_FIELD]}],
            "fields": [{"name": "item", "type": "nominal", "label": "Größe"},
                       {"name": "value", "type": "quantitative", "label": main["label"], "unit": main.get("unit")}],
            "title": f"{main['label']} und Abgleich mit erkannten Anlagen",
            "rationale": "Wert und Abgleichswert -> zwei Balken"}


def _series_view(view: dict, fr: dict, vtype: str = "line") -> dict:
    value = _fields(fr, "quantitative")[0]
    series = _fields(fr, "nominal")
    series_field = series[0]["name"] if series else None
    n_series = len({r.get(series_field) for r in fr["rows"]}) if series_field else 1
    if n_series > MAX_LINE_SERIES:
        return {**view, "type": "table", "companions": [], "title": _title(value, series), "rationale": "zu viele Zeitreihen -> Tabelle"}
    time = _fields(fr, "temporal")[0]["name"] if _fields(fr, "temporal") else "month"
    title = _title(value, []) + (" im Jahresverlauf" if time == "month" else " über die Jahre")
    if vtype == "bar":
        x = f"{time}_label" if fr["rows"] and f"{time}_label" in fr["rows"][0] else time
        return {**view, "type": "bar", "companions": ["table"], "x": x, "y": value["name"], "title": title,
                "rationale": "Zeitabschnitte vergleichen -> Balkendiagramm"}
    return {**view, "type": "line", "companions": ["table"], "x": time, "y": value["name"], "series": series_field,
            "title": title, "rationale": "Zeitachse -> Liniendiagramm"}


def choose_rule(fr: dict) -> dict:
    s = shape(fr)
    quantitative = _fields(fr, "quantitative")
    view = {"chooser": "rule"}

    if s["kind"] == "none":
        return {**view, "type": "text", "companions": [], "title": "Daten fehlen noch", "rationale": "benötigte Daten fehlen"}
    if s["total"] == 0 or not fr["rows"]:
        return {**view, "type": "text", "companions": [], "title": "Keine Treffer", "rationale": "leeres Ergebnis"}

    if s["kind"] == "features":
        # individual buildings/trees: where they are is the point of the answer
        if s["has_geometry"] and s["row_count"] > 1:
            return {**view, "type": "map", "companions": ["table"], "title": f"{s['total']} Treffer",
                    "rationale": "einzelne Objekte mit Lage -> Karte, dazu Tabelle"}
        return {**view, "type": "table", "companions": ["map"] if s["has_geometry"] else [], "title": "Treffer",
                "rationale": "einzelnes Objekt -> Tabelle"}

    value = quantitative[0] if quantitative else None
    if s["kind"] == "series":
        return _series_view(view, fr)

    # aggregate
    groups = [f for f in fr["fields"] if f["type"] in ("nominal", "ordinal")]
    if s["hierarchy_depth"] >= 2:
        return {**view, "type": "sunburst", "companions": ["table"], "hierarchy": fr["hierarchy"], "value": value["name"],
                "title": _title(value, groups), "rationale": "zwei Gruppierungsebenen -> Sunburst"}
    if s["row_count"] == 1 or not groups:
        return {**view, "type": "kpi", "companions": ["table"], "value": value["name"], "title": _title(value, groups),
                "rationale": "ein einzelner Wert -> Kennzahl, dazu Tabelle"}
    return _bar(view, fr, groups[0], value, groups)


def build_view(fr: dict, vtype: str, chooser: str = "model") -> dict | None:
    """A view of the requested type that the frontend can draw from this frame, or None if it cannot."""
    s = shape(fr)
    view = {"chooser": chooser}
    rows = fr["rows"]
    quantitative = _fields(fr, "quantitative")
    groups = [f for f in fr["fields"] if f["type"] in ("nominal", "ordinal") and f["name"] != "rank"]
    if vtype == "text":
        return {**view, "type": "text", "companions": [], "title": "Daten fehlen noch" if s["kind"] == "none" else "Antwort",
                "rationale": "Text"}
    if s["kind"] == "none" or not rows:
        return None
    if vtype == "table":
        return {**view, "type": "table", "companions": [], "title": f"{s['total']} Treffer" if s["kind"] == "features"
                else "Ergebnis", "rationale": "Tabelle"}
    if vtype == "map":
        if not s["has_geometry"]:
            return None
        return {**view, "type": "map", "companions": ["table"], "title": f"{s['total']} Treffer" if s["kind"] == "features"
                else "Ergebnis auf der Karte", "rationale": "Lage -> Karte, dazu Tabelle"}
    if vtype == "kpi":
        if s["kind"] != "aggregate" or len(rows) != 1 or not quantitative:
            return None
        return {**view, "type": "kpi", "companions": ["table"], "value": quantitative[0]["name"],
                "title": _title(quantitative[0], []), "rationale": "eine Größe -> Kennzahl"}
    if vtype == "line":
        return _series_view(view, fr) if s["kind"] == "series" else None
    if vtype == "sunburst":
        if s["hierarchy_depth"] >= 2 and quantitative:
            return {**view, "type": "sunburst", "companions": ["table"], "hierarchy": fr["hierarchy"],
                    "value": quantitative[0]["name"], "title": _title(quantitative[0], groups), "rationale": "Anteile -> Sunburst"}
        return None
    if vtype == "bar":
        if not quantitative:
            return None
        if s["kind"] == "series":
            return _series_view(view, fr, "bar")
        if s["kind"] == "aggregate" and len(rows) == 1:
            return _check_bar(view, fr)
        if groups and len(rows) >= 2:
            return _bar(view, fr, groups[0], quantitative[0])
    return None


# --- model chooser (condition c) ---------------------------------------------------------------------------------

MODEL_SYSTEM_PROMPT = """Du entscheidest, wie die Antwort eines Kälte- und Wärmekatasters für Berlin gezeigt wird.
Die Oberfläche: Eine Karte von Berlin ist immer sichtbar. Daneben steht der Chat mit einem Antwortfeld, in dem ein
Diagramm, eine Kennzahl oder eine Tabelle erscheinen kann. Ergebnisse mit Lage (Gebäude, Kälteanlagen, Flächen,
Gebiete) können auf der Karte markiert oder eingefärbt werden.

Mögliche Darstellungen und wofür sie gut sind:
- map (Karte): wenn wichtig ist, WO etwas liegt oder wie es räumlich verteilt ist – Gebäude oder Anlagen finden,
  Schwerpunkte, Gebiete. Auch wenn Gebäude nach einem Wert sortiert sind, zeigt die Karte, wo sie liegen.
- bar (Balkendiagramm): Werte mehrerer Kategorien, Gruppen oder Varianten vergleichen (z. B. Gebäudearten,
  Bezirke, Maßnahmen, Szenarien). Bei vielen Gruppen zeigt es die 15 größten.
- line (Liniendiagramm): wie sich ein Wert über die Zeit entwickelt, wenn nach dem Verlauf gefragt ist.
- sunburst (Anteile): wie sich ein Ganzes aus Teilen zusammensetzt.
- table (Tabelle): viele genaue Werte zum Nachschlagen; meist als Begleitung zu einer anderen Darstellung.
- kpi (Kennzahl): die Frage zielt auf eine einzelne Größe (wie viel, wie hoch, wie viele). Liegen dazu weitere
  Werte vor, kommen sie als Begleitung.
- text (kurzer Text): wenn es kein Ergebnis gibt, Daten fehlen oder eine Erklärung bzw. Empfehlung gefragt ist.

Wähle die Hauptdarstellung, mit der die Frage am besten beantwortet wird, und höchstens zwei Begleitdarstellungen.
Antworte nur mit JSON: {"main": "<Darstellung>", "companions": [<Darstellungen>]}."""


def describe_frame(fr: dict) -> str:
    """Shape of a result frame in words, without values and without technical fields (ids, rank)."""
    s = shape(fr)
    if s["kind"] == "none":
        return "Kein Ergebnis: die benötigten Daten fehlen im Kataster."
    if not fr["rows"]:
        return "Das Werkzeug hat gesucht, aber nichts gefunden (0 Treffer)."
    fields = [f for f in fr["fields"] if f["type"] != "id" and f["name"] != "rank"]
    groups = [f["name"] for f in fields if f["type"] in ("nominal", "ordinal")]
    values = [f["name"] for f in fields if f["type"] == "quantitative"]
    time_ = [f["name"] for f in fields if f["type"] == "temporal"]
    if s["kind"] == "features":
        d = f"{s['total']} einzelne Objekte gefunden ({s['row_count']} übergeben)"
        d += ", mit Lage (auf der Karte darstellbar)." if s["has_geometry"] else ", ohne Lage."
    elif s["kind"] == "series":
        d = f"Zeitreihe mit {s['row_count']} Punkten" + (f" (Zeitachse: {', '.join(time_)})" if time_ else "") + "."
    elif s["row_count"] == 1:
        d = "Ein einzelner zusammengefasster Wert (keine Gruppen)."
        if _check_bar({}, fr):
            d += " Dazu ein Abgleichswert aus erkannten Anlagen in derselben Einheit (als zwei Balken darstellbar)."
    else:
        d = f"Zusammengefasste Werte für {s['row_count']} Gruppen" + (f" nach {', '.join(groups[:2])}" if groups else "")
        d += " in zwei Ebenen." if s["hierarchy_depth"] >= 2 else "."
    if values:
        d += f" Werte: {', '.join(values[:6])}."
    if s["kind"] == "features" and groups:
        d += f" Merkmale: {', '.join(groups[:5])}."
    return d


def parse_choice(raw: str) -> dict:
    """{"main": ..., "companions": [...]} from the model's JSON answer; unknown names become None / are dropped."""
    try:
        d = json.loads(raw)
        main = str(d.get("main", "")).strip().lower()
        comp = [str(x).strip().lower() for x in (d.get("companions") or []) if str(x).strip().lower() in VIEWS]
        return {"main": main if main in VIEWS else None, "companions": comp}
    except Exception:  # noqa: BLE001 - an unparsable answer is a result, not a crash
        return {"main": None, "companions": []}


def choose_model(fr: dict, wish: dict | None) -> dict:
    """View from the model's wish ({"main", "companions"}); the rule decides when the wish cannot be drawn."""
    wish = wish or {"main": None, "companions": []}
    view = build_view(fr, wish["main"]) if wish.get("main") else None
    fallback = view is None
    if fallback:
        view = {**choose_rule(fr), "chooser": "model"}
    # companions the answer panel can switch to without a chart spec of their own: table, map, key figure
    companions = [c for c in wish.get("companions") or [] if c in ("table", "map", "kpi") and c != view["type"]
                  and build_view(fr, c) is not None]
    for c in view.get("companions") or []:  # keep what the view itself offers (e.g. the table)
        if c not in companions and c != view["type"]:
            companions.append(c)
    return {**view, "companions": companions[:3], "model_choice": wish, "fallback": fallback,
            "rationale": ("Sprachmodell wählt nicht darstellbar, Regel entscheidet" if fallback else
                          "Sprachmodell wählt aus Frage und Form des Ergebnisses")}


def choose_map_table(fr: dict) -> dict:
    """Fixed comparison condition of the benchmark and the user study: always map + table, whatever the question
    (the classic cadastre answer). The table is always shown in the answer panel; the map shows the hits, or the
    districts / area asked about (fixed_map_layer). No chart, no key figure, no text from the model."""
    s = shape(fr)
    view = {"chooser": "map_table"}
    if s["kind"] == "none":
        return {**view, "type": "text", "companions": [], "title": "Daten fehlen noch", "rationale": "benötigte Daten fehlen"}
    if s["total"] == 0 or not fr["rows"]:
        return {**view, "type": "text", "companions": [], "title": "Keine Treffer", "rationale": "leeres Ergebnis"}
    title = f"{s['total']} Treffer" if s["kind"] == "features" else "Ergebnis"
    return {**view, "type": "table", "companions": [], "title": title, "rationale": "fester Modus: Karte + Tabelle"}


# "model" without a wish (no language model available, e.g. the direct tool endpoint) behaves like the rule
CHOOSERS = {"rule": choose_rule, "map_table": choose_map_table, "model": lambda fr: choose_model(fr, None),
            # third cadastre of the user study (direct.py): the model picks the representation itself; via /api/answer
            # (no model) it behaves like the rule
            "direct": choose_rule}


def choose(fr: dict | None, chooser: str = "rule", wish: dict | None = None) -> dict | None:
    if not fr:
        return None
    if chooser == "model":
        return choose_model(fr, wish)
    return CHOOSERS.get(chooser, choose_rule)(fr)
