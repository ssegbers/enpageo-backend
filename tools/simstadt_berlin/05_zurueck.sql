-- Rückweg zu den Kennwerten. Vorher tools/kaeltenetz/waerme_energymap.sql NICHT nötig: die Funktion liest
-- cooling_base_building, das danach wieder die Kennwerte enthält.
BEGIN;
SET LOCAL lock_timeout = '10s';
ALTER TABLE core_bldg.cooling_base_building RENAME TO cooling_base_building_neu;
ALTER TABLE core_bldg.cooling_base_building_kennwert RENAME TO cooling_base_building;
DROP VIEW core_bldg.v_cooling_simulated;
ALTER VIEW core_bldg.v_cooling_simulated_fallstudie_2025 RENAME TO v_cooling_simulated;
DELETE FROM core_bldg.usage_cooling_profile;
INSERT INTO core_bldg.usage_cooling_profile SELECT * FROM core_bldg.usage_cooling_profile_kennwert;
DROP TABLE core_bldg.usage_cooling_profile_kennwert;
DELETE FROM core_bldg.line_density;
INSERT INTO core_bldg.line_density SELECT * FROM core_bldg.line_density_kennwert;
DROP TABLE core_bldg.line_density_kennwert;
COMMIT;
