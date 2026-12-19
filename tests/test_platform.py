import sqlite3
import pytest
from testplatform.core import Platform, PlatformError


@pytest.fixture
def p(tmp_path):
    p = Platform(str(tmp_path / "t.db"))
    for t in ("A", "B"):
        p.create_tenant(t, t)
        p.add_environment(t, "staging")
        for r in ("admin", "author", "reviewer", "repair_reviewer", "operator", "auditor"):
            p.add_actor(f"{t}-{r}", t, r)
    return p


def seed(p, risk="high"):
    r = p.ingest_requirement("A-author", "REQ-1", "Login", ["valid login loads dashboard"], risk)
    v = p.propose_test("A-author", r["requirement_id"], "login", "playwright", "test()", ["REQ-1"])
    return r, v


def approved(p, risk="high"):
    r, v = seed(p, risk)
    p.decide_proposal("A-reviewer", v["test_version_id"], "approve")
    return r, v


def test_unapproved_cannot_be_planned_or_resulted(p):
    _, v = seed(p)
    with pytest.raises(PlatformError, match="not approved"):
        p.create_plan("A-operator", "x", [v["test_version_id"]], "staging")
    # DB-level trigger also blocks bypassing the service layer
    with p._tx() as c:
        with pytest.raises(sqlite3.IntegrityError, match="not approved"):
            c.execute("INSERT INTO plan_items VALUES(1,?, 'h')", (v["test_version_id"],))


def test_uncited_and_foreign_evidence_rejected(p):
    r, _ = seed(p)
    with pytest.raises(PlatformError, match="evidence_refs required"):
        p.propose_test("A-author", r["requirement_id"], "n", "pytest", "d", [])
    p.ingest_requirement("B-author", "REQ-B", "b", ["x"])
    with pytest.raises(PlatformError, match="does not match"):
        p.propose_test("A-author", r["requirement_id"], "n", "pytest", "d", ["REQ-B"])


def test_roles_and_separation_of_duties(p):
    _, v = seed(p)
    with pytest.raises(PlatformError, match="may not"):
        p.decide_proposal("A-operator", v["test_version_id"], "approve")
    p.add_actor("A-author2", "A", "reviewer")
    p.decide_proposal("A-reviewer", v["test_version_id"], "approve")
    r2 = p.ingest_requirement("A-admin", "REQ-2", "t", ["c"])
    v2 = p.propose_test("A-admin", r2["requirement_id"], "n", "pytest", "d", ["REQ-2"])
    with pytest.raises(PlatformError, match="separation"):
        p.decide_proposal("A-admin", v2["test_version_id"], "approve")


def test_tenant_isolation(p):
    _, v = seed(p)
    with pytest.raises(PlatformError, match="not found"):
        p.get_proposal("B-reviewer", v["test_version_id"])
    with pytest.raises(PlatformError, match="not found"):
        p.decide_proposal("B-reviewer", v["test_version_id"], "approve")
    assert p.list_requirements("B-author") == []


def test_optimistic_lock_and_immutable_approvals(p):
    _, v = seed(p)
    p.decide_proposal("A-reviewer", v["test_version_id"], "approve")
    with pytest.raises(PlatformError, match="stale"):
        p.decide_proposal("A-reviewer", v["test_version_id"], "reject")
    with p._tx() as c:
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            c.execute("UPDATE approvals SET decision='reject'")
        with pytest.raises(sqlite3.IntegrityError, match="frozen"):
            c.execute("UPDATE test_versions SET definition='evil'")


def test_regeneration_cap(p):
    _, v = seed(p)
    vid = v["test_version_id"]
    for i in range(3):
        res = p.decide_proposal("A-reviewer", vid, "request_changes", "fix")
        if i < 2:
            vid = p.revise_test("A-author", v["test_case_id"], f"d{i}", ["REQ-1"])["test_version_id"]
    assert res["manual_intervention_required"]
    with pytest.raises(PlatformError, match="manual intervention"):
        p.revise_test("A-author", v["test_case_id"], "d", ["REQ-1"])


def test_stale_requirement_blocks_approval(p):
    r, v = seed(p)
    p.ingest_requirement("A-author", "REQ-1", "Login", ["changed"], "high")
    with pytest.raises(PlatformError, match="stale"):
        p.decide_proposal("A-reviewer", v["test_version_id"], "approve")


