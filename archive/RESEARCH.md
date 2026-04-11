# Voice Agent — Research Plan (Pre-Phase-1 Spikes)

Goal: resolve every open question and validate every load-bearing assumption
in `PLAN.md` **before** writing `voice_agent.py`. Each item below is a
self-contained spike. None touch the production codebase — all artifacts live
under `/tmp/voice-agent/research/<spike>/`.

Execution happens in a later session. This file only documents the plan.

---

## Research questions

| ID  | Question                                                                                              | Source         | Blocks           | Status |
|-----|-------------------------------------------------------------------------------------------------------|----------------|------------------|--------|
| R1  | Does Cartesia's streaming WS accept incremental token input, or does it require sentence chunking?   | PLAN §11.3     | Phase 1          | ✅ S1 — push tokens at clause boundaries; 250ms warm TTFB |
| R2  | Does Deepgram Nova-3 PT-BR reliably emit `speech_final=True` and `UtteranceEnd` on phone audio?       | PLAN §11.4     | Phase 1          | ✅ S2 — emits both, but SF is NOT a turn-end signal |
| R3  | What is the real TTFT of candidate LLMs through OpenRouter (Cerebras/Groq/SambaNova)?                 | PLAN §3, §8.15 | Model choice     | ✅ S3 — Llama 3.3 70B/Groq p50=377ms |
| R4  | How much do cold WS connects to Deepgram/Cartesia/OpenRouter cost on first call?                      | PLAN §11.5     | Warm-up strategy | pending S4 |
| R5  | Can we hit the ~515ms latency budget end-to-end without Twilio in the loop?                           | PLAN §4        | Sanity check     | ❌ **NO** — 1225ms floor (S2); revised target with S9+S10 is ~900-1000ms depending on S10 classifier TTFT |
| R6  | Which PT-BR Cartesia voice sounds best **after** PSTN processing (EQ + SOXR + mulaw)?                 | PLAN §6        | Phase 3          | pending S6 |
| R7  | What EQ + compression parameters maximize intelligibility through G.711 mulaw?                        | PLAN §6, §11.2 | Phase 3          | pending S7 |
| R8  | Does SOXR (24kHz→8kHz) actually beat Cartesia native 8kHz mulaw for PT-BR voices?                     | PLAN §8.4      | Phase 1/3        | pending S8 |
| R9  | How often does Deepgram's server VAD miss or mis-fire on real Brazilian phone audio (DTX, quiet)?     | PLAN §8.1–8.3  | Phase 1/2        | ✅ S2 — VAD correctly flags sub-conversational noise; silence test inconclusive |
| R10 | Can speculative LLM start on confident interim transcripts shave ~200ms without too many misfires?   | PLAN §11.1     | **PHASE 1 (now load-bearing — S2 finding)** | ✅ S9a — commit/abort works on 5/6 cases, fails on mid-sentence pauses — see R11 |
| R11 | Can a semantic turn-completion classifier distinguish "user paused mid-thought" from "user handed over the turn" on PT-BR, fast enough to sit on the commit path? | S9a finding | **PHASE 1 BLOCKER** | ❌ S10 — Pipecat Smart Turn v3 fails (54 % accuracy on S2 dataset, perfect on case 3 but over-fires `complete` on news/clause boundaries). Move to S10b LiveKit Turn Detector v2 fallback. See `/tmp/voice-agent/research/s10_smart_turn/s10_smart_turn_report.md`. |

---

## Spike designs

### S1 — Cartesia streaming contract (answers R1) ✅ DONE 2026-04-10

**Status.** Executed. Full report at
`/tmp/voice-agent/research/s1_cartesia/s1_report.md`. Reusable helper at
`cartesia_stream_tokens.py` in the same directory.

**Findings.**
- **R1 answered.** Cartesia accepts incremental text via `ctx.push(token)`
  on a pre-configured context. Warm TTFB (p50, local→Cartesia):
  - **Sentence chunks (Test B): 251ms** — tightest variance, fastest.
  - Single-shot (Test A): 310ms.
  - Word-by-word (Test C): 353ms — Cartesia buffers briefly for prosody.
  - **Aggregate LLM tokens into clause/word-group boundaries before push.**
    Do not fan out per-token deltas.
- **Cold WS connect: 520-870ms** (laptop → Cartesia). Far above the 515ms
  end-to-end budget. One WS per *call*, opened during Twilio setup; reuse
  for every turn. S4 must re-measure from Modal us-east.
- **Barge-in primitive: `ctx.cancel()`** — <1ms local, no trailing audio,
  and a fresh `conn.context(...)` on the same WS starts clean at the same
  ~250ms TTFB as any other warm turn. Use on Deepgram `SpeechStarted`.
- **Production pattern for voice_agent.py:**
  1. At call start: `conn = await client.tts.websocket_connect().__aenter__()`.
  2. Per turn: `ctx = conn.context(model_id, voice, output_format, language)`;
     `await ctx.push(text)` as LLM tokens accumulate into clauses;
     `await ctx.no_more_inputs()` when LLM finishes.
  3. On barge-in: `await ctx.cancel()`; open a new context on the same `conn`.
