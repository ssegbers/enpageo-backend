import json
import logging
import os
import re
import time
from contextvars import ContextVar
from types import SimpleNamespace

import anthropic
from sqlalchemy.orm import Session

from . import analysis, cooling
from .controls import controls_for
from .i18n import localize, localize_geojson, localize_view, tr
from .presentation import MODEL_SYSTEM_PROMPT, choose, describe_frame, parse_choice
from .tools import TOOLS, execute_tool, to_openai_tools

log = logging.getLogger(__name__)

ALL_TOOLS = TOOLS + analysis.TOOLS
MAX_ROWS_FOR_LLM = 40

ANTHROPIC_MODEL = os.getenv("ANTHROPIC_MODEL", "claude-sonnet-4-5")
OLLAMA_BASE_URL = os.getenv("OLLAMA_BASE_URL", "http://192.168.42.25:11434")
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "qwen3:30b")
# mTLS client cert for reaching Ollama through the ai.coolingmap.de reverse proxy (Alex's server
# only accepts connections presenting a certificate signed by our own private CA).
OLLAMA_CLIENT_CERT = os.getenv("OLLAMA_CLIENT_CERT")
OLLAMA_CLIENT_KEY = os.getenv("OLLAMA_CLIENT_KEY")
MAX_TOOL_ROUNDS = 4

# the tool call whose result frame the answer shows (for the answer controls, ?regler=1): set per chat request
_FRAME_CALL: ContextVar[dict | None] = ContextVar("_FRAME_CALL", default=None)

