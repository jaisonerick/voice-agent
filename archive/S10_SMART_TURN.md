# S10 — Smart Turn v3 research & validation plan

**Status.** ❌ **Rejected (2026-04-11).** Both Smart Turn v3 (S10) and
LiveKit Turn Detector v2 (S10b fallback) fail R-ST-2 / R-LK-2 on the
PT-BR S2 dataset. Next action is **S10c — tiered commit gate** (§6 of
`s10b_livekit_report.md`).
**Reports.**
- `/tmp/voice-agent/research/s10_smart_turn/s10_smart_turn_report.md` (S10: 54 %)
- `/tmp/voice-agent/research/s10_smart_turn/s10b_livekit_report.md` (S10b: 62 % default, 85 % tuned)
**Blocks.** Phase 1 (`voice_agent.py` rewrite and/or `bot.py` turn-detection
fix). Keep the current `SpeechTimeoutUserTurnStopStrategy(1.0)` until S10c ships.
**Parent doc.** `RESEARCH.md` §S10. Keep that section as an index pointer
to this file; detailed work lives here.

---

## 1. Why this spike

S9 Part A proved that any pure-timer commit/abort gate fails on case 3
(`"Eu quero, [pause] 1 momento, [pause] falar com vendas."`). The agent
cannot cut the user off on an 800 ms mid-sentence pause and still call
itself natural. The replacement must *read what the user said* (or
*listen to how they said it*), not just *count silence*.

After surveying the landscape — custom dual-LLM, LiveKit Turn Detector,
OpenAI Realtime / Gemini Live, Pipecat Smart Turn v3 — the primary
candidate is **Pipecat Smart Turn v3**. It is:

- Natively integrated with the Pipecat pipeline we already run in
  `bot.py` (one strategy in `UserTurnStrategies.stop=[...]`).
- BSD-2 licensed, fully open, model + weights + training code on
  GitHub and HuggingFace.
- Officially supports **Portuguese** (one of 23 languages listed in
  the repo README).
- 8 MB int8 ONNX, ~10–100 ms CPU inference, 8 M params.
- Audio-native — operates on raw 16 kHz PCM, so it captures prosody
  cues (rising intonation, hesitation markers, filler words) that a
  text-only classifier would miss.

**LiveKit's multilingual turn detector** remains the documented fallback
if Smart Turn v3 fails PT-BR validation (see §8 below). Realtime models
and endpointing-only modes are off the table — already evaluated and
rejected.

This spike validates Smart Turn v3 on our actual S2 mic dataset,
measures its latency on Modal (CPU and GPU), and produces a concrete
integration recipe for `bot.py`.

---

## 2. How Smart Turn v3 works

### 2.1 Model identity

