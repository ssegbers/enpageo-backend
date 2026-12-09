-- Wärme in core_bldg.f_building_demand aus EnergyMap statt aus dem KWW-Technikkatalog (Wunsch 09.12.2026).
-- Wärme = EnergyMap-Heizwärmebedarf (emp.emblive.cons_c2r2, wie in der Karte) × Klimafaktor
--         + Warmwasser aus der EnergyMap-Gebäudeparametrierung (emc.param_building."Domestic hot water demand"),
--         beides × Maßnahmenfaktor Wärme. Kein Sanierungspfad mehr (p_heat_path bleibt nur für die Signatur).
-- Kälte unverändert. Danach die Liniendichten neu rechnen (letzte Zeile).
CREATE OR REPLACE FUNCTION core_bldg.f_building_demand(
    p_climate   text    DEFAULT 'mittel',
    p_year      int     DEFAULT 2025,
    p_measures  text[]  DEFAULT '{}',
    p_setpoint  numeric DEFAULT NULL,
    p_heat_path text    DEFAULT '2045_o45',    -- ohne Wirkung seit 09.12.2026 (Wärme aus EnergyMap)
    p_uuids     text[]  DEFAULT NULL)
RETURNS TABLE (
    uuid varchar, gfk int, cooling_group text, age_class text, ngf_m2 numeric,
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
    SELECT h.uuid, h.gfk, s.cooling_group, s.age_class, h.ngf_m2, s.kwh_m2a_std,
           round(h.ngf_m2 * s.kwh_m2a_min * c_cool
                 * CASE WHEN s.measures_apply THEN m_min * core_bldg.f_setpoint_factor(p_setpoint, s.setpoint_base_c, 'min') ELSE 1 END),
           round(h.ngf_m2 * s.kwh_m2a_std * c_cool
                 * CASE WHEN s.measures_apply THEN m_std * core_bldg.f_setpoint_factor(p_setpoint, s.setpoint_base_c, 'std') ELSE 1 END),
           round(h.ngf_m2 * s.kwh_m2a_max * c_cool
                 * CASE WHEN s.measures_apply THEN m_max * core_bldg.f_setpoint_factor(p_setpoint, s.setpoint_base_c, 'max') ELSE 1 END),
           round((e.cons_c2r2 + coalesce(p."Domestic hot water demand", 0))::numeric),
           round(((e.cons_c2r2 * c_heat + coalesce(p."Domestic hot water demand", 0)) * m_heat)::numeric)
    FROM core_bldg.kww_heat_demand_building h
    JOIN core_bldg.kww_gfk_mapping k ON k.gfk = h.gfk AND k.heated
    LEFT JOIN emp.emblive e ON e.uuid = h.uuid
    LEFT JOIN emc.param_building p ON p.bldg_uuid = h.uuid
    JOIN core_bldg.cooling_spec_demand s
      ON s.gfk = CASE WHEN EXISTS (SELECT 1 FROM core_bldg.data_center_building dc WHERE dc.uuid = h.uuid) THEN 0 ELSE h.gfk END
     AND s.age_class = core_bldg.f_cooling_age_class(h.baujahr)
    WHERE h.scenario = '2025' AND h.ngf_m2 > 0
      AND (p_uuids IS NULL OR h.uuid = ANY (p_uuids));
END $$;
COMMENT ON FUNCTION core_bldg.f_building_demand(text, int, text[], numeric, text, text[]) IS
  'Wärme- und Kältebedarf je beheiztem Gebäude in kWh/a für Klimaszenario, Jahr, Maßnahmen und Kühl-Sollwert. '
  'Kälte = NGF × cooling_spec_demand × Klimafaktor × Maßnahmen × Sollwertfaktor (min/std/max). '
  'Wärme = EnergyMap: Heizwärmebedarf (emp.emblive.cons_c2r2) × Klimafaktor + Warmwasser (emc.param_building), × Maßnahmen '
  '(seit 09.12.2026, vorher KWW). Gebäude ohne EnergyMap-Wert haben keine Wärme. Kälte = Platzhalter bis zu den Simulationen.';
COMMENT ON TABLE core_bldg.line_density IS
  'Wärme- und Kälteliniendichten je Hauptnetz-Abschnitt für die Szenarien in core_bldg.line_density_scenario '
  '(berechnet mit core_bldg.f_line_density, neu mit CALL core_bldg.p_refresh_line_density()). Wärme = EnergyMap '
  '(Heizung + Warmwasser), Kälte = Mockup (Annahme).';
CALL core_bldg.p_refresh_line_density();
ANALYZE core_bldg.line_density;
