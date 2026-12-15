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

## Energieverbrauch bezirklicher Gebäude (`load_bezirke_energie.py`)

Die Bezirksämter veröffentlichen nach EWG Bln die Verbräuche ihrer Gebäude, meist als PDF, manchmal als CSV oder
Excel. Das Skript findet die Bezirksseiten über die Senatsübersicht „Energieverbrauchsübersicht öffentlicher
Liegenschaften“ (SenMVKU, mit Link und Jahressummen je Bezirk; Ausweichliste `BEZIRKE` im Skript), sammelt dort die
Verbrauchsdateien ein (Energieberichte, Sanierungsfahrpläne usw. werden übergangen) und liest PDF, CSV, XLSX und XLS
gleich: Kopfzeile suchen, Spalten an ihrer Beschriftung erkennen (Adresse, Name, PLZ, Wärmeart, Wärme/Fernwärme/
Gas/Öl/Strom/Gesamt, Jahr, kWh/MWh, „witterungsbereinigt“), Mehrjahrestabellen in Jahre aufteilen. Je Jahr gewinnt
ein Dokument (maschinenlesbar vor PDF, dann das neuere). Downloads: `_cache_bezirke_energie/` (nicht im Git).

```
python tools/geodaten_berlin/load_bezirke_energie.py --bezirk pankow,charlottenburg-wilmersdorf   # lokale DB
python tools/geodaten_berlin/load_bezirke_energie.py --bezirk charlottenburg-wilmersdorf --vps    # VPS (SSH-Tunnel)
python tools/geodaten_berlin/load_bezirke_energie.py --alle --nur-dateien                         # nur lesen + Bericht
```

Der Bericht zeigt je Dokument Jahre, verwendete Jahre, Zeilen und Status und am Ende den Abgleich mit den
Jahressummen der Senatsübersicht. Ein neuer Bezirk ist fertig, wenn alle Verbrauchsdokumente `ok` sind und der
Abgleich passt; sonst `EXTRA_DOCS` (fehlende/falsch verlinkte Dateien), `SHEETS` (Excel-Blätter) oder die
Spaltenerkennung (`column_role`) anpassen.

| Tabelle (`core_bldg.`) | Inhalt |
|---|---|
| `district_energy_source` | je Dokument: Format, Jahre, verwendete Jahre, Zeilen, Status |
| `district_energy_site_year` | Bezirk × Einrichtung/Zählerstelle × Jahr: Wärme, Fernwärme, Gas, Öl, Strom, Gesamt (kWh/a), Wärmeart, PLZ, Kommentar |
| `district_energy_address_building` | Adresse → `emc.building.uuid` (über `emc.address` im selben Bezirk), Spalte `method` |
| `district_energy_meter_year` | Zähler × Jahr mit Kosten und CO2-Faktor (bisher nur Pankow, EWS-Datenblätter 2021–2023) |
| `district_energy_building_master` | Gebäude-Stammdaten (bisher nur Pankow) |
| `district_energy_total_senate` | Jahressummen je Bezirk laut Senatsübersicht (Wärme witterungsbereinigt, Strom) |

| `district_energy_consumption_ensemble` | Verbrauch je Ensemble × Jahr × Energieträger in kWh/a, Aufbau wie `emc.consumption_ensemble` (+ `district`, `n_source_rows`, `source`, `source_url`, `created_on`) |
| `district_energy_relation_bldg_ens` | `ens_id` ↔ `bldg_uuid`, Aufbau wie `emc.relation_bldg_ens` (+ `district`, `addresses`, `match_methods`, `source`, `created_on`) |

**Ensembles:** alle Adressen und Gebäude, die über die Adresszuordnung zusammenhängen (eine Adresse mit mehreren
Gebäuden, ein Gebäude unter mehreren Adress-Schreibweisen). `ens_id` = amtliche Bezirksnummer × 100000 + laufende
Nummer (z. B. Pankow 300001 ff.), keine Überschneidung mit `emc.ens_id`. Die IDs werden bei jedem Lauf neu vergeben,
nicht dauerhaft speichern. `energy_type` wie emc: `dh`, `gas`, `oil`, `elec`, `hp` (Strom für Wärme), dazu `heat`
(Wärme mit unbekanntem/gemischtem Träger). Beide Tabellen werden nach jedem Import über alle Bezirke neu gebildet,
einzeln mit `--nur-ensembles` (lokal oder mit `--vps`).

Ein Lauf ersetzt nur die Zeilen der geladenen Bezirke. Die VPS-DB hat kein `emc.address`; mit `--vps` läuft die
Adresszuordnung deshalb gegen die lokale DB (gleiche Gebäude-IDs).

Stand 02.12.2026: alle 12 Bezirke geladen (lokal und VPS), zusammen rund 14.600 Zeilen. Stand je Bezirk, Abgleich
mit der Senatsübersicht und offene Punkte: [PRUEFNOTIZEN_bezirke_energie.md](PRUEFNOTIZEN_bezirke_energie.md).

Lesetechnik PDF: je Seite die Lesart mit den meisten Messwerten – Tabelle mit Linien, bei zerstückelten Tabellen
Spaltengrenzen der Kopfzeilen-Seite mit textbasierten Zeilen (Mitte), sonst reine Textausrichtung (Treptow-Köpenick
ab 2023). Kopfzeilen über bis zu 4 Zeilen inkl. verbundener Zellen (PDF: None, CSV/Excel: leer).

Grenzen:
* Wärme ist so übernommen, wie der Bezirk sie veröffentlicht; ob witterungsbereinigt, steht nur fest, wenn die
  Kopfzeile es sagt (`heat_weather_corrected`). Die Senatssummen heißen „witterungsbereinigt“, stimmen aber mit den
  Bezirkszahlen überein, die das nicht ausweisen.
* Wärme wird nur dann aus Fernwärme+Gas+Öl summiert, wenn das Dokument keine eigene Wärmespalte hat (Pankow 2021
  hat drei Zeilen mit Fernwärme/Gas, aber leerer Wärmespalte; die Senatssumme folgt der Wärmespalte).
* Pankow: Gesamtspalte 2021 zählt die Wärme doppelt (`total_kwh` ist selbst gerechnet, Original in
  `total_kwh_reported`); 2019/2020 liegen unter `20210915_veroeffentlichung_*.pdf` (Seite verlinkt ins Intranet),
  XLSX nur über daten.berlin.de verlinkt (Bot-Schutz) → beides in `EXTRA_DOCS`. Nettogrundfläche in den
  EWS-Datenblättern fast immer 0.
* Charlottenburg-Wilmersdorf: 2023 nur Strom/Gas/Fernwärme ohne Wärmeart; 2017 liegt auf der Immobilien-Seite.
* Mehrere Zeilen je Adresse = mehrere Zähler; eine Adresse kann mehrere Gebäude versorgen. Hausnummern mit `y`/`z`
  und Nummern ≥ 8000 sind Zählerstandorte (Beleuchtung, Brunnen, Märkte) und bekommen bewusst kein Gebäude.
  Zugeordnet sind 96–99 % der kWh.