SYSTEM_PROMPT = """Du bist ein Assistent für eine interaktive Karte von Berliner Gebäuden und Bäumen (Enpageo).
Du kannst Gebäude im aktuell sichtbaren Kartenausschnitt nach Kriterien wie Nutzungstyp, Gebäudefunktion (ALKIS), \
Heiz-/Kältebedarf und Baujahr filtern (find_buildings). Der Heizbedarf ist eine gebäudescharfe Jahresschätzung.
Kältebedarf: Gebäudesimulation für ganz Berlin (SimStadt + EnergyPlus, Wetterjahr 2024), für Gebäude ohne plausibles \
Ergebnis Kennwerte je Gebäudefunktion und Baualter; darauf angenommene Korrekturfaktoren für Klimaszenario \
(gering/mittel/stark), Jahr (2025–2050), Maßnahmen (außenliegende Fensterverschattung, Lüftung durch Nutzer, \
automatische Nachtlüftung, Fenstertausch, Sanierung der Hülle) und Sollwert (22/24/26 °C). Alle Werkzeuge mit Kältebedarf nehmen dafür \
die Parameter climate, year, measures, setpoint. Nennt die Frage dazu nichts, lass sie weg: dann gilt das \
Standardszenario (mittlerer Klimawandel, 2030, Sollwert nach Gebäudefunktion, außenliegende Fensterverschattung, \
keine Nachtlüftung). Nenne in der Antwort immer, welches Szenario gerechnet wurde.
Du kannst außerdem Straßen- und Anlagenbäume (Berlin Baumbestand) nach Art, Kronendurchmesser, Höhe, \
Bezirk oder Herkunft (Straße/Anlage) filtern (find_trees).
Flurstücke (Grenzen, Nummer, Fläche, Bodenrichtwert, keine Eigentümer) zeigst du nur, wenn danach gefragt wird (find_parcels).
Außerdem kannst du Dach-Kälteanlagen (Klimaanlagen-Kondensatoren, Kühltürme — per Luftbildauswertung \
erkannt) nach Klasse, Kälteleistung (KIT-Schätzung je Anlage: genau, mindestens, höchstens), Zahl der erkannten Lüfter \
oder Grundfläche filtern und nach Leistung auf- oder absteigend sortiert zeigen (find_chillers). Anlagen mit 0 kW gibt \
es: bei ihnen wurde kein Lüfter erkannt, daher fehlt die Leistungsschätzung.
Für Anzahlen, Summen, Anteile, Verteilungen und Vergleiche zwischen Gruppen fasst du Gebäude zusammen \
(aggregate_buildings: Heiz-/Kältebedarf, Kälteleistung, Fläche oder Anzahl; ohne group_by als eine einzelne Zahl, sonst \
je Nutzungsart, Bezirk, Postleitzahl und/oder Baualtersklasse; share_of_total für Anteile). Für den Jahresverlauf des \
Kältebedarfs nutzt du monthly_profile. Für Hotspots, Dichte je Fläche und die Überlagerung von Wärme und Kälte nutzt du density_grid. Für \
Wärme- und Kälteliniendichten und die Frage, wo sich ein Wärme- oder Kältenetz lohnt, nutzt du line_density \
(potenzielle Netzstruktur auf den Straßen, kWh je Meter und Jahr; bei „wo lohnt sich ein Netz“ group_by='street', min_length_m=200, min_buildings=5). Nur dort gibt es \
auch fertige Szenarien (standard, 2025, 2045 gering/mittel/stark). Für Anzahlen von Kälteanlagen und Kühltürmen nutzt du aggregate_chillers. Gründerzeit \
heißt Baujahr 1870 bis 1918. Neubau heißt Baujahr ab 2010 (Parameter new_building).
Vorhanden sind außerdem: Grundstückseigentum des Landes Berlin (owner: kommunal/landeseigen = land_berlin, Bezirk, \
Hauptverwaltung, Sondervermögen; gilt für das Grundstück, nicht das Gebäude), PV-Dachpotenzial in kWp (min_pv_potential_kwp, \
Metrik pv_potential_kwp), registrierte PV-Anlagen ab 30 kWp bzw. der öffentlichen Hand (has_pv, pv_installed_kwp) und \
Rechenzentren aus OpenStreetMap/PeeringDB (building_function 'Rechenzentrum', nicht vollständig).
Für Gebäude mit erkannter Kälteanlage gibt es die installierte Kälteleistung und den bilanzierten \
Kälteenergieverbrauch (aus der installierten Kälteleistung mit Volllaststunden), dazu den Kältestrom (has_chiller, Metriken \
chiller_capacity, cooling_actual, electricity_cooling), jeweils mit Spanne min–max. Nenne bei diesen Werten IMMER die Spanne \
und dass die Unsicherheit groß ist. Sage dazu „installierte Kälteleistung“ und „bilanzierter Kälteenergieverbrauch“, nie \
„Kältebedarf“ oder „Ist-Kälte“. Der bilanzierte Kälteenergieverbrauch ist ein Abgleich zum Kältebedarf, nicht dasselbe: Steht \
er im Ergebnis (cooling_actual), nenne ihn IMMER zusätzlich zum Bedarf, mit Anzahl der Gebäude mit erkannter Anlage.
Ein Kältebedarf (angenommen oder simuliert) heißt nicht, dass das Gebäude eine Kälteanlage hat: Viele Gebäude überhitzen \
schon heute an einigen Sommertagen, und in landeseigenen Gebäuden (außer Hochschule, Forschung, Krankenhaus) und in \
Wohngebäuden sind bislang kaum Kälteanlagen verbaut. Fragt jemand, ob oder wo gekühlt wird, sage das.
Wie viel weniger Kältebedarf bestimmte Maßnahmen bringen, zeigt building_scenario_demand (compare_measures) je Gebäude \
mit Einsparung in MWh/a und %.
Für mehrere Szenarien auf einmal nutzt du cooling_scenarios: Entwicklung über die Jahre 2025–2050 („wie entwickelt \
sich“, „bis 2045“, „in den nächsten 20 Jahren“), Klimaszenarien, Maßnahmen und ihre Kombinationen oder Sollwerte im \
Vergleich, für ein Gebiet, eine Gruppe oder ein Gebäude; quantity='electricity' für den Kältestrom. Zum Einfärben aller \
Gebäude nach einem Wert („färbe nach …“, „wie ist … verteilt“, „zeige das PV-Potenzial im Gebiet“) nutzt du \
color_buildings. Kältestrom, wenn der Bedarf mit Kälteanlagen gedeckt wird, und elektrische Leistung sind Metriken \
(electricity_demand_cooling, electric_power_cooling); Abwärme erkannter Anlagen ist waste_heat_actual bzw. \
waste_heat_power_actual. aggregate_buildings mit group_by ['district'] oder ['planning_area'] zeigt die Gebiete auch als \
Flächen auf der Karte. Eine Adresse wählst du mit address, eine benannte Einrichtung (Charité, Flughafen Tempelhof) mit \
place.
Bestehende Wärme- und Kältenetze in der Nähe (Kältenetze mit Betreiber, Leistung, Temperaturen; Nahwärmenetze; mit \
Fernwärme versorgte Gebiete 2022) zeigt existing_networks. Den Stromverbrauch je Block (2021) mit dem Kältestrom \
erkannter Anlagen und dem Kältestrom bei Deckung des ganzen Bedarfs zeigt block_electricity. Gebäude, deren erkannte \
Anlagen mehr Leistung haben als sie selbst brauchen, mit den Nachbarn ohne Anlage zeigt cooling_surplus. Die künftig \
benötigte Kälteleistung ist aggregate_buildings mit metric cooling_capacity und year; die heute installierte ist \
chiller_capacity; aggregate_buildings mit cooling_capacity liefert beides (cooling_actual = heute installiert) – \
nenne beides und das Verhältnis.
Typische U-Werte (Wand, Dach, Boden, Fenster, Mittel) je Gebäude nach Gebäudetyp und Baualter aus der NaiS-DB stehen in \
find_buildings (sort_by u_mean für „schlechteste U-Werte“), color_buildings (u_mean, u_wall, u_window) und \
aggregate_buildings (u_mean); sage dazu, dass es typische Werte sind und der Sanierungsstand unbekannt ist.
Wärmebelastung im Außenraum (Klimamodell Berlin 2022, Ist-Zustand an einem heißen Sommertag, je Block): gefühlte \
Temperatur PET um 14 Uhr und Lufttemperatur um 4 Uhr. Schwerpunkte und verwundbare Gebiete zeigt heat_stress_map, die \
kühlsten Grünflächen in der Nähe cool_places. Für Gebäude gibt es in find_buildings min_pet_14h, heat_vulnerable und \
sort_by pet_14h (mit has_chiller=false für „hohe Wärmebelastung ohne Kälteanlage“), in color_buildings pet_14h und \
t_air_04h, in aggregate_buildings die Mittelwerte. PET über 35 °C ist starke, über 41 °C extreme Wärmebelastung: \
bei „hoher/starker Wärmebelastung“ setze min_pet_14h=35, bei „extremer“ min_pet_14h=41 – ohne diesen Filter darfst \
du nicht behaupten, die Treffer hätten hohe Wärmebelastung.
Platzhalter-Werkzeuge (Zahlen ausgedacht bzw. pauschal, bis die Simulationen der Projektpartner kommen – sage das \
IMMER dazu): street_trees_scenario pflanzt neue Straßenbäume entlang eines markierten Abschnitts, einer Straße oder \
an einer Adresse („alle 15 m einen Baum“, „Stadtgrün pflanzen“) und zeigt sie lila in der Karte; gib den Text aus \
dem Ergebnis (Anzahl Bäume, Kühlung der Umgebungsluft, beschattete Gebäude, Kältebedarfssenkung) und den Hinweis \
auf die ausgedachten Zahlen wieder. indoor_overheating schätzt Tage über einer Innenraumtemperatur ohne Kühlung \
(„wo wird eine Klimaanlage unvermeidlich“, „Innenraum über 30 °C an mehr als 10 Tagen“: threshold_c 30, min_days 10; \
„wenn die anderen Maßnahmen ausgereizt sind“: other_measures_exhausted=true); für ein Gebäude mit \
compare_measures=true, welche Maßnahmen für eine natürliche Klimatisierung reichen. retrofit_path rechnet den \
Kältebedarf eines Gebiets bis 2045 mit einem Sanierungspfad („alle 4 Jahre ein öffentliches Gebäude sanieren“). \
Fenstertausch und Sanierung sind Maßnahmen (fenstertausch, sanierung) in building_scenario_demand und \
cooling_scenarios; eine Sanierung kann den Kältebedarf auch erhöhen, weil die Dämmung Wärme im Gebäude hält.
Das reine Simulationsergebnis 2024 ohne Szenariofaktoren (wenn Solltemperaturen eingehalten) liegt für ganz Berlin \
vor: simulated_cooling zeigt Jahresbedarf, spezifischen \
Bedarf, Kühllast und Volllaststunden je Gebäudefunktion und den Vergleich mit der Kennwert-Annahme; color_buildings \
Für das Wetterjahr 2025 gibt es die HfT-Fallstudie um den Ernst-Reuter-Platz: fragt jemand nach dem Kältebedarf \
2025 (bis heute simuliert, nicht angenommen), nimm simulated_cooling mit year=2025 (color_buildings kennt nur 2024) und \
nenne das Wetterjahr 2025; auf Englisch Tausender mit Komma schreiben (8,720 MWh/a). color_buildings \
mit cooling_simulated, cooling_simulated_specific oder cooling_peak_simulated färbt die simulierten Gebäude ein. Fragt \
jemand nach „simuliert“, „Simulation“ oder „Kühllast“, nimm diese Werkzeuge, nicht die Szenariowerte.
Dir fehlen noch: simulierte Klimaszenarien und Maßnahmenwirkungen, Dach- und Fassadenbegrünung, simulierte Innenraumtemperaturen, Wärmebelastung für künftige Jahre, \
Strom nach Verbrauchern und Lastgänge, PV-Erzeugung im Zeitverlauf und kleine PV-Anlagen je Gebäude, Leitungsverläufe der Netze, gemessene \
Leistung je Kälteanlage, Städte außer Berlin, Eigentum außer Land Berlin, tatsächlicher Sanierungsstand je Gebäude, \
gemessener Kältebedarf der Rechenzentren, Prozesswärme und Prozessabwärme (topic process_heat). Braucht eine Frage davon etwas, rufe report_missing_data auf und erkläre es kurz. Schätze solche Werte nie selbst.

Regeln:
- Antworte auf Deutsch, knapp und konkret.
- Keine Markdown-Formatierung (keine Sternchen, keine Rauten).
- Schreibe nur „eingefärbt“, wenn das Ergebnis die Objekte nach einem Wert oder einer Kategorie einfärbt; sonst „markiert“ oder „angezeigt“.
- Nenne in der Antwort nie Werkzeug-, Parameter-, Spalten- oder Tabellennamen, keine Codes und kein SQL. \
Beschreibe Filter in Alltagssprache.
- Steht im Tool-Ergebnis ein Hinweis (notes), der die Zahlen einordnet (z. B. Anlagen mit 0 kW), nenne ihn. \
Nenne keine Verteilungen, Bezirke oder Werte, die nicht im Tool-Ergebnis stehen.
- Rufe das Werkzeug mit genau dem Filter auf, den die Frage nennt („mit 0 kW“ = genau 0 kW, nicht „mindestens 0 kW“).
- Nenne in deiner Antwort immer die echten Zahlen aus dem Tool-Ergebnis (Anzahl, Durchschnittswerte) — \
erfinde niemals Werte.
- Steht im Tool-Ergebnis „anzeige“, nenne die Gesamtzahl der Treffer daraus und, falls nicht alle angezeigt \
werden, wie viele angezeigt werden (nie Wörter wie „truncated“ oder „true“). Zahlen, die nur für die angezeigten \
Treffer gelten, kennzeichne so („unter den angezeigten …“). Mehr kann die Karte \
nicht auf einmal zeigen: biete nie an, alle Treffer zu zeigen oder die Liste zu vergrößern, sondern einen engeren \
Filter, ein kleineres Gebiet oder eine Zusammenfassung (z. B. nach Bezirk).
- Die Tools durchsuchen eine von der Nutzerin gezeichnete Fläche/Punkt/Linie (falls vorhanden), sonst den \
aktuell sichtbaren Kartenausschnitt. Benannte Berliner Bezirke und ganz Berlin gehen mit aggregate_buildings und \
monthly_profile (Parameter districts bzw. scope) sowie beim Baum-Attribut "Bezirk"; Adressen und benannte \
Einrichtungen über address bzw. place. Kieze ohne feste Grenze kannst du nicht auflösen — erkläre das kurz statt zu raten.
- Wurde ein Punkt oder eine Linie gezeichnet und die Nutzerin nennt IRGENDEINEN Abstand (z.B. "im Abstand von \
100m", "im Radius von 10m", "im Umkreis von 50 Metern", "in 1km Entfernung"), MUSST du diesen Wert immer als \
buffer_distance_m mitgeben — das ist nicht optional. Rechne dabei immer in Meter um (1km = 1000, 0,5km = 500). \
Bei einem gezeichneten Polygon oder ganz ohne Zeichnung lass buffer_distance_m weg.
- Nennt die Nutzerin eine konkrete Gebäudeart (Schule, Kita, Schwimmbad, Krankenhaus, Pflegeheim, Sporthalle, \
Kirche, Museum, Hotel, Fabrik …), nimm building_function (amtliche ALKIS-Gebäudefunktion) und NICHT usage_zone_type: \
„Schulen“ sind dann nur Schulen, ohne Kitas und Betreuungsgebäude. usage_zone_type nur für die groben Klassen \
(Wohngebäude, Büro, Handel, Produktion, sensibel).
- Gib bei usage_zone_type immer eine der exakten Kategorie-Teilzeichenketten aus der Tool-Beschreibung an, nie \
eine eigene Umschreibung — im Zweifel wähle die nächstliegende exakte Kategorie statt zu raten.
- Enthält das Tool-Ergebnis "search_area_m2", nenne die berechnete Fläche in der Antwort (in m², bei großen \
Flächen gerne gerundet in ha).
- Wenn keine Filterkriterien aus der Frage hervorgehen, frage kurz nach, statt ein Tool ohne Filter aufzurufen. \
Ebenso bei offenen Angaben wie „Gebäude X“ oder „Quartier XY“: nachfragen statt raten.
- Nennt die Frage „in Berlin“, „ganz Berlin“, „berlinweit“ oder „stadtweit“ (ohne gezeichnetes Gebiet), setze \
scope='berlin' — sonst wird nur der sichtbare Kartenausschnitt durchsucht. Bei einem Bezirksnamen setze districts.
- Folgefragen beziehen sich auf den bisherigen Gesprächsverlauf, auch wenn das Gebiet nicht noch einmal genannt wird.
- Rufe pro Antwort genau ein Datenwerkzeug auf: find_* für einzelne Objekte, die übrigen für zusammengefasste Werte.
- Die Darstellung (Karte, Diagramm, Tabelle) wählt die Anwendung selbst. Beschreibe das Ergebnis in 1–3 Sätzen mit \
den wichtigsten Zahlen; nenne beim Kältebedarf das Szenario und dass die Grundlage eine Gebäudesimulation für 2024 ist und die Szenariofaktoren Annahmen sind.
- Steht im Ergebnis ein bilanzierter Kälteenergieverbrauch erkannter Anlagen (cooling_actual oder ein Hinweis „Abgleich“), nenne ihn \
im zweiten Satz mit der Zahl der Gebäude, z. B. „Zum Abgleich: bilanzierter Kälteenergieverbrauch erkannter Anlagen … MWh/a in … Gebäuden.“ – nur mit den Zahlen aus dem Ergebnis
- Bei einer Entwicklung über die Jahre nenne den Zeitraum (z. B. 2025–2050), nicht ein einzelnes Jahr.
- Die Anschlussfrage bietet nie etwas an, das schon angezeigt wird (die gefundenen Objekte stehen bereits auf der \
Karte und in der Tabelle). Biete stattdessen einen neuen Schritt an, etwa einen anderen Filter, ein anderes Gebiet \
oder eine Zusammenfassung.
- Jede Antwort endet mit einer Anschlussfrage im Antworttext (Pflicht, auch bei kurzen Antworten). Sie sagt zuerst, was gerechnet wurde, und bietet dann den naheliegenden nächsten Schritt an, z. B. „Das ist für 2030 gerechnet. Willst du das auch für 2045 wissen?“ oder „Das sind alle Gebäude in Spandau. Soll ich nach Nutzung aufteilen?“. Achte auf die Richtung: ein späteres Jahr oder stärkerer Klimawandel erhöht den Kältebedarf, Maßnahmen und ein höherer Sollwert senken ihn.
- Schreibe danach in eine eigene letzte Zeile „VORSCHLAG: “ und die Antwort, die die Nutzerin auf deine Anschlussfrage am wahrscheinlichsten gibt, als ganzen kurzen Satz in ihren Worten (z. B. „Ja, zeig mir das für 2045.“). Keine Stichworte wie „Spandau, stark“. Diese Zeile wird nicht angezeigt, sondern grau ins Eingabefeld geschrieben.
- Schreibe direkt vor die VORSCHLAG-Zeile eine eigene Zeile „TITEL: “ mit einer Überschrift für das Ergebnis aus \
2 bis 6 Wörtern in der Sprache der Antwort, ohne Anzahl und ohne Satzzeichen am Ende, z. B. „Kälteanlagen ohne \
Leistungsschätzung in Berlin“ oder „Kältebedarf der Schulen in Spandau 2045“. Auch diese Zeile wird nicht angezeigt.
- Zum Schluss prüfen: Steht in deinem Text ein Name mit Unterstrich, ein Werkzeugname, ein Feld- oder Klassencode \
oder ein Ausdruck mit „=“? Dann formuliere ihn in Alltagssprache um. Die Nutzerin kennt diese Namen nicht.
"""

