# Voice Agent — Rebuild Plan

Product-grade PT-BR phone voice agent, rebuilt from scratch without Pipecat.
Cascaded STT → LLM → TTS pipeline, directly wired, optimized for sub-600ms
perceived latency and brand-controlled voice quality.

> **Depends on research.** Several load-bearing assumptions in this plan —
> LLM TTFT, Cartesia streaming contract, Deepgram PT-BR turn detection, the
> end-to-end latency budget, and audio quality parameters — must be validated
> by the spikes in [`RESEARCH.md`](RESEARCH.md) before implementation starts.
> Phase 1 is gated on spikes S1, S2, S3, and S5. Phase 3 is gated on S6, S7,
> and S8. If any spike invalidates an assumption, revise this plan before
> writing code.

---

## 1. Mission and constraints

**Goal.** A phone bot that sounds like a person: the caller stops talking, the
bot starts talking almost immediately, with a consistent brand voice. This is
the product offering — we own the stack below Vapi/Retell, not another layer
on top of them.

**Hard constraints.**
- Twilio Media Streams is the telephony transport (PSTN → mulaw 8kHz WS).
- PT-BR first. Brazilian callers on Brazilian carriers.
- Deployed on Modal; min_containers=1 for warm starts.
- Total latency from user-stop-speaking to bot-audio-at-phone: target ≤ 600ms,
  hard ceiling 800ms.

**Soft constraints.**
- Voice must be swappable and brand-differentiable. Not the generic "AI
  assistant" voice from speech-to-speech APIs.
- LLM must be swappable without touching the audio path.
- Cost per minute must be at least 5× cheaper than OpenAI Realtime or Vapi.

---

## 2. Architecture

```
┌──────────┐        ┌───────────────────────────────────────┐
│  Twilio  │  WS    │  voice_agent.py (FastAPI + asyncio)   │
│  PSTN    │◄──────►│                                       │
└──────────┘ mulaw  │  ┌──────────────────────────────────┐ │
                    │  │ Twilio receiver task             │ │
                    │  │  mulaw frames → PCM → Deepgram   │ │
                    │  └──────────────────────────────────┘ │
                    │  ┌──────────────────────────────────┐ │
                    │  │ Deepgram event loop              │ │
                    │  │  SpeechStarted → interrupt TTS   │ │
                    │  │  speech_final  → trigger LLM     │ │
                    │  └──────────────────────────────────┘ │
                    │  ┌──────────────────────────────────┐ │
                    │  │ LLM streaming (OpenRouter)       │ │
                    │  │  tokens → Cartesia TTS input     │ │
                    │  └──────────────────────────────────┘ │
                    │  ┌──────────────────────────────────┐ │
                    │  │ Cartesia streaming TTS           │ │
                    │  │  PCM 24kHz → EQ/compress → SOXR  │ │
                    │  │  → 8kHz mulaw → Twilio sender    │ │
                    │  └──────────────────────────────────┘ │
                    └───────────────────────────────────────┘
```

Five concurrent asyncio tasks per call, sharing a single `CallState` object:

1. **Twilio receiver** — reads the Twilio Media Streams WS, decodes mulaw to
   16-bit PCM, forwards to Deepgram.
2. **Deepgram listener** — reads Deepgram's streaming response, drives the
   turn state machine.
3. **LLM turn runner** — spawned per user turn. Streams tokens from OpenRouter
   into the Cartesia TTS input buffer. Cancellable on interruption.
4. **Cartesia TTS streamer** — reads Cartesia's audio WS, resamples, applies
   EQ + compression + gain, encodes mulaw, pushes to the Twilio send queue.
5. **Twilio sender** — drains the send queue, frames it at 20ms intervals,
   writes to the Twilio WS with proper media/mark messages.

Everything coordinates via `asyncio.Event` and `asyncio.Queue`. No framework,
no frame pipeline, no turn-strategy state machine. Turn detection is
Deepgram's decision.

---

