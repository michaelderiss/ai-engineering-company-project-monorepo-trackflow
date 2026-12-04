"""Dedicated LangGraph for RFP intake (Milestone 9 Part 1).

convert -> classify -> (discard | extract_metadata -> orchestrate
  -> [department_worker x N in parallel via Send] -> synthesize -> route_handoff)

Separate from the CX agent graph in ``services/agent``. Nodes are pure (no DB
access); ``runner.process_ticket`` persists results and reports stages.
"""

from __future__ import annotations

import operator
from typing import Annotated, Any, Callable, TypedDict

from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph
from langgraph.types import Send

from data.pipelines.rfp_intake.classifier import classify_document
from data.pipelines.rfp_intake.conversion import pdf_to_markdown
from data.pipelines.rfp_intake.metadata import extract_metadata
from data.pipelines.rfp_intake.orchestrator import orchestrate
from data.pipelines.rfp_intake.readability_metrics import compute_readability
from data.pipelines.rfp_intake.synthesizer import synthesize
from data.pipelines.rfp_intake.workers import run_worker


class IntakeState(TypedDict, total=False):
    ticket_id: str
    rfp_id: str
    pdf_path: str
    override_classification: bool
    markdown: str
    readability: dict[str, Any]
    classification: dict[str, Any]
    metadata: dict[str, Any]
    tasks: list[dict[str, Any]]
    skipped_departments: list[dict[str, Any]]
    unassigned_requirements: list[dict[str, Any]]
    department_results: Annotated[list[dict[str, Any]], operator.add]
    sales_summary: dict[str, Any]
    handoff: dict[str, Any]
    status: str
    trace: Annotated[list[str], operator.add]


class WorkerInput(TypedDict):
    task: dict[str, Any]


def _report(config: RunnableConfig | None, stage: str) -> None:
    callback: Callable[[str], None] | None = ((config or {}).get("configurable") or {}).get("on_stage")
    if callback:
        callback(stage)


def convert_node(state: IntakeState, config: RunnableConfig) -> dict[str, Any]:
    _report(config, "converting_pdf")
    markdown = state.get("markdown") or pdf_to_markdown(state["pdf_path"])
    return {"markdown": markdown, "readability": compute_readability(markdown), "trace": ["convert"]}


def classify_node(state: IntakeState, config: RunnableConfig) -> dict[str, Any]:
    _report(config, "classifying")
    classification = classify_document(state["markdown"])
    if state.get("override_classification") and not classification["is_rfp"]:
        classification = {
            **classification,
            "is_rfp": True,
            "overridden_by_human": True,
            "original_reason": classification["reason"],
            "reason": "Accepted by a manager override after an automatic rejection (false negative).",
        }
    return {"classification": classification, "trace": ["classify"]}


def discard_node(state: IntakeState, config: RunnableConfig) -> dict[str, Any]:
    _report(config, "discarding")
    return {"status": "discarded", "trace": ["discard"]}


def extract_metadata_node(state: IntakeState, config: RunnableConfig) -> dict[str, Any]:
    _report(config, "extracting_metadata")
    return {"metadata": extract_metadata(state["markdown"]), "trace": ["extract_metadata"]}


def orchestrate_node(state: IntakeState, config: RunnableConfig) -> dict[str, Any]:
    _report(config, "orchestrating")
    plan = orchestrate(state["markdown"], state["metadata"])
    return {
        "tasks": plan["tasks"],
        "skipped_departments": plan["skipped_departments"],
        "unassigned_requirements": plan["unassigned_requirements"],
        "trace": ["orchestrate"],
    }


def department_worker_node(state: WorkerInput, config: RunnableConfig) -> dict[str, Any]:
    _report(config, "department_workers")
    result = run_worker(state["task"])
    return {"department_results": [result], "trace": [f"worker:{result['department_id']}"]}


def synthesize_node(state: IntakeState, config: RunnableConfig) -> dict[str, Any]:
    _report(config, "synthesizing")
    summary, handoff = synthesize(
        ticket_id=state.get("ticket_id", ""),
        rfp_id=state.get("rfp_id", ""),
        metadata=state["metadata"],
        readability=state.get("readability") or {},
        results=state.get("department_results") or [],
        skipped=state.get("skipped_departments") or [],
        unassigned=state.get("unassigned_requirements") or [],
    )
    return {"sales_summary": summary, "handoff": handoff, "trace": ["synthesize"]}


def route_handoff_node(state: IntakeState, config: RunnableConfig) -> dict[str, Any]:
    _report(config, "routing")
    return {"status": "intake_complete", "trace": ["route_handoff"]}


def after_classify(state: IntakeState) -> str:
    return "extract_metadata" if state["classification"]["is_rfp"] else "discard"


def fan_out(state: IntakeState) -> list[Send] | str:
    if not state.get("tasks"):
        return "synthesize"
    return [Send("department_worker", {"task": task}) for task in state["tasks"]]


def build_graph():
    graph = StateGraph(IntakeState)
    graph.add_node("convert", convert_node)
    graph.add_node("classify", classify_node)
    graph.add_node("discard", discard_node)
    graph.add_node("extract_metadata", extract_metadata_node)
    graph.add_node("orchestrate", orchestrate_node)
    graph.add_node("department_worker", department_worker_node)
    graph.add_node("synthesize", synthesize_node)
    graph.add_node("route_handoff", route_handoff_node)

    graph.add_edge(START, "convert")
    graph.add_edge("convert", "classify")
    graph.add_conditional_edges("classify", after_classify, ["extract_metadata", "discard"])
    graph.add_edge("discard", END)
    graph.add_edge("extract_metadata", "orchestrate")
    graph.add_conditional_edges("orchestrate", fan_out, ["department_worker", "synthesize"])
    graph.add_edge("department_worker", "synthesize")
    graph.add_edge("synthesize", "route_handoff")
    graph.add_edge("route_handoff", END)
    return graph.compile()


INTAKE_GRAPH = build_graph()


def run_intake(
    *,
    pdf_path: str | None = None,
    markdown: str | None = None,
    ticket_id: str = "",
    rfp_id: str = "",
    override_classification: bool = False,
    on_stage: Callable[[str], None] | None = None,
) -> IntakeState:
    if not pdf_path and not markdown:
        raise ValueError("run_intake needs a pdf_path or markdown")
    initial: IntakeState = {
        "ticket_id": ticket_id,
        "rfp_id": rfp_id,
        "override_classification": override_classification,
        "department_results": [],
        "trace": [],
    }
    if pdf_path:
        initial["pdf_path"] = str(pdf_path)
    if markdown:
        initial["markdown"] = markdown
    return INTAKE_GRAPH.invoke(initial, config={"configurable": {"on_stage": on_stage}})
