# Voice Agent — Notas da reconstrução

**Data:** 2026-04-11 (última atualização: 2026-04-12)
**Working dir:** `/Users/jaisonerick/code/jaisonerick/voice-agent`

## Estado atual

### Arquitetura
Cascade pipeline Pipecat rodando em dois transportes a partir do **mesmo `bot.py`**:
- **SmallWebRTC** (navegador) — `uv run bot.py`
- **Twilio Media Streams** (telefone) — `uv run bot.py -t twilio -x <public-host>`

Roteamento entre transportes é feito via `pipecat.runner.utils.create_transport()`
com um `transport_params` dict. Zero código custom de transporte — tudo padrão do Pipecat.

### Stack de serviços
| Camada | Serviço | Config |
|---|---|---|
| STT | Deepgram `nova-3-general` | `language="pt-BR"`, `endpointing=300`, `smart_format=True` |
| LLM | OpenAI `gpt-4.1` | `max_completion_tokens=200`, persona de vendas, cap de 25 palavras |
| TTS | ElevenLabs `eleven_flash_v2_5` | voice `IKne3meq5aSn9XLyUdCD`, `Language.PT`, stability 0.5 / similarity_boost 0.75 / style 0.0 / speaker_boost on |
| VAD | Silero | default |
| Turn detection | Smart Turn v3 (via default) | default Pipecat, `user_turn_stop_timeout=5.0` (default) |

**Transporte em uso:** Twilio Media Streams via `+55 11 2106 9333` → Modal.
Env vars opcionais: `DEEPGRAM_MODEL`, `ELEVENLABS_VOICE_ID`, `ELEVENLABS_MODEL`.
Prompt inclui bloco "PRONÚNCIA E SIGLAS" que instrui o LLM a nunca pronunciar
NFS-e, API, SaaS — sempre por extenso (nota fiscal eletrônica, WhatsApp oficial, etc).

### Layout
```
voice-agent/
├── server/
│   ├── bot.py               # pipeline + persona + handlers
│   ├── instrumentation.py   # CallMetrics, CallEventObserver, AudioCapture
│   ├── modal_app.py         # deploy Modal (FastAPI ASGI + /POST + /ws)
│   ├── pyproject.toml       # pipecat-ai[cartesia,deepgram,elevenlabs,openai,runner,silero,webrtc]
│   ├── .env                 # keys (não comitar)
│   └── .python-version      # 3.13
├── archive/                 # código antigo (bot.py/instrumentation.py/modal_app.py/PLAN.md/...)
├── NOTES.md                 # este arquivo
└── README.md                # gerado pelo pipecat CLI
```

### Deploys
- **Modal** — `voice-agent` app, `web` function, URL `https://jaisonerick--voice-agent-web.modal.run/`.
  Estado: **stopped** (desligado após sessão de testes 2026-04-11). Secret `voice-agent-secrets`
  já tem `DEEPGRAM_API_KEY`, `CARTESIA_API_KEY`, `OPENAI_API_KEY`, `TWILIO_ACCOUNT_SID`,
  `TWILIO_AUTH_TOKEN`, `ELEVEN_LABS_KEY`. Redeploy: `cd server && uv run --with modal modal deploy modal_app.py`.
- **Local** — não está rodando. Usar cloudflared se precisar:
  `cloudflared tunnel --url http://localhost:7860` + `uv run bot.py -t twilio -x <url>`.

### Números Twilio
- `+55 11 2106 9333` → webhook em `https://jaisonerick--voice-agent-web.modal.run/` (Modal; stopped)
- `+1 628 210 8135` → sem webhook configurado
- `+1 662 481 4439` → sem webhook

### Instrumentação por chamada
Cada chamada grava em `/tmp/voice-agent/calls/<YYYYMMDDTHHMMSS>_<uuid8>/`:
- `caller.wav` — áudio do chamador
- `bot.wav` — áudio do bot

E imprime no log um `CALL SUMMARY` com:
- Timeline de eventos (`bot_entry`, `client_connected`, `user_started_speaking`,
  `stt_final: <texto>`, `llm_response_start/end`, `bot_started/stopped_speaking`,
  `client_disconnected`) com offsets em segundos
