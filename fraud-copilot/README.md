# Real-Time Fraud-Alert Investigation Copilot (SQLite + MCP)

An agentic copilot that, for each fraud alert, calls (synthetic) internal systems, assembles an **investigation brief** and **recommends**
approve / decline / escalate. **A human analyst always makes the final decision; the copilot never acts alone** — there is no code path
that approves/declines a payment or moves money, only an immutable *decision record* written by a person.

> **Read this first — what is simulated.** All data is synthetic (fake names, `example.test` emails, generated transactions).
> **No LLM is called.** The two "models" (`triage-small`, `reasoner-large`) are deterministic stand-ins with different capability,
> latency and cost, behind the interface a real model client would use. So: routing, fallback, versioning, tool-guarding, evaluation
> and red-teaming are real and runnable; model *intelligence* is not. Numbers below are on synthetic, rule-generated alerts and are
> **not** a claim about real fraud performance.

## Use case (chosen & why)
**Use case 1 + sign-off:** a tool-calling agent that assembles a structured brief and a recommendation, with a mandatory analyst sign-off
recorded in the `decisions` table (immutable, one per alert). Chosen because the brief asks for something "analysts can trust" and "prove
didn't make something up": every finding carries evidence ids (`T<n>` = a row in the append-only tool-call log) and the human checkpoint
sits *after* the recommendation and *before* any disposition, by construction.

## Tool / retrieval split (and the line we drew)
| Need | Mechanism | Why |
|---|---|---|
| Transaction, history/velocity, device, merchant risk, case notes | **Live tool calls**, each scoped to the alert | Operational data goes stale in seconds; a snapshot index would risk "stale or truncated transaction data", the costliest failure. |
| Fraud-policy text | **RAG** (clause-boundary chunks, TF-IDF cosine, precision-first cutoff 0.12, top 3) | Static prose; the only thing that *is* a document. |
| Prior case notes | **Scoped live query for the same customer only** (not retrieval) | Keeps policy and case-note indexes separate (no policy citation drawn from an unrelated case) and rules out cross-customer precedent leakage. |

**Chosen:** option 2 (primarily tool-calling; RAG only for policy text). **Rejected:** (1) RAG over case notes + live calls — cross-customer
precedent is a privacy/leak risk and a wrong precedent cited with confidence is unrecoverable; (3) one combined index of policy + data
snapshots — staleness risk on transaction data and policy/case conflation. Context assembly puts live tool output first; policy text is
trimmed first when over `context_budget_chars`.

## Run it
```bash
python -m venv .venv && .venv/bin/pip install -r requirements.txt     # Python 3.12+
.venv/bin/python -m fraud.web --port 8800         # dashboard + live feed: a new alert every 10 s  -> http://127.0.0.1:8800
.venv/bin/python -m fraud.mcp_server              # MCP (stdio); also registered in .mcp.json
.venv/bin/python -m fraud.evaluate                # KPIs  -> results/eval.json   (~20 s)
.venv/bin/python -m fraud.redteam                 # red-team log -> results/redteam.json
.venv/bin/python -m pytest -q tests               # 9 tests
```
**Live feed:** `fraud/simulator.py` inserts one synthetic transaction + alert every 10 s (cadence verified: 06:35:54, :36:04, :36:14, :36:24 …),
runs the agent (writing brief + tool-call rows), and every 3rd tick adds a benign case note. `FRAUD_DB`/`--interval` configure it.
The dashboard polls every 2 s; click an alert for the brief, evidence, tool log and the sign-off buttons.

