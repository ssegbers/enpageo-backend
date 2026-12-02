"""Energieverbräuche der bezirklichen Gebäude Pankow (Bezirksamt Pankow, Facility Management, nach EWG Bln)
in die Datenbank laden und den Gebäuden in emc.building zuordnen.

Quellen (Übersichtsseite: berlin.de/ba-pankow/.../facility-management/artikel.1124581.php):
  - 2021-2024: XLSX vom Open-Data-Portal ("Energieverbrauchsübersicht bezirklicher Gebäude ... Bezirk Pankow").
    Jede Datei enthält das Blatt "Verbrauchsübersicht <Jahr>" (Einrichtung x Jahr) und zusätzlich dieselben
    EWS-Datenblätter (Stand 25.10.2024) mit Zähler-Einzelwerten 2021-2023 inkl. Kosten und CO2-Faktoren
    sowie Gebäude-Stammdaten (Nettogrundfläche, BWZK, Nutzung). Diese werden einmal (aus der neuesten Datei) geladen.
  - 2018-2020: nur als PDF (2019/2020 unter älteren Dateinamen, der Link auf der Übersichtsseite zeigt ins Intranet).
    PDFs haben nur Wärme/Strom/Gesamt und eine Kommentarspalte.

Tabellen (alle in core_bldg, werden bei jedem Lauf neu angelegt):
  pankow_energy_site_year        eine Zeile je Einrichtung/Zählerstelle und Jahr (2018-2024), kWh/a
  pankow_energy_meter_year       Zähler x Jahr (2021-2023): Verbrauch, Kosten, CO2-Faktor je Energieträger
  pankow_energy_building_master  Gebäude-Stammdaten aus dem EWS-Datenblatt (NGF, BWZK, Nutzung, Wärmeversorgung)
  pankow_energy_address_building Adresse (normalisiert) -> emc.building.uuid, mit Zuordnungsmethode

Aufruf:
  python load_pankow_energie.py                 # lokale DB (DATABASE_URL aus backend-cesium/.env)
  python load_pankow_energie.py --vps           # VPS-DB über SSH-Tunnel (ssh-Alias enpageo-vps); die VPS-DB hat
                                                # kein emc.address, die Adresszuordnung läuft dann gegen die lokale DB
  python load_pankow_energie.py --dsn postgresql://...
  Optionen: --cache DIR (Downloads), --nur-dateien (nur herunterladen + parsen, nichts schreiben)
Benötigt psycopg (v3), openpyxl, pdfplumber.
"""
from __future__ import annotations

import argparse
import datetime as dt
import re
import socket
import subprocess
import sys
import time
import urllib.request
from collections import defaultdict
from pathlib import Path

import openpyxl
import pdfplumber
import psycopg

UA = {"User-Agent": "Mozilla/5.0 (enpageo-coolingmap loader)"}
BASE = ("https://www.berlin.de/ba-pankow/politik-und-verwaltung/service-und-organisationseinheiten/"
        "facility-management/dokumente/")
PAGE = BASE.replace("dokumente/", "artikel.1124581.php")
SOURCES = {  # Jahr -> Dateiname; XLSX hat Vorrang vor PDF
    2018: "20210908_veroeffentlichung_2018.pdf",
    2019: "20210915_veroeffentlichung_2019.pdf",
    2020: "20210915_veroeffentlichung_2020_final.pdf",
    2021: "ba_pa_jahresbericht_gesamtenergieverbrauch_2021.xlsx",
    2022: "ba_pa_jahresbericht_gesamtenergieverbrauch_2022.xlsx",
    2023: "ba_pa_jahresbericht_gesamtenergieverbrauch_2023.xlsx",
    2024: "ba_pa_jahresbericht_gesamtenergieverbrauch_2024.xlsx",
}
CARRIERS = {"FW": "fernwaerme", "Gas": "gas", "Strom": "strom"}
VPS_LOCAL_PORT = 15439


# ---------------------------------------------------------------- Download

def download(cache: Path) -> dict[int, Path]:
    cache.mkdir(parents=True, exist_ok=True)
    out = {}
    for year, name in SOURCES.items():
        p = cache / name
        if not p.exists() or p.stat().st_size == 0:
            print(f"  lade {name}")
            req = urllib.request.Request(BASE + name, headers=UA)
            with urllib.request.urlopen(req, timeout=120) as r:
                data = r.read()
            if not (data.startswith(b"%PDF") or data.startswith(b"PK")):
                raise SystemExit(f"{name}: keine PDF/XLSX-Datei erhalten (Bot-Schutz?)")
            p.write_bytes(data)
        out[year] = p
    return out


