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

- **Gemessen oder witterungsbereinigt.** Nennt eine Quelle beides (z. B. Mitte), steht die gemessene Wärme in
  `heat_kwh` und die bereinigte in `heat_weather_corrected_kwh`. Nennt sie nur die bereinigte (Lichtenberg, Spandau,
  Steglitz-Zehlendorf, Neukölln, Tempelhof-Schöneberg, Reinickendorf, Friedrichshain-Kreuzberg, Marzahn-H. ab 2021),
  steht diese in beiden Spalten. Für Vergleiche zwischen Bezirken also `heat_weather_corrected_kwh` nehmen, wo gefüllt.
- **Wärmepumpenstrom getrennt.** "Strom für die Wärmebereitstellung" (Spandau, Lichtenberg) steht in
  `electricity_for_heat_kwh` und nicht in `electricity_kwh`/`total_kwh`. Unklar, ob der Bezirk ihn im
  Stromverbrauch schon mitzählt.
- **Nicht übernommen:** PV-Ertrag/Eigenverbrauch, Prozessenergie und Außenanlagen (Treptow-Köpenick), Mittelwerte,
  spezifische Werte, CO2, Kosten.
- **Unterobjekte ohne Adresse** (Treptow-Köpenick) haben die Adresse der Zeile darüber übernommen.

## Ensemble-Tabellen (06.12.2026)

- `ens_id` wird bei jedem Lauf neu vergeben (stabil, solange sich die Daten nicht ändern). Nicht als dauerhafte ID
  in andere Tabellen übernehmen, sondern über `bldg_uuid` verknüpfen.
- Pankow: Wärme je Ensemble liegt 2022 um 0,18 GWh über der Spalte "Wärme" der Quelle, weil die Ensemble-Tabelle
  Fernwärme/Gas zählt, auch wo Pankow die Wärmespalte leer lässt (siehe Pankow unten).
- Wärme ohne eindeutigen Träger heißt `heat` (z. B. "Fernwärme, Gas", "Wärmepumpe", BHKW); die Zuordnung zu
  `dh`/`gas`/`oil` kommt aus der Spalte Wärmeart, wo die Quelle keine Trägerspalten hat.
- 59 Ensembles ohne Verbrauch: Adressen nur aus Pankows Stammdaten/Zählerlisten.
- Verbrauch an Adressen ohne Gebäude (Beleuchtung, Brunnen, Märkte) ist in den Ensemble-Tabellen nicht enthalten,
  nur in `district_energy_site_year`.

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
