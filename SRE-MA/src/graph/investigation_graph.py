"""Parallel hypothesis investigation using Langgraph"""

import logging
import operator

from typing import List, Annotated, TypedDict
from langgraph.graph import StateGraph, START, END
from langgraph.types import Send
from src.agents.investigation_schemas import HypothesisTask, HypothesisReport
from src.agents.investigation_supervisor import plan_hypotheses, MAX_WORKERS
from src.agents.hypothesis_worker import run_hypothesis_worker

logger = logging.getLogger(__name__)

class InvestigationState(TypedDict, total=False):
    incident_context: str
    tasks: List[HypothesisTask]
    reports: Annotated[List[HypothesisReport], operator.add]

class WorkerState(TypedDict):
    task: HypothesisTask
    incident_context: str

def planner_node(state: InvestigationState)-> dict:
    tasks = plan_hypotheses(state["incident_context"])
    return {"tasks": tasks}

def dispatch_workers(state: InvestigationState):
    return [
        Send("hypothesis_worker", {
            "task":task,
            "incident_context": state["incident_context"]
        },)
        for task in state["tasks"]
    ]

def worker_node(state: InvestigationState)-> dict:
    task = state["task"]
    try:
        report = run_hypothesis_worker(task=task, incident_context=state["incident_context"],)
    except Exception:
        logger.exception("Hypothesis worker failed: %s", task.task_id)

        report = HypothesisReport(
            task_id=task.task_id,
            status="blocked",
            conclusion="worker execution failed",
            confidence=0.0,
            evidence_gaps=["Investigation could not be completed"],
        )
    return {"reports": [report]}

def collect_reports(state: InvestigationState)-> dict:
    """ensure every dispatched task returned one report"""
    expected = {task.task_id for task in state["tasks"]}
    actual = [report.task_id for report in state.get("reports", [])]
    
    if set(actual) != expected or len(actual) != len(expected):
        raise RuntimeError("Investigation report/task mismatch")

    return {}

def build_investigation_graph():
    graph = StateGraph(InvestigationState)

    graph.add_node("planner", planner_node)
    graph.add_node("hypothesis_worker", worker_node)
    graph.add_node("collect_reports", collect_reports)

    graph.add_edge(START, "planner")
    graph.add_conditional_edges("planner", dispatch_workers, ["hypothesis_worker"])
    graph.add_edge("hypothesis_worker", "collect_reports")
    graph.add_edge("collect_reports", END)
    
    return graph.compile()

investigation_graph = build_investigation_graph()

def investigate(incident_context: str)-> List[HypothesisReport]:
    result = investigation_graph.invoke({"incident_context": incident_context, "reports": []}, 
    config={
        "max_concurrency": MAX_WORKERS,
        "recursion_limit": 10,
        "run_name": "parallel-investigation"
    })
    return sorted(result["reports"], key=lambda report: report.task_id)