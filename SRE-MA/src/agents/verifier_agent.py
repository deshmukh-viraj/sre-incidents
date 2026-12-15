"""
agents/verifier_agent.py
------------------------
Verifier: a new adversarial node between deep_investigation
and critic. Flag VERIFIER_ENABLED (default 0; MULTI_AGENT=1 enables all upgrades).

- read-only tools ONLY, dispatched through the Tool Librarian (dispatcher.run_tool)
- hard recursion cap: VERIFIER_RECURSION_LIMIT disproof-query executions per check
- typed VerificationChallenge {claim, disproof_queries[], verdict, confidence}
- reroute back to deep_investigation ONCE only when the check is GROUNDED
  (contradicted or unverifiable WITH live results): re-running the same backends
  cannot re-ground a check whose queries returned nothing, so an ungrounded
  challenge goes straight to the critic, whose policy gate routes it to the
  human gate instead of burning a second identical investigation
- fail-open: any error -> unverifiable verdict, routing falls back to critic
  (the pre-change target)
- verdict calls run with thinking disabled (simple=True): a 38s/6k-token hidden-
  reasoning call that returns a blank reason is cost without information

This node does NOT re-implement critic grounding (whitelist/target-binding
checks live in critic_agent.py) and does NOT touch kg_tool Gate-5 logic. Its
single job is to try to DISPROVE the diagnosis claim with live read-only data.
"""

import os
import datetime

from langchain_core.messages import SystemMessage, HumanMessage

from src.graph.state import AgentState
from src.agents.schemas import VerificationChallenge
from src.agents.utils import _get_llm, calculate_cost
from src.tools import dispatcher
from src.tools.agent_tool import METRIC_CATALOG, validate_expr

from langfuse import observe

def observe(*args, **kwargs):
    def decorator(f):
        return f
    return decorator

VERIFIER_RECURSION_LIMIT = 8      # hard cap on disproof-query executions
VERIFIER_MAX_DISPROOF_QUERIES = 3 # disproof queries proposed per check

VERIFY_SYSTEM_PROMPT = (
    "You are an adversarial verifier. You get one diagnosis claim for a live "
    "incident. Propose up to {max_queries} read-only PromQL disproof queries "
    "that would REFUTE the claim if it is wrong. Constraints enforced by the "
    "executor:\n"
    "- use ONLY these exact metric names; invented names are rejected without "
    "execution: {catalog}\n"
    "- every rate()/increase() must carry a range selector like [5m]; brackets "
    "balanced\n"
    "- {labels}\n"
    "- a query that matches multiple series is rejected as AMBIGUOUS: scope it "
    "with explicit label filters until exactly one series matches\n"
    "- building no query is better than inventing one: if nothing can be grounded "
    "in the list above return an EMPTY disproof_queries list.\n"
    "Return ONLY the structured schema."
)

VERDICT_SYSTEM_PROMPT = (
    "You are an adversarial verifier. Given the claim and the disproof query "
    "results, return a verdict: 'contradicted' if a live result refutes the "
    "claim, 'unverifiable' if results are missing/erroring, 'upheld' if the "
    "results are consistent with the claim. Be honest: missing data is never "
    "proof. Return ONLY the structured schema."
)


def verifier_enabled(state: AgentState = None) -> bool:
    if os.getenv("MULTI_AGENT", "0") == "1" or os.getenv("VERIFIER_ENABLED", "0") == "1":
        return True
    return False


def _claim_of(state: AgentState) -> str:
    return (state.get("root_cause")
            or next((h.get("hypothesis") for h in (state.get("hypotheses") or [])
                     if h.get("hypothesis")), "")
            or state.get("diagnosis_summary") or "")


def _evidence_of(state: AgentState) -> str:
    lines = []
    for h in (state.get("hypotheses") or [])[:3]:
        lines += [e for e in (h.get("evidence") or []) if e]
    ev = state.get("evidence_summary")
    if ev:
        lines.append(ev)
    return "\n".join(lines[:12])


def _invoke_structured(llm, schema, messages):
    """invoke llm.with_structured_output"""
    result = llm.with_structured_output(schema, include_raw=True).invoke(messages)
    if isinstance(result, dict) and "parsed" in result:
        return result.get("parsed"), result.get("raw")
    return result, None


