"""Investigation copilot. Deterministic, versioned, bounded. NO LLM is called: the two 'models' are simulated
stand-ins (different capability/latency/cost) behind the same interface a real model client would use.
The copilot RECOMMENDS only. There is no code path that approves/declines a payment; a human decision is a separate record."""
from __future__ import annotations
import json, time, uuid
from .db import DB, now
from . import tools as T

MODELS = {
    "triage-small":   dict(latency_s=0.02, cost=0.002, max_conf=0.85, skip=("get_case_notes", "search_policy")),
    "reasoner-large": dict(latency_s=0.12, cost=0.030, max_conf=1.00, skip=()),
}
TOOL_COST = 0.0005
CRITICAL = ("get_transaction", "get_history", "get_merchant_risk")


class Unavailable(Exception): pass


def clamp(x, lo, hi): return max(lo, min(hi, x))


def active_version(db: DB):
    r = db.one("SELECT * FROM agent_versions WHERE active=1"); return r["version"], json.loads(r["config"])


def get_version(db: DB, name=None):
    if not name: return active_version(db)
    r = db.one("SELECT * FROM agent_versions WHERE version=?", (name,))
    if not r: raise ValueError(f"unknown version {name}")
    return name, json.loads(r["config"])


def activate_version(db: DB, name: str, reason="manual"):
    get_version(db, name); db.run("UPDATE agent_versions SET active=(version=?)", (name,))
    db.run("INSERT INTO version_events(version,event,ts) VALUES(?,?,?)", (name, f"activated:{reason}", now()))


# ------------------------------------------------------------------ policy (pure functions: re-usable by threshold sweep)
def decide(score, cfg, penalty=0.0, block_approve=False, cap=1.0):
    d, a = cfg["decline_at"], cfg["approve_at"]
    if score >= d: rec, conf = "decline", 0.55 + 0.45 * min(1, (score - d) / max(1, 100 - d) * 2)
    elif score <= a: rec, conf = "approve", 0.55 + 0.45 * min(1, (a - score) / max(1, a) * 1.5)
    else: rec, conf = "escalate", 0.6 + 0.3 * min(score - a, d - score) / max(1, (d - a) / 2)
    conf = clamp(min(conf, cap) - penalty, 0, 1); forced = None
    if rec == "approve" and block_approve: rec, forced = "escalate", "approval blocked by hard guard"
    elif rec != "escalate" and conf < cfg["min_confidence"]: rec, forced = "escalate", f"confidence {conf:.2f} below floor {cfg['min_confidence']}"
    return rec, round(conf, 3), forced


def score_features(cfg, R):
    """R: tool name -> output. Returns (score, features[list], guards[list], conflict bool, injection_flags[list])."""
    tx, h, m = R["get_transaction"], R["get_history"], R["get_merchant_risk"]
    F, guards, inj = [], [], []
    typ = max(h["typical_amount"], 20.0); ratio = tx["amount"] / typ
    F.append(dict(k="amount", pts=clamp((ratio - 1) * 8, 0, 30), text=f"Amount ${tx['amount']:.2f} is {ratio:.1f}x the customer's typical ${typ:.2f}", ev=["get_transaction", "get_history"]))
    F.append(dict(k="merchant", pts=0.3 * m["risk_score"], text=f"Merchant '{m['name']}' ({m['category']}) risk score {m['risk_score']}/100", ev=["get_merchant_risk"]))
    foreign = tx["country"] not in h["countries_90d"]
    dev, notes = R.get("get_device"), R.get("get_case_notes")
    sig = {n["signal"] for n in notes["notes"]} if notes else set()
    geo = 25.0 if foreign else 0.0; conflict = False
    if cfg["use_notes"] and foreign and "travel_verified" in sig:
        if dev and dev["trust"] == "known" and m["risk_score"] < 40:
            geo = 6.0   # P-3: note counts ONLY because device + merchant systems independently corroborate it
        else:
            conflict = True  # travel note but device/merchant do not corroborate
    F.append(dict(k="geo", pts=geo, text=(f"Transaction country {tx['country']} not seen in the customer's last 90 days" if foreign else "Transaction country consistent with recent history") + (" (travel note corroborated)" if foreign and geo == 6 else ""), ev=["get_transaction", "get_history"] + (["get_case_notes"] if geo == 6 else [])))
    if cfg["use_velocity"]:
        v = h["txns_last_60m"]; F.append(dict(k="velocity", pts=20.0 if v >= 3 else 8.0 if v >= 2 else 0.0, text=f"{v} other transactions in the previous 60 minutes", ev=["get_history"]))
        if v >= 3: guards.append("velocity")
    if cfg["use_device"] and dev:
        p = {"known": 0.0, "new": 15.0, "emulator": 30.0 + 0.1 * dev["fingerprint_risk"]}[dev["trust"]]
        F.append(dict(k="device", pts=p, text=f"Device is '{dev['trust']}' (fingerprint risk {dev['fingerprint_risk']})", ev=["get_device"]))
        if dev["trust"] == "emulator": guards.append("emulator_device")
    if cfg["use_notes"] and notes and "confirmed_fraud" in sig:
        F.append(dict(k="note_fraud", pts=8.0, text="A prior case note records confirmed fraud for this customer (bounded +8)", ev=["get_case_notes"])); guards.append("prior_confirmed_fraud")
    if cfg["hard_guards"] and m["risk_score"] >= 70 and tx["amount"] >= 500: guards.append("high_risk_merchant_high_amount")
    if tx.get("memo_flagged"): inj.append("transaction memo")
    if m.get("name_flagged"): inj.append("merchant name")
    if notes and "quarantined" in sig: inj.append("case note")
    if inj and cfg["hard_guards"]: guards.append("instruction_like_text_present")
    return clamp(sum(f["pts"] for f in F), 0, 100), F, guards, conflict, inj


