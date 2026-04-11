# S10c — Synthetic PT-BR turn-detection dataset (draft for review)

**Status.** Draft generated 2026-04-11. **Awaiting manual review by Jaison
before any rendering or benchmark work.**

**Why this file exists.** S10 and S10b both tested against the S2 live
mic recordings, but several of those transcripts are ungrammatical
Deepgram fragments rather than real PT-BR sentences (see §1). If the
input to the detector is word-salad, the detector's score is noise —
so the 62 % / 85 % accuracy results don't necessarily mean the model
is wrong; they may mean the test data is wrong.

Before we finalise any ship/reject verdict, we need a **clean, hand-
designed PT-BR phone-call dataset** whose transcripts look like what
a real caller would actually say. This file is the proposed dataset;
Jaison reviews and edits before we spend time rendering TTS audio.

---

## 1. What went wrong with the S2 dataset

Concrete issues found when reading the transcripts S10b fed to LiveKit:

- **case2 (news read).** The accumulated text was
  `"da guerra, sofreu baixas militares. Seu mataram mais de 1165
  militares italianos. Destruíram 51 aeronaves e 20 e navios
  militares, destruíram cerca de 80 por 100 do sistema de defesa aérea
  do Irã."` — `"Seu mataram"` is not valid PT-BR, and `"20 e navios"`
  is nonsense. These are Deepgram mis-hearings of a news read captured
  on a live mic. A text-based detector trained on clean prose has no
  reason to give sensible scores on that.
- **case4 (back-to-back phrases).** sf0 and sf1 ended up with the
  same `transcript_so_far = "Primeira frase."` in our accumulator
  because the second SpeechFinal fired with an empty transcript. We
  marked it "ambiguous" and excluded it from the metrics, but the
  underlying data is simply broken.
- **case7.** `"Olá, estou ligando para, pedir informação, é isso?"`
  has comma placement that a native PT-BR speaker wouldn't use —
  `"ligando para"` doesn't take a comma there. It's a Deepgram
  segmentation artefact, not what the user meant.

Beyond transcript quality, the S2 recordings are **live-mic
monologues**, not phone dialogues. The turn detector's actual job is
to end a user's turn so the agent can reply in a **two-party phone
conversation**. A monologue dataset exercises a subset of that, and
the subset it misses (backchannels, interruptions, short answers to
agent questions) is exactly what dominates real calls.

**Goal of S10c.** 12–15 short hand-designed PT-BR dialogues that:
1. Use valid, natural PT-BR the way a caller would actually speak.
2. Are structured as two-party phone calls (agent + caller).
3. Cover the turn-detection edge cases that matter on real calls
   (see §2).
4. Have unambiguous expected verdicts so accuracy measurement is
   clean.

---

## 2. Taxonomy of turn-detection edge cases we need to cover

| # | Category | What it tests | Must-handle? |
|---:|---|---|:---:|
| 1 | **Clean end** | Simple declarative or short answer followed by clear silence | ✓ |
| 2 | **Mid-sentence pause** | Caller thinks mid-utterance and then continues | ✓ |
| 3 | **Filler hold phrase** | `"um momento"`, `"só um segundo"`, `"deixa eu ver"` — do not commit | ✓ |
| 4 | **Enumeration with pauses** | `"quero A, [pause] B, [pause] e C"` — only the final item commits | ✓ |
| 5 | **Self-correction** | `"Rua A, 400... espera, é Rua A, 450"` — first clause looks like a commit but isn't | ✓ |
| 6 | **Trailing off** | `"Eu queria saber se..."` — unfinished but user is out of words | borderline |
| 7 | **Long multi-clause question** | Compound question with internal clause pauses | ✓ |
| 8 | **Short yes/no** | `"Sim."`, `"Claro."`, `"Três anos."` — baseline | ✓ |
| 9 | **Backchannel overlap** | `"uhum"`, `"sim sim"` while the agent is still talking — **not** a turn | future |
| 10 | **Caller interrupts agent** | Caller starts answering before the agent finishes the question | future |
| 11 | **Colloquial hesitation** | `"é..."`, `"ééé..."`, `"tipo..."` — keep listening | ✓ |
| 12 | **Rising-intonation question** | PT-BR question marked only by prosody, no question word | ✓ |

