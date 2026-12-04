"""LangGraph Evaluator-Optimizer loop for resolving visual evidence gaps."""

from __future__ import annotations

import logging
from typing import TypedDict

from langgraph.graph import END, StateGraph
from pydantic import BaseModel, Field

from src.ingestion.vision_pass import analyze_shot_group_visual, group_shots_for_vision, recheck_shot
from src.llm.client import LLMClient
from src.models.shot import ShotRecord

logger = logging.getLogger(__name__)


class EvidenceGapAssessment(BaseModel):
    is_complete: bool = Field(
        description="True when characters, key objects, and actions referenced in dialogue are visually clear."
    )
    missing_shot_ids: list[str] = Field(
        default_factory=list,
        description="Shot IDs (up to 8) where dialogue references an unseen object/action/person or story context is ambiguous.",
    )
    reasoning: str = Field(default="", description="Brief note on what visual context is missing.")


class EvidenceState(TypedDict):
    shot_records: list[dict]
    video_path: str
    model: str
    run_id: str
    missing_shot_ids: list[str]
    round: int
    max_rounds: int


JUDGE_PROMPT = """
Review the chronological shot_records JSON (audio + any confirmed visual fields).
Check whether the story understanding is complete enough to build an accurate trailer:
1. Look for deictic or ambiguous dialogue (e.g., "ye", "woh", "yahan", "look at this",
   "what happened", reactions to something off-screen) where the referenced object,
   action, or speaker is NOT yet confirmed in that shot's `visual` field.
2. Look for sudden scene or character shifts where speaker identity or location is unclear.
3. Only flag shots whose `coverage` is still `"audio_only"` (do not re-flag shots already `"frame_confirmed"`).
4. Return at most 8 `missing_shot_ids` per round, prioritized by narrative importance.
If everything important is clear, set `is_complete` to true and return an empty list.
"""


def judge_completeness(state: EvidenceState) -> dict:
    unconfirmed_ids = {
        s["shot_id"] for s in state["shot_records"] if s.get("coverage") != "frame_confirmed"
    }
    if not unconfirmed_ids or state["round"] >= state["max_rounds"]:
        return {"missing_shot_ids": []}

    compact_shots = [
        {
            "shot_id": s["shot_id"],
            "start": s["start"],
            "end": s["end"],
            "coverage": s.get("coverage", "audio_only"),
            "audio": {k: v for k, v in (s.get("audio") or {}).items() if v},
            **(
                {"visual": {k: v for k, v in s["visual"].items() if v}}
                if s.get("coverage") == "frame_confirmed" and any((s.get("visual") or {}).values())
                else {}
            ),
        }
        for s in state["shot_records"]
    ]

    assessment = LLMClient(mode="live").generate_structured(
        system_prompt=JUDGE_PROMPT,
        media=None,
        context={"round": state["round"], "shot_records": compact_shots},
        response_schema=EvidenceGapAssessment,
        cache_key=f"{state['run_id']}-evidence-judge-r{state['round']}",
        model=state["model"],
    )

    valid_missing = [
        sid for sid in assessment.missing_shot_ids if sid in unconfirmed_ids
    ][:8]

    logger.info(
        "Evidence judge round %d (complete=%s): flagged %d shots %s — %s",
        state["round"],
        assessment.is_complete,
        len(valid_missing),
        valid_missing,
        assessment.reasoning,
    )
    return {"missing_shot_ids": valid_missing}


def recheck_flagged_shots(state: EvidenceState) -> dict:
    target_ids = set(state["missing_shot_ids"])
    llm = LLMClient(mode="live")

    records = [ShotRecord.model_validate(s) for s in state["shot_records"]]
    for rec in records:
        rec.visual_needed = rec.shot_id in target_ids

    # Batch nearby flagged shots onto contact sheets, or use 5-frame deep check for isolated shots
    groups = group_shots_for_vision(records)
    updated_by_id: dict[str, ShotRecord] = {}
    for group in groups:
        if len(group) == 1:
            patched = recheck_shot(
                group[0], state["video_path"], llm, frame_count=5, model=state["model"]
            )
            updated_by_id[patched.shot_id] = patched
        else:
            for patched in analyze_shot_group_visual(
                group, state["video_path"], llm, model=state["model"]
            ):
                updated_by_id[patched.shot_id] = patched

    merged = []
    for rec in records:
        final_rec = updated_by_id.get(rec.shot_id, rec)
        if final_rec.coverage == "frame_confirmed":
            final_rec.visual_needed = False
        merged.append(final_rec.model_dump())
    return {
        "shot_records": merged,
        "round": state["round"] + 1,
        "missing_shot_ids": [],
    }


def _route_after_judge(state: EvidenceState) -> str:
    if state["missing_shot_ids"] and state["round"] < state["max_rounds"]:
        return "recheck_shots"
    return END


def build_evidence_graph():
    graph = StateGraph(EvidenceState)
    graph.add_node("judge_completeness", judge_completeness)
    graph.add_node("recheck_shots", recheck_flagged_shots)

    graph.set_entry_point("judge_completeness")
    graph.add_conditional_edges(
        "judge_completeness",
        _route_after_judge,
        {"recheck_shots": "recheck_shots", END: END},
    )
    graph.add_edge("recheck_shots", "judge_completeness")
    return graph.compile()


def refine_shot_evidence(
    shot_evidence: list[dict],
    video_path: str,
    model: str,
    run_id: str,
    max_rounds: int = 2,
) -> list[dict]:
    """Run the LangGraph visual-verification loop and return enriched shot records."""
    app = build_evidence_graph()
    final_state = app.invoke({
        "shot_records": shot_evidence,
        "video_path": video_path,
        "model": model,
        "run_id": run_id,
        "missing_shot_ids": [],
        "round": 0,
        "max_rounds": max_rounds,
    })
    return final_state["shot_records"]