# ---------------------------------------------------------------- Parsen

def num(v) -> float | None:
    """Zahl aus Excel-Zelle oder PDF-Text ('1 .931.770', '-', '4 .410')."""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().replace(" ", "").replace("\u00a0", "")
    if s in ("", "-", "–"):
        return 0.0 if s else None
    s = s.replace(".", "").replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def clean(v) -> str | None:
    if v is None:
        return None
    s = re.sub(r"\s*\n\s*", " ", str(v)).strip()
    return s or None


def col_key(header: str) -> str | None:
    """'2024 Fernwärme \\nkWh/a' -> 'fernwaerme' usw."""
    h = header.lower()
    for k, key in (("fernw", "district_heat_kwh"), ("gas", "gas_kwh"), ("wärme", "heat_kwh"),
                   ("strom", "electricity_kwh"), ("gesamt", "total_kwh_reported"), ("kommentar", "comment"),
                   ("medium", "heat_medium"), ("adresse", "address"), ("einrichtung", "facility_name")):
        if k in h:
            return key
    return None


def parse_overview_xlsx(path: Path, year: int) -> list[dict]:
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    ws = next(w for w in wb.worksheets if w.title.startswith("Verbrauchs"))
    rows, cols = [], None
    for row in ws.iter_rows(values_only=True):
        if cols is None:
            if row and row[0] == "Adresse":
                cols = {i: col_key(str(h)) for i, h in enumerate(row) if h and col_key(str(h))}
            continue
        rec = {k: row[i] if i < len(row) else None for i, k in cols.items()}
        if not clean(rec.get("address")) and not clean(rec.get("facility_name")):
            continue
        rows.append(rec)
    return [_finish(r, year, "xlsx") for r in rows if not SUM_ROW.match(clean(r.get("address")) or "")]


def parse_overview_pdf(path: Path, year: int) -> list[dict]:
    rows = []
    with pdfplumber.open(path) as pdf:
        for page in pdf.pages:
            for table in page.extract_tables():
                cols = None
                for row in table:
                    if row and row[0] and clean(row[0]) == "Adresse":
                        cols = {i: col_key(str(h)) for i, h in enumerate(row) if h and col_key(str(h))}
                        continue
                    if cols is None or not any(row):
                        continue
                    rec = {k: row[i] if i < len(row) else None for i, k in cols.items()}
                    if not clean(rec.get("address")) and rows:  # Fortsetzungszeile ohne Adresse
                        prev = rows[-1]
                        for k in ("facility_name", "comment"):
                            if clean(rec.get(k)):
                                prev[k] = " ".join(filter(None, [clean(prev.get(k)), clean(rec.get(k))]))
                        continue
                    rows.append(rec)
    return [_finish(r, year, "pdf") for r in rows if not SUM_ROW.match(clean(r.get("address")) or "")]


SUM_ROW = re.compile(r"^(anzahl|summe|gesamt)", re.I)


def _finish(r: dict, year: int, kind: str) -> dict:
    out = {"year": year, "source_kind": kind, "source_url": BASE + SOURCES[year]}
    for k in ("address", "facility_name", "heat_medium", "comment"):
        out[k] = clean(r.get(k))
    if out["heat_medium"] in ("-", "–"):
        out["heat_medium"] = None
    for k in ("heat_kwh", "district_heat_kwh", "gas_kwh", "electricity_kwh", "total_kwh_reported"):
        out[k] = num(r.get(k))
    heat = out["heat_kwh"] or 0.0
    out["total_kwh"] = heat + (out["electricity_kwh"] or 0.0)
    rep = out["total_kwh_reported"]
    out["total_reported_deviates"] = rep is not None and abs(rep - out["total_kwh"]) > 1.0
    return out


def report_years(wb) -> list[int]:
    """Berichtsjahr_1..3 -> echte Jahre, aus dem Blatt Zusammenfassung."""
    ws = wb.worksheets[0]
    years = []
    for row in ws.iter_rows(values_only=True):
        v = str(row[0]).strip() if row and row[0] is not None else ""
        if re.fullmatch(r"20\d\d", v) and int(v) not in years:
            years.append(int(v))
    return sorted(years)