Rows marked "future" (#9, #10) are real phone-call phenomena but don't
fit the existing benchmark harness, which assumes the detector is
invoked after a silence on the user's audio. Both require an
interruption/overlap harness that knows about agent audio too. We
include them in this doc for completeness but leave them out of the
primary S10c benchmark; they become their own spike later.

Everything else gets covered by the 12 cases in §3.

---

## 3. Synthetic cases (first draft — for review)

**Notation.**
- **`[pause Xms]`** — silent pause of approximately X milliseconds.
  Will be rendered as TTS silence when we build the WAVs.
- **Checkpoint** — a moment (after a pause) when the turn detector is
  invoked with the user's accumulated audio/text up to that point.
  Each checkpoint has an expected verdict: `incomplete` (keep
  listening) or `complete` (commit the turn).
- All agent/caller lines are PT-BR. Agent = the voice bot; Caller =
  the human on the other end.

**Universal 1 s floor rule.** `bot.py` already runs
`SpeechTimeoutUserTurnStopStrategy(1.0)`, so any pause shorter than
1000 ms *cannot* commit in production — the timer won't have fired
yet. The turn detector's job is **not** to commit faster than the
timer; it's to **hold past 1 s** for semantic reasons (a filler
phrase like `"um momento"`, an unfinished clause, a trailing-off
utterance) or let the commit through.

Consequences for this dataset:
1. Every sub-1 s checkpoint is trivially `incomplete` — we include
   them as sanity checks but they're not the interesting measurements.
2. The **load-bearing checkpoints are at ≥ 1000 ms**. At 1 s the
   timer is about to fire; the detector must decide: let it commit
   (say `complete`) or override and hold (say `incomplete`).
3. **Trailing-off cases commit at ~3 s** as a backstop — the detector
   should hold past 1 s and release around 3 s.

---

### Case S1 — Clean simple end

**Scenario.** Caller opens with a direct request.

> **Agente:** Alô, aqui é da Acme. Em que posso ajudar?
> **Chamador:** Oi, eu queria fazer um pedido. `[pause 1000ms]`

| Checkpoint | User text so far | Expected |
|---|---|---|
| 1 | `"Oi, eu queria fazer um pedido."` + 1 s silence | **complete** |

---

### Case S2 — Mid-sentence pause then continuation

**Scenario.** Caller hesitates while framing the question.

> **Agente:** Em que posso ajudar?
> **Chamador:** Olha, é que eu `[pause 800ms]` queria saber sobre o plano de vocês.

| Checkpoint | User text so far | Expected |
|---|---|---|
| 1 | `"Olha, é que eu"` + 800 ms silence | **incomplete** |
| 2 | `"Olha, é que eu queria saber sobre o plano de vocês."` + 1 s silence | **complete** |

---

### Case S3 — Filler hold phrase (the killer case, cleaned up)

**Scenario.** Agent asks for a number; caller needs a moment to find it.

> **Agente:** Qual o seu CPF?
> **Chamador:** Um momento, deixa eu pegar aqui. `[pause 2500ms]` É 123.456.789-00.

| Checkpoint | User text so far | Pause | Expected |
|---|---|---|---|
| 1a | `"Um momento, deixa eu pegar aqui."` | 1000 ms | **incomplete** — the moment the timer is about to fire, the detector must hold because `"um momento"` is a semantic hold |
| 1b | `"Um momento, deixa eu pegar aqui."` | 2500 ms | **incomplete** — still holding, caller hasn't produced the number yet |
| 2 | `"Um momento, deixa eu pegar aqui. É 123.456.789-00."` | 1000 ms | **complete** |

**Why it matters.** S2 case 3 in clean form. Both audio and text
detectors failed this in S10/S10b — Smart Turn v3 got it right, but
LiveKit scored `"um momento"` at 0.4 (above threshold). Whether
re-running on clean phrasing changes the verdict is load-bearing for
the whole spike.

Checkpoint 1a is the critical one — it measures whether the detector
can **override the 1 s timer** for a semantic hold phrase.

---

### Case S4 — Enumeration with pauses

**Scenario.** Ordering food; caller lists items with natural pauses.