- Estatísticas de RMS do áudio de entrada
- Texto completo de cada turno do LLM

Implementado com **`BaseObserver`** do Pipecat (não processor) — vê todos os frames
sem precisar estar posicionado no pipeline. Dedupe por `frame.id` (UUID), filtro
`DOWNSTREAM`, janela de dedupe de 2048 frames.

**No Modal:** `caller.wav` e `bot.wav` são escritos no filesystem efêmero do container
e se perdem no scaledown. O `CALL SUMMARY` fica nos logs: `modal app logs voice-agent --tail 1500`.

---

## Sessão de otimização 2026-04-11 (A/B testing de componentes)

### Objetivo
Testar substituição de STT/TTS pra melhorar qualidade percebida em chamadas pt-BR.

### Testes realizados (ordem cronológica)

#### 1. Cartesia → ElevenLabs (TTS)
Substituímos Cartesia por ElevenLabs `eleven_turbo_v2_5`, voice `IKne3meq5aSn9XLyUdCD`
(mesma do claude-telegram-bot no rpi-home). Validado em chamada local (cloudflared)
e no Modal.

**Resultado — latência TTS first-audio:**
| Deploy | TTS TTFB |
|---|---|
| Local (cloudflared) | ~420ms |
| Modal (us-east) | ~224ms |

Modal ganha ~200ms: mesma região AWS que ElevenLabs.

#### 2. Persona de teste: SDR da ClinicFlow
Criamos cenário de venda de SaaS odontológico pra testar conversações reais.
System prompt com playbook de vendas, facts do produto, objeções tipadas.
Bot (Bruno) recebeu informações do produto; caller (Jaison) recebeu roteiro
separado de perguntas. Testou turn-taking, argumentação, interrupção, números.

#### 3. Modelos ElevenLabs testados

| Modelo | Resultado | Latência avg | Problema |
|---|---|---|---|
| `eleven_turbo_v2_5` | ✅ Funciona, `language_code=pt` passa | ~800ms e2e | Sendo descontinuado |
| `eleven_v3_conversational` | ❌ HTTP 403 | — | Gated ao produto Agents da ElevenLabs |
| `eleven_multilingual_v2` | ✅ Funciona, boa pronúncia | ~1300ms e2e | `language_code=pt` NÃO passa (fora do set multilíngue da Pipecat) → deriva de sotaque pt-PT/espanhol |
| `eleven_flash_v2_5` | ✅ Funciona, `language_code=pt` passa | ~780ms e2e | Expressividade inconsistente (flat/robótica em trechos) |

**Escolha final: `eleven_flash_v2_5`** — mantém latência boa, turbo descontinuando,
e `language_code=pt` é passado (evita deriva de sotaque).

#### 4. Deepgram Nova-2 → Nova-3 + endpointing

**Problema original:** `nova-2-general` com `endpointing` default de 10ms fragmentava
frases pt-BR agressivamente (4 fragmentos por frase longa). Cada fragmento disparava
um LLM call que era interrompido pelo fragmento seguinte → ghost calls + custo.

**Fix:** `nova-3-general` (suporte pt-BR nativo desde 2025-09, accuracy update 2026-02)
+ `endpointing=300` + `smart_format=True`.

**Resultado:** fragmentação caiu mas não eliminou. Micropausas de vírgula (>300ms)
ainda fragmentam. A média de ghost LLM calls por chamada caiu de ~6 pra ~3.

**Tentativa com `utterance_end_ms=1000` + `vad_events=True`:** travou o pipeline.
Após a primeira interruption o Deepgram parou de emitir `stt_final` novos e a
conversa congelou. `vad_events` é marcado como deprecated em Pipecat 0.0.108;
o caminho deprecated tem bug de estado pós-interruption.

#### 5. Deepgram Aura-2 (TTS)
Investigamos Deepgram pra geração de áudio (Aura-2). **Não suporta português.**
Línguas disponíveis: en, es, de, fr, nl, it, ja. Descartado.

#### 6. Smart Turn v3 — `user_turn_stop_timeout`