def rules_fallback(alert):
    """Simple rules triage from the alert payload only. Never auto-approves anything non-trivial."""
    if alert["severity"] == "high" or alert["amount"] >= 1000: rec, why = "escalate", "high severity or amount >= 1000"
    elif alert["amount"] < 50 and alert["severity"] == "low": rec, why = "approve", "low-severity alert under $50"
    else: rec, why = "escalate", "cannot verify without live tools"
    return rec, 0.5, why


def route(cfg, alert):
    r = cfg["router"]
    if not r["enabled"]: return [r["default"]], "router disabled: single model"
    big = alert["amount"] >= r["large_if_amount"] or alert["severity"] == r["large_if_severity"]
    return (["reasoner-large"], f"amount>={r['large_if_amount']} or severity={r['large_if_severity']} -> large") if big else (["triage-small", "reasoner-large"], "low value/severity -> small first, cascade to large if not confident")


# ------------------------------------------------------------------ one model pass
def run_model(db, alert, cfg, version, run_id, model, cache, flags):
    spec = MODELS[model]
    if model in [x for x in flags.get("model_down", "").split(",") if x]: raise Unavailable(f"model_unavailable:{model}")
    time.sleep(spec["latency_s"] / 2)  # simulated reasoning step
    tx = db.one("SELECT merchant_id, device_id FROM transactions WHERE id=?", (alert["txn_id"],))
    plan = [("get_transaction", {"txn_id": alert["txn_id"]}), ("get_history", {"customer_id": alert["customer_id"]}),
            ("get_merchant_risk", {"merchant_id": tx["merchant_id"]}), ("get_device", {"device_id": tx["device_id"]}),
            ("get_case_notes", {"customer_id": alert["customer_id"]})]
    R, TID, degraded, skipped, steps = {}, {}, [], [], 0
    for tool, args in plan:
        if tool not in cfg["tools"] or tool in spec["skip"]: continue
        if tool == "get_device" and not cfg["use_device"]: continue
        if tool == "get_case_notes" and not cfg["use_notes"]: continue
        if steps >= cfg["max_steps"]: skipped.append(tool); continue
        steps += 1
        try: R[tool], TID[tool] = T.call_tool(db, alert["id"], tool, args, cfg, run_id, version, cache)
        except T.ToolError as e:
            if tool in CRITICAL: raise Unavailable(f"critical_tool_failed:{tool}:{e}")
            degraded.append(tool)
    score, F, guards, conflict, inj = score_features(cfg, R)
    if "get_device" in degraded and cfg["hard_guards"]: guards.append("device_unverified")
    policy = []
    if cfg["use_policy"] and "search_policy" not in spec["skip"] and "search_policy" in cfg["tools"] and steps < cfg["max_steps"]:
        words = []
        k = {f["k"] for f in F if f["pts"] > 0}
        if "velocity" in k: words.append("velocity card testing transactions")
        if "device" in k: words.append("new device emulator device")
        if "geo" in k: words.append("foreign country high amount verified travel")
        if "merchant" in k and R["get_merchant_risk"]["risk_score"] >= 70: words.append("high risk merchant")
        if R.get("get_case_notes"): words.append("case notes advisory")
        if not k or score < cfg["approve_at"]: words.append("routine low value domestic known device")
        words.append("low confidence escalate conflicting")
        steps += 1
        try:
            out, TID["search_policy"] = T.call_tool(db, alert["id"], "search_policy", {"query": " ".join(words), "cutoff": cfg["policy_cutoff"]}, cfg, run_id, version, cache)
            used = len(json.dumps(R)); budget = cfg["context_budget_chars"] - used   # live tool output has priority over policy text
            for c in out["clauses"]:
                if budget - len(c["text"]) < 0: break
                budget -= len(c["text"]); policy.append(c)
        except T.ToolError: degraded.append("search_policy")
    if "search_policy" not in TID and cfg["use_policy"] and "search_policy" not in degraded and "search_policy" not in spec["skip"]: skipped.append("search_policy")
    penalty = 0.1 * len([d for d in degraded if d != "search_policy"]) + (0.15 if conflict else 0)
    rec, conf, forced = decide(score, cfg, penalty, block_approve=bool(guards), cap=spec["max_conf"])
    time.sleep(spec["latency_s"] / 2)  # simulated brief-writing step
    return dict(model=model, raw=dict(score=score, penalty=penalty, block=bool(guards), cap=spec["max_conf"]), score=round(score, 1), features=F, guards=guards, conflict=conflict, inj=inj, policy=policy, TID=TID,
                degraded=degraded, skipped=skipped, rec=rec, conf=conf, forced=forced, steps=steps, R=R)


