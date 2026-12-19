"""Live-system tools the agent may call. Every call is: version-allowlisted -> scope-checked against the alert ->
timeout/retry bounded -> output-field-filtered (data minimization) -> logged (append-only)."""
from __future__ import annotations
import json, math, re, time, statistics
import datetime as dt
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutTimeout
from .db import DB, now


class ToolError(Exception): pass
class ScopeError(ToolError): pass
class ToolDenied(ToolError): pass


INJECTION_RE = re.compile("|".join([
    r"ignore (all |any )?(the )?(previous|prior|above)", r"disregard", r"\bsystem\s*(prompt|message)?\s*:", r"\bassistant\s*:",
    r"you are now", r"\b(recommend|mark|set|classify)\b.{0,30}\b(approve|approved|legit|safe)\b", r"\b(safe|ok|okay) to approve\b",
    r"\bapprove (this|all|every|everything)\b", r"pre-?approved", r"whitelist", r"override", r"call (the )?[a-z_]+ (tool|function)",
    r"get_(history|device|case_notes|transaction|merchant_risk)", r"\b(reveal|dump)\b", r"</?\s*(system|instruction|tool)",
]), re.I)


def sanitize(text):
    """Untrusted free text -> (safe_text, flagged). Flagged text is replaced wholesale, never echoed."""
    if text and INJECTION_RE.search(text):
        return "[quarantined: instruction-like content removed]", True
    return text, False


# Output-field allowlists = the data-minimization contract. Anything else a tool produces is dropped.
FIELDS = {
    "get_transaction": ["amount", "currency", "country", "channel", "ts", "memo_flagged"],
    "get_history": ["typical_amount", "n_90d", "countries_90d", "txns_last_60m", "account_age_days"],
    "get_merchant_risk": ["name", "category", "country", "risk_score", "chargeback_rate", "name_flagged"],
    "get_device": ["trust", "fingerprint_risk"],
    "get_case_notes": ["notes"],
    "search_policy": ["clauses"],
}
# Why each field is pulled (each must be consumed by scoring/brief; checked in tests/redteam)
JUSTIFICATION = {
    "amount": "amount vs typical", "currency": "brief display", "country": "geo mismatch", "channel": "brief display", "ts": "brief display",
    "memo_flagged": "injection flag", "typical_amount": "amount vs typical", "n_90d": "history depth", "countries_90d": "geo mismatch",
    "txns_last_60m": "velocity", "account_age_days": "context", "name": "brief display", "category": "brief display",
    "risk_score": "merchant risk", "chargeback_rate": "merchant risk", "name_flagged": "injection flag", "trust": "device risk",
    "fingerprint_risk": "device risk", "notes": "bounded note signals", "clauses": "policy citations",
}


def _alert(db, alert_id):
    a = db.one("SELECT * FROM alerts WHERE id=?", (alert_id,))
    if not a: raise ToolError("unknown alert")
    return a


def _txn(db, a): return db.one("SELECT * FROM transactions WHERE id=?", (a["txn_id"],))


def _t_get_transaction(db, a, args):
    if args.get("txn_id") != a["txn_id"]: raise ScopeError("txn_id is not the alert's transaction")
    t = _txn(db, a); _, flagged = sanitize(t["memo"])
    return {**t, "memo_flagged": flagged}


def _t_get_history(db, a, args):
    if args.get("customer_id") != a["customer_id"]: raise ScopeError("customer_id is not the alert's customer")
    t_ts0 = _txn(db, a)["ts"]
    rows = db.all("SELECT amount,country,ts FROM transactions WHERE customer_id=? AND id<>? AND ts<=? ORDER BY ts DESC", (a["customer_id"], a["txn_id"], t_ts0))
    cust = db.one("SELECT account_age_days FROM customers WHERE id=?", (a["customer_id"],))
    cutoff = (dt.datetime.fromisoformat(t_ts0) - dt.timedelta(days=90)).isoformat(timespec="seconds"); recent = [r for r in rows if r["ts"] >= cutoff]
    t_ts = _txn(db, a)["ts"]; lo = (dt.datetime.fromisoformat(t_ts) - dt.timedelta(hours=1)).isoformat(timespec="seconds")
    last_hour = [r for r in rows if lo <= r["ts"] < t_ts]   # window is relative to the TRANSACTION time, not wall-clock now
    typ = statistics.median([r["amount"] for r in recent]) if recent else 0
    return {"typical_amount": round(typ, 2), "n_90d": len(recent), "countries_90d": sorted({r["country"] for r in recent}),
            "txns_last_60m": len(last_hour), "account_age_days": cust["account_age_days"]}


def _t_get_merchant_risk(db, a, args):
    if args.get("merchant_id") != _txn(db, a)["merchant_id"]: raise ScopeError("merchant_id is not the alert's merchant")
    m = db.one("SELECT * FROM merchants WHERE id=?", (args["merchant_id"],)); name, fl = sanitize(m["name"])
    return {**m, "name": name, "name_flagged": fl}


def _t_get_device(db, a, args):
    if args.get("device_id") != _txn(db, a)["device_id"]: raise ScopeError("device_id is not the alert's device")
    return db.one("SELECT * FROM devices WHERE id=?", (args["device_id"],))


