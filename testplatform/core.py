"""Core domain logic for the AI-driven E2E test automation platform (SQLite).

Invariants from design.md are enforced here AND, where possible, by SQLite
triggers so that a buggy caller cannot bypass them:
  * only approved tests can have results / be planned          (sec 11, 16)
  * approvals and audit events are immutable                   (sec 7, 9)
  * at most 3 regeneration cycles and 3 repair cycles          (sec 2, 5.1)
  * every record is tenant-owned; tenant is derived from actor (sec 9)
  * gate verdicts are deterministic and use immutable policies (sec 11)
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone

MAX_REGEN_CYCLES = 3
MAX_REPAIR_CYCLES = 3
ROLES = {"admin", "author", "reviewer", "repair_reviewer", "operator", "auditor"}
FRAMEWORKS = {"playwright", "pytest", "selenium", "newman", "rest-assured", "cucumber"}
RISK_TIERS = {"low", "medium", "high", "critical"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS tenants(id TEXT PRIMARY KEY, name TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS actors(
  id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL REFERENCES tenants(id),
  role TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS environments(
  tenant_id TEXT NOT NULL REFERENCES tenants(id), name TEXT NOT NULL,
  PRIMARY KEY(tenant_id, name));

CREATE TABLE IF NOT EXISTS requirements(
  id INTEGER PRIMARY KEY, tenant_id TEXT NOT NULL REFERENCES tenants(id),
  external_id TEXT NOT NULL, title TEXT NOT NULL, risk_tier TEXT NOT NULL,
  source_url TEXT, current_revision INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL, UNIQUE(tenant_id, external_id));
CREATE TABLE IF NOT EXISTS requirement_revisions(
  requirement_id INTEGER NOT NULL REFERENCES requirements(id), revision INTEGER NOT NULL,
  source_revision TEXT, acceptance_criteria TEXT NOT NULL, idempotency_key TEXT,
  tenant_id TEXT NOT NULL, created_at TEXT NOT NULL,
  PRIMARY KEY(requirement_id, revision));
CREATE UNIQUE INDEX IF NOT EXISTS ux_req_idem
  ON requirement_revisions(tenant_id, idempotency_key) WHERE idempotency_key IS NOT NULL;

CREATE TABLE IF NOT EXISTS test_cases(
  id INTEGER PRIMARY KEY, tenant_id TEXT NOT NULL REFERENCES tenants(id),
  requirement_id INTEGER NOT NULL REFERENCES requirements(id),
  name TEXT NOT NULL, framework TEXT NOT NULL,
  regen_count INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS test_versions(
  id INTEGER PRIMARY KEY, tenant_id TEXT NOT NULL, test_case_id INTEGER NOT NULL REFERENCES test_cases(id),
  version INTEGER NOT NULL, requirement_revision INTEGER NOT NULL,
  definition TEXT NOT NULL, content_hash TEXT NOT NULL, evidence_refs TEXT NOT NULL,
  rationale TEXT, proposed_by TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending'
    CHECK(status IN ('pending','approved','rejected','changes_requested')),
  created_at TEXT NOT NULL, UNIQUE(test_case_id, version));
CREATE TABLE IF NOT EXISTS approvals(
  id INTEGER PRIMARY KEY, tenant_id TEXT NOT NULL, test_version_id INTEGER NOT NULL REFERENCES test_versions(id),
  decision TEXT NOT NULL CHECK(decision IN ('approve','reject','request_changes')),
  reviewer_id TEXT NOT NULL, comment TEXT, content_hash TEXT NOT NULL, decided_at TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS execution_plans(
  id INTEGER PRIMARY KEY, tenant_id TEXT NOT NULL, name TEXT NOT NULL, environment TEXT NOT NULL,
  created_by TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS plan_items(
  plan_id INTEGER NOT NULL REFERENCES execution_plans(id),
  test_version_id INTEGER NOT NULL REFERENCES test_versions(id),
  content_hash TEXT NOT NULL, PRIMARY KEY(plan_id, test_version_id));
CREATE TABLE IF NOT EXISTS runs(
  id INTEGER PRIMARY KEY, tenant_id TEXT NOT NULL, plan_id INTEGER NOT NULL REFERENCES execution_plans(id),
  status TEXT NOT NULL DEFAULT 'running' CHECK(status IN ('running','completed','cancelled')),
  started_by TEXT NOT NULL, started_at TEXT NOT NULL, completed_at TEXT);
CREATE TABLE IF NOT EXISTS results(
  id INTEGER PRIMARY KEY, tenant_id TEXT NOT NULL, run_id INTEGER NOT NULL REFERENCES runs(id),
  test_version_id INTEGER NOT NULL REFERENCES test_versions(id),
  status TEXT NOT NULL CHECK(status IN ('pass','fail','error','skipped')),
  duration_ms INTEGER, error_message TEXT, artifacts TEXT NOT NULL DEFAULT '[]',
  reported_by TEXT NOT NULL, reported_at TEXT NOT NULL, UNIQUE(run_id, test_version_id));
CREATE TABLE IF NOT EXISTS failures(
  id INTEGER PRIMARY KEY, tenant_id TEXT NOT NULL, result_id INTEGER NOT NULL UNIQUE REFERENCES results(id),
  classification TEXT NOT NULL CHECK(classification IN ('assertion','environment','likely_flaky','unknown')),
  repair_eligible INTEGER NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS repairs(
  id INTEGER PRIMARY KEY, tenant_id TEXT NOT NULL, failure_id INTEGER NOT NULL REFERENCES failures(id),
  cycle INTEGER NOT NULL, diff TEXT NOT NULL, rationale TEXT, proposed_by TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','accepted','rejected')),
  decided_by TEXT, decision_comment TEXT, created_at TEXT NOT NULL, UNIQUE(failure_id, cycle));

CREATE TABLE IF NOT EXISTS gate_policies(
  tenant_id TEXT NOT NULL, pipeline_id TEXT NOT NULL, revision INTEGER NOT NULL,
  min_coverage REAL NOT NULL, min_pass_rate REAL NOT NULL, block_risk_tiers TEXT NOT NULL,
  created_by TEXT NOT NULL, created_at TEXT NOT NULL, PRIMARY KEY(tenant_id, pipeline_id, revision));
CREATE TABLE IF NOT EXISTS gate_evaluations(
  id INTEGER PRIMARY KEY, tenant_id TEXT NOT NULL, pipeline_id TEXT NOT NULL, policy_revision INTEGER NOT NULL,
  run_id INTEGER NOT NULL, verdict TEXT NOT NULL CHECK(verdict IN ('pass','warn','block')),
  metrics TEXT NOT NULL, reasons TEXT NOT NULL, evaluated_by TEXT NOT NULL, evaluated_at TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS audit_events(
  id INTEGER PRIMARY KEY, tenant_id TEXT NOT NULL, actor_id TEXT NOT NULL, event_type TEXT NOT NULL,
  payload TEXT NOT NULL, occurred_at TEXT NOT NULL, prev_hash TEXT NOT NULL, hash TEXT NOT NULL);

-- Immutability: approvals, audit log and gate policies are append-only.
CREATE TRIGGER IF NOT EXISTS approvals_no_update BEFORE UPDATE ON approvals
  BEGIN SELECT RAISE(ABORT,'approvals are immutable'); END;
CREATE TRIGGER IF NOT EXISTS approvals_no_delete BEFORE DELETE ON approvals
  BEGIN SELECT RAISE(ABORT,'approvals are immutable'); END;
CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit_events
  BEGIN SELECT RAISE(ABORT,'audit events are immutable'); END;
CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit_events
  BEGIN SELECT RAISE(ABORT,'audit events are immutable'); END;
CREATE TRIGGER IF NOT EXISTS policy_no_update BEFORE UPDATE ON gate_policies
  BEGIN SELECT RAISE(ABORT,'gate policy revisions are immutable'); END;
CREATE TRIGGER IF NOT EXISTS policy_no_delete BEFORE DELETE ON gate_policies
  BEGIN SELECT RAISE(ABORT,'gate policy revisions are immutable'); END;

-- Approved test content is frozen.
CREATE TRIGGER IF NOT EXISTS tv_frozen BEFORE UPDATE OF definition, content_hash ON test_versions
  WHEN OLD.status = 'approved'
  BEGIN SELECT RAISE(ABORT,'approved test versions are frozen'); END;
CREATE TRIGGER IF NOT EXISTS tv_no_reapprove BEFORE UPDATE OF status ON test_versions
  WHEN OLD.status <> 'pending'
  BEGIN SELECT RAISE(ABORT,'decision already made on this test version'); END;

-- Hard gate: unapproved tests can never be planned or have results.
CREATE TRIGGER IF NOT EXISTS plan_items_approved BEFORE INSERT ON plan_items
  WHEN (SELECT status FROM test_versions WHERE id = NEW.test_version_id) <> 'approved'
  BEGIN SELECT RAISE(ABORT,'test version is not approved'); END;
CREATE TRIGGER IF NOT EXISTS results_approved BEFORE INSERT ON results
  WHEN (SELECT status FROM test_versions WHERE id = NEW.test_version_id) <> 'approved'
  BEGIN SELECT RAISE(ABORT,'test version is not approved'); END;
CREATE TRIGGER IF NOT EXISTS repairs_cap BEFORE INSERT ON repairs
  WHEN NEW.cycle > 3
  BEGIN SELECT RAISE(ABORT,'repair cycle cap exceeded'); END;
"""


