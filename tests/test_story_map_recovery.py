import json
from pathlib import Path

import api
import pytest


def test_retry_story_map_uses_checkpoint_and_cleans_up(monkeypatch, tmp_path: Path) -> None:
    pending_dir = tmp_path / "pending"
    video_path = tmp_path / "episode.mp4"
    video_path.write_bytes(b"video")
    pending_dir.mkdir()
    checkpoint = {
        "audience": "family",
        "filename": "episode.mp4",
        "video_path": str(video_path),
        "selected_model": "gemini-3.5-flash-lite",
        "supporting_files": {
            "transcript.txt": {
                "content": "The family reunites.",
                "extracted_audio": str(tmp_path / "episode.wav"),
            },
            "pyscenedetect_cuts": {
                "content": "s01,s02",
            },
        },
        "detected_scenes": [],
        "shot_records": [
            {
                "shot_id": "shot-1",
                "start": 0.0,
                "end": 4.5,
                "audio": {
                    "dialogue": "",
                    "events": [],
                    "speaker": "Ada",
                },
                "coverage": "frame_confirmed",
                "visual": {
                    "characters": [],
                    "objects": ["car"],
                    "actions": [],
                    "setting": "",
                },
            },
            {
                "shot_id": "shot-2",
                "start": 4.5,
                "end": 8.0,
                "audio": {"events": []},
                "coverage": "frame_confirmed",
                "visual": {
                    "characters": [],
                    "objects": [],
                    "actions": [],
                    "setting": "",
                },
            }
        ],
    }
    pending_path = pending_dir / "run-1.json"
    pending_path.write_text(json.dumps(checkpoint), encoding="utf-8")
    captured = {}

    class FakeLLM:
        def generate_structured(self, **kwargs):
            captured.update(kwargs)
            return api.GeneratedStoryMap(
                title="Episode",
                logline="A family finds its way back to one another.",
                scenes=[
                    api.StoryScene(
                        id=f"scene-{index}",
                        title=f"Beat {index}",
                        timecode=f"00:00:{index * 10:02d}",
                        description=f"A distinct story beat {index}.",
                        source_shots=["shot-1"],
                    )
                    for index in range(4)
                ],
            )

    def fake_finalize(*args):
        captured["finalize_args"] = args
        args[8].unlink(missing_ok=True)

    monkeypatch.setattr(api, "PENDING_DIR", pending_dir)
    monkeypatch.setattr(api, "LLMClient", lambda mode: FakeLLM())
    monkeypatch.setattr(api, "_complete_run_from_story_map", fake_finalize)

    result = api.retry_story_map("run-1", model="")

    assert result == {"runId": "run-1"}
    assert captured["media"] is None
    assert captured["context"]["supporting_evidence"] == {
        "transcript.txt": "The family reunites.",
        "pyscenedetect_cuts": "s01,s02",
    }
    assert captured["context"]["shot_evidence"] == [
        {
            "shot_id": "shot-1",
            "start": 0.0,
            "end": 4.5,
            "audio": {"speaker": "Ada"},
            "visual": {"objects": ["car"]},
        },
        {
            "shot_id": "shot-2",
            "start": 4.5,
            "end": 8.0,
            "audio": {},
        },
    ]
    assert captured["finalize_args"][0] == "run-1"
    assert "pyscenedetect_cuts" not in captured["finalize_args"][5]
    assert not pending_path.is_file()


def test_story_map_generation_retries_invalid_scene_list_with_compact_evidence() -> None:
    calls = []

    class FakeLLM:
        def generate_structured(self, **kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                return {
                    "title": "Episode",
                    "logline": "An incomplete result.",
                    "scenes": [],
                }
            return {
                "title": "Episode",
                "logline": "A story from verified moments.",
                "scenes": [
                    {
                        "id": f"scene-{index}",
                        "title": f"Beat {index}",
                        "timecode": f"00:00:{index * 10:02d}",
                        "description": f"Beat {index} from the episode.",
                        "source_shots": ["shot-1"],
                    }
                    for index in range(4)
                ],
            }

    context = {
        "audience": "family",
        "filename": "episode.mp4",
        "supporting_evidence": {"transcript": "x" * 3000},
        "shot_evidence": [{
            "shot_id": "shot-1",
            "start": 0.0,
            "end": 10.0,
            "audio": {"dialogue": "dialogue " * 200},
            "visual": {"actions": ["action " * 100]},
        }],
    }

    generated = api._generate_story_map(
        FakeLLM(),
        context,
        "gemini-test",
        "run-1",
        "run-1",
    )

    assert len(generated.scenes) == 4
    assert len(calls) == 2
    assert calls[1]["cache_key"] == "run-1-retry"
    assert "exactly four" in calls[1]["system_prompt"]
    assert calls[1]["context"]["shot_evidence"][0]["shot_id"] == "shot-1"
    assert len(json.dumps(calls[1]["context"])) < len(json.dumps(context))


def test_story_map_generation_reports_two_invalid_responses() -> None:
    class FakeLLM:
        def generate_structured(self, **kwargs):
            return {"title": "Episode", "logline": "Incomplete.", "scenes": []}

    with pytest.raises(RuntimeError, match="after one retry"):
        api._generate_story_map(
            FakeLLM(),
            {"audience": "family", "shot_evidence": []},
            "gemini-test",
            "run-1",
            "run-1",
        )