"""LangGraph DAG compilation with bounded verification retries and HITL checkpoints."""
from __future__ import annotations

from typing import Any, Literal

from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt
from sqlalchemy.ext.asyncio import AsyncSession

from src.agents.auditor import run_auditor
from src.agents.creator import run_creator
from src.agents.formatter import run_formatter
from src.agents.legal_checker import run_legal_checker
from src.agents.moderator import run_moderator
from src.agents.penalizer import run_penalizer
from src.agents.researcher import run_researcher
from src.agents.state import CampaignState
from src.core.config import WorkspaceMode, get_settings
from src.providers.registry import ProviderBundle


def build_campaign_graph(
    providers: ProviderBundle,
    session: AsyncSession,
    checkpointer: Any | None = None,
) -> Any:
    """Compile the 7-agent editorial DAG with triple verification gates and bounded retries."""
    settings = get_settings()

    async def researcher_node(state: CampaignState) -> dict[str, Any]:
        return await run_researcher(state, providers, session)

    async def formatter_node(state: CampaignState) -> dict[str, Any]:
        return await run_formatter(state, providers, session)

    async def creator_node(state: CampaignState) -> dict[str, Any]:
        return await run_creator(state, providers)

    async def auditor_node(state: CampaignState) -> dict[str, Any]:
        return await run_auditor(state, providers)

    async def legal_node(state: CampaignState) -> dict[str, Any]:
        return await run_legal_checker(state, providers)

    async def penalizer_node(state: CampaignState) -> dict[str, Any]:
        return await run_penalizer(state, providers)

    async def prepare_retry_node(state: CampaignState) -> dict[str, Any]:
        reports = state.get("gate_reports", {})
        feedback_parts = []
        failed_keys: list[str] = []
        retry_all = False

        for gate_name in ("audit", "legal", "penalizer"):
            gate = reports.get(gate_name, {})
            if not gate.get("passed", True):
                if gate.get("feedback"):
                    feedback_parts.append(f"[{gate_name.upper()}] {gate['feedback']}")
                if gate_name in ("audit", "legal"):
                    gate_keys = gate.get("failed_keys") or []
                    if not gate_keys:
                        retry_all = True
                    failed_keys.extend(gate_keys)
                elif gate_name == "penalizer":
                    deductions = gate.get("deductions") or []
                    if not deductions:
                        retry_all = True
                    for d in deductions:
                        plat = d.get("platform")
                        if not plat or plat == "all":
                            retry_all = True
                        else:
                            failed_keys.append(str(plat))

        return {
            "retry_count": int(state.get("retry_count", 0)) + 1,
            "rewrite_instructions": "\n".join(feedback_parts),
            "failed_draft_keys": [] if retry_all else list(dict.fromkeys(failed_keys)),
        }

    async def moderator_node(state: CampaignState) -> dict[str, Any]:
        return await run_moderator(state, providers)

    async def finalize_node(state: CampaignState) -> dict[str, Any]:
        reports = state.get("gate_reports", {})
        mod_passed = reports.get("moderator", {}).get("passed", True)
        if not mod_passed:
            return {"status": "FAILED", "error": "Failed pre-publish moderation scan."}

        mode = state.get("workspace_mode", WorkspaceMode.HITL_APPROVAL.value)
        if mode == WorkspaceMode.DRY_RUN.value:
            return {"status": "APPROVED"}
        if mode == WorkspaceMode.AUTO_PILOT.value:
            return {"status": "APPROVED", "hitl_approved": True}

        # HITL_APPROVAL pauses on a durable interrupt until a human resumes the
        # graph with Command(resume="approve" | "reject").
        decision = state.get("hitl_decision")
        if decision is None:
            decision = interrupt({"campaign_id": state.get("campaign_id"), "gate": "hitl"})
        if decision == "approve":
            return {"status": "APPROVED", "hitl_approved": True}
        return {"status": "FAILED", "error": "Rejected by human reviewer (HITL)."}

    async def fail_node(state: CampaignState) -> dict[str, Any]:
        return {
            "status": "FAILED",
            "error": state.get("rewrite_instructions") or "Exceeded verification retry limit.",
        }

    def route_after_penalizer(
        state: CampaignState,
    ) -> Literal["moderator", "prepare_retry", "fail"]:
        reports = state.get("gate_reports", {})
        audit_ok = reports.get("audit", {}).get("passed", False)
        legal_ok = reports.get("legal", {}).get("passed", False)
        penalizer_ok = reports.get("penalizer", {}).get("passed", False)

        if audit_ok and legal_ok and penalizer_ok:
            return "moderator"

        retries = int(state.get("retry_count", 0))
        if retries < settings.max_verification_retries:
            return "prepare_retry"
        return "fail"

    builder = StateGraph(CampaignState)
    builder.add_node("researcher", researcher_node)
    builder.add_node("formatter", formatter_node)
    builder.add_node("creator", creator_node)
    builder.add_node("auditor", auditor_node)
    builder.add_node("legal_checker", legal_node)
    builder.add_node("penalizer", penalizer_node)
    builder.add_node("prepare_retry", prepare_retry_node)
    builder.add_node("moderator", moderator_node)
    builder.add_node("finalize", finalize_node)
    builder.add_node("fail", fail_node)

    builder.add_edge(START, "researcher")
    builder.add_edge("researcher", "formatter")
    builder.add_edge("formatter", "creator")
    builder.add_edge("creator", "auditor")
    builder.add_edge("auditor", "legal_checker")
    builder.add_edge("legal_checker", "penalizer")
    builder.add_conditional_edges(
        "penalizer",
        route_after_penalizer,
        {
            "moderator": "moderator",
            "prepare_retry": "prepare_retry",
            "fail": "fail",
        },
    )
    builder.add_edge("prepare_retry", "creator")
    builder.add_edge("moderator", "finalize")
    builder.add_edge("finalize", END)
    builder.add_edge("fail", END)

    return builder.compile(checkpointer=checkpointer or MemorySaver())
