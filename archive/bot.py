"""Voice AI agent that answers phone calls via Twilio + Pipecat."""

import asyncio
import os
import struct
import time
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv
from loguru import logger

from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.audio.vad.vad_analyzer import VADParams
from pipecat.frames.frames import (
    InputAudioRawFrame,
    LLMRunFrame,
    OutputAudioRawFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.runner import PipelineRunner
from pipecat.pipeline.task import PipelineParams, PipelineTask
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    LLMContextAggregatorPair,
    LLMUserAggregatorParams,
)
from pipecat.turns.user_turn_strategies import UserTurnStrategies
from pipecat.turns.user_start.transcription_user_turn_start_strategy import (
    TranscriptionUserTurnStartStrategy,
)
from pipecat.turns.user_start.vad_user_turn_start_strategy import (
    VADUserTurnStartStrategy,
)
from pipecat.turns.user_stop.speech_timeout_user_turn_stop_strategy import (
    SpeechTimeoutUserTurnStopStrategy,
)
from pipecat.runner.types import RunnerArguments
from pipecat.runner.utils import parse_telephony_websocket
from pipecat.serializers.twilio import TwilioFrameSerializer
from pipecat.services.cartesia.tts import CartesiaTTSService
from pipecat.services.deepgram.stt import DeepgramSTTService
from pipecat.services.openai.llm import OpenAILLMService
from pipecat.transcriptions.language import Language
from pipecat.transports.base_transport import BaseTransport
from pipecat.transports.websocket.fastapi import (
    FastAPIWebsocketParams,
    FastAPIWebsocketTransport,
)

from instrumentation import AudioCapture, CallMetrics, FrameLogger

load_dotenv(override=True)

SYSTEM_PROMPT = """\
Você é o Claudinho, um assistente de IA simpático atendendo chamadas por telefone.
Sempre responda em português brasileiro, de forma natural e coloquial.
Mantenha cada resposta em até 15 palavras. Uma frase é o ideal, no máximo duas.
Sua resposta será convertida em áudio — nunca use caracteres especiais,
markdown, emojis ou formatação. Fale como se estivesse conversando com um amigo.
Se perguntarem quem você é, diga que é o Claudinho, um assistente de voz por IA.
"""

