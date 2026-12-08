"""Simulierten Kältebedarf der HfT Stuttgart (SimStadt + EnergyPlus) für ein Gebiet in die DB laden.

Die HfT liefert je Lauf eine JSON-Antwort mit
  region     Gebietspolygon (WKT, EPSG:4326)
  weather    Wetterdatensatz (z. B. HOSTRADA-2025)
  buildings  je simuliertem Gebäude: gml_id (amtliche LoD2-ID), heated_area_m2, peak_cooling_kW,
             yearly_cooling_kWh, specific_cooling_kWh_m2, lon/lat, footprint (GeoJSON, EPSG:4326)
  kpis       Kennzahlen des ganzen Gebiets (inkl. Heizung, Laufzeit)

Ziel:
  core_bldg.simulation_run              ein Eintrag je Lauf (Gebiet, Wetter, Kennzahlen, Datei)
  core_bldg.cooling_simulated_building  je simuliertem LoD2-Gebäude die Werte + Zuordnung zu emc.building.uuid
  core_bldg.v_cooling_simulated         je emc-Gebäude (Teilkörper summiert), nur der jeweils neueste Lauf

Zuordnung gml_id -> emc.building.uuid: zuerst über emc.relation_bldg_citygml_v2 (bei mehreren Treffern die
größte relative_intersection), sonst räumlich: das emc-Gebäude mit der größten Überlappung mit dem
HfT-Grundriss (mindestens 15 % des Grundrisses).

Aufruf: python load_hft.py <antwort.json> --name <laufname> [--dsn ...]
Ein Lauf mit demselben Namen wird ersetzt.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "kaelte"))
from kaelte_ist_schaetzung import dsn_from_env_file  # noqa: E402

SCHEMA = """
CREATE TABLE IF NOT EXISTS core_bldg.simulation_run (
    run_id      serial PRIMARY KEY,
    name        text UNIQUE NOT NULL,
    label       text,
    provider   text NOT NULL,
    method      text NOT NULL,
    weather     text,
    region      geometry(Polygon, 25833),
    kpis        jsonb,
    source_file text,
    loaded_at   timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS core_bldg.cooling_simulated_building (
    run_id                  int NOT NULL REFERENCES core_bldg.simulation_run ON DELETE CASCADE,
    gml_id                  text NOT NULL,
    bldg_uuid               varchar,
    match                   text,
    heated_area_m2          double precision,
    peak_cooling_kw         double precision,
    yearly_cooling_kwh      double precision,
    specific_cooling_kwh_m2 double precision,
    geom                    geometry(MultiPolygon, 25833),
    PRIMARY KEY (run_id, gml_id)
);
CREATE INDEX IF NOT EXISTS cooling_simulated_building_uuid ON core_bldg.cooling_simulated_building (bldg_uuid);
CREATE OR REPLACE VIEW core_bldg.v_cooling_simulated AS
SELECT s.bldg_uuid, s.run_id, r.name AS run_name, r.weather,
       count(*) AS n_parts,
       sum(s.heated_area_m2) AS heated_area_m2,
       sum(s.peak_cooling_kw) AS peak_cooling_kw,
       sum(s.yearly_cooling_kwh) AS yearly_cooling_kwh,
       sum(s.yearly_cooling_kwh) / NULLIF(sum(s.heated_area_m2), 0) AS specific_cooling_kwh_m2
FROM core_bldg.cooling_simulated_building s
JOIN core_bldg.simulation_run r USING (run_id)
WHERE s.bldg_uuid IS NOT NULL
  AND s.run_id = (SELECT max(s2.run_id) FROM core_bldg.cooling_simulated_building s2 WHERE s2.bldg_uuid = s.bldg_uuid)
GROUP BY s.bldg_uuid, s.run_id, r.name, r.weather;
"""

MATCH_RELATION = """
UPDATE core_bldg.cooling_simulated_building s
SET bldg_uuid = m.bldg_uuid, match = 'relation'
FROM (SELECT DISTINCT ON (citygml_gmlid) citygml_gmlid, bldg_uuid
      FROM emc.relation_bldg_citygml_v2
      ORDER BY citygml_gmlid, relative_intersection DESC NULLS LAST) m
WHERE s.run_id = %(run)s AND m.citygml_gmlid = s.gml_id
  AND EXISTS (SELECT 1 FROM emc.building b WHERE b.uuid = m.bldg_uuid)
"""

MATCH_SPATIAL = """
UPDATE core_bldg.cooling_simulated_building s
SET bldg_uuid = m.uuid, match = 'spatial'
FROM (SELECT s2.gml_id, best.uuid
      FROM core_bldg.cooling_simulated_building s2
      -- LATERAL keeps the bounding-box index on emc.building in use (a plain join fell back to a full scan)
      CROSS JOIN LATERAL (
          SELECT c.uuid FROM (
              SELECT b.uuid, ST_Area(ST_Intersection(ST_MakeValid(b.geom), ST_MakeValid(s2.geom))) AS a
              FROM emc.building b WHERE b.geom && s2.geom) c
          WHERE c.a >= 0.15 * ST_Area(s2.geom)
          ORDER BY c.a DESC LIMIT 1) best
      WHERE s2.run_id = %(run)s AND s2.bldg_uuid IS NULL) m
WHERE s.run_id = %(run)s AND s.gml_id = m.gml_id
"""


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("json_file")
    ap.add_argument("--name", required=True, help="Name des Laufs, z. B. fallstudie_ernst_reuter_platz")
    ap.add_argument("--label", help="Anzeigename des Gebiets im Chat, z. B. 'Charlottenburg (Ernst-Reuter-Platz)'")
    ap.add_argument("--dsn")
    args = ap.parse_args()

    path = Path(args.json_file)
    data = json.loads(path.read_text(encoding="utf-8"))
    buildings = data["buildings"]
    dsn = args.dsn or dsn_from_env_file()

    with psycopg.connect(dsn) as con, con.cursor() as cur:
        cur.execute(SCHEMA)
        cur.execute("DELETE FROM core_bldg.simulation_run WHERE name = %s", (args.name,))
        cur.execute(
            """INSERT INTO core_bldg.simulation_run (name, label, provider, method, weather, region, kpis, source_file)
               VALUES (%s, %s, 'HfT Stuttgart', 'SimStadt + EnergyPlus', %s,
                       ST_Transform(ST_GeomFromText(%s, 4326), 25833), %s, %s)
               RETURNING run_id""",
            (args.name, args.label or args.name, data.get("weather"), data["region"], json.dumps(data.get("kpis"), ensure_ascii=False), path.name),
        )
        run = cur.fetchone()[0]
        cur.executemany(
            """INSERT INTO core_bldg.cooling_simulated_building
               (run_id, gml_id, heated_area_m2, peak_cooling_kw, yearly_cooling_kwh, specific_cooling_kwh_m2, geom)
               VALUES (%s, %s, %s, %s, %s, %s,
                       ST_Multi(ST_Transform(ST_SetSRID(ST_GeomFromGeoJSON(%s), 4326), 25833)))""",
            [(run, b["gml_id"], b["heated_area_m2"], b["peak_cooling_kW"], b["yearly_cooling_kWh"],
              b["specific_cooling_kWh_m2"], json.dumps(b["footprint"])) for b in buildings],
        )
        cur.execute(MATCH_RELATION, {"run": run})
        cur.execute(MATCH_SPATIAL, {"run": run})
        cur.execute("""SELECT count(*), count(bldg_uuid), count(*) FILTER (WHERE match = 'relation'),
                              count(*) FILTER (WHERE match = 'spatial'), count(DISTINCT bldg_uuid)
                       FROM core_bldg.cooling_simulated_building WHERE run_id = %s""", (run,))
        n, n_matched, n_rel, n_sp, n_uuid = cur.fetchone()
        cur.execute("GRANT SELECT ON core_bldg.simulation_run, core_bldg.cooling_simulated_building, "
                    "core_bldg.v_cooling_simulated TO enpageo")
        con.commit()
    print(f"Lauf {args.name} (run_id {run}): {n} Gebäude, zugeordnet {n_matched} "
          f"({n_rel} über Brückentabelle, {n_sp} räumlich) -> {n_uuid} emc-Gebäude")
    if n_matched < n:
        print(f"  {n - n_matched} ohne Zuordnung (bleiben in der Tabelle, erscheinen nicht in der Karte)")


if __name__ == "__main__":
    main()
