"""Energieverbräuche der bezirklichen Gebäude aller Berliner Bezirke (Veröffentlichungspflicht nach EWG Bln)
in die Datenbank laden und den Gebäuden in emc.building zuordnen.

Ablauf je Bezirk
  1. Bezirksseite: aus der Senatsübersicht "Energieverbrauchsübersicht öffentlicher Liegenschaften" (SenMVKU,
     enthält je Bezirk den Link und die Jahressummen) oder aus der Ausweichliste BEZIRKE unten.
  2. Dokumente: alle PDF/CSV/XLSX/XLS-Links im Inhaltsbereich der Seite, deren Dateiname nach Verbrauchsdaten
     aussieht (Energieberichte, Sanierungsfahrpläne u. ä. werden übergangen), plus Ergänzungen aus EXTRA_DOCS.
  3. Lesen: Tabellen aus PDF (pdfplumber), CSV und Excel werden gleich behandelt: Kopfzeile(n) suchen, Spalten
     über ihre Beschriftung erkennen (Adresse, Name, PLZ, Wärmeart, Wärme/Fernwärme/Gas/Öl/Strom/Gesamt, Jahr,
     kWh/MWh, witterungsbereinigt). Mehrjahrestabellen werden in Jahre aufgeteilt.
  4. Je Jahr gewinnt ein Dokument: maschinenlesbar vor PDF, dann das neuere Dokument.
  5. Adressen -> emc.building über emc.address (Bezirk, Hausnummernbereiche).
  6. Prüfung gegen die Jahressummen der Senatsübersicht (Tabelle district_energy_total_senate).

Tabellen (core_bldg; ein Lauf ersetzt nur die Zeilen der geladenen Bezirke):
  district_energy_source           je Dokument: Format, Jahre, Status, Zeilen (das Protokoll für "geht / geht nicht")
  district_energy_site_year        Einrichtung/Zählerstelle x Jahr, kWh/a
  district_energy_address_building Adresse -> emc.building.uuid mit Zuordnungsmethode
  district_energy_meter_year       Zähler x Jahr mit Kosten/CO2 (bisher nur Pankow, EWS-Datenblätter)
  district_energy_building_master  Gebäude-Stammdaten (bisher nur Pankow)
  district_energy_total_senate     Jahressummen je Bezirk laut Senatsübersicht (Wärme witterungsbereinigt, Strom)

Aufruf:
  python load_bezirke_energie.py --bezirk pankow,charlottenburg-wilmersdorf        # lokale DB
  python load_bezirke_energie.py --bezirk charlottenburg-wilmersdorf --vps         # VPS (SSH-Tunnel enpageo-vps)
  python load_bezirke_energie.py --alle --nur-dateien                              # nur lesen und berichten
  Weitere Optionen: --dsn, --match-dsn, --cache DIR, --neu-laden (Downloads erneuern), --neu-anlegen (Tabellen neu)
Benötigt psycopg (v3), openpyxl, pdfplumber; für .xls xlrd.
"""
from __future__ import annotations

import argparse
import csv
import difflib
import datetime as dt
import html
import io
import re
import socket
import subprocess
import sys
import time
import unicodedata
import urllib.parse
import urllib.request
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

import openpyxl
import pdfplumber
import psycopg
from psycopg import sql

UA = {"User-Agent": "Mozilla/5.0 (enpageo-coolingmap loader)"}
BERLIN = "https://www.berlin.de"
SENAT_URL = (BERLIN + "/sen/uvk/_assets/klimaschutz/klimaschutz-in-der-umsetzung/vorbildrolle-oeffentliche-hand/"
             "verbrauchsuebersicht_oeffentliche_gebaeude_berlin-2021-2023.pdf")
VPS_LOCAL_PORT = 15439

# Ausweichliste (Stand Senatsübersicht 04/2026); Name wie emc.address.district_name
BEZIRKE = {
    "Charlottenburg-Wilmersdorf": "/ba-charlottenburg-wilmersdorf/verwaltung/service-und-organisationseinheiten/facility-management/hochbau/artikel.1353394.php",
    "Friedrichshain-Kreuzberg": "/ba-friedrichshain-kreuzberg/ueber-den-bezirk/zahlen-und-fakten/energieverbrauch-bezirklicher-gebaeude/",
    "Lichtenberg": "/ba-lichtenberg/ueber-den-bezirk/zahlen-und-fakten/artikel.766338.php",
    "Marzahn-Hellersdorf": "/ba-marzahn-hellersdorf/ueber-den-bezirk/zahlen-und-fakten/energieverbrauchsdaten/",
    "Mitte": "/ba-mitte/ueber-den-bezirk/zahlen-und-fakten/energieverbrauch-bezirklicher-gebaeude/",
    "Neukölln": "/ba-neukoelln/politik-und-verwaltung/service-und-organisationseinheiten/energiemanagement/energieverbrauch-bezirklicher-gebaeude-769043.php",
    "Pankow": "/ba-pankow/politik-und-verwaltung/service-und-organisationseinheiten/facility-management/artikel.1124581.php",
    "Reinickendorf": "/ba-reinickendorf/politik-und-verwaltung/bezirksamt/bildung-sport-kultur-und-fm/sachgebiet-energiemanagement-1548042.php",
    "Spandau": "/ba-spandau/ueber-den-bezirk/zahlen-und-fakten/statistische-daten/artikel.768857.php",
    "Steglitz-Zehlendorf": "/ba-steglitz-zehlendorf/ueber-den-bezirk/bezirksamt/energieverbrauch-bezirklicher-gebaeude/artikel.764177.php",
    "Tempelhof-Schöneberg": "/ba-tempelhof-schoeneberg/ueber-den-bezirk/zahlen-und-fakten/artikel.784741.php",
    "Treptow-Köpenick": "/ba-treptow-koepenick/politik-und-verwaltung/service-und-organisationseinheiten/facility-management/energieverbrauchsuebersicht-bezirklicher-gebaeude-769059.php",
}
PANKOW_DOCS = "/ba-pankow/politik-und-verwaltung/service-und-organisationseinheiten/facility-management/dokumente/"
CW_FM = "/ba-charlottenburg-wilmersdorf/verwaltung/service-und-organisationseinheiten/facility-management/"
# Dokumente, die auf der Bezirksseite fehlen oder falsch verlinkt sind
EXTRA_DOCS = {
    "Pankow": [  # 2019/2020 verlinkt die Seite ins Intranet b-intern.de; XLSX nur über daten.berlin.de verlinkt
        PANKOW_DOCS + "20210915_veroeffentlichung_2019.pdf",
        PANKOW_DOCS + "20210915_veroeffentlichung_2020_final.pdf",
        *[PANKOW_DOCS + f"ba_pa_jahresbericht_gesamtenergieverbrauch_{y}.xlsx" for y in range(2021, 2025)],
    ],
    "Charlottenburg-Wilmersdorf": [CW_FM + "immobilien/bacw-energieverbrauchsuebersicht-2017.pdf"],
    "Friedrichshain-Kreuzberg": [  # Seite verlinkt nur daten.berlin.de (Bot-Schutz); Dateien liegen auf berlin.de
        f"/ba-friedrichshain-kreuzberg/service/daten/zahlen-und-fakten/{n}" for n in (
            "190121_verbrauchsveroeffentlichung_bafk_berichtsjahr-2017.xlsx",
            "191016_verbrauchsveroeffentlichung_bafk_berichtsjahr-2018.xlsx",
            "201112_verbrauchsveroffentlichung_bafk_berichtsjahr-2019.xlsx")],
    "Reinickendorf": [  # Werte je Liegenschaft nur in der Excel-Anlage zum Energiebericht (PDFs = Bezirkssummen)
        "/ba-reinickendorf/politik-und-verwaltung/bezirksamt/bildung-sport-kultur-und-fm/"
        "bezirksamt_reinickendorf_anlage_energiebericht_2018-2024.xlsx"],
}
# Adressen der Quelle, die nicht auflösbar sind -> richtige Adresse (von Steffi bestätigt, 07.12.2026).
# Für diese Einträge darf das nächste Gebäude bis 60 m entfernt liegen, auch in einem anderen Baublock.
ADDRESS_OVERRIDES = {
    ("Mitte", "VolksparkRehberge"): "Afrikanische Straße 45",       # Stadion Rehberge
    ("Pankow", "Rennbahnstr. 48"): "Rennbahnstraße 45",             # Stadion Rennbahnstraße, 13086 Weißensee
    ("Pankow", "Rennbahnstr. 45"): "Rennbahnstraße 45",
}
# Feste Gebäude (ALKIS-uuid) für Adressen, die über keine Regel eindeutig sind (von Steffi bestätigt, 07.12.2026)
BUILDING_OVERRIDES = {
    ("Tempelhof-Schöneberg", "Tempelhofer Weg 62"): ["DEBE08YYF0001Wlu"],  # Campus Schöneberger Linse, liegt in Neukölln
}
# Excel-Blätter je Bezirk (Regex auf den Blattnamen); sonst alle Blätter
SHEETS = {"Pankow": r"^Verbrauchs", "Reinickendorf": r"^Aufteilung_Liegenschaften$"}

DOC_INCLUDE = re.compile(r"verbrauch|verbrb|waerme.?strom|wpme|energiedaten|veroeffentlichung", re.I)
DOC_EXCLUDE = re.compile(r"energiebericht|sanierungsfahrplan|sfp|snf|startbilanz|gedeva|anlage", re.I)
DOC_EXT = re.compile(r"\.(pdf|csv|xlsx|xls)$", re.I)
FORMAT_RANK = {"xlsx": 0, "xls": 0, "csv": 0, "pdf": 1}


# ---------------------------------------------------------------- Hilfen

def http_get(url: str, timeout: int = 120) -> bytes:
    for attempt in range(3):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout) as r:
                return r.read()
        except Exception:  # noqa: BLE001 - Netzwerk: kurz wiederholen
            if attempt == 2:
                raise
            time.sleep(3 * (attempt + 1))
    raise RuntimeError("unreachable")


def slug(s: str) -> str:
    s = s.lower().replace("ö", "oe").replace("ä", "ae").replace("ü", "ue").replace("ß", "ss")
    return re.sub(r"[^a-z0-9]+", "-", s).strip("-")