class AudioGainProcessor(FrameProcessor):
    def __init__(self, gain: float = 3.0, **kwargs):
        super().__init__(name="AudioGainProcessor", **kwargs)
        self._gain = gain

    async def process_frame(self, frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        if isinstance(frame, OutputAudioRawFrame):
            n = len(frame.audio) // 2
            samples = struct.unpack(f"<{n}h", frame.audio)
            boosted = [max(-32768, min(32767, int(s * self._gain))) for s in samples]
            frame.audio = struct.pack(f"<{n}h", *boosted)
        await self.push_frame(frame, direction)


class DTXSilenceWatchdog(FrameProcessor):
    """Inject a synthetic VAD stop when Twilio DTX starves Silero of frames.

    Twilio Media Streams stops delivering audio frames while the caller is
    silent. Silero VAD runs on received frames, so without frames it cannot
    emit VADUserStoppedSpeakingFrame — and the user turn hangs forever.

    This watchdog tracks wall-clock time of the most recent InputAudioRawFrame.
    While the user is in speaking state, a background task checks for silence
    and, after `silence_timeout` seconds without audio, injects a synthetic
    VADUserStoppedSpeakingFrame downstream. That reaches Deepgram (triggering
    send_finalize) and the user aggregator's stop strategy.
    """

    def __init__(
        self,
        silence_timeout: float = 1.5,
        check_interval: float = 0.25,
        **kwargs,
    ):
        super().__init__(name="DTXSilenceWatchdog", **kwargs)
        self._silence_timeout = silence_timeout
        self._check_interval = check_interval
        self._last_audio_ts: float = 0.0
        self._user_speaking = False
        self._task: Optional[asyncio.Task] = None

    async def process_frame(self, frame, direction: FrameDirection):
        await super().process_frame(frame, direction)

        if isinstance(frame, InputAudioRawFrame):
            self._last_audio_ts = time.monotonic()
        elif isinstance(frame, VADUserStartedSpeakingFrame):
            self._user_speaking = True
            self._last_audio_ts = time.monotonic()
            if self._task is None or self._task.done():
                self._task = self.create_task(
                    self._watchdog_loop(), name=f"{self}::watchdog_loop"
                )
        elif isinstance(frame, VADUserStoppedSpeakingFrame):
            self._user_speaking = False
            await self._cancel_task()

        await self.push_frame(frame, direction)

    async def _cancel_task(self):
        if self._task and not self._task.done():
            await self.cancel_task(self._task)
        self._task = None

    async def _watchdog_loop(self):
        try:
            while self._user_speaking:
                await asyncio.sleep(self._check_interval)
                if not self._user_speaking:
                    return
                elapsed = time.monotonic() - self._last_audio_ts
                if elapsed >= self._silence_timeout:
                    logger.warning(
                        f"DTXSilenceWatchdog: {elapsed:.2f}s without audio "
                        f"while user_speaking=True — injecting synthetic "
                        f"VADUserStoppedSpeakingFrame"
                    )
                    self._user_speaking = False
                    synthetic = VADUserStoppedSpeakingFrame(
                        stop_secs=self._silence_timeout
                    )
                    await self.push_frame(synthetic, FrameDirection.DOWNSTREAM)
                    return
        except asyncio.CancelledError:
            pass


CALL_RECORDINGS_DIR = Path("/tmp/voice-agent/calls")


async def run_bot(transport: BaseTransport, metrics: CallMetrics, call_dir: Path):
    stt = DeepgramSTTService(
        api_key=os.getenv("DEEPGRAM_API_KEY"),
        settings=DeepgramSTTService.Settings(
            model="nova-3",
            language=Language.PT_BR,
            endpointing=300,
        ),
    )

    # Bruno — "Clear, dependable Brazilian male built for corporate communication".
    # Default pick; revisit after phone-channel simulator evaluation.
    tts = CartesiaTTSService(
        api_key=os.getenv("CARTESIA_API_KEY"),
        settings=CartesiaTTSService.Settings(
            voice="b603811e-54c2-4a0a-8854-09eab9ffa63f",
            language="pt",
        ),
    )

    llm = OpenAILLMService(
        api_key=os.getenv("OPENAI_API_KEY"),
        settings=OpenAILLMService.Settings(
            model="gpt-4o-mini",
            max_tokens=150,
        ),
    )

    messages = [{"role": "system", "content": SYSTEM_PROMPT}]
    context = LLMContext(messages)

    vad = SileroVADAnalyzer(
        params=VADParams(
            confidence=0.8,
            start_secs=0.2,
            stop_secs=0.3,
        ),
    )

    user_aggregator, assistant_aggregator = LLMContextAggregatorPair(
        context,
        user_params=LLMUserAggregatorParams(
            vad_analyzer=vad,
            user_turn_strategies=UserTurnStrategies(
                start=[VADUserTurnStartStrategy(), TranscriptionUserTurnStartStrategy()],
                stop=[SpeechTimeoutUserTurnStopStrategy(user_speech_timeout=1.0)],
            ),
            user_turn_stop_timeout=3.0,
        ),
    )

    # --- Instrumentation processors (non-blocking) ---
    input_logger = FrameLogger("input", metrics)
    post_stt_logger = FrameLogger("post-stt", metrics, log_system_frames=False)
    post_llm_logger = FrameLogger("post-llm", metrics, log_system_frames=False)
    post_tts_logger = FrameLogger("post-tts", metrics, log_system_frames=False)

    audio_in = AudioCapture("caller-audio", call_dir)
    audio_out = AudioCapture("bot-audio", call_dir)
    gain = AudioGainProcessor()
    dtx_watchdog = DTXSilenceWatchdog(silence_timeout=1.5)

    pipeline = Pipeline(
        [
            transport.input(),
            audio_in,
            dtx_watchdog,
            input_logger,
            stt,
            post_stt_logger,
            user_aggregator,
            llm,
            post_llm_logger,
            tts,
            post_tts_logger,
            audio_out,
            gain,
            transport.output(),
            assistant_aggregator,
        ]
    )

    task = PipelineTask(
        pipeline,
        params=PipelineParams(
            allow_interruptions=True,
            enable_metrics=True,
            enable_usage_metrics=True,
        ),
    )

    @transport.event_handler("on_client_connected")
    async def on_client_connected(transport, client):
        metrics.mark("client_connected")
        logger.info("Call connected!")
        messages.append(
            {"role": "system", "content": "A pessoa acabou de ligar. Cumprimente e pergunte como pode ajudar."}
        )
        await task.queue_frame(LLMRunFrame())

    @transport.event_handler("on_client_disconnected")
    async def on_client_disconnected(transport, client):
        metrics.mark("client_disconnected")
        logger.info("Call disconnected")
        metrics.print_summary()
        await task.cancel()

    runner = PipelineRunner(handle_sigint=False)
    metrics.mark("pipeline_runner_start")
    await runner.run(task)


async def bot(runner_args: RunnerArguments):
    """Entry point called by the Pipecat runner."""
    metrics = CallMetrics()
    metrics.mark("bot_entry")

    t0 = time.monotonic()
    _, call_data = await parse_telephony_websocket(runner_args.websocket)
    parse_duration = time.monotonic() - t0

    metrics.call_id = call_data["call_id"]
    metrics.stream_id = call_data["stream_id"]
    metrics.mark(f"websocket_parsed (took {parse_duration:.3f}s)")

    logger.info(f"Call SID: {call_data['call_id']}, Stream SID: {call_data['stream_id']}")

    call_dir = CALL_RECORDINGS_DIR / call_data["call_id"]

    serializer = TwilioFrameSerializer(
        stream_sid=call_data["stream_id"],
        call_sid=call_data["call_id"],
        account_sid=os.getenv("TWILIO_ACCOUNT_SID", ""),
        auth_token=os.getenv("TWILIO_AUTH_TOKEN", ""),
    )

    transport = FastAPIWebsocketTransport(
        websocket=runner_args.websocket,
        params=FastAPIWebsocketParams(
            audio_in_enabled=True,
            audio_out_enabled=True,
            add_wav_header=False,
            vad_enabled=True,
            serializer=serializer,
        ),
    )
    metrics.mark("transport_created")

    await run_bot(transport, metrics, call_dir)


if __name__ == "__main__":
    from pipecat.runner.run import main
    main()