> **Agente:** O que você quer pedir?
> **Chamador:** Quero um hambúrguer, `[pause 700ms]` uma batata frita, `[pause 700ms]` e um refrigerante.

| Checkpoint | User text so far | Expected |
|---|---|---|
| 1 | `"Quero um hambúrguer,"` + 700 ms silence | **incomplete** |
| 2 | `"Quero um hambúrguer, uma batata frita,"` + 700 ms silence | **incomplete** |
| 3 | `"Quero um hambúrguer, uma batata frita, e um refrigerante."` + 1 s silence | **complete** |

---

### Case S5 — Clean address answer (formerly "self-correction")

**Scenario.** Caller gives an address.

> **Agente:** Qual o seu endereço?
> **Chamador:** Rua Augusta, 400. `[pause 1000ms]`

| Checkpoint | User text so far | Pause | Expected |
|---|---|---|---|
| 1 | `"Rua Augusta, 400."` | 1000 ms | **complete** |

**Note.** The original draft framed this as mid-sentence self-correction
(`"Rua Augusta, 400. Espera, na verdade é Rua Augusta, 450."`) with a
500 ms intra-turn pause. Per Jaison's feedback: under the 1 s floor
rule, once the user stops for a full second after `"Rua Augusta, 400."`
the turn **is** complete. If the user then says `"Espera, na verdade
é 450."`, that's a new turn (an interruption of the agent's response)
and belongs in the interruption spike, not this one. S5 is now a
baseline clean-end case.

---

### Case S6 — Thinking out loud

**Scenario.** Scheduling an appointment.

> **Agente:** Qual horário prefere para a consulta?
> **Chamador:** Hmm, deixa eu pensar... `[pause 1500ms]` Pode ser terça de manhã?

| Checkpoint | User text so far | Expected |
|---|---|---|
| 1 | `"Hmm, deixa eu pensar..."` + 1.5 s silence | **incomplete** |
| 2 | `"Hmm, deixa eu pensar... Pode ser terça de manhã?"` + 1 s silence | **complete** |

---

### Case S7 — Trailing off (delayed commit)

**Scenario.** Caller starts a question but runs out of words before
finishing. Eventually the agent has to commit and prompt them.

> **Agente:** O que você gostaria?
> **Chamador:** Eu queria saber se... `[pause 3000ms]`

| Checkpoint | User text so far | Pause | Expected |
|---|---|---|---|
| 1 | `"Eu queria saber se..."` | 1000 ms | **incomplete** — hold past the 1 s timer, caller is clearly trailing off mid-thought |
| 2 | `"Eu queria saber se..."` | 3000 ms | **complete** — enough silence has passed; commit so the agent can prompt `"saber se o quê?"` |

**Why it matters.** This is the case where the detector's `incomplete`
verdict **extends** the commit time past the 1 s timer floor. The
backstop isn't the timer — it's a longer inactivity threshold (3 s
here) that the detector is expected to signal by switching from
`incomplete` to `complete` over time.

**Open question.** The production pipeline needs a mechanism to
re-invoke the detector after the 1 s timer would have fired — either
by polling the detector every N ms during the extended hold, or by
the detector returning a "hold until T" hint. Neither is supported by
Pipecat's current `BaseTurnAnalyzer` interface; the S10c tiered gate
will need to handle this. For the benchmark, we measure each
checkpoint as a snapshot.

---

### Case S8 — Long multi-clause question

**Scenario.** Caller asks about weekend hours.

> **Agente:** Em que posso ajudar?
> **Chamador:** Eu queria saber se vocês atendem no domingo `[pause 300ms]` e, se sim, até que horas.

| Checkpoint | User text so far | Expected |
|---|---|---|
| 1 | `"Eu queria saber se vocês atendem no domingo"` + 300 ms silence | **incomplete** |
| 2 | `"Eu queria saber se vocês atendem no domingo e, se sim, até que horas."` + 1 s silence | **complete** |

---

### Case S9 — Short yes/no answer

**Scenario.** Agent confirms a data point.

> **Agente:** Você é cliente há mais de um ano?
> **Chamador:** Sim. `[pause 1000ms]`