def fold(s: str) -> str:
    """Kleinschreibung, Umlaute -> ae/oe/ue, Bindestrich-Varianten vereinheitlicht."""
    s = unicodedata.normalize("NFKC", s).lower()
    s = s.replace("‐", "-").replace("‑", "-").replace("­", "")
    s = re.sub(r"(?<=[a-zäöüß])-\s*\n\s*(?=[a-zäöüß])", "", s)  # Silbentrennung am Zeilenende
    s = re.sub(r"\s+", " ", s)
    return s.replace("ä", "ae").replace("ö", "oe").replace("ü", "ue").replace("ß", "ss")


def num(v) -> float | None:
    """Zahl aus Zelle: 1234.5 | '1.234.567' | '1 .931.770' | '1.234,5' | '-' (= 0) | '' (= None)."""
    if v is None:
        return None
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().replace(" ", "").replace(" ", "")
    s = re.sub(r"(?i)(mwh|kwh)(/a)?$", "", s)
    if s in ("", "k.a.", "k.A.", "n.v.", "x"):
        return None
    if s in ("-", "–", "--", "0,00", "0"):
        return 0.0
    if not re.fullmatch(r"-?[\d.,]+", s):
        return None
    if "," in s:  # deutsches Format: Punkt = Tausender, Komma = Dezimal
        s = s.replace(".", "").replace(",", ".")
    elif s.count(".") > 1 or re.fullmatch(r"-?\d{1,3}\.\d{3}", s):
        s = s.replace(".", "")
    try:
        return float(s)
    except ValueError:
        return None


def clean(v) -> str | None:
    if v is None:
        return None
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    s = re.sub(r"\s*\n\s*", " ", str(v)).strip()
    return s or None


# ---------------------------------------------------------------- Quellen finden

def senate_overview(cache: Path) -> tuple[dict[str, str], list[dict]]:
    """Bezirk -> Seiten-URL und Jahressummen aus der Senatsübersicht."""
    p = cache / "_senat" / Path(urllib.parse.urlparse(SENAT_URL).path).name
    p.parent.mkdir(parents=True, exist_ok=True)
    if not p.exists():
        p.write_bytes(http_get(SENAT_URL))
    pages, totals = {}, []
    with pdfplumber.open(p) as pdf:
        rows = [r for page in pdf.pages for t in page.extract_tables() for r in t]
    years = next(([int(c) for c in r if c and re.fullmatch(r"20\d\d", c.strip())] for r in rows
                  if sum(1 for c in r if c and re.fullmatch(r"20\d\d", c.strip())) >= 2), [])
    n = len(years) // 2
    for r in rows:
        name = clean(r[0]) or ""
        if not name.startswith("Bezirk "):
            continue
        bez = name[len("Bezirk "):]
        url = (clean(r[-1]) or "").replace(" ", "")
        if url.startswith("http"):
            pages[bez] = url
        for i, y in enumerate(years[:n]):
            heat, el = r[1 + i], r[1 + n + i]
            totals.append({"district": bez, "year": y, "heat_mwh_weather_corrected": num(heat),
                           "electricity_mwh": num(el), "source_url": SENAT_URL})
    return pages, totals


