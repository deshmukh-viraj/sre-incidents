"""
agents/diagnoser_agent.py
--------------------------
diagnoser agent: two nodes in the LangGraph pipeline.

    diagnoser_node: deterministic pattern matching, no LLM
    llm_diagnoser:  LLM + FAISS runbooks + Neo4j KG fallback

responsibility:
    - try deterministic diagnosis first (fast, free, no API calls)
    - fall back to LLM only when deterministic confidence is too low
    - extract both root cause and suggested remediation from context

writes to state:
    hypotheses, root_cause, diagnosis_summary, evidence_summary, blast_analysis, 
    llm_suggested_action, diagnosis_mode, model_used, total_token_used, total_cost_usd

"""


import os
import json
import re

from dotenv import load_dotenv
from langchain_core.messages import SystemMessage, HumanMessage

from src.graph.state import AgentState
from src.graph.routing import deterministic_diagnosis, DIAGNOSIS_CONFIDENCE
from src.tools.kg_tool import query_knowledge_graph
from src.tools.sre_tool import lookup_runbook
from src.agents.utils import _get_llm, calculate_cost
from src.agents.schemas import DiagnoserOutput, HypothesisReport

load_dotenv()


def _typed_diagnosis_enabled() -> bool:
    """Typed diagnosis flag (default 0; MULTI_AGENT=1 enables all upgrades)."""
    return os.getenv("MULTI_AGENT", "0") == "1" or \
        os.getenv("TYPED_DIAGNOSIS_ENABLED", "0") == "1"


# node 1: deterministic diagnoser
def diagnoser_node(state: AgentState) -> dict:
    """
    try hardcoded checks first using just numbers.
    if we find something obvious, return high confidence and skip the llm.
    otherwise, return empty so it goes to llm.
    """
    print(f"\n[diagnoser] Deterministic diagnosis attempt for {state['incident_id']}")

    result = deterministic_diagnosis(state)
    if result:
        confidence = result.get("confidence", 0)

        if result.get("residual_gate_failed"):
            print(
                f"[diagnoser] Pattern matched {result['supporting_runbook']} but residual check "
                f"failed (confidence={confidence:.2f}). Routing to llm_diagnoser."
            )
            return {
                "hypotheses": [{
                    "hypothesis": result["hypothesis"],
                    "evidence": [e for e in result.get("evidence", []) if e],
                    "confidence": confidence,
                    "alternative": result.get("alternative"),
                    "supporting_runbook": result.get("supporting_runbook"),
                }],
                "root_cause": None,
                "diagnosis_mode": "pending_llm",
                "diagnosis_loops": state.get("diagnosis_loops", 0) + 1,
                "diagnosis_summary": (
                    f"Residual gate: {result['supporting_runbook']} cannot explain all live signals"
                ),
                "evidence_summary": "\n".join(
                    f" - {e}" for e in result.get("evidence", []) if e
                ),
            }

        print(f"[diagnoser] Pattern matched: {result['hypothesis'][:60]} (confidence={confidence:.2f})")

        evidence_list = [e for e in result.get("evidence", []) if e]
        evidence_str = "\n".join([f" - {e}" for e in evidence_list]) if evidence_list else "Rule matched on metrics threshold"

        hypothesis = {
            "hypothesis": result['hypothesis'],
            "evidence": evidence_list,
            "evidence_str": evidence_str,
            "confidence": confidence,
            "alternative": result.get("alternative"),
            "supporting_runbook": result.get("supporting_runbook")
        }
        
        affected_services = state.get("affected_services") or []
        affected_service = affected_services[0] if affected_services else "unknown"

        return {
            "hypotheses": [hypothesis],
            "root_cause": result["hypothesis"] if confidence >= DIAGNOSIS_CONFIDENCE else None,
            "diagnosis_mode": "deterministic",
            "diagnosis_loops": state.get("diagnosis_loops", 0) + 1,
            "diagnosis_summary": f"Deterministic pattern matched: {result['hypothesis']}",
            "evidence_summary": evidence_str,
            "blast_analysis": f"Action targets {affected_service} with potential service disruption."
        }

    
    print(f"[diagnoser] No deterministic pattern matched, checking KG Memory...")
    
    from src.tools.kg_tool import query_past_incident_only
    alert_name = state.get("alert_name")
    affected_services = state.get("affected_services", ["unknown"])
    service = affected_services[0] if affected_services else "unknown"

    past_inci = query_past_incident_only(service=service, alert_name=alert_name)

    if past_inci:
        live_confirm = deterministic_diagnosis(state)
        recall_conf = 0.95 if live_confirm else 0.60
        root_cause = past_inci.get("root_cause", "unknown")
        action_taken = past_inci.get("action_taken", "unknown")
        print(f"[diagnoser] Reusing past remediation: {root_cause} (conf = {recall_conf})")
        return {
            "hypotheses": [{
                "hypothesis": root_cause,
                "evidence": ["Retrived from Knowledge GRAPH (past incident)"],
                "confidence": recall_conf,
                "alternative": None,
                "supporting_runbook": state.get("runbook_id") or "KG-Memory"
            }],
            "root_cause": root_cause if recall_conf >= DIAGNOSIS_CONFIDENCE else None,
            "diagnosis_mode": "KG-Memory-Recall",
            "diagnosis_loops": state.get("diagnosis_loops", 0) + 1,
            "diagnosis_summary": f"Retrived from KG-Memory: {root_cause}",
            "evidence_summary": "Matched previous successful incident in Neo4j",
            "llm_suggested_action": action_taken,
        }


    print("[diagnoser] no deterministic pattern & no KG memory, routing to deep investigation")
    return {
        "hypotheses": [],
        "diagnosis_mode": "pending_llm",  # 'deterministic' here caused router to waste all retry loops on broken LLM
        "diagnosis_loops": state.get("diagnosis_loops", 0) + 1,
    }