def parse_meters_xlsx(path: Path) -> tuple[list[dict], list[dict], str | None]:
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
        for i, row in enumerate(it):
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
            base = {"aks": clean(row[0]), "building_key": clean(get(row, "Kurzzeichen")),
                    "meter_name": clean(get(row, "Name")), "building_name": clean(get(row, "Gebäude")),
                    "co_supplied_buildings": clean(next((row[i] for i in range(len(header))
                                                         if header[i].startswith("Mitversorgte")), None)),
                    "address": clean(get(row, "Strasse, Haus-Nr.")), "plz": clean(get(row, "PLZ")),
                    "usage": clean(get(row, "Nutzung")), "deregistered_since": clean(get(row, "Abgemeldet seit")),
                    "meter_no": clean(get(row, "Zählernummer")), "carrier": carrier, "co_supplied": co_supplied}
            for j, year in enumerate(years):
                rec = dict(base, year=year)
                for col, key in (("Verbrauch", "consumption_kwh"), ("Kosten", "cost_eur_net"),
                                 ("CO2-Wert", "co2_g_per_kwh")):
                    pos = idx.get(col, [])
                    rec[key] = num(row[pos[j]]) if j < len(pos) and pos[j] < len(row) else None
                meters.append(rec)
    # Gebäude-Stammdaten
    ws = next(w for w in wb.worksheets if w.title.startswith("Datenblatt_Geb"))
    master, header = [], None
    for row in ws.iter_rows(values_only=True):
        if header is None:
            if row and row[0] == "Kurzzeichen":
                header = [clean(h) or "" for h in row]
            continue
        if not row or not row[0] or row[0] in ("",) or str(row[0]).startswith("["):
            continue
        if row[0] is None or row[1] is None:
            continue
        h = {name: i for i, name in reversed(list(enumerate(header)))}  # erste Spalte gleichen Namens
        g = lambda name: row[h[name]] if name in h and h[name] < len(row) else None  # noqa: E731
        master.append({"building_key": clean(row[0]), "property": clean(g("Liegenschaft")),
                       "building_name": clean(g("Gebäude-Name")), "usage": clean(g("Gebäude Nutzung")),
                       "bwzk": clean(g("BWZK")), "address": clean(g("Strasse, Haus-Nr.")), "plz": clean(g("PLZ")),
                       "net_floor_area_m2": num(g("Nettogrundfläche")),
                       "heat_supply": clean(g("Art der Wärmeversorgung")),
                       "inventory_no": clean(g("Inventarnummer Land")), "remark": clean(g("Bemerkung"))})
    return meters, master, stand


# ---------------------------------------------------------------- Adresszuordnung

def norm_street(s: str) -> str:
    s = s.lower().replace("ß", "ss")
    s = re.sub(r"str\.?(?=\s|$)", "strasse", s)
    s = re.sub(r"(?<=\w)str\.", "strasse", s)
    return re.sub(r"[^a-z0-9äöü]", "", s)


ADDR_RE = re.compile(r"^(?P<street>.*?[A-Za-zÄÖÜäöüß.\)])\s+(?P<nums>\d+.*)$")


def parse_address(addr: str | None) -> list[tuple[str, int, str | None]]:
    """'Achillesstr. 77-79' -> [(achillesstrasse, 77, None), (…, 78, None), (…, 79, None)].
    Mehrere Teile mit '/' oder ','; Teile ohne Straße erben die vorige Straße."""
    if not addr:
        return []
    addr = re.sub(r"\(.*?\)", "", addr)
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