**Bug observado:** no primeiro turno do usuário em cada chamada, o `TurnAnalyzerUserTurnStopStrategy`
(Smart Turn v3) retorna `EndOfTurnState.COMPLETE` mas NÃO dispara `user_turn_stopped`.
O turno cai no `user_turn_stop_timeout` default de **5 segundos** → silêncio de 5s
que o caller percebe como "travada".

Turnos seguintes funcionam normal (~125ms entre Smart Turn COMPLETE e stop fire).
Causa raiz não identificada — pode ser race condition na primeira transição
bot_speaking → user_speaking.

**Mitigação testada:** `user_turn_stop_timeout=0.8`. Funciona mas mascara o bug.
Removida pra investigar root cause separadamente.

### Métricas de referência por chamada

| Call ID | Stack TTS | Latência e2e avg | Melhor | Pior | Turnos |
|---|---|---|---|---|---|
| `afff5085` | turbo_v2_5 (Modal) | ~800ms | 586ms | 1034ms | 5 |
| `0de4be40` | multilingual_v2 (Modal) | ~1300ms | 628ms | 1907ms | 20 |
| `5c411097` | flash_v2_5 (Modal) | ~780ms | 538ms | 1085ms | 12 |

### Qualidade de rede — Twilio Voice Insights

Puxamos métricas via `insights.twilio.com/v1/Voice/{CallSid}/Metrics`.
Voice Insights Summary (MOS) retorna 404 — provavelmente requer subscription tier.

**Achado importante:** jitter inbound (celular → Twilio edge São Paulo) é muito alto
em TODAS as chamadas testadas:
- Call curta (ruído): avg 78ms, max 609ms
- Call longa (boa): avg 150ms, max 2563ms

Outbound (Twilio → celular) é consistentemente limpo (~11ms avg). Codec: PCMA (G.711 a-law).

O jitter alto no upstream (carrier celular → Twilio) contribui pra:
- Fragmentação STT persistente
- Variância de latência entre turnos
- Potencial degradação de quality no last-mile (carrier → caller) que Twilio não enxerga

---

## O que fizemos (ordem cronológica, sessão original)

1. **Arquivamos o bot antigo.** 311 linhas de `bot.py` + 409 linhas de `instrumentation.py`
   + 80 linhas de `modal_app.py` + docs (`PLAN.md`, `RESEARCH.md`, `S10_SMART_TURN.md`,
   `S10C_SYNTHETIC_CASES.md`) foram movidos pra `archive/`.
2. **Começamos do zero com `pipecat init quickstart`.** Copiamos o scaffold
   gerado pra `server/` e migramos `.env`.
3. **Fizemos o browser WebRTC funcionar em pt-BR.** Deepgram `nova-2-general`
   + `pt-BR`, Cartesia Larissa (voice pt-BR explícito), persona Claudinho.
   Larissa substituiu Beatriz por causa de sotaque pt-PT na primeira.
4. **Adicionamos Twilio via `create_transport()`.** Multi-transport no mesmo
   `bot.py` via dict `transport_params = {"webrtc": ..., "twilio": ...}`.
   Removemos Daily da pyproject pra não quebrar o import.
5. **Deploy no Modal.** `modal_app.py` com `@asgi_app()` expondo `POST /` (TwiML)
   + `WebSocket /ws` (chama `bot()`). Primeira deploy falhou por faltar `daily`
   no extras — fix foi remover a referência a `DailyParams` no bot.
6. **Deploy local tentativa 1 — Tailscale Funnel.** CLI aceitou o comando
   (`tailscale funnel --bg --https 443 http://localhost:7860`) mas o DNS público
   (DNSimple) não registrou o A record. Twilio retornou "Unknown host".
7. **Deploy local tentativa 2 — cloudflared quick tunnel.** Funcionou de primeira.
   `brew install cloudflared && cloudflared tunnel --url http://localhost:7860`.
8. **Validação** — ambos os deploys (Modal e local) receberam chamadas reais com
   sucesso. Modal desligado depois.
