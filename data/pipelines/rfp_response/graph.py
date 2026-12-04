"""LangGraph for RFP response generation & evaluation (Milestone 9 Part 2).

Input is Part 1's handoff (``trackflow.rfp_intake.handoff/v1``), never the PDF.

Outer graph:  prepare → section_loop × N (parallel per department, Send) → collect
Section loop: generate → [readability ‖ relevance ‖ compliance] → judge
              judge → generate (with feedback) | END (passed / needs_human_review)

Evaluators write to separate state keys, so parallel writes never conflict.
"""

from __future__ import annotations

import operator
import os
from datetime import datetime, timezone
from typing import Annotated, Any, Callable, TypedDict

from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph
from langgraph.types import Send

from data.pipelines.rfp_intake.departments import COUNTRY_CURRENCY, DEPARTMENTS
from data.pipelines.rfp_response import evaluators, generators
from data.pipelines.rfp_response.guidelines import RULES, compliance_context, ontime_sla_pct, proposal_obligations

HANDOFF_CONTRACT_IN = "trackflow.rfp_intake.handoff/v1"
APPROVAL_CONTRACT = "trackflow.rfp_response.approval_handoff/v1"

EventCallback = Callable[[str, str, dict[str, Any]], None]


def max_iterations() -> int:
    return max(1, int(os.getenv("RFP_MAX_ITERATIONS", "3")))


class SectionState(TypedDict, total=False):
    context: dict[str, Any]
    max_iterations: int
    iteration: int
    draft: str
    generator_method: str
    readability: dict[str, Any]
    relevance: dict[str, Any]
    compliance: dict[str, Any]
    evaluation: dict[str, Any]
    section_status: str
    history: Annotated[list[dict[str, Any]], operator.add]


class ResponseState(TypedDict, total=False):
    handoff: dict[str, Any]
    max_iterations: int
    contexts: list[dict[str, Any]]
    obligations: dict[str, Any]
    sections: Annotated[list[dict[str, Any]], operator.add]
    status: str
    approval_handoff: dict[str, Any]


def _emit(config: RunnableConfig | None, department_id: str, event: str, data: dict[str, Any]) -> None:
    callback: EventCallback | None = ((config or {}).get("configurable") or {}).get("on_event")
    if callback:
        callback(department_id, event, data)


# --- Section loop -------------------------------------------------------------

def generate_node(state: SectionState, config: RunnableConfig) -> dict[str, Any]:
    ctx = state["context"]
    iteration = state.get("iteration", 0) + 1
    _emit(config, ctx["department_id"], "drafting", {"iteration": iteration})
    previous = state.get("evaluation")
    feedback = previous["feedback_for_generator"] if previous and not previous["overall_pass"] else None
    result = generators.GENERATORS[ctx["department_id"]](
        ctx, feedback=feedback, previous_draft=state.get("draft"), evaluation=previous if feedback else None
    )
    _emit(config, ctx["department_id"], "under_evaluation", {"iteration": iteration, "draft": result["content"]})
    return {"iteration": iteration, "draft": result["content"], "generator_method": result["method"]}


def readability_node(state: SectionState) -> dict[str, Any]:
    return {"readability": evaluators.evaluate_readability(state["draft"])}


def relevance_node(state: SectionState) -> dict[str, Any]:
    ctx = state["context"]
    return {"relevance": evaluators.evaluate_relevance(state["draft"], ctx["key_aspects"], ctx["open_questions"])}


def compliance_node(state: SectionState) -> dict[str, Any]:
    return {"compliance": evaluators.evaluate_compliance(state["draft"], compliance_context(state["context"]))}


def judge_node(state: SectionState, config: RunnableConfig) -> dict[str, Any]:
    ctx = state["context"]
    iteration = state["iteration"]
    evaluation = evaluators.build_evaluation_result(
        department_id=ctx["department_id"],
        iteration=iteration,
        readability=state["readability"],
        relevance=state["relevance"],
        compliance=state["compliance"],
    )
    if evaluation["overall_pass"]:
        status = "passed"
    elif iteration >= state["max_iterations"]:
        status = "needs_human_review"
    else:
        status = "revising"
    _emit(config, ctx["department_id"], "evaluated", {
        "iteration": iteration,
        "draft": state["draft"],
        "generator_method": state["generator_method"],
        "evaluation": evaluation,
        "section_status": status,
    })
    return {
        "evaluation": evaluation,
        "section_status": status,
        "history": [{
            "iteration": iteration,
            "generator_method": state["generator_method"],
            "overall_pass": evaluation["overall_pass"],
            "feedback_for_generator": evaluation["feedback_for_generator"],
        }],
    }


def after_judge(state: SectionState) -> str:
    return "generate" if state["section_status"] == "revising" else END


def build_section_graph():
    graph = StateGraph(SectionState)
    graph.add_node("generate", generate_node)
    graph.add_node("readability", readability_node)
    graph.add_node("relevance", relevance_node)
    graph.add_node("compliance", compliance_node)
    graph.add_node("judge", judge_node)
    graph.add_edge(START, "generate")
    for evaluator in ("readability", "relevance", "compliance"):
        graph.add_edge("generate", evaluator)
    graph.add_edge(["readability", "relevance", "compliance"], "judge")
    graph.add_conditional_edges("judge", after_judge, ["generate", END])
    return graph.compile()


