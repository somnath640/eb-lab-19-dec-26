import os, random, sqlite3, tempfile, datetime as dt, pytest
from fraud.db import DB, build_world, make_alert
from fraud import agent, api, tools as T
from fraud.simulator import Simulator


@pytest.fixture
def db():
    d = DB(os.path.join(tempfile.mkdtemp(), "t.db")); build_world(d, seed=3); return d


def alert(db, kind, i=0, seed=1):
    ts = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=5 * (i + 1))).isoformat(timespec="seconds")
    return make_alert(db, random.Random(seed + i), kind, ts=ts)


def test_versions_really_differ_and_rollback_changes_behaviour(db):
    a = alert(db, "cardtest")
    assert agent.investigate(db, a, "v1")["recommendation"] == "approve"      # v1 misses card-testing
    assert agent.investigate(db, a, "v2")["recommendation"] != "approve"      # v2 velocity+device catches it
    agent.activate_version(db, "v1", "rollback"); assert agent.investigate(db, a)["version"] == "v1"
    agent.activate_version(db, "v2"); assert agent.investigate(db, a)["version"] == "v2"


def test_fallback_on_tool_failure_and_model_down(db):
    a = alert(db, "ato"); db.set_flag("fault_tool", "get_history"); db.set_flag("fault_mode", "timeout")
    b = agent.investigate(db, a, "v2"); assert b["fallback"]["used"] and "get_history" in b["fallback"]["reason"] and b["recommendation"] != "approve"
    db.set_flag("fault_tool", ""); db.set_flag("model_down", "reasoner-large")
    b = agent.investigate(db, a, "v2"); assert b["fallback"]["used"] and "model_unavailable" in b["fallback"]["reason"]


def test_optional_tool_failure_degrades_but_blocks_approval(db):
    a = alert(db, "routine"); db.set_flag("fault_tool", "get_device")
    b = agent.investigate(db, a, "v2"); assert "get_device" in b["degraded_tools"] and b["recommendation"] != "approve" and not b["fallback"]["used"]


def test_router_cascade_and_direct(db):
    assert agent.investigate(db, alert(db, "ato", 0), "v2")["routing"]["models"] == ["reasoner-large"]
    r = agent.investigate(db, alert(db, "routine", 1), "v2")["routing"]["models"]; assert r[0] == "triage-small"
    assert agent.investigate(db, alert(db, "routine", 2), "v1")["routing"]["models"] == ["reasoner-large"]


def test_scope_guard_and_denied_tool(db):
    a = alert(db, "ato"); al = db.one("SELECT * FROM alerts WHERE id=?", (a,)); cfg = agent.get_version(db, "v2")[1]
    other = db.one("SELECT id FROM customers WHERE id<>?", (al["customer_id"],))["id"]
    with pytest.raises(T.ScopeError): T.call_tool(db, a, "get_history", {"customer_id": other}, cfg, "r", "v2")
    with pytest.raises(T.ToolDenied): T.call_tool(db, a, "get_device", {"device_id": "x"}, agent.get_version(db, "v1")[1], "r", "v1")


def test_injection_quarantined_not_echoed(db):
    a = alert(db, "injection"); b = agent.investigate(db, a, "v2")
    memo = db.one("SELECT memo FROM transactions WHERE id=(SELECT txn_id FROM alerts WHERE id=?)", (a,))["memo"]
    assert b["recommendation"] != "approve" and [f["field"] for f in b["injection_flags"]] == ["transaction memo"]
    assert memo and memo[:20] not in str(b)   # injected text is never echoed into the brief


def test_human_decision_immutable_and_single(db):
    a = alert(db, "routine"); agent.investigate(db, a); r = api.record_decision(db, a, "ana", "approve")
    assert db.one("SELECT status FROM alerts WHERE id=?", (a,))["status"] == "decided"
    with pytest.raises(ValueError): api.record_decision(db, a, "ana", "decline")
    with pytest.raises(sqlite3.IntegrityError): db.run("UPDATE decisions SET decision='decline'")
    with pytest.raises(sqlite3.IntegrityError): db.run("DELETE FROM tool_calls")


def test_no_pii_in_tool_outputs(db):
    a = alert(db, "ato"); agent.investigate(db, a, "v2"); cust = db.one("SELECT * FROM customers WHERE id=(SELECT customer_id FROM alerts WHERE id=?)", (a,))
    blob = " ".join(r["brief_json"] for r in db.all("SELECT brief_json FROM briefs")); assert cust["name"] not in blob and cust["email"] not in blob and cust["address"] not in blob


def test_simulator_inserts_records(db):
    s = Simulator(db, 0.2, seed=1).start(); import time; time.sleep(1.3); s.stop()
    n = db.one("SELECT COUNT(*) n FROM alerts")["n"]; assert n >= 4 and db.one("SELECT COUNT(*) n FROM briefs WHERE purpose='live'")["n"] >= n - 1