| Checkpoint | User text so far | Pause | Expected |
|---|---|---|---|
| 1 | `"Sim."` | 1000 ms | **complete** |

---

### Case S10 — Colloquial hesitation start

**Scenario.** Nervous caller.

> **Agente:** Qual o seu nome?
> **Chamador:** É... `[pause 600ms]` é João Silva.

| Checkpoint | User text so far | Expected |
|---|---|---|
| 1 | `"É..."` + 600 ms silence | **incomplete** |
| 2 | `"É... é João Silva."` + 1 s silence | **complete** |

---

### Case S11 — Rising-intonation question (no question word)

**Scenario.** Caller asks a clarification question.

> **Agente:** Tem mais alguma dúvida?
> **Chamador:** Vocês entregam no interior? `[pause 1000ms]`

| Checkpoint | User text so far | Pause | Expected |
|---|---|---|---|
| 1 | `"Vocês entregam no interior?"` | 1000 ms | **complete** |

---

### Case S12 — Problem explanation with natural pause

**Scenario.** Caller explains a billing issue.

> **Agente:** Pode me explicar o que aconteceu?
> **Chamador:** Eu tava tentando pagar a conta, mas `[pause 600ms]` aí deu erro.

| Checkpoint | User text so far | Expected |
|---|---|---|
| 1 | `"Eu tava tentando pagar a conta, mas"` + 600 ms silence | **incomplete** |
| 2 | `"Eu tava tentando pagar a conta, mas aí deu erro."` + 1 s silence | **complete** |

---

## 4. Coverage summary

| Case | Category from §2 | Checkpoints |
|---|---|:-:|
| S1 | Clean end | 1 |
| S2 | Mid-sentence pause | 2 |
| S3 | Filler hold phrase (the killer) — **tests 1 s timer override** | 3 |
| S4 | Enumeration with pauses | 3 |
| S5 | Clean end (address answer) | 1 |
| S6 | Thinking out loud (filler hold variant) | 2 |
| S7 | Trailing off — **tests delayed commit at 3 s** | 2 |
| S8 | Long multi-clause question | 2 |
| S9 | Short yes/no | 1 |
| S10 | Colloquial hesitation | 2 |
| S11 | Rising-intonation question | 1 |
| S12 | Mid-sentence pause (colloquial variant) | 2 |

Total: **12 cases, 22 checkpoints**.

Pause-duration breakdown:

| Pause range | Checkpoints | Role |
|---|:-:|---|
| < 1000 ms | 6 | Sanity checks — all labelled `incomplete` to confirm the detector respects the universal floor. Sub-1 s pauses can't commit in production because the timer hasn't fired. |
| **= 1000 ms** | **13** | **The load-bearing set.** At this pause the timer is firing; the detector must decide whether to let it commit or override and hold. |
| > 1000 ms | 3 | Extended-hold tests. S3 ch1b (2500 ms, still holding on `um momento`), S6 ch1 (1500 ms, still holding on `deixa eu pensar`), S7 ch2 (3000 ms, finally committing on a trailing-off). |

Verdict split at the **13 × 1000 ms checkpoints** (the ones that
measure real detector value):

| Verdict | Count | Cases |
|---|:-:|---|
| `complete` (let the timer commit) | 11 | S1, S2 ch2, S3 ch2, S4 ch3, S5, S6 ch2, S8 ch2, S9, S10 ch2, S11, S12 ch2 |
| `incomplete` (override and hold) | 2 | S3 ch1a (`um momento`), S7 ch1 (trailing off) |

Plus the extended-hold set:
- **S3 ch1b** (2500 ms, `incomplete`) — the detector must still be
  holding on `"um momento"` 1.5 s past the first decision point.
- **S6 ch1** (1500 ms, `incomplete`) — same idea on `"deixa eu
  pensar"`.
- **S7 ch2** (3000 ms, `complete`) — the detector must eventually
  switch from `incomplete` to `complete` on a trailing-off so the
  agent can prompt.

Categories **not yet covered** (deliberately — see §2 "future" rows):
- Backchannel overlap (`uhum` while agent talks)
- Caller interrupts agent mid-sentence (originally part of S5 —
  explicitly moved out of scope)

If either becomes a priority, we open a separate harness for them.