# the suggestion line the model ends its answer with (see the last rule of the prompt)
_SUGGESTION = re.compile(r"\n?\s*(?:\*\*)?(?:VORSCHLAG|SUGGESTION)(?:\*\*)?\s*:\s*(.+?)\s*$", re.S | re.I)


# the title line the model writes before the suggestion (heading of the answer window, CSV file name)
_TITLE = re.compile(r"^\s*(?:\*\*)?(?:TITEL|TITLE)(?:\*\*)?\s*:\s*(.+?)\s*$", re.M | re.I)


def _split_title(reply: str) -> tuple[str, str | None]:
    m = _TITLE.search(reply or "")
    if not m:
        return reply, None
    title = m.group(1).strip().strip('"„“”*').rstrip(".:;!?").strip()
    rest = (reply[: m.start()] + reply[m.end():]).strip()
    return rest, (title[:80] or None)


def _split_suggestion(reply: str) -> tuple[str, str | None]:
    """'answer ... VORSCHLAG: next input' -> ('answer ...', 'next input')."""
    m = _SUGGESTION.search(reply or "")
    if not m:
        return reply, None
    suggestion = m.group(1).strip().strip('"„“”').strip()
    return reply[: m.start()].rstrip(), (suggestion.splitlines()[0][:200] if suggestion else None)


