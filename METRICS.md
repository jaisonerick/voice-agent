# Voice Agent — Call Metrics History

Tracking key metrics across calls to measure improvement over time.

## Call 1 — 2026-04-10 (baseline, before fixes)

**Call ID:** (from initial instrumentation session, pre-commit)
**Duration:** ~70s
**Issues:** Bot stopped responding mid-call (VAD broken), 13s cold start

| Metric | Value | Notes |
|--------|-------|-------|
| WebSocket handshake | 8.0s | Cold start |
| Silero VAD load | 0.16s | Per-call load |
| Smart Turn load | 0.18s | Per-call load |
| Deepgram connect | 0.39s | |
| Cartesia connect | 0.20s | |
| OpenAI LLM TTFB | 1.70s | Cold TCP+TLS |
| **Time to first audio** | **~10.8s** | Sequential init |
| Input audio max RMS | 0.1069 | Below min_volume=0.4 |
| VAD detection | **Broken** | min_volume gate too high |
| Turn stop latency | N/A | Bot never responded reliably |
| LLM response length | 29 words (Turn 2) | Too verbose for voice |
| AudioCapture coverage | 8s of 70s call | Instrumentation bug |
| Log duplicates | 4x per event | 4 FrameLoggers recording system frames |

## Call 2 — 2026-04-10 (after Phase 1 fixes)

**Call ID:** CAe042baf98a3a30ba35c8eb3dcea32b8f
**Duration:** ~51s (4 turns of conversation)
**Fixes applied:** min_volume removed, Pause 120s, prompt tightened, max_tokens=150, log dedup, 3x gain

| Metric | Value | Notes |
|--------|-------|-------|
| WebSocket handshake | 0.04s | Warm container |
| Pipeline runner start | +0.297s | |
| Client connected | +0.307s | |
| LLM TTFB (greeting) | 0.6s | Warm connection |
| TTS start (greeting) | +2.493s | |
| **Time to first audio** | **2.6s** | Down from 10.8s (warm container) |
| Input audio max RMS | 0.1558 | Higher than call 1, VAD now works |
| Input audio mean RMS | 0.0277 | |
| VAD detection | **Working** | Speech start/stop firing correctly |
| Turn stop latency (single segment) | 0.1s | Turn 2: clean utterance |
| Turn stop latency (multi-segment) | **5.0–6.3s** | Turns 3-4: user_turn_stop_timeout=5.0 |
| LLM + TTS response latency | ~1.3s | user_stopped_speaking → bot_started_speaking |
| LLM response lengths | 10, 17, 13, 8 words | Prompt fix working |
| Audio intelligibility | **Unintelligible** | Caller said "I didn't get it" |
| AudioCapture coverage | 12.9s of 51s call | Slightly better, still broken |
| Log duplicates | 1x per event | Fixed |

### Timeline (key events)

```
+0.000s  bot_entry
+0.040s  websocket_parsed
+0.307s  client_connected
+2.636s  bot_started_speaking (greeting)          ← 2.3s after connect
+6.193s  bot_stopped_speaking

+9.181s  user: "Hey, Can you tell me a joke?"
+10.831s user_stopped_speaking                    ← 0.1s after VAD stop (fast)
+12.155s bot_started_speaking                     ← 1.3s response latency
+16.476s bot_stopped_speaking

+20.594s user: "I didn't get it. Try again."
+27.456s user_stopped_speaking                    ← 6.3s after VAD stop (timeout!)
+28.740s bot_started_speaking                     ← 1.3s response latency
+33.098s bot_stopped_speaking

+36.312s user: "Okay. I'm gonna hang up now. Bye."
+43.493s user_stopped_speaking                    ← 5.0s after VAD stop (timeout!)
+44.390s bot_started_speaking
+47.030s bot_stopped_speaking
+51.038s client_disconnected
```

### LLM Responses

1. "Hello! This is Claudinho. How can I help you today?"
2. "Sure! Why did the scarecrow win an award? Because he was outstanding in his field!"
3. "No problem! Why don't scientists trust atoms? Because they make up everything!"
4. "Alright! Take care and have a great day!"

### Key findings

- **VAD fix confirmed working** — speech detection functional, max RMS 0.1558
- **user_turn_stop_timeout=5.0 is the latency bottleneck** — NOT Smart Turn. The aggregator
  waits 5s with no turn strategies configured. Fix: reduce to 0.8s.
- **Audio unintelligible** — 3x gain insufficient. Voice doesn't survive 8kHz mulaw.
  Need voice selection + EQ.
- **LLM + TTS pipeline is fast** — 1.3s from turn end to bot audio is acceptable.

## Call 3 — 2026-04-10 (user_turn_stop_timeout=0.8s — broken)

**Call ID:** CAa38a1c9af9653f24099bc4d3887dc961
**Duration:** ~28s (1 turn — bot never responded after greeting)
**Fixes applied:** user_turn_stop_timeout reduced to 0.8s

| Metric | Value | Notes |
|--------|-------|-------|
| **Time to first audio** | **5.9s** | Slower than call 2 (LLM TTFB regression) |
| VAD detection | **Not firing** | No VAD events in logs |
| Turn stop mechanism | 0.8s timeout only | No stop strategy configured |
| Turn chattering | **3 start/stop cycles in 3s** | Timeout too aggressive |
| Bot response after user speech | **Never** | Pipeline stuck after interruption cycle |