9. **Reintroduzimos instrumentação** (`CallMetrics`, `AudioCapture`) e persona
   com cap de palavras. Primeira tentativa colidiu com `self._metrics` da base
   `FrameProcessor` (renomear pra `_call_metrics`). Segunda tentativa, o processor
   não enxergava frames downstream (STT, LLM) por estar posicionado antes deles.
   Terceira tentativa — migramos pra `BaseObserver`, mas `id(frame)` do Python
   estava sendo reciclado pela GC (só 19 de 613 frames de áudio contavam).
   Quarta tentativa — usamos `frame.id` (UUID do Pipecat) + filtro `DOWNSTREAM`
   + dedupe bounded. Validado: 613/613 frames contados, 5/5 LLM turns capturados.

---

## Aprendizados

### 1. O projeto antigo existia pra domar PSTN
~90% do código antigo (`DTXSilenceWatchdog`, `AudioGainProcessor`, 4× `FrameLogger`,
`VADParams` tunados, `UserTurnStrategies` custom, `SpeechTimeoutUserTurnStopStrategy`
ajustado) existia pra compensar Twilio Media Streams:
- DTX: Twilio para de mandar frames durante silêncio → Silero VAD trava → turno
  do usuário nunca fecha → watchdog injeta `VADUserStoppedSpeakingFrame` sintético.
- Volume baixo no canal telefônico → gain processor 3×.
- STT nova-3 + endpointing tunado.

Quando o transporte é WebRTC (browser), nada disso é necessário. A default do
Pipecat funciona de primeira.

### 2. Cartesia `language="pt"` é ambíguo
Cartesia não distingue pt-BR de pt-PT no campo `language` — só tem `"pt"`. O
sotaque vem da *voice_id*. Beatriz (nome pt-BR) na prática falava pt-PT.
Larissa (com "Brazilian female" na descrição) entregou pt-BR de verdade.
**Lição:** pra Cartesia pt-BR, filtrar voices com "Brazilian" na descrição da API,
não confiar só no nome.

### 3. `create_transport()` já é multi-transport
O dict factory pattern com `"webrtc"`, `"twilio"`, `"daily"`, etc. é a forma
canônica. O runner do Pipecat tem `POST /` (TwiML) e `WebSocket /ws` embutidos
quando rodando com `-t twilio -x <host>`. Não precisa reimplementar nada.

### 4. Pipecat extras importam no deploy
Se o `bot.py` faz `from pipecat.transports.daily.transport import DailyParams`,
o Modal image precisa de `pipecat-ai[daily]`. Se faltar, o container crash-loops
(80+ containers por minuto no Modal, servindo stale TwiML dos warm containers
anteriores). Use `modal app logs voice-agent` pra achar erros reais de container.

### 5. Modal: warm containers enganam
Depois de um deploy novo, requests podem continuar caindo em containers velhos
por alguns segundos (drain). Se o deploy novo está crash-looping, você vê a
resposta do **antigo** e acha que funcionou. Sempre checar `modal app logs` e
comparar um campo "novo" (e.g., mudar a health response) pra confirmar qual
versão está respondendo.

### 6. Tailscale Funnel não funcionou (DNS público ausente)
`tailscale funnel --bg --https 443 http://localhost:7860` aceita o comando e
reporta sucesso, mas o Tailscale não publicou o A record de `apex.lionfish-tone.ts.net`
no DNSimple (autoritativo de `ts.net`). Twilio falhou com "Unknown host".
`dig +short apex.lionfish-tone.ts.net @ns1.dnsimple.com` retornou vazio.
`CapMap` do node tinha `funnel` e `funnel-ports=443,8443,10000` — então é
algo a nível de tenant/conta, não de device. **Workaround:** cloudflared quick
tunnel. Investigar na Tailscale outro dia.

### 7. `FrameProcessor._metrics` já existe na base
Se você cria um `FrameProcessor` e guarda algo em `self._metrics`, você sobrescreve
o `FrameProcessorMetrics` interno do Pipecat e o setup do pipeline explode com
`AttributeError: 'CallMetrics' object has no attribute 'setup'`. O arquivo da
arquivo já tinha a lição aprendida — usar `self._call_metrics`. Eu ignorei e
repeti o erro.