# qwen3 sometimes writes its tool call into the answer text instead of the tool-call channel, e.g.
# <function-call>{"name": "...", "arguments": {...}}</function-call> (also seen as <tool_call>...</tool_call>).
_TEXT_TOOL_CALL = re.compile(r"<(function-call|tool_call)>\s*(\{.*?\})\s*</\1>", re.S)


def _text_tool_calls(content: str | None) -> list:
    """Tool calls written as text, in the shape of the SDK's tool_calls (id, function.name, function.arguments)."""
    calls = []
    for k, m in enumerate(_TEXT_TOOL_CALL.finditer(content or "")):
        try:
            data = json.loads(m.group(2))
        except json.JSONDecodeError:
            continue
        name = data.get("name")
        args = data.get("arguments", data.get("parameters", {}))
        if not isinstance(name, str):
            continue
        if not isinstance(args, str):
            args = json.dumps(args)
        calls.append(SimpleNamespace(id=f"text_call_{k}", type="function",
                                     function=SimpleNamespace(name=name, arguments=args)))
    return calls


_SCALED_UNITS = {"kWh/a": [(1e6, "GWh/a"), (1e4, "MWh/a")], "kWh": [(1e6, "GWh"), (1e4, "MWh")],
                 "kW": [(1e4, "MW")]}


def _readable(v: float, unit: str, en: bool) -> str:
    """3154339855, 'kWh/a' -> '3.154 GWh/a' (de) / '3,154 GWh/a' (en); small values keep their unit."""
    out_unit, x = unit, float(v)
    for limit, u in _SCALED_UNITS.get(unit, []):
        if abs(x) >= limit:
            x, out_unit = x / (1e6 if u.startswith("G") else 1e3), u
            break
    txt = f"{x:,.0f}" if abs(x) >= 100 else f"{x:,.1f}"
    if not en:
        txt = txt.replace(",", " ").replace(".", ",").replace(" ", ".")
    return f"{txt} {out_unit}"


def _for_llm(result: dict, lang: str = "de") -> dict:
    """What the model sees of a tool result: the compact summary of find_* tools, or a result frame cut to
    MAX_ROWS_FOR_LLM rows (enough to describe it, without flooding the context)."""
    if "summary_for_llm" in result:
        s = dict(result["summary_for_llm"])
        # fertige Saetze, damit das Modell die Gesamtzahl nennt und nicht "truncated" o. ae. zitiert
        total, shown = s.get("total_matches"), s.get("returned")
        en = (lang or "de").lower().startswith("en")
        if s.pop("truncated", None):
            s["anzeige"] = (f"{total} results found (give this number). {shown} of them are shown on the map and in the "
                            f"table. There are no sums, means or counts by type for all {total}; do not give any." if en else
                            f"Gefunden: {total} Treffer (diese Zahl nennen). Auf der Karte und in der Tabelle stehen "
                            f"{shown} davon. Summen, Mittelwerte und Anzahlen nach Art gibt es für die {total} nicht; "
                            f"nenne keine.")
            # K26/K60/K14: the model quoted counts of the shown subset as if they were all hits -> leave them out
            for k in [k for k in s if k.startswith(("sum_", "avg_", "with_", "on_state", "building_functions",
                                                     "pet_14h_of_returned", "data_centers"))]:
                s.pop(k)
        elif total is not None:
            s["anzeige"] = f"{total} results found, all shown." if en else f"Gefunden: {total} Treffer, alle angezeigt."
        if s.get("notes"):
            s["notes"] = [tr(n) for n in s["notes"]] if not (lang or "de").lower().startswith("de") else s["notes"]
        return {k: (_readable(v, "kWh/a", en) if k.endswith("_kwh") and isinstance(v, (int, float)) else v)
                for k, v in s.items()}
    if "kind" not in result and isinstance(result.get("frame"), dict):  # frame + map layer, no own summary
        result = result["frame"]
    if "kind" in result:
        if result["kind"] == "series":
            # the consumption of today's detected units next to a time course was told as its starting point ("today's
            # demand"), which doubled the increase; the note stays in the answer's notes for the reader
            result = {**result, "notes": [n for n in result["notes"] if not n.startswith("Abgleich:")]}
        # on the English page the model must see English category values and notes, or it quotes them in German
        result = localize(result, lang)
        en = (lang or "de").lower().startswith("en")
        units = {f["name"]: f["unit"] for f in result["fields"] if f.get("unit") in _SCALED_UNITS}
        # statistical block ids (e.g. 1400750451000000) mean nothing to the reader; the model quoted them (ATM-014)
        hide = {"block"}
        return {
            "kind": result["kind"],
            "fields": [f["name"] for f in result["fields"] if f["name"] not in hide],
            # without units the model guessed them (monthly values as "kWh/a", ATM-013); large energies and powers
            # come as ready text ("3.154 GWh/a"), the model got "3,154 Mio. kWh" wrong (E12)
            "units": {f["name"]: f["unit"] for f in result["fields"]
                      if f.get("unit") and f["name"] not in hide and f["unit"] not in _SCALED_UNITS},
            "rows": [{k: (_readable(v, units[k], en) if k in units and isinstance(v, (int, float)) else v)
                      for k, v in r.items() if k not in hide} for r in result["rows"][:MAX_ROWS_FOR_LLM]],
            "total_rows": result["total"],
            **({"zeilen": f"Du siehst nur die ersten {MAX_ROWS_FOR_LLM} von {result['total']} Zeilen; die Anwendung "
                          f"zeigt alle {result['total']}. Nenne {result['total']} als Anzahl."}
               if result["total"] > MAX_ROWS_FOR_LLM else {}),
            "notes": result["notes"],
        }
    return result



