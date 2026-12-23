-- Zuordnung LoD2-Gebäude -> emc.building.uuid (Brückentabelle, bei mehreren Treffern größte Überlappung)
CREATE TABLE core_bldg.sim_berlin_2024_match AS
SELECT s.gml_id, m.bldg_uuid, m.match_type
FROM core_bldg.sim_berlin_2024_raw s
JOIN LATERAL (SELECT r.bldg_uuid::text AS bldg_uuid, r.match_type FROM emc.relation_bldg_citygml_v2 r
              WHERE r.citygml_gmlid = s.gml_id
              ORDER BY r.relative_intersection DESC NULLS LAST LIMIT 1) m ON true;
ALTER TABLE core_bldg.sim_berlin_2024_match ADD PRIMARY KEY (gml_id);
CREATE INDEX ON core_bldg.sim_berlin_2024_match (bldg_uuid);
ANALYZE core_bldg.sim_berlin_2024_match;