- **Gotchas.**
  - Dep MUST be `cartesia[websockets]>=3.0.2`, not bare `cartesia`
    (bare version raises `CartesiaError: You need to install cartesia[websockets]`).
  - Context config belongs on `connection.context(...)`, NOT on the first
    `send()`. Calling `push()` on a context without `model_id`/`voice`
    raises `ValueError: Context was initialized without required parameters`.
  - The v3 SDK migration guide showing `ctx.send(continue_=True)` is
    misleading for streamed continuation — always use `push()`.
  - Response union is `chunk | done | error | flush_done | timestamps |
    phoneme_timestamps`. Handle at least the first three.

**Follow-ups propagated into S5, S6, S7, and the shared scaffolding section
below.**

---

### S2 — Deepgram PT-BR turn detection (answers R2, R9) ✅ DONE 2026-04-11

**Status.** Executed. Full report at
`/tmp/voice-agent/research/s2_deepgram/s2_report.md`. Artifacts: FastAPI
webapp + PSTN simulation, 10 live mic recordings (WAVs + event JSONs),
two config sweeps (TTS fixtures + live-WAV replay with timing anchored
to audio bytes sent).

**Findings.**

- **R2 answered.** Nova-3 PT-BR emits `speech_final` and `UtteranceEnd`
  reliably, BUT **`speech_final` is NOT a turn-end signal** — it's a
  "grammatical chunk ended" signal. On case 2 (49s continuous news read),
  SpeechFinal fired **4 times** mid-utterance at every config from
  `ep=100` to `ep=250`. Any agent that treats "first SF = user done"
  will interrupt the user mid-thought on every long turn. PLAN §5.3
  needs rewriting.
- **R9 answered.** VAD (`SpeechStarted`) is a sensitive energy detector,
  not a "user speech" classifier. The case 6 "silence" recording had
  real noise peaking at −5 dBFS (conversational level) and Deepgram
  correctly fired 3 SpeechStarted events on it. VAD works as intended;
  the silence test criterion needs a controlled environment to validate.
- **Config winner: `endpointing=150, utterance_end_ms=1000`** (down from
  `ep=200`). Saves ~85ms mean Δstop SF (537ms → 453ms) with zero content
  loss across all 7 live cases. `ep=175` and `ep=200` both **drop
  transcript segments** on rapid back-to-back phrases (case 4 lost
  "Segunda frase"). `ep=100` loses whisper SFs entirely (case 5).
  Locked in `/tmp/voice-agent/research/s2_deepgram/deepgram_stream.py`.
- **250ms SF spec is infeasible.** Server floor is ~150ms, endpointing
  adds ~1:1ms, plus ~150-250ms user-reaction-time overhead on live mic.
  Clean short utterances land at 500-650ms Δstop SF, not 250ms.
- **UtteranceEnd fires reliably** but with real latency `utterance_end_ms
  + 500-700ms` (so ~1500-1700ms total), not the `+50ms` the original
  spec assumed. UE is a ~1.5s watchdog, not a ~50ms backup.
- **`SpeechStarted` fires multiple times per long utterance** (10 times
  on case 2). Useful for barge-in "user still has energy" confirmation,
  but NOT a reliable "user started talking" signal.
- **SDK gotchas (documented in s2_report.md + README.md):**
  - `deepgram-sdk>=6.1.1` requires boolean query options as string
    literals (`"true"`/`"false"`). Python `True` serializes to
    `"True"` and the server returns HTTP 400.
  - `start_listening()` and `recv()` both read the same websocket and
    silently deadlock if used together. Pick one. S2 uses `recv()`.

**Production implications.**

1. **PLAN §5.3 turn-detection policy is wrong.** "Act on first SpeechFinal"
   interrupts the user on every long turn. "Wait for UtteranceEnd" adds
   1500ms+ dead air. Neither works. The right answer is **speculative
   LLM start with commit/abort (S9)** — see below.
2. **PLAN §4 latency budget needs revision.** 515ms end-to-end is
   empirically infeasible. See §Revised latency budget in `s2_report.md`
   — floor is ~1225ms without speculative start, ~775ms with it.
3. **S9 (speculative start) is now Phase-1 load-bearing**, not a
   post-Phase-3 optimization. Update R10 block below.

**Follow-ups propagated into S5, S9, and the PLAN revision notes at the
bottom of this file.**

---

### S3 — LLM TTFT benchmark (answers R3) ✅ DONE 2026-04-11

**Status.** Executed. Full report at
`/tmp/voice-agent/research/s3_llm_ttft/s3_report.md`. Raw data at
`s3_results.csv` (457 calls, 274 successful, 17 errors, 166
provider-rejected-as-404).

**Findings.**

- **Winner: `meta-llama/llama-3.3-70b-instruct` pinned to Groq.**
  - p50 TTFT **377ms** · p95 674ms · min 252ms
  - 274 tok/s streaming speed (nearly free on short replies)
  - 50/50 successful runs, zero errors
  - PT-BR output quality is natural and voice-appropriate
  - Config: `extra_body={"provider": {"order": ["groq"], "allow_fallbacks": False}}`