def match_addresses(con, addresses: dict[str, str | None]) -> list[dict]:
    """addresses: Originaladresse -> PLZ (oder None). Liefert Zuordnungszeilen."""
    cur = con.cursor()
    cur.execute("""SELECT a.street_name, a.house_no, lower(coalesce(a.house_no_suffix,'')), a.pca_id,
                          coalesce(b1.uuid, b2.uuid) AS uuid, a.address_id
                   FROM emc.address a
                   LEFT JOIN emc.building b1 ON b1.uuid = a.hko_id
                   LEFT JOIN emc.building b2 ON b2.uuid = a.bldg_uuid AND b1.uuid IS NULL
                   WHERE a.district_name = 'Pankow' AND a.house_no IS NOT NULL AND a.street_name IS NOT NULL""")
    idx: dict[tuple, list] = defaultdict(list)
    for street, hno, suf, plz, uuid, aid in cur.fetchall():
        idx[(norm_street(street), int(hno), suf or "")].append((str(plz) if plz else None, uuid, aid))
    out, unresolved = [], []
    for addr, plz in addresses.items():
        parts = parse_address(addr)
        found = []
        for street, hno, suf in parts:
            hits = idx.get((street, hno, suf or ""))
            method = "adresse"
            if not hits and suf and suf not in ("y", "z"):  # y/z = Zählerstandort, kein Gebäude
                hits, method = idx.get((street, hno, "")), "adresse_ohne_zusatz"
            if not hits:
                continue
            if plz:
                same = [h for h in hits if h[0] == plz]
                hits = same or hits
            plzs = {h[0] for h in hits}
            if len(plzs) > 1:  # gleiche Straße in mehreren Ortsteilen, PLZ unbekannt
                method += "_mehrdeutig"
            found += [(h, method) for h in hits]
        if not found:
            out.append({"address": addr, "building_uuid": None, "address_id": None,
                        "method": "keine_adresse" if not parts else "nicht_gefunden"})
            continue
        seen = set()
        for (hplz, uuid, aid), method in found:
            if (uuid, aid) in seen:
                continue
            seen.add((uuid, aid))
            out.append({"address": addr, "building_uuid": uuid, "address_id": aid, "method": method})
    # Adresspunkte ohne Gebäude-ID: nächstes Gebäude (<= 15 m, oder <= 60 m im selben Baublock)
    missing = [r for r in out if r["building_uuid"] is None and r["address_id"]]
    if missing:
        cur.execute("""SELECT a.address_id, b.uuid FROM emc.address a
                       CROSS JOIN LATERAL (SELECT uuid FROM emc.building b
                                           WHERE ST_DWithin(b.geom, a.geom, 60)
                                             AND (b.mostly_in_block = a.blk_id OR ST_DWithin(b.geom, a.geom, 15))
                                           ORDER BY ST_Distance(b.geom, a.geom) LIMIT 1) b
                       WHERE a.address_id = ANY(%s)""", ([r["address_id"] for r in missing],))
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
        if r["address"] not in has_bldg and r["method"].startswith("adresse"):
            r["method"], r["address_id"] = "adresse_ohne_gebaeude", r["address_id"]
        result.append(r)
    return result


# ---------------------------------------------------------------- Schreiben

