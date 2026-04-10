# Voice Agent — Improvement Opportunities

Based on instrumentation data from calls on 2026-04-10.

## Critical

### 1. `min_volume=0.4` breaks turn detection entirely (FIXED)

**Status:** Fixed on 2026-04-10. Removed `min_volume` from VADParams entirely.

### 2. Turn detection: 5s dead air → micro-turn chattering → fixed (FIXED)

Three iterations to get right:

1. **Call 2:** No `user_turn_strategies` configured. `user_turn_stop_timeout=5.0` (default) was the
   only turn-end mechanism → 5-6s dead air after every utterance.
2. **Call 3:** Reduced timeout to 0.8s. Too aggressive — STT interims arrive every ~1.1s, so the
   timeout fired between interims, chopping continuous speech into micro-turns that thrashed the
   LLM with start/interrupt/start/interrupt cycles. Bot never responded.
3. **Call 4:** Configured `SpeechTimeoutUserTurnStopStrategy(user_speech_timeout=1.0)` which uses
   VAD silence + finalized transcript as the primary turn-end signal, with a 3.0s fallback timeout.
   Result: consistent 1.0-1.1s from VAD stop to user_stopped, ~2.0s end-to-end response time.

**Status:** Fixed on 2026-04-10. Using SpeechTimeoutUserTurnStopStrategy.

## High

### 3. 8-second WebSocket handshake with sequential initialization

`parse_telephony_websocket` blocks for ~8s waiting for Twilio's "connected" + "start" messages.
All model loading, service connections, and pipeline setup happen sequentially AFTER this completes.

Current chain (all sequential):
```
parse_telephony_websocket  8.0s
├── Silero VAD load         0.16s
├── Smart Turn load         0.18s
├── Deepgram connect        0.39s
├── Cartesia connect        0.20s
├── OpenAI LLM TTFB         1.70s
└── Cartesia TTS TTFB       0.14s
                     Total: ~10.8s to first audio
```