- **Fallback: `qwen/qwen-2.5-72b-instruct` auto-routed** (OpenRouter sends
  it to DeepInfra in practice). p50 704ms, p95 1973ms. Usable when Groq
  is rate-limited or Llama 3.3 is down.
- **Groq/Cerebras/SambaNova all reject everything except Llama + gpt-oss.**
  If you want Groq speed, your menu is those two models. Haiku and Qwen
  only work via `auto`.
- **Disqualified: `anthropic/claude-haiku-4.5`.** p50 **1629ms** — Amazon
  Bedrock and Google are the only providers OpenRouter routes it through,
  and both sit in the 1.5s+ range. Not viable for voice.
- **Disqualified: `openai/gpt-oss-120b` — it's a reasoning model.**
  Stream emits `reasoning` tokens before any `content` deltas. At
  `max_tokens=60`, 173/200 runs never produced a single non-empty
  `content` delta — reasoning swallowed the whole budget. Even when
  content does arrive, first-*spoken*-token latency = reasoning time +
  network. **Reject the entire reasoning-model class for voice.** The
  voice-agent TTFT budget measures time until the user hears something,
  which means first `content` token, not first reasoning token.
- **SambaNova's p95 is catastrophic** — 11816ms on Llama, 74581ms on
  gpt-oss. Median tolerable, but tail risk unacceptable for real-time
  voice. Do not route to SambaNova except as absolute last resort.
- **OpenRouter `auto` routing is a gamble.** Llama `auto` p50 was 768ms
  — 2× slower than pinned Groq because auto rotates across 10+ providers
  (Akashml, Cloudflare, Friendli, Google, Groq, Inceptron, Nebius, Novita,
  Parasail, SambaNova). Always pin the primary model; only let auto route
  the fallback.

**Production config.**

```python
PRIMARY = {
    "model": "meta-llama/llama-3.3-70b-instruct",
    "provider": {"order": ["groq"], "allow_fallbacks": False},
}
FALLBACK = {
    "model": "qwen/qwen-2.5-72b-instruct",
    # no provider pinning — let auto route
}
```

**Follow-ups propagated into S4 (Groq cold-connect from Modal us-east),
S5 (use 400ms as LLM TTFT budget baseline), and the PLAN revision notes
at the bottom of this file.**

---

### S4 — Cold-connect cost measurement (answers R4)

**Goal.** Decide whether to pre-warm upstream connections or open them
on Twilio `start`.

**Method.** Python script, `/tmp/voice-agent/research/s4_cold_connect/`.
- Measure, 10 runs each with 60s gap between runs to force cold state:
  - Deepgram WS `connect` → first `Metadata` event.
  - Cartesia WS `connect` → ready-to-receive.
  - OpenRouter HTTPS → first token (re-use S3 harness).
- Also measure **parallel** (`asyncio.gather`) vs **sequential** setup for
  all three.
- Run the same measurement from a Modal container (`modal run`) to catch
  Modal-specific network path effects — Brazilian PSTN calls land in
  `us-east`, so the test container should too.

**Success criteria.** A concrete number: "opening all three in parallel on
call start costs Nms worst-case". If N < 300ms we accept it for Phase 1. If
N ≥ 300ms we design a pre-warm pool in Phase 1 instead of Phase 5.

**Artifacts.**
- `s4_report.md` — local vs Modal numbers, sequential vs parallel.

---

### S5 — End-to-end latency floor, no Twilio (answers R5)

**Goal.** Prove the full STT→LLM→TTS pipeline can hit ≤515ms on a single
machine, before we ever touch Twilio. If this fails, the plan's budget is
wrong and we need to re-architect.

**Method.** Self-contained async script,
`/tmp/voice-agent/research/s5_e2e_floor/`.
- Input: a pre-recorded WAV of "olá, como você está?" (PT-BR, phone-band).
- Feeds it into Deepgram at real-time pace (8kHz, 20ms chunks), then appends
  500ms of silence to trigger endpointing.
- On `speech_final`, fires OpenRouter stream (winner of S3).
- Pipes tokens into Cartesia (winner of S1), captures first audio frame
  timestamp.
- Reports: `(wav_end_ts → deepgram_final_ts → llm_ttft_ts → tts_first_frame_ts)`
  with deltas between stages.

**Depends on S1 ✅, S2 ✅, S3 ✅** (all their winners are locked).
Reuse the `cartesia_stream_tokens` helper from
`/tmp/voice-agent/research/s1_cartesia/`, the `DeepgramSession` wrapper
from `/tmp/voice-agent/research/s2_deepgram/deepgram_stream.py` (now
with `endpointing=150`), and the `openai→openrouter` benchmark pattern
from `/tmp/voice-agent/research/s3_llm_ttft/bench.py`.

**Empirical budget baselines (from completed spikes).**

| stage | p50 | source |
|---|:-:|---|
| Cartesia TTS TTFB (warm) | 250ms | S1 Test B |
| Deepgram Δstop SpeechFinal (ep=150) | 450ms | S2 live sweep |
| LLM TTFT (Llama 3.3 70B / Groq) | 400ms | S3 (377ms benchmark + modal network slack) |
| **S5 floor without speculative start** | **~1100ms** | |

