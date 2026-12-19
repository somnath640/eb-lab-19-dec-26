"""Live feed: every INTERVAL seconds insert a synthetic transaction + fraud alert, run the agent on it (-> brief row + tool-call rows),
and occasionally add a benign case note. Standalone: python -m fraud.simulator"""
from __future__ import annotations
import os, random, threading, time, traceback
from .db import DB, make_alert, pick_archetype, build_world, now
from . import agent


class Simulator:
    def __init__(self, db: DB, interval=10.0, seed=None):
        self.db, self.interval = db, interval; self.rng = random.Random(seed)
        self.inserted = 0; self.last = None; self.next_at = None; self.paused = False; self.errors = 0
        self._stop = threading.Event(); self._t = None; self._lock = threading.Lock()

    def insert_one(self):
        with self._lock:
            kind = pick_archetype(self.rng); aid = make_alert(self.db, self.rng, kind)
            self.db.run("INSERT INTO sim_events(kind,ref,ts) VALUES('alert',?,?)", (str(aid), now()))
            self.inserted += 1
            if self.inserted % 3 == 0:  # also a routine, benign case note on a random customer
                c = self.rng.choice(self.db.all("SELECT id FROM customers LIMIT 600"))["id"]
                nid = self.db.run("INSERT INTO case_notes(customer_id,note,author,ts) VALUES(?,?,?,?)", (c, "Routine contact: customer asked about statement.", "analyst_demo", now()))
                self.db.run("INSERT INTO sim_events(kind,ref,ts) VALUES('case_note',?,?)", (str(nid), now()))
            b = agent.investigate(self.db, aid, purpose="live")
            self.last = dict(alert_id=aid, archetype_hidden=True, recommendation=b["recommendation"], version=b["version"], ts=now())
            return self.last

    def _loop(self):
        nxt = time.monotonic()
        while not self._stop.is_set():
            self.next_at = time.time() + max(0, nxt - time.monotonic())
            if self._stop.wait(max(0, nxt - time.monotonic())): break
            nxt += self.interval
            if self.paused: continue
            try: self.insert_one()
            except Exception: self.errors += 1; traceback.print_exc()

    def start(self):
        self._t = threading.Thread(target=self._loop, daemon=True); self._t.start(); return self

    def stop(self): self._stop.set()


def open_world(path, customers=600):
    fresh = not os.path.exists(path); db = DB(path)
    if fresh or not db.one("SELECT 1 FROM customers LIMIT 1"): build_world(db, seed=7, n_customers=customers, n_merchants=40)
    return db


if __name__ == "__main__":
    import sys
    db = open_world(os.environ.get("FRAUD_DB", "fraud_live.db")); s = Simulator(db, float(os.environ.get("INTERVAL", 10))).start()
    print("simulating; Ctrl-C to stop"); 
    try:
        while True:
            time.sleep(10); print(now(), "inserted", s.inserted, s.last)
    except KeyboardInterrupt: pass
