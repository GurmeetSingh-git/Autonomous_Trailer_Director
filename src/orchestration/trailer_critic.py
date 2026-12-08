"""Evidence-bounded pacing and polish pass for a planned trailer."""

from __future__ import annotations

import logging
from typing import Any, Literal

from pydantic import BaseModel, Field

from src.llm.client import LLMClient
from src.rendering.text_overlays import clamp_card_duration
from src.verification.validator import Validator

logger = logging.getLogger(__name__)

MAX_CLIP_SECONDS = 8.0
MIN_CLIP_SECONDS = 1.0
MAX_TEXT_CARDS = 3
ESTIMATED_PLAN_COST_USD = 0.02
ESTIMATED_POLISH_COST_USD = 0.02

Transition = Literal["hard_cut", "micropause", "fade_to_black", "crossfade"]


class PolishTextCard(BaseModel):
    content: str = Field(min_length=1, max_length=80)
    emphasis: Literal["subtle", "bold", "dramatic"] = "bold"
    position: Literal["center", "lower_third"] = "center"
    case: Literal["upper", "as_written"] = "upper"
    duration: float = Field(default=2.0, ge=1.2, le=3.5)
    reason: str = Field(min_length=1, max_length=240)


class TrailerPolishEdit(BaseModel):
    segment_index: int = Field(ge=0)
    split_after_shot_ids: list[str] = Field(
        default_factory=list,
        description="Verified source shot IDs where this segment can be split.",
    )
    transition_after: Transition | None = None
    transition_reason: str = ""
    text_card: PolishTextCard | None = None


class TrailerSpoilerWarning(BaseModel):
    segment_index: int = Field(ge=0)
    reason: str = Field(min_length=1, max_length=400)


class TrailerPolishReview(BaseModel):
    summary: str = ""
    edits: list[TrailerPolishEdit] = Field(default_factory=list)
    spoiler_warnings: list[TrailerSpoilerWarning] = Field(default_factory=list)


POLISH_PROMPT = """
You are polishing an existing trailer edit plan, not creating a new one.
Keep the current order and story intent. Do not invent footage, dialogue,
events, characters, or plot facts.

Review the supplied segments for pacing. For clips longer than 8 seconds,
recommend splits only at the end of a listed source shot, using that shot's
exact ID. Prefer boundaries that preserve a complete action or utterance;
do not split a sentence or create clips shorter than one second. If no good
verified boundary exists, leave the clip intact.

Review each transition between adjacent segments. Keep hard cuts as the
majority, but for plans with four or more segments aim for one or two
evidence-supported transitions other than hard_cut, distributed across the
timeline rather than concentrated at the penultimate cut. Use a micropause
to let a moment land, a crossfade only when the adjacent moments are visually
or emotionally connected, and fade_to_black for an earned emotional reset;
do not reserve it automatically for the final beat. Leave the final segment's
transition_after as hard_cut because it has no following clip. When changing
a transition, provide a concise reason grounded in both adjacent segments.

You may add or improve a short, evidence-grounded text card, but recommend no
more than three cards total.
Use protected_facts to flag possible spoilers; a warning is not permission
to reveal the fact. The independent Validator will check the final plan.

Return edits only for segments that need a change. segment_index refers to
the supplied segment order. Never change source ranges directly. All split
IDs must come from that segment's listed source_shots.
"""