SECTION_GRAPH = build_section_graph()


# --- Outer graph ----------------------------------------------------------------

def build_contexts(handoff: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    if handoff.get("contract") != HANDOFF_CONTRACT_IN:
        raise ValueError(f"Unsupported handoff contract: {handoff.get('contract')!r}")
    client = handoff.get("client") or {}
    country = client.get("country")
    departments = [d for d in handoff.get("departments") or [] if d.get("department_id") in DEPARTMENTS]
    active = [d["department_id"] for d in departments]
    obligations = proposal_obligations(active)
    contexts = []
    for entry in departments:
        department = DEPARTMENTS[entry["department_id"]]
        contexts.append({
            "ticket_id": handoff.get("ticket_id"),
            "department_id": department.department_id,
            "department_name": department.name,
            "owner": entry.get("owner") or department.owner,
            "client_name": client.get("name"),
            "country": country,
            "currency": COUNTRY_CURRENCY.get(country) if country else None,
            "industry": client.get("industry"),
            "deadline": (handoff.get("deadline") or {}).get("value"),
            "deadline_kind": (handoff.get("deadline") or {}).get("kind"),
            "monthly_volume": handoff.get("monthly_volume"),
            "key_aspects": list(entry.get("key_aspects") or []),
            "open_questions": list(entry.get("open_questions") or []),
            "facts": dict(entry.get("facts") or {}),
            "source_extracts": list(entry.get("source_extracts") or []),
            "active_departments": active,
            "owns_sla": obligations["sla_owner"] == department.department_id,
            "owns_discount_table": True,
        })
    return contexts, obligations


def prepare_node(state: ResponseState) -> dict[str, Any]:
    contexts, obligations = build_contexts(state["handoff"])
    return {"contexts": contexts, "obligations": obligations}


def fan_out(state: ResponseState) -> list[Send] | str:
    if not state.get("contexts"):
        return "collect"
    return [Send("section_loop", {"context": ctx, "max_iterations": state["max_iterations"]}) for ctx in state["contexts"]]


def section_loop_node(state: dict[str, Any], config: RunnableConfig) -> dict[str, Any]:
    limit = state["max_iterations"]
    final = SECTION_GRAPH.invoke(
        {"context": state["context"], "max_iterations": limit, "iteration": 0, "history": []},
        config={"configurable": dict((config or {}).get("configurable") or {}), "recursion_limit": 5 * limit + 10},
    )
    ctx = state["context"]
    return {"sections": [{
        "department_id": ctx["department_id"],
        "department_name": ctx["department_name"],
        "owner": ctx["owner"],
        "section_status": final["section_status"],
        "provisional": final["section_status"] == "needs_human_review",
        "iterations": final["iteration"],
        "generator_method": final["generator_method"],
        "draft_content": final["draft"],
        "evaluation_result": final["evaluation"],
        "history": final["history"],
    }]}


def collect_node(state: ResponseState) -> dict[str, Any]:
    handoff = state["handoff"]
    order = list(DEPARTMENTS)
    sections = sorted(state.get("sections") or [], key=lambda s: order.index(s["department_id"]))
    provisional = [s["department_id"] for s in sections if s["provisional"]]
    status = "needs_human_review" if provisional or not sections else "under_evaluation"
    client = handoff.get("client") or {}
    approval = {
        "contract": APPROVAL_CONTRACT,
        "ticket_id": handoff.get("ticket_id"),
        "rfp_id": handoff.get("rfp_id"),
        "status": status,
        "next_stage": "waiting_for_approval",
        "client": client,
        "currency": COUNTRY_CURRENCY.get(client.get("country") or ""),
        "iteration_limit": state["max_iterations"],
        "ontime_sla_pct": ontime_sla_pct(),
        "proposal_obligations": state.get("obligations") or {},
        "guideline_rule_ids": [rule.rule_id for rule in RULES],
        "provisional_sections": provisional,
        "sections": [
            {
                "department_id": s["department_id"],
                "department_name": s["department_name"],
                "owner": s["owner"],
                "approver": s["owner"],
                "section_status": s["section_status"],
                "provisional": s["provisional"],
                "iterations": s["iterations"],
                "draft_content": s["draft_content"],
                "evaluation_result": s["evaluation_result"],
            }
            for s in sections
        ],
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }
    return {"status": status, "approval_handoff": approval}


def build_graph():
    graph = StateGraph(ResponseState)
    graph.add_node("prepare", prepare_node)
    graph.add_node("section_loop", section_loop_node)
    graph.add_node("collect", collect_node)
    graph.add_edge(START, "prepare")
    graph.add_conditional_edges("prepare", fan_out, ["section_loop", "collect"])
    graph.add_edge("section_loop", "collect")
    graph.add_edge("collect", END)
    return graph.compile()


RESPONSE_GRAPH = build_graph()


def run_response(
    handoff: dict[str, Any], *, on_event: EventCallback | None = None, iteration_limit: int | None = None
) -> ResponseState:
    limit = iteration_limit or max_iterations()
    return RESPONSE_GRAPH.invoke(
        {"handoff": handoff, "max_iterations": limit, "sections": []},
        config={"configurable": {"on_event": on_event}},
    )
