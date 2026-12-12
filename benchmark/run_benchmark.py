"""Representation benchmark of the BS2027 paper, version 2 (12.12.2026; version 1: run_benchmark_v1.py).

    a  tools + rule:   the chat chooses the tool, the rule (presentation.choose_rule) the representation
    b  no tools:       the model only names a representation for the question ("ungrounded language model")
    c  tools + model:  the model chooses the representation from the question and the shape of the tool result in
                       words (presentation.choose_model, the paper's main method); what is scored is the view that
                       is actually drawn (the rule decides when the wish cannot be drawn, logged as fallback)
    d  fixed:          map + table for every answer (presentation.choose_map_table), from the same tool result as a

Changes from version 1: prompt version 2 for b and c (presentation.MODEL_SYSTEM_PROMPT, the same as the live chat
with chooser "model"), placeholders in the questions replaced by real places (questions50.json, original in
questions50_v1.json), 3 repetitions, bar charts of many groups show the largest 15 instead of a table, value +
cross-check as two bars, nearest cooling network when none lies within the radius.

Run on the VPS from /opt/enpageo-backend with its venv, in the background:
    nohup venv/bin/python benchmark/run_benchmark.py > benchmark/results/<date>_run.log 2>&1 &
One JSON line per question x model x repetition in benchmark/results/<date>_benchmark.jsonl.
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

from app.agent.chat import OLLAMA_BASE_URL, OLLAMA_CLIENT_CERT, OLLAMA_CLIENT_KEY, ask_view
from app.agent.frames import shape
from app.agent.presentation import choose_map_table, choose_model, describe_frame

MODELS = ["qwen3:30b", "mistral-small3.2:24b", "gpt-oss:20b", "granite3.3:8b", "phi4-mini:3.8b", "llama3.2:3b"]
PRODUCTION = "qwen3:30b"
API = "http://127.0.0.1:8000"
# map view around Neukölln/Kreuzberg; "marked area": a block in Neukölln (same as version 1)
BBOX = "13.40,52.46,13.45,52.50"
AREA = {"type": "Polygon", "coordinates": [[[13.420, 52.468], [13.435, 52.468], [13.435, 52.478], [13.420, 52.478], [13.420, 52.468]]]}


def frame_summary(fr):
    if not fr:
        return None
    s = shape(fr)
    return {"kind": s["kind"], "rows": s["row_count"], "total": s["total"], "has_geometry": s["has_geometry"],
            "hierarchy_depth": s["hierarchy_depth"],
            "fields": [{"name": f["name"], "type": f["type"]} for f in fr.get("fields", [])]}


def short(v):
    return {"main": v["type"], "companions": v.get("companions") or []} if v else None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--reps", type=int, default=3)
    ap.add_argument("--models", default=",".join(MODELS))
    ap.add_argument("--questions", default="benchmark/questions50.json")
    ap.add_argument("--only", default="", help="only these question numbers (comma-separated), e.g. for a test")
    ap.add_argument("--out", default="")
    a = ap.parse_args()
    questions = json.load(open(a.questions, encoding="utf-8"))
    only = {x.strip() for x in a.only.split(",") if x.strip()}
    if only:
        questions = [q for q in questions if q["nr"] in only]
    os.makedirs("benchmark/results", exist_ok=True)
    out_path = a.out or f"benchmark/results/{dt.date.today().isoformat()}_benchmark_v2.jsonl"
    out = open(out_path, "a", encoding="utf-8")
    ollama = httpx.Client(cert=(OLLAMA_CLIENT_CERT, OLLAMA_CLIENT_KEY), timeout=420.0)
    api = httpx.Client(timeout=420.0)
    print(json.dumps({"start": dt.datetime.now().isoformat(), "out": out_path, "questions": len(questions),
                      "models": a.models, "reps": a.reps}), flush=True)
    for model in a.models.split(","):
        for rep in range(1, a.reps + 1):
            for q in questions:
                row = {"nr": q["nr"], "model": model, "rep": rep, "version": 2,
                       "time": dt.datetime.now().isoformat(timespec="seconds")}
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
                row["d_view"] = short(choose_map_table(fr)) if fr else None
                # b: question only, no tools
                row["b_view"] = ask_view(q["question"], None, model)
                # c: question + shape of the tool result in words; scored is the view that is drawn
                if fr:
                    row["shape_text"] = describe_frame(fr)
                    wish = ask_view(q["question"], row["shape_text"], model)
                    v = choose_model(fr, wish)
                    row["c_view"] = {**short(v), "wish": wish, "fallback": v["fallback"]}
                else:
                    row["c_view"] = None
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