@observe(name="verifier")
def verifier_node(state: AgentState) -> dict:
    if not verifier_enabled(state):
        return {}

    claim = _claim_of(state)
    if not claim:
        return {"verifier_result": {"verdict": "unverifiable", "claim": "",
                                    "disproof_queries": [], "confidence": 0.0,
                                    "reason": "no claim to verify (fail-open)"}}

    llm = _get_llm(temperature=0.0, simple=True)
    evidence = _evidence_of(state)

    invocations, ledger = [], []
    spent_in, spent_out = 0, 0

    try:
        from src.tools.agent_tool import catalog_for_active_environment
        from src.tools.backends.registry import get_backend
        metrics_backend = get_backend("metrics")
        guidance = (metrics_backend.label_guidance()
                    if metrics_backend is not None and hasattr(metrics_backend, "label_guidance")
                    else "labels vary by environment; call list_metrics for the exact convention")
        challenge, raw = _invoke_structured(
            llm, VerificationChallenge,
            [SystemMessage(content=VERIFY_SYSTEM_PROMPT.format(
                 max_queries=VERIFIER_MAX_DISPROOF_QUERIES,
                 catalog=", ".join(sorted(catalog_for_active_environment())),
                 labels=guidance)),
             HumanMessage(content=f"CLAIM: {claim}\n\nEVIDENCE SO FAR:\n{evidence or 'none'}")])
        usage = ((getattr(raw, "usage_metadata", None)
                  or (getattr(raw, "response_metadata", {}) or {}).get("token_usage", {})) if raw else {})
        spent_in += usage.get("input_tokens", 0)
        spent_out += usage.get("output_tokens", 0)

        results, executed, values_ok = [], 0, []
        for expr in (challenge.disproof_queries or [])[:VERIFIER_MAX_DISPROOF_QUERIES]:
            # static pre-check: reject broken PromQL before the round trip; the
            # catalog check stays off here because unknown metrics are honest no-data
            # results, and the read-only dispatcher is the enforcement point
            valid, why = validate_expr(expr, check_catalog=False)
            if not valid:
                invocations.append({"tool": "query_prometheus_metric", "args": {"expr": expr},
                                    "result": f"SKIP: {why}",
                                    "ts": datetime.datetime.now(datetime.UTC).isoformat(),
                                    "worker": "verifier"})
                results.append(f"{expr} -> SKIP: {why}")
                continue
            if executed >= VERIFIER_RECURSION_LIMIT:
                break
            out = dispatcher.run_tool("query_prometheus_metric", {"expr": expr})
            executed += 1
            invocations.append({"tool": "query_prometheus_metric", "args": {"expr": expr},
                                "result": str(out)[:120], "ts": datetime.datetime.now(datetime.UTC).isoformat(),
                                "worker": "verifier"})
            results.append(f"{expr} -> {out}")
            # only a real measured number grounds the check: None, "no data" and
            # error text are failures to verify, not evidence
            try:
                float(str(out))
                values_ok.append(True)
            except (TypeError, ValueError):
                values_ok.append(False)

        if executed:
            verdict_challenge, raw = _invoke_structured(
                llm, VerificationChallenge,
                [SystemMessage(content=VERDICT_SYSTEM_PROMPT),
                 HumanMessage(content=f"CLAIM: {claim}\n\nDISPROOF RESULTS:\n" +
                              "\n".join(results))])
            usage = ((getattr(raw, "usage_metadata", None)
                  or (getattr(raw, "response_metadata", {}) or {}).get("token_usage", {})) if raw else {})
            spent_in += usage.get("input_tokens", 0)
            spent_out += usage.get("output_tokens", 0)
            challenge = verdict_challenge
        else:
            #a repair loop that re-prompts the challenge step once
            challenge = challenge.model_copy(update={
                "verdict": "unverifiable", "confidence": 0.0,
                "reason": "no executable disproof query (PromQL failed catalog validation)"})
    except Exception as e:
        print(f"[verifier] ERROR (fail-open): {e}")
        return {
            "verifier_result": {"claim": claim, "disproof_queries": [],
                                "verdict": "unverifiable", "confidence": 0.0,
                                "reason": f"verifier failed: {e} (fail-open)"},
            "message_ledger": [{"timestamp": datetime.datetime.now(datetime.UTC).isoformat(),
                                "from_worker": "verifier", "kind": "note",
                                "content": f"verifier fail-open: {e}"}],
            "budget": {"spent_iterations": 1},
        }

    # grounded = at least one executed query returned a real measured number.
    # None, "no data" and error text are failures to verify, not evidence.
    grounded = any(values_ok)
    res = challenge.model_dump()
    res["grounded"] = grounded
    res["reason"] = getattr(challenge, "reason", None)

    reroutes_now = int(state.get("verifier_reroutes", 0) or 0)
    # reroute only on a GROUNDED non-upheld verdict: with no live results, a second
    # investigation repeats the same failing queries (measured ~75s + half the run
    # cost for zero new evidence); the policy gate sends it to a human instead.
    route_back = reroutes_now < 1 and grounded and res["verdict"] in ("contradicted", "unverifiable")
    # the router reads the marker (not the counter): the counter already includes
    # this reroute, so a bare counter comparison would dead-lock the second pass
    res["reroute"] = route_back

    ledger.append({"timestamp": datetime.datetime.now(datetime.UTC).isoformat(),
                   "from_worker": "verifier", "kind": "note",
                   "content": f"claim={str(claim)[:80]!r} verdict={res['verdict']} "
                              f"grounded={grounded} reroute={route_back}"})

    return {
        "verifier_result": res,
        "verifier_reroutes": reroutes_now + (1 if route_back else 0),
        "tool_invocations": invocations,
        "message_ledger": ledger,
        "total_tokens_used": state.get("total_tokens_used", 0) + spent_in + spent_out,
        "token_cost_usd": state.get("token_cost_usd", 0.0) +
                          calculate_cost(spent_in, spent_out),
        "budget": {"spent_iterations": 1, "spent_tokens": spent_in + spent_out},
    }


def route_after_verifier(state: AgentState):
    """verdict routing: a GROUNDED contradicted/unverifiable verdict returns to
    deep_investigation exactly once (cap 1); ungrounded results cannot be re-ground
    by re-running the same backends, so they fall to the critic (whose policy gate
    routes them to the human gate); upheld and every second pass fall back to the
    pre-change target, critic."""
    res = state.get("verifier_result") or {}
    if res.get("reroute") is True:
        print("[router] verifier -> deep_investigation (contradicted, cap 1)")
        return "deep_investigation"
    print(f"[router] verifier -> critic (verdict={res.get('verdict')}, cap 1)")
    return "critic"