### 8. `id(frame)` vs `frame.id`
`BaseObserver.on_push_frame` recebe um `FramePushed` com `data.frame`. Pra dedupe,
**não use `id(frame)`** (CPython reciclador de ids) — use `frame.id` (UUID atribuída
pelo Pipecat na criação). Sem isso, a GC vai reciclar ids de frames de áudio
descartados e você vai perder a maioria dos frames novos no dedup. Referência:
`pipecat.observers.user_bot_latency_observer.UserBotLatencyObserver.on_push_frame`
filtra `direction == DOWNSTREAM`, usa `frame.id`, e mantém um `deque` bounded
pra janela de dedup.

### 9. Observers > FrameProcessors pra cross-pipeline observability
Um `FrameProcessor` só vê frames que passam pela sua posição específica. Frames
que fluem downstream de um processor (ex: `TranscriptionFrame` do STT,
`LLMTextFrame` do LLM) não voltam upstream — então um processor antes do STT
nunca vê eles. Um `BaseObserver` atachado via `PipelineTask(observers=[...])`
vê **todos** os frames em todos os edges, e com dedup correto você processa
cada frame exatamente uma vez.

### 10. Persona prompt com cap de palavras funciona
`"Mantenha cada resposta em até 15 palavras. Uma frase é o ideal, no máximo duas."`
+ `max_completion_tokens=150` produz respostas de 10-15 palavras consistentemente
com gpt-4.1. Validado nas 5 turns da chamada de teste: 15, 13, 15, 14, 10 palavras.

### 11. ElevenLabs `language_code` e deriva de sotaque
A Pipecat (0.0.108) só passa `language_code` no URL do WS pros modelos no set
`ELEVENLABS_MULTILINGUAL_MODELS = {"eleven_flash_v2_5", "eleven_turbo_v2_5"}`.
Pra qualquer outro modelo (`multilingual_v2`, `v3_conversational`, etc) o
`language_code` é **stripado com warning**. Sem hint de idioma explícito, o TTS
infere a língua do texto — e em frases curtas com nomes próprios estrangeiros
("Bruno", "ClinicFlow") o sotaque deriva pra pt-PT ou quase-espanhol.
**Solução:** usar modelos que estão no set multilíngue (flash_v2_5 ou turbo_v2_5).

### 12. ElevenLabs `eleven_v3_conversational` é gated
Modelo da família v3, descrito na doc como "ultra-low-latency" e com "improved
expressiveness for languages where nuance previously lagged" (inclui pt-BR).
Mas: retorna **HTTP 403** quando acessado via o endpoint WS regular
(`/v1/text-to-speech/{voice_id}/multi-stream-input`). Disponível apenas via
o produto Agents da ElevenLabs. A Pipecat não valida `model_id` no lado dela
(passa como string pro URL), então o 403 só aparece em runtime.

### 13. Deepgram endpointing default é 10ms — absurdo pra voz humana
O default da Deepgram (`endpointing=10`) finaliza transcrição após 10ms de
silêncio. Qualquer micropausa natural (respiração, plosiva, vírgula) fragmenta
a frase. Pipecat default é `endpointing=None` que herda o 10ms da Deepgram.
`endpointing=300` melhora muito (30× menos agressivo). `endpointing=500` ou
mais pode ser necessário pra pt-BR conversacional com pausas naturais de vírgula.

### 14. Deepgram `vad_events=True` + Pipecat = bug de estado pós-interruption
`vad_events` é deprecated em Pipecat 0.0.108 ("use Silero VAD instead").
Quando ativado junto com `utterance_end_ms`, a primeira interruption causa o
DeepgramSTTService a parar de emitir `stt_final` novos — pipeline congela.
Smart Turn analisa e diz COMPLETE, mas sem transcript novo nenhum LLM call é
disparado. **Não usar `vad_events=True` com Pipecat 0.0.108.**