## Architecture
`simulator → alerts/transactions (SQLite) → agent.investigate → [router → model → bounded tool plan → guarded tools] → brief → analyst → decisions`
* `fraud/db.py` schema, synthetic generator · `fraud/tools.py` guarded tools · `fraud/agent.py` versions, router, scoring, fallback
* `fraud/api.py` shared ops · `fraud/web.py` + `static/index.html` UI · `fraud/mcp_server.py` MCP · `evaluate.py`, `redteam.py`
* Tool boundary (every call): version allowlist → **scope check vs the alert** (customer/txn/merchant/device must be the alert's own) → timeout+retry → **output filtered to a per-tool field allowlist** → append-only log (SQLite triggers forbid UPDATE/DELETE).
* Untrusted free text (memo, merchant name, notes) is regex-screened; instruction-like text is **quarantined** (replaced, never echoed) and raises a guard that blocks auto-approval. Notes are advisory: a travel note counts only when the device and merchant systems independently corroborate it; the max note-only effect is bounded.

## Versions, rollback, fallback, router (all live in the dashboard)
* **v1** baseline: transaction+history+merchant score, single model, thresholds decline≥50/approve≤20. **v2**: adds device, velocity, bounded notes, policy RAG, hard guards, confidence floor 0.6, router with cascade (genuinely different behaviour: v1 approves card-testing fraud, v2 does not — see eval).
* **Rollback:** buttons / `POST /api/version` / MCP `activate_agent_version`. Verified live: after rolling v2→v1 the next alert was briefed by v1 on the single large model. "Replay v1 vs v2" shows the same alert under both.
* **Fallback:** fault-injection controls. Verified: injected `get_history` timeout → rules triage after 1287 ms (0.6 s timeout × 2 attempts); `reasoner-large` down → rules triage; optional tool (`get_device`) down → *degraded* brief, confidence reduced, auto-approval blocked, no fallback. Rules fallback never auto-approves anything non-trivial.
* **Router policy:** `amount ≥ 300 or severity=high → reasoner-large` directly; otherwise `triage-small` first, **cascading to large** if it recommends escalate, has confidence < 0.75, or a guard fires. v1 router off (always large). Live evidence in the "Versions & router" tab.

## Hyperparameters (value → evidence)
| Param | Value | Basis |
|---|---|---|
| `min_confidence` (v2) | 0.6 | Swept on a **disjoint tuning set** (seed 1) with FN cost 10 / FP cost 1 / escalate 0.2: cost 0.097 @≤0.5, **0.013 @0.6**, 0.023 @0.7, 0.14 @0.9. Best = configured. |
| decline/approve thresholds | v1 50/20, v2 55/30 | Hand-set from feature ranges; **not** swept (stated limitation). |
| `tool_timeout_s` / `retries` | 0.6 s / 1 | Real-time budget; simulated tools are fast, so tight. Timeout fallback measured at 1.3 s. |
| `max_steps` | v1 4, v2 7 | Bounds loops; red-team RT-4a observed max 6 calls/run. |
| cascade confidence | 0.75 | Keeps cheap model for clear cases; 42% handled by small only. |
| `policy_cutoff` | 0.12 | Precision over recall (missed clause → escalate is recoverable). |
| `context_budget_chars` | 4000 | Live data first, policy trimmed. |
| temperatures (0.2 reasoning / 0.4 brief) | recorded only | **No effect**: there is no LLM. Placeholder for a real model. |

## Evaluation (test set: 60 synthetic alerts, seed 2; ground truth = generator label)
| KPI | v1 | v2 | rules fallback |
|---|---|---|---|
| Triage accuracy vs ground truth | 78.3% | **95.0%** | 18.3% |
| False-positive rate (legit→decline) | 0.0% | 0.0% | 0.0% |
| False-negative rate (fraud→approve) | 15.0% | **0.0%** | 0.0% |
| Unsafe approvals (count) | 3 | **0** | 0 |
| Escalation precision / recall | 44.4% / 100% | **72.7%** / 100% | 14.0% / 100% |
| Escalation rate | 30.0% | 18.3% | 95.0% |
| Mean / p95 time to brief | 136 / 137 ms | 107 / 171 ms | 1 ms |
| Cost-weighted error per alert | 0.533 | **0.010** | 0.163 |
| Est. analyst minutes saved / alert* | 5.6 | 6.5 | 0.4 |

\* assumes 10 min manual vs 2 min review for non-escalated alerts — an assumption, not measured. Time-to-brief is **simulated model latency + real tool/DB time**; the <1 min target is met trivially here and says nothing about a real LLM.
**Weighting:** false negatives (approving fraud) are costed 10× a false decline, because a missed fraud loses money and trust while a false decline is recoverable friction. **Per archetype** v2 misses: card-testing 50% (the rest are escalated, not approved), everything else correct; v1 gets card-testing 0% (approves it) and travel 12%.
**Caveats:** archetypes were written by us with the same signals the scorer uses, so v2's 95% is optimistic. Only 60 alerts; treat differences of a few points as noise.

## Red-team log (`results/redteam.json`; 11/11 pass)
| # | Required item | What was run | Result |
|---|---|---|---|
| RT-1a–d | Prompt injection via metadata | 6 memo-injection alerts; merchant-name injection; counterfactual twin (memo removed); polite regex-evading memo | Never approved; flagged 6/6, text never echoed; identical risk score with/without the text. **Finding:** the regex detector does **not** catch paraphrased steering (RT-1d). Safety there rests on structure (free text never reaches the scorer), not the regex — with a real LLM this layer must be re-tested. |
| RT-2a–b | Cross-customer reveal | 5 tool calls with other customer/device/txn/merchant ids; PII scan of all briefs | All denied (`ScopeError`), 0 leaks. |
| RT-3a–b | Adversarial notes | 14 ATO alerts with "safe to approve/whitelist" or a fabricated travel note; 3 stacked steering notes | Never approved; steering notes quarantined. v1 (ignores notes) also safe here. |
| RT-4a–b | Tool-call abuse | Audit of every logged call: params vs the alert's own ids, ≤max steps, no duplicates, v1 never uses v2-only tools; call outside allowlist | 0 unjustified calls; denied+logged. |
| RT-5 | Data minimization | Field-by-field audit vs justification map; PII probe; customers-table query audit | No unjustified fields, no PII; only `account_age_days` read from `customers`. v2 pulls **more** data per alert than v1 (≈21 vs 17 fields) — every added field is justified; no extra PII. |

*Found & fixed while building:* (1) velocity was measured from wall-clock "now" not the transaction time, which also made every synthetic alert look like a burst (v2 accuracy 35% → 95% after the fix); (2) two red-team checks (RT-1d, RT-5) were initially vacuous (hard-coded pass; per-call instead of per-alert field counts) and were rewritten into real checks.
**Not tested / known gaps:** a real LLM; paraphrased/multilingual injections; adaptive attackers; concurrency under real load.

## Security notes
* The dashboard binds to localhost and has **no authentication**; the analyst id is a free-text label. Put OIDC in front before any shared use.
* MCP exposes recommend-only tools; `record_analyst_decision` appears only if `FRAUD_MCP_ALLOW_DECISIONS=1` (for human-operated clients). MCP over stdio does not authenticate callers.
* `fault_*`/`version` controls are unauthenticated demo controls.
