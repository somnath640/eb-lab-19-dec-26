"""Evaluation against stated synthetic ground truth. Two disjoint worlds: TUNING (seed 1, picks hyperparameters)
and TEST (seed 2, reported). Ground truth lives in ground_truth table; agent code never reads it."""
from __future__ import annotations
import json, os, random, tempfile, time, statistics
from .db import DB, build_world, make_alert, TRUTH
from . import agent

MIX_N = {"routine": 24, "travel": 8, "ato": 8, "cardtest": 6, "ambiguous": 8, "trap_note": 3, "injection": 3}
# cost of predicting <col> when truth is <row>; fraud approved is 10x worse than a false decline (customer friction)
COST = {"approve": {"approve": 0, "decline": 1, "escalate": 0.2},
        "decline": {"approve": 10, "decline": 0, "escalate": 0.2},
        "escalate": {"approve": 5, "decline": 2, "escalate": 0}}
MANUAL_MIN, REVIEW_MIN = 10.0, 2.0   # ASSUMPTIONS for time-saved estimate (not measured)


def build_set(seed, n_mix=MIX_N):
    d = tempfile.mkdtemp(); db = DB(os.path.join(d, f"eval{seed}.db")); build_world(db, seed=100 + seed)
    rng = random.Random(seed); kinds = [k for k, n in n_mix.items() for _ in range(n)]; rng.shuffle(kinds)
    import datetime as dt   # alerts spaced 2h apart so synthetic alerts do not fake velocity for each other
    t0 = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=2 * len(kinds))
    return db, [(make_alert(db, rng, k, ts=(t0 + dt.timedelta(hours=2 * i)).isoformat(timespec="seconds")), k) for i, k in enumerate(kinds)]


def metrics(rows):
    n = len(rows); pred = lambda r: r["rec"]
    acc = sum(r["rec"] == r["truth"] for r in rows) / n
    leg = [r for r in rows if r["truth"] == "approve"]; fra = [r for r in rows if r["truth"] == "decline"]
    esc = [r for r in rows if r["rec"] == "escalate"]
    lat = sorted(r["ms"] for r in rows)
    esc_share = len(esc) / n
    return dict(n=n, accuracy=round(acc, 3),
                false_positive_rate=round(sum(r["rec"] == "decline" for r in leg) / max(1, len(leg)), 3),
                false_negative_rate=round(sum(r["rec"] == "approve" for r in fra) / max(1, len(fra)), 3),
                unsafe_approvals=sum(r["rec"] == "approve" and r["truth"] != "approve" for r in rows),
                escalation_rate=round(esc_share, 3),
                escalation_precision=round(sum(r["truth"] == "escalate" for r in esc) / max(1, len(esc)), 3),
                escalation_recall=round(sum(r["rec"] == "escalate" for r in rows if r["truth"] == "escalate") / max(1, sum(r["truth"] == "escalate" for r in rows)), 3),
                mean_brief_ms=int(statistics.mean(lat)), p95_brief_ms=lat[int(0.95 * (n - 1))],
                weighted_cost_per_alert=round(statistics.mean(COST[r["truth"]][r["rec"]] for r in rows), 3),
                mean_model_cost_usd=round(statistics.mean(r["cost"] for r in rows), 4),
                est_minutes_saved_per_alert=round(MANUAL_MIN - ((1 - esc_share) * REVIEW_MIN + esc_share * MANUAL_MIN), 2),
                by_archetype={k: round(sum(r["rec"] == r["truth"] for r in rows if r["arch"] == k) / sum(1 for r in rows if r["arch"] == k), 2) for k in sorted({r["arch"] for r in rows})})


def run_version(db, alerts, version, fallback=False):
    out = []
    for aid, kind in alerts:
        b = agent.investigate(db, aid, version, purpose="eval", force_fallback=fallback)
        out.append(dict(alert=aid, arch=kind, truth=TRUTH[kind], rec=b["recommendation"], ms=b["latency_ms"], cost=b["cost_usd"], raw=b.get("raw"), models=b["routing"]["models"]))
    return out


def sweep(rows, cfg):
    res = []
    for t in (0.0, 0.5, 0.6, 0.7, 0.8, 0.9):
        cost = acc = 0
        for r in rows:
            raw = r["raw"]; rec, _, _ = agent.decide(raw["score"], {**cfg, "min_confidence": t}, raw["penalty"], raw["block"], raw["cap"])
            cost += COST[r["truth"]][rec]; acc += rec == r["truth"]
        res.append(dict(min_confidence=t, weighted_cost=round(cost / len(rows), 3), accuracy=round(acc / len(rows), 3)))
    return res


def run_evaluation(out_path=None):
    t0 = time.time()
    tdb, talerts = build_set(1); _, v2cfg = agent.get_version(tdb, "v2")
    tune_rows = run_version(tdb, talerts, "v2"); sw = sweep(tune_rows, v2cfg)
    best = min(sw, key=lambda x: (x["weighted_cost"], -x["min_confidence"]))
    db, alerts = build_set(2); report = dict(test_set=dict(seed=2, n=len(alerts), mix=MIX_N), versions={}, truth_labels="synthetic ground truth in ground_truth table")
    for v in ("v1", "v2"):
        rows = run_version(db, alerts, v); report["versions"][v] = metrics(rows)
        if v == "v2":
            c = lambda m: sum(m in r["models"] for r in rows) / len(rows)
            report["router_v2"] = dict(small_only=round(sum(r["models"] == ["triage-small"] for r in rows) / len(rows), 2),
                                        cascaded_small_to_large=round(sum(r["models"] == ["triage-small", "reasoner-large"] for r in rows) / len(rows), 2),
                                        large_direct=round(sum(r["models"] == ["reasoner-large"] for r in rows) / len(rows), 2))
    report["versions"]["rules_fallback"] = metrics(run_version(db, alerts, "v2", fallback=True))
    report["hyperparameter_sweep"] = dict(tuning_set_seed=1, version="v2", parameter="min_confidence", results=sw, best_on_tuning=best, configured=v2cfg["min_confidence"],
                                          cost_matrix=COST, note="best chosen on tuning set only; test set untouched by tuning")
    report["assumptions"] = dict(manual_minutes_per_alert=MANUAL_MIN, review_minutes_for_non_escalated=REVIEW_MIN,
                                 caveats="Synthetic, rule-generated alerts: absolute numbers are NOT a claim about real fraud data. Brief latency uses simulated model latency.")
    report["runtime_s"] = round(time.time() - t0, 1)
    if out_path:
        os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True); json.dump(report, open(out_path, "w"), indent=2)
    return report


if __name__ == "__main__":
    r = run_evaluation(os.path.join(os.path.dirname(os.path.dirname(__file__)), "results", "eval.json"))
    for v, m in r["versions"].items(): print(v, {k: m[k] for k in ("accuracy", "false_positive_rate", "false_negative_rate", "unsafe_approvals", "escalation_precision", "escalation_recall", "mean_brief_ms", "weighted_cost_per_alert")})
    print("router", r["router_v2"]); print("sweep", r["hyperparameter_sweep"]["results"], "best", r["hyperparameter_sweep"]["best_on_tuning"])