**Fix:** Restructure initialization to overlap work with the WebSocket handshake wait:
- Pre-create STT, TTS, and LLM service instances while waiting for `parse_telephony_websocket`
- Pre-load Silero VAD and Smart Turn models at module level (they're loaded in `__init__` per call)
- Only the transport creation truly depends on `parse_telephony_websocket` output (needs stream_id/call_id)

**Impact:** Could reduce first-audio latency from ~10.8s to ~8.0s + ~1.8s (handshake + LLM TTFB).

### 4. Pre-load ML models at module level

Silero VAD (~160ms) and Smart Turn (~175ms) ONNX models are loaded fresh on every call.
These are stateless inference models that can be loaded once at container startup.

**Fix:** Instantiate at module level in `bot.py` or in `modal_app.py`'s `web()` function
and reuse across calls.

**Impact:** Saves ~340ms per call.

### 5. Cold start module import (FIXED)

**Status:** Fixed on 2026-04-10. Moved import to `web()` function body.

## Medium

### 6. OpenAI LLM TTFB is 1.7s

gpt-4o-mini typically responds in 300-600ms, but the first call sees 1.7s TTFB. This is likely
a cold TCP+TLS connection to OpenAI's API.

**Options:**
- Pre-warm the OpenAI connection with a dummy request at container startup
- Switch to a faster model (e.g., gpt-4o-mini is already fast; consider Groq for sub-200ms TTFB)
- Use Anthropic's Claude with streaming for competitive TTFB
- Consider connection pooling if OpenAI client supports it

**Impact:** Could reduce greeting latency by ~1s.

### 7. Audio quality over Twilio phone calls

Twilio forces all audio to 8kHz mulaw — this is the fundamental quality bottleneck. The current
audio chain is:

```
Cartesia TTS (24kHz PCM) → SOXR resample (8kHz PCM) → mulaw encode → Twilio → Phone
```

**On producing 8kHz mulaw directly from Cartesia:**
Cartesia supports `pcm_mulaw` encoding and 8kHz sample rate. However, generating at 8kHz natively
is NOT better than generating at 24kHz and downsampling via SOXR. The higher source resolution
gives the resampler more information to produce a better 8kHz result (analogous to how a 4K video
downscaled to 1080p looks better than native 1080p). SOXR is a very high-quality resampler.

The one benefit of native 8kHz mulaw would be **lower bandwidth** between Cartesia and Modal, and
**less CPU** for the conversion — but the quality trade-off is negative.

**Real quality improvements:**
- **Boost output volume:** The phone audio is quiet. Applying gain to the PCM audio before mulaw
  conversion could help audibility without changing quality.
- **Bypass Twilio for higher fidelity:** Use WebRTC (browser-based calls) instead of PSTN phone
  calls. This allows 16kHz+ opus audio in both directions. Pipecat supports WebRTC transport.
- **Use Twilio's wideband codec:** If the caller's phone supports AMR-WB (HD Voice), Twilio may
  use 16kHz. But this depends on the carrier and phone, not something we control.

**Impact:** Volume boost is easy and meaningful. WebRTC is a bigger change but eliminates the
8kHz bottleneck entirely.

### 8. LLM responses are too long for voice (FIXED)

**Status:** Fixed on 2026-04-10. Tightened prompt to "under 15 words" + added `max_tokens=150`.
Call 2 responses: 10, 17, 13, 8 words (down from 29 words before).

## Low

### 9. AudioCapture only recorded 8s of a 70s call

The `AudioCapture` processor captured only 84 input audio frames (8.0s) despite the call lasting
70 seconds. This is an instrumentation bug.

**Likely cause:** `InputAudioRawFrame` is a `SystemFrame`, which may flow differently through the
pipeline than `DataFrame` types. The AudioCapture processor might not be receiving all frames, or
the transport's VAD filtering may be consuming frames before they reach AudioCapture.

**Fix:** Investigate whether AudioCapture needs to be placed before the VAD, or whether it needs
to handle `SystemFrame` processing differently. May need to hook into the transport's raw audio
stream instead.

**Impact:** Instrumentation-only — doesn't affect call quality.

### 10. Summary log has 4x duplicate entries (FIXED)

**Status:** Fixed on 2026-04-10. Added `log_system_frames` flag to FrameLogger; only "input"
logger records system-frame milestones.

### 11. Twilio `<Pause length="40"/>` timeout is tight (FIXED)

**Status:** Fixed on 2026-04-10. Increased to `<Pause length="120"/>`.

## Medium — Audio quality for phone calls

### 12. Boost output audio volume (FIXED — needs evaluation)

**Status:** Added AudioGainProcessor (3x gain with clipping) on 2026-04-10.
Caller reported audio still unintelligible in call 2 — gain alone is insufficient.
The voice itself doesn't survive 8kHz mulaw well. See items 13-14 for follow-up.

### 13. Select a TTS voice optimized for phone audio

Some TTS voices survive 8kHz mulaw downsampling better than others. Deeper, clearer voices with
less breathiness and sibilance hold up better in the narrow phone frequency band (300Hz–3.4kHz).
The current Cartesia voice (`71a7ad14-091c-4e8e-a314-022ece01c121`) hasn't been evaluated for
phone quality.

**Fix:** Test multiple Cartesia voices over an actual phone call and pick the one that sounds
clearest after the 8kHz mulaw round-trip. Prioritize voices with good mid-range presence.

**Impact:** Better perceived voice quality with no latency cost.

### 14. Apply phone-band EQ and dynamic compression

PSTN only preserves 300Hz–3.4kHz. Frequencies outside this range are wasted bandwidth that gets
discarded by the codec. Applying a bandpass EQ to boost the useful range and light dynamic
compression (to keep volume consistent) before mulaw encoding maximizes clarity within the
codec's constraints.

**Fix:** Add an audio processing stage (e.g., using scipy or a lightweight DSP library) that
applies bandpass filtering and compression to TTS output before it reaches the Twilio serializer.

**Impact:** Measurable clarity improvement. Moderate implementation effort.

## Next — Audio intelligibility

After Phase 1 fixes, the bot responds and the latency is improving, but the caller **cannot
understand what the bot is saying**. The 3x gain boost was not sufficient — the problem is
the voice itself not surviving the 8kHz mulaw codec.

**Priority order:**
1. **Voice selection (item 13)** — Test Cartesia voices over real phone calls. Deeper, clearer
   voices with strong mid-range (300Hz–3.4kHz) presence survive mulaw best. Zero code change,
   potentially huge improvement.
2. **Phone-band EQ + compression (item 14)** — Bandpass filter to boost the useful frequency
   range and compress dynamics before mulaw encoding. Moderate effort.
3. **Consider higher gain** — Current 3x may not be enough. Test 4-5x with clipping monitoring.
4. **WebRTC for dev/testing** — Bypass 8kHz mulaw entirely for faster iteration on voice quality.

## Architecture considerations

### Switching telephony providers won't improve audio quality

The 8kHz mulaw limitation is the PSTN standard (G.711 codec), not Twilio-specific. Twilio, Telnyx,
Vonage, Plivo, and SignalWire all hit the same ceiling for standard phone calls.

**HD Voice (VoLTE)** supports 16kHz wideband (AMR-WB) between compatible devices. Some providers
like Telnyx advertise wideband codec passthrough in their streaming APIs. However, this only works
when both the caller's carrier AND the receiving side negotiate a wideband codec — unreliable in
practice and impossible to guarantee for arbitrary callers.

For production phone-to-phone, the quality ceiling is the phone network itself. The opportunity is
maximizing what 8kHz allows (volume, voice selection, EQ, compression).

### WebRTC instead of PSTN for development/testing

For development and demo purposes, using Pipecat's WebRTC transport with a browser client would:
- Eliminate the 8kHz mulaw quality bottleneck (use 16-48kHz opus)
- Remove the ~8s Twilio WebSocket handshake delay
- Remove dependency on Twilio (cost savings)
- Enable faster iteration on audio quality

Twilio PSTN can be kept for production phone calls while using WebRTC for testing.

### GPU on Modal for local STT

Running a local Whisper model on a Modal GPU container would NOT improve latency for real-time
voice. Whisper is a batch STT model — it processes complete audio segments, not streaming audio.
You'd need to buffer seconds of speech before transcribing, adding significant latency compared
to Deepgram's streaming API which returns interim results in real-time.

Deepgram is the right choice for streaming telephony STT.
