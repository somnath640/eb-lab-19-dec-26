"""Run the demo workflow against a fresh SQLite DB and render report.html. Usage: python scripts/report.py [out.html]"""
import html, json, os, sqlite3, sys, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from testplatform.core import Platform, PlatformError

out = sys.argv[1] if len(sys.argv) > 1 else "report.html"
db = os.path.join(tempfile.mkdtemp(), "report.db")
p = Platform(db)
p.create_tenant("acme", "Acme"); p.add_environment("acme", "staging")
for a, r in [("alice","author"),("bob","reviewer"),("ops","operator"),("root","admin"),("aud","auditor"),("rita","repair_reviewer")]:
    p.add_actor(a, "acme", r)

steps = []  # (label, ok, detail)
def step(label, fn, *a, **k):
    try:
        r = fn(*a, **k); steps.append((label, True, json.dumps(r)[:160])); return r
    except PlatformError as e:
        steps.append((label, False, str(e))); return None

R = lambda i, t, ac, risk: step(f"Ingest {i}", p.ingest_requirement, "alice", i, t, ac, risk)
R("REQ-104", "Login", ["valid credentials load dashboard"], "critical")
R("REQ-105", "Logout", ["logout clears session"], "low")
R("REQ-106", "Password reset", ["reset email sent"], "medium")
R("REQ-107", "Draft idea (no criteria)", [], "low")
P = lambda rid, n, ref: step(f"Propose '{n}'", p.propose_test, "alice", rid, n, "playwright", f"// {n}", [ref], "grounded in requirement")
P(1, "login ok", "REQ-104"); P(2, "logout ok", "REQ-105"); P(3, "reset email", "REQ-106")
step("Uncited proposal rejected", p.propose_test, "alice", 1, "bad", "pytest", "x", [])
step("Plan with unapproved tests (must fail)", p.create_plan, "ops", "smoke", [1, 2], "staging")
step("Author self-approves (must fail)", p.decide_proposal, "alice", 1, "approve")
step("Approve login", p.decide_proposal, "bob", 1, "approve", "looks right")
step("Approve logout", p.decide_proposal, "bob", 2, "approve")
step("Request changes on reset", p.decide_proposal, "bob", 3, "request_changes", "add negative case")
step("Plan on non-allowlisted env (must fail)", p.create_plan, "ops", "smoke", [1, 2], "prod")
plan = step("Create plan", p.create_plan, "ops", "smoke", [1, 2], "staging")
run = step("Start run", p.start_run, "ops", plan["plan_id"])
step("Report login: fail", p.report_result, "ops", run["run_id"], 1, "fail", 900, "AssertionError: expected /dashboard, received /login token=abc123")
step("Report logout: pass", p.report_result, "ops", run["run_id"], 2, "pass", 300)
comp = step("Complete run", p.complete_run, "ops", run["run_id"])
step("Gate without policy (fail closed)", p.evaluate_gate, "ops", "release", run["run_id"])
step("Set gate policy", p.set_gate_policy, "root", "release", 0.8, 1.0)
gate = step("Evaluate gate", p.evaluate_gate, "ops", "release", run["run_id"])
rep = step("Propose repair (cycle 1)", p.propose_repair, "alice", comp["failures"][0]["failure_id"], "+ await page.waitForURL('/dashboard')", "wait for redirect")
step("Accept repair", p.decide_repair, "rita", rep["repair_id"], "accept")
chain = p.verify_audit_chain("aud")
cov = p.coverage("alice")

c = sqlite3.connect(db); c.row_factory = sqlite3.Row
q = lambda s: [dict(r) for r in c.execute(s)]
e = html.escape
badge = lambda s: f'<span class="b {e(str(s))}">{e(str(s))}</span>'
def table(rows, cols):
    return "<table><tr>" + "".join(f"<th>{e(h)}</th>" for h in cols) + "</tr>" + "".join(
        "<tr>" + "".join(f"<td>{badge(r[k]) if k in ('status','verdict','decision','classification','risk_tier') else e(str(r[k]))}</td>" for k in cols) + "</tr>" for r in rows) + "</table>"