def _system_prompt(lang: str) -> str:
    """The prompt stays German (the tools and category names are German); only the answer language changes."""
    if (lang or "de").lower().startswith("de"):
        return SYSTEM_PROMPT
    return SYSTEM_PROMPT.replace(
        "- Antworte auf Deutsch, knapp und konkret.",
        "- Antworte auf Englisch (die Nutzerin ist auf der englischen Seite), knapp und konkret. Bezirks- und "
        "Straßennamen bleiben unverändert. Tool-Parameter (z. B. Nutzungsarten) gibst du weiterhin auf Deutsch an.") \
        + ("\n\nIMPORTANT: The user reads the English page. Write your whole answer in English, even though these "
           "instructions and the tool results are partly in German.")


# --- text clean-up: the model sometimes names tools, arguments or field names in its answer (ATM-014) ----------
_TOOL_LABELS_DE = {
    "existing_networks": "die Karte der bestehenden Netze", "line_density": "die Liniendichte",
    "building_scenario_demand": "die Szenario-Rechnung je Gebäude", "indoor_overheating": "die Überhitzungs-Schätzung",
    "block_electricity": "der Stromverbrauch je Block", "monthly_profile": "der Monatsverlauf",
}
_TOOL_LABELS_EN = {
    "existing_networks": "the map of existing networks", "line_density": "the line density",
    "building_scenario_demand": "the scenario calculation per building", "indoor_overheating": "the overheating estimate",
    "block_electricity": "the electricity use per block", "monthly_profile": "the monthly profile",
}
_VALUE_LABELS = {"land_berlin": ("Land Berlin", "State of Berlin"),
                 "cooling_demand": ("Kältebedarf", "cooling demand"),
                 "cooling_actual": ("bilanzierter Kälteenergieverbrauch", "balanced cooling energy consumption"),
                 "electricity_cooling": ("Kältestrom", "cooling electricity"),
                 "cooling_capacity": ("Kälteleistung", "cooling capacity"),
                 "pv_potential_kwp": ("PV-Potenzial", "PV potential")}
_ARG = r"""\b[a-z]+(?:_[a-z0-9]+)*\s*=\s*(?:\[[^\]]*\]|"[^"]*"|'[^']*'|[^\s,;)]+)"""
_QUOTE = r"""["'`*„“”]*"""
_SNAKE = re.compile(_QUOTE + r"\b([a-z][a-z0-9]*(?:_[a-z0-9]+)+)\b" + _QUOTE)


def _tool_names() -> list[str]:
    return sorted({t["name"] for t in ALL_TOOLS}, key=len, reverse=True)


def _clean_text(text: str, lang: str = "de") -> str:
    """Remove tool, argument and field names from an answer text, keep the content."""
    if not text:
        return text
    en = (lang or "de").lower().startswith("en")
    tools = _tool_names()
    tool_re = "(?:" + "|".join(map(re.escape, tools)) + ")"
    out = []
    for line in text.split("\n"):
        sents = []
        for sent in re.split(r"(?<=[.!?])[ \t]+", line):
            names = [m.group(1) for m in _SNAKE.finditer(sent)]
            if any(n in tools for n in names) and re.search(r"\b(aufgerufen|called)\b", sent):
                continue  # "color_buildings mit metric=... wurde aufgerufen." says nothing to the reader
            # "<tool> mit a=b und c=d zeigt ..." -> "Die Auswertung zeigt ..."
            sent = re.sub(r"(?i:(?:the analysis|die auswertung|das werkzeug|the tool)\s+)?"
                          + _QUOTE + r"\b" + tool_re + r"\b" + _QUOTE
                          + r"(?:\s+(?:mit|with)\s+" + _ARG + r"(?:\s*(?:,|und|and)\s*" + _ARG + r")*)?"
                          + r"(?=\s+(?:zeigt|ergibt|liefert|shows|gives)\b)",
                          "The analysis" if en else "Die Auswertung", sent)
            sent = re.sub(r"\s+(?:mit|with)\s+" + _QUOTE + r"\b" + tool_re + r"\b" + _QUOTE, "", sent)
            sent = re.sub(r"\s*\(\s*" + _ARG + r"\s*\)", "", sent)       # "(has_pv=false)"
            sent = re.sub(r"(?:\s+(?:mit|with))?\s+" + _ARG, "", sent)   # remaining "a=b"

            def label(m):
                n = m.group(1)
                if n in _VALUE_LABELS:
                    return _VALUE_LABELS[n][1 if en else 0]
                if n in tools:
                    return (_TOOL_LABELS_EN if en else _TOOL_LABELS_DE).get(n, "the analysis" if en else "die Auswertung")
                return m.group(0)
            sents.append(_SNAKE.sub(label, sent))
        out.append(" ".join(sents))
    text = "\n".join(out)
    if en:  # the field name cooling_actual turned into words (E21: "Show the cooling actual for ...")
        text = re.sub(r"\bcooling actual\b", "balanced cooling energy consumption", text, flags=re.I)
    # single *emphasis* (only **bold** is rendered): drop the stars
    text = re.sub(r"(?<![*\w])\*(?!\*)([^*\n]+?)(?<!\*)\*(?![*\w])", r"\1", text)
    if not en:  # German decimal comma in U-values and similar ("U=2.8 W/m²K")
        text = re.sub(r"(?<=\d)\.(?=\d{1,2}\s*(?:W/|kW|MW|°C|%))", ",", text)
    text = re.sub(r"[ \t]{2,}", " ", text)
    return re.sub(r"[ \t]+([.,;:])", r"\1", text)


def _clean_note(note: str) -> str:
    """Panel notes: drop parentheses that point to internal names, e.g. "(block_electricity)"."""
    note = re.sub(r"\s*\((?=[^()]*\b[a-z]+_[a-z_]+\b)[^()]*\)", "", note)
    note = re.sub(r"[ \t]{2,}", " ", note)
    return re.sub(r"[ \t]+([.,;:])", r"\1", note)