Assume all WSs are already open (production model — pre-warmed on call
`start`). Do NOT count cold connect into the e2e floor.

**Success criteria (revised).**

- **Without speculative start**: total ≤ 1100ms measured. If worse,
  drill into which stage missed its empirical baseline.
- **With speculative start (S9 integrated)**: target ≤ 700ms end-to-end.
  Start the LLM on `is_final` (not `speech_final`), cancel/abort on
  mid-utterance re-speech. Validates the speculative-start hypothesis
  before Phase 1 code is written.

**Artifacts.**
- `s5_report.md` — stage-by-stage latency, 10-run distribution.
- `s5_trace.json` — timing events for each run.

---

### S6 — Voice comparison A/B (answers R6)

**Goal.** Pick a default voice empirically, through realistic PSTN processing.

**Method.** Local webapp, `/tmp/voice-agent/research/s6_voices/`.
- Offline generator script: for each of 4–6 candidate PT-BR voices
  (Bruno, Gustavo, Tiago, Isabel, Beatriz, Larissa), synthesize 5 sample
  phrases at Cartesia 24kHz PCM.
- **Model A/B (from S1 follow-up):** generate every voice × phrase on both
  `sonic-2` and `sonic-3`. S1 only tested `sonic-2` on Bruno, so `sonic-3`
  PT-BR quality is still unknown. Include a "Bruno sonic-2 vs Bruno sonic-3"
  pair in the blind test as a sanity check before running the full sweep.
- Run each through the *planned* output chain: EQ (300-3400Hz bandpass),
  compression (3:1, threshold -20dBFS), gain, SOXR to 8kHz, mulaw encode,
  mulaw decode, write WAV.
- Also generate a "raw 24kHz, no processing" version as control.
- Flask webapp that presents **blind** A/B pairs (raw voice ID hidden behind
  a token) with a 1-5 clarity slider. Logs votes to SQLite.
- Jaison clicks through 20-30 pairs over phone speaker or headphones with
  EQ that approximates phone output.

**Success criteria.** A voice with the highest mean clarity score across at
least 10 votes, with a gap of ≥0.5 points to the runner-up. Otherwise, keep
Bruno as default and note the tie.

**Artifacts.**
- `s6_samples/` — WAVs for each (voice × phrase × processing).
- `s6_votes.sqlite` — vote log.
- `s6_report.md` — mean scores, winner, Jaison's subjective notes.

---

### S7 — EQ + compression parameter sweep (answers R7)

**Goal.** Pick EQ+compressor settings, not pull them from the plan as guesses.