### What went wrong

The 0.8s timeout was the ONLY turn-end mechanism. STT interims arrive every ~1.1s, so the timeout
fired between every interim, chopping "Hello. Here is Jason. What's your..." into 3 micro-turns:

```
+10.526s  user_started (STT: "Hello.")
+11.328s  user_stopped (0.8s timeout)  → LLM starts
+11.644s  user_started (STT: "Hello. Here is Dry")  → interrupts LLM
+12.686s  user_stopped (0.8s timeout)  → LLM starts
+12.951s  user_started (STT: "Hello. Here is Jason. What's your")  → interrupts LLM
+13.753s  user_stopped (0.8s timeout)  → LLM should start... but never responds
+27.609s  client_disconnected (user hung up after 14s of silence)
```

## Call 4 — 2026-04-10 (SpeechTimeoutUserTurnStopStrategy)

**Call ID:** CA321da4a2e9dd5ad56f36133ff0a3aad6
**Duration:** ~45s (5 turns of conversation)
**Fixes applied:** SpeechTimeoutUserTurnStopStrategy(user_speech_timeout=1.0), user_turn_stop_timeout=3.0

| Metric | Value | Notes |
|--------|-------|-------|
| WebSocket handshake | 0.045s | Warm container |
| Client connected | +0.436s | |
| LLM TTFB (greeting) | 2.2s | Slower than call 2 |
| **Time to first audio** | **4.4s** | client_connected → bot_started_speaking |
| Input audio max RMS | 0.1537 | Consistent with call 2 |
| VAD detection | **Working** | vad_speech_start/stop firing correctly |
| Turn stop latency | **1.0–1.1s** | vad_speech_stop → user_stopped_speaking |
| LLM + TTS response latency | **~1.0s** | user_stopped_speaking → bot_started_speaking |
| **End-to-end response time** | **~2.0s** | vad_speech_stop → bot_started_speaking |
| LLM response lengths | 8, 13, 17, 10, 4 words | Good brevity |
| Audio intelligibility | **Conversational** | Caller had full 5-turn conversation |
| AudioCapture coverage | 15.5s of 45s call | Still partial |

### Timeline (key events)

```
+0.000s  bot_entry
+0.045s  websocket_parsed
+0.436s  client_connected
+4.378s  bot_started_speaking (greeting)          ← 3.9s after connect
+5.950s  bot_stopped_speaking

+9.749s  user: "Hello. This is Jason. What's your name?"
+11.022s vad_speech_stop
+11.096s stt_final
+12.110s user_stopped_speaking                    ← 1.1s after VAD stop
+13.080s bot_started_speaking                     ← 1.0s response latency
+17.736s bot_stopped_speaking

+20.430s user: "Can you tell me a joke?"
+21.123s vad_speech_stop
+21.217s stt_final
+22.154s user_stopped_speaking                    ← 1.0s after VAD stop
+23.274s bot_started_speaking                     ← 1.1s response latency
+29.078s bot_stopped_speaking

+34.078s user: "God, that is a funny joke."
+34.767s vad_speech_stop
+34.878s stt_final
+35.771s user_stopped_speaking                    ← 1.0s after VAD stop
+36.464s bot_started_speaking                     ← 0.7s response latency
+37.290s bot_stopped_speaking

+37.284s user: "But" (interrupted bot)
+38.293s user_stopped_speaking
+39.303s bot_started_speaking                     ← 1.0s response latency
+40.222s bot_stopped_speaking
+45.394s client_disconnected
```

### LLM Responses

1. "Hello! How can I help you today?"
2. "I'm Claudinho, an AI voice assistant. How can I assist you, Jason?"
3. "Sure! Why did the scarecrow win an award? Because he was outstanding in his field!"
4. "I'm glad you liked it! Want to hear another one?"
5. "What's on your mind?"

### Key findings

- **Turn detection working correctly** — SpeechTimeoutUserTurnStopStrategy uses VAD silence +
  finalized transcript + 1.0s speech timeout. Consistent 1.0-1.1s from VAD stop to user_stopped.
- **End-to-end response time ~2.0s** — from user finishing speech to bot starting response.
  Down from 6.3s (call 2) and infinite (call 3).
- **Interruption handling works** — Turn 4 was triggered by "But" while bot was still finishing
  Turn 4's response. Bot correctly stopped and responded to the interruption.
- **Greeting latency regressed** — 4.4s vs 2.6s in call 2. LLM TTFB was 2.2s vs 0.6s.
  Likely OpenAI connection not fully warm.
- **Audio quality improved enough for conversation** — user managed 5 turns without "I didn't get it".
  Still room for improvement via voice selection and EQ.

## Metrics Comparison

| Metric | Call 1 | Call 2 | Call 3 | Call 4 |
|--------|--------|--------|--------|--------|
| Time to first audio | ~10.8s | 2.6s | 5.9s | 4.4s |
| VAD working | No | Yes | No | Yes |
| Turn stop latency | N/A | 0.1–6.3s | Broken | **1.0–1.1s** |
| E2E response time | N/A | 1.3–7.6s | Never | **~2.0s** |
| Conversation possible | No | Partial | No | **Yes** |
| Turns completed | 0 | 4 | 0 | **5** |
| Audio intelligible | N/A | No | N/A | **Yes (enough)** |
