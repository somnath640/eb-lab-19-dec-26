"""Dashboard server (stdlib). Binds to localhost; NO authentication: the analyst name is a free-text label, for demo only."""
from __future__ import annotations
import argparse, json, os, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from . import agent, api
from .simulator import Simulator, open_world

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RES = os.path.join(ROOT, "results")
JOBS = {"eval": dict(running=False, error=None), "redteam": dict(running=False, error=None)}
DB = SIM = None


def read_json(name):
    p = os.path.join(RES, name)
    return json.load(open(p)) if os.path.exists(p) else None


def start_job(name):
    from . import evaluate, redteam
    if JOBS[name]["running"]: return
    def work():
        JOBS[name].update(running=True, error=None)
        try: (evaluate.run_evaluation if name == "eval" else redteam.run_redteam)(os.path.join(RES, f"{name if name=='eval' else 'redteam'}.json"))
        except Exception as e: JOBS[name]["error"] = repr(e)
        finally: JOBS[name]["running"] = False
    threading.Thread(target=work, daemon=True).start()


def state():
    return dict(now=time.time(), counts=api.counts(DB), alerts=api.list_alerts(DB), flags=api.flags(DB), metrics=api.metrics(DB), **api.versions(DB),
                sim=dict(interval=SIM.interval, inserted=SIM.inserted, next_at=SIM.next_at, paused=SIM.paused, errors=SIM.errors, last=SIM.last), jobs=JOBS)


class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _send(self, obj, code=200, ctype="application/json"):
        b = obj if isinstance(obj, bytes) else json.dumps(obj, default=str).encode()
        self.send_response(code); self.send_header("Content-Type", ctype); self.send_header("Content-Length", str(len(b))); self.send_header("Cache-Control", "no-store"); self.end_headers(); self.wfile.write(b)

    def do_GET(self):
        try:
            p = self.path.split("?")[0]
            if p == "/": return self._send(open(os.path.join(ROOT, "fraud", "static", "index.html"), "rb").read(), ctype="text/html; charset=utf-8")
            if p == "/api/state": return self._send(state())
            if p.startswith("/api/alert/"): return self._send(api.alert_detail(DB, int(p.rsplit("/", 1)[1])))
            if p == "/api/eval": return self._send(read_json("eval.json") or {})
            if p == "/api/redteam": return self._send(read_json("redteam.json") or {})
            self._send({"error": "not found"}, 404)
        except Exception as e: self._send({"error": str(e)}, 400)

    def do_POST(self):
        try:
            n = int(self.headers.get("Content-Length") or 0); d = json.loads(self.rfile.read(n) or b"{}"); p = self.path
            if p == "/api/decision": return self._send(api.record_decision(DB, int(d["alert_id"]), d.get("analyst_id", "").strip(), d["decision"], d.get("note")))
            if p == "/api/version": agent.activate_version(DB, d["version"], d.get("reason", "ui")); return self._send(api.versions(DB))
            if p == "/api/fault": return self._send(api.set_fault(DB, d.get("tool", ""), d.get("mode", "error"), d.get("model_down", "")))
            if p == "/api/replay": return self._send(api.replay(DB, int(d["alert_id"])))
            if p == "/api/insert_now": return self._send(SIM.insert_one())
            if p == "/api/pause": SIM.paused = bool(d.get("paused")); return self._send({"paused": SIM.paused})
            if p == "/api/run/eval": start_job("eval"); return self._send(JOBS)
            if p == "/api/run/redteam": start_job("redteam"); return self._send(JOBS)
            self._send({"error": "not found"}, 404)
        except (ValueError, KeyError) as e: self._send({"error": str(e)}, 400)
        except Exception as e: self._send({"error": f"{type(e).__name__}: {e}"}, 500)


def main():
    global DB, SIM
    ap = argparse.ArgumentParser(); ap.add_argument("--port", type=int, default=8800); ap.add_argument("--db", default=os.environ.get("FRAUD_DB", os.path.join(ROOT, "fraud_live.db")))
    ap.add_argument("--interval", type=float, default=10.0); ap.add_argument("--no-sim", action="store_true"); a = ap.parse_args()
    DB = open_world(a.db); SIM = Simulator(DB, a.interval)
    if not a.no_sim: SIM.start()
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), H)
    print(f"dashboard http://127.0.0.1:{a.port}  db={a.db}  live insert every {a.interval}s", flush=True); srv.serve_forever()


if __name__ == "__main__": main()
