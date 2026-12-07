# Prüfnotizen: Energieverbrauch bezirklicher Gebäude

Gesammelte Punkte zum Nachprüfen oder Entscheiden beim Laden der Bezirksdaten (`load_bezirke_energie.py`).
Neueste Einträge unten je Abschnitt.

## Allgemein (alle Bezirke)

- **Strich "-" wird als 0 gelesen.** Beispiel Pankow 2018, Am Bürgerpark 24: Strom "-" mit Kommentar "Strom wird
  nachgereicht" → steht als 0 kWh in der Tabelle. Ein Strich kann also auch "fehlt" bedeuten. Entscheiden: "-" als
  0 lassen oder als leer (NULL) speichern?
- **Witterungsbereinigung unklar.** Die Senatsübersicht nennt ihre Wärmesummen "witterungsbereinigt", sie stimmen aber
  exakt mit Bezirkszahlen überein, die das nicht ausweisen (Pankow 2021–2023, CW 2021–2022). Entweder sind die
  Bezirkszahlen bereits bereinigt oder die Senatsangabe stimmt nicht. Ggf. bei SenMVKU/den Bezirken nachfragen.
- **Gesamtspalte selbst gerechnet.** `total_kwh` = Wärme + Strom; die veröffentlichte Gesamtspalte steht in
  `total_kwh_reported`, Abweichungen in `total_reported_deviates`.

- **Gemessen oder witterungsbereinigt (korrigiert 07.12.2026).** `heat_kwh` enthält nur gemessene Wärme,
  `heat_weather_corrected_kwh` nur witterungsbereinigte. Nennt eine Quelle nur die bereinigte (Lichtenberg, Spandau,
  Steglitz-Zehlendorf, Neukölln, Tempelhof-Schöneberg, Reinickendorf, Friedrichshain-Kreuzberg, Marzahn-H. ab 2021),
  ist `heat_kwh` leer. Summen getrennt: `total_kwh` (gemessen) und `total_weather_corrected_kwh` (bereinigt), nie
  gemischt. Für Vergleiche zwischen Bezirken `heat_weather_corrected_kwh` nehmen, wo gefüllt.
- **Wärmepumpenstrom getrennt.** "Strom für die Wärmebereitstellung" (Spandau, Lichtenberg) steht in
  `electricity_for_heat_kwh` und nicht in `electricity_kwh`/`total_kwh`. Unklar, ob der Bezirk ihn im
  Stromverbrauch schon mitzählt.
- **Nicht übernommen:** PV-Ertrag/Eigenverbrauch, Prozessenergie und Außenanlagen (Treptow-Köpenick), Mittelwerte,
  spezifische Werte, CO2, Kosten.
- **Unterobjekte ohne Adresse** (Treptow-Köpenick) haben die Adresse der Zeile darüber übernommen.

## Ensemble-Tabellen (Stand 06.12.2026)

- Zwei Ebenen, nichts doppelt: `district_energy_site_year` = Rohimport, jede veröffentlichte Zeile 1:1 (auch Zeilen
  ohne Gebäude oder mit 0). `district_energy_consumption_ensemble` = daraus abgeleitet, nur Zeilen mit Gebäude und
  Verbrauch > 0, je Ensemble zusammengefasst. Für Auswertungen eine der beiden nehmen, nie beide addieren.
- `ens_id` wird bei jedem Lauf neu vergeben (stabil, solange sich die Daten nicht ändern). Über `bldg_uuid` verknüpfen.
- **Pankow 2022, Münchehagenstr. 43:** Quelle nennt Wärmeart "Gas und Fernwärme", Fernwärme 113.040 kWh, Gas
  145.422 kWh, Spalte "Wärme" aber nur 113.040 kWh. Ensemble-Tabelle zählt beide Träger (258.462 kWh), die
  Senatssumme folgt der Wärmespalte. Gas nur 2022 – Provisorium oder Fehler in der Quelle? Ebenso 2022: Storkower
  Str. 139 e (Gas 33.118, Wärme 0) und Mendelssohnstr. 10 (Gas 77, Wärme 0).
