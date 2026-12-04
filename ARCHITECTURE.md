# Autonomous Trailer Director

## Pipeline

1. `cli.py` runs the deterministic replay pipeline; `pipeline.py` builds the story map, constraint map, and audience-specific plans.
2. The live FastAPI path uses Gemini for audio transcription, visual evidence, evidence refinement, and Story Map generation.
3. The live path builds the selected audience's initial plan, then makes one additional model call for a trailer polish pass. Suggestions are bounded to verified shot boundaries and supported transition/text-card fields.
4. The validator runs again after polish. Critic spoiler concerns are retained as warnings; the validator remains the independent check.
5. The completed plan is saved for editorial review. FFmpeg rendering happens only after the user requests a render.

## Trust boundaries

- Model output is a proposal, never a validation decision.
- Scene IDs and timecodes are checked against the story map.
- High-spoiler scenes are excluded from the three replay plans.
- Rights, cultural approval, and final editorial approval remain human decisions until authoritative source contracts are supplied.

## Runtime modes

- Replay mode: deterministic, offline, no API key required.
- Live mode: uploads video to Gemini and requests a structured story map.
- The CLI produces the evaluator-facing artifacts under `submission/`.
