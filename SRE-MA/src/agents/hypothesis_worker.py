"""Reusable, bounded worker for investigating one SRE hypothesis"""

from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage
from langgraph.prebuilt import create_react_agent, ToolNode

from src.agents.utils import _get_llm
from src.agents.investigation_schemas import HypothesisReport, HypothesisTask
from src.tools.agent_tool import INVESTIGATION_TOOLS, reset_investigation_cache, restore_investigation_cache
from threading import Lock
from langchain_core.tools import StructuredTool
import logging

logger = logging.getLogger(__name__)

WORKER_PROMPT = """
You are a specialist SRE hypothesis investigator.

Your assignment is to investigate ONE hypothesis provided by the supervisor.

Rules:
1. Investigate only the assigned hypothesis and its specific question.
2. Use the available read-only tools to collect evidence.
3. Discover available telemetry before assuming metric names or labels.
4. Do not invent observations, metric values, logs, or trace details.
5. Distinguish empty results, unavailable sources, and query errors.
6. Look for evidence that supports AND contradicts the hypothesis.
7. Do not propose, execute, or recommend a remediation action.
8. Stop when the evidence is sufficient or the tool budget is exhausted.

Return findings that can be independently checked by the supervisor.
"""

def build_bounded_tools(tools, max_tool_calls: int):
    """enforce a shared tool call budget for one worker"""

    lock = Lock()
    spent = 0

    def wrap_tool(original):
        def invoke(**kwargs):
            nonlocal spent

            with lock:
                if spent >= max_tool_calls:
                    return {
                        "status": "budget_exhausted",
                        "message": "No further tool call permitted"
                    }
                spent +=1
            return original.invoke(kwargs)
        
        return StructuredTool.from_function(
            func=invoke,
            name=original.name,
            description=original.description,
            args_schema=original.args_schema,
        )

    return [wrap_tool(tool) for tool in tools]


def _checkpoint_budget(limit):
    """
    Account for earlier rounds and the position within a parallel batch.
    the in process lock in build_bounded_tools is fresh after a restart.
    the parent checkpointer restores messages, so the budget survice replay
    """
    def guard(request, execute):
        hist = request.state["messages"]
        prev = sum(m.type == "tool" for m in hist)
        batch = [call["id"] for call in hist[-1].tool_calls]
        call_id = request.tool_call["id"]
        if batch.count(call_id) != 1 or prev + batch.index(call_id) >= limit:
            return ToolMessage(content="Tool budget exhausted or duplicate call ID", tool_call_id=call_id, status="error")
        return execute(request)
    return guard
    

def _run_hypothesis_worker(task: HypothesisTask, incident_context: str = "") -> HypothesisReport:
    """Investigate one bounded hypothesis and return a structured report"""
    
    tools = build_bounded_tools(INVESTIGATION_TOOLS, task.max_tool_calls)
    llm = _get_llm(temperature=0.1, role="worker")
    agent = create_react_agent(
        model=llm.bind_tools(tools, parallel_tool_calls=True),
        tools = ToolNode(tools, wrap_tool_call=_checkpoint_budget(task.max_tool_calls))
    )

    task_context = f"""
    INVESTIGATION TASK:
    {task.model_dump_json(indent=2)}

    INCIDENT_CONTEXT:
    {incident_context or "No additional incident context supplied."}

    CONSTRAINS:
    {task.constraints or ["Stay withing the assigned hypothesis"]}

    REQUIRED CAPABILITIES:
    {task.required_capabilities or ["Use available evidence sources"]}

    Investigate this task now. Do not investigate unrelated hypothesis.
    """

    messages = [SystemMessage(content=WORKER_PROMPT), HumanMessage(content=task_context)]
    try:
        tools = build_bounded_tools(INVESTIGATION_TOOLS, task.max_tool_calls)
        llm = _get_llm(temperature=0.1, role="worker")
        agent = create_react_agent(model=llm.bind_tools(tools, parallel_tool_calls=True),
                                    tools=ToolNode(tools, wrap_tool_call=_checkpoint_budget(task.model_parametrized_name)),)
        for snapshot in agent.stream({"messages": messages}, stream_mode="values", config={"recursion_limit":2 * task.max_tool_calls + 2, "run_name": f"hypothesis-worker-{task.task_id}"}):
            messages = snapshot["messages"]
        report = _summarize(messages, task.task_id)
        report.task_id = task.task_id
        report.tool_observations = collect_tool_observations(messages, task.task_id)
        return report
    
    except Exception as e:
        logger.warning("worker %s blocked (%s) missing=%s", task.task_id, type(e).__name__, e.name if isinstance(e, NameError) else "-",)
        return HypothesisReport(
            task_id = task.task_id, status="blocked", confidence=0.0,
            conclusion = "investigation incomplete",
            evidence_gap = [f"worker could not finish ({type(e).__name__})"],
            tool_observations = collect_tool_observations(messages, task.task_id)
        )


def _summarize(messages, task_id):
    #keep tehe complete tool observation to the report synthesizer
    transcript = "\n\n".join(f"{m.type}: {m.content}" for m in messages if m.type in ("ai", "tool"))

    report_llm = _get_llm(temperature=0.0, role="worker").with_structured_output(HypothesisReport)
    return report_llm.invoke([
        SystemMessage(content=(
            "Convert the investigation transcript into a structured HypothesisReport. "
            "Use only evidence present in the transcript. "
            "Do not invent EvidenceRecord values. "
            "If the evidence is insufficient, use status='inconclusive'.."
            "If required sources or tools were unavailable, use status='blocked' where appropriate."
            f"The task_id must be exactly '{task_id}'."
        )),
        HumanMessage(content=transcript)
    ])


def run_hypothesis_worker(task: HypothesisTask, incident_context: str = "")-> HypothesisReport:
    token = reset_investigation_cache()
    try:
        return _run_hypothesis_worker(task, incident_context)
    finally:
        restore_investigation_cache(token)


def collect_tool_observations(messages, task_id):
    """Preserve actual tool calls and their returned results"""

    calls = {}
    observations = []

    for m in messages:
        for call in getattr(m, "tool_calls", []) or []:
            calls[call["id"]] = call
        
        if m.type != "tool":
            continue
        
        call_id = getattr(m, "tool_call_id", None)
        call = calls.get(call_id)

        if call is None:
            continue

        observations.append({
            "evidence_id": f"{task_id}:{call_id}",
            "tool": call["name"],
            "arguments": call.get("args", {}),
            "result": m.content,
            "status": getattr(m, "status", "success")

        })
    return observations