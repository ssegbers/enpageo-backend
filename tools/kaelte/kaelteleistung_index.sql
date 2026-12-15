-- Suchverzeichnisse (Indizes) für Schwellenwerte auf Kälteleistung und Kältebedarf (Chat-Regler, 15.12.2026).
-- Die benötigte Kälteleistung eines Szenarios ist Grundwert × Klimafaktor × (Maßnahmenfaktor, falls Maßnahmen
-- greifen) × Sollwertfaktor. Alle Faktoren sind positiv, deshalb kann die Suche ohne eigenen Sollwert erst über den
-- Grundwert vorfiltern (tools.py: _capacity_prefilter) und danach genau rechnen. Die Zahlen ändern sich dadurch nicht.
-- Nur lesend für alle anderen; legt zwei Indizes an, ändert keine Daten. Wiederholbar.
CREATE INDEX IF NOT EXISTS cooling_base_building_kw_base_idx
  ON core_bldg.cooling_base_building ((kwh_std / NULLIF(vlh_mean, 0)));
CREATE INDEX IF NOT EXISTS cooling_base_building_kwh_std_idx
  ON core_bldg.cooling_base_building (kwh_std);
ANALYZE core_bldg.cooling_base_building;
