-- Umschalten: simulierte Werte live. Zurück mit 05_zurueck.sql. Danach p_refresh_line_density (eigener Aufruf, ~1 min).
BEGIN;
SET LOCAL lock_timeout = '10s';
ALTER TABLE core_bldg.cooling_base_building RENAME TO cooling_base_building_kennwert;
ALTER TABLE core_bldg.cooling_base_building_neu RENAME TO cooling_base_building;
COMMENT ON TABLE core_bldg.cooling_base_building_kennwert IS
  'Stand bis 23.12.2026: Kältebedarf je Gebäude nur aus Kennwerten. Grundlage von Benchmark v3 und Nutzerstudie, nicht löschen.';

-- Sicht der simulierten Werte: ganz Berlin 2024 statt Fallstudie 2025
ALTER VIEW core_bldg.v_cooling_simulated RENAME TO v_cooling_simulated_fallstudie_2025;
CREATE VIEW core_bldg.v_cooling_simulated AS
SELECT bldg_uuid::varchar AS bldg_uuid, 'berlin_2024'::text AS run_name, 'HOSTRADA-2024'::text AS weather, n_parts,
       heated_area_m2, peak_cooling_kw, yearly_cooling_kwh,
       yearly_cooling_kwh / NULLIF(heated_area_m2, 0) AS specific_cooling_kwh_m2
FROM core_bldg.building_simulation_2024 WHERE plausible;
GRANT SELECT ON core_bldg.v_cooling_simulated TO enpageo;

-- Monatsverteilung je Nutzungsart aus der Simulation (vorher pauschal 10/20/30/30/10 %)
CREATE TABLE core_bldg.usage_cooling_profile_kennwert AS TABLE core_bldg.usage_cooling_profile;
WITH m AS (
  SELECT pb."PrimaryUsageZoneType" AS t, sum(k01) a1,sum(k02) a2,sum(k03) a3,sum(k04) a4,sum(k05) a5,sum(k06) a6,
         sum(k07) a7,sum(k08) a8,sum(k09) a9,sum(k10) a10,sum(k11) a11,sum(k12) a12
  FROM core_bldg.sim_berlin_2024_month mo JOIN core_bldg.sim_berlin_2024_match x USING (gml_id)
  JOIN core_bldg.building_simulation_2024 s ON s.bldg_uuid = x.bldg_uuid AND s.plausible
  JOIN emc.param_building pb ON pb.bldg_uuid = x.bldg_uuid GROUP BY 1),
n AS (SELECT *, (a1+a2+a3+a4+a5+a6+a7+a8+a9+a10+a11+a12)/100 AS s FROM m)
UPDATE core_bldg.usage_cooling_profile u SET
  pct_01=(a1/s)::numeric, pct_02=(a2/s)::numeric, pct_03=(a3/s)::numeric, pct_04=(a4/s)::numeric, pct_05=(a5/s)::numeric,
  pct_06=(a6/s)::numeric, pct_07=(a7/s)::numeric, pct_08=(a8/s)::numeric, pct_09=(a9/s)::numeric, pct_10=(a10/s)::numeric,
  pct_11=(a11/s)::numeric, pct_12=(a12/s)::numeric
FROM n WHERE n.t = u.usage_zone_type AND n.s > 0;

-- f_building_demand (Liniendichten): Kälte aus derselben Basistabelle, Wärme unverändert
CREATE OR REPLACE FUNCTION core_bldg.f_building_demand(
    p_climate text DEFAULT 'mittel', p_year int DEFAULT 2025, p_measures text[] DEFAULT '{}',
    p_setpoint numeric DEFAULT NULL, p_heat_path text DEFAULT '2045_o45', p_uuids text[] DEFAULT NULL)
RETURNS TABLE (uuid varchar, gfk int, cooling_group text, age_class text, ngf_m2 numeric,
    cooling_kwh_m2a_std numeric, cooling_kwh_min numeric, cooling_kwh_std numeric, cooling_kwh_max numeric,
    heat_kwh_base numeric, heat_kwh numeric)
LANGUAGE plpgsql STABLE AS $$
#variable_conflict use_column
DECLARE
    c_cool numeric := core_bldg.f_climate_factor(p_climate, p_year, 'cool');
    c_heat numeric := core_bldg.f_climate_factor(p_climate, p_year, 'heat');
    m_min numeric := core_bldg.f_measure_factor(p_measures, 'cool', 'min');
    m_std numeric := core_bldg.f_measure_factor(p_measures, 'cool', 'std');
    m_max numeric := core_bldg.f_measure_factor(p_measures, 'cool', 'max');
    m_heat numeric := core_bldg.f_measure_factor(p_measures, 'heat');
BEGIN
    PERFORM core_bldg.f_setpoint_factor(p_setpoint, 24);           -- prüft den Sollwert
    RETURN QUERY
    SELECT c.uuid::varchar, c.gfk, c.cooling_group, c.age_class, c.ngf_m2, c.kwh_m2a_std,
           round(c.kwh_min * c_cool * CASE WHEN c.measures_apply THEN m_min * core_bldg.f_setpoint_factor(p_setpoint, c.setpoint_base_c, 'min') ELSE 1 END),
           round(c.kwh_std * c_cool * CASE WHEN c.measures_apply THEN m_std * core_bldg.f_setpoint_factor(p_setpoint, c.setpoint_base_c, 'std') ELSE 1 END),
           round(c.kwh_max * c_cool * CASE WHEN c.measures_apply THEN m_max * core_bldg.f_setpoint_factor(p_setpoint, c.setpoint_base_c, 'max') ELSE 1 END),
           round((e.cons_c2r2 + coalesce(p."Domestic hot water demand", 0))::numeric),
           round(((e.cons_c2r2 * c_heat + coalesce(p."Domestic hot water demand", 0)) * m_heat)::numeric)
    FROM core_bldg.cooling_base_building c
    LEFT JOIN emp.emblive e ON e.uuid = c.uuid
    LEFT JOIN emc.param_building p ON p.bldg_uuid = c.uuid
    WHERE (p_uuids IS NULL OR c.uuid = ANY (p_uuids));
END $$;
COMMENT ON FUNCTION core_bldg.f_building_demand(text, int, text[], numeric, text, text[]) IS
  'Wärme- und Kältebedarf je beheiztem Gebäude in kWh/a für Klimaszenario, Jahr, Maßnahmen und Kühl-Sollwert. '
  'Kälte = core_bldg.cooling_base_building (Simulation 2024, sonst Kennwerte) × Klimafaktor × Maßnahmen × Sollwertfaktor. '
  'Wärme = EnergyMap (emp.emblive.cons_c2r2) × Klimafaktor + Warmwasser (emc.param_building), × Maßnahmen.';
CREATE TABLE core_bldg.line_density_kennwert AS TABLE core_bldg.line_density;
COMMIT;