def page_documents(page_url: str) -> list[tuple[str, str]]:
    """(URL, Linktext) aller Dokument-Links im Inhaltsbereich einer berlin.de-Seite."""
    t = http_get(page_url, 60).decode("utf-8", "replace")
    m = re.search(r'id="layout-grid__area--maincontent".*?(?=id="layout-grid__area--(?:contentfooter|footer)"|$)',
                  t, re.S)
    body = m.group(0) if m else t
    out = []
    for href, text in re.findall(r'<a [^>]*href="([^"]+)"[^>]*>(.*?)</a>', body, re.S):
        href = html.unescape(href)
        url = urllib.parse.urljoin(page_url, href)
        path = urllib.parse.urlparse(url).path
        if DOC_EXT.search(path):
            out.append((url.split("?")[0], re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", text))).strip()))
    return out


@dataclass
class Doc:
    district: str
    url: str
    fmt: str
    path: Path | None = None
    years: set = field(default_factory=set)
    rows: list = field(default_factory=list)
    status: str = ""
    used_years: set = field(default_factory=set)
    weather_corrected: bool | None = None
    has_heat_column: bool = False


def discover(district: str, page_url: str, cache: Path, refresh: bool) -> list[Doc]:
    links = []
    try:
        links = page_documents(page_url)
    except Exception as e:  # noqa: BLE001
        print(f"  Seite nicht lesbar: {e}")
    extras = [BERLIN + p for p in EXTRA_DOCS.get(district, [])]
    docs, seen = [], set()
    for url in [u for u, _ in links] + extras:
        name = urllib.parse.unquote(Path(urllib.parse.urlparse(url).path).name)
        if url in seen or (url not in extras and (not DOC_INCLUDE.search(name) or DOC_EXCLUDE.search(name))):
            continue
        seen.add(url)
        d = Doc(district, url, name.rsplit(".", 1)[-1].lower())
        if "b-intern.de" in url:
            d.status = "intranet-link, nicht erreichbar"
            docs.append(d)
            continue
        d.path = cache / slug(district) / name
        d.path.parent.mkdir(parents=True, exist_ok=True)
        if refresh or not d.path.exists() or d.path.stat().st_size == 0:
            try:
                data = http_get(url)
                if data[:15].lower().startswith((b"<!doctype", b"<html")):
                    raise ValueError("HTML statt Datei (Bot-Schutz oder Weiterleitung)")
                d.path.write_bytes(data)
            except Exception as e:  # noqa: BLE001
                d.status, d.path = f"download fehlgeschlagen: {e}", None
        docs.append(d)
    return docs


# ---------------------------------------------------------------- Tabellen lesen

def _data_cells(tables: list) -> int:
    return sum(1 for t in tables for r in t for v in r if is_data_cell(v))


def read_pdf_tables(path: Path) -> list[list[list]]:
    """Je Seite die beste von drei Lesarten (nach Zahl der Messwerte):
    1. Tabellen mit Linien (pdfplumber-Standard),
    2. Spaltengrenzen aus der breitesten Linien-Tabelle (auch der Vorseite), Zeilen nach Text
       (für PDFs, deren Zellen als Einzelstücke erkannt werden, z. B. Mitte),
    3. reine Textausrichtung (Tabellen ganz ohne Linien)."""
    tables, vlines, header_from_page = [], None, False
    with pdfplumber.open(path) as pdf:
        for page in pdf.pages:
            options = []
            lattice = page.find_tables()
            options.append([t.extract() for t in lattice])
            wide = max(lattice, key=lambda t: len(t.columns), default=None)
            header_rows = []
            if wide is not None and len(wide.columns) >= 5:
                xs = sorted({round(c[0], 1) for c in wide.cells} | {round(c[2], 1) for c in wide.cells})
                rows = wide.extract()
                hdr = find_header(rows)
                if hdr:  # Spaltengrenzen der Seite mit Kopfzeile gelten für die Folgeseiten
                    header_rows, vlines, header_from_page = rows[:hdr[0] + 1], xs, True
                elif vlines is None:
                    vlines = xs
            fragmented = any(max((len(r) for r in t), default=0) <= 2 and _data_cells([t]) for t in options[0])
            no_wide = wide is None or len(wide.columns) < 5
            if vlines and (fragmented or (no_wide and header_from_page)):
                alt = page.extract_tables({"vertical_strategy": "explicit", "explicit_vertical_lines": vlines,
                                           "horizontal_strategy": "text"})
                if header_rows:  # Kopf aus der Linien-Tabelle (korrekt), Daten aus der Spaltenlesart
                    merged = []
                    for t in alt:
                        first = next((k for k, r in enumerate(t) if sum(is_data_cell(v) for v in r) >= 2), len(t))
                        merged.append(header_rows + t[first:] if not merged else t[first:])
                    alt = merged
                options.append(alt)
            if len(options) == 1 and (not options[0] or max((len(r) for t in options[0] for r in t), default=0) <= 2):
                options.append(page.extract_tables({"vertical_strategy": "text", "horizontal_strategy": "text"}))
            best = max(options, key=_data_cells)
            tables += best
    return tables


def read_tables(path: Path, fmt: str, sheet_re: str | None) -> list[list[list]]:
    if fmt == "pdf":
        return read_pdf_tables(path)
    if fmt == "xlsx":
        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
        return [[list(r) for r in ws.iter_rows(values_only=True)] for ws in wb.worksheets
                if not sheet_re or re.search(sheet_re, ws.title)]
    if fmt == "xls":
        import xlrd
        wb = xlrd.open_workbook(str(path))
        return [[ws.row_values(i) for i in range(ws.nrows)] for ws in wb.sheets()
                if not sheet_re or re.search(sheet_re, ws.name)]
    if fmt == "csv":
        raw = path.read_bytes()
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:  # Windows (cp1252) oder DOS (cp850): die mit mehr deutschen Umlauten gewinnt
            cands = [raw.decode(e, errors="replace") for e in ("cp1252", "cp850")]
            text = max(cands, key=lambda t: sum(t.count(ch) for ch in "äöüÄÖÜß") - 5 * t.count("�"))
        sample = text[:20000]
        delim = max([";", ",", "\t"], key=lambda d: sample.count(d))
        return [list(csv.reader(io.StringIO(text), delimiter=delim))]
    raise ValueError(f"Format {fmt} nicht unterstützt")


CARRIER_WORDS = [  # Reihenfolge wichtig
    ("district_heat_kwh", r"fernw"), ("gas_kwh", r"(?<!fluessig)gas"), ("oil_kwh", r"heizoel|\boel\b|^oel"),
    ("electricity_for_heat_kwh", r"strom.*(waerme|heiz|wp\b)|waermepumpe"),
    ("electricity_kwh", r"strom"), ("heat_kwh", r"waerme|heiz|heat"), ("total_kwh_reported", r"gesamt|summe"),
]


def column_role(label: str) -> tuple[str | None, int | None, float, bool]:
    """Beschriftung -> (Rolle, Jahr, Faktor auf kWh, witterungsbereinigt)."""
    f = fold(label)
    year = None
    ys = re.findall(r"(?<!\d)(20\d\d)(?!\d)", f)
    if len(ys) == 1:
        year = int(ys[0])
    factor = 1000.0 if "mwh" in f else 1.0
    wb = "witterungsbereinigt" in f
    if not f.strip():
        return None, None, 1.0, False
    if re.search(r"\bngf\b|\bnrf\b|\bbgf\b|grundflaeche|bezugsflaeche|nutzflaeche", f) and not re.search(r"kwh", f):
        return "floor_area_m2", None, 1.0, False
    if re.search(r"kosten|euro|€|co2|berichtsjahr|faktor|veraenderung|anteil|flaeche|kwh/m|pro m|je m|%|zaehler"
                 r"|solar|photovolt|\bpv\b|ertrag|eigenverbrauch|eigenstrom|einspeis|mittelwert|durchschnitt|spezifisch", f):
        return None, None, 1.0, False
    if re.search(r"lfd|^nr\.?$|^nummer$", f.strip()):
        return None, None, 1.0, False
    if re.search(r"bemerk|kommentar|hinweis|anmerk", f):
        return "comment", None, 1.0, False
    if re.search(r"postleitzahl|\bplz\b", f):
        return "plz", None, 1.0, False
    if re.search(r"strasse|adresse|anschrift|haus-?nr|standort", f) and not re.search(r"kwh|mwh", f):
        return "address", None, 1.0, False
    if re.search(r"art der w|medium|versorgungsart|energietraeger|waermeversorgung|waerme-? ?versorg|heizungsart|erzeuger", f) \
            and not re.search(r"kwh|mwh|verbrauch", f):
        return "heat_medium", None, 1.0, False
    if re.search(r"liegenschaft|einrichtung|name|objekt|bezeichnung|gebaeude", f) and not re.search(r"kwh|mwh", f):
        return "name", None, 1.0, False
    for role, pat in CARRIER_WORDS:
        if re.search(pat, f):
            return role, year, factor, wb
    return None, year, factor, wb


@dataclass
class ColMap:
    roles: dict  # Spaltenindex -> (Rolle, Jahr, Faktor, witterungsbereinigt)
    width: int


def is_data_cell(v) -> bool:
    """Zahl, die kein Jahr ist (Jahreszahlen dürfen in Kopfzeilen stehen)."""
    if v is None or isinstance(v, bool):
        return False
    if isinstance(v, (int, float)):
        return not (2000 <= v <= 2100 and float(v).is_integer())
    s = str(v).strip()
    return bool(re.fullmatch(r"-?[\d .,]*\d", s)) and not re.fullmatch(r"20\d\d", s)


def header_labels(rows: list[list], width: int) -> list[str]:
    """Beschriftung je Spalte aus mehreren Kopfzeilen; verbundene Zellen (None) erben von links, außer in der
    untersten Zeile."""
    labels = []
    for c in range(width):
        parts = []
        for r in rows:
            v = r[c] if c < len(r) else None
            if not clean(v) and c > 0 and r is not rows[-1]:  # verbundene Zelle (PDF: None, CSV/Excel: leer)
                k = c - 1
                while k >= 0 and not clean(r[k] if k < len(r) else None):
                    k -= 1
                v = r[k] if k >= 0 else None
            if v is not None and str(v).strip():
                parts.append(str(v))
        labels.append(" ".join(parts))
    return labels


def roles_of(labels: list[str]) -> dict:
    roles = {c: column_role(lab) for c, lab in enumerate(labels)}
    return {c: r for c, r in roles.items() if r[0]}


CONSUMPTION = {"heat_kwh", "district_heat_kwh", "gas_kwh", "oil_kwh", "electricity_kwh"}
TEXT_ROLES = ("address", "name", "plz", "heat_medium", "comment", "floor_area_m2")


def find_header(table: list[list], start: int = 0) -> tuple[int, ColMap] | None:
    """Kopfzeile suchen (bis zu 3 Zeilen zusammengefasst) und um folgende Jahres-/Einheitenzeilen ohne Messwerte
    erweitern. Liefert den Index der letzten Kopfzeile."""
    for i in range(start, min(len(table), start + 40)):
        for span in (1, 2, 3):
            lo = i - span + 1
            if lo < start:
                continue
            rows = table[lo:i + 1]
            if any(is_data_cell(v) for r in rows for v in r):
                continue  # Kopfzeilen enthalten keine Messwerte
            width = max(len(r) for r in table[lo:min(len(table), i + 4)])
            roles = roles_of(header_labels(rows, width))
            kinds = {r[0] for r in roles.values()}
            if not (("address" in kinds or "name" in kinds) and kinds & CONSUMPTION):
                continue
            end = i
            text_cols = [c for c, r in roles.items() if r[0] in ("address", "name")]
            while end + 1 < len(table) and end + 1 - lo < 4:
                nxt = table[end + 1]
                if any(is_data_cell(v) for v in nxt) or any(clean(nxt[c]) for c in text_cols if c < len(nxt)):
                    break
                if not any(clean(v) for v in nxt):
                    break
                end += 1
            while lo - 1 >= start and i - (lo - 1) < 3:  # Gruppenzeile direkt darüber (z. B. "Art der" / "NRF")
                above = table[lo - 1]
                if not any(clean(v) for v in above) or any(is_data_cell(v) for v in above):
                    break
                trial = roles_of(header_labels(table[lo - 1:end + 1], width))
                tk = {r[0] for r in trial.values()}
                if not (("address" in tk or "name" in tk) and tk & CONSUMPTION):
                    break
                lo -= 1
            roles = roles_of(header_labels(table[lo:end + 1], width))
            return end, ColMap(roles, width)
    return None


SUM_ROW = re.compile(r"^(anzahl|summe|gesamt|total|insgesamt)", re.I)
# Gruppen-Zwischensummen ohne Adresse (Spandau 2010–2021); echte Unterobjekte wie "Feierhalle", "SG + SH" bleiben
GROUP_ROW = re.compile(r"^(schulen|horte|kitas?|kindertages\w*|sportanlagen|sporthallen|freizeiteinrichtung\w*|"
                       r"jugend\w*einrichtung\w*|kultur\w*|bibliotheken|verwaltungsgebaeude|verwaltung|"
                       r"wohnheime\w*|friedhoefe|gruenanlagen|sonstige[s]?)\b")
NOTE_ROW = re.compile(r"veraenderung zu(m)? (vj|vorjahr)|differenz zu(m)? vorjahr|^\d \w+:")
UNIT_ROW = re.compile(r"^\[?\s*(k|m)wh(/a)?\s*\]?$|^20\d\d$", re.I)


def parse_document(doc: Doc, sheet_re: str | None) -> None:
    tables = read_tables(doc.path, doc.fmt, sheet_re)
    name_years = [int(y) for y in re.findall(r"(?<!\d)(20\d\d)(?!\d)", doc.path.stem)]
    doc_year = name_years[0] if len(set(name_years)) == 1 else None
    records, cmap = [], None
    for table in tables:
        table = [list(r) for r in table if r is not None]
        if not table:
            continue
        hdr = find_header(table)
        if hdr:
            has_years = any(r[1] for r in hdr[1].roles.values())
            if cmap and not has_years and hdr[1].width == cmap.width and any(r[1] for r in cmap.roles.values()):
                start = hdr[0] + 1  # wiederholte Kopfzeile ohne Jahreszeile: Spalten der Vorseite gelten weiter
            else:
                start, cmap = hdr[0] + 1, hdr[1]
        elif cmap and max(len(r) for r in table) == cmap.width:
            start = 0  # Folgeseite ohne Kopfzeile, gleiche Spalten
        else:
            continue
        roles = cmap.roles
        raw_heat = any(r[0] == "heat_kwh" and not r[3] for r in roles.values())  # gemessene Wärme vorhanden?
        if any(r[3] for r in roles.values() if r[0] == "heat_kwh") and not raw_heat:
            doc.weather_corrected = True
        doc.has_heat_column = raw_heat
        last_addr = last_plz = None
        for row in table[start:]:
            get = lambda kind: [row[c] for c, r in roles.items() if r[0] == kind and c < len(row)]  # noqa: E731
            addr = clean(next(iter(get("address")), None))
            name = clean(" ".join(filter(None, (clean(v) for v in get("name")))) or None)
            texts = [clean(v) for v in row if clean(v)]
            if texts and all(UNIT_ROW.match(t) for t in texts):
                continue  # Einheiten-/Jahreszeile unter dem Kopf
            if find_header([row]) is not None:
                continue  # wiederholte Kopfzeile
            if SUM_ROW.match(addr or "") or SUM_ROW.match(name or ""):
                continue
            if NOTE_ROW.search(fold(" ".join(texts))):
                continue  # Fußnote/Veränderung zum Vorjahr unter der Tabelle (z. B. Mitte)
            values = defaultdict(dict)
            for c, (role, year, factor, wb) in roles.items():
                if role in TEXT_ROLES or c >= len(row):
                    continue
                v = num(row[c])
                if v is None:
                    continue
                y = year or doc_year
                if y is None:
                    continue
                targets = [role]
                if role == "heat_kwh" and wb:  # witterungsbereinigt: eigene Spalte, heat_kwh nur ohne gemessene Wärme
                    targets = ["heat_weather_corrected_kwh"]  # nie in heat_kwh: das ist nur gemessene Wärme
                for t in targets:
                    values[y][t] = values[y].get(t, 0.0) + v * factor
            if not addr and not name:
                if records and not values:  # Fortsetzungszeile (umbrochener Text)
                    for kind in ("name", "comment"):
                        extra = clean(" ".join(filter(None, (clean(v) for v in get(kind)))))
                        if extra:
                            for rec in records[-1]:
                                rec[kind] = " ".join(filter(None, [rec.get(kind), extra]))
                continue
            plz_here = clean(next(iter(get("plz")), None))
            if values and not addr and not plz_here and name and GROUP_ROW.match(fold(name)) \
                    and "address" in {r[0] for r in roles.values()}:
                continue  # Zwischensumme mit Gruppennamen in der Namensspalte ("Schulen", Spandau 2010–2021)
            if addr:
                last_addr, last_plz = addr, plz_here
            elif values and last_addr:  # Unterobjekt ohne eigene Adresse: Adresse der Zeile darüber
                addr, plz_here = last_addr, plz_here or last_plz
            if values and not name and addr and not re.search(r"\d", addr) \
                    and "name" in {r[0] for r in roles.values()}:
                continue  # Zwischensumme einer Gruppe ("Schulen", "Sporthallen")
            media = [m for m in (clean(x) for x in get("heat_medium")) if m and m not in ("-", "–")]
            base = {"address": addr, "name": name, "plz": plz_here,
                    "floor_area_m2": next((num(v) for v in get("floor_area_m2") if num(v)), None),
                    "heat_medium": ", ".join(dict.fromkeys(media)) or None,
                    "comment": clean(" ".join(filter(None, (clean(v) for v in get("comment")))) or None)}
            if base["heat_medium"] in ("-", "–"):
                base["heat_medium"] = None
            if base["plz"]:
                base["plz"] = re.sub(r"\.0$", "", base["plz"])
            if not values:  # keine Zahl, aber Hinweis (z. B. "über anderes Objekt versorgt"): als leere Zeile behalten
                text_in_values = any(clean(row[c]) for c, r in roles.items() if c < len(row) and r[0] not in TEXT_ROLES)
                years_here = {r[1] for r in roles.values() if r[1]} or ({doc_year} if doc_year else set())
                if not (base["comment"] or text_in_values) or len(years_here) != 1:
                    continue
                values[next(iter(years_here))] = {}
            group = []
            for y, vals in values.items():
                group.append(finish(dict(base, year=y, **vals), doc))
            records.append(group)
    doc.rows = [r for g in records for r in g]
    doc.years = {r["year"] for r in doc.rows}
    if not doc.status:
        doc.status = "ok" if doc.rows else "keine Verbrauchstabelle erkannt"


def finish(r: dict, doc: Doc) -> dict:
    carriers = [r.get(k) for k in ("district_heat_kwh", "gas_kwh", "oil_kwh")]
    if not doc.has_heat_column and any(v is not None for v in carriers):  # nur ohne eigene Wärmespalte
        r["heat_kwh"] = sum(v or 0.0 for v in carriers)
    heat, heat_wb, el = r.get("heat_kwh"), r.get("heat_weather_corrected_kwh"), r.get("electricity_kwh") or 0.0
    # Summen nie gemischt: gemessen = gemessene Wärme + Strom, bereinigt = bereinigte Wärme + Strom
    r["total_kwh"] = None if heat is None and heat_wb is not None else (heat or 0.0) + el
    r["total_weather_corrected_kwh"] = heat_wb + el if heat_wb is not None else None
    rep = r.get("total_kwh_reported")
    ref = r["total_kwh"] if r["total_kwh"] is not None else r["total_weather_corrected_kwh"]
    r["total_reported_deviates"] = rep is not None and ref is not None and abs(rep - ref) > 1.0
    r["heat_weather_corrected"] = heat_wb is not None
    r["source_url"], r["source_format"], r["district"] = doc.url, doc.fmt, doc.district
    return r


def choose_years(docs: list[Doc]) -> list[dict]:
    """Je Jahr ein Dokument: maschinenlesbar vor PDF, dann neueres Dokument (höchstes Jahr), dann weniger Jahre."""
    best: dict[int, Doc] = {}
    for d in docs:
        for y in d.years:
            key = (FORMAT_RANK.get(d.fmt, 9), -max(d.years), len(d.years))
            if y not in best or key < (FORMAT_RANK.get(best[y].fmt, 9), -max(best[y].years), len(best[y].years)):
                best[y] = d
    rows = []
    for y, d in sorted(best.items()):
        d.used_years.add(y)
        rows += [r for r in d.rows if r["year"] == y]
    return rows


# ---------------------------------------------------------------- Pankow: EWS-Datenblätter (Zähler, Stammdaten)

CARRIERS = {"FW": "fernwaerme", "Gas": "gas", "Strom": "strom"}


def report_years(wb) -> list[int]:
    """Berichtsjahr_1..3 -> echte Jahre, aus dem Blatt Zusammenfassung."""
    years = []
    for row in wb.worksheets[0].iter_rows(values_only=True):
        v = str(row[0]).strip() if row and row[0] is not None else ""
        if re.fullmatch(r"20\d\d", v) and int(v) not in years:
            years.append(int(v))
    return sorted(years)


def parse_ews_xlsx(path: Path, district: str, url: str) -> tuple[list[dict], list[dict], str | None]:
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    years = report_years(wb)
    meters, stand = [], None
    for ws in wb.worksheets:
        m = re.match(r"Datenblatt_Sensor_(FW|Gas|Strom)_(ohne|mit)_MV", ws.title)
        if not m:
            continue
        carrier, co_supplied = CARRIERS[m.group(1)], m.group(2) == "mit"
        it = ws.iter_rows(values_only=True)
        header = None
        for row in it:
            if row and row[0] == "Stand:":
                stand = stand or next((str(c) for c in row[1:] if c), None)
            if row and row[0] == "AKS":
                header = [clean(h) or "" for h in row]
                break
        if header is None:
            continue
        idx = defaultdict(list)
        for i, h in enumerate(header):
            idx[h.split(" ")[0] if h.startswith(("Verbrauch", "Kosten", "CO2-Wert")) else h].append(i)
        get = lambda row, name: row[idx[name][0]] if idx.get(name) and idx[name][0] < len(row) else None  # noqa: E731
        next(it), next(it)  # Einheiten- und Berichtsjahr-Zeile
        for row in it:
            if not row or (row[0] is None and row[1] is None):
                continue
            base = {"district": district, "aks": clean(row[0]), "building_key": clean(get(row, "Kurzzeichen")),
                    "meter_name": clean(get(row, "Name")), "building_name": clean(get(row, "Gebäude")),
                    "co_supplied_buildings": clean(next((row[i] for i in range(len(header))
                                                         if header[i].startswith("Mitversorgte")), None)),
                    "address": clean(get(row, "Strasse, Haus-Nr.")), "plz": clean(get(row, "PLZ")),
                    "usage": clean(get(row, "Nutzung")), "deregistered_since": clean(get(row, "Abgemeldet seit")),
                    "meter_no": clean(get(row, "Zählernummer")), "carrier": carrier, "co_supplied": co_supplied,
                    "source_url": url}
            for j, year in enumerate(years):
                rec = dict(base, year=year)
                for col, key in (("Verbrauch", "consumption_kwh"), ("Kosten", "cost_eur_net"),
                                 ("CO2-Wert", "co2_g_per_kwh")):
                    pos = idx.get(col, [])
                    rec[key] = num(row[pos[j]]) if j < len(pos) and pos[j] < len(row) else None
                meters.append(rec)
    master = []
    ws = next((w for w in wb.worksheets if w.title.startswith("Datenblatt_Geb")), None)
    header = None
    for row in (ws.iter_rows(values_only=True) if ws else []):
        if header is None:
            if row and row[0] == "Kurzzeichen":
                header = [clean(h) or "" for h in row]
            continue
        if not row or row[0] is None or row[1] is None or str(row[0]).startswith("["):
            continue
        h = {name: i for i, name in reversed(list(enumerate(header)))}  # erste Spalte gleichen Namens
        g = lambda name: row[h[name]] if name in h and h[name] < len(row) else None  # noqa: E731
        master.append({"district": district, "building_key": clean(row[0]), "property": clean(g("Liegenschaft")),
                       "building_name": clean(g("Gebäude-Name")), "usage": clean(g("Gebäude Nutzung")),
                       "bwzk": clean(g("BWZK")), "address": clean(g("Strasse, Haus-Nr.")), "plz": clean(g("PLZ")),
                       "net_floor_area_m2": num(g("Nettogrundfläche")),
                       "heat_supply": clean(g("Art der Wärmeversorgung")),
                       "inventory_no": clean(g("Inventarnummer Land")), "remark": clean(g("Bemerkung")),
                       "source_url": url})
    return meters, master, stand


# ---------------------------------------------------------------- Adresszuordnung

def norm_street(s: str) -> str:
    s = fold(s)
    s = re.sub(r"str\.?(?=\s|$)", "strasse", s)
    s = re.sub(r"(?<=\w)str\.", "strasse", s)
    return re.sub(r"[^a-z0-9]", "", s)


# Hausnummer = erste Zahl, die nicht Teil des Straßennamens ist ("Straße des 17. Juni 31": 17. ist Ordinalzahl)
ADDR_RE = re.compile(r"^(?P<street>.*?[A-Za-zÄÖÜäöüß.\)\d])\s+(?P<nums>\d+(?!\d)(?!\.\s*[A-Za-zÄÖÜäöü]).*)$")
NUMBERED_STREET = re.compile(r"^(stra(?:ss|ß)e|str\.)\s*(\d+)\s+nr\.?\s*(?=\d)", re.I)  # "Straße 3 Nr. 21"


def parse_address(addr: str | None) -> list[tuple[str, int, str | None]]:
    """'Achillesstr. 77-79' -> [(achillesstrasse, 77, None), (…, 78, None), (…, 79, None)].
    Mehrere Teile mit '/' oder ','; Teile ohne Straße erben die vorige Straße."""
    if not addr:
        return []
    addr = re.sub(r"\(.*?\)", "", addr)
    addr = NUMBERED_STREET.sub(lambda m: f"Straße{m.group(2)} ", addr.strip())  # -> "Straße3 21"
    addr = re.sub(r"(?<=[a-zß.])(?=\d)(?<!Straße)", " ", addr)  # 'Heckerdamm210' -> 'Heckerdamm 210'
    out, street = [], None
    for part in re.split(r"\s*[/,;]\s*|\s+u\.\s+|\s+und\s+", addr):
        part = part.strip()
        if not part:
            continue
        m = ADDR_RE.match(part)
        if m:
            street, nums = norm_street(m.group("street")), m.group("nums")
        elif street and re.match(r"^\d", part):
            nums = part
        else:
            continue
        m2 = re.match(r"^(\d+)\s*([a-zA-Z])?(?:\s*-\s*(\d+)\s*([a-zA-Z])?)?", nums)
        if not m2:
            continue
        a, sa, b = int(m2.group(1)), m2.group(2), m2.group(3)
        if a >= 8000:  # Pseudo-Hausnummern für Brunnen, Beleuchtung usw.
            continue
        if b and int(b) >= a and int(b) - a <= 20:
            out += [(street, n, None) for n in range(a, int(b) + 1)]
        else:
            out.append((street, a, sa.lower() if sa else None))
    return out


def match_addresses(con, district: str, addresses: dict[str, str | None],
                    names: dict[str, set] | None = None) -> list[dict]:
    """addresses: Originaladresse -> PLZ (oder None). Liefert Zuordnungszeilen."""
    cur = con.cursor()
    cur.execute("""SELECT a.street_name, a.house_no, lower(coalesce(a.house_no_suffix,'')), a.pca_id,
                          coalesce(b1.uuid, b2.uuid) AS uuid, a.address_id
                   FROM emc.address a
                   LEFT JOIN emc.building b1 ON b1.uuid = a.hko_id
                   LEFT JOIN emc.building b2 ON b2.uuid = a.bldg_uuid AND b1.uuid IS NULL
                   WHERE a.district_name = %s AND a.house_no IS NOT NULL AND a.street_name IS NOT NULL""",
                (district,))
    idx: dict[tuple, list] = defaultdict(list)
    for street, hno, suf, plz, uuid, aid in cur.fetchall():
        idx[(norm_street(street), int(hno), suf or "")].append((str(plz) if plz else None, uuid, aid))
    streets = {k[0] for k in idx}
    fuzzy_cache: dict[str, str | None] = {}

    def fuzzy(street: str) -> str | None:  # Schreibfehler der Quelle, z. B. 'Berkaeer Platz'
        if street not in fuzzy_cache:
            close = difflib.get_close_matches(street, streets, n=2, cutoff=0.9)
            fuzzy_cache[street] = close[0] if len(close) == 1 else None
        return fuzzy_cache[street]

    out = []
    for addr, plz in addresses.items():
        if (district, addr) in BUILDING_OVERRIDES:
            out += [{"address": addr, "building_uuid": u, "address_id": None, "method": "manuell"}
                    for u in BUILDING_OVERRIDES[(district, addr)]]
            continue
        manual = ADDRESS_OVERRIDES.get((district, addr))
        parts = parse_address(manual or addr)
        found = []
        for street, hno, suf in parts:
            method = "manuell" if manual else "adresse"
            if street not in streets and fuzzy(street):
                street, method = fuzzy(street), "adresse_unscharf"
            hits = idx.get((street, hno, suf or ""))
            if not hits and suf and suf not in ("y", "z"):  # y/z = Zählerstandort, kein Gebäude
                hits, method = idx.get((street, hno, "")), method + "_ohne_zusatz"
            if not hits:
                continue
            if plz:
                same = [h for h in hits if h[0] == plz]
                hits = same or hits
            if len({h[0] for h in hits}) > 1:  # gleiche Straße in mehreren Ortsteilen, PLZ unbekannt
                method += "_mehrdeutig"
            found += [(h, method) for h in hits]
        if not found:
            out.append({"address": addr, "building_uuid": None, "address_id": None,
                        "method": "keine_adresse" if not parts else "nicht_gefunden"})
            continue
        seen = set()
        for (_hplz, uuid, aid), method in found:
            if (uuid, aid) in seen:
                continue
            seen.add((uuid, aid))
            out.append({"address": addr, "building_uuid": uuid, "address_id": aid, "method": method})
    # Adresspunkte ohne Gebäude-ID: nächstes Gebäude (<= 15 m, oder <= 60 m im selben Baublock)
    missing = [r for r in out if r["building_uuid"] is None and r["address_id"]]
    if missing:
        manual_ids = [r["address_id"] for r in missing if r["method"].startswith("manuell")]
        cur.execute("""SELECT a.address_id, b.uuid FROM emc.address a
                       CROSS JOIN LATERAL (SELECT uuid FROM emc.building b
                                           WHERE ST_DWithin(b.geom, a.geom, 60)
                                             AND (b.mostly_in_block = a.blk_id OR ST_DWithin(b.geom, a.geom, 15)
                                                  OR a.address_id = ANY(%s))
                                           ORDER BY ST_Distance(b.geom, a.geom) LIMIT 1) b
                       WHERE a.address_id = ANY(%s)""", (manual_ids, [r["address_id"] for r in missing]))
        geo = dict(cur.fetchall())
        for r in missing:
            if r["address_id"] in geo:
                r["building_uuid"], r["method"] = geo[r["address_id"]], r["method"] + "_raeumlich"
    # je Adresse: Zeilen ohne Gebäude nur behalten, wenn gar kein Gebäude gefunden wurde; Doppelte entfernen
    has_bldg = {r["address"] for r in out if r["building_uuid"]}
    result, seen = [], set()
    for r in out:
        if r["address"] in has_bldg and not r["building_uuid"]:
            continue
        key = (r["address"], r["building_uuid"])
        if r["building_uuid"] and key in seen:
            continue
        seen.add(key)
        if r["address"] not in has_bldg and r["method"].startswith(("adresse", "manuell")):
            r["method"] = "adresse_ohne_gebaeude"
        result.append(dict(r, district=district))
    # Rest: Lagebezeichnung des Gebäudes, dann Name der Einrichtung (z. B. "Rathaus Schöneberg", "John-F.-Kennedy-Platz")
    open_addrs = [r["address"] for r in result if not r["building_uuid"]]
    if open_addrs:
        extra = match_by_lage_or_name(cur, district, open_addrs, names or {})
        for r in result:
            if not r["building_uuid"] and r["address"] in extra:
                r["_replace"] = True
        result = [r for r in result if not r.get("_replace")]
        for addr, hits in extra.items():
            result += [{"address": addr, "building_uuid": u, "address_id": None, "method": m, "district": district}
                       for u, m in hits]
    return result


GENERIC_NAMES = re.compile(r"^(sporthalle|turnhalle|kita|kindertagesstaette|schule|grundschule|verwaltungsgebaeude|"
                           r"buerogebaeude|wohnhaus|garage|lager|werkstatt|umformer|trafo|halle)$")


def norm_name(s: str) -> str:
    """Einrichtungsname vergleichbar machen: Kürzel wie 'G25', 'Y16', '083-05', 'S06-G40' und Klammern weg."""
    f = fold(s)
    f = re.sub(r"\(.*?\)", " ", f)
    f = re.sub(r"^(\s*[a-z]{0,2}\d{1,3}[a-z]?(-[a-z]?\d{1,3})?\s+)+", "", f)
    f = re.sub(r"[^a-z0-9 ]+", " ", f)
    return re.sub(r"\s+", " ", f).strip()


_BERLIN_LAGE: dict | None = None


def berlin_lage_index(cur) -> dict:
    """(Straße, Nr., Zusatz) -> Gebäude aus emc.building.namlag für ganz Berlin (einmal je Lauf)."""
    global _BERLIN_LAGE
    if _BERLIN_LAGE is None:
        _BERLIN_LAGE = defaultdict(set)
        cur.execute("SELECT uuid, namlag FROM emc.building WHERE namlag IS NOT NULL")
        for uuid, namlag in cur.fetchall():
            for street, hno, suf in parse_address(namlag):
                _BERLIN_LAGE[(street, hno, suf or "")].add(uuid)
    return _BERLIN_LAGE


def match_by_lage_or_name(cur, district: str, addresses: list[str],
                          names: dict[str, set]) -> dict[str, list[tuple[str, str]]]:
    """Fallback für Adressen ohne Treffer in emc.address. Nur Gebäude des Bezirks (ALKIS-Kennung DEBEnn…).
    1. Lagebezeichnung emc.building.namlag (Gebäude, deren Adresse in emc.address fehlt) -> method 'lage'
    2. Gebäudename emc.building.nam gegen den Namen der Einrichtung, eindeutig, bevorzugt an derselben Straße
       -> method 'name' (alle Gebäude mit diesem Namen, z. B. mehrere Häuser einer Schule)"""
    no = DISTRICT_NO.get(district)
    if not no:
        return {}
    cur.execute("SELECT uuid, namlag, nam FROM emc.building WHERE uuid LIKE %s AND (namlag IS NOT NULL OR nam IS NOT NULL)",
                (f"DEBE{no:02d}%",))
    lage_idx, named = defaultdict(set), []
    for uuid, namlag, nam in cur.fetchall():
        for street, hno, suf in parse_address(namlag):
            lage_idx[(street, hno, suf or "")].add(uuid)
        if nam:
            nn = norm_name(nam)
            if len(nn) >= 8 and not GENERIC_NAMES.match(nn):
                named.append((uuid, nn, norm_street(namlag or "")))
    name_count = defaultdict(int)
    for _u, nn, _l in named:
        name_count[nn] += 1
    named = [x for x in named if name_count[x[1]] <= 3]  # Gattungsnamen ("Jugendfreizeitstätte") raus
    cur.execute("SELECT street_name, address_id FROM emc.address WHERE district_name = %s AND street_name IS NOT NULL",
                (district,))
    street_addr = defaultdict(list)
    for s, aid in cur.fetchall():
        street_addr[norm_street(s)].append(aid)
    branch = re.compile(r"\bfil\b|filiale|neubau|baustrom|container|provisorium")

    def near_street(uuid: str, street: str) -> bool:
        aids = [a for k, v in street_addr.items() if k.startswith(street) for a in v] if len(street) >= 5 else []
        if not aids:
            return False
        cur.execute("""SELECT EXISTS (SELECT 1 FROM emc.address a JOIN emc.building b ON b.uuid = %s
                                      WHERE a.address_id = ANY(%s) AND ST_DWithin(a.geom, b.geom, 300))""",
                    (uuid, aids))
        return cur.fetchone()[0]

    out = {}
    for addr in addresses:
        parts = parse_address(addr)
        pseudo = re.search(r"\d\s*[yz]\b|\b[89]\d{3}\b", addr, re.I) is not None  # Zählerstandorte
        hits = set()
        for street, hno, suf in parts:
            if suf in ("y", "z"):
                continue
            hits |= lage_idx.get((street, hno, suf or ""), set())
        if hits:
            out[addr] = [(u, "lage") for u in sorted(hits)]
            continue
        if pseudo:
            continue
        # Grenzstraße: Gebäude mit dieser Lage im Nachbarbezirk (z. B. Tempelhofer Weg 62 liegt in Neukölln)
        no_building = any(re.search(r"beleuchtung|brunnen|fontaene|wochenmarkt|markt|zaehler|ladesaeule|e-lade",
                                    fold(n)) for n in names.get(addr, ()))
        if parts and not no_building and all(p[0] in street_addr for p in parts):
            other = set()
            for street_, hno, suf in parts:
                other |= berlin_lage_index(cur).get((street_, hno, suf or ""), set())
            # gleicher Straßenname gibt es in mehreren Bezirken: nur nahe an dieser Straße im eigenen Bezirk
            if other and len({u[:6] for u in other}) == 1 and all(near_street(u, parts[0][0]) for u in other):
                out[addr] = [(u, "lage_nachbarbezirk") for u in sorted(other)]
                continue
        street = parts[0][0] if parts else norm_street(re.split(r"\s+\d", addr, maxsplit=1)[0])
        best, best_score = {}, 0.0
        for fac in names.get(addr, ()):
            fn = norm_name(fac)
            if len(fn) < 8:
                continue
            for uuid, nn, lage in named:
                exact = nn == fn or (len(nn) >= 12 and nn in fn) or (len(fn) >= 12 and fn in nn)
                score = 1.0 if exact else difflib.SequenceMatcher(None, fn, nn).ratio()
                same_street = len(street) >= 5 and lage.startswith(street)
                if not exact and (score < 0.88 or not same_street):
                    continue  # unscharfe Namen nur an derselben Straße
                if branch.search(fn) and not branch.search(nn):
                    continue  # Filiale/Neubau/Container ist nicht das Hauptgebäude
                score += 0.5 if same_street else 0.0
                if score > best_score + 1e-9:
                    best, best_score = {nn: {uuid}}, score
                elif abs(score - best_score) < 1e-9:
                    best.setdefault(nn, set()).add(uuid)
        if len(best) != 1:
            continue
        uuids = sorted(next(iter(best.values())))
        if best_score > 1.2:  # gleiche Straße (+0,5), Name exakt oder sehr ähnlich
            out[addr] = [(u, "name") for u in uuids]
        elif all(near_street(u, street) for u in uuids):
            out[addr] = [(u, "name_naehe") for u in uuids]  # andere Straße, aber <= 300 m entfernt
    return out


# ---------------------------------------------------------------- Schreiben

DDL = """
CREATE SCHEMA IF NOT EXISTS core_bldg;
CREATE TABLE IF NOT EXISTS core_bldg.district_energy_source (
    district text NOT NULL, url text NOT NULL, format text, doc_years int[], used_years int[], rows int,
    weather_corrected boolean, status text, loaded_at timestamptz DEFAULT now());
CREATE TABLE IF NOT EXISTS core_bldg.district_energy_site_year (
    id serial PRIMARY KEY, district text NOT NULL, year int NOT NULL, row_no int NOT NULL, name text, address text,
    plz text, floor_area_m2 double precision, heat_medium text, heat_kwh double precision, district_heat_kwh double precision, gas_kwh double precision,
    oil_kwh double precision, electricity_kwh double precision, electricity_for_heat_kwh double precision,
    heat_weather_corrected_kwh double precision, total_weather_corrected_kwh double precision,
    total_kwh double precision,
    total_kwh_reported double precision, total_reported_deviates boolean, heat_weather_corrected boolean,
    comment text, source_format text, source_url text);
ALTER TABLE core_bldg.district_energy_site_year ADD COLUMN IF NOT EXISTS electricity_for_heat_kwh double precision;
ALTER TABLE core_bldg.district_energy_site_year ADD COLUMN IF NOT EXISTS floor_area_m2 double precision;
ALTER TABLE core_bldg.district_energy_site_year ADD COLUMN IF NOT EXISTS heat_weather_corrected_kwh double precision;
ALTER TABLE core_bldg.district_energy_site_year ADD COLUMN IF NOT EXISTS total_weather_corrected_kwh double precision;
CREATE INDEX IF NOT EXISTS district_energy_site_year_dy ON core_bldg.district_energy_site_year (district, year);
CREATE INDEX IF NOT EXISTS district_energy_site_year_addr ON core_bldg.district_energy_site_year (district, address);
CREATE TABLE IF NOT EXISTS core_bldg.district_energy_address_building (
    district text NOT NULL, address text NOT NULL, building_uuid varchar, address_id bigint, method text);
CREATE INDEX IF NOT EXISTS district_energy_address_building_addr
    ON core_bldg.district_energy_address_building (district, address);
CREATE INDEX IF NOT EXISTS district_energy_address_building_uuid
    ON core_bldg.district_energy_address_building (building_uuid);
CREATE TABLE IF NOT EXISTS core_bldg.district_energy_meter_year (
    id serial PRIMARY KEY, district text NOT NULL, aks text, building_key text, meter_name text, building_name text,
    co_supplied_buildings text, address text, plz text, usage text, deregistered_since text, meter_no text,
    carrier text, co_supplied boolean, year int, consumption_kwh double precision, cost_eur_net double precision,
    co2_g_per_kwh double precision, source_url text);
CREATE TABLE IF NOT EXISTS core_bldg.district_energy_building_master (
    district text NOT NULL, building_key text NOT NULL, property text, building_name text, usage text, bwzk text,
    address text, plz text, net_floor_area_m2 double precision, heat_supply text, inventory_no text, remark text,
    source_url text, PRIMARY KEY (district, building_key));
CREATE TABLE IF NOT EXISTS core_bldg.district_energy_total_senate (
    district text NOT NULL, year int NOT NULL, heat_mwh_weather_corrected double precision,
    electricity_mwh double precision, source_url text, PRIMARY KEY (district, year));
"""
TABLES = ["district_energy_source", "district_energy_site_year", "district_energy_address_building",
          "district_energy_meter_year", "district_energy_building_master", "district_energy_total_senate"]
COMMENTS = {
    "district_energy_source": "Je Bezirk und Dokument: Format, enthaltene/verwendete Jahre, Zeilen, Status des "
                              "Einlesens (load_bezirke_energie.py). Status != ok heißt: Dokument von Hand ansehen.",
    "district_energy_site_year": "Energieverbrauch bezirklicher Gebäude (EWG Bln) je Bezirk, Einrichtung/Zählerstelle "
                                 "und Jahr, kWh/a, aus den Veröffentlichungen der Bezirksämter (PDF/CSV/Excel). "
                                 "heat_kwh = gemessene (nicht bereinigte) Wärme, falls nicht angegeben Fernwärme+Gas+Öl; "
                                 "heat_weather_corrected_kwh = witterungsbereinigte Wärme, nur wo die Quelle sie so ausweist "
                                 "(nie in heat_kwh). total_kwh = heat_kwh + Strom, total_weather_corrected_kwh = "
                                 "heat_weather_corrected_kwh + Strom (beide selbst gerechnet, nie gemischt; Strom für "
                                 "Wärmepumpen steht getrennt in electricity_for_heat_kwh). total_kwh_reported = "
                                 "veröffentlichte Gesamtspalte. floor_area_m2 = Fläche laut Quelle (meist NGF). Mehrere Zeilen "
                                 "je Adresse = mehrere Zähler. Gebäude: district_energy_address_building.",
    "district_energy_address_building": "Adressen der Bezirks-Energietabellen -> emc.building über emc.address "
                                        "(gleicher Bezirk, Hausnummernbereiche aufgelöst). method: adresse | "
                                        "adresse_ohne_zusatz | adresse_unscharf (Straßenname mit Schreibfehler) | "
                                        "*_raeumlich (nächstes Gebäude <= 15 m bzw. <= 60 m im "
                                        "selben Baublock) | *_mehrdeutig | adresse_ohne_gebaeude | nicht_gefunden | "
                                        "keine_adresse. Eine Adresse kann mehrere Gebäude haben (Liegenschaft).",
    "district_energy_meter_year": "Zähler x Jahr mit Verbrauch kWh/a, Nettokosten EUR, CO2-Faktor g/kWh "
                                  "(bisher nur Pankow: EWS-Datenblätter in den XLSX, 2021-2023).",
    "district_energy_building_master": "Gebäude-Stammdaten aus EWS-Datenblättern (bisher nur Pankow; "
                                       "Nettogrundfläche dort fast immer 0 = nicht angegeben).",
    "district_energy_total_senate": "Jahressummen je Bezirk aus der Energieverbrauchsübersicht öffentlicher "
                                    "Liegenschaften (SenMVKU): Wärme witterungsbereinigt, Strom aus dem Netz (MWh). "
                                    "Zur Kontrolle der gebäudeweisen Daten.",
}


def copy_rows(cur, table: str, cols: list[str], rows: list[dict]) -> None:
    with cur.copy(f"COPY core_bldg.{table} ({','.join(cols)}) FROM STDIN") as cp:
        for r in rows:
            cp.write_row([r.get(c) for c in cols])


def write(con, district: str, docs: list[Doc], sites: list[dict], links: list[dict], meters: list[dict],
          master: list[dict]) -> None:
    cur = con.cursor()
    for t in TABLES[:-1]:
        cur.execute(f"DELETE FROM core_bldg.{t} WHERE district = %s", (district,))
    copy_rows(cur, "district_energy_source",
              ["district", "url", "format", "doc_years", "used_years", "rows", "weather_corrected", "status"],
              [{"district": d.district, "url": d.url, "format": d.fmt, "doc_years": sorted(d.years),
                "used_years": sorted(d.used_years), "rows": len(d.rows), "weather_corrected": d.weather_corrected,
                "status": d.status} for d in docs])
    counter = defaultdict(int)
    for s in sites:
        counter[s["year"]] += 1
        s["row_no"] = counter[s["year"]]
    copy_rows(cur, "district_energy_site_year",
              ["district", "year", "row_no", "name", "address", "plz", "floor_area_m2", "heat_medium", "heat_kwh", "district_heat_kwh",
               "gas_kwh", "oil_kwh", "electricity_kwh", "electricity_for_heat_kwh",
               "heat_weather_corrected_kwh", "total_kwh", "total_weather_corrected_kwh", "total_kwh_reported", "total_reported_deviates",
               "heat_weather_corrected", "comment", "source_format", "source_url"], sites)
    copy_rows(cur, "district_energy_address_building",
              ["district", "address", "building_uuid", "address_id", "method"], links)
    copy_rows(cur, "district_energy_meter_year",
              ["district", "aks", "building_key", "meter_name", "building_name", "co_supplied_buildings", "address",
               "plz", "usage", "deregistered_since", "meter_no", "carrier", "co_supplied", "year", "consumption_kwh",
               "cost_eur_net", "co2_g_per_kwh", "source_url"], meters)
    uniq = list({m["building_key"]: m for m in master}.values())
    copy_rows(cur, "district_energy_building_master",
              ["district", "building_key", "property", "building_name", "usage", "bwzk", "address", "plz",
               "net_floor_area_m2", "heat_supply", "inventory_no", "remark", "source_url"], uniq)


# ---------------------------------------------------------------- Ensembles (wie emc.consumption_ensemble)

# Amtliche Bezirksnummern; ens_id = Nummer * 100000 + laufende Nummer (keine Überschneidung mit emc.ens_id)
DISTRICT_NO = {"Mitte": 1, "Friedrichshain-Kreuzberg": 2, "Pankow": 3, "Charlottenburg-Wilmersdorf": 4, "Spandau": 5,
               "Steglitz-Zehlendorf": 6, "Tempelhof-Schöneberg": 7, "Neukölln": 8, "Treptow-Köpenick": 9,
               "Marzahn-Hellersdorf": 10, "Lichtenberg": 11, "Reinickendorf": 12}

ENS_DDL = """
CREATE TABLE IF NOT EXISTS core_bldg.district_energy_relation_bldg_ens (
    ens_id bigint NOT NULL, bldg_uuid varchar NOT NULL, district text NOT NULL, addresses text,
    match_methods text, source text, created_on date NOT NULL, PRIMARY KEY (ens_id, bldg_uuid));
CREATE INDEX IF NOT EXISTS district_energy_relation_bldg_ens_uuid
    ON core_bldg.district_energy_relation_bldg_ens (bldg_uuid);
CREATE TABLE IF NOT EXISTS core_bldg.district_energy_consumption_ensemble (
    id serial PRIMARY KEY, ens_id bigint NOT NULL, year int NOT NULL, energy_type varchar NOT NULL,
    weather_normalised boolean NOT NULL, consumption numeric NOT NULL, district text NOT NULL,
    n_source_rows int, source text, source_url text, created_on date NOT NULL,
    UNIQUE (ens_id, year, energy_type, weather_normalised));
"""
ENS_COMMENTS = {
    "district_energy_consumption_ensemble":
        "Energieverbrauch bezirklicher Gebäude je Ensemble, Jahr und Energieträger in kWh/a (Aufbau wie "
        "emc.consumption_ensemble). Ensemble = alle Adressen und Gebäude, die über die Adresszuordnung "
        "zusammenhängen (district_energy_relation_bldg_ens). energy_type: dh = Fernwärme, gas = Gas, oil = Heizöl, "
        "heat = Wärme mit unbekanntem oder gemischtem Träger, elec = Strom, hp = Strom für Wärmepumpen/Wärme. "
        "weather_normalised = witterungsbereinigt laut Quelle. Gleiche Zeilen einer Quelle (gleiche Werte im selben "
        "Ensemble und Jahr) werden einmal gezählt. Verbrauch an Adressen ohne Gebäude (Beleuchtung, Brunnen) fehlt. "
        "source = Herausgeber, source_url = verwendete Veröffentlichung(en), created_on = Erstellung des Datensatzes "
        "(load_bezirke_energie.py).",
    "district_energy_relation_bldg_ens":
        "Zuordnung emc.building.uuid -> Ensemble (Aufbau wie emc.relation_bldg_ens) für die Bezirks-Energieverbräuche. "
        "ens_id = amtliche Bezirksnummer * 100000 + laufende Nummer. addresses = Adressen der Quelle, "
        "match_methods = Zuordnungsmethoden aus district_energy_address_building. created_on = Erstellung.",
}


def heat_type(medium: str | None) -> str:
    """Wärmeart -> emc-Kürzel, nur wenn eindeutig ein Träger genannt ist."""
    f = fold(medium or "")
    kinds = {k for k, pat in (("dh", r"fernw"), ("gas", r"gas"), ("oil", r"oel|\bol\b"))
             if re.search(pat, f)}
    if re.search(r"waermepumpe|strom|bhkw|pellet|holz|solar", f):
        return "heat"
    return kinds.pop() if len(kinds) == 1 else "heat"


def site_consumption(s: dict) -> list[tuple[str, bool, float]]:
    """Zeile aus district_energy_site_year -> [(energy_type, weather_normalised, kWh)]."""
    out = []
    wb = False  # heat_kwh und Träger sind gemessene Werte; bereinigte Wärme nur aus heat_weather_corrected_kwh
    carriers = [("dh", s["district_heat_kwh"]), ("gas", s["gas_kwh"]), ("oil", s["oil_kwh"])]
    carrier_sum = sum(v or 0 for _, v in carriers)
    if any(v is not None for _, v in carriers):
        out += [(t, wb, v) for t, v in carriers if v]
        rest = (s["heat_kwh"] or 0) - carrier_sum  # z. B. Öl, das nur in "Wärme" steckt
        if rest > 1:
            out.append((heat_type(s["heat_medium"]) if heat_type(s["heat_medium"]) not in ("dh", "gas") else "heat",
                        wb, rest))
    elif s["heat_kwh"]:
        out.append((heat_type(s["heat_medium"]), wb, s["heat_kwh"]))
    if s["heat_weather_corrected_kwh"]:
        out.append((heat_type(s["heat_medium"]), True, s["heat_weather_corrected_kwh"]))
    if s["electricity_kwh"]:
        out.append(("elec", False, s["electricity_kwh"]))
    if s["electricity_for_heat_kwh"]:
        out.append(("hp", False, s["electricity_for_heat_kwh"]))
    return out


def build_ensembles(con) -> None:
    """Ensembles über alle Bezirke der Ziel-DB neu bilden und beide Tabellen ersetzen."""
    today = dt.date.today()
    con.execute(ENS_DDL)
    # nur Adressen, die in der Verbrauchstabelle vorkommen (Stammdaten-/Zähleradressen allein bilden kein Ensemble)
    links = con.execute("""SELECT a.district, a.address, a.building_uuid, a.method
                           FROM core_bldg.district_energy_address_building a
                           WHERE a.building_uuid IS NOT NULL
                             AND EXISTS (SELECT 1 FROM core_bldg.district_energy_site_year s
                                         WHERE s.district = a.district AND s.address = a.address
                                           AND greatest(abs(s.heat_kwh), abs(s.district_heat_kwh), abs(s.gas_kwh),
                                                        abs(s.oil_kwh), abs(s.electricity_kwh),
                                                        abs(s.electricity_for_heat_kwh),
                                                        abs(s.heat_weather_corrected_kwh)) > 0)""").fetchall()
    # Zusammenhangskomponenten: Knoten = ('a', Bezirk, Adresse) und ('b', uuid)
    parent: dict = {}

    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for d, addr, uuid, _m in links:
        ra, rb = find(("a", d, addr)), find(("b", uuid))
        if ra != rb:
            parent[ra] = rb
    groups: dict = defaultdict(lambda: {"addresses": set(), "buildings": set(), "methods": set(), "district": None})
    for d, addr, uuid, m in links:
        g = groups[find(("b", uuid))]
        g["addresses"].add(addr)
        g["buildings"].add(uuid)
        g["methods"].add(m)
        g["district"] = d
    # stabile Reihenfolge je Bezirk: nach erster Adresse
    ens_of_addr, ens_rows, rel_rows = {}, [], []
    counter = defaultdict(int)
    for g in sorted(groups.values(), key=lambda g: (DISTRICT_NO.get(g["district"], 99), sorted(g["addresses"])[0])):
        d = g["district"]
        counter[d] += 1
        ens_id = DISTRICT_NO.get(d, 99) * 100000 + counter[d]
        for addr in g["addresses"]:
            ens_of_addr[(d, addr)] = ens_id
        for uuid in sorted(g["buildings"]):
            rel_rows.append({"ens_id": ens_id, "bldg_uuid": uuid, "district": d,
                             "addresses": " | ".join(sorted(g["addresses"])),
                             "match_methods": ", ".join(sorted(g["methods"])),
                             "source": f"Bezirksamt {d}, Veröffentlichung Energieverbrauch nach EWG Bln; "
                                       "Gebäude über emc.address", "created_on": today})
    # Verbräuche je Ensemble, Jahr, Träger; gleiche Zeilen einer Quelle nur einmal
    sites = con.execute("""SELECT * FROM core_bldg.district_energy_site_year""")
    cols = [c.name for c in sites.description]
    agg: dict = defaultdict(lambda: {"kwh": 0.0, "rows": 0, "urls": set()})
    seen = set()
    n_dup = 0
    for row in sites.fetchall():
        s = dict(zip(cols, row))
        ens_id = ens_of_addr.get((s["district"], s["address"]))
        if ens_id is None:
            continue
        vals = site_consumption(s)
        key = (ens_id, s["year"], s["source_url"], tuple(sorted((t, w, round(v)) for t, w, v in vals)))
        if vals and key in seen:
            n_dup += 1
            continue
        seen.add(key)
        for t, w, v in vals:
            a = agg[(ens_id, s["year"], t, w)]
            a["kwh"] += v
            a["rows"] += 1
            a["urls"].add(s["source_url"])
            a["district"] = s["district"]
    cur = con.cursor()
    cur.execute("TRUNCATE core_bldg.district_energy_relation_bldg_ens, "
                "core_bldg.district_energy_consumption_ensemble RESTART IDENTITY")
    copy_rows(cur, "district_energy_relation_bldg_ens",
              ["ens_id", "bldg_uuid", "district", "addresses", "match_methods", "source", "created_on"], rel_rows)
    copy_rows(cur, "district_energy_consumption_ensemble",
              ["ens_id", "year", "energy_type", "weather_normalised", "consumption", "district", "n_source_rows",
               "source", "source_url", "created_on"],
              [{"ens_id": k[0], "year": k[1], "energy_type": k[2], "weather_normalised": k[3],
                "consumption": round(a["kwh"], 1), "district": a["district"], "n_source_rows": a["rows"],
                "source": f"Bezirksamt {a['district']}, Veröffentlichung Energieverbrauch bezirklicher Gebäude "
                          "nach EWG Bln", "source_url": " | ".join(sorted(a["urls"])), "created_on": today}
               for k, a in sorted(agg.items())])
    for t, c in ENS_COMMENTS.items():
        cur.execute(f"COMMENT ON TABLE core_bldg.{t} IS " + sql.quote(c + f" Stand {today}."))
    con.commit()
    print(f"Ensembles: {len(groups)}, Gebäude {len(rel_rows)}, Verbrauchszeilen {len(agg)}, "
          f"doppelte Quellzeilen übersprungen {n_dup}")


# ---------------------------------------------------------------- Hauptprogramm

def dsn_from_env_file() -> str:
    env = Path(__file__).resolve().parents[2] / ".env"
    for line in env.read_text(encoding="utf-8").splitlines():
        if line.startswith("DATABASE_URL="):
            return line.split("=", 1)[1].strip().replace("postgresql+psycopg://", "postgresql://")
    raise SystemExit("DATABASE_URL nicht in .env gefunden, bitte --dsn angeben")


def open_vps_tunnel() -> subprocess.Popen:
    p = subprocess.Popen(["ssh", "-N", "-o", "ExitOnForwardFailure=yes",
                          "-L", f"{VPS_LOCAL_PORT}:127.0.0.1:5432", "enpageo-vps"])
    for _ in range(40):
        try:
            socket.create_connection(("127.0.0.1", VPS_LOCAL_PORT), timeout=1).close()
            return p
        except OSError:
            if p.poll() is not None:
                raise SystemExit("SSH-Tunnel zum VPS konnte nicht aufgebaut werden")
            time.sleep(0.5)
    p.terminate()
    raise SystemExit("SSH-Tunnel zum VPS: Zeitüberschreitung")


def process_district(district: str, page: str, cache: Path, refresh: bool):
    print(f"== {district}  ({page})")
    docs = discover(district, page, cache, refresh)
    for d in docs:
        if d.path is None:
            continue
        try:
            parse_document(d, SHEETS.get(district))
        except Exception as e:  # noqa: BLE001 - ein kaputtes Dokument soll den Bezirk nicht abbrechen
            d.status = f"fehler beim lesen: {type(e).__name__}: {e}"[:300]
    sites = choose_years([d for d in docs if d.rows])
    meters, master = [], []
    for d in docs:
        if d.fmt == "xlsx" and d.path and d.used_years:
            wb_names = openpyxl.load_workbook(d.path, read_only=True).sheetnames
            if any(n.startswith("Datenblatt_Sensor") for n in wb_names) and not meters:
                meters, master, _ = parse_ews_xlsx(d.path, district, d.url)
    for d in sorted(docs, key=lambda d: d.url):
        name = urllib.parse.unquote(d.url.rsplit("/", 1)[-1])
        print(f"   {d.fmt:4} {name[:70]:70} Jahre {sorted(d.years) or '-'} verwendet {sorted(d.used_years) or '-'}"
              f" Zeilen {len(d.rows):4}  {d.status}")
    by_year = defaultdict(lambda: [0, 0.0, 0.0])
    for s in sites:
        by_year[s["year"]][0] += 1
        by_year[s["year"]][1] += s.get("heat_kwh") or 0.0
        by_year[s["year"]][2] += s.get("electricity_kwh") or 0.0
    for y, (n, h, e) in sorted(by_year.items()):
        print(f"   {y}: {n:4} Zeilen  Wärme {h/1e6:7.2f} GWh  Strom {e/1e6:6.2f} GWh")
    if meters:
        print(f"   EWS-Datenblätter: {len(meters)} Zähler-Jahre, {len(master)} Gebäude")
    return docs, sites, meters, master


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--bezirk", help="Kommagetrennt, z. B. pankow,charlottenburg-wilmersdorf")
    ap.add_argument("--alle", action="store_true", help="alle Bezirke der Senatsübersicht")
    ap.add_argument("--dsn")
    ap.add_argument("--vps", action="store_true", help="VPS-DB über SSH-Tunnel (enpageo-vps) beschreiben")
    ap.add_argument("--match-dsn", help="DB mit emc.address für die Adresszuordnung (Standard: Ziel-DB, "
                                        "falls dort vorhanden, sonst lokale DB aus .env)")
    ap.add_argument("--cache", default=str(Path(__file__).resolve().parent / "_cache_bezirke_energie"))
    ap.add_argument("--neu-laden", action="store_true", help="Downloads erneuern")
    ap.add_argument("--neu-anlegen", action="store_true", help="Tabellen löschen und neu anlegen (alle Bezirke weg)")
    ap.add_argument("--nur-dateien", action="store_true", help="nur herunterladen, lesen und berichten")
    ap.add_argument("--nur-ensembles", action="store_true",
                    help="nichts laden, nur Ensemble-Tabellen aus den vorhandenen Daten neu bilden")
    a = ap.parse_args()
    if a.nur_ensembles:
        tunnel = open_vps_tunnel() if a.vps else None
        dsn = a.dsn or (f"postgresql://postgres@127.0.0.1:{VPS_LOCAL_PORT}/enpageo" if a.vps else dsn_from_env_file())
        try:
            with psycopg.connect(dsn) as con:
                build_ensembles(con)
        finally:
            if tunnel:
                tunnel.terminate()
        return
    if not a.bezirk and not a.alle:
        ap.error("--bezirk oder --alle angeben")

    cache = Path(a.cache)
    try:
        pages, totals = senate_overview(cache)
    except Exception as e:  # noqa: BLE001
        print(f"Senatsübersicht nicht lesbar ({e}), nehme die eingebaute Liste")
        pages, totals = {}, []
    for bez, path in BEZIRKE.items():
        pages.setdefault(bez, BERLIN + path)
    wanted = list(pages) if a.alle else []
    for s in (a.bezirk or "").split(","):
        if s.strip():
            hit = [b for b in pages if slug(b) == slug(s)]
            if not hit:
                raise SystemExit(f"Bezirk {s!r} unbekannt. Bekannt: {', '.join(slug(b) for b in pages)}")
            wanted += hit
    results = {b: process_district(b, pages[b], cache, a.neu_laden) for b in dict.fromkeys(wanted)}

    tot = {(t["district"], t["year"]): t for t in totals}
    print("== Abgleich mit der Senatsübersicht (Wärme dort witterungsbereinigt)")
    for b, (_docs, sites, _m, _ma) in results.items():
        for y in sorted({s["year"] for s in sites}):
            t = tot.get((b, y))
            if not t:
                continue
            ys = [s for s in sites if s["year"] == y]
            use_wb = any(s.get("heat_weather_corrected_kwh") is not None for s in ys)
            h = sum((s.get("heat_weather_corrected_kwh") if use_wb else s.get("heat_kwh")) or 0 for s in ys) / 1000
            e = sum(s.get("electricity_kwh") or 0 for s in sites if s["year"] == y) / 1000
            fmt = lambda x, ref: f"{x:8.0f} / {ref:8.0f} MWh ({(x / ref - 1) * 100:+5.1f} %)" if ref else f"{x:8.0f} / k.A."  # noqa: E731
            print(f"   {b} {y}: Wärme {fmt(h, t['heat_mwh_weather_corrected'])}   Strom {fmt(e, t['electricity_mwh'])}")
    if a.nur_dateien:
        return

    tunnel = open_vps_tunnel() if a.vps else None
    dsn = a.dsn or (f"postgresql://postgres@127.0.0.1:{VPS_LOCAL_PORT}/enpageo" if a.vps else dsn_from_env_file())
    try:
        with psycopg.connect(dsn) as con:
            if a.neu_anlegen:
                for t in TABLES:
                    con.execute(f"DROP TABLE IF EXISTS core_bldg.{t} CASCADE")
            con.execute(DDL)
            for t, c in COMMENTS.items():
                con.execute(f"COMMENT ON TABLE core_bldg.{t} IS " + sql.quote(c + f" Stand {dt.date.today()}."))
            if totals:
                con.execute("DELETE FROM core_bldg.district_energy_total_senate")
                copy_rows(con.cursor(), "district_energy_total_senate",
                          ["district", "year", "heat_mwh_weather_corrected", "electricity_mwh", "source_url"], totals)
            has_addr = con.execute("SELECT to_regclass('emc.address') IS NOT NULL").fetchone()[0]
            match_dsn = a.match_dsn or (None if has_addr else dsn_from_env_file())
            mcon = psycopg.connect(match_dsn) if match_dsn else con
            if match_dsn:
                print("emc.address fehlt in der Ziel-DB, Adresszuordnung über", match_dsn.split("@")[-1])
            try:
                for b, (docs, sites, meters, master) in results.items():
                    addrs: dict[str, str | None] = {}
                    names: dict[str, set] = defaultdict(set)
                    for r in master + meters + sites:
                        if r.get("address"):
                            if not addrs.get(r["address"]):
                                addrs[r["address"]] = r.get("plz") or None
                            for k in ("name", "building_name", "meter_name"):
                                if r.get(k):
                                    names[r["address"]].add(r[k])
                    links = match_addresses(mcon, b, addrs, names)
                    if match_dsn:  # Gebäude-IDs müssen in der Ziel-DB existieren
                        uuids = list({r["building_uuid"] for r in links if r["building_uuid"]})
                        known = {u for (u,) in con.execute("SELECT uuid FROM emc.building WHERE uuid = ANY(%s)",
                                                           (uuids,))}
                        for r in links:
                            if r["building_uuid"] and r["building_uuid"] not in known:
                                r["building_uuid"], r["method"] = None, r["method"] + "_gebaeude_fehlt_im_ziel"
                    ok = {r["address"] for r in links if r["building_uuid"]}
                    write(con, b, docs, sites, links, meters, master)
                    con.commit()
                    print(f"   {b}: {len(sites)} Zeilen geschrieben, Adressen {len(ok)} / {len(addrs)} mit Gebäude")
            finally:
                if match_dsn:
                    mcon.close()
            build_ensembles(con)
            print("geschrieben:", "VPS" if a.vps else dsn.split("@")[-1])
    finally:
        if tunnel:
            tunnel.terminate()


if __name__ == "__main__":
    main()