## 3. Stack

| Component     | Choice                                          | Why                                                     |
|---------------|-------------------------------------------------|---------------------------------------------------------|
| Transport     | Twilio Media Streams (raw WS)                   | PSTN reach, known integration                           |
| Audio codec   | mulaw 8kHz in / mulaw 8kHz out                  | PSTN/G.711 constraint — not negotiable                  |
| STT           | Deepgram Nova-3 streaming, PT-BR                | Server-side VAD hears quiet phone audio; PT-BR Sep 2025 |
| LLM           | OpenRouter → Llama 3.3 70B via Cerebras         | ~50-80ms TTFT; swappable via OpenRouter                 |
| TTS           | Cartesia Sonic streaming, PT-BR voice           | ~100ms TTFB; brand-controlled voices; native PT-BR      |
| Resampling    | SOXR (24kHz PCM → 8kHz PCM)                     | Better than native 8kHz generation                      |
| Runtime       | Python 3.13 on Modal, `min_containers=1`        | Warm containers, fast deploy                            |
| HTTP glue     | FastAPI + raw `websockets` or `aiohttp`         | Thin. No Pipecat.                                       |

### LLM endpoint choice

Use **OpenRouter** with explicit provider routing to the fastest inference
backend available:

```python
# OpenRouter provider preference: Cerebras first, Groq fallback, SambaNova last
extra_body = {
    "provider": {
        "order": ["Cerebras", "Groq", "SambaNova"],
        "allow_fallbacks": True,
    }
}
```

**Default model:** `meta-llama/llama-3.3-70b-instruct` — strong PT-BR, hosted
on multiple fast-inference providers.

**Alternative models to benchmark on real calls:**
- `openai/gpt-oss-120b` — newer open-weights, hosted on Cerebras/Groq
- `qwen/qwen-2.5-72b-instruct` — also fast, good multilingual
- `anthropic/claude-haiku-4-5` — higher quality PT-BR writing, slower TTFT
  (~200-400ms) but better "voice" for the bot persona

OpenRouter adds ~30-80ms proxy overhead vs hitting Cerebras directly. If that
becomes the bottleneck after measurement, swap to the direct Cerebras SDK —
the LLM client is a single function, not an architecture.

**Keys needed:** `OPENROUTER_API_KEY`. Store in Modal secret `voice-agent-secrets`.

---

## 4. Latency budget

Target end-to-end latency from **last audio frame of user speech** to **first
audio frame of bot speech at the phone**:

| Stage                                        |  ms |
|----------------------------------------------|----:|
| Deepgram endpointing (silence detection)     | 200 |
| Deepgram → us (network, us-east → us-east)   |  20 |
| LLM TTFT (Llama 3.3 70B via Cerebras)        |  80 |
| LLM token → Cartesia input (local)           |   5 |
| Cartesia Sonic TTFB                          | 100 |
| EQ + compression + resample (our processing) |  10 |
| Our WS → Twilio → phone                      | 100 |
| **Total**                                    | **~515** |

**Stretch targets:**
- `endpointing=150` + speculative LLM start on confident interim → **~400ms**
  (at the cost of occasional misfires we must be able to cancel)
- Pre-warming all three upstream WSS connections in parallel during the
  Twilio handshake — saves ~200-400ms on the *first* response only.

**What we are NOT optimizing.**
- The greeting (first bot utterance after `client_connected`) is a different
  budget: it is dominated by Twilio's own connection setup and Cartesia's
  first-frame latency. Budget 1.5-2.5s on warm containers.
- Cold container starts. `min_containers=1` keeps one warm; anything beyond
  that is concurrency, not latency.

---

## 5. Turn detection and interruption — the replacement for Pipecat's stack

This is the single biggest reason we are rewriting. The old Pipecat stack had
seven interacting pieces for "when does the user stop talking" (see
troubleshooting §8 for the full list). In the new design, there is **one**
source of truth: Deepgram's streaming response.

