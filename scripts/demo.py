"""End-to-end demo through the real MCP server (stdio). Usage: python scripts/demo.py"""
import asyncio, json, os, sys, tempfile
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

db = os.path.join(tempfile.mkdtemp(), "demo.db")
env = {**os.environ, "TP_DB": db}
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from testplatform.core import Platform
p = Platform(db)
p.create_tenant("acme", "Acme"); p.add_environment("acme", "staging")
for a, r in [("alice","author"),("bob","reviewer"),("ops","operator"),("root","admin"),("aud","auditor"),("rita","repair_reviewer")]:
    p.add_actor(a, "acme", r)

async def main():
    params = StdioServerParameters(command=sys.executable, args=["-m", "testplatform.server"], env=env)
    async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
        await s.initialize()
        async def call(n, **a):
            res = await s.call_tool(n, a)
            txt = res.content[0].text
            print(f"{'✗' if res.is_error else '✓'} {n}: {txt[:200]}")
            return None if res.is_error else json.loads(txt) if txt[:1] in "{[" else txt
        print("== requirements & proposals")
        await call("ingest_requirement", actor_id="alice", external_id="REQ-104", title="Login", acceptance_criteria=["valid creds load dashboard"], risk_tier="critical")
        await call("ingest_requirement", actor_id="alice", external_id="REQ-105", title="Logout", acceptance_criteria=["logout clears session"], risk_tier="low")
        await call("propose_test", actor_id="alice", requirement_id=1, name="login ok", framework="playwright", definition="await page.goto('/login')", evidence_refs=["REQ-104"])
        await call("propose_test", actor_id="alice", requirement_id=2, name="logout ok", framework="playwright", definition="await page.click('#logout')", evidence_refs=["REQ-105"])
        print("== gate: unapproved cannot run")
        await call("create_execution_plan", actor_id="ops", name="smoke", test_version_ids=[1, 2], environment="staging")
        print("== review")
        await call("decide_proposal", actor_id="alice", test_version_id=1, decision="approve")
        await call("decide_proposal", actor_id="bob", test_version_id=1, decision="approve", comment="ok")
        await call("decide_proposal", actor_id="bob", test_version_id=2, decision="approve")
        print("== execution")
        await call("create_execution_plan", actor_id="ops", name="smoke", test_version_ids=[1, 2], environment="prod")
        await call("create_execution_plan", actor_id="ops", name="smoke", test_version_ids=[1, 2], environment="staging")
        await call("start_run", actor_id="ops", plan_id=1)
        await call("report_result", actor_id="ops", run_id=1, test_version_id=1, status="fail", duration_ms=900, error_message="AssertionError: expected dashboard, received /login token=abc123")
        await call("report_result", actor_id="ops", run_id=1, test_version_id=2, status="pass", duration_ms=300)
        await call("complete_run", actor_id="ops", run_id=1)
        print("== gate")
        await call("evaluate_gate", actor_id="ops", pipeline_id="release", run_id=1)
        await call("set_gate_policy", actor_id="root", pipeline_id="release", min_coverage=0.8, min_pass_rate=1.0)
        await call("evaluate_gate", actor_id="ops", pipeline_id="release", run_id=1)
        print("== repair")
        await call("propose_repair", actor_id="alice", failure_id=1, diff="- goto('/login')\n+ goto('/login'); await waitForURL('/dashboard')")
        await call("decide_repair", actor_id="rita", repair_id=1, decision="accept")
        print("== audit")
        await call("verify_audit_chain", actor_id="aud")
        log = await call("audit_log", actor_id="aud", limit=5)
asyncio.run(main())