def write(con, sites, meters, master, links, stand):
    today = dt.date.today().isoformat()
    cur = con.cursor()
    cur.execute("CREATE SCHEMA IF NOT EXISTS core_bldg")
    for t in ("pankow_energy_site_year", "pankow_energy_meter_year", "pankow_energy_building_master",
              "pankow_energy_address_building"):
        cur.execute(f"DROP TABLE IF EXISTS core_bldg.{t} CASCADE")

    cur.execute("""CREATE TABLE core_bldg.pankow_energy_site_year (
        id serial PRIMARY KEY, year int NOT NULL, row_no int NOT NULL, address text, facility_name text,
        heat_medium text, heat_kwh double precision, district_heat_kwh double precision, gas_kwh double precision,
        electricity_kwh double precision, total_kwh double precision, total_kwh_reported double precision,
        total_reported_deviates boolean, comment text, source_kind text, source_url text)""")
    with cur.copy("""COPY core_bldg.pankow_energy_site_year (year, row_no, address, facility_name, heat_medium,
        heat_kwh, district_heat_kwh, gas_kwh, electricity_kwh, total_kwh, total_kwh_reported,
        total_reported_deviates, comment, source_kind, source_url) FROM STDIN""") as cp:
        counter = defaultdict(int)
        for s in sites:
            counter[s["year"]] += 1
            cp.write_row([s["year"], counter[s["year"]], s["address"], s["facility_name"], s["heat_medium"],
                          s["heat_kwh"], s["district_heat_kwh"], s["gas_kwh"], s["electricity_kwh"],
                          s["total_kwh"], s["total_kwh_reported"], s["total_reported_deviates"], s["comment"],
                          s["source_kind"], s["source_url"]])
    cur.execute("CREATE INDEX ON core_bldg.pankow_energy_site_year (year)")
    cur.execute("CREATE INDEX ON core_bldg.pankow_energy_site_year (address)")
    cur.execute(f"""COMMENT ON TABLE core_bldg.pankow_energy_site_year IS
        'Energieverbrauch bezirklicher Gebäude Bezirksamt Pankow (EWG Bln), je Einrichtung/Zählerstelle und Jahr, kWh/a. '
        '2018-2020 aus PDF (nur Wärme/Strom), 2021-2024 aus XLSX (Open-Data-Portal). total_kwh = Wärme + Strom '
        '(selbst gerechnet); total_kwh_reported = veröffentlichte Gesamtspalte (2021 dort Wärme doppelt gezählt). '
        'Mehrere Zeilen je Adresse = mehrere Zähler. Gebäude: pankow_energy_address_building. Quelle: {PAGE}. Geladen {today}.'""")

    cur.execute("""CREATE TABLE core_bldg.pankow_energy_meter_year (
        id serial PRIMARY KEY, aks text, building_key text, meter_name text, building_name text,
        co_supplied_buildings text, address text, plz text, usage text, deregistered_since text, meter_no text,
        carrier text, co_supplied boolean, year int, consumption_kwh double precision,
        cost_eur_net double precision, co2_g_per_kwh double precision)""")
    cols = ["aks", "building_key", "meter_name", "building_name", "co_supplied_buildings", "address", "plz",
            "usage", "deregistered_since", "meter_no", "carrier", "co_supplied", "year", "consumption_kwh",
            "cost_eur_net", "co2_g_per_kwh"]
    with cur.copy(f"COPY core_bldg.pankow_energy_meter_year ({','.join(cols)}) FROM STDIN") as cp:
        for m in meters:
            cp.write_row([m[c] for c in cols])
    cur.execute("CREATE INDEX ON core_bldg.pankow_energy_meter_year (building_key)")
    cur.execute("CREATE INDEX ON core_bldg.pankow_energy_meter_year (address)")
    cur.execute(f"""COMMENT ON TABLE core_bldg.pankow_energy_meter_year IS
        'Bezirksamt Pankow, EWS-Auswertung Energiedaten (Stand {stand}): Zähler x Jahr 2021-2023 für Fernwärme, Gas, '
        'Strom mit Verbrauch kWh/a, Nettokosten EUR und CO2-Faktor g/kWh. building_key -> pankow_energy_building_master. '
        'Quelle: XLSX-Dateien des Open-Data-Portals (in allen vier Dateien identisch). Geladen {today}.'""")

    cur.execute("""CREATE TABLE core_bldg.pankow_energy_building_master (
        building_key text PRIMARY KEY, property text, building_name text, usage text, bwzk text, address text,
        plz text, net_floor_area_m2 double precision, heat_supply text, inventory_no text, remark text)""")
    cols = ["building_key", "property", "building_name", "usage", "bwzk", "address", "plz", "net_floor_area_m2",
            "heat_supply", "inventory_no", "remark"]
    seen = set()
    with cur.copy(f"COPY core_bldg.pankow_energy_building_master ({','.join(cols)}) FROM STDIN") as cp:
        for m in master:
            if m["building_key"] in seen:
                continue
            seen.add(m["building_key"])
            cp.write_row([m[c] for c in cols])
    cur.execute(f"""COMMENT ON TABLE core_bldg.pankow_energy_building_master IS
        'Bezirksamt Pankow, EWS-Datenblatt Gebäude (Stand {stand}): Kurzzeichen, Nutzung, BWZK, Nettogrundfläche '
        '(0 = nicht angegeben), Art der Wärmeversorgung. Geladen {today}.'""")

    cur.execute("""CREATE TABLE core_bldg.pankow_energy_address_building (
        address text NOT NULL, building_uuid varchar, address_id bigint, method text)""")
    with cur.copy("COPY core_bldg.pankow_energy_address_building FROM STDIN") as cp:
        for r in links:
            cp.write_row([r["address"], r["building_uuid"], r["address_id"], r["method"]])
    cur.execute("CREATE INDEX ON core_bldg.pankow_energy_address_building (address)")
    cur.execute("CREATE INDEX ON core_bldg.pankow_energy_address_building (building_uuid)")
    cur.execute(f"""COMMENT ON TABLE core_bldg.pankow_energy_address_building IS
        'Zuordnung der Adressen aus den Pankow-Energietabellen zu emc.building über emc.address (Bezirk Pankow, '
        'Hausnummernbereiche aufgelöst). method: adresse | adresse_ohne_zusatz | *_raeumlich (Adresspunkt ohne '
        'Gebäude-ID, nächstes Gebäude <= 15 m bzw. <= 60 m im selben Baublock) | adresse_ohne_gebaeude | *_mehrdeutig (Straßenname mehrfach in Pankow, PLZ unbekannt) | '
        'nicht_gefunden | keine_adresse. Eine Adresse kann mehrere Gebäude haben (Liegenschaft). Geladen {today}.'""")
    con.commit()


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


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--dsn")
    ap.add_argument("--vps", action="store_true", help="VPS-DB über SSH-Tunnel (enpageo-vps) beschreiben")
    ap.add_argument("--match-dsn", help="DB mit emc.address für die Adresszuordnung (Standard: Ziel-DB, "
                                        "falls dort vorhanden, sonst lokale DB aus .env)")
    ap.add_argument("--cache",default=str(Path(__file__).resolve().parent / "_cache_pankow_energie"))
    ap.add_argument("--nur-dateien", action="store_true", help="nur herunterladen und parsen")
    a = ap.parse_args()

    files = download(Path(a.cache))
    sites = []
    for year, p in sorted(files.items()):
        rows = parse_overview_xlsx(p, year) if p.suffix == ".xlsx" else parse_overview_pdf(p, year)
        dev = sum(r["total_reported_deviates"] for r in rows)
        print(f"  {year}: {len(rows)} Zeilen ({p.suffix[1:]}), Wärme {sum(r['heat_kwh'] or 0 for r in rows)/1e6:.1f} GWh, "
              f"Strom {sum(r['electricity_kwh'] or 0 for r in rows)/1e6:.1f} GWh, Gesamtspalte weicht ab: {dev}")
        sites += rows
    newest = files[max(y for y, p in files.items() if p.suffix == ".xlsx")]
    meters, master, stand = parse_meters_xlsx(newest)
    print(f"  Zähler-Jahre: {len(meters)}, Gebäude-Stammdaten: {len(master)}, Stand {stand}")
    if a.nur_dateien:
        return

    tunnel = open_vps_tunnel() if a.vps else None
    dsn = a.dsn or (f"postgresql://postgres@127.0.0.1:{VPS_LOCAL_PORT}/enpageo" if a.vps else dsn_from_env_file())
    try:
        with psycopg.connect(dsn) as con:
            addrs: dict[str, str | None] = {}
            for r in master + meters:
                if r["address"]:
                    addrs.setdefault(r["address"], r["plz"] or None)
            for r in sites:
                if r["address"]:
                    addrs.setdefault(r["address"], None)
            has_addr = con.execute("SELECT to_regclass('emc.address') IS NOT NULL").fetchone()[0]
            match_dsn = a.match_dsn or (None if has_addr else dsn_from_env_file())
            if match_dsn:  # Ziel-DB ohne emc.address (VPS): Zuordnung gegen die lokale DB, gleiche Gebäude-IDs
                print("  emc.address fehlt in der Ziel-DB, Adresszuordnung über", match_dsn.split("@")[-1])
                with psycopg.connect(match_dsn) as mcon:
                    links = match_addresses(mcon, addrs)
                uuids = list({r["building_uuid"] for r in links if r["building_uuid"]})
                known = {u for (u,) in con.execute("SELECT uuid FROM emc.building WHERE uuid = ANY(%s)", (uuids,))}
                print(f"  davon in der Ziel-DB vorhandene Gebäude: {len(known)} / {len(uuids)}")
                for r in links:
                    if r["building_uuid"] and r["building_uuid"] not in known:
                        r["building_uuid"], r["method"] = None, r["method"] + "_gebaeude_fehlt_im_ziel"
            else:
                links = match_addresses(con, addrs)
            ok = {r["address"] for r in links if r["building_uuid"]}
            print(f"  Adressen: {len(addrs)}, davon mit Gebäude: {len(ok)}, Zuordnungszeilen: {len(links)}")
            write(con, sites, meters, master, links, stand)
            print("  geschrieben:", "VPS" if a.vps else dsn.split("@")[-1])
    finally:
        if tunnel:
            tunnel.terminate()


if __name__ == "__main__":
    main()