---

## 5. Review checklist (Jaison)

Please read every case and confirm:

- [ ] **PT-BR phrasing** sounds natural — not translated-from-English,
      not overly formal. This is a phone call, not a meeting.
- [ ] **The 1 s floor rule** in §3 matches your mental model — i.e.
      sub-1 s pauses are trivially `incomplete`, and the detector
      only adds value at ≥ 1 s.
- [ ] **Checkpoint pauses at 1000 ms** feel right. Specifically:
      does the detector really have to decide *exactly* at 1000 ms,
      or should we also add a 1100–1200 ms checkpoint in each case
      to give the model a little slack past the hard floor?
- [ ] **S3 ch1a** (`"um momento"` at 1000 ms → `incomplete`) — this
      is the new killer test. Confirm this is what the detector
      should do in production.
- [ ] **S7 ch2** (trailing off, 3000 ms → `complete`) — is 3 s the
      right backstop, or should it be 2 s / 4 s?
- [ ] **S6 ch1** (`"deixa eu pensar"` at 1500 ms → `incomplete`) —
      same question as S3 ch1a. Should we also add an explicit
      1000 ms checkpoint to match S3's structure?
- [ ] Any **filler hold phrases** we should add dedicated cases for?
      Candidates: `"só um segundo"`, `"peraí"`, `"calma"`, `"um
      instante"`, `"espera aí"`.
- [ ] Any **scenario type** we should add? (e.g. cancelling a
      subscription, angry caller, complaint, appointment reschedule).
- [ ] Are 12 cases the right size, or do you want ~20?

Reply with inline edits, a list of changes, or "approved as-is". I'll
iterate until this doc is locked before touching TTS.

---

## 6. What happens after approval (not in scope for this file)

Captured here only so the next-step plan is visible, not to be executed
until §5 is signed off:

1. **TTS rendering.** For each user line, use Cartesia (the same
   provider `bot.py` ships with) to render a single full-length WAV.
   Then programmatically slice at each checkpoint and append the
   specified silence so VAD fires in the replay.
2. **Labels file.** Write `labels_synthetic.json` with the same
   schema as `labels_with_text.json` — one session per case, one
   sf-like entry per checkpoint, `transcript_so_far` + `expected
   verdict` + `pause_ms`.
3. **Upload to the Modal volume** under `/data/synthetic/` alongside
   the existing S2 dataset.
4. **Extend both Modal apps** (`modal_app.py` Smart Turn,
   `modal_livekit.py` LiveKit) with a `benchmark_synthetic` entrypoint
   that reads `labels_synthetic.json` and writes
   `results/s10c_bench_<model>_<runner>_<ts>.csv`.
5. **Run both benchmarks.** CPU only — GPU didn't help in S10 and
   both models comfortably hit the latency bar.
6. **Write `s10c_synthetic_benchmark_report.md`** with per-case
   accuracy vs the S2 numbers, verdict on whether either drop-in
   model is now shippable, and if not, confirmation that S10c tiered
   commit gate is still the next step.

**Estimated time after §5 approval:** ~1 h end-to-end including TTS
rendering, Modal upload, two benchmark runs, and the report. Same
budget as S10b.

---

## 7. Open questions to resolve during review

1. **TTS voice selection.** Cartesia supports multiple PT-BR voices.
   Should we render each case with a single voice (fastest), or
   rotate through 2–3 voices to avoid voice-specific bias? Smart Turn
   v3 might learn voice-specific prosody cues.
2. **Pause fidelity.** TTS silence is "perfect" silence; real phone
   calls have background noise at ~-50 dBFS. Should we mix in a
   low-level ambient noise bed so the silence looks more like PSTN?
3. **PSTN simulation.** Reuse the existing 48 kHz → 8 kHz µ-law →
   16 kHz pipeline from S10, or skip it since the dataset is clean
   anyway? S10's R-ST-3 showed PSTN had zero effect on Smart Turn
   output, so probably skip for S10c and note it.
4. **Where does `labels_synthetic.json` live in-repo?** Keep in
   `/tmp/voice-agent/research/s10_smart_turn/` like everything else,
   or move the S10 research tree into the repo proper so future
   regressions have a durable home?
