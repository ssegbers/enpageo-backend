"""Benchmark, Darstellungswahl Version 2 (12.12.2026): b und c mit überarbeitetem Prompt neu fragen.

Die Werkzeuge laufen NICHT neu: c bekommt die gespeicherte Ergebnisform aus dem Lauf vom 29.11.2026
(benchmark/results/2026-11-29_benchmark.jsonl), b nur die Frage. Damit ändert sich nur die Darstellungswahl.

Änderungen gegenüber Version 1 (run_benchmark.ask_view), alle allgemein, nicht fragespezifisch:
  1. Systembeschreibung: Karte ist immer sichtbar, Objekte mit Lage lassen sich darauf zeigen, Antwortfeld
     für Diagramm/Kennzahl/Tabelle; je Darstellung, wofür sie gut ist.
  2. Ergebnisform in Worten statt als JSON; technische Felder (IDs, Rang) weggelassen; Hinweis, dass ein
     Balkendiagramm bei vielen Gruppen die 15 größten zeigt.
b und c bekommen dieselbe Systembeschreibung, damit der Vergleich fair bleibt.

Auf dem VPS aus /opt/enpageo-backend:
    nohup venv/bin/python benchmark/rerun_choosers_v2.py > benchmark/results/2026-12-12_v2.log 2>&1 &
"""
import argparse
import json
import sys
import time

sys.path.insert(0, ".")
from dotenv import load_dotenv

load_dotenv(".env")
import httpx

from app.agent.chat import OLLAMA_BASE_URL, OLLAMA_CLIENT_CERT, OLLAMA_CLIENT_KEY

PRODUCTION = "qwen3:30b"
VIEWS = ["map", "bar", "line", "sunburst", "table", "kpi", "text"]

SYSTEM = """Du entscheidest, wie die Antwort eines Kälte- und Wärmekatasters für Berlin gezeigt wird.
Die Oberfläche: Eine Karte von Berlin ist immer sichtbar. Daneben steht der Chat mit einem Antwortfeld, in dem ein
Diagramm, eine Kennzahl oder eine Tabelle erscheinen kann. Ergebnisse mit Lage (Gebäude, Kälteanlagen, Flächen,
Gebiete) können auf der Karte markiert oder eingefärbt werden.

Mögliche Darstellungen und wofür sie gut sind:
- map (Karte): wenn wichtig ist, WO etwas liegt oder wie es räumlich verteilt ist – Gebäude oder Anlagen finden,
  Schwerpunkte, Gebiete. Auch wenn Gebäude nach einem Wert sortiert sind, zeigt die Karte, wo sie liegen.
- bar (Balkendiagramm): Werte mehrerer Kategorien, Gruppen oder Varianten vergleichen (z. B. Gebäudearten,
  Bezirke, Maßnahmen, Szenarien). Bei vielen Gruppen zeigt es die 15 größten, der Rest wird zusammengefasst.
- line (Liniendiagramm): wie sich ein Wert über die Zeit entwickelt, wenn nach dem Verlauf gefragt ist.
- sunburst (Anteile): wie sich ein Ganzes aus Teilen zusammensetzt.
- table (Tabelle): viele genaue Werte zum Nachschlagen; meist als Begleitung zu einer anderen Darstellung.
- kpi (Kennzahl): die Frage zielt auf eine einzelne Größe (wie viel, wie hoch, wie viele). Liegen dazu weitere
  Werte vor, kommen sie als Begleitung.
- text (kurzer Text): wenn es kein Ergebnis gibt, Daten fehlen oder eine Erklärung bzw. Empfehlung gefragt ist.

Wähle die Hauptdarstellung, mit der die Frage am besten beantwortet wird, und höchstens zwei Begleitdarstellungen.
Antworte nur mit JSON: {"main": "<Darstellung>", "companions": [<Darstellungen>]}."""

KIND = {"features": "einzelne Objekte", "aggregate": "zusammengefasste Werte", "series": "Zeitreihe",
        "none": "kein Ergebnis"}


