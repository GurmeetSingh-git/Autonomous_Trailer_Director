from src.orchestration import trailer_critic
from src.verification.grounding_check import check as grounding_check
from src.verification.spoiler_check import check as spoiler_check


def test_polish_splits_at_verified_boundaries_and_revalidates(monkeypatch) -> None:
    plan = {
        "audience_promise": "Build anticipation",
        "duration_seconds": 20.0,
        "segments": [{
            "id": "a",
            "scene_id": "scene_01",
            "label": "The discovery",
            "start": 0.0,
            "end": 20.0,
            "source_in": 0.0,
            "source_out": 20.0,
            "source_shots": ["s1", "s2", "s3", "s4", "s5"],
            "reason": "The discovery changes the stakes.",
            "transition_after": "hard_cut",
            "text_card": None,
        }],
    }
    shots = [
        {"shot_id": f"s{index}", "start": (index - 1) * 4.0, "end": index * 4.0}
        for index in range(1, 6)
    ]

    class FakeLLM:
        def generate_structured(self, **kwargs):
            return trailer_critic.TrailerPolishReview(
                summary="Break the long passage into verified beats.",
                edits=[trailer_critic.TrailerPolishEdit(
                    segment_index=0,
                    split_after_shot_ids=["s2", "s4", "unknown"],
                    transition_after="fade_to_black",
                    transition_reason="Let the discovery land.",
                    text_card=trailer_critic.PolishTextCard(
                        content="A NEW WORLD",
                        reason="The line is grounded in the story-map promise.",
                    ),
                )],
                spoiler_warnings=[trailer_critic.TrailerSpoilerWarning(
                    segment_index=0,
                    reason="Double-check the revealed location.",
                )],
            )

    class FakeValidator:
        def __init__(self):
            self.candidate = None
            self.context = None

        def validate(self, candidate, context):
            self.candidate = candidate
            self.context = context
            return {"status": "PASS", "failures": [], "checks": []}

    validator = FakeValidator()
    monkeypatch.setattr(trailer_critic, "Validator", lambda: validator)

    result = trailer_critic.polish_trailer_plan(
        plan,
        {"scenes": [{"id": "scene_01", "description": "A discovery"}]},
        shots,
        {"metadata": {"scene_ids": ["scene_01"]}},
        "family",
        "gemini-test",
        "run-1",
        FakeLLM(),
    )

    segments = result["segments"]
    assert [(segment["start"], segment["end"]) for segment in segments] == [
        (0.0, 8.0),
        (8.0, 16.0),
        (16.0, 20.0),
    ]
    assert [segment["source_shots"] for segment in segments] == [
        ["s1", "s2"],
        ["s3", "s4"],
        ["s5"],
    ]
    assert segments[0]["text_card"]["content"] == "A NEW WORLD"
    assert segments[1]["text_card"] is None
    assert segments[-1]["transition_after"] == "fade_to_black"
    assert sum(bool(segment["text_card"]) for segment in segments) == 1
    assert result["duration_seconds"] == 22.0
    assert result["validation"]["status"] == "PASS_WITH_WARNINGS"
    assert result["validation"]["checks"][-1]["name"] == "Trailer critic spoiler review"
    assert validator.context["estimated_cost_usd"] == 0.04
    assert validator.candidate == segments
    assert result["polish_review"]["spoiler_warnings"][0]["segment_index"] == 0


def test_text_cards_are_checked_for_grounding_and_spoilers() -> None:
    segment = {
        "scene_id": "scene_01",
        "start": 10.0,
        "end": 15.0,
        "reason": "A discovery changes everything.",
        "label": "The discovery",
        "text_card": {
            "content": (
                "The ending choice is revealed by unbelievable extraterrestrial "
                "apocalypse captured by invisible monsters."
            ),
        },
    }
    context = {
        "scenes": [{
            "id": "scene_01",
            "start": 0.0,
            "end": 20.0,
            "trailer_start": 8.0,
            "trailer_end": 17.0,
            "description": "A discovery changes everything.",
        }],
        "protected_facts": [{
            "id": "ending_choice",
            "keywords": ["ending choice"],
        }],
    }

    assert grounding_check([segment], context)["status"] == "warning"
    assert spoiler_check([segment], context)["status"] == "fail"