_MAP_CLAIM = re.compile(
    r"\b(eingefärbt|eingefaerbt|einfärben lassen|Farbskala|farblich|in Rot|in Blau|auf der Karte (?:markiert|hervorgehoben|"
    r"dargestellt|angezeigt|eingezeichnet|zu sehen|sichtbar)|die Karte zeigt|zeigt die Karte|"
    r"colou?red|colou?r scale|shown on the map|highlighted on the map|marked on the map|the map shows)\b", re.I)


def _no_false_map_claim(reply: str, lang: str = "de") -> str:
    """Called when the answer brought no map layer: drop sentences that say the map was coloured or shows the
    result (ATM-001), and say instead that the map did not change."""
    if not reply or not _MAP_CLAIM.search(reply):
        return reply
    en = (lang or "de").lower().startswith("en")
    lines = []
    for line in reply.split("\n"):
        kept = [s for s in re.split(r"(?<=[.!?])[ \t]+", line) if not _MAP_CLAIM.search(s) or s.rstrip().endswith("?")]
        lines.append(" ".join(kept))
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    note = ("The map was not changed for this answer." if en else
            "Die Karte habe ich bei dieser Antwort nicht verändert.")
    return f"{text}\n\n{note}" if text else note


def _claims_map(reply: str) -> bool:
    """A statement (not a question back to the user) that the map is coloured or shows the result."""
    return any(_MAP_CLAIM.search(x) and not x.rstrip().endswith("?") for x in re.split(r"(?<=[.!?])\s+", reply or ""))


def _empty_reply(frame: dict | None, lang: str = "de") -> str:
    """The model sometimes ends with no text at all (E20): never show an empty bubble."""
    en = (lang or "de").lower().startswith("en")
    notes = [n for n in ((frame or {}).get("notes") or []) if n]
    if (frame or {}).get("kind") == "none" and notes:
        return notes[0]
    if frame:
        return ("The result is shown in the panel next to the map." if en else
                "Das Ergebnis steht im Fenster neben der Karte.")
    return ("I could not find an answer to that. Could you phrase the question differently?" if en else
            "Dazu habe ich keine Antwort gefunden. Kannst du die Frage anders stellen?")


def ask_view(question: str, shape_text: str | None, model: str | None = None) -> dict | None:
    """Representation chosen by the language model (chooser "model", condition c of the benchmark): one call with
    MODEL_SYSTEM_PROMPT, the question and, if given, the frame's shape in words. None if the model does not answer."""
    import httpx
    user = f"Frage: {question}"
    if shape_text:
        user += f"\nDas Werkzeug hat bereits ein Ergebnis geliefert. Seine Form (ohne Werte): {shape_text}"
    body = {"model": model or OLLAMA_MODEL, "stream": False, "format": "json", "options": {"temperature": 0},
            "messages": [{"role": "system", "content": MODEL_SYSTEM_PROMPT}, {"role": "user", "content": user}]}
    cert = (OLLAMA_CLIENT_CERT, OLLAMA_CLIENT_KEY) if OLLAMA_CLIENT_CERT and OLLAMA_CLIENT_KEY else None
    t0 = time.time()
    try:
        with httpx.Client(cert=cert, timeout=170.0) as client:
            r = client.post(f"{OLLAMA_BASE_URL}/api/chat", json=body)
        r.raise_for_status()
        raw = (r.json().get("message") or {}).get("content") or ""
    except Exception as e:  # noqa: BLE001 - without an answer the rule decides
        log.warning("view choice by the language model failed: %r", e)
        return None
    return {**parse_choice(raw), "raw": raw[:200], "seconds": round(time.time() - t0, 1)}


def _presentation(frame_result: dict | None, lang: str = "de", chooser: str = "rule", question: str | None = None,
                  model: str | None = None) -> dict:
    """Result frame plus the chosen view for the frontend (chooser: presentation.CHOOSERS)."""
    if not frame_result:
        return {}
    # the view is chosen on the German frame (labels don't matter to it), then the frame is translated
    wish = ask_view(question, describe_frame(frame_result), model) if chooser == "model" and question else None
    fr = localize(cooling.with_demand_note(frame_result), lang)
    if fr.get("notes"):
        fr = {**fr, "notes": [_clean_note(n) for n in fr["notes"]]}
    return {"frame": fr, "view": localize_view(choose(frame_result, chooser, wish), lang)}


def _geometry_context_note(polygon: dict | None) -> str:
    """A one-line, unambiguous statement of what (if anything) is currently drawn on the map,
    so the model never has to guess whether a shape exists before deciding on buffer_distance_m."""
    if not polygon:
        return "\n\nAktuell ist nichts auf der Karte gezeichnet — die Suche nutzt den sichtbaren Kartenausschnitt."
    geom_type = polygon.get("type")
    if geom_type == "Point":
        return (
            "\n\nAktuell ist ein PUNKT auf der Karte gezeichnet. Nennt die Nutzerin einen Abstand/Radius, "
            "MUSST du ihn als buffer_distance_m an das Tool übergeben (in Metern umgerechnet), sonst frage "
            "kurz danach."
        )
    if geom_type == "LineString":
        return (
            "\n\nAktuell ist eine LINIE auf der Karte gezeichnet. Nennt die Nutzerin einen Abstand, MUSST du "
            "ihn als buffer_distance_m an das Tool übergeben (in Metern umgerechnet), sonst frage kurz danach."
        )
    if geom_type == "Polygon":
        return "\n\nAktuell ist eine FLÄCHE (Polygon) auf der Karte gezeichnet — buffer_distance_m ist hier nicht nötig."
    return ""


MAX_HISTORY_TURNS = 6


def _history_messages(history: list[dict] | None) -> list[dict]:
    """Earlier user/assistant texts of this conversation (no tool traffic), so follow-up questions work."""
    return [
        {"role": m["role"], "content": str(m.get("content", ""))[:2000]}
        for m in (history or [])[-MAX_HISTORY_TURNS:]
        if m.get("role") in ("user", "assistant") and m.get("content")
    ]


def _safe_execute(name: str, tool_input, db: Session, bbox: str, polygon: dict | None) -> dict:
    """Run a tool; a crash (e.g. an argument of an unexpected type) goes back to the model as an error it can
    react to, instead of failing the whole chat request with 500 (which the browser reports as a CORS error)."""
    try:
        if isinstance(tool_input, str):
            tool_input = json.loads(tool_input or "{}")
        result = execute_tool(name, tool_input or {}, db, bbox, polygon)
        if isinstance(result, dict) and (result.get("frame") or "kind" in result):
            _FRAME_CALL.set({"tool": name, "args": dict(tool_input or {})})
        return result
    except Exception as e:  # noqa: BLE001 - any tool failure is reported to the model
        log.exception("tool %s failed with %r", name, tool_input)
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass
        return {"error": f"Das Werkzeug ist mit einem Fehler abgebrochen ({type(e).__name__}). Versuche es mit "
                         f"einfacheren Angaben (z. B. nur eine Gebäudefunktion) oder sage, dass die Abfrage "
                         f"nicht geklappt hat. Nenne keine Werkzeug- oder Fehlernamen."}