- Wärme ohne eindeutigen Träger heißt `heat` (z. B. "Fernwärme, Gas", Wärmepumpe, BHKW).
- **Zuordnung über Lage oder Namen (seit 06.12.2026)**, wenn die Adresse in `emc.address` nicht gefunden wird
  (`method` in `district_energy_address_building`):
  - `lage`: Straße + Hausnummer aus `emc.building.namlag` (Gebäude ohne Eintrag in der Adresstabelle).
  - `name`: Name der Einrichtung = `emc.building.nam`, Gebäude an derselben Straße.
  - `name_naehe`: Name exakt gleich, Gebäude an anderer Straße, aber höchstens 300 m von der genannten Straße.
    **Bitte prüfen**, ob es wirklich derselbe Standort ist: Rathaus Schöneberg (John-F.-Kennedy-Platz -> Am Rathaus 9),
    Carl-Humann-Grundschule (Scherenbergstr. 7 -> Stahlheimer Str. 22), Rosa-Luxemburg-Gymnasium (Borkumstr. 16 ->
    Kissingenstr. 12), Tesla-Schule (Conrad-Blenkle-Str. 52-57 -> Rudi-Arndt-Str.), Adam-Ries-Schule (Gensinger
    Str. 120 -> Alt-Friedrichsfelde 66), Charlotte-Salomon-Grundschule (Kreuzbergstr. 16 -> Großbeerenstr. 40),
    Kiekemal-Grundschule (Lehnitzstr. 138 -> Bütower Str. 16A), Gutshaus Steglitz (Wrangelstr. 1 -> Schloßstr. 48),
    Thomas-Dehler-Bibliothek (Apostel-Paulus-Str. 10 -> Martin-Luther-Str.), Gartenarbeitsschule Sachsendamm
    (-> Matthäifriedhofsweg 15).
  - Nicht über Namen: Zählerstandorte (y/z, Nummer ≥ 8000), Gebäudenamen, die im Bezirk mehr als dreimal vorkommen
    ("Jugendfreizeitstätte"), Filiale/Neubau/Container auf ein Hauptgebäude.
- **Adresszerlegung korrigiert:** "Straße des 17. Juni 31" las 17 als Hausnummer (12 falsche Gebäude in Mitte),
  "Straße 3 Nr. 21" las 3 als Hausnummer (Lichtenberg, Pankow).
- **Manuell zugeordnet (ADDRESS_OVERRIDES im Skript, von Steffi bestätigt 07.12.2026):** Stadion Rehberge
  ("VolksparkRehberge") -> Afrikanische Str. 45; Rennbahnstr. 45 und 48 -> Stadion Rennbahnstraße 45 (Gebäude zum
  Sportplatz 43 m vom Adresspunkt; ein zweites Sportplatzgebäude liegt 48 m entfernt und ist nicht zugeordnet).
- **Fest zugeordnet (BUILDING_OVERRIDES):** Campus Schöneberger Linse, Tempelhofer Weg 62 (Tempelhof-Schöneberg)
  -> Gebäude DEBE08YYF0001Wlu in Neukölln (von Steffi bestätigt).
- **Nachbarbezirk (`lage_nachbarbezirk`):** Lage eines Gebäudes im Nachbarbezirk nur, wenn es höchstens 300 m von
  derselben Straße im eigenen Bezirk liegt (gleiche Straßennamen gibt es in mehreren Bezirken, z. B. Kastanienallee
  in Pankow und Hellersdorf). Nicht für Beleuchtung, Brunnen, Märkte. **Bitte prüfen:** Röntgen-Schule (Bauphase),
  Wildenbruchstr. 53 (Neukölln) -> Gebäude auf Treptower Seite (DEBE09YYP00001IB).
- **Weiterhin ohne Gebäude** u. a.: Sporthalle Neue Roßstr. 5 (Mitte), Brunnen/Beleuchtung/Märkte.
- Einrichtungen, die der Bezirk mit 0 oder "-" führt (vermietet, über Nachbargebäude versorgt), stehen nur in
  `district_energy_site_year`, nicht in den Ensembles (betraf 53 Ensembles).

## Behobene Lesefehler (06.12.2026)

