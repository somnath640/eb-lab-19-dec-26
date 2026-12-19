"""Shared read/write operations used by both the web UI and the MCP server."""
from __future__ import annotations
import json
from .db import DB, now
from . import agent

LIVE = "purpose='live'"


def latest_brief(db, alert_id, purpose="live"):
    r = db.one("SELECT * FROM briefs WHERE alert_id=? AND purpose=? ORDER BY id DESC LIMIT 1", (alert_id, purpose)); return r


def list_alerts(db, status=None, limit=40):
    rows = db.all(f"""SELECT a.id, a.severity, a.rule_triggered, a.amount, a.country, a.status, a.created_at,
        b.id brief_id, b.version, b.recommendation, b.confidence, b.models, b.used_fallback, b.forced, b.latency_ms, b.cost_usd,
        (SELECT decision FROM decisions d WHERE d.alert_id=a.id) decision
        FROM alerts a LEFT JOIN briefs b ON b.id=(SELECT MAX(id) FROM briefs WHERE alert_id=a.id AND {LIVE})
        WHERE (? IS NULL OR a.status=?) ORDER BY a.id DESC LIMIT ?""", (status, status, limit)); return rows


def alert_detail(db, alert_id):
    a = db.one("SELECT * FROM alerts WHERE id=?", (alert_id,))
    if not a: raise ValueError("alert not found")
    b = latest_brief(db, alert_id)
    out = dict(alert=a, brief=json.loads(b["brief_json"]) if b else None, brief_row={k: b[k] for k in ("id", "version", "run_id", "latency_ms")} if b else None,
               decision=db.one("SELECT * FROM decisions WHERE alert_id=?", (alert_id,)), tool_calls=[], replays={})
    if b: out["tool_calls"] = db.all("SELECT id,tool,args,ok,error,attempts,latency_ms,fields_returned FROM tool_calls WHERE run_id=? ORDER BY id", (b["run_id"],))
    for v in ("v1", "v2"):
        r = db.one("SELECT * FROM briefs WHERE alert_id=? AND purpose='replay' AND version=? ORDER BY id DESC LIMIT 1", (alert_id, v))
        if r: out["replays"][v] = dict(recommendation=r["recommendation"], confidence=r["confidence"], score=r["score"], models=r["models"], summary=json.loads(r["brief_json"])["summary"], fallback=bool(r["used_fallback"]))
    return out


def record_decision(db, alert_id, analyst_id, decision, note=None):
    """Human sign-off. The ONLY place a final disposition is recorded; recorded decisions are immutable."""
    if decision not in ("approve", "decline", "escalate"): raise ValueError("decision must be approve|decline|escalate")
    if not analyst_id: raise ValueError("analyst_id required")
    a = db.one("SELECT * FROM alerts WHERE id=?", (alert_id,))
    if not a: raise ValueError("alert not found")
    if db.one("SELECT 1 FROM decisions WHERE alert_id=?", (alert_id,)): raise ValueError("alert already decided")
    b = latest_brief(db, alert_id)
    did = db.run("INSERT INTO decisions(alert_id,brief_id,analyst_id,decision,note,ts) VALUES(?,?,?,?,?,?)", (alert_id, b["id"] if b else None, analyst_id, decision, note, now()))
    db.run("UPDATE alerts SET status='decided' WHERE id=?", (alert_id,))
    return dict(decision_id=did, alert_id=alert_id, decision=decision, agreed_with_copilot=bool(b and b["recommendation"] == decision))


def replay(db, alert_id):
    """Re-run the same alert under both versions (shows behaviour change from rollback)."""
    return {v: {k: r[k] for k in ("recommendation", "confidence", "risk_score", "summary")} | {"models": r["routing"]["models"]} for v in ("v1", "v2") for r in [agent.investigate(db, alert_id, v, purpose="replay")]}


def set_fault(db, tool="", mode="error", model_down=""):
    db.set_flag("fault_tool", tool or ""); db.set_flag("fault_mode", mode or "error"); db.set_flag("model_down", model_down or ""); return flags(db)


def flags(db): return dict(fault_tool=db.flag("fault_tool"), fault_mode=db.flag("fault_mode", "error"), model_down=db.flag("model_down"))


def versions(db):
    rows = db.all("SELECT version, description, active, config FROM agent_versions ORDER BY version")
    for r in rows: c = json.loads(r.pop("config")); r["decline_at"], r["approve_at"], r["min_confidence"], r["tools"], r["router"] = c["decline_at"], c["approve_at"], c["min_confidence"], c["tools"], c["router"]["enabled"]
    return dict(versions=rows, events=db.all("SELECT version,event,ts FROM version_events ORDER BY id DESC LIMIT 8"))


def metrics(db):
    q = lambda s, a=(): db.one(s, a)
    per = db.all(f"""SELECT b.version, COUNT(*) n, ROUND(AVG(b.latency_ms)) avg_ms, SUM(b.used_fallback) fallbacks, SUM(b.recommendation='approve') approve,
        SUM(b.recommendation='decline') decline, SUM(b.recommendation='escalate') escalate, ROUND(AVG(b.cost_usd),4) avg_cost,
        SUM(g.label=b.recommendation) correct, SUM(g.label IS NOT NULL) labelled
        FROM briefs b LEFT JOIN ground_truth g ON g.alert_id=b.alert_id WHERE b.{LIVE} GROUP BY b.version""")
    routes = db.all(f"SELECT models, COUNT(*) n FROM briefs WHERE {LIVE} GROUP BY models")
    dec = q("SELECT COUNT(*) n, SUM(d.decision=b.recommendation) agree FROM decisions d JOIN briefs b ON b.id=d.brief_id")
    return dict(per_version=per, routes=routes, analyst_decisions=dec["n"], analyst_agreement=dec["agree"])


def counts(db):
    return dict(transactions=q1(db, "SELECT COUNT(*) FROM transactions"), alerts=q1(db, "SELECT COUNT(*) FROM alerts"), briefs=q1(db, f"SELECT COUNT(*) FROM briefs WHERE {LIVE}"),
                tool_calls=q1(db, "SELECT COUNT(*) FROM tool_calls"), decided=q1(db, "SELECT COUNT(*) FROM decisions"), awaiting=q1(db, "SELECT COUNT(*) FROM alerts WHERE status='briefed'"),
                sim_inserts=q1(db, "SELECT COUNT(*) FROM sim_events"))


def q1(db, sql): return list(db.one(sql).values())[0]