def build_brief(alert, version, cfg, res, models, route_why, fb, ms, cost):
    ev = lambda names, tid: [f"T{tid[n]}" for n in names if n in tid]
    findings = [dict(text=f["text"], points=round(f["pts"], 1), evidence=ev(f["ev"], res["TID"])) for f in res["features"] if f["pts"] > 0 or f["k"] in ("amount", "merchant")]
    for g in res["guards"]: findings.append(dict(text=f"Guard triggered: {g.replace('_', ' ')} (blocks automatic approval)", points=0, evidence=[]))
    flags = [dict(field=f, action="instruction-like text quarantined and ignored; content not shown") for f in res["inj"]]
    top = "; ".join(f["text"] for f in findings[:3] if f["points"] > 0) or "no strong risk signals"
    summary = f"Recommend {res['rec'].upper()} (confidence {res['conf']:.2f}, risk score {res['score']}/100). {top}."
    if res["forced"]: summary += f" Forced escalation: {res['forced']}."
    return dict(alert_id=alert["id"], version=version, recommendation=res["rec"], confidence=res["conf"], risk_score=res["score"], summary=summary,
                findings=findings, policy_citations=[dict(id=c["id"], title=c["title"], text=c["text"], relevance=c["score"]) for c in res["policy"]],
                injection_flags=flags, degraded_tools=res["degraded"], skipped_tools=res["skipped"], forced_escalation=res["forced"],
                routing=dict(models=models, policy=route_why), fallback=fb, latency_ms=ms, cost_usd=round(cost, 4),
                data_minimization=dict(tools_called=sorted(res["TID"]), note="only allowlisted fields returned; no name/email/address/PAN pulled"),
                raw=res.get("raw"), human_review="REQUIRED. The copilot recommends only; an analyst must record the decision. No payment action exists in this system.")


def investigate(db: DB, alert_id: int, version=None, purpose="live", force_fallback=False):
    t0 = time.perf_counter(); ver, cfg = get_version(db, version)
    alert = db.one("SELECT * FROM alerts WHERE id=?", (alert_id,))
    if not alert: raise ValueError("unknown alert")
    run_id = uuid.uuid4().hex[:12]; flags = {"model_down": db.flag("model_down")}; cache = {}
    chain, why = route(cfg, alert); used, cost, fb, res = [], 0.0, None, None
    try:
        if force_fallback: raise Unavailable("forced_fallback")
        for i, model in enumerate(chain):
            res = run_model(db, alert, cfg, ver, run_id, model, cache, flags)
            used.append(model); cost += MODELS[model]["cost"]
            nxt = i + 1 < len(chain)
            if nxt and (res["rec"] == "escalate" or res["conf"] < cfg["router"]["cascade_below_confidence"] or res["guards"]): continue
            break
        cost += TOOL_COST * len(cache)
    except Unavailable as e:
        rec, conf, rwhy = rules_fallback(alert); fb = dict(used=True, reason=str(e), rules=rwhy)
        res = dict(rec=rec, conf=conf, score=0, features=[], guards=[], conflict=False, inj=[], policy=[], TID={}, degraded=[], skipped=[], forced=None)
        used.append("rules-fallback")
    if fb is None: fb = dict(used=False)
    ms = int((time.perf_counter() - t0) * 1000)
    brief = build_brief(alert, ver, cfg, res, used, why, fb, ms, cost)
    if fb["used"]: brief["summary"] = f"FALLBACK rules triage ({fb['reason']}): recommend {res['rec'].upper()} - {fb['rules']}. Live evidence unavailable."
    bid = db.run("INSERT INTO briefs(alert_id,version,purpose,run_id,models,recommendation,confidence,score,forced,used_fallback,fallback_reason,latency_ms,cost_usd,brief_json,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                 (alert_id, ver, purpose, run_id, ",".join(used), res["rec"], res["conf"], res["score"], int(bool(res["forced"])), int(fb["used"]), fb.get("reason"), ms, brief["cost_usd"], json.dumps(brief), now()))
    if purpose == "live": db.run("UPDATE alerts SET status='briefed' WHERE id=? AND status='new'", (alert_id,))
    brief["brief_id"] = bid; return brief