### Configuration
```python
deepgram_options = {
    "model": "nova-3",
    "language": "pt-BR",
    "encoding": "linear16",      # after mulaw decode
    "sample_rate": 8000,
    "channels": 1,
    "interim_results": True,
    "vad_events": True,          # SpeechStarted events for interruption
    "endpointing": 200,          # ms of silence → final transcript
    "utterance_end_ms": 1000,    # wall-clock fallback for UtteranceEnd
    "smart_format": True,
    "punctuate": True,
}
```

### State machine (plain English)

There is exactly one `CallState`:

```python
@dataclass
class CallState:
    bot_speaking: bool = False
    bot_tts_task: asyncio.Task | None = None
    current_user_utterance: str = ""        # latest interim text
    user_turn_active: bool = False
```

### Deepgram event handlers

1. **`SpeechStarted`** (caller audio has speech energy)
   - Set `user_turn_active = True`.
   - If `bot_speaking`: interrupt — cancel `bot_tts_task`, drain the Twilio
     send queue, send a Twilio `clear` message to stop in-flight audio at the
     phone.

2. **`Results` with `is_final=False`** (interim transcript)
   - Update `current_user_utterance = alternative.transcript`.
   - No other action.

3. **`Results` with `is_final=True, speech_final=True`** (utterance complete)
   - This is Deepgram's verdict that the turn is done. Use this as the
     primary turn-end signal.
   - Capture the final transcript, clear `current_user_utterance`, set
     `user_turn_active = False`, spawn `bot_tts_task = asyncio.create_task(run_llm_turn(transcript))`.

4. **`UtteranceEnd`** (wall-clock fallback, 1000ms since last word)
   - Only acts if `user_turn_active` is still True AND we have a pending
     interim. Use the last interim as the utterance.
   - This is the safety net for the exact failure mode that killed calls 5
     and 7 in the Pipecat era: Deepgram never finalizes, we get stuck on
     interim text. Here we simply use the interim.

**No local VAD. No frame-driven watchdogs. No aggregator that drops interim
frames. No fallback timer that fires with an empty buffer.** The two paths
(speech_final and UtteranceEnd) between them cover every case we've seen.

### Interruption handling

Caller interrupts while bot is speaking:
1. Deepgram emits `SpeechStarted`.
2. We cancel `bot_tts_task`.
3. We send a Twilio `clear` message on the stream (Twilio docs: this drops
   any buffered audio for the specified stream).
4. We drain our internal send queue.
5. The new user turn proceeds normally via step 3 or 4 of the Deepgram
   handlers above.

The bot's LLM turn is cancellable at any point — we use a single `asyncio.Task`
handle stored on `CallState` and `.cancel()` it.

---

## 6. Audio quality

The fundamental bottleneck is PSTN: 8kHz G.711 mulaw, effective voice band
300-3400 Hz. We cannot beat the codec. We can only maximize what it preserves.

### Output processing chain (Cartesia → Twilio)

```
Cartesia 24kHz PCM
      ↓
Phone-band EQ  (bandpass 300-3400 Hz)
      ↓
Dynamic compression  (soft knee, ratio 3:1, makeup gain)
      ↓
Gain stage  (configurable, default 3-4x with clipping guard)
      ↓
SOXR resample  24kHz → 8kHz
      ↓
mulaw encode
      ↓
Twilio WS (20ms frames, ≤ 160 bytes each)
```

- **EQ and compression implemented with `scipy.signal`** (biquad filters and
  a simple envelope follower). ~100 lines of DSP, runs per audio chunk.
- **SOXR via the `soxr` Python package**, not `scipy.signal.resample` — SOXR
  is the highest-quality real-time resampler available in Python.
- **Generate TTS at 24kHz, not 8kHz.** Cartesia supports native 8kHz mulaw,
  but higher source resolution produces a better 8kHz result after SOXR.
  Verified reasoning from the Pipecat-era analysis (§8.4).

### Voice selection

