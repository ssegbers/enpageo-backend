-- SimStadt/EnergyPlus-Lauf ganz Berlin 2024 (HOSTRADA 2024) laden: eine Zeile je simuliertem LoD2-Gebäude.
-- Quelle: eomer C:\Simstadt\berlin_2024\auswertung_gebaeude_plausi.csv (plausi.py: Heizen <= 250, Kühlen <= 100 kWh/m²a).
-- Aufruf: zcat sim.csv.gz | psql -v ON_ERROR_STOP=1 -c "\copy core_bldg.sim_berlin_2024_raw FROM STDIN CSV HEADER"
CREATE TABLE core_bldg.sim_berlin_2024_raw (
    kachel text, gml_id text PRIMARY KEY, heated_area_m2 double precision, heating_kwh double precision,
    cooling_kwh double precision, peak_heating_kw double precision, peak_cooling_kw double precision,
    nwg_type text, alkis_function text, year_built text, plausible smallint, implausible_reason text);
COMMENT ON TABLE core_bldg.sim_berlin_2024_raw IS
  'SimStadt + EnergyPlus, ganz Berlin, Wetter HOSTRADA 2024: Nutzenergie Heizen/Kühlen und Spitzenlasten je LoD2-Gebäude; plausible = 1: Heizen <= 250 und Kühlen <= 100 kWh/(m²·a).';