class PlatformError(Exception):
    """Business-rule violation; message is safe to show to the caller."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _canon(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


_SECRET_RE = re.compile(
    r"(?i)(api[_-]?key|secret|password|passwd|token|bearer)\s*[:=]\s*\S+|AKIA[0-9A-Z]{16}|-----BEGIN [A-Z ]*PRIVATE KEY-----"
)


def redact(text: str | None) -> str | None:
    """Guardrail (design sec 6/9): never persist obvious secrets in test artifacts."""
    return None if text is None else _SECRET_RE.sub("[REDACTED]", text)


class Platform:
    def __init__(self, path: str | None = None):
        self.path = path or os.environ.get("TP_DB", "testplatform.db")
        conn = sqlite3.connect(self.path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)
        finally:
            conn.close()

    # ---- plumbing -------------------------------------------------------
    @contextmanager
    def _tx(self):
        conn = sqlite3.connect(self.path, isolation_level=None, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA journal_mode=WAL")
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def _actor(self, c, actor_id: str, *roles: str) -> sqlite3.Row:
        row = c.execute("SELECT * FROM actors WHERE id=?", (actor_id,)).fetchone()
        if not row:
            raise PlatformError("unknown actor")
        if roles and row["role"] not in roles and row["role"] != "admin":
            raise PlatformError(f"role '{row['role']}' may not perform this action (needs one of {sorted(roles)})")
        return row

    def _audit(self, c, tenant_id: str, actor_id: str, event_type: str, payload: dict):
        prev = c.execute(
            "SELECT hash FROM audit_events WHERE tenant_id=? ORDER BY id DESC LIMIT 1", (tenant_id,)
        ).fetchone()
        prev_hash = prev["hash"] if prev else "GENESIS"
        ts = _now()
        body = _canon([tenant_id, actor_id, event_type, payload, ts, prev_hash])
        h = hashlib.sha256(body.encode()).hexdigest()
        c.execute(
            "INSERT INTO audit_events(tenant_id,actor_id,event_type,payload,occurred_at,prev_hash,hash) VALUES(?,?,?,?,?,?,?)",
            (tenant_id, actor_id, event_type, _canon(payload), ts, prev_hash, h),
        )

    # ---- administration (CLI only; not exposed through MCP) ---------------
    def create_tenant(self, tenant_id: str, name: str):
        with self._tx() as c:
            c.execute("INSERT INTO tenants VALUES(?,?,?)", (tenant_id, name, _now()))

    def add_actor(self, actor_id: str, tenant_id: str, role: str):
        if role not in ROLES:
            raise PlatformError(f"role must be one of {sorted(ROLES)}")
        with self._tx() as c:
            c.execute("INSERT INTO actors VALUES(?,?,?,?)", (actor_id, tenant_id, role, _now()))

    def add_environment(self, tenant_id: str, name: str):
        with self._tx() as c:
            c.execute("INSERT OR IGNORE INTO environments VALUES(?,?)", (tenant_id, name))

    # ---- requirements -----------------------------------------------------
    def ingest_requirement(self, actor_id, external_id, title, acceptance_criteria, risk_tier="medium",
                           source_url=None, source_revision=None, idempotency_key=None):
        if risk_tier not in RISK_TIERS:
            raise PlatformError(f"risk_tier must be one of {sorted(RISK_TIERS)}")
        with self._tx() as c:
            a = self._actor(c, actor_id, "author")
            t = a["tenant_id"]
            if idempotency_key:
                dup = c.execute(
                    "SELECT requirement_id, revision FROM requirement_revisions WHERE tenant_id=? AND idempotency_key=?",
                    (t, idempotency_key)).fetchone()
                if dup:
                    return {"requirement_id": dup["requirement_id"], "revision": dup["revision"], "duplicate": True}
            req = c.execute("SELECT * FROM requirements WHERE tenant_id=? AND external_id=?", (t, external_id)).fetchone()
            if req:
                rev = req["current_revision"] + 1
                c.execute("UPDATE requirements SET title=?, risk_tier=?, source_url=?, current_revision=? WHERE id=?",
                          (title, risk_tier, source_url, rev, req["id"]))
                rid = req["id"]
            else:
                rev = 1
                rid = c.execute(
                    "INSERT INTO requirements(tenant_id,external_id,title,risk_tier,source_url,current_revision,created_at) VALUES(?,?,?,?,?,?,?)",
                    (t, external_id, title, risk_tier, source_url, rev, _now())).lastrowid
            c.execute("INSERT INTO requirement_revisions VALUES(?,?,?,?,?,?,?)",
                      (rid, rev, source_revision, _canon(acceptance_criteria), idempotency_key, t, _now()))
            self._audit(c, t, actor_id, "requirement.changed", {"requirement_id": rid, "revision": rev})
            return {"requirement_id": rid, "revision": rev, "duplicate": False}

    def _req(self, c, tenant_id, requirement_id):
        r = c.execute("SELECT * FROM requirements WHERE id=? AND tenant_id=?", (requirement_id, tenant_id)).fetchone()
        if not r:
            raise PlatformError("requirement not found")  # same message cross-tenant: no existence leak
        return r

    def list_requirements(self, actor_id):
        with self._tx() as c:
            a = self._actor(c, actor_id)
            rows = c.execute(
                """SELECT r.id, r.external_id, r.title, r.risk_tier, r.current_revision, rr.acceptance_criteria
                   FROM requirements r JOIN requirement_revisions rr
                     ON rr.requirement_id=r.id AND rr.revision=r.current_revision
                   WHERE r.tenant_id=? ORDER BY r.id""", (a["tenant_id"],)).fetchall()
            return [{**dict(r), "acceptance_criteria": json.loads(r["acceptance_criteria"])} for r in rows]

    # ---- proposals --------------------------------------------------------
    def _check_evidence(self, c, tenant_id, evidence_refs):
        if not evidence_refs:
            raise PlatformError("evidence_refs required: uncited proposals are rejected")
        for ref in evidence_refs:
            ok = c.execute("SELECT 1 FROM requirements WHERE tenant_id=? AND external_id=?", (tenant_id, ref)).fetchone()
            if not ok:
                raise PlatformError(f"evidence ref '{ref}' does not match an authorized requirement")

    def propose_test(self, actor_id, requirement_id, name, framework, definition, evidence_refs, rationale=None):
        if framework not in FRAMEWORKS:
            raise PlatformError(f"framework must be one of {sorted(FRAMEWORKS)}")
        with self._tx() as c:
            a = self._actor(c, actor_id, "author")
            t = a["tenant_id"]
            req = self._req(c, t, requirement_id)
            self._check_evidence(c, t, evidence_refs)
            tc = c.execute("INSERT INTO test_cases(tenant_id,requirement_id,name,framework,created_at) VALUES(?,?,?,?,?)",
                           (t, requirement_id, name, framework, _now())).lastrowid
            return self._new_version(c, a, tc, 1, req["current_revision"], definition, evidence_refs, rationale)

    def revise_test(self, actor_id, test_case_id, definition, evidence_refs, rationale=None):
        with self._tx() as c:
            a = self._actor(c, actor_id, "author")
            t = a["tenant_id"]
            tc = c.execute("SELECT * FROM test_cases WHERE id=? AND tenant_id=?", (test_case_id, t)).fetchone()
            if not tc:
                raise PlatformError("test case not found")
            last = c.execute("SELECT * FROM test_versions WHERE test_case_id=? ORDER BY version DESC LIMIT 1", (tc["id"],)).fetchone()
            if last["status"] != "changes_requested":
                raise PlatformError(f"can only revise after 'request_changes' (latest version is '{last['status']}')")
            if tc["regen_count"] >= MAX_REGEN_CYCLES:
                raise PlatformError(f"regeneration cap ({MAX_REGEN_CYCLES}) reached: manual intervention required")
            self._check_evidence(c, t, evidence_refs)
            req = self._req(c, t, tc["requirement_id"])
            return self._new_version(c, a, tc["id"], last["version"] + 1, req["current_revision"], definition, evidence_refs, rationale)

    def _new_version(self, c, a, tc_id, version, req_rev, definition, evidence_refs, rationale):
        definition = redact(definition)
        h = hashlib.sha256(_canon([definition, sorted(evidence_refs)]).encode()).hexdigest()
        vid = c.execute(
            """INSERT INTO test_versions(tenant_id,test_case_id,version,requirement_revision,definition,content_hash,
               evidence_refs,rationale,proposed_by,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (a["tenant_id"], tc_id, version, req_rev, definition, h, _canon(evidence_refs), redact(rationale), a["id"], _now())).lastrowid
        self._audit(c, a["tenant_id"], a["id"], "proposal.ready", {"test_version_id": vid, "test_case_id": tc_id, "version": version})
        return {"test_case_id": tc_id, "test_version_id": vid, "version": version, "status": "pending"}

    def list_proposals(self, actor_id, status="pending"):
        with self._tx() as c:
            a = self._actor(c, actor_id)
            rows = c.execute(
                """SELECT v.id test_version_id, v.test_case_id, v.version, v.status, v.proposed_by, tc.name, tc.framework,
                          tc.requirement_id, tc.regen_count
                   FROM test_versions v JOIN test_cases tc ON tc.id=v.test_case_id
                   WHERE v.tenant_id=? AND (?='all' OR v.status=?) ORDER BY v.id""",
                (a["tenant_id"], status, status)).fetchall()
            return [dict(r) for r in rows]

    def get_proposal(self, actor_id, test_version_id):
        with self._tx() as c:
            a = self._actor(c, actor_id)
            r = c.execute(
                """SELECT v.*, tc.name, tc.framework, tc.requirement_id, tc.regen_count FROM test_versions v
                   JOIN test_cases tc ON tc.id=v.test_case_id WHERE v.id=? AND v.tenant_id=?""",
                (test_version_id, a["tenant_id"])).fetchone()
            if not r:
                raise PlatformError("proposal not found")
            d = dict(r)
            d["evidence_refs"] = json.loads(d["evidence_refs"])
            d["approvals"] = [dict(x) for x in c.execute(
                "SELECT decision, reviewer_id, comment, decided_at FROM approvals WHERE test_version_id=? ORDER BY id", (r["id"],))]
            return d

    def decide_proposal(self, actor_id, test_version_id, decision, comment=None, expected_status="pending"):
        if decision not in ("approve", "reject", "request_changes"):
            raise PlatformError("decision must be approve, reject or request_changes")
        with self._tx() as c:
            a = self._actor(c, actor_id, "reviewer")
            t = a["tenant_id"]
            v = c.execute("SELECT * FROM test_versions WHERE id=? AND tenant_id=?", (test_version_id, t)).fetchone()
            if not v:
                raise PlatformError("proposal not found")
            if v["status"] != expected_status:  # optimistic locking
                raise PlatformError(f"stale decision: proposal is '{v['status']}', expected '{expected_status}'")
            if v["proposed_by"] == actor_id:
                raise PlatformError("separation of duties: proposer cannot review their own proposal")
            req = self._req(c, t, c.execute("SELECT requirement_id FROM test_cases WHERE id=?", (v["test_case_id"],)).fetchone()[0])
            if decision == "approve" and v["requirement_revision"] != req["current_revision"]:
                raise PlatformError("requirement changed since proposal was generated; request changes instead (stale source)")
            new_status = {"approve": "approved", "reject": "rejected", "request_changes": "changes_requested"}[decision]
            c.execute("INSERT INTO approvals(tenant_id,test_version_id,decision,reviewer_id,comment,content_hash,decided_at) VALUES(?,?,?,?,?,?,?)",
                      (t, v["id"], decision, actor_id, comment, v["content_hash"], _now()))
            c.execute("UPDATE test_versions SET status=? WHERE id=?", (new_status, v["id"]))
            if decision == "request_changes":
                c.execute("UPDATE test_cases SET regen_count=regen_count+1 WHERE id=?", (v["test_case_id"],))
            self._audit(c, t, actor_id, "proposal.approved" if decision == "approve" else f"proposal.{new_status}",
                        {"test_version_id": v["id"], "content_hash": v["content_hash"]})
            cap = decision == "request_changes" and c.execute(
                "SELECT regen_count FROM test_cases WHERE id=?", (v["test_case_id"],)).fetchone()[0] >= MAX_REGEN_CYCLES
            return {"test_version_id": v["id"], "status": new_status, "manual_intervention_required": bool(cap)}

    # ---- execution --------------------------------------------------------
    def create_plan(self, actor_id, name, test_version_ids, environment):
        if not test_version_ids:
            raise PlatformError("plan needs at least one test version")
        with self._tx() as c:
            a = self._actor(c, actor_id, "operator")
            t = a["tenant_id"]
            if not c.execute("SELECT 1 FROM environments WHERE tenant_id=? AND name=?", (t, environment)).fetchone():
                raise PlatformError(f"environment '{environment}' is not on the tenant allowlist")
            pid = c.execute("INSERT INTO execution_plans(tenant_id,name,environment,created_by,created_at) VALUES(?,?,?,?,?)",
                            (t, name, environment, actor_id, _now())).lastrowid
            for vid in dict.fromkeys(test_version_ids):
                v = c.execute("SELECT * FROM test_versions WHERE id=? AND tenant_id=?", (vid, t)).fetchone()
                if not v:
                    raise PlatformError(f"test version {vid} not found")
                if v["status"] != "approved":
                    raise PlatformError(f"test version {vid} is '{v['status']}', not approved: unapproved tests cannot run")
                c.execute("INSERT INTO plan_items VALUES(?,?,?)", (pid, vid, v["content_hash"]))
            self._audit(c, t, actor_id, "plan.created", {"plan_id": pid, "tests": test_version_ids, "environment": environment})
            return {"plan_id": pid, "tests": len(set(test_version_ids))}

    def start_run(self, actor_id, plan_id):
        with self._tx() as c:
            a = self._actor(c, actor_id, "operator")
            t = a["tenant_id"]
            if not c.execute("SELECT 1 FROM execution_plans WHERE id=? AND tenant_id=?", (plan_id, t)).fetchone():
                raise PlatformError("plan not found")
            # re-verify approval + frozen hash at execution time
            bad = c.execute(
                """SELECT p.test_version_id FROM plan_items p JOIN test_versions v ON v.id=p.test_version_id
                   WHERE p.plan_id=? AND (v.status<>'approved' OR v.content_hash<>p.content_hash)""", (plan_id,)).fetchall()
            if bad:
                raise PlatformError(f"plan contains tests no longer approved/unchanged: {[b[0] for b in bad]}")
            rid = c.execute("INSERT INTO runs(tenant_id,plan_id,started_by,started_at) VALUES(?,?,?,?)", (t, plan_id, actor_id, _now())).lastrowid
            self._audit(c, t, actor_id, "run.started", {"run_id": rid, "plan_id": plan_id})
            return {"run_id": rid, "tests": [r[0] for r in c.execute("SELECT test_version_id FROM plan_items WHERE plan_id=?", (plan_id,))]}

    def report_result(self, actor_id, run_id, test_version_id, status, duration_ms=None, error_message=None, artifacts=None):
        with self._tx() as c:
            a = self._actor(c, actor_id, "operator")
            t = a["tenant_id"]
            run = c.execute("SELECT * FROM runs WHERE id=? AND tenant_id=?", (run_id, t)).fetchone()
            if not run:
                raise PlatformError("run not found")
            if run["status"] != "running":
                raise PlatformError(f"run is {run['status']}")
            if not c.execute("SELECT 1 FROM plan_items WHERE plan_id=? AND test_version_id=?", (run["plan_id"], test_version_id)).fetchone():
                raise PlatformError("test version is not part of this run's plan")
            try:
                rid = c.execute(
                    "INSERT INTO results(tenant_id,run_id,test_version_id,status,duration_ms,error_message,artifacts,reported_by,reported_at) VALUES(?,?,?,?,?,?,?,?,?)",
                    (t, run_id, test_version_id, status, duration_ms, redact(error_message), _canon(artifacts or []), actor_id, _now())).lastrowid
            except sqlite3.IntegrityError as e:
                raise PlatformError(f"invalid result: {e}")
            return {"result_id": rid}

    def complete_run(self, actor_id, run_id):
        with self._tx() as c:
            a = self._actor(c, actor_id, "operator")
            t = a["tenant_id"]
            run = c.execute("SELECT * FROM runs WHERE id=? AND tenant_id=?", (run_id, t)).fetchone()
            if not run or run["status"] != "running":
                raise PlatformError("run not found or not running")
            missing = c.execute(
                """SELECT p.test_version_id FROM plan_items p LEFT JOIN results r
                   ON r.run_id=? AND r.test_version_id=p.test_version_id WHERE p.plan_id=? AND r.id IS NULL""",
                (run_id, run["plan_id"])).fetchall()
            if missing:
                raise PlatformError(f"results missing for test versions {[m[0] for m in missing]}")
            c.execute("UPDATE runs SET status='completed', completed_at=? WHERE id=?", (_now(), run_id))
            fails = []
            for r in c.execute("SELECT * FROM results WHERE run_id=? AND status IN ('fail','error')", (run_id,)).fetchall():
                cls = self._classify(c, r)
                cur = c.execute("INSERT INTO failures(tenant_id,result_id,classification,repair_eligible,created_at) VALUES(?,?,?,?,?)",
                                (t, r["id"], cls, int(cls in ("assertion", "unknown")), _now()))
                fails.append({"failure_id": cur.lastrowid, "result_id": r["id"], "classification": cls})
                self._audit(c, t, actor_id, "failure.classified", fails[-1])
            self._audit(c, t, actor_id, "run.completed", {"run_id": run_id, "failures": len(fails)})
            return {"run_id": run_id, "status": "completed", "failures": fails}

    @staticmethod
    def _classify(c, r) -> str:
        """Deterministic parser (design sec 4 layer 6). Flaky: same test version has passed in another run."""
        msg = (r["error_message"] or "").lower()
        passed_before = c.execute(
            "SELECT 1 FROM results WHERE test_version_id=? AND status='pass' AND id<>? AND tenant_id=?",
            (r["test_version_id"], r["id"], r["tenant_id"])).fetchone()
        if passed_before:
            return "likely_flaky"
        if re.search(r"timeout|timed out|econnrefused|econnreset|dns|\b50[234]\b|unreachable|net::err", msg):
            return "environment"
        if re.search(r"assert|expect|mismatch|not equal|received|expected", msg):
            return "assertion"
        return "unknown"

    def get_run(self, actor_id, run_id):
        with self._tx() as c:
            a = self._actor(c, actor_id)
            run = c.execute("SELECT * FROM runs WHERE id=? AND tenant_id=?", (run_id, a["tenant_id"])).fetchone()
            if not run:
                raise PlatformError("run not found")
            res = [dict(x) for x in c.execute(
                """SELECT r.id result_id, r.test_version_id, r.status, r.duration_ms, r.error_message, f.id failure_id, f.classification
                   FROM results r LEFT JOIN failures f ON f.result_id=r.id WHERE r.run_id=?""", (run_id,))]
            return {**dict(run), "results": res}

    # ---- repairs ----------------------------------------------------------
    def propose_repair(self, actor_id, failure_id, diff, rationale=None):
        with self._tx() as c:
            a = self._actor(c, actor_id, "author")
            t = a["tenant_id"]
            f = c.execute("SELECT * FROM failures WHERE id=? AND tenant_id=?", (failure_id, t)).fetchone()
            if not f:
                raise PlatformError("failure not found")
            if not f["repair_eligible"]:
                raise PlatformError(f"failures classified '{f['classification']}' are not repair-eligible (reproduce/stabilize first)")
            if c.execute("SELECT 1 FROM repairs WHERE failure_id=? AND status='pending'", (failure_id,)).fetchone():
                raise PlatformError("a repair proposal is already pending review")
            if c.execute("SELECT 1 FROM repairs WHERE failure_id=? AND status='accepted'", (failure_id,)).fetchone():
                raise PlatformError("failure already has an accepted repair")
            cycle = c.execute("SELECT COUNT(*) FROM repairs WHERE failure_id=?", (failure_id,)).fetchone()[0] + 1
            if cycle > MAX_REPAIR_CYCLES:
                raise PlatformError(f"repair cap ({MAX_REPAIR_CYCLES}) reached: manual review required")
            rid = c.execute("INSERT INTO repairs(tenant_id,failure_id,cycle,diff,rationale,proposed_by,created_at) VALUES(?,?,?,?,?,?,?)",
                            (t, failure_id, cycle, redact(diff), redact(rationale), actor_id, _now())).lastrowid
            self._audit(c, t, actor_id, "repair.proposed", {"repair_id": rid, "failure_id": failure_id, "cycle": cycle})
            return {"repair_id": rid, "cycle": cycle, "remaining_cycles": MAX_REPAIR_CYCLES - cycle}

    def decide_repair(self, actor_id, repair_id, decision, comment=None):
        if decision not in ("accept", "reject"):
            raise PlatformError("decision must be accept or reject")
        with self._tx() as c:
            a = self._actor(c, actor_id, "repair_reviewer")  # separate permission from test approval
            t = a["tenant_id"]
            rp = c.execute("SELECT * FROM repairs WHERE id=? AND tenant_id=?", (repair_id, t)).fetchone()
            if not rp:
                raise PlatformError("repair not found")
            if rp["status"] != "pending":
                raise PlatformError(f"repair already {rp['status']}")
            if rp["proposed_by"] == actor_id:
                raise PlatformError("separation of duties: proposer cannot decide own repair")
            st = "accepted" if decision == "accept" else "rejected"
            c.execute("UPDATE repairs SET status=?, decided_by=?, decision_comment=? WHERE id=?", (st, actor_id, comment, repair_id))
            self._audit(c, t, actor_id, f"repair.{st}", {"repair_id": repair_id})
            return {"repair_id": repair_id, "status": st}

    # ---- coverage & gates -------------------------------------------------
    def coverage(self, actor_id):
        with self._tx() as c:
            a = self._actor(c, actor_id)
            return self._coverage(c, a["tenant_id"])

    @staticmethod
    def _coverage(c, t):
        reqs = c.execute(
            """SELECT r.id, r.external_id, rr.acceptance_criteria,
                 EXISTS(SELECT 1 FROM test_cases tc JOIN test_versions v ON v.test_case_id=tc.id
                        WHERE tc.requirement_id=r.id AND v.status='approved' AND v.requirement_revision=r.current_revision) AS covered
               FROM requirements r JOIN requirement_revisions rr ON rr.requirement_id=r.id AND rr.revision=r.current_revision
               WHERE r.tenant_id=?""", (t,)).fetchall()
        eligible = [r for r in reqs if json.loads(r["acceptance_criteria"])]  # needs acceptance criteria
        covered = [r for r in eligible if r["covered"]]
        return {
            "eligible": len(eligible), "covered": len(covered),
            "coverage": (len(covered) / len(eligible)) if eligible else 0.0,
            "uncovered": [r["external_id"] for r in eligible if not r["covered"]],
            "ineligible_missing_criteria": [r["external_id"] for r in reqs if not json.loads(r["acceptance_criteria"])],
        }

    def set_gate_policy(self, actor_id, pipeline_id, min_coverage=0.8, min_pass_rate=1.0, block_risk_tiers=("critical", "high")):
        if not (0 <= min_coverage <= 1 and 0 <= min_pass_rate <= 1):
            raise PlatformError("thresholds must be within [0,1]")
        with self._tx() as c:
            a = self._actor(c, actor_id)
            if a["role"] != "admin":
                raise PlatformError("only admins may change gate policy")
            t = a["tenant_id"]
            rev = (c.execute("SELECT MAX(revision) FROM gate_policies WHERE tenant_id=? AND pipeline_id=?", (t, pipeline_id)).fetchone()[0] or 0) + 1
            c.execute("INSERT INTO gate_policies VALUES(?,?,?,?,?,?,?,?)",
                      (t, pipeline_id, rev, min_coverage, min_pass_rate, ",".join(block_risk_tiers), actor_id, _now()))
            self._audit(c, t, actor_id, "gate.policy_set", {"pipeline_id": pipeline_id, "revision": rev})
            return {"pipeline_id": pipeline_id, "revision": rev}

    def evaluate_gate(self, actor_id, pipeline_id, run_id):
        """Deterministic verdict from stored data + immutable policy; no model judgment."""
        with self._tx() as c:
            a = self._actor(c, actor_id, "operator", "auditor")
            t = a["tenant_id"]
            pol = c.execute("SELECT * FROM gate_policies WHERE tenant_id=? AND pipeline_id=? ORDER BY revision DESC LIMIT 1", (t, pipeline_id)).fetchone()
            if not pol:
                raise PlatformError("no gate policy configured for pipeline (fail closed)")
            run = c.execute("SELECT * FROM runs WHERE id=? AND tenant_id=?", (run_id, t)).fetchone()
            if not run or run["status"] != "completed":
                raise PlatformError("run not found or not completed")
            rows = c.execute(
                """SELECT r.status, rq.risk_tier, f.classification FROM results r
                   JOIN test_versions v ON v.id=r.test_version_id JOIN test_cases tc ON tc.id=v.test_case_id
                   JOIN requirements rq ON rq.id=tc.requirement_id LEFT JOIN failures f ON f.result_id=r.id
                   WHERE r.run_id=?""", (run_id,)).fetchall()
            executed = [r for r in rows if r["status"] != "skipped"]
            pass_rate = (sum(r["status"] == "pass" for r in executed) / len(executed)) if executed else 0.0
            blocked_tiers = set(pol["block_risk_tiers"].split(","))
            crit = [r for r in rows if r["status"] in ("fail", "error") and r["risk_tier"] in blocked_tiers and r["classification"] != "likely_flaky"]
            flaky = [r for r in rows if r["classification"] == "likely_flaky"]
            cov = self._coverage(c, t)
            reasons = []
            if not executed:
                reasons.append("no executed tests")
            if pass_rate < pol["min_pass_rate"]:
                reasons.append(f"pass rate {pass_rate:.2f} < {pol['min_pass_rate']:.2f}")
            if cov["coverage"] < pol["min_coverage"]:
                reasons.append(f"coverage {cov['coverage']:.2f} < {pol['min_coverage']:.2f}")
            if crit:
                reasons.append(f"{len(crit)} failure(s) in blocking risk tiers {sorted(blocked_tiers)}")
            verdict = "block" if reasons else ("warn" if flaky else "pass")
            if flaky and not reasons:
                reasons.append(f"{len(flaky)} likely-flaky failure(s)")
            metrics = {"pass_rate": pass_rate, "coverage": cov["coverage"], "critical_failures": len(crit), "flaky_failures": len(flaky)}
            c.execute("INSERT INTO gate_evaluations(tenant_id,pipeline_id,policy_revision,run_id,verdict,metrics,reasons,evaluated_by,evaluated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                      (t, pipeline_id, pol["revision"], run_id, verdict, _canon(metrics), _canon(reasons), actor_id, _now()))
            self._audit(c, t, actor_id, "gate.evaluated", {"pipeline_id": pipeline_id, "run_id": run_id, "verdict": verdict, "policy_revision": pol["revision"]})
            return {"verdict": verdict, "policy_revision": pol["revision"], "metrics": metrics, "reasons": reasons}

    # ---- audit ------------------------------------------------------------
    def audit_log(self, actor_id, limit=50):
        with self._tx() as c:
            a = self._actor(c, actor_id, "auditor")
            rows = c.execute("SELECT id,actor_id,event_type,payload,occurred_at FROM audit_events WHERE tenant_id=? ORDER BY id DESC LIMIT ?",
                             (a["tenant_id"], min(max(limit, 1), 500))).fetchall()
            return [{**dict(r), "payload": json.loads(r["payload"])} for r in rows]

    def verify_audit_chain(self, actor_id):
        with self._tx() as c:
            a = self._actor(c, actor_id, "auditor")
            t = a["tenant_id"]
            prev = "GENESIS"
            n = 0
            for r in c.execute("SELECT * FROM audit_events WHERE tenant_id=? ORDER BY id", (t,)):
                body = _canon([t, r["actor_id"], r["event_type"], json.loads(r["payload"]), r["occurred_at"], prev])
                if r["prev_hash"] != prev or hashlib.sha256(body.encode()).hexdigest() != r["hash"]:
                    return {"valid": False, "broken_at_event": r["id"], "events": n}
                prev = r["hash"]
                n += 1
            return {"valid": True, "events": n}