def _segment_shot_context(
    segments: list[dict[str, Any]],
    shot_records: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    shots_by_id = {shot["shot_id"]: shot for shot in shot_records}
    context: list[dict[str, Any]] = []
    for index, segment in enumerate(segments):
        start = float(segment.get("start", segment.get("source_in", 0)))
        end = float(segment.get("end", segment.get("source_out", 0)))
        segment_shots = []
        for shot_id in segment.get("source_shots", []):
            shot = shots_by_id.get(shot_id)
            if shot is None:
                continue
            shot_start = float(shot.get("start", 0))
            shot_end = float(shot.get("end", 0))
            if shot_end <= start or shot_start >= end:
                continue
            audio = shot.get("audio") or {}
            visual = shot.get("visual") or {}
            segment_shots.append({
                "shot_id": shot_id,
                "start": shot_start,
                "end": shot_end,
                "audio": {
                    key: value
                    for key, value in audio.items()
                    if value and key in {"dialogue", "events", "speaker"}
                },
                "visual": {
                    key: value
                    for key, value in visual.items()
                    if value and key in {"description", "action", "characters", "objects"}
                },
            })
        context.append({
            "segment_index": index,
            "scene_id": segment.get("scene_id"),
            "label": segment.get("label"),
            "start": start,
            "end": end,
            "reason": segment.get("reason", ""),
            "transition_after": segment.get("transition_after", "hard_cut"),
            "text_card": segment.get("text_card"),
            "source_shots": segment_shots,
        })
    return context


def _apply_split_points(
    segment: dict[str, Any],
    split_after_shot_ids: list[str],
    shots_by_id: dict[str, dict[str, Any]],
    segment_index: int,
) -> list[dict[str, Any]]:
    start = float(segment.get("start", segment.get("source_in", 0)))
    end = float(segment.get("end", segment.get("source_out", 0)))
    if end - start <= MAX_CLIP_SECONDS or not split_after_shot_ids:
        return [segment]

    allowed_shots = set(segment.get("source_shots", []))
    boundaries: set[float] = set()
    for shot_id in split_after_shot_ids:
        shot = shots_by_id.get(shot_id)
        if shot_id not in allowed_shots or shot is None:
            logger.warning(
                "Trailer polish ignored unknown split shot %s for segment %d.",
                shot_id,
                segment_index,
            )
            continue
        boundary = float(shot.get("end", 0))
        if start + MIN_CLIP_SECONDS < boundary < end - MIN_CLIP_SECONDS:
            boundaries.add(boundary)

    cuts: list[float] = []
    cursor = start
    for boundary in sorted(boundaries):
        interval = boundary - cursor
        if MIN_CLIP_SECONDS <= interval <= MAX_CLIP_SECONDS:
            cuts.append(boundary)
            cursor = boundary

    if not cuts:
        return [segment]

    ranges = list(zip([start, *cuts], [*cuts, end]))
    source_shots = segment.get("source_shots", [])
    parts: list[dict[str, Any]] = []
    for part_index, (part_start, part_end) in enumerate(ranges):
        part = dict(segment)
        part["start"] = part_start
        part["end"] = part_end
        part["source_in"] = part_start
        part["source_out"] = part_end
        part["source_shots"] = [
            shot_id
            for shot_id in source_shots
            if shot_id in shots_by_id
            and float(shots_by_id[shot_id].get("end", 0)) > part_start
            and float(shots_by_id[shot_id].get("start", 0)) < part_end
        ]
        if part_index:
            base_id = segment.get("id") or f"segment-{segment_index + 1}"
            part["id"] = f"{base_id}-split-{part_index + 1}"
            part["text_card"] = None
        if part_index < len(ranges) - 1:
            part["transition_after"] = "hard_cut"
            part["transition_reason"] = "Cut at a verified source-shot boundary."
        parts.append(part)
    return parts


def polish_trailer_plan(
    plan: dict[str, Any],
    story_map: dict[str, Any],
    shot_records: list[dict[str, Any]],
    constraint_map: dict[str, Any],
    audience: str,
    model: str,
    run_id: str,
    llm: LLMClient,
) -> dict[str, Any]:
    """Apply validated pacing edits and re-run the independent Validator."""
    original_segments = plan.get("segments", [])
    review = llm.generate_structured(
        system_prompt=POLISH_PROMPT,
        media=None,
        context={
            "audience": audience,
            "audience_promise": plan.get("audience_promise", ""),
            "segments": _segment_shot_context(original_segments, shot_records),
            "scene_summaries": [
                {
                    "id": scene.get("id"),
                    "title": scene.get("title"),
                    "description": scene.get("description", ""),
                    "spoiler_level": scene.get("spoiler_level", scene.get("spoilerLevel", "low")),
                }
                for scene in story_map.get("scenes", [])
            ],
            "protected_facts": constraint_map.get("metadata", {}).get("protected_facts", []),
        },
        response_schema=TrailerPolishReview,
        cache_key=f"{run_id}-trailer-polish",
        model=model,
    )

    edits_by_index: dict[int, TrailerPolishEdit] = {}
    for edit in review.edits:
        if edit.segment_index >= len(original_segments):
            logger.warning(
                "Trailer polish ignored edit for missing segment index %d.",
                edit.segment_index,
            )
            continue
        if edit.segment_index in edits_by_index:
            logger.warning(
                "Trailer polish ignored duplicate edit for segment index %d.",
                edit.segment_index,
            )
            continue
        edits_by_index[edit.segment_index] = edit

    shots_by_id = {shot["shot_id"]: shot for shot in shot_records}
    polished_segments: list[dict[str, Any]] = []
    card_count = sum(bool(segment.get("text_card")) for segment in original_segments)
    applied_edits: list[dict[str, Any]] = []
    for index, original in enumerate(original_segments):
        edit = edits_by_index.get(index)
        segment = dict(original)
        if edit is None:
            polished_segments.append(segment)
            continue

        text_card_applied = False
        if edit.transition_after is not None:
            segment["transition_after"] = edit.transition_after
            segment["transition_reason"] = edit.transition_reason

        if edit.text_card is not None:
            word_count = len(edit.text_card.content.split())
            if not 3 <= word_count <= 8:
                logger.warning(
                    "Trailer polish ignored a text card with %d words for segment index %d.",
                    word_count,
                    index,
                )
            elif segment.get("text_card") or card_count < MAX_TEXT_CARDS:
                if not segment.get("text_card"):
                    card_count += 1
                segment["text_card"] = edit.text_card.model_dump()
                text_card_applied = True
            else:
                logger.warning(
                    "Trailer polish ignored an extra text card for segment index %d.",
                    index,
                )

        parts = _apply_split_points(
            segment,
            edit.split_after_shot_ids,
            shots_by_id,
            index,
        )
        polished_segments.extend(parts)
        applied_edits.append({
            "segment_index": index,
            "split_count": len(parts) - 1,
            "transition_after": segment.get("transition_after"),
            "text_card_applied": text_card_applied,
        })

    polished_plan = dict(plan)
    polished_plan["segments"] = polished_segments
    polished_plan["duration_seconds"] = sum(
        float(segment.get("end", 0)) - float(segment.get("start", 0))
        + (
            clamp_card_duration(float(segment["text_card"].get("duration", 2.0)))
            if segment.get("text_card")
            else 0
        )
        for segment in polished_segments
    )
    metadata = constraint_map.get("metadata", {})
    validation = Validator().validate(
        polished_segments,
        {
            "scene_ids": metadata.get(
                "scene_ids",
                [scene.get("id") for scene in story_map.get("scenes", [])],
            ),
            "cleared_scene_ids": metadata.get("cleared_scene_ids", []),
            "expired_assets": metadata.get("expired_assets", []),
            "protected_facts": metadata.get("protected_facts", []),
            "scenes": story_map.get("scenes", []),
            "audience": audience,
            "estimated_cost_usd": ESTIMATED_PLAN_COST_USD + ESTIMATED_POLISH_COST_USD,
            "max_cost_usd": metadata.get("max_cost_usd", 1.0),
        },
    )
    spoiler_warnings = [
        warning.model_dump()
        for warning in review.spoiler_warnings
        if warning.segment_index < len(original_segments)
    ]
    if spoiler_warnings:
        validation["checks"].append({
            "name": "Trailer critic spoiler review",
            "status": "warning",
            "severity": "warning",
            "detail": "; ".join(
                f"Segment {warning['segment_index'] + 1}: {warning['reason']}"
                for warning in spoiler_warnings
            ),
        })
        if validation["status"] == "PASS":
            validation["status"] = "PASS_WITH_WARNINGS"
    polished_plan["validation"] = validation
    polished_plan["polish_review"] = {
        "summary": review.summary,
        "spoiler_warnings": spoiler_warnings,
        "applied_edits": applied_edits,
    }
    logger.info(
        "Trailer polish for run %s applied %d edit(s); validation status: %s.",
        run_id,
        len(applied_edits),
        polished_plan["validation"]["status"],
    )
    return polished_plan