- Mitte: Fußnotenzeile "1 Auswahl … Veränderung zu VJ: -8.416.401 …" wurde als Verbrauch "diverse Standorte"
  gelesen (2022 −7,6 GWh, 2024 −4,9 GWh). Mitte 2022 stimmt jetzt exakt mit dem Senat.
- Spandau 2010, 2017–2020: Gruppen-Zwischensummen ("Schulen", "Horte", …) wurden mitgezählt, Werte waren doppelt
  (2010: 105 statt 52,6 GWh Wärme). Jetzt = Summenzeile der Quelle.

## Stand je Bezirk (02.12.2026, Abgleich mit der Senatsübersicht 2021–2023)

| Bezirk | Jahre | Abgleich | Offen |
|---|---|---|---|
| Charlottenburg-Wilmersdorf | 2017, 2020–2023 | 2021/22 exakt, 2023 Wärme −3,1 % | 2018/2019 (nur Energieberichte) |
| Friedrichshain-Kreuzberg | 2017–2019 | – (Senat hat 2022/23, Bezirk veröffentlicht nichts Neueres) | **2020 ff. beim Bezirk erfragen** |
| Lichtenberg | 2017, 2020–2025 | 2021 exakt, sonst Wärme −0,7…+2,6 %, Strom −1,3…+4,4 % | **2018/2019: PDF mit kaputter Schriftkodierung → nur per OCR** |
| Marzahn-Hellersdorf | 2017–2023 | −3,6…+4,0 % | **2024: Link zeigt ins Intranet**; 2023 > 2021 im PDF 2023, Senat umgekehrt |
| Mitte | 2021–2024 | 2021 exakt, 2022/23 ±1,3 % (Strom 2022 +5,6 %) | – |
| Neukölln | 2021–2024 | exakt | ältere Jahre nur in Energieberichten |
| Pankow | 2018–2024 | exakt | – |
| Reinickendorf | 2018–2024 | −1,3…−7,6 % | Summenzeile der Excel-Anlage: Strom 2022–2024 identisch, "Bitte prüfen!" und #REF! im Blatt |
| Spandau | 2010, 2017–2023 | 2021/22 exakt, 2023 +0,7 % | – |
| Steglitz-Zehlendorf | 2017–2023 | exakt | – |
| Tempelhof-Schöneberg | 2018–2023 | 2022/23 exakt, 2021 Wärme −3,9 %, Strom −6,8 % | **CSV/PDF 2010–2019 nicht gelesen (anderes Format)** |
| Treptow-Köpenick | 2017–2024 | 2023 exakt, 2021/22 −1…−2 % | – |

Abweichungen von wenigen Prozent kommen meist daher, dass die neuere Veröffentlichung gewinnt (z. B. Lichtenberg
2023 aus dem PDF 2025) und der Senat einen älteren Stand hat.

## Pankow

- Gesamtspalte 2021 zählt die Wärme doppelt (Quelle, PDF und XLSX) – 218 Zeilen betroffen.
- 2021: drei Zeilen mit Fernwärme/Gas, aber leerer Spalte "Wärme" (Buschallee 50, Forchheimer Str. 22,
  Pistoriusstr. 133, zusammen 1,4 GWh). Übernommen wie veröffentlicht (Wärme leer); die Senatssumme rechnet sie auch
  nicht mit. Gehört das Gas zur Wärme?
- Nettogrundfläche in den EWS-Datenblättern bei 310 von 311 Gebäuden 0.
- Links 2019–2021 auf der Bezirksseite zeigen ins Intranet (b-intern.de); 2019/2020 unter anderem Namen gefunden.

## Charlottenburg-Wilmersdorf

- 2023: Wärme 49,2 GWh gegenüber 50,8 GWh in der Senatsübersicht (−3,1 %); Strom exakt. Das PDF 2023 hat nur Strom,
  Gas, Fernwärme (kein Öl, keine Wärmeart). Fehlt Öl oder ist es eine Korrektur?
- 2018 und 2019 fehlen: für diese Jahre gibt es nur Energieberichte mit Anlagen (Seite artikel.1353403). Ob die
  Anlagen Werte je Gebäude enthalten, ist noch nicht geprüft (Anlagen werden vom Skript bisher übergangen).
- 2017 ist ausdrücklich witterungsbereinigt, 2020–2023 sagen nichts dazu.
