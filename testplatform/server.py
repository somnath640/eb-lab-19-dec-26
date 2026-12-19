"""MCP server exposing the test-automation platform. Run: python -m testplatform.server

Identity: every tool takes `actor_id`. The tenant and role are looked up from the
actors table, never taken from arguments, so a caller cannot name another tenant.
NOTE: over stdio the actor_id is asserted by the client (no authentication). For a
shared deployment put OIDC/token auth in front (design sec 9) and derive actor_id
from the verified token instead of a tool argument.
"""
from __future__ import annotations

import functools

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .core import Platform, PlatformError

mcp = MCPServer(
    "test-automation-platform",
    instructions=(
        "Governed E2E test platform. Flow: ingest_requirement -> propose_test (cited) -> human decide_proposal -> "
        "create_execution_plan -> start_run -> report_result -> complete_run -> evaluate_gate. "
        "Unapproved tests cannot run. Max 3 regeneration and 3 repair cycles. Never self-approve."
    ),
)
_p: Platform | None = None


def tool():
    """Register an MCP tool; business-rule violations reach the client as readable tool errors."""
    def deco(fn):
        @functools.wraps(fn)
        def wrapper(*a, **k):
            try:
                return fn(*a, **k)
            except PlatformError as e:
                raise ToolError(str(e)) from None
        return mcp.tool()(wrapper)
    return deco


def platform() -> Platform:
    global _p
    if _p is None:
        _p = Platform()
    return _p


# ---- requirements --------------------------------------------------------
@tool()
def ingest_requirement(actor_id: str, external_id: str, title: str, acceptance_criteria: list[str],
                       risk_tier: str = "medium", source_url: str | None = None,
                       source_revision: str | None = None, idempotency_key: str | None = None) -> dict:
    """Create or update (new revision) a requirement. Idempotent on idempotency_key. Role: author."""
    return platform().ingest_requirement(actor_id, external_id, title, acceptance_criteria, risk_tier,
                                         source_url, source_revision, idempotency_key)


@tool()
def list_requirements(actor_id: str) -> list[dict]:
    """List current requirements for the actor's tenant."""
    return platform().list_requirements(actor_id)


@tool()
def coverage_report(actor_id: str) -> dict:
    """Requirements-to-approved-test coverage (approved tests on the current requirement revision / eligible requirements)."""
    return platform().coverage(actor_id)


# ---- proposals -----------------------------------------------------------
@tool()
def propose_test(actor_id: str, requirement_id: int, name: str, framework: str, definition: str,
                 evidence_refs: list[str], rationale: str | None = None) -> dict:
    """Propose a test for a requirement. evidence_refs must cite requirement external_ids (uncited proposals are rejected). Role: author."""
    return platform().propose_test(actor_id, requirement_id, name, framework, definition, evidence_refs, rationale)


@tool()
def revise_test(actor_id: str, test_case_id: int, definition: str, evidence_refs: list[str],
                rationale: str | None = None) -> dict:
    """Submit a new version after a reviewer requested changes. Capped at 3 cycles. Role: author."""
    return platform().revise_test(actor_id, test_case_id, definition, evidence_refs, rationale)


@tool()
def list_proposals(actor_id: str, status: str = "pending") -> list[dict]:
    """List test versions by status: pending, approved, rejected, changes_requested, or all."""
    return platform().list_proposals(actor_id, status)


@tool()
def get_proposal(actor_id: str, test_version_id: int) -> dict:
    """Full proposal with evidence refs and decision history."""
    return platform().get_proposal(actor_id, test_version_id)


@tool()
def decide_proposal(actor_id: str, test_version_id: int, decision: str, comment: str | None = None,
                    expected_status: str = "pending") -> dict:
    """Approve / reject / request_changes. Role: reviewer (not the proposer). Optimistic lock via expected_status."""
    return platform().decide_proposal(actor_id, test_version_id, decision, comment, expected_status)


# ---- execution -----------------------------------------------------------
@tool()
def create_execution_plan(actor_id: str, name: str, test_version_ids: list[int], environment: str) -> dict:
    """Freeze a plan of APPROVED test versions for an allowlisted environment. Role: operator."""
    return platform().create_plan(actor_id, name, test_version_ids, environment)


@tool()
def start_run(actor_id: str, plan_id: int) -> dict:
    """Start a run; re-verifies approvals and frozen content hashes. Role: operator."""
    return platform().start_run(actor_id, plan_id)


@tool()
def report_result(actor_id: str, run_id: int, test_version_id: int, status: str, duration_ms: int | None = None,
                  error_message: str | None = None, artifacts: list[str] | None = None) -> dict:
    """Record one test result (pass/fail/error/skipped) from a runner. Secrets in error text are redacted. Role: operator."""
    return platform().report_result(actor_id, run_id, test_version_id, status, duration_ms, error_message, artifacts)


@tool()
def complete_run(actor_id: str, run_id: int) -> dict:
    """Close a run once every planned test has a result; classifies failures (assertion/environment/likely_flaky/unknown)."""
    return platform().complete_run(actor_id, run_id)


@tool()
def get_run(actor_id: str, run_id: int) -> dict:
    """Run state with results and failure classifications."""
    return platform().get_run(actor_id, run_id)


# ---- repairs -------------------------------------------------------------
@tool()
def propose_repair(actor_id: str, failure_id: int, diff: str, rationale: str | None = None) -> dict:
    """Propose a patch for an eligible failure (not environment/flaky). Max 3 cycles per failure. Role: author."""
    return platform().propose_repair(actor_id, failure_id, diff, rationale)


@tool()
def decide_repair(actor_id: str, repair_id: int, decision: str, comment: str | None = None) -> dict:
    """Accept or reject a repair. Role: repair_reviewer (separate permission, not the proposer)."""
    return platform().decide_repair(actor_id, repair_id, decision, comment)


# ---- gates & audit -------------------------------------------------------
@tool()
def set_gate_policy(actor_id: str, pipeline_id: str, min_coverage: float = 0.8, min_pass_rate: float = 1.0,
                    block_risk_tiers: list[str] = ["critical", "high"]) -> dict:
    """Publish a new immutable policy revision. Role: admin."""
    return platform().set_gate_policy(actor_id, pipeline_id, min_coverage, min_pass_rate, tuple(block_risk_tiers))


@tool()
def evaluate_gate(actor_id: str, pipeline_id: str, run_id: int) -> dict:
    """Deterministic pass/warn/block verdict for a completed run under the latest policy. Fails closed with no policy."""
    return platform().evaluate_gate(actor_id, pipeline_id, run_id)


@tool()
def audit_log(actor_id: str, limit: int = 50) -> list[dict]:
    """Recent audit events (newest first). Role: auditor."""
    return platform().audit_log(actor_id, limit)


@tool()
def verify_audit_chain(actor_id: str) -> dict:
    """Verify the tamper-evident hash chain of the tenant's audit log. Role: auditor."""
    return platform().verify_audit_chain(actor_id)


def main():
    mcp.run("stdio")


if __name__ == "__main__":
    main()