**Default:** Bruno (`b603811e-54c2-4a0a-8854-09eab9ffa63f`) — "Clear,
dependable Brazilian male, corporate communication."

**PT-BR voices available on Cartesia (16 total):**
- Male: Bruno, Gustavo, Tiago, Hidalgo, Rafael, Camilo, Felipe, Heitor, Diogo
- Female: Isabel, Beatriz, Larissa, Isabella, Ana Paula, Luana, Mirella

Voice selection is a config value, not code. Once the pipeline is working, sweep
4-6 voices over real phone calls with EQ+compression in place and pick
empirically. Never judge voice quality before the EQ stage is live — EQ
changes which voice survives the codec best.

---

## 7. Implementation phases

Each phase leaves the system runnable and testable by phone.

### Phase 1 — Core pipeline, no interruption, no EQ
**Scope:** Twilio WS ↔ Deepgram ↔ OpenRouter ↔ Cartesia ↔ Twilio WS. Single
turn at a time. Bot greets; user speaks; bot responds; repeat.

**Definition of done:**
- Place a real phone call, say "olá", get a PT-BR response.
- End-to-end response latency measured and logged.
- No local VAD, no watchdog, no Pipecat.

### Phase 2 — Interruption
**Scope:** Handle `SpeechStarted` while bot is speaking. Cancel TTS task,
clear Twilio buffer.

**Definition of done:**
- Interrupt the bot mid-sentence; bot stops within ~200ms and listens.
- Caller's new utterance is processed and answered normally.

### Phase 3 — Audio quality
**Scope:** EQ + compression + gain + SOXR. Voice sweep over 4-6 PT-BR voices.
Pick a default.

**Definition of done:**
- Real phone call where the bot is clearly intelligible end-to-end.
- Caller rates clarity ≥ 4/5 in a subjective test.

### Phase 4 — Observability
**Scope:** Replace the old `instrumentation.py` with a lean per-call metrics
module: timestamps of key events, latency histograms, optional WAV capture
of caller and bot audio to `/tmp/voice-agent/calls/<call_sid>/`.

**Definition of done:**
- Every call prints a latency summary on disconnect.
- Per-call WAV files are written reliably (not truncated on teardown — the
  old fire-and-forget bug must not return; see §8.11).

### Phase 5 — Config and polish
**Scope:** Environment-driven config for LLM model, TTS voice, EQ params.
System prompt externalized. Ready for multi-tenant experimentation.

---

## 8. Troubleshooting knowledge (from the Pipecat era)

Hard-won lessons from calls 1-7. These shape the new design.

### 8.1 — Silero VAD `min_volume=0.4` breaks turn detection entirely
Setting a minimum volume gate on Silero makes it reject quiet phone audio
outright. Max caller RMS on real PSTN calls is typically 0.05-0.15 — well
below 0.4. **Resolution in new design:** no local VAD. Deepgram server VAD
hears quiet audio correctly.

### 8.2 — Silero `confidence=0.8` is too strict for phone audio
Even with the min_volume gate removed, Silero at confidence=0.8 fails to
trigger on short interruptions because phone audio is inherently quiet
(observed max RMS 0.0855 on call 7). The result: turns start via
Deepgram interim transcripts, bypassing VAD entirely, and any
VAD-dependent stop logic hangs. **Resolution in new design:** no local VAD.

### 8.3 — Twilio DTX (discontinuous transmission) starves frame-driven VAD
Twilio Media Streams stops delivering audio frames during caller silence.
Silero runs on delivered frames, so without frames it cannot emit a
`VADUserStoppedSpeakingFrame`. The entire Pipecat turn-detection stack
depends on that frame firing. Result: calls hang forever because no stop
event ever arrives. **Resolution in new design:** Deepgram's server-side
VAD + `utterance_end_ms` wall-clock fallback are both immune to DTX because
they don't depend on our receiving frames.

