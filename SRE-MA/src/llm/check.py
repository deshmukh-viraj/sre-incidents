"""
Optional direct provider checks, no alerts, telemetry or write tools
"""

import argparse
import os

from langchain_core.messages import ToolMessage, HumanMessage
from langchain_core.tools import tool
from src.agents.investigation_schemas import HypothesisReport
from src.agents.utils import _get_llm
from src.llm.models import scheduler

@tool
def synthetic_read() -> str:
    """return a synthetic metrics for offline validation"""
    return "42"

def check_worker(model):
    prompt = HumanMessage(content="Call synthetic_read exactly once. This is a synthetic test.")
    bound = model.bind_tools([synthetic_read], parallel_tool_calls=True)
    first = bound.invoke([prompt])
    if len(first.tool_calls) != 1 or first.tool_calls[0]["name"] != synthetic_read.name:
        raise RuntimeError("Expected one synthetic tool call")
    call = first.tool_calls[0]
    replay = ToolMessage(content=synthetic_read.invoke(call["args"]), tool_call_id=call["id"])
    final = bound.invoke([prompt, first, replay, HumanMessage(content="State the metric value from the result. do not call more tools")])
    
    if final.tool_calls or "42" not in str(final.content):
        raise RuntimeError("Model failed to read the tool reponse")
    report = model.with_structured_output(HypothesisReport).invoke(
        "Produce a completed report for task_id H1. The synthetic metric value is 42. State the value in the conclusion. Leave all evidence arrays empty"
    )
    if not report or report.task_id != "H1" or report.status != "completed" or "42" not in report.conclusion:
        raise RuntimeError("Worker report validation failed")

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="send synthetic requests that may incur charges")
    args = parser.parse_args()

    os.environ["LLM_FALLBACK_ROLES"] = ""
    failures = 0
    for name, role in (("openrouter", "worker"), ("codecraft", "primary")):
        try:
            model = _get_llm(role=role)
            pool = scheduler().pools[name]
            print(f"{name} configured, rpm={pool.rpm}, parallel={pool.parallel}")
            if args.live:
                check_worker(model)
                print(f"{name} passed worker tool and report checks")
        except Exception as ex:
            failures += 1
            print(f"{name} failed ({type(ex).__name__})")
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())