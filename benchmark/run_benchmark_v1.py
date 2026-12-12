"""Representation benchmark of the BS2027 paper (conditions as promised in the abstract).

    a  tools + rule:   the chat chooses the tool, the rule (presentation.choose_rule) the representation
    b  no tools:       the model only names a representation for the question ("ungrounded language model")
    c  tools + model:  the model chooses the representation from the question and the shape of the tool result
                       ("tool-grounded selection", main method)
    d  fixed:          map + table for every answer (presentation.choose_map_table), from the same tool result as a

Run on the VPS from /opt/enpageo-backend with its venv, e.g. in the background:
    nohup venv/bin/python benchmark/run_benchmark.py --reps 2 > benchmark/results/<date>_run.log 2>&1 &
One JSON line per question x model x repetition in benchmark/results/<date>_benchmark.jsonl (a and d from one chat
call, b and c from one model call each). Scoring against the expert ratings is a separate step.
Models run one after another; every test model is unloaded afterwards so the production model gets the GPU back.
"""
import argparse
import datetime as dt
import json
import os
import sys
import time

sys.path.insert(0, ".")
from dotenv import load_dotenv

load_dotenv(".env")
import httpx

from app.agent.chat import OLLAMA_BASE_URL, OLLAMA_CLIENT_CERT, OLLAMA_CLIENT_KEY
from app.agent.frames import shape
from app.agent.presentation import choose_map_table

MODELS = ["qwen3:30b", "mistral-small3.2:24b", "gpt-oss:20b", "granite3.3:8b", "phi4-mini:3.8b", "llama3.2:3b"]
PRODUCTION = "qwen3:30b"
API = "http://127.0.0.1:8000"
# map view around Neukölln/Kreuzberg; "marked area": a block near Leinestraße (same as run_rule_baseline.py)
BBOX = "13.40,52.46,13.45,52.50"
AREA = {"type": "Polygon", "coordinates": [[[13.420, 52.468], [13.435, 52.468], [13.435, 52.478], [13.420, 52.478], [13.420, 52.468]]]}
VIEWS = ["map", "bar", "line", "sunburst", "table", "kpi", "text"]
VIEW_HELP = ("map = Karte, bar = Balkendiagramm, line = Liniendiagramm, sunburst = Sunburst/Anteile, "
             "table = Tabelle, kpi = einzelne Zahl, text = kurzer Text")


def ask_view(client, model, question, frame_shape=None):
    """One model call that returns the main representation (and companions) as JSON."""
    task = ("Ein Kältekataster für Berlin beantwortet Fragen in natürlicher Sprache. Wähle die Darstellung, in der die "
            f"Antwort auf die Frage am besten verstanden wird. Möglich sind: {VIEW_HELP}.")
    if frame_shape:
        task += (" Das Werkzeug hat bereits ein Ergebnis geliefert; seine Form ist unten beschrieben (nur die Form, "
                 "keine Werte).")
    task += (' Antworte nur mit JSON: {"main": "<eine der Darstellungen>", "companions": [<weitere, höchstens 2>]}.')
    user = f"Frage: {question}" + (f"\nForm des Ergebnisses: {json.dumps(frame_shape, ensure_ascii=False)}" if frame_shape else "")
    body = {"model": model, "stream": False, "format": "json", "options": {"temperature": 0},
            "messages": [{"role": "system", "content": task}, {"role": "user", "content": user}]}
    t0 = time.time()
    r = client.post(f"{OLLAMA_BASE_URL}/api/chat", json=body)
    out = {"seconds": round(time.time() - t0, 1), "status": r.status_code}
    if r.status_code != 200:
        return {**out, "error": r.text[:200]}
    raw = (r.json().get("message") or {}).get("content") or ""
    try:
        d = json.loads(raw)
        main = str(d.get("main", "")).strip().lower()
        comp = [str(x).strip().lower() for x in (d.get("companions") or []) if str(x).strip().lower() in VIEWS]
        return {**out, "main": main if main in VIEWS else None, "companions": comp, "raw": raw[:200]}
    except Exception:  # noqa: BLE001 - an unparsable answer is a result, not a crash
        return {**out, "main": None, "companions": [], "raw": raw[:200]}


def frame_summary(fr):
    if not fr:
        return None
    s = shape(fr)
    return {"kind": s["kind"], "rows": s["row_count"], "total": s["total"], "has_geometry": s["has_geometry"],
            "hierarchy_depth": s["hierarchy_depth"],
            "fields": [{"name": f["name"], "type": f["type"]} for f in fr.get("fields", [])]}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--reps", type=int, default=2)
    ap.add_argument("--models", default=",".join(MODELS))
    ap.add_argument("--questions", default="benchmark/questions50.json")
    ap.add_argument("--limit", type=int, default=0, help="only the first n questions (test run)")
    a = ap.parse_args()
    questions = json.load(open(a.questions, encoding="utf-8"))
    if a.limit:
        questions = questions[: a.limit]
    os.makedirs("benchmark/results", exist_ok=True)
    out_path = f"benchmark/results/{dt.date.today().isoformat()}_benchmark.jsonl"
    out = open(out_path, "a", encoding="utf-8")
    ollama = httpx.Client(cert=(OLLAMA_CLIENT_CERT, OLLAMA_CLIENT_KEY), timeout=420.0)
    api = httpx.Client(timeout=420.0)
    print(json.dumps({"start": dt.datetime.now().isoformat(), "out": out_path, "questions": len(questions),
                      "models": a.models, "reps": a.reps}), flush=True)
    for model in a.models.split(","):
        for rep in range(1, a.reps + 1):
            for q in questions:
                row = {"nr": q["nr"], "model": model, "rep": rep, "time": dt.datetime.now().isoformat(timespec="seconds")}
                # a + d: one chat call (tool chosen by the model, view by the rule); d from the same frame
                t0 = time.time()
                try:
                    r = api.post(f"{API}/api/chat", json={"message": q["question"], "bbox": BBOX,
                                                          "polygon": AREA if q["marked_area"] else None,
                                                          "lang": "de", "chooser": "rule", "model": model})
                    row["a_seconds"] = round(time.time() - t0, 1)
                    row["a_status"] = r.status_code
                    d = r.json() if r.status_code == 200 else {}
                except Exception as e:  # noqa: BLE001
                    row.update(a_seconds=round(time.time() - t0, 1), a_status=None, a_error=str(e)[:200]); d = {}
                fr, view = d.get("frame"), d.get("view") or {}
                row["tool_query"] = (fr or {}).get("query")
                row["frame"] = frame_summary(fr)
                row["a_view"] = {"main": view.get("type"), "companions": view.get("companions")}
                row["a_reply"] = (d.get("reply") or "")[:300]
                row["layer"] = d.get("layer")
                dv = choose_map_table(fr) if fr else None
                row["d_view"] = {"main": dv["type"], "companions": dv.get("companions")} if dv else None
                # b: question only, no tools
                row["b_view"] = ask_view(ollama, model, q["question"])
                # c: question + shape of the tool result
                row["c_view"] = ask_view(ollama, model, q["question"], row["frame"]) if row["frame"] else None
                out.write(json.dumps(row, ensure_ascii=False) + "\n"); out.flush()
                print(json.dumps({k: row.get(k) for k in ("nr", "model", "rep", "a_seconds")} |
                                 {"a": row["a_view"]["main"], "b": (row["b_view"] or {}).get("main"),
                                  "c": (row["c_view"] or {}).get("main")}, ensure_ascii=False), flush=True)
        if model != PRODUCTION:  # give the GPU back to the production model
            try:
                ollama.post(f"{OLLAMA_BASE_URL}/api/generate", json={"model": model, "keep_alive": 0})
            except Exception:  # noqa: BLE001
                pass
    print(json.dumps({"end": dt.datetime.now().isoformat()}), flush=True)


if __name__ == "__main__":
    main()
