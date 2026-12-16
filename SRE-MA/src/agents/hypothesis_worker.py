"""Reusable, bounded worker for investigating one SRE hypothesis"""

from langchain_core.messages import HumanMessage, SystemMessage
from langgraph.prebuilt import create_react_agent

from src.agents.utils import _get_llm
from src.agents.investigation_schemas import HypothesisReport, HypothesisTask
from src.tools.agent_tool import INVESTIGATION_TOOLS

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

def run_hypothesis_worker(task: HypothesisTask, incident_context: str = "") -> HypothesisReport:
    """Investigate one bounded hypothesis and return a structured report"""
    
    llm = _get_llm(temperature=0.1)
    agent = create_react_agent(
        model=llm.bind_tools(INVESTIGATION_TOOLS, parallel_tool_calls=True),
        tools=INVESTIGATION_TOOLS,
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

    result = agent.invoke({
        "messages": [SystemMessage(content=WORKER_PROMPT), HumanMessage(content=task_context),]
    },
    config = {
        "recursion_limit": 2 * task.max_tool_calls + 2,
        "run_name": f"hypothesis-worker-{task.task_id}"
    }
    )

    messages = result.get("messages", [])

    #keep tehe complete tool observation to the report synthesizer
    transcript = "\n\n".join(f"{message.type}: {str(message.content)}" for message in messages if message.type in ("ai", "tool"))

    report_llm = _get_llm(temperature=0.0).with_structured_output(HypothesisReport)
    report = report_llm.invoke([
        SystemMessage(content=(
            "Convert the investigation transcript into a structured HypothesisReport. "
            "Use only evidence present in the transcript. "
            "Do not invent EvidenceRecord values. "
            "If the evidence is insufficient, use status='inconclusive'.."
            "If required sources or tools were unavailable, use status='blocked' where appropriate."
            f"The task_id must be exactly '{task.task_id}'."
        )),
        HumanMessage(content=transcript)
    ])

    report.task_id = task.task_id
    return report