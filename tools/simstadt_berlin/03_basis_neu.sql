-- Neue Basistabelle des Kältebedarfs mit simulierten Werten, zunächst als *_neu (ändert live nichts).
-- simulation: kWh und Kühllast aus SimStadt + EnergyPlus (Wetterjahr 2024), wenn alle Teile plausibel sind.
-- kennwert:   bisherige Schätzung bleibt, wo es kein plausibles Simulationsergebnis gibt, und bei Prozesskälte
--             (Rechenzentrum, Kühlhaus), die nicht simuliert wurde.
-- ref_area_m2 = Bezugsfläche des spezifischen Werts: SimStadt-Fläche (etwa 0,33 m² je m³ Gebäudevolumen), sonst NGF.
-- ngf_m2 bleibt die NGF nach KWW. Die Simulation hat keine Spanne: kwh_min = kwh_std = kwh_max.
-- vlh_mean = Kältebedarf / simulierte Kühllast, damit Bedarf / vlh_mean die simulierte Kühllast ergibt.
BEGIN;
CREATE TABLE core_bldg.building_simulation_2024 AS
SELECT m.bldg_uuid, count(*)::int AS n_parts, bool_and(s.plausible = 1) AS plausible,
       sum(s.heated_area_m2) AS heated_area_m2, sum(s.cooling_kwh) AS yearly_cooling_kwh,
       sum(s.peak_cooling_kw) AS peak_cooling_kw, sum(s.heating_kwh) AS yearly_heating_kwh,
       sum(s.peak_heating_kw) AS peak_heating_kw
FROM core_bldg.sim_berlin_2024_match m JOIN core_bldg.sim_berlin_2024_raw s USING (gml_id) GROUP BY 1;
ALTER TABLE core_bldg.building_simulation_2024 ADD PRIMARY KEY (bldg_uuid);
COMMENT ON TABLE core_bldg.building_simulation_2024 IS
  'Simulation ganz Berlin (SimStadt + EnergyPlus, HOSTRADA 2024) je emc-Gebäude: Nutzenergie und Spitzenlasten bei idealer Konditionierung.';

CREATE TABLE core_bldg.cooling_base_building_neu AS
SELECT c.uuid, c.gfk, c.spec_gfk, c.cooling_group, c.age_class, c.ngf_m2,
       CASE WHEN x.sim THEN x.k / x.a ELSE c.kwh_m2a_min END AS kwh_m2a_min,
       CASE WHEN x.sim THEN x.k / x.a ELSE c.kwh_m2a_std END AS kwh_m2a_std,
       CASE WHEN x.sim THEN x.k / x.a ELSE c.kwh_m2a_max END AS kwh_m2a_max,
       CASE WHEN x.sim THEN x.k ELSE c.kwh_min END AS kwh_min,
       CASE WHEN x.sim THEN x.k ELSE c.kwh_std END AS kwh_std,
       CASE WHEN x.sim THEN x.k ELSE c.kwh_max END AS kwh_max,
       c.measures_apply, c.setpoint_base_c,
       CASE WHEN x.sim AND x.k > 0 AND x.p > 0 THEN x.k / x.p ELSE c.vlh_mean END AS vlh_mean,
       c.eer_min, c.eer_mean, c.eer_max,
       CASE WHEN x.sim THEN x.a ELSE c.ngf_m2 END AS ref_area_m2,
       CASE WHEN x.sim THEN 'simulation' ELSE 'kennwert' END AS source
FROM core_bldg.cooling_base_building c
LEFT JOIN core_bldg.building_simulation_2024 s ON s.bldg_uuid = c.uuid
CROSS JOIN LATERAL (SELECT coalesce(s.plausible AND s.heated_area_m2 > 0 AND c.measures_apply, false) AS sim,
       s.heated_area_m2::numeric AS a, s.yearly_cooling_kwh::numeric AS k, s.peak_cooling_kw::numeric AS p) x;
ALTER TABLE core_bldg.cooling_base_building_neu ADD CONSTRAINT cooling_base_building_neu_pkey PRIMARY KEY (uuid);
CREATE INDEX cooling_base_building_neu_group_idx ON core_bldg.cooling_base_building_neu (cooling_group);
CREATE INDEX cooling_base_building_neu_kw_idx ON core_bldg.cooling_base_building_neu ((kwh_std / NULLIF(vlh_mean, 0::numeric)));
CREATE INDEX cooling_base_building_neu_kwh_idx ON core_bldg.cooling_base_building_neu (kwh_std);
COMMENT ON TABLE core_bldg.cooling_base_building_neu IS
  'Kältebedarf je beheiztem Gebäude als Basis der Szenarien. source = simulation: SimStadt + EnergyPlus, Wetterjahr 2024; source = kennwert: Schätzung nach Gebäudefunktion und Baualter (kein plausibles Simulationsergebnis oder Prozesskälte). Aufbau: tools/simstadt_berlin.';

CREATE TABLE core_bldg.sim_berlin_2024_month (gml_id text PRIMARY KEY, k01 float8,k02 float8,k03 float8,k04 float8,k05 float8,k06 float8,k07 float8,k08 float8,k09 float8,k10 float8,k11 float8,k12 float8);
COMMENT ON TABLE core_bldg.sim_berlin_2024_month IS 'Simulierte Kühlenergie je Monat 2024 in kWh je LoD2-Gebäude (zu core_bldg.sim_berlin_2024_raw).';
GRANT SELECT ON core_bldg.sim_berlin_2024_raw, core_bldg.sim_berlin_2024_match, core_bldg.building_simulation_2024, core_bldg.cooling_base_building_neu, core_bldg.sim_berlin_2024_month TO enpageo;
COMMIT;
ANALYZE core_bldg.building_simulation_2024;
ANALYZE core_bldg.cooling_base_building_neu;