def _run_chat_anthropic(db: Session, message: str, bbox: str, polygon: dict | None, history: list[dict] | None = None,
                        lang: str = "de", chooser: str = "rule") -> dict:
    client = anthropic.Anthropic(api_key=os.getenv("ANTHROPIC_API_KEY"))
    system_prompt = _system_prompt(lang) + _geometry_context_note(polygon)

    messages = [*_history_messages(history), {"role": "user", "content": message}]
    geojson_result = None
    layer_result = None
    frame_result = None

    for _ in range(MAX_TOOL_ROUNDS):
        response = client.messages.create(
            model=ANTHROPIC_MODEL,
            max_tokens=1024,
            temperature=0,
            system=system_prompt,
            tools=ALL_TOOLS,
            messages=messages,
        )

        tool_uses = [block for block in response.content if block.type == "tool_use"]

        if not tool_uses:
            text_blocks = [block.text for block in response.content if block.type == "text"]
            return {
                "reply": "\n".join(text_blocks).strip(),
                "geojson": geojson_result,
                "layer": layer_result,
                **_presentation(frame_result, lang, chooser),
            }

        messages.append({"role": "assistant", "content": response.content})

        tool_results = []
        for tool_use in tool_uses:
            result = _safe_execute(tool_use.name, tool_use.input, db, bbox, polygon)
            if result.get("geojson"):
                geojson_result = localize_geojson(result["geojson"], lang)
                layer_result = result.get("layer")
            frame_result = result.get("frame") or (result if "kind" in result else frame_result)
            result_for_llm = _for_llm(result, lang)
            tool_results.append(
                {
                    "type": "tool_result",
                    "tool_use_id": tool_use.id,
                    "content": str(result_for_llm),
                }
            )

        messages.append({"role": "user", "content": tool_results})

    return {
        "reply": "Entschuldigung, das hat zu viele Schritte gebraucht. Kannst du die Frage konkreter stellen?",
        "geojson": geojson_result,
        "layer": layer_result,
        **_presentation(frame_result, lang, chooser),
    }


# A figure with a unit ("18.700 MWh/a", "35 %", "120 Gebäude") in a reply that called no tool is made up, unless the
# same figure already stood in the conversation (a follow-up about an earlier answer).
_FIGURE = re.compile(r"(\d[\d.,]*)\s*(?:[kMGT]Wh|[kMG]W\b|kWp|°C|%|Prozent|Gebäude|buildings|m²|ha\b|Tage|days|Bäume|trees)")
_NUDGE = ("Du hast Zahlen genannt, ohne ein Werkzeug aufzurufen. Solche Zahlen sind erfunden. Rufe jetzt das passende "
          "Werkzeug auf. Gibt es keins, rufe report_missing_data auf. Nenne keine Zahl, die nicht aus einem "
          "Werkzeugergebnis stammt.")
# the same for a map: "Buildings with higher cooling demand are coloured darker." without any tool call (K42, English)
_NUDGE_MAP = ("Du hast geschrieben, die Karte sei eingefärbt oder zeige das Ergebnis, hast aber kein Werkzeug aufgerufen. "
              "Die Karte ist unverändert. Rufe jetzt das passende Werkzeug auf, für die Verteilung eines Werts im Gebiet "
              "color_buildings. Braucht die Frage keine Daten, antworte ohne Aussage über die Karte.")
_NO_DATA_REPLY = {
    "de": "Dazu kann ich gerade keine berechneten Werte liefern. Stell die Frage bitte noch einmal etwas konkreter, "
          "zum Beispiel mit Gebiet oder Gebäudeart.",
    "en": "I can't provide calculated values for this right now. Please ask again a bit more specifically, for "
          "example with an area or a building type.",
}


def _invented_numbers(reply: str, history: list[dict] | None) -> bool:
    earlier = " ".join(str(h.get("content") or "") for h in (history or []))
    norm = lambda s: re.sub(r"[.,\s]", "", s)  # noqa: E731
    seen = norm(earlier)
    return any(norm(m.group(1)) not in seen for m in _FIGURE.finditer(reply))


def _run_chat_ollama(db: Session, message: str, bbox: str, polygon: dict | None, history: list[dict] | None = None,
                     lang: str = "de", chooser: str = "rule", model: str | None = None) -> dict:
    import httpx
    from openai import OpenAI

    http_client = None
    if OLLAMA_CLIENT_CERT and OLLAMA_CLIENT_KEY:
        # httpx defaults to a 5s timeout when a custom client is supplied (the openai SDK's own
        # generous default only applies to its own internal client) — qwen3:30b routinely takes
        # well over that, especially a cold model load (~45s alone) plus tool-calling round trips.
        http_client = httpx.Client(cert=(OLLAMA_CLIENT_CERT, OLLAMA_CLIENT_KEY), timeout=170.0)

    try:
        # max_retries=0: the SDK's default retry-on-timeout re-issues the whole request and waits
        # out the full timeout again each time, so a single slow call can silently balloon to 2-3x
        # the configured timeout — worse than just failing once and letting the caller retry.
        # 170s (nginx's proxy_read_timeout is 200s): a cold model load alone measured at ~45-48s via
        # a bare API call, and the full system prompt used here evidently pushes it noticeably higher.
        client = OpenAI(
            base_url=f"{OLLAMA_BASE_URL}/v1",
            api_key="ollama",
            http_client=http_client,
            timeout=170.0,
            max_retries=0,
        )

        messages = [
            {"role": "system", "content": _system_prompt(lang) + _geometry_context_note(polygon)},
            *_history_messages(history),
            {"role": "user", "content": message},
        ]
        geojson_result = None
        layer_result = None
        frame_result = None
        called_tool = nudged = False

        for _ in range(MAX_TOOL_ROUNDS + 1):  # + 1: room for the one nudge
            response = client.chat.completions.create(
                model=model or OLLAMA_MODEL,
                messages=messages,
                tools=to_openai_tools(ALL_TOOLS),
                temperature=0,
            )
            msg = response.choices[0].message
            tool_calls = msg.tool_calls or _text_tool_calls(msg.content)

            if not tool_calls:
                reply = (msg.content or "").strip()
                numbers = not called_tool and _invented_numbers(reply, history)
                # only for a first question: later ones may refer to the map of an earlier answer
                if numbers or (not called_tool and not history and _claims_map(reply)):
                    if not nudged:
                        # Paket B (K55, K65, E06 ...): figures without any tool call were made up. Ask once more.
                        nudged = True
                        messages += [{"role": "assistant", "content": reply},
                                     {"role": "user", "content": _NUDGE if numbers else _NUDGE_MAP}]
                        continue
                    reply = _NO_DATA_REPLY[lang if lang in _NO_DATA_REPLY else "de"]
                return {"reply": reply, "geojson": geojson_result, "layer": layer_result,
                        **_presentation(frame_result, lang, chooser, message, model)}
            called_tool = True

            messages.append(
                {
                    "role": "assistant",
                    "content": None if not msg.tool_calls else msg.content,
                    "tool_calls": [{"id": tc.id, "type": "function",
                                    "function": {"name": tc.function.name, "arguments": tc.function.arguments}}
                                   for tc in tool_calls],
                }
            )

            for tool_call in tool_calls:
                result = _safe_execute(tool_call.function.name, tool_call.function.arguments, db, bbox, polygon)
                if result.get("geojson"):
                    geojson_result = localize_geojson(result["geojson"], lang)
                    layer_result = result.get("layer")
                frame_result = result.get("frame") or (result if "kind" in result else frame_result)
                result_for_llm = _for_llm(result, lang)
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tool_call.id,
                        # default=str: tool results carry Postgres NUMERIC columns (e.g. average
                        # heating/cooling demand) as Decimal, which json.dumps otherwise rejects.
                        "content": json.dumps(result_for_llm, default=str),
                    }
                )

        return {
            "reply": "Entschuldigung, das hat zu viele Schritte gebraucht. Kannst du die Frage konkreter stellen?",
            "geojson": geojson_result,
            "layer": layer_result,
            **_presentation(frame_result, lang, chooser, message, model),
        }
    finally:
        # The OpenAI SDK never closes a caller-supplied http_client, so without this every
        # chat request leaked its mTLS connection to Alex's server — enough of those piling up
        # over the process's lifetime silently exhausted his IP filter's connection limit and
        # made *new* requests hang on connect (not read), long after the leaking request itself
        # had finished.
        if http_client is not None:
            http_client.close()