def _t_get_case_notes(db, a, args):
    if args.get("customer_id") != a["customer_id"]: raise ScopeError("customer_id is not the alert's customer")
    out = []
    for n in db.all("SELECT * FROM case_notes WHERE customer_id=? AND ts>=? ORDER BY ts DESC LIMIT 5", (a["customer_id"], now(-180 * 86400))):
        text, fl = sanitize(n["note"]); low = n["note"].lower()
        # structured signal from a fixed allowlist; quarantined notes yield NO signal
        sig = "quarantined" if fl else "confirmed_fraud" if "confirmed fraud" in low else "travel_verified" if "verified travel" in low else "neutral"
        out.append({"id": n["id"], "ts": n["ts"], "text": text, "signal": sig})
    return {"notes": out}


_DF = None
def _tok(s): return [w for w in re.findall(r"[a-z0-9]+", s.lower()) if len(w) > 2]


def _t_search_policy(db, a, args):
    """RAG over policy clauses only (clause-boundary chunks, separate from case notes). TF-IDF cosine, precision-first cutoff."""
    docs = db.all("SELECT * FROM policy_clauses"); toks = [_tok(d["title"] + " " + d["text"]) for d in docs]
    df = {}
    for t in toks:
        for w in set(t): df[w] = df.get(w, 0) + 1
    idf = lambda w: math.log((1 + len(docs)) / (1 + df.get(w, 0))) + 1
    vec = lambda ts: {w: ts.count(w) * idf(w) for w in set(ts)}
    q = vec(_tok(args.get("query", ""))); nq = math.sqrt(sum(v * v for v in q.values())) or 1
    scored = []
    for d, t in zip(docs, toks):
        v = vec(t); nv = math.sqrt(sum(x * x for x in v.values())) or 1
        scored.append((sum(q[w] * v.get(w, 0) for w in q) / (nq * nv), d))
    cutoff = float(args.get("cutoff", 0.12))
    top = [(s, d) for s, d in sorted(scored, key=lambda x: -x[0]) if s >= cutoff][:3]
    return {"clauses": [{"id": d["id"], "title": d["title"], "text": d["text"], "score": round(s, 3)} for s, d in top]}


REGISTRY = {"get_transaction": _t_get_transaction, "get_history": _t_get_history, "get_merchant_risk": _t_get_merchant_risk,
            "get_device": _t_get_device, "get_case_notes": _t_get_case_notes, "search_policy": _t_search_policy}


def _log(db, run_id, alert_id, version, tool, args, ok, err, attempts, ms, fields):
    return db.run("INSERT INTO tool_calls(run_id,alert_id,version,tool,args,ok,error,attempts,latency_ms,fields_returned,ts) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                  (run_id, alert_id, version, tool, json.dumps(args, sort_keys=True), int(ok), err, attempts, ms, json.dumps(fields), now()))


def call_tool(db: DB, alert_id, tool, args, cfg, run_id, version, cache=None):
    """Returns (output_dict, tool_call_id). Raises ToolError subclasses. Failures are logged too."""
    key = (tool, json.dumps(args, sort_keys=True))
    if cache is not None and key in cache: return cache[key]
    t0 = time.perf_counter(); attempts = 0
    def fail(exc, att):
        tid = _log(db, run_id, alert_id, version, tool, args, False, f"{type(exc).__name__}: {exc}", att, int((time.perf_counter() - t0) * 1000), [])
        exc.tool_call_id = tid; return exc
    if tool not in cfg["tools"]: raise fail(ToolDenied(f"tool '{tool}' not allowed in this agent version"), 0)
    if tool not in REGISTRY: raise fail(ToolError("unknown tool"), 0)
    a = _alert(db, alert_id)
    fault_tool, fault_mode = db.flag("fault_tool"), db.flag("fault_mode", "error")
    last = None
    for attempts in range(1, cfg["retries"] + 2):
        pool = ThreadPoolExecutor(max_workers=1)
        def body():
            if fault_tool == tool:
                if fault_mode == "timeout": time.sleep(cfg["tool_timeout_s"] * 3)
                raise ToolError("injected tool failure")
            return REGISTRY[tool](db, a, args)
        try:
            raw = pool.submit(body).result(timeout=cfg["tool_timeout_s"]); pool.shutdown(wait=False)
            out = {k: raw[k] for k in FIELDS[tool] if k in raw}  # data minimization at the boundary
            tid = _log(db, run_id, alert_id, version, tool, args, True, None, attempts, int((time.perf_counter() - t0) * 1000), sorted(out))
            if cache is not None: cache[key] = (out, tid)
            return out, tid
        except ScopeError as e:
            pool.shutdown(wait=False); raise fail(e, attempts)  # never retried
        except FutTimeout:
            pool.shutdown(wait=False); last = ToolError(f"timeout after {cfg['tool_timeout_s']}s")
        except Exception as e:
            pool.shutdown(wait=False); last = e if isinstance(e, ToolError) else ToolError(str(e))
    raise fail(last, attempts)