- **Repo.** [pipecat-ai/smart-turn](https://github.com/pipecat-ai/smart-turn)
- **HuggingFace.** [pipecat-ai/smart-turn-v3](https://huggingface.co/pipecat-ai/smart-turn-v3)
- **Version in this spike.** v3.2 (latest as of 2026-04-11).
- **License.** BSD-2-Clause.

### 2.2 Architecture

- **Backbone.** [Whisper Tiny](https://huggingface.co/openai/whisper-tiny)
  audio encoder (frozen acoustic feature extractor). This is the same
  encoder Whisper uses, repurposed as a feature extractor for a downstream
  classifier.
- **Head.** Shallow linear classifier layer on top of the encoder output.
- **Parameters.** ~8 M total.
- **Output.** Single sigmoid probability in `[0, 1]`. Convention:
  `>0.5 ⇒ complete` (turn ended), `≤0.5 ⇒ incomplete` (user is still
  speaking or about to continue).
- **Checkpoints on HuggingFace:**
  - `smart-turn-v3.1.onnx` — 32 MB, fp32, intended for GPU.
  - `smart-turn-v3.1-quant.onnx` (or similar) — 8 MB, int8 quantized,
    intended for CPU. Slight accuracy degradation (~1%).

### 2.3 Input contract (from `inference.py` in the repo)

```python
import numpy as np
import onnxruntime as ort
from transformers import WhisperFeatureExtractor

feature_extractor = WhisperFeatureExtractor(chunk_length=8)
session = ort.InferenceSession("smart-turn-v3.1.onnx")

def predict_endpoint(audio_array: np.ndarray) -> dict:
    # Truncate to LAST 8 s, or pad at BEGINNING with zeros.
    audio_array = truncate_audio_to_last_n_seconds(audio_array, n_seconds=8)

    inputs = feature_extractor(
        audio_array,
        sampling_rate=16000,
        return_tensors="np",
        padding="max_length",
        max_length=8 * 16000,
        truncation=True,
        do_normalize=True,
    )
    input_features = np.expand_dims(
        inputs.input_features.squeeze(0).astype(np.float32), axis=0
    )
    outputs = session.run(None, {"input_features": input_features})
    probability = outputs[0][0].item()
    return {
        "prediction": 1 if probability > 0.5 else 0,
        "probability": probability,
    }
```

Key contract points:

- **Sample rate.** Hard-coded 16 kHz mono float32 in `[-1, 1]`. PSTN audio
  arrives at 8 kHz; we must **upsample to 16 kHz** before calling the
  model. Upsampling adds no new information, and the model was trained on
  16 kHz-and-up audio — whether it still performs on upsampled 8 kHz is
  one of the open questions this spike must answer.
- **Input length.** Up to 8 s. Longer audio is truncated to the **last**
  8 s (keeps the most recent speech). Shorter audio is zero-padded at
  the **beginning** (so the voice lands at the end of the window).
- **Statefulness.** The model is stateless per call. There's no running
  context window across turns, no KV cache, no conversation history.
  Each call sees only the current turn's audio.
- **Re-run on continuation.** If the user resumes speaking before the
  model has finished, the README specifies to **re-run on the entire
  turn recording including the new audio**, not just the new segment.
  "Smart Turn works best when given sufficient context, and is not
  designed to run on very short audio segments."

### 2.4 When to invoke (design pattern)

Canonical usage inside a voice pipeline:

1. Use a lightweight VAD (Silero, WebRTC VAD) to segment audio into
   speech / non-speech.
2. When VAD detects a pause, collect the entire speech segment that
   just ended and pass it to Smart Turn v3.
3. Read the sigmoid probability:
   - `>0.5` → commit the turn, start LLM/TTS response.
   - `≤0.5` → keep listening; don't commit.
4. If new speech arrives after an "incomplete" verdict, accumulate it
   into the same turn buffer and re-run Smart Turn on the new
   cumulative audio at the next pause.

This is exactly the gate we needed for S9 Part B's state machine, but
with "800 ms timer" replaced by "Smart Turn verdict."

### 2.5 How Pipecat wires it in

`LocalSmartTurnAnalyzerV3` from `pipecat.audio.turn.smart_turn.
local_smart_turn_v3` implements Pipecat's `BaseTurnAnalyzer` interface.
It's intended to be passed to `TurnAnalyzerUserTurnStopStrategy`, which
composes into `UserTurnStrategies.stop=[...]` with OR semantics
(first-to-trigger wins):

```python
from pipecat.audio.turn.smart_turn.local_smart_turn_v3 import LocalSmartTurnAnalyzerV3
from pipecat.turns.user_stop.turn_analyzer_user_turn_stop_strategy import (
    TurnAnalyzerUserTurnStopStrategy,
)

stop = [
    TurnAnalyzerUserTurnStopStrategy(turn_analyzer=LocalSmartTurnAnalyzerV3()),
    SpeechTimeoutUserTurnStopStrategy(user_speech_timeout=1.0),  # safety net
]
```

Order matters: Smart Turn runs first, and if it misfires (says
`incomplete` forever on a hung turn), the timeout catches it. This
gives us semantic correctness on the fast path and bounded latency on
the worst path. Critically, this is a **drop-in addition** to the
current `bot.py` — we're not rewriting the pipeline.

---

## 3. Why this is the right fit (vs. the alternatives)

| Candidate | Blocker |
|---|---|
| Custom dual-LLM (the earlier S10 draft) | Rebuilding what Pipecat already provides. Weeks of work. Worse latency than Smart Turn (LLM TTFT ≫ 100 ms). |
| LiveKit Turn Detector v2 (text-based) | No Pipecat integration, proprietary license, larger model (~400 MB), text-only so loses prosody — but theoretically more PSTN-robust. **Keep as fallback, not primary.** |
| OpenAI Realtime / Gemini Live | End-to-end single-vendor voice model. Throws out S1 (Cartesia), S2 (Deepgram), S3 (Llama/Groq). Not a turn-detection choice — a platform choice. Out of scope. |
| STT endpointing only | Already rejected by S2. Splits long turns and mid-sentence pauses. |
| VAD + pure timer (current `bot.py`) | Already rejected by S9 Part A. Fails case 3. |

Smart Turn v3 is the least code, most native option. The only reason
to prefer anything else is if it empirically fails on PT-BR / PSTN /
case 3, which is exactly what this spike measures.

---

## 4. What we need to validate

Five load-bearing questions.

### R-ST-1. Does Smart Turn v3 correctly classify case 3?

The single most important test. Our S2 live mic case 3 is
`"Eu quero, [pause] 1 momento, [pause] falar com vendas."` Split into
three SpeechFinal segments by Deepgram. The model must:

- Return **incomplete** (`probability ≤ 0.5`) when shown the audio up
  to the end of SF #1 (`"Eu quero,"`).
- Return **incomplete** when shown the audio up to the end of SF #2
  (`"Eu quero, 1 momento,"`).
- Return **complete** (`probability > 0.5`) when shown the audio up to
  the end of SF #3 (`"Eu quero, 1 momento, falar com vendas."`).

If the model fails any of these, Smart Turn v3 is not a suitable
commit gate for us, and we fall back to LiveKit or dual-LLM.

### R-ST-2. Does it hold up on all other S2 cases?

The full accuracy measurement across the 6 valid live sessions:

| Case | Expected verdict at each SF |
|---|---|
| 1 ("Olá, bom dia.") | SF #1 complete, SF #2 complete |
| 2 (49 s news read) | SF #1–#3 incomplete, SF #4 complete |
| 3 (above) | see R-ST-1 |
| 4 (3 back-to-back phrases) | interpretation depends on user intent — mark ambiguous, defer |
| 5 (whisper) | SF #1 complete, SF #2 complete |
| 7 (500 ms gap) | SF #1 incomplete, SF #2 incomplete, SF #3 complete |

**Target.** ≥ 95 % per-SF accuracy against the hand-labeled ground truth,
with **100 %** on case 3 (the adversarial case that motivated the spike).

### R-ST-3. Does PSTN audio degradation kill accuracy?

Smart Turn was trained on 16 kHz audio. Our production audio path is:

```
Twilio → 8 kHz G.711 mulaw → decode → 8 kHz linear16 → upsample → 16 kHz
```

We need to measure the model on **both**:

- **(a)** The raw 48 kHz mic WAVs S2 captured (training-distribution match).
- **(b)** The same WAVs put through the S2 PSTN simulator
  (`pstn_sim.py`): 48 kHz → 8 kHz mulaw → decode → upsample → 16 kHz.

If (a) passes and (b) fails, Smart Turn v3 is unusable for telephony
without retraining, and we fall back. If both pass, we're good. If both
fail on case 3, the audio-only approach is wrong for PT-BR and we try
LiveKit's text-based detector.

### R-ST-4. What's the inference latency on Modal, CPU vs. GPU?

The Smart Turn README claims 10–100 ms CPU, "slightly faster" on GPU.
We need to know:

- **CPU p50 / p95** on a Modal stock CPU container.
- **GPU p50 / p95** on Modal L4 and T4 (the cheapest GPU options for
  such a small model — A10/A100/H100 would be overkill).
- **Cold start cost** — loading the ONNX model + WhisperFeatureExtractor
  on container boot.
- **Per-call overhead** — Python → ONNX Runtime dispatch.

Target: **end-to-end per-call ≤ 150 ms** at p95, measured inside the
Modal function (no network overhead to laptop). If CPU hits that, skip
GPU. If only GPU hits that, note the cost delta and decide.

### R-ST-5. How does it compose with `SpeechTimeoutUserTurnStopStrategy`?

Pipecat composes stop strategies as an OR chain (first to trigger wins).
We need to confirm that putting Smart Turn *before* the timeout means:

- On a clean turn: Smart Turn fires at ~100 ms, timer never gets a vote.
- On a case 3 mid-sentence pause: Smart Turn returns `incomplete`, timer
  does **not** override it. Confirm this is how Pipecat's OR chain works
  in practice — we don't want Smart Turn holding while the timer
  independently decides the turn ended.
- On a hung turn (Smart Turn stuck saying `incomplete` forever): the
  timer backstop fires at ~1 s (configurable) and forces a commit.

This is a Pipecat-semantics question, not a model question. Worth
confirming with a targeted unit test against a mocked
`TurnAnalyzerUserTurnStopStrategy`.

---

## 5. Validation methodology — deploy to Modal, run tests there

All validation runs on a Modal deployment. The laptop only uploads the
S2 dataset, triggers the runs, and downloads the results. Inference
latency is measured **inside** the Modal container so network RTT from
the laptop doesn't pollute the numbers.

### 5.1 Modal app layout

Create a new Modal app at
`/tmp/voice-agent/research/s10_smart_turn/modal_app.py`.

```python
import modal

app = modal.App("voice-agent-s10-smart-turn")

image_cpu = (
    modal.Image.debian_slim(python_version="3.12")
    .apt_install("libsndfile1")
    .pip_install(
        "onnxruntime==1.19.0",
        "transformers==4.45.0",
        "librosa==0.10.2",
        "soundfile==0.12.1",
        "huggingface_hub==0.24.0",
        "numpy==1.26.4",
    )
)

image_gpu = (
    modal.Image.debian_slim(python_version="3.12")
    .apt_install("libsndfile1")
    .pip_install(
        "onnxruntime-gpu==1.19.0",
        "transformers==4.45.0",
        "librosa==0.10.2",
        "soundfile==0.12.1",
        "huggingface_hub==0.24.0",
        "numpy==1.26.4",
    )
)

volume = modal.Volume.from_name(
    "voice-agent-s10-smart-turn", create_if_missing=True
)

MODEL_REPO = "pipecat-ai/smart-turn-v3"
MODEL_FILE_CPU = "smart-turn-v3.1-quant.onnx"  # int8
MODEL_FILE_GPU = "smart-turn-v3.1.onnx"        # fp32


@app.cls(image=image_cpu, volumes={"/data": volume}, timeout=600)
class SmartTurnCPU:
    @modal.enter()
    def load(self):
        from huggingface_hub import hf_hub_download
        import onnxruntime as ort
        from transformers import WhisperFeatureExtractor

        model_path = hf_hub_download(MODEL_REPO, MODEL_FILE_CPU)
        so = ort.SessionOptions()
        so.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
        so.inter_op_num_threads = 1
        so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        self.session = ort.InferenceSession(
            model_path, sess_options=so,
            providers=["CPUExecutionProvider"],
        )
        self.fe = WhisperFeatureExtractor(chunk_length=8)

    @modal.method()
    def predict(self, audio_f32_16k: bytes) -> dict:
        import numpy as np, time
        audio = np.frombuffer(audio_f32_16k, dtype=np.float32)
        t0 = time.perf_counter()
        audio = _truncate_last_8s(audio)
        feats = self.fe(
            audio, sampling_rate=16000, return_tensors="np",
            padding="max_length", max_length=8 * 16000,
            truncation=True, do_normalize=True,
        )
        x = np.expand_dims(
            feats.input_features.squeeze(0).astype(np.float32), axis=0
        )
        out = self.session.run(None, {"input_features": x})
        prob = float(out[0][0])
        t1 = time.perf_counter()
        return {
            "probability": prob,
            "prediction": 1 if prob > 0.5 else 0,
            "latency_ms": (t1 - t0) * 1000,
        }


@app.cls(
    image=image_gpu, gpu="L4", volumes={"/data": volume}, timeout=600,
)
class SmartTurnGPU:
    @modal.enter()
    def load(self):
        from huggingface_hub import hf_hub_download
        import onnxruntime as ort
        from transformers import WhisperFeatureExtractor

        model_path = hf_hub_download(MODEL_REPO, MODEL_FILE_GPU)
        self.session = ort.InferenceSession(
            model_path,
            providers=["CUDAExecutionProvider", "CPUExecutionProvider"],
        )
        self.fe = WhisperFeatureExtractor(chunk_length=8)

    @modal.method()
    def predict(self, audio_f32_16k: bytes) -> dict:
        # same body as CPU variant, different session
        ...
```

Two classes so we can A/B CPU int8 and GPU fp32 without juggling one
session. Both pin to a Modal Volume that holds the S2 dataset + results.

### 5.2 Upload the S2 dataset

One-shot local helper that copies
`/tmp/voice-agent/research/s2_deepgram/raw_events/live-1775912*.wav`
and `live-1775912*.json` into the Modal volume at
`/data/s2_live/`. Run once before the benchmark:

```bash
modal volume put voice-agent-s10-smart-turn \
  /tmp/voice-agent/research/s2_deepgram/raw_events \
  s2_live
```

### 5.3 Replay harness (runs inside Modal)

`modal_app.py` also defines a `run_benchmark` function that, for each
S2 session JSON, walks the `events` array and at every `SpeechFinal`
event:

1. Extracts the audio slice `[turn_start_wall_ms, event.t_wall_ms]` from
   the corresponding WAV — i.e. all speech from the start of the current
   turn up to (and including) the SF.
2. Runs the slice through two paths:
   - **Path A**: raw 48 kHz → resample to 16 kHz → predict.
   - **Path B**: raw 48 kHz → S2 PSTN simulator (to 8 kHz mulaw and
     back) → upsample to 16 kHz → predict. Port `pstn_sim.py` from
     S2 verbatim into the Modal image.
3. Records: session id, case label, SF index, `t_wall_ms`, audio slice
   duration, path (A or B), runner (CPU or GPU), `probability`,
   `prediction`, `latency_ms`, and the hand-labelled ground truth
   verdict from §4 R-ST-2.
4. Writes one CSV row per `(session, SF, path, runner)` tuple to
   `/data/results/s10_bench_<ts>.csv` on the volume.

Turn-start detection for slicing: use the session's first `SpeechStarted`
event before the SF. For long sessions with multiple "turns" inside one
recording (case 2 has the news read as a single logical turn even though
Deepgram split it), use the session start as the slice start. Document
the slicing rule in the harness code — it'll affect which audio context
the model sees.

### 5.4 Local driver

`/tmp/voice-agent/research/s10_smart_turn/run_bench.py` is a tiny local
script that invokes the Modal benchmark:

```bash
modal run modal_app.py::run_benchmark --runner cpu
modal run modal_app.py::run_benchmark --runner gpu
```

Then downloads the result CSVs:

```bash
modal volume get voice-agent-s10-smart-turn results/
```

and prints a summary table: per-case verdict vs ground truth, overall
accuracy, latency percentiles per runner.

### 5.5 Manual labels

Ground-truth verdicts live in a hand-written
`labels.json` under `/tmp/voice-agent/research/s10_smart_turn/`.
Format:

```json
{
  "live-1775912753-f4e80f": {
    "case": "case3",
    "label": "800ms mid-sentence pauses",
    "sf_labels": [
      {"sf_idx": 0, "t_wall_ms": 3952, "verdict": "incomplete", "note": "Eu quero,"},
      {"sf_idx": 1, "t_wall_ms": 6272, "verdict": "incomplete", "note": "1 momento,"},
      {"sf_idx": 2, "t_wall_ms": 8237, "verdict": "complete",   "note": "falar com vendas."}
    ]
  },
  ...
}
```

One entry per valid live session. Ambiguous cases (case 4 phrase
interpretation) get `"verdict": "ambiguous"` and are excluded from the
accuracy aggregate — only the unambiguous verdicts count toward
R-ST-2's 95 % bar.

---

## 6. Success criteria

| Criterion | Target | Required? |
|---|---|:-:|
| R-ST-1 case 3 correctness (raw 48 kHz audio) | SF #1 & #2 incomplete, SF #3 complete | **Yes** |
| R-ST-1 case 3 correctness (PSTN-simulated) | same as above | **Yes** |
| R-ST-2 overall accuracy across 6 sessions (PSTN path) | ≥ 95 % per-SF | **Yes** |
| R-ST-3 accuracy delta between raw 48 kHz and PSTN | ≤ 5 percentage points | Preferred |
| R-ST-4 CPU p95 inference latency | ≤ 150 ms | **Yes** |
| R-ST-4 GPU p95 inference latency | ≤ 80 ms | Preferred |
| R-ST-4 cold start | ≤ 10 s | **Yes** |
| R-ST-5 Pipecat composition correctness | Smart Turn wins on clean turns; timer backstops hung turns | **Yes** (covered by the unit test in §4) |

**Any "Yes" criterion that fails means Smart Turn v3 is not a
drop-in solution** and we move to §8's fallback plan.

---

## 7. Artifacts

All under `/tmp/voice-agent/research/s10_smart_turn/`:

- `modal_app.py` — Modal app with CPU + GPU classes + benchmark runner.
- `labels.json` — hand-labeled ground truth.
- `run_bench.py` — local driver script.
- `pstn_sim.py` — copied from S2, kept in the Modal image.
- `results/s10_bench_cpu_<ts>.csv` — CPU run output.
- `results/s10_bench_gpu_<ts>.csv` — GPU run output.
- `s10_smart_turn_report.md` — final write-up: per-case accuracy,
  latency tables, integration recipe for `bot.py`, recommendation.
- `s10_integration_patch.md` — the exact `bot.py` diff that adds
  `TurnAnalyzerUserTurnStopStrategy(LocalSmartTurnAnalyzerV3())` to the
  stop strategies list, assuming the validation passes.

---

## 8. Fallback plan if Smart Turn v3 fails

### 8.1 If PSTN accuracy tanks but raw-audio accuracy is fine

Smart Turn was trained on 16 kHz audio and the phone-band downsampling
may kill prosody cues the model relies on. Options in order of effort:

1. **Feed 48 kHz audio, skip PSTN simulation.** Our production pipeline
   tees the 48 kHz raw mic before PSTN downsampling only if we change
   the transport — currently Twilio delivers 8 kHz mulaw directly, so
   there's no raw 48 kHz on the wire. **Not feasible for telephony.**
   Revisit if we ever add a browser/app client.
2. **Retrain / fine-tune Smart Turn on 8 kHz PT-BR data.** Pipecat's
   training code is open source. We'd need a PT-BR phone-audio dataset
   with labeled turn endpoints. Weeks of work. Defer.
3. **Switch to LiveKit Turn Detector v2.** Text-based, immune to audio
   quality. See §8.3.

### 8.2 If case 3 fails but other cases pass

The audio-based approach may simply not capture the semantic
"I'm listing things" pattern on PT-BR. Retraining is one option;
fallback to the text-based detector is the other.

### 8.3 LiveKit Turn Detector v2 integration (fallback spike S10b)

If any Yes criterion fails, open a small follow-up spike:

- Download `livekit/turn-detector` from HuggingFace (ONNX + tokenizer +
  `languages.json`).
- Implement a custom Pipecat `BaseTurnAnalyzer` that consumes the
  running Deepgram transcript (not audio), formats it with the Qwen
  chat template, runs ONNX Runtime, and returns the sigmoid probability.
- Apply the same accuracy + latency measurement methodology from §5.
- Compare side-by-side with Smart Turn v3.

The S10 report should include a comparison table even if Smart Turn v3
wins outright — we want the LiveKit fallback documented for future
reference.

---

## 9. Open questions to carry into the spike

1. **Does the PSTN-simulated audio preserve enough signal at 8 kHz to
   feed a Whisper Tiny encoder?** Whisper Tiny's feature extractor
   computes mel spectrograms with 80 mel bins up to ~8 kHz. Our source
   audio is capped at 4 kHz after mulaw round-trip (phone band). The
   upper mel bins will be mostly silent. Empirically unknown whether
   that confuses the encoder or the classifier head.
2. **Does Smart Turn v3 need the full turn audio, or does it work with
   just the tail?** The README says it "works best when given
   sufficient context." For long turns like case 2 (49 s), we'd feed
   the last 8 s per call — does that lose enough context to flip
   verdicts?
3. **How do we pre-warm Smart Turn on Modal?** Cold start on a small
   ONNX model + WhisperFeatureExtractor download should be fast
   (<10 s), but Modal container cold starts add their own 1–3 s. For
   production, pre-warm on call `start` (same path as S4's cold WS
   decision for Deepgram/Cartesia).
4. **Per-turn cost envelope.** Smart Turn fires on every VAD pause
   inside a turn, which could be many times per long utterance. At
   ~50 ms CPU each that's negligible latency but we should confirm
   Modal compute cost per 1000 calls.
5. **Does the model return stable verdicts on overlapping audio?**
   If we re-run on `audio[0:3s]` then `audio[0:3.8s]`, are the
   probabilities monotonic, or does it flip randomly? Non-monotonic
   behavior would complicate the commit/abort state machine.

---

## 10. Execution plan

| Step | Owner | Deliverable |
|---|---|---|
| 1 | Me | Write `labels.json` from the S2 timelines — 1 file |
| 2 | Me | Upload S2 dataset to Modal volume — 1 `modal volume put` |
| 3 | Me | Write `modal_app.py` with CPU + GPU classes and benchmark runner |
| 4 | Me | Run `modal run modal_app.py::run_benchmark --runner cpu` |
| 5 | Me | Run `modal run modal_app.py::run_benchmark --runner gpu` |
| 6 | Me | Download results, generate summary tables |
| 7 | Me | Write `s10_smart_turn_report.md` with verdict: ship Smart Turn v3, or fall back to LiveKit (§8.3) |
| 8 | Me | Write `s10_integration_patch.md` — the concrete `bot.py` edit if step 7 says ship |
| 9 | Jaison | Review report, approve integration |
| 10 | Me | Apply the `bot.py` patch, run a live call test, confirm case 3 behavior on real telephony |

Steps 1–8 are Modal + local; step 9 is human review; step 10 needs a
Twilio number and a real phone call.

**Total expected time: single session. No multi-week research.**
The spike is deliberately scoped to "validate the default choice and
ship it, or reject it and go to the fallback." No benchmark sweep of
five candidates, no custom training, no dual-LLM engineering.