**Method.** Grid search + A/B webapp, `/tmp/voice-agent/research/s7_eq/`.
- Fix the voice (winner of S6, or Bruno if S6 isn't run yet). If falling
  back to Bruno, `/tmp/voice-agent/research/s1_cartesia/s1_sample_a.wav`
  is a reusable starter sample (Bruno sonic-2, 24kHz PCM) — skip
  re-synthesizing the baseline.
- Fix 3 sample PT-BR phrases (includes sibilants, plosives, nasals —
  "Olá, este é um teste de qualidade. Preciso verificar se os sons estão
  claros. Obrigado pela atenção.").
- Sweep parameters:
  - Bandpass: {250-3500, 300-3400, 350-3200} Hz
  - Compression ratio: {2:1, 3:1, 4:1}
  - Compression threshold: {-24, -20, -16} dBFS
  - Gain: {1x, 2x, 3x, 4x}
- Total 108 combinations. Too many for full blind A/B.
- **Cheaper approach:** tournament. Start with a baseline (middle values).
  Show Jaison 10 pairs (baseline vs one varied axis at a time). Winner
  becomes new baseline. 4 rounds = 40 comparisons, converges.
- Same blind-token webapp pattern as S6.

**Automated pre-filter.** Before the human test, score each output with:
- Speech-band energy ratio (energy in 300-3400 Hz / total)
- Peak clipping count (samples at ±1.0)
- Short-time RMS variance (compression health)
- Eliminate clearly bad combinations automatically.

**Success criteria.** A single parameter set that wins the tournament.
Document Jaison's qualitative notes on each round.

**Artifacts.**
- `s7_sweep_metrics.csv` — automated metrics per combination.
- `s7_tournament.log` — round-by-round results.
- `s7_report.md` — winning params with rationale.

---

### S8 — SOXR vs native 8kHz mulaw (answers R8)

**Goal.** Verify PLAN §8.4 on current Cartesia PT-BR voices. The old claim
was true for English voices in Pipecat era — confirm it for Bruno.

**Method.** Script, `/tmp/voice-agent/research/s8_soxr/`.
- Same 3 sample phrases, Bruno voice.
- Path A: Cartesia native 8kHz mulaw output → decode → WAV.
- Path B: Cartesia 24kHz PCM → SOXR to 8kHz → mulaw encode → mulaw decode → WAV.
- Measure: speech-band SNR, high-frequency rolloff point, total file size,
  spectral clarity (FFT plot).
- 3-sample blind A/B for Jaison to sanity-check by ear.

**Success criteria.** Either:
- B is clearly better → keep PLAN §8.4 as-is, go with 24kHz + SOXR.
- A is clearly better → update PLAN §8.4, save the ~10ms SOXR cost, use
  native mulaw.
- They're indistinguishable → pick A for simplicity and cost.

**Artifacts.**
- `s8_report.md` — objective metrics + A/B result + spectrograms.

---

### S9 — Speculative LLM start (answers R10) ✅ Part A DONE 2026-04-11

**Status.** Part A executed. Full report at
`/tmp/voice-agent/research/s9_speculation/part_a/s9a_replay_analysis.md`.
Analysis script `replay_analysis.py`, per-session timelines, metrics
CSV, and summary JSON all in the same directory.

**Findings (Part A).**

- **Speculation trigger: `SpeechFinal`, NOT `IsFinal`.** Cases 1 and 5
  (clean short turns — the latency-critical path) emit **zero IsFinal
  events**. Deepgram goes Interim → SpeechFinal directly on short
  utterances. IsFinal cannot be the speculation trigger for short turns.
  On case 2 it's also too noisy — 3 of 6 IsFinals would incorrectly
  commit even at 600 ms abort window.
- **800 ms abort window** is the tightest safe value. Case 7's 500 ms
  mid-sentence gap has `SpeechStarted` arriving 705 ms after the
  mid-sentence SF. Window <800 ms would commit too early on case 7.
- **Commit/abort works cleanly on case 2 (49s news read).** All 3
  mid-utterance SFs abort (SpeechStarted arrives 51/259/65 ms later).
  The true end-of-turn SF commits correctly. **Zero false interrupts on
  the long-turn adversarial case.**
- **Commit/abort latency floor** (pipelined with LLM+TTS synthesis):
  ~1375 ms end-to-end, stop → first TTS audio. Down from 1895 ms
  UE-based average. 27% improvement.
- **Case 3 (800 ms mid-sentence pauses) is NOT acceptable.** The commit/
  abort rule commits SF#1 "Eu quero," ~3 s before the user says
  "falar com vendas." This interrupts natural conversation. **No
  acoustic-only rule can distinguish "800 ms mid-sentence pause" from
  "800 ms end-of-turn silence."**

**Part A conclusion → pivot.** The pure-timer commit/abort gate handles
acoustic re-speech (case 2, 7) well, but cannot handle semantic pauses
(case 3). Natural turn-taking is a **semantic** signal — humans don't
wait N ms after a pause to decide the speaker is done, we read the
content of what was said and know whether it's a complete thought. The
commit gate must incorporate a semantic turn-completion classifier.
**See S10.**

**Part A remaining findings still valid.**

- SF (not IsFinal) as speculation trigger → still correct.
- SpeechStarted / non-empty Interim → the acoustic abort signal, still
  correct. Remains the hard abort path in the new state machine.
- UtteranceEnd as 3-second watchdog, still correct.
- Deepgram config `ep=150, utterance_end_ms=1000` still locked from S2.

**Part B (live harness) is deferred.** Rebuild it after S10 lands so the
harness includes the semantic classifier from the start instead of
being rewritten.

**Artifacts.**
- `s9a_replay_analysis.md` — full Part A report.
- `replay_analysis.py` — reusable analyzer for Deepgram event JSONs.
- `part_a_metrics.csv` — per-speculation-point classifications across
  5 window sizes.
- `part_a_summary.json` — machine-readable aggregates feeding the
  report.
- `session_timelines.md` — per-session event timelines for all 10 live
  sessions.

---

### S10 — Semantic turn-completion classifier (answers R11) — **PHASE 1 BLOCKER**

**Status (2026-04-11).** Spike executed against Pipecat Smart Turn v3.
**Verdict: ❌ reject and fall back to LiveKit Turn Detector v2 (S10b).**
Smart Turn v3 hits 54 % per-SF accuracy on the S2 mic dataset against
a 95 % bar — it nails case 3 (the adversarial mid-sentence-pause case
that motivated the spike) on both raw 48 kHz and PSTN-simulated paths,
but it over-predicts `complete` on natural PT-BR prosody (case 2 news
read, case 7 500 ms gap) and under-predicts `complete` on the short
"Olá, bom dia" case 1. Latency is fine (CPU p95 = 105 ms ≤ 150 ms
target). PSTN downsampling has zero effect on accuracy.

Full write-up + reusable Modal harness at
`/tmp/voice-agent/research/s10_smart_turn/`:
- `s10_smart_turn_report.md` — findings and rejection rationale
- `s10b_next_steps.md` — concrete plan for the LiveKit Turn Detector v2 follow-up
- `modal_app.py` + `labels.json` + `summarize.py` + `results/*.csv` — reusable benchmark harness

The original spike-design notes below are kept for historical context;
the Smart-Turn-specific plan was migrated into `S10_SMART_TURN.md` in
the project root and superseded by the `s10_smart_turn_report.md`
above.

---

**Why this exists.** S9 Part A showed that the commit/abort pure-timer
gate interrupts the user on any mid-sentence pause ≥800 ms (case 3's
"Eu quero, 1 momento, falar com vendas."). For natural conversation we
need a gate that reads *what the user said*, not just *how long they
were silent*. This is the same "end-of-turn" (EoT) classifier pattern
that LiveKit Agents and Pipecat use.

**The architecture.** During the SPECULATING state (after SF fires):

```
on SpeechFinal:
  start LLM A (response generator — S3 winner) streaming in parallel
  start TTS synthesis on LLM A tokens, buffered behind output gate
  start LLM B (turn-completion classifier) on cum_text
  →
  if  LLM B says "complete"  AND  no new speech within short window
      → COMMIT (release buffered TTS audio)
  if  LLM B says "incomplete"
      → HOLD (keep buffering, wait for next IsFinal/SF)
  if  new SpeechStarted within short window
      → ABORT (cancel LLM A + TTS, return to LISTENING)
  if  UtteranceEnd fires and nothing else has happened in 3 s
      → force COMMIT (safety net)
```

The semantic classifier replaces the pure 800 ms timer as the primary
commit decision. The acoustic abort path (SpeechStarted / Interim) is
preserved as a hard abort. UtteranceEnd becomes a pure watchdog.

**Goal.** Pick a classifier that:
1. Is accurate on PT-BR turn-completion judgements across all S9 cases.
2. Has a TTFT low enough that it doesn't dominate the commit path.
3. Is deployable from Modal us-east on every turn without absurd cost.

**Method — four parts.**

**Part A — Ground-truth labeling (cheap, do first).**

- For each of the 6 valid S9 live sessions, extract every SF and IsFinal
  event's cumulative transcript at that point in time.
- Hand-label each cumulative transcript as one of:
  - `complete` — the user has clearly handed over the turn
  - `incomplete` — the user is still mid-thought; agent should wait
  - `ambiguous` — could go either way (tiebreaker: ask Jaison)
- Expected labels (per Jaison's live intent at recording time, from
  `session_timelines.md`):
  - case 1 "Olá, bom dia." → complete
  - case 2 SF #1–#3 (news read fragments) → incomplete
  - case 2 SF #4 "destruíram cerca de 80 por 100 do sistema de defesa
    aérea do Irã." → complete
  - **case 3 SF #1 "Eu quero," → incomplete (CRITICAL)**
  - **case 3 SF #2 "Eu quero, 1 momento," → incomplete (CRITICAL)**
  - case 3 SF #3 "Eu quero, 1 momento, falar com vendas." → complete
  - case 4 SF #1 "Primeira frase." → incomplete if user intended one
    multi-phrase turn, complete if three separate turns (ASK JAISON)
  - case 5 whisper → complete
  - case 7 SF #1 "Olá," → incomplete
  - case 7 SF #2 "estou ligando para," → incomplete
  - case 7 SF #3 "pedir informação, é isso?" → complete
- Save at `/tmp/voice-agent/research/s10_eot/labels.json`.

**Part B — Candidate classifier benchmark (medium, do after labels).**

Benchmark each candidate against the labeled dataset. For each, measure:
- **Accuracy**, **precision** on `complete` (= 1 − false commit rate),
  **recall** on `complete` (= 1 − false hold rate).
- **TTFT** / **total latency** per decision, p50 and p95.
- **Cost** per decision.
- **Deployability** from Modal us-east.

Candidates to benchmark:

1. **LiveKit `turn-detector-v2`** (`livekit/turn-detector` on HuggingFace).
   Small distilled model, supports multiple languages including PT-BR.
   Runs on CPU or GPU. This is the purpose-built option. START HERE.
2. **Groq Llama 3.1 8B Instruct** via OpenRouter, single-token output
   with constrained decoding ("yes"/"no"). Very fast TTFT. Confirm PT-BR
   judgement quality.
3. **Groq Llama 3.3 70B Instruct** (same model as LLM A) with a
   constrained prompt. Reuses the existing provider pin and KV cache.
   Most expensive option; benchmark for accuracy ceiling, not TTFT.
4. **Google Gemini 2.0 Flash** via Google API. Fast, multilingual,
   cheap. Potentially the best latency/accuracy trade.
5. **Pipecat `smart-turn-v2`** — English-only per current docs. Benchmark
   if it happens to handle PT-BR better than expected; otherwise skip.
6. **Fine-tuned classifier fallback.** If none of the above hit the
   accuracy bar on case 3, consider fine-tuning a small PT-BR model
   (e.g. BERT-pt) on a labeled dataset. Defer unless necessary.

Harness: `/tmp/voice-agent/research/s10_eot/bench.py`. Loads `labels.json`
and runs every candidate across every labeled example, writes
`s10_bench.csv` + a markdown summary.

**Part C — Wall-clock validation on live WAVs (medium).**

The labeled dataset gives us cumulative-text accuracy, but it doesn't
measure commit *timing*. For that, replay each of the 6 valid live WAVs
through a mini Deepgram→classifier pipeline:
- For each SF/IsFinal event, fire the chosen classifier (from Part B).
- Record: `t_classifier_called`, `t_classifier_returned`, verdict, and
  whether the verdict matches the label.
- Compute: commit latency = `t_sf + classifier_ttft` for committing SFs.
- Compare to the pure-timer floor (1375 ms from S9 Part A).

This tells us the new end-to-end latency floor with semantic gating.
Expected: SF arrives 450 ms post-stop + classifier 100–300 ms +
Twilio out 100 ms = **650–850 ms** — meaningfully faster than the
1375 ms pure-timer floor AND handles case 3 correctly.

**Part D — Integration design for S9 Part B harness.**

Write `s10_integration.md` documenting exactly how the classifier wires
into the full state machine for when S9 Part B is built post-S10:
- Which events trigger a classifier call (every SF? every IsFinal?
  debounced?)
- How to handle the `incomplete` verdict (hold state, timeout,
  re-classify on next event)
- How the classifier interacts with the acoustic abort path
  (SpeechStarted fires during HOLD → what?)
- How confidence thresholds work (hard yes/no vs soft probability)
- Cost envelope per turn (expected number of classifier calls)

**Success criteria.**

- **Part A**: labeled dataset covers every SF/IsFinal in the 6 valid
  sessions. Jaison signs off on ambiguous calls.
- **Part B**: at least one candidate hits ≥95% accuracy on the clear-cut
  labels AND correctly labels **every case 3 event**. No candidate that
  commits on "Eu quero," is acceptable.
- **Part C**: classifier p95 TTFT ≤ 400 ms from Modal us-east. Commit
  latency with semantic gating ≤ 1000 ms p50 on clean cases and case 2
  commit SF. Case 3 must NOT commit on SF#1 or SF#2.
- **Part D**: integration design covers acoustic-abort-during-HOLD and
  has a concrete answer for the HOLD timeout question.

**Artifacts.**
- `/tmp/voice-agent/research/s10_eot/labels.json` — ground truth.
- `s10_bench.py` — candidate benchmark harness.
- `s10_bench.csv` — per-example accuracy + latency.
- `s10_report.md` — winner, rationale, failure modes, recommended config.
- `s10_integration.md` — Part D design doc.

**Blocks Phase 1 and S9 Part B.** Do this before writing `voice_agent.py`
and before building the live S9 harness.

---

## Suggested execution order

```
R1  (S1)  ✅ done
R2  (S2)  ✅ done
R3  (S3)  ✅ done
R10 (S9a) ✅ done — acoustic commit/abort works except on case 3
                     │
                     ▼
R11 (S10) ──► S9 Part B ──► R5 (S5) ─► ready for Phase 1
                         │
                         ├─► R4 (S4) ─► warm-up decision
                         │
R8 (S8) ─► R6 (S6) ─► R7 (S7) ─► ready for Phase 3
```

- **Done**: S1, S2, S3, S9 Part A.
- **Must run before Phase 1 code**: **S10** (new blocker — semantic
  classifier), **S9 Part B** (integration with classifier), S5 (floor
  check).
- **Must run before Phase 3**: S6, S7, S8.
- **Nice to have, any time**: S4.

Total spike count: 10. Webapps: S2, S6, S7. Everything else is headless scripts.

---

## Shared scaffolding

To avoid rebuilding the same helpers across 9 spikes, establish first:

- `/tmp/voice-agent/research/_shared/`
  - `pstn_sim.py` — functions for mulaw round-trip, 8kHz downsample
  - `cartesia_client.py` — minimal streaming helper. S1 already produced a
    working version at `/tmp/voice-agent/research/s1_cartesia/cartesia_stream_tokens.py`
    — lift it here before starting S6/S7/S8 instead of rewriting.
  - `deepgram_client.py` — minimal streaming helper (reused by S2, S5, S9)
  - `openrouter_client.py` — minimal streaming helper (reused by S3, S5)
  - `report.py` — markdown table + CSV writers

**Dependency pin.** Any spike that touches Cartesia must install
`cartesia[websockets]>=3.0.2`, not bare `cartesia` (S1 gotcha).

These are not production code. They exist to keep the spikes lean and go to
`/tmp/` as per CLAUDE.md temp-file rules.

---

## Decisions this research will lock before Phase 1 starts

1. ~~LLM default model and provider order~~
   ✅ **Locked by S3.** Primary: `meta-llama/llama-3.3-70b-instruct`
   pinned to Groq (`provider.order=["groq"], allow_fallbacks=False`),
   p50 TTFT 377ms. Fallback: `qwen/qwen-2.5-72b-instruct` auto-routed.
   Disqualified reasoning models (gpt-oss-120b) and auto-routed Claude
   models (haiku-4.5 p50=1629ms).
2. ~~Cartesia token-streaming contract and whether we need per-turn connections~~
   ✅ **Locked by S1.** One WS per call via `client.tts.websocket_connect()`;
   one `conn.context(...)` per turn; `ctx.push(text)` as LLM tokens aggregate
   to clause/word-group boundaries; `ctx.cancel()` on barge-in then open a
   fresh context on the same WS.
3. ~~Trust boundary for Deepgram turn detection~~
   ❌ **Neither option from PLAN §5 works** (S2). `speech_final` alone
   interrupts long turns; `UtteranceEnd` alone adds 1500ms dead air.
   ❌ **Pure commit/abort timer does not work either** (S9 Part A).
   An 800 ms abort window handles 5 of 6 live cases, but cannot
   distinguish case 3's mid-sentence pauses from end-of-turn.
   ✅ **Mandated path**: commit/abort with **semantic turn-completion
   classifier (S10)** as the primary commit gate. SpeechStarted /
   Interim within a short window remains the hard acoustic abort path.
   UtteranceEnd becomes a 3-second watchdog. **S10 + S9 Part B block
   Phase 1.**
4. Whether to pre-warm upstream WSs on call start or open them lazily
   (from S4). Still pending — but note: S1 showed Cartesia cold connect
   is 520-870ms from laptop. If Modal us-east is similar, pre-warming
   at call `start` is the only viable path.
5. ~~Whether the 515ms latency budget is achievable~~
   ❌ **Empirically NO.** From S2+S3 baselines: STT 450ms + LLM 400ms +
   TTS 250ms + Twilio 125ms = **1225ms floor without speculative start**.
   With acoustic-only commit/abort (S9 Part A), the floor drops to
   ~1375 ms but fails on case 3. With semantic gating (S10), the
   classifier TTFT replaces the 800 ms abort window, and the expected
   floor lands at **~900-1000 ms** on clean turns — to be confirmed by
   S10 Part C. **PLAN §4 needs rewriting. See PLAN revision notes below.**

---

## PLAN.md revisions required (tracked here until Phase 1 planning picks them up)

**PLAN §3 (LLM default)** — update to reflect S3 lock:
- Primary: `meta-llama/llama-3.3-70b-instruct` pinned to Groq.
- Fallback: `qwen/qwen-2.5-72b-instruct` auto.
- Note that Anthropic models (via OpenRouter) are too slow for voice.
- Note that reasoning models as a class are disqualified for voice
  (first *spoken* token arrives after the reasoning phase completes).

**PLAN §4 (latency budget)** — full rewrite. Proposed revision:

| stage | PLAN §4 (old) | S9a (pure timer) | S10 (semantic) | source |
|---|:-:|:-:|:-:|---|
| Twilio → our server | 25 | 25 | 25 | unchanged |
| STT endpointing (Δstop SF) | 250 | 450 | 450 | S2 live sweep at `ep=150` |
| Commit gate | — | 800 (timer) | **150–300 (classifier)** | S9a window / S10 target |
| LLM A TTFT (pipelined) | 150 | 400 | 400 | S3 Llama 3.3 / Groq (runs in parallel with gate) |
| TTS TTFB (pipelined) | 100 | 250 | 250 | S1 Cartesia warm |
| Twilio out | 100 | 100 | 100 | unchanged |
| **Effective end-to-end** | **515** | **~1375** | **~900–1000** | LLM+TTS overlap with gate |

Pipelining rule: LLM and TTS synthesis run *in parallel with* the
commit gate, not after it. Effective latency =
`max(commit_gate, LLM_ttft + TTS_ttfb) + Twilio + STT`. Under S10 the
gate is the classifier (150–300 ms) and the LLM+TTS chain is ~650 ms,
so the LLM+TTS path dominates — the gate is free as long as it returns
before LLM+TTS does.

**PLAN §5 (turn detection)** — rewrite around the dual-LLM state machine
from S10:
- Start LLM A (response generator — Llama 3.3 70B / Groq) streaming on
  every `SpeechFinal`, buffering Cartesia tokens; DO NOT release audio.
- In parallel, fire LLM B (semantic turn-completion classifier — winner
  of S10) on the cumulative transcript at that SF.
- If LLM B returns **complete** → release buffered TTS audio (COMMIT).
- If LLM B returns **incomplete** → keep buffering, wait for the next
  SF (HOLD). Reclassify on each new SF.
- If a new `SpeechStarted` or non-empty `Interim` arrives at any time
  before COMMIT → cancel LLM A, drop buffered TTS audio, return to
  LISTENING (ABORT).
- If `UtteranceEnd` fires and nothing has happened in 3 s → force COMMIT
  on the latest cumulative text (watchdog safety net).
- `SpeechStarted` is a "user has energy now" signal; fires multiple
  times per turn. Drives the acoustic ABORT path. Not a turn-start
  signal.

**PLAN §5.3 (Deepgram options)** — lock:
```python
{
  "model": "nova-3",
  "language": "pt-BR",
  "encoding": "linear16",
  "sample_rate": 8000,
  "channels": 1,
  "interim_results": "true",     # string literals, not booleans (SDK bug)
  "vad_events": "true",
  "endpointing": 150,            # S2: down from 200, saves ~85ms, no content loss
  "utterance_end_ms": 1000,
  "smart_format": "true",
  "punctuate": "true",
}
```

**PLAN §11 (open questions)** — resolve:
- §11.1 (speculative start): now mandatory. Move from "open question"
  to "specified requirement". Concrete design in S10 + S9 Part B.
- §11.3 (Cartesia streaming): closed by S1.
- §11.4 (Deepgram turn detection): closed by S2 + S9 Part A, answer is
  "SF is not a turn-end signal, use dual-LLM commit gate with semantic
  classifier (S10) and acoustic abort path."
- §11.5 (cold connects): still open, awaits S4.
- **New open question §11.6 (added by S9a → S10):** semantic
  turn-completion classifier choice and latency profile. Awaits S10.
