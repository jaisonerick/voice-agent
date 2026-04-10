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