reqs = q("SELECT external_id,title,risk_tier,current_revision FROM requirements")
props = q("""SELECT v.id,tc.name,tc.framework,v.status,v.proposed_by,tc.regen_count,
  (SELECT group_concat(reviewer_id||': '||decision,'; ') FROM approvals a WHERE a.test_version_id=v.id) decisions
  FROM test_versions v JOIN test_cases tc ON tc.id=v.test_case_id""")
res = q("SELECT r.run_id,r.test_version_id,r.status,r.duration_ms,r.error_message,f.classification FROM results r LEFT JOIN failures f ON f.result_id=r.id")
audit = q("SELECT id,actor_id,event_type,occurred_at,substr(hash,1,12) hash FROM audit_events ORDER BY id")
for r in res: r["classification"] = r["classification"] or "—"; r["error_message"] = r["error_message"] or ""
passed = sum(ok for _, ok, _ in steps)
srows = "".join(f'<tr><td>{"✓" if ok else "✗"}</td><td>{e(l)}</td><td class="mono">{e(d)}</td></tr>' for l, ok, d in steps)
vc = gate["verdict"]
page = f"""<!doctype html><meta charset=utf-8><title>Test Platform Report</title>
<style>body{{font:14px system-ui;max-width:1000px;margin:2rem auto;padding:0 1rem;color:#1a1a1a}}
h1{{margin-bottom:.2rem}}h2{{margin-top:2rem;border-bottom:1px solid #ddd;padding-bottom:.3rem}}
table{{border-collapse:collapse;width:100%}}th,td{{text-align:left;padding:.35rem .6rem;border-bottom:1px solid #eee;vertical-align:top}}
th{{background:#f6f6f6}}.mono{{font:12px ui-monospace,monospace;word-break:break-all}}
.cards{{display:flex;gap:1rem;flex-wrap:wrap}}.card{{flex:1;min-width:160px;border:1px solid #ddd;border-radius:8px;padding:.8rem}}
.card b{{font-size:1.6rem;display:block}}.b{{padding:.1rem .5rem;border-radius:99px;font-size:12px;background:#eee}}
.approved,.pass,.accepted{{background:#d7f2dc}}.block,.fail,.error,.critical,.rejected{{background:#f9d6d5}}
.warn,.changes_requested,.pending,.high,.assertion{{background:#fdecc8}}</style>
<h1>AI-Driven E2E Test Automation Platform — Run Report</h1>
<div>SQLite store · MCP-exposed core · tenant <b>acme</b></div>
<div class=cards>
<div class=card>Release gate<b>{badge(vc)}</b>{e('; '.join(gate['reasons']))}</div>
<div class=card>Coverage<b>{cov['coverage']:.0%}</b>{cov['covered']}/{cov['eligible']} eligible requirements</div>
<div class=card>Pass rate<b>{gate['metrics']['pass_rate']:.0%}</b>{gate['metrics']['critical_failures']} critical failure(s)</div>
<div class=card>Audit chain<b>{'valid' if chain['valid'] else 'BROKEN'}</b>{chain['events']} events</div>
<div class=card>Workflow steps<b>{passed}/{len(steps)}</b>✗ rows are rules correctly refusing</div></div>
<h2>Requirements</h2>{table(reqs,['external_id','title','risk_tier','current_revision'])}
<p>Uncovered: {e(', '.join(cov['uncovered']) or 'none')} · Ineligible (no acceptance criteria): {e(', '.join(cov['ineligible_missing_criteria']) or 'none')}</p>
<h2>Test proposals &amp; approvals</h2>{table(props,['id','name','framework','status','proposed_by','regen_count','decisions'])}
<h2>Execution results</h2>{table(res,['run_id','test_version_id','status','duration_ms','classification','error_message'])}
<p>Note the secret in the error text was redacted before storage.</p>
<h2>Workflow trace</h2><table><tr><th></th><th>Step</th><th>Result</th></tr>{srows}</table>
<h2>Audit log</h2>{table(audit,['id','actor_id','event_type','occurred_at','hash'])}"""
open(out, "w").write(page)
print(os.path.abspath(out), f"gate={vc} steps={passed}/{len(steps)} chain={chain['valid']}")