def describe(fr: dict) -> str:
    """Ergebnisform in Worten, ohne Werte, ohne technische Felder."""
    if fr["kind"] == "none":
        return "Kein Ergebnis: die benötigten Daten fehlen im Kataster."
    if not fr["rows"]:
        return "Das Werkzeug hat gesucht, aber nichts gefunden (0 Treffer)."
    fields = [f for f in fr["fields"] if f["type"] != "id" and f["name"] != "rank"]
    groups = [f["name"] for f in fields if f["type"] in ("nominal", "ordinal")]
    values = [f["name"] for f in fields if f["type"] == "quantitative"]
    time_ = [f["name"] for f in fields if f["type"] == "temporal"]
    if fr["kind"] == "features":
        s = f"{fr['total']} einzelne Objekte gefunden ({fr['rows']} übergeben)"
        s += ", mit Lage (auf der Karte darstellbar)." if fr["has_geometry"] else ", ohne Lage."
    elif fr["kind"] == "series":
        s = f"Zeitreihe mit {fr['rows']} Punkten" + (f" (Zeitachse: {', '.join(time_)})" if time_ else "") + "."
    elif fr["rows"] == 1:
        s = "Ein einzelner zusammengefasster Wert (keine Gruppen)."
    else:
        s = f"Zusammengefasste Werte für {fr['rows']} Gruppen" + (f" nach {', '.join(groups[:2])}" if groups else "")
        s += " in zwei Ebenen." if fr["hierarchy_depth"] >= 2 else "."
    if values:
        s += f" Werte: {', '.join(values[:6])}."
    if fr["kind"] == "features" and groups:
        s += f" Merkmale: {', '.join(groups[:5])}."
    return s


def ask(client, model, question, shape_text=None):
    user = f"Frage: {question}"
    if shape_text:
        user += f"\nDas Werkzeug hat bereits ein Ergebnis geliefert. Seine Form (ohne Werte): {shape_text}"
    body = {"model": model, "stream": False, "format": "json", "options": {"temperature": 0},
            "messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}]}
    t0 = time.time()
    r = client.post(f"{OLLAMA_BASE_URL}/api/chat", json=body)
    out = {"seconds": round(time.time() - t0, 1), "status": r.status_code}
    if r.status_code != 200:
        return {**out, "main": None, "companions": [], "error": r.text[:200]}
    raw = (r.json().get("message") or {}).get("content") or ""
    try:
        d = json.loads(raw)
        main = str(d.get("main", "")).strip().lower()
        comp = [str(x).strip().lower() for x in (d.get("companions") or []) if str(x).strip().lower() in VIEWS]
        return {**out, "main": main if main in VIEWS else None, "companions": comp, "raw": raw[:200]}
    except Exception:  # noqa: BLE001
        return {**out, "main": None, "companions": [], "raw": raw[:200]}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", default="benchmark/results/2026-11-29_benchmark.jsonl")
    ap.add_argument("--out", default="benchmark/results/2026-12-12_choosers_v2.jsonl")
    ap.add_argument("--models", default="qwen3:30b,mistral-small3.2:24b,gpt-oss:20b,llama3.2:3b")
    ap.add_argument("--questions", default="", help="nur diese Nummern (Komma), zum Test")
    a = ap.parse_args()
    questions = {q["nr"]: q["question"] for q in json.load(open("benchmark/questions50.json", encoding="utf-8"))}
    only = {x.strip() for x in a.questions.split(",") if x.strip()}
    rows = [json.loads(l) for l in open(a.run, encoding="utf-8")]
    client = httpx.Client(cert=(OLLAMA_CLIENT_CERT, OLLAMA_CLIENT_KEY), timeout=420.0)
    out = open(a.out, "a", encoding="utf-8")
    for model in a.models.split(","):
        for r in rows:
            if r["model"] != model or (only and r["nr"] not in only):
                continue
            rec = {"nr": r["nr"], "model": model, "rep": r["rep"]}
            rec["b_view"] = ask(client, model, questions[r["nr"]])
            if r.get("frame"):
                rec["shape_text"] = describe(r["frame"])
                rec["c_view"] = ask(client, model, questions[r["nr"]], rec["shape_text"])
            out.write(json.dumps(rec, ensure_ascii=False) + "\n"); out.flush()
            print(json.dumps({k: rec[k] for k in ("nr", "model", "rep")} | {
                "b": rec["b_view"].get("main"), "c": (rec.get("c_view") or {}).get("main")}, ensure_ascii=False),
                flush=True)
        if model != PRODUCTION:  # Grafikspeicher für das Produktivmodell freigeben
            client.post(f"{OLLAMA_BASE_URL}/api/generate", json={"model": model, "keep_alive": 0})


if __name__ == "__main__":
    main()
