# Voice Agent — Notas da reconstrução

**Data:** 2026-04-11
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
| STT | Deepgram `nova-2-general` | `language="pt-BR"` |
| LLM | OpenAI `gpt-4.1` | `max_completion_tokens=150`, persona Claudinho, cap de 15 palavras |
| TTS | Cartesia `sonic-3` | voice `8d826d43-...` (Larissa — Brazilian female), `Language.PT` |
| VAD | Silero | default |
| Turn detection | Smart Turn v3 (via default) | default Pipecat |

### Layout
```
voice-agent/
├── server/
│   ├── bot.py               # pipeline + persona + handlers
│   ├── instrumentation.py   # CallMetrics, CallEventObserver, AudioCapture
│   ├── modal_app.py         # deploy Modal (FastAPI ASGI + /POST + /ws)
│   ├── pyproject.toml       # pipecat-ai[cartesia,deepgram,openai,runner,silero,webrtc]
│   ├── .env                 # keys (não comitar)
│   └── .python-version      # 3.13
├── archive/                 # código antigo (bot.py/instrumentation.py/modal_app.py/PLAN.md/...)
├── NOTES.md                 # este arquivo
└── README.md                # gerado pelo pipecat CLI
```

### Deploys
- **Modal** — `voice-agent` app, `web` function, URL `https://jaisonerick--voice-agent-web.modal.run/`.
  Estado: **stopped** (desligado a pedido após validação). Secret `voice-agent-secrets`
  já tem `DEEPGRAM_API_KEY`, `CARTESIA_API_KEY`, `OPENAI_API_KEY`, `TWILIO_ACCOUNT_SID`,
  `TWILIO_AUTH_TOKEN`. Redeploy: `cd server && uv run --with modal modal deploy modal_app.py`.
- **Local** — bot rodando em `:7860` exposto via `cloudflared tunnel --url http://localhost:7860`.
  URL pública atual (efêmera, muda a cada reinício do cloudflared):
  `https://corporate-proceed-jurisdiction-murray.trycloudflare.com`.

### Números Twilio
- `+1 628 210 8135` → webhook em `https://jaisonerick--voice-agent-web.modal.run/` (Modal; desligado)
- `+55 11 2106 9333` → webhook em `https://corporate-proceed-jurisdiction-murray.trycloudflare.com/` (cloudflared local)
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

---

## O que fizemos (ordem cronológica)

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
- Smart Turn v3 e LiveKit Turn Detector v2 foram validados e *rejeitados* em
  pt-BR (S10_SMART_TURN.md: 54% accuracy em S2 dataset).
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

---

## Pendências / próximos passos

- [ ] **Redeploy do Modal com instrumentação.** O `modal_app.py` já faz mount
  do `instrumentation.py`; basta rodar `uv run --with modal modal deploy modal_app.py`.
  Ainda não foi feito depois de trazer a instrumentação de volta.
- [ ] **Cloudflared quick tunnel é efêmero.** A URL `trycloudflare.com` muda
  toda vez que `cloudflared` reinicia, e o webhook do Twilio precisa ser
  atualizado junto. Pra durável: `cloudflared tunnel login && cloudflared tunnel create voice-agent`
  (cria subdomain fixo no nexaedge.io ou jaisonerick.com). Ou voltar pra Tailscale
  Funnel depois de investigar o registro DNS.
- [ ] **Interruption events não estão sendo marcados.** O log mostra
  `broadcast_interruption` várias vezes mas o observer checa `StartInterruptionFrame`
  que aparentemente não é mais o tipo correto (ou flui por um caminho diferente).
  Identificar o frame type atual e ajustar.
- [ ] **`llm_response_end` fantasma.** Cada turn do LLM gera 2 `llm_response_end`
  no timeline (uma do LLM, outra do `assistant_aggregator`). As turns fantasmas
  não adicionam texto então `finalize_llm_turn()` as ignora — mas a timeline
  fica suja. Filtrar por `data.source.name` pra contar só a primeira.
- [ ] **`user_started_speaking` duplicado.** Duas strategies
  (`VADUserTurnStartStrategy` + `TranscriptionUserTurnStartStrategy`) emitem
  frames distintos. Ambos entram na timeline. Decidir se unifica (marcar só o
  primeiro por turn) ou deixa.
- [ ] **Deepgram fragmenta frases longas em pt-BR.** Frases como
  "Tranquilo então, o que você quer conversar" saem como 2 `stt_finals` separados
  por ~1.2s. Isso afeta a latência percebida (o LLM responde pro fragmento 1 e
  é interrompido pelo fragmento 2). Opções: aumentar endpointing do Deepgram,
  ou usar uma estratégia de aggregation upstream do LLM que espera um silêncio
  maior. Vale medir o impacto real antes de mexer.
- [ ] **Coisas do archive que ainda não foram reintroduzidas** (só se precisar):
  - `DTXSilenceWatchdog` — só importa se voltar Twilio direto (sem server-side VAD do Twilio).
  - `AudioGainProcessor` — testar se o áudio do bot está alto o suficiente no telefone.
  - `FrameLogger` por estágio — se o summary com observer não for suficiente pra debug.