### 15. Deepgram Nova-3 suporta pt-BR nativamente
Adicionado em 2025-09 (`pt`, `pt-BR`, `pt-PT`). Atualização de accuracy
multilíngue em 2026-02. O bot.py original forçava `nova-2-general` via env var
default — erro da reconstrução pois o Pipecat 0.0.108 já defaulta pra `nova-3-general`.

### 16. Deepgram Aura-2 não suporta português
TTS Aura/Aura-2 suporta: en, es, de, fr, nl, it, ja. Nenhuma variante de
português. Não é candidato pra voice agent pt-BR.

### 17. Twilio Voice Insights: jitter inbound alto em rede celular BR
Testamos chamadas do celular SP → Twilio edge br1 (sao-paulo). Jitter inbound
médio 78-164ms, com picos de até 2.5s. Outbound consistentemente limpo (~11ms).
O jitter alto no upstream contribui pra fragmentação STT e variância de latência.
Possível mitigação: testar via Wi-Fi calling ou WebRTC (corta o carrier do circuito).

### 18. Flash v2.5: prosódia inconsistente
O `eleven_flash_v2_5` é o mais rápido da linha mas troca expressividade por latência.
Em frases longas ou com nomes próprios soa flat/robótico. O `eleven_multilingual_v2`
tem prosódia melhor mas +500ms de latência e não recebe `language_code` na Pipecat.
Trade-off aceito: flash pro dia-a-dia, multilingual pra demos de qualidade se necessário.

---

## Pendências / próximos passos

- [x] ~~Redeploy do Modal com instrumentação.~~
- [ ] **Investigar `user_turn_stop_timeout` no primeiro turno.** Smart Turn v3
  retorna COMPLETE mas `TurnAnalyzerUserTurnStopStrategy` não dispara `user_turn_stopped`.
  Turnos 2+ funcionam. Possível race condition na inicialização. Bug se manifesta
  como 5s de silêncio no início da call se não reduzir o timeout.
- [ ] **Fragmentação STT em frases com vírgula.** `endpointing=300` melhorou mas
  não eliminou. Opções: (a) subir pra `endpointing=500`; (b) testar
  `language=multi` no Nova-3 pra code-switching pt-BR/en; (c) investigar se
  `utterance_end_ms` funciona SEM `vad_events` (removendo só um dos dois);
  (d) aggregation layer custom upstream do LLM que espera N ms de silêncio.
- [ ] **Expressividade do flash_v2_5.** Se flat/robótico incomodar demais,
  avaliar: (a) pronunciation dictionary na ElevenLabs (determinístico pra siglas,
  funciona com qualquer modelo); (b) estilo `stability`/`similarity_boost` diferente;
  (c) experimentar outra voice_id pt-BR nativa.
- [ ] **Jitter inbound da operadora celular.** Testar: (a) WebRTC (browser) como
  referência sem carrier; (b) Wi-Fi calling; (c) outro número Twilio (US vs BR).
- [ ] **Cloudflared quick tunnel é efêmero.** A URL `trycloudflare.com` muda
  toda vez que `cloudflared` reinicia. Pra durável: `cloudflared tunnel login &&
  cloudflared tunnel create voice-agent`. Ou voltar pra Tailscale Funnel.
- [ ] **Interruption events não estão sendo marcados.** O log mostra
  `broadcast_interruption` várias vezes mas o observer checa `StartInterruptionFrame`
  que aparentemente não é mais o tipo correto. Identificar o frame type atual e ajustar.
- [ ] **`llm_response_end` fantasma.** Cada turn do LLM gera 2 `llm_response_end`
  no timeline. Filtrar por `data.source.name` pra contar só a primeira.
- [ ] **`user_started_speaking` duplicado.** Duas strategies
  (`VADUserTurnStartStrategy` + `TranscriptionUserTurnStartStrategy`) emitem
  frames distintos. Decidir se unifica ou deixa.
- [ ] **Coisas do archive que ainda não foram reintroduzidas** (só se precisar):
  - `DTXSilenceWatchdog` — se Twilio parar de mandar frames durante silêncio.
  - `AudioGainProcessor` — se áudio do bot ficar baixo demais no telefone.
  - `FrameLogger` por estágio — se o summary com observer não for suficiente pra debug.