### 8.4 — Cartesia native 8kHz mulaw is LOWER quality than 24kHz + SOXR
Counterintuitive but verified. Cartesia supports `pcm_mulaw` at 8kHz
natively, but generating at 24kHz and resampling via SOXR produces a
*better* 8kHz output — the higher source resolution gives the resampler
more information. Analogous to 4K → 1080p downscaling. Only benefit of
native 8kHz is lower bandwidth Cartesia→us, which is irrelevant.

### 8.5 — Phone band is 300-3400 Hz (PSTN / G.711)
Any TTS energy outside this range is wasted bandwidth that the codec
discards. EQ bandpass to boost the useful range and light compression to
keep the useful range loud are the two real audio-quality levers. Gain
alone (3x tested) was insufficient.

### 8.6 — Switching telephony providers does not improve audio quality
Twilio, Telnyx, Vonage, Plivo, SignalWire all hit the same 8kHz G.711
ceiling for standard PSTN calls. HD Voice (AMR-WB, 16kHz) exists but only
works if both caller's carrier and receiver negotiate it — unreliable and
uncontrollable. Don't rabbit-hole on telephony providers for quality.

### 8.7 — WebRTC as an alternative transport (for dev/demo)
For development and demo scenarios, a browser-based WebRTC client can
bypass the 8kHz mulaw limit entirely (use 16-48 kHz opus). Not a
replacement for PSTN, but a good dev loop that decouples voice quality
iteration from phone quality. Consider adding a `voice_agent_web.py`
entrypoint later.

### 8.8 — LLM responses must be short for voice
Long responses feel wrong on a phone call and compound latency. The Pipecat
prompt at "under 15 words" + `max_tokens=150` produced 10/17/13/8-word
replies that worked well. Keep this constraint in the new system prompt.

