# Freie Berliner Zusatzdaten für Ask the Map

`load_berlin_extras.py` lädt vier Themen und ordnet sie den Gebäuden in `emc.building` zu (ALKIS-ID `uuid`).

```
python load_berlin_extras.py                      # alles
python load_berlin_extras.py --nur rechenzentren  # einzeln: pv_potenzial, pv_bestand, eigentum, rechenzentren
```

| Thema | Quelle (frei) | Tabellen | Ebene |
|---|---|---|---|
| PV-Potenzial | Solarrechner Berlin, WFS `ua_solarpotenzial_solarrechner:d_photovoltaik_potenzial` (1,48 Mio. Dachflächen, `uid_gebaeude` = ALKIS-ID), DL-DE Zero 2.0 | `core_bldg.pv_potential_building` | Gebäude |
| PV-Bestand | Umweltatlas Solaranlagen, WFS `ua_solaranlagen_pv` (Basis Marktstammdatenregister) | `core_bldg.pv_installation`, `core_bldg.pv_installed_building`, `core_base.pv_small_plz` | Anlagen > 30 kWp und öffentliche Hand je Gebäude, kleine Anlagen nur je PLZ |
| Eigentum | Berliner Landesgrundvermögen, WFS `landesgrundvermoegen` (Bezirks-, Hauptverwaltungen, Liegenschaftsfonds/SILB/SODA) | `core_bldg.state_property_parcel`, `core_bldg.building_ownership` | Gebäude (≥ 50 % der Grundfläche auf landeseigenem Flurstück) |
| Eigentumsstruktur | Eigentumskonzentration Berlin 2025, WFS `eigentumstruktur` | `core_base.ownership_structure_pr` | nur Planungsraum |
| Rechenzentren | OpenStreetMap (Overpass, `telecom`/`building=data_center`, ODbL) und PeeringDB (Facilities Berlin) | `core_bldg.data_center`, `core_bldg.data_center_building` | Gebäude |

## Grenzen

* **Eigentum** betrifft das Grundstück, nicht das Gebäude (z. B. Lauben in Kleingärten auf Bezirksland, Erbbaurecht).
  Bund, Kirchen, landeseigene Gesellschaften (Wohnungsbaugesellschaften, Bäder-Betriebe), Genossenschaften und
  Private sind gebäudegenau nicht öffentlich; dafür gibt es nur die Anteile je Planungsraum.
* **PV-Bestand**: kleine private Anlagen (≤ 30 kWp) veröffentlicht das Marktstammdatenregister ohne Standort.
  Die beiden WFS-Ebenen überschneiden sich; Doppelungen (gleiche Adresse und Leistung) werden entfernt.
* **PV-Potenzial** ist eine Leistung in kWp, kein Ertrag in kWh/a und kein Zeitverlauf.
* **Rechenzentren**: nur kartierte (OSM) bzw. gemeldete (PeeringDB) Standorte, keine Vollständigkeit. Punkte werden
  dem Gebäude zugeordnet, das sie enthält, sonst dem nächsten innerhalb 50 m.
* **Neubau** ist keine eigene Quelle: Baujahr ab 2010 (KWW-Klasse „ab 2010“). Die Baujahre liegen nur als
  blockweise Baualtersklassen vor; die jüngste Klasse liegt um 2013, neuere Gebäude sind oft älter datiert.

## Auf den VPS

Lokal laden, dann die Tabellen per `pg_dump -t ...` übertragen (wie bei `tools/kww`), weil die VPS-DB dieselben
`emc.building`-IDs hat.

## Energieverbrauch bezirklicher Gebäude Pankow (`load_pankow_energie.py`)

Quelle: Bezirksamt Pankow, Facility Management, Veröffentlichung nach EWG Bln
(berlin.de/ba-pankow/.../facility-management/artikel.1124581.php). 2018–2020 nur PDF (2019/2020 liegen unter
`20210915_veroeffentlichung_2019.pdf` / `..._2020_final.pdf`, der Link auf der Seite zeigt ins Intranet b-intern.de),
2021–2024 als XLSX (Open-Data-Portal). Downloads landen in `_cache_pankow_energie/` (nicht im Git).

```
python tools/geodaten_berlin/load_pankow_energie.py              # lokale DB
python tools/geodaten_berlin/load_pankow_energie.py --vps        # VPS-DB über SSH-Tunnel (Alias enpageo-vps)
python tools/geodaten_berlin/load_pankow_energie.py --nur-dateien  # nur laden und prüfen
```

| Tabelle (`core_bldg.`) | Inhalt |
|---|---|
| `pankow_energy_site_year` | Einrichtung/Zählerstelle × Jahr 2018–2024: Wärme, Fernwärme, Gas, Strom, Gesamt (kWh/a), Kommentar (nur PDF) |
| `pankow_energy_meter_year` | Zähler × Jahr 2021–2023 (EWS-Datenblätter, Stand 25.10.2024): Verbrauch, Nettokosten, CO2-Faktor je Energieträger |
| `pankow_energy_building_master` | Gebäude-Stammdaten (Kurzzeichen, Nutzung, BWZK, Nettogrundfläche, Wärmeversorgung) |
| `pankow_energy_address_building` | Adresse → `emc.building.uuid` (über `emc.address`, Bezirk Pankow), Spalte `method` |

Grenzen:
* Fernwärme/Gas getrennt erst ab 2021; 2018–2020 nur „Wärme“ und Strom.
* Die veröffentlichte Gesamtspalte 2021 zählt die Wärme doppelt (Wärme + Fernwärme/Gas + Strom). `total_kwh` ist
  deshalb selbst gerechnet (Wärme + Strom), die Originalspalte steht in `total_kwh_reported`.
* Mehrere Zeilen je Adresse = mehrere Zähler; eine Adresse kann mehrere Gebäude versorgen („Versorgung mehrerer
  Gebäude“). Verbräuche deshalb über die Adresse aufsummieren und nicht auf einzelne Gebäude aufteilen, ohne die
  Fläche zu kennen.
* Hausnummern mit Zusatz `y`/`z` und Nummern ≥ 8000 sind Zählerstandorte (Beleuchtung, Brunnen, Zählersäulen) und
  werden bewusst keinem Gebäude zugeordnet. Etwa 80 % der Adressen (≈ 95 % der kWh) haben ein Gebäude.
* Die EWS-Datenblätter sind in allen vier XLSX-Dateien identisch (2021–2023); für 2024 gibt es nur die Übersicht.
* Die Nettogrundfläche im EWS-Datenblatt ist bei 310 von 311 Gebäuden 0, kWh/m² geht damit nur über eigene Flächen
  (z. B. `emc.building`).
