"""MCP server for the fraud copilot (stdio): python -m fraud.mcp_server   (FRAUD_DB selects the SQLite file)
By design the copilot can only RECOMMEND over MCP. Recording a human decision is exposed only when FRAUD_MCP_ALLOW_DECISIONS=1
(set it for a human-operated client, never for an autonomous agent)."""
from __future__ import annotations
import functools, os
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from . import agent, api
from .simulator import open_world, Simulator

mcp = MCPServer("fraud-investigation-copilot", instructions="Investigate fraud alerts: investigate_alert -> read the brief -> a HUMAN analyst decides. Never claim an alert is approved/declined; you only recommend.")
_db = None
def db():
    global _db
    if _db is None: _db = open_world(os.environ.get("FRAUD_DB", "fraud_live.db"))
    return _db

def tool(readonly=False):
    def deco(fn):
        @functools.wraps(fn)
        def w(*a, **k):
            try: return fn(*a, **k)
            except (ValueError, KeyError, agent.Unavailable) as e: raise ToolError(str(e)) from None
        return mcp.tool()(w)
    return deco

@tool()
def list_alerts(status: str | None = None, limit: int = 20) -> list[dict]:
    """Recent alerts with the latest recommendation. status: new|briefed|decided."""
    return api.list_alerts(db(), status, min(limit, 100))

@tool()
def get_alert_detail(alert_id: int) -> dict:
    """Alert, latest brief (findings with evidence ids T<n>, policy citations, flags), tool-call log, and any human decision."""
    return api.alert_detail(db(), alert_id)

@tool()
def investigate_alert(alert_id: int, version: str | None = None) -> dict:
    """Run the agent on an alert (active version unless given). Returns the brief. Recommendation only; a human must decide."""
    return agent.investigate(db(), alert_id, version, purpose="replay" if version else "live")

@tool()
def compare_versions(alert_id: int) -> dict:
    """Run the same alert under v1 and v2 to show how behaviour differs."""
    return api.replay(db(), alert_id)

@tool()
def list_agent_versions() -> dict:
    """Versions, thresholds, which is active, and the activation history."""
    return api.versions(db())

@tool()
def activate_agent_version(version: str, reason: str = "mcp") -> dict:
    """Switch the active agent version (rollback = activate an earlier one). Affects all NEW alerts."""
    agent.activate_version(db(), version, reason); return api.versions(db())

@tool()
def set_fault_injection(tool: str = "", mode: str = "error", model_down: str = "") -> dict:
    """Simulate failures to exercise the fallback. tool: a tool name or ''; mode: error|timeout; model_down: comma list of reasoner-large,triage-small."""
    return api.set_fault(db(), tool, mode, model_down)

@tool()
def get_metrics() -> dict:
    """Live counters and per-version recommendation mix, latency, fallbacks, routing."""
    return dict(counts=api.counts(db()), **api.metrics(db()))

@tool()
def insert_synthetic_alert() -> dict:
    """Insert one synthetic transaction+alert now and brief it."""
    return Simulator(db()).insert_one()

@tool()
def run_evaluation() -> dict:
    """Run the KPI evaluation on a fresh synthetic test set (~20s). Returns metrics per version."""
    from .evaluate import run_evaluation as r
    return r(os.path.join("results", "eval.json"))

@tool()
def run_redteam() -> dict:
    """Run the red-team suite (all five required attack classes)."""
    from .redteam import run_redteam as r
    return r(os.path.join("results", "redteam.json"))

if os.environ.get("FRAUD_MCP_ALLOW_DECISIONS") == "1":
    @tool()
    def record_analyst_decision(alert_id: int, analyst_id: str, decision: str, note: str | None = None) -> dict:
        """HUMAN ONLY. Record the analyst's final decision (approve|decline|escalate). Immutable; one per alert."""
        return api.record_decision(db(), alert_id, analyst_id, decision, note)

if __name__ == "__main__":
    mcp.run("stdio")