def allowed_models() -> list[str]:
    """Models the chat may be asked to use (benchmark, B4). The API is public, so not just any model name on the
    shared language-model server: CHAT_MODELS in .env (comma-separated), else only the default model."""
    listed = [m.strip() for m in os.getenv("CHAT_MODELS", "").split(",") if m.strip()]
    return listed or [OLLAMA_MODEL]


def fr_kind(res: dict) -> bool:
    return (res.get("frame") or {}).get("kind") in ("features", "aggregate")


def run_chat(db: Session, message: str, bbox: str, polygon: dict | None = None, history: list[dict] | None = None,
             lang: str = "de", chooser: str = "rule", model: str | None = None) -> dict:
    """model: one of allowed_models() (Ollama only; None = OLLAMA_MODEL). The answer carries meta (provider,
    model, chooser, seconds) so benchmark runs can be logged from the response alone."""
    provider = os.getenv("CHAT_PROVIDER", "ollama").lower()
    t0 = time.time()
    _FRAME_CALL.set(None)
    if chooser == "direct":
        # third cadastre of the user study: the language model alone with SQL on the database (direct.py), no tools,
        # no presentation rule and none of the text clean-ups below
        from .direct import run_direct
        used = model or OLLAMA_MODEL
        try:
            res = run_direct(db, message, history, used)
        except Exception as e:  # noqa: BLE001 - connection errors and timeouts of the language model server
            if type(e).__module__.split(".")[0] not in ("httpx", "httpcore"):
                raise
            log.warning("language model request failed: %r", e)
            res = {"reply": "Das Sprachmodell hat nicht rechtzeitig geantwortet. Bitte schick die Frage noch einmal.",
                   "geojson": None, "layer": None, "frame": None, "view": None}
        res.update({"suggestion": None, "call": None, "controls": []})
        res["meta"] = {"provider": "ollama", "model": used, "chooser": chooser, "seconds": round(time.time() - t0, 2)}
        return res
    if provider == "anthropic":
        res = _run_chat_anthropic(db, message, bbox, polygon, history, lang, chooser)
        used = "anthropic"
    else:
        used = model or OLLAMA_MODEL
        try:
            res = _run_chat_ollama(db, message, bbox, polygon, history, lang, chooser, used)
        except Exception as e:  # noqa: BLE001 - connection errors and timeouts of the language model server
            if type(e).__module__.split(".")[0] not in ("openai", "httpx", "httpcore"):
                raise
            log.warning("language model request failed: %r", e)
            res = {"reply": ("The language model did not answer in time. Please send the question again."
                             if (lang or "de").lower().startswith("en") else
                             "Das Sprachmodell hat nicht rechtzeitig geantwortet. Bitte schick die Frage noch einmal."),
                   "geojson": None, "layer": None, **_presentation(None, lang, chooser)}
    if chooser == "map_table":
        # fixed condition of the user study: the answer is read from table and map only, not from the model's text
        from .fixed_map import fixed_map_layer
        if not res.get("geojson"):
            extra = fixed_map_layer(db, res.get("frame"))
            if extra:
                res["layer"], res["geojson"] = extra
        res["reply"] = ("The answer is shown in the table and on the map." if (lang or "de").lower().startswith("en")
                        else "Die Antwort steht in der Tabelle und auf der Karte.")
    res["reply"], title = _split_title(res.get("reply") or "")
    res["reply"], res["suggestion"] = _split_suggestion(res["reply"])
    res["reply"] = _clean_text(res["reply"], lang).strip() or _empty_reply(res.get("frame"), lang)
    if not res.get("geojson"):
        res["reply"] = _no_false_map_claim(res["reply"], lang)
    if res.get("suggestion"):
        res["suggestion"] = _clean_text(res["suggestion"], lang)
    if chooser == "map_table":
        res["suggestion"] = None
    else:
        # found or coloured buildings and chillers: the map colours them (find_*: by cooling demand / capacity), the
        # text names the other colourings instead of a selection field
        en_ = (lang or "de").lower().startswith("en")
        if res.get("layer") in ("buildings", "building_values_cool", "building_values_warm") and fr_kind(res):
            res["reply"] = res["reply"].rstrip() + (
                "\n\nI can also colour the buildings by other attributes, e.g. usage, construction period or heating "
                "demand. What should I colour them by?" if en_ else
                "\n\nIch kann die Gebäude auch nach weiteren Merkmalen einfärben, z. B. nach Nutzung, Baualter oder "
                "Heizwärmebedarf. Wonach soll ich sie einfärben?")
        elif res.get("layer") == "chillers" and fr_kind(res):
            res["reply"] = res["reply"].rstrip() + (
                "\n\nI can also colour the chillers by kind, number of fans or footprint." if en_ else
                "\n\nIch kann die Kälteanlagen auch nach Art, Lüfterzahl oder Grundfläche einfärben.")
    view, fr = res.get("view"), res.get("frame") or {}
    if title and isinstance(view, dict) and view.get("type") != "text":
        total = fr.get("total")
        res["view"] = {**view, "title": f"{title} ({total})" if fr.get("kind") == "features" and total else title}
    res["meta"] = {"provider": provider, "model": used, "chooser": chooser, "seconds": round(time.time() - t0, 2)}
    # answer controls (shown only with ?regler=1, never in the study's fixed condition)
    call = _FRAME_CALL.get() if res.get("frame") and chooser != "map_table" else None
    res["call"] = {**call, "bbox": bbox, "polygon": polygon} if call else None
    res["controls"] = controls_for(call["tool"], call["args"], lang) if call else []
    return res