### 8.9 — PT-BR must be wired through every layer
Easy to miss. The Pipecat build originally had an English Cartesia voice,
an English Deepgram model, and an English system prompt — masked by the
developer testing in English. Checklist for PT-BR:
- Deepgram: `model="nova-3"`, `language="pt-BR"`
- Cartesia: a `pt-BR` voice ID, `language="pt"`
- System prompt in PT-BR
- Dynamic greeting in PT-BR
- LLM chosen with good PT-BR training (Llama 3.3 70B, Qwen 2.5, GPT-4o,
  Claude Haiku 4.5 all qualify; smaller models often don't)

### 8.10 — Twilio `<Pause length>` must be long enough to cover the whole call
TwiML `<Pause length="40"/>` ends the call after 40 seconds regardless of
what else is happening. Use `<Pause length="120"/>` (or the max supported
for the use case). This was the cause of mysterious mid-conversation
hangups in the early calls.

### 8.11 — AudioCapture fire-and-forget writes get killed at teardown
In the old code, audio WAV writes used
`asyncio.get_event_loop().run_in_executor(None, ...)` without `await`.
On pipeline cancel the executor thread was killed mid-write, producing
truncated files. **Fix pattern:** await `asyncio.to_thread(...)` from the
`EndFrame`/`CancelFrame` handler so the file is closed before teardown.
Apply the same pattern in the new observability module.

### 8.12 — Twilio Media Streams silence suppression is a constraint, not a bug
In a 29-second call window, only ~40 `InputAudioRawFrame`s arrived — ~3.7s
of actual audio, all during active user turns. This is documented Twilio
DTX behavior. Implications:
- Volume metrics are conditional on "a frame was delivered" (which is
  conditional on "user was speaking"). Don't use call-wide RMS averages.
- Any VAD that runs on delivered frames will be silent during silence
  (tautologically). Hence §8.3.
- Audio capture files reflect speech duration, not call duration. Fine.

### 8.13 — Modal `min_containers=1` keeps a warm container AND old secrets
A warm container skips ~8s of cold-start time, which is great. But it also
holds the old values of `voice-agent-secrets` until the next deploy. When
rotating keys, remember to `modal deploy` to pick them up.

### 8.14 — OpenAI LLM cold TCP+TLS adds ~1.7s on the first call
First LLM call after container start saw 1.7s TTFB; warm calls saw
~0.34s. Likely the TLS + HTTP/2 connection setup. Same applies to
Deepgram and Cartesia. **Mitigation for new design:** on call start,
open all three upstream WebSocket/HTTP connections in parallel with
`asyncio.gather` rather than sequentially. Hides most of the cold-connect
cost inside the Twilio handshake window.

### 8.15 — LLM TTFB is the biggest latency lever available
With everything else tuned, LLM TTFB sets the floor. OpenAI gpt-4o-mini is
300-700ms. Cerebras/Groq on Llama 3.3 70B is 50-100ms. This is why
OpenRouter with provider pinning to Cerebras is the default LLM choice —
the delta is ~5× and directly visible to the caller.

---

## 9. Files after rebuild

| File | Purpose |
|---|---|
| `voice_agent.py` | Single-file implementation: Twilio WS handler, Deepgram loop, LLM turn runner, Cartesia streamer, Twilio sender, CallState, config |
| `audio_dsp.py` | EQ + compression + SOXR resample + mulaw encode/decode. Pure functions, unit-testable |
| `metrics.py` | Per-call timing, WAV capture, latency summaries. ~150 lines, lean |
| `modal_app.py` | Modal deployment: FastAPI, `/` TwiML endpoint, `/ws` WebSocket entry point, warm-up hooks |
| `pyproject.toml` | Deps: `fastapi`, `websockets`, `deepgram-sdk`, `cartesia`, `openai` (for OpenRouter compatibility), `soxr`, `scipy`, `numpy`, `python-dotenv`, `modal` |
| `PLAN.md` | This doc |

**Removed:** `bot.py`, `instrumentation.py`, `pipecat-ai` dep, all
Pipecat-specific configuration.

---

## 10. Deployment

### Modal secret (already exists, add new keys)
```
DEEPGRAM_API_KEY
CARTESIA_API_KEY
OPENROUTER_API_KEY        ← new
TWILIO_ACCOUNT_SID
TWILIO_AUTH_TOKEN
```

`OPENAI_API_KEY` can be removed once OpenRouter is stable.

### Modal app config
```python
@app.function(
    image=image,
    secrets=[modal.Secret.from_name("voice-agent-secrets")],
    min_containers=1,
    timeout=3600,
    scaledown_window=300,
)
```

### TwiML (unchanged from current)
```xml
<Response>
  <Connect>
    <Stream url="wss://{host}/ws"/>
  </Connect>
  <Pause length="120"/>
</Response>
```

### Twilio webhook
POST → `https://<workspace>--voice-agent-web.modal.run/`

---

## 11. Open questions to resolve during implementation

1. **Speculative LLM start on interim transcripts.** Shaves ~200ms but
   requires a cancel-and-replace path if the final transcript differs.
   Defer to post-Phase 3.
2. **EQ parameters.** Start with a symmetric bandpass 300-3400 Hz, light
   compression (ratio 3:1, threshold -20 dBFS, attack 5ms, release 50ms).
   Tune by ear on real calls.
3. **Cartesia streaming contract.** Confirm whether Cartesia's streaming
   WebSocket accepts continuous token-level input or requires
   sentence-level chunking. Docs and context7 lookup in Phase 1.
4. **Deepgram `utterance_end_ms` with PT-BR Nova-3.** Confirm the event
   fires reliably for PT-BR; earlier Pipecat-era experiment with
   `vad_events=True` showed some SpeechStarted cascades. Test on a real
   call before relying on it exclusively.
5. **Warm-up strategy.** Module-level init of SDK clients is cheap; opening
   the WebSockets is not. Decide: open upstream WS on Twilio `start`
   message (our call-start signal) and accept the ~100-300ms cold-connect
   on first response, or pre-warm a persistent pool. Phase 1 takes the
   simpler path; revisit after measuring.