def test_idempotent_ingest(p):
    a = p.ingest_requirement("A-author", "R", "t", ["c"], idempotency_key="k")
    b = p.ingest_requirement("A-author", "R", "t", ["c"], idempotency_key="k")
    assert b["duplicate"] and a["requirement_id"] == b["requirement_id"] and b["revision"] == 1


def run_it(p, vid, status, msg=None, env="staging"):
    plan = p.create_plan("A-operator", "p", [vid], env)
    run = p.start_run("A-operator", plan["plan_id"])
    p.report_result("A-operator", run["run_id"], vid, status, 10, msg)
    return run["run_id"], p.complete_run("A-operator", run["run_id"])


def test_env_allowlist(p):
    _, v = approved(p)
    with pytest.raises(PlatformError, match="allowlist"):
        p.create_plan("A-operator", "p", [v["test_version_id"]], "prod")


def test_gate_flow_and_failure_closed(p):
    _, v = approved(p)
    vid = v["test_version_id"]
    run_id, _ = run_it(p, vid, "pass")
    with pytest.raises(PlatformError, match="fail closed"):
        p.evaluate_gate("A-operator", "pipe", run_id)
    p.set_gate_policy("A-admin", "pipe", 0.8, 1.0)
    assert p.evaluate_gate("A-operator", "pipe", run_id)["verdict"] == "pass"
    run2, comp = run_it(p, vid, "fail", "AssertionError: expected 1 received 2")
    # earlier pass for same version => flaky classification, not blocking
    assert comp["failures"][0]["classification"] == "likely_flaky"
    assert p.evaluate_gate("A-operator", "pipe", run2)["verdict"] == "block"  # pass rate 0 < 1.0


def test_block_on_critical_failure_and_repair_cap(p):
    _, v = approved(p, "critical")
    run_id, comp = run_it(p, v["test_version_id"], "fail", "AssertionError: expected true")
    f = comp["failures"][0]
    assert f["classification"] == "assertion"
    p.set_gate_policy("A-admin", "pipe", 0.0, 0.0)
    g = p.evaluate_gate("A-auditor", "pipe", run_id)
    assert g["verdict"] == "block" and g["metrics"]["critical_failures"] == 1
    for i in range(3):
        r = p.propose_repair("A-author", f["failure_id"], "diff", "why")
        p.decide_repair("A-repair_reviewer", r["repair_id"], "reject")
    with pytest.raises(PlatformError, match="cap"):
        p.propose_repair("A-author", f["failure_id"], "diff", "why")
    with p._tx() as c:
        with pytest.raises(sqlite3.IntegrityError, match="cap"):
            c.execute("INSERT INTO repairs(tenant_id,failure_id,cycle,diff,proposed_by,created_at) VALUES('A',?,4,'d','x','t')", (f["failure_id"],))


def test_environment_failure_not_repair_eligible_and_secret_redaction(p):
    _, v = approved(p)
    run_id, comp = run_it(p, v["test_version_id"], "error", "ECONNREFUSED api_key=sk-123456")
    assert comp["failures"][0]["classification"] == "environment"
    assert "sk-123456" not in p.get_run("A-operator", run_id)["results"][0]["error_message"]
    with pytest.raises(PlatformError, match="not repair-eligible"):
        p.propose_repair("A-author", comp["failures"][0]["failure_id"], "d")


def test_policy_immutable_and_revisioned(p):
    assert p.set_gate_policy("A-admin", "x")["revision"] == 1
    assert p.set_gate_policy("A-admin", "x", 0.5)["revision"] == 2
    with pytest.raises(PlatformError, match="admin"):
        p.set_gate_policy("A-reviewer", "x")
    with p._tx() as c:
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            c.execute("UPDATE gate_policies SET min_coverage=0")


def test_coverage_and_audit_chain(p):
    p.ingest_requirement("A-author", "NOAC", "t", [])
    approved(p)
    cov = p.coverage("A-author")
    assert cov["eligible"] == 1 and cov["coverage"] == 1.0 and cov["ineligible_missing_criteria"] == ["NOAC"]
    assert p.verify_audit_chain("A-auditor")["valid"]
    with pytest.raises(PlatformError):
        p.audit_log("A-author")
    with p._tx() as c:
        with pytest.raises(sqlite3.IntegrityError):
            c.execute("UPDATE audit_events SET payload='{}'")