# nnode 2: llm diagnoser
def llm_diagnoser(state: AgentState) -> dict:
    """
    ask the llm if we don't know what's going on.
    we give it:
    - some runbook text
    - neo4j graph stuff
    - prometheus metrics + loki logs

    llm should figure out root cause and what to do next.
    only call this if our hardcoded checks aren't sure.
    """
    print(f"\n[llm_diagnoser] LLM diagnosis for {state['incident_id']}")

    llm = _get_llm(temperature=0.1)
    raw = state.get("raw_signals", {})
    alert = state.get("alert_name", "unknown")
    summary = state.get("incident_summary", "")
    runbook = state.get("runbook_id")
    services = state.get("affected_services", [])

    #context: FAISS runbook chunks
    rb_result = lookup_runbook(query=f"{alert} {' '.join(services)}", runbook_id=runbook, k=3)
    book_context = rb_result.get("context", "No runbook context found.")

    # context: Neo4j KG
    kg_context = query_knowledge_graph(affected_services=services, alert_name=alert)

    # signal summary (exclude log summaries / patterns; exclude dunder keys
    # ground-truth isolation: sim identity keys must never reach a prompt)
    signals_str = (
        "\n".join(
            f"  {k}: {v}"
            for k, v in raw.items()
            if v is not None and not k.endswith("summaries") and k != "log_patterns"
            and not str(k).startswith("__")
        )
        or "No signals available"
    )

    # log summaries
    error_logs = "\n".join(raw.get("error_log_summaries", [])[:6]) or "None"

    system_prompt = f"""You are an expert SRE diagnosing a production incident.
You will be given:
1. Metrics signals from Prometheus
2. Log excerpts from Loki
3. Relevant runbook context
4. Domain knowledge graph context

Your job is to identify the most likely root cause and return structured JSON.

Rules:
- Your confidence score must be honest (0.70+ only if evidence is strong)
- Be specific: name the exact service and failure mode
- diagnosis_summary must connect the signals to the root cause clearly
- blast_analysis must name specific downstream services
- Never invent signals or actions not present in the data
- Always suggest the most likely alternative hypothesis

Return ONLY valid JSON matching this schema. No explanation, no markdown fences.

Schema:
{{
    "hypotheses": [
    {{
        "hypothesis": "string -- plain english root cause",
        "evidence": ["supporting signal or log"],
        "confidence": 0.0,
        "alternative": "competing explanation or null",
        "supporting_runbook": "RB-00X or null"
    }}
    ],
    "root_cause": "most likely hypothesis in one clear sentence",
    "diagnosis_summary": "2-4 sentences explaining what is happening, why, and how signals connect. Write for an on-call engineer who just woke up.",
    "evidence_summary": "bullet list of the key signals that led to this diagnosis",
    "blast_analysis": "what breaks next if this is not fixed in the next 10 minutes",
    "suggested_remediation_from_context": "exact fix from KG/docs if found, else null"
}}
"""

    human_prompt = f"""INCIDENT: {alert}
SEVERITY: {state.get('severity', 'unknown')}

METRIC_SIGNALS:
{signals_str}

RECENT ERROR LOGS:
{error_logs or 'No error logs available'}

RUNBOOK CONTEXT:
{book_context}

DOMAIN KNOWLEDGE (TOPOLOGY + DOCS + PAST INCIDENTS):
{kg_context}

Diagnose this incident. Return JSON ONLY.
"""

    try:
        result = llm.with_structured_output(DiagnoserOutput, include_raw=True).invoke(
            [SystemMessage(content=system_prompt), HumanMessage(content=human_prompt)]
        )
        if isinstance(result, dict) and "parsed" in result:
            resp = result["parsed"]
            raw_msg = result.get("raw")
            usage = (getattr(raw_msg, "usage_metadata", None)
                     or (getattr(raw_msg, "response_metadata", {}) or {}).get("token_usage")
                     or {}) if raw_msg is not None else {}
        else:
            resp = result
            usage = {}

        hypotheses = [h.model_dump() for h in resp.hypotheses]
        if _typed_diagnosis_enabled():
            # Emit a typed HypothesisReport per hypothesis (structured output
            # with a fallback). A hypothesis that fails typed validation keeps
            # its raw dict so the fast path and routing math stay untouched.
            typed = []
            for h in resp.hypotheses:
                try:
                    report = HypothesisReport(
                        **h.model_dump(), diagnosis_mode="llm", source="llm_diagnoser")
                    typed.append(report.model_dump())
                except Exception as te:
                    print(f"[llm_diagnoser] typed HypothesisReport fallback: {te}")
                    typed.append(h.model_dump())
            hypotheses = typed
        root_cause = resp.root_cause
        llm_action = resp.suggested_remediation_from_context
        diagnosis_summary = resp.diagnosis_summary
        evidence_summary = resp.evidence_summary
        blast_analysis = resp.blast_analysis

        # token tracking using usage_metadata from response
        input_tokens = usage.get("input_tokens", 0) or 0
        output_tokens = usage.get("output_tokens", 0) or 0
        cost = calculate_cost(input_tokens, output_tokens)
        max_conf = max((h.get("confidence", 0) for h in hypotheses), default=0)

        print(f"[llm_diagnoser] Root cause: {root_cause[:60] if root_cause else 'None'}")
        print(f"[llm_diagnoser] Max confidence: {max_conf:.2f} | in={input_tokens} out={output_tokens}")
        if llm_action:
            print(f"[llm_diagnoser] KG action: {llm_action[:80]}")

        return {
            "hypotheses": hypotheses,
            "root_cause": root_cause if max_conf >= DIAGNOSIS_CONFIDENCE else None,
            "diagnosis_summary": diagnosis_summary,
            "evidence_summary": evidence_summary,
            "blast_analysis": blast_analysis,
            "llm_suggested_action": llm_action,
            "diagnosis_mode": "llm",
            "diagnosis_loops": state.get("diagnosis_loops", 0) + 1,
            "model_used": os.getenv("LLM_MODEL", "llama3-70b-8192"),
            "total_tokens_used": state.get("total_tokens_used", 0) + input_tokens + output_tokens,
            "total_input_tokens": state.get("total_input_tokens", 0) + input_tokens,
            "total_output_tokens": state.get("total_output_tokens", 0) + output_tokens,
            "token_cost_usd": state.get("token_cost_usd", 0.0) + cost,
            **({"prompt_versions": {"llm_diagnoser": "llm-diagnoser-v1"}}
               if _typed_diagnosis_enabled() else {}),
        }

    except Exception as e:
        print(f"[llm_diagnoser] ERROR: {e}")
        return {
            "hypotheses": [],
            "diagnosis_mode": "llm",
            "diagnosis_loops": state.get("diagnosis_loops", 0) + 1,
            "errors": state.get("errors", []) + [f"llm_diagnoser failed: {str(e)}"],
        }
