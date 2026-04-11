"""Non-blocking instrumentation for voice agent calls.

Collects detailed logs, metrics, and audio samples for post-call analysis
without impacting pipeline performance.
"""

import asyncio
import struct
import time
import wave
from dataclasses import dataclass, field
from pathlib import Path

from loguru import logger

from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    CancelFrame,
    EndFrame,
    ErrorFrame,
    InputAudioRawFrame,
    InterimTranscriptionFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMTextFrame,
    MetricsFrame,
    OutputAudioRawFrame,
    StartFrame,
    StartInterruptionFrame,
    TTSAudioRawFrame,
    TTSStartedFrame,
    TTSStoppedFrame,
    TTSTextFrame,
    TranscriptionFrame,
    UserStartedSpeakingFrame,
    UserStoppedSpeakingFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.metrics.metrics import (
    LLMUsageMetricsData,
    ProcessingMetricsData,
    TextAggregationMetricsData,
    TTFBMetricsData,
    TTSUsageMetricsData,
    TurnMetricsData,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor


def _compute_rms(audio: bytes, num_channels: int) -> float:
    """Compute normalized RMS volume (0.0–1.0) from 16-bit PCM audio."""
    num_samples = len(audio) // 2
    if num_samples == 0:
        return 0.0
    samples = struct.unpack(f"<{num_samples}h", audio)
    rms = (sum(s * s for s in samples) / num_samples) ** 0.5
    return rms / 32768.0


@dataclass
class CallTimestamp:
    label: str
    wall: float
    elapsed: float  # seconds since call start


@dataclass
class CallMetrics:
    """Tracks wall-clock timestamps for key call milestones."""

    call_id: str = ""
    stream_id: str = ""
    _start: float = field(default_factory=time.monotonic)
    _timestamps: list[CallTimestamp] = field(default_factory=list)

    # Volume stats for input audio
    _volume_samples: list[float] = field(default_factory=list)

    # LLM response text accumulation (per turn)
    _llm_turns: list[str] = field(default_factory=list)
    _current_llm_text: list[str] = field(default_factory=list)

    def mark(self, label: str):
        now = time.monotonic()
        self._timestamps.append(
            CallTimestamp(label=label, wall=time.time(), elapsed=now - self._start)
        )
        logger.info(f"[metrics] {label} at +{now - self._start:.3f}s")

    def record_volume(self, rms: float):
        self._volume_samples.append(rms)

    def append_llm_text(self, text: str):
        self._current_llm_text.append(text)

    def finalize_llm_turn(self):
        if self._current_llm_text:
            self._llm_turns.append("".join(self._current_llm_text))
            self._current_llm_text = []

    def print_summary(self):
        logger.info("=" * 70)
        logger.info(f"CALL SUMMARY — {self.call_id}")
        logger.info("=" * 70)

        logger.info("\n--- Timeline ---")
        for ts in self._timestamps:
            logger.info(f"  +{ts.elapsed:8.3f}s  {ts.label}")

        if self._volume_samples:
            vol = self._volume_samples
            logger.info("\n--- Input Audio Volume (normalized RMS 0.0–1.0) ---")
            logger.info(f"  Samples:  {len(vol)}")
            logger.info(f"  Min:      {min(vol):.4f}")
            logger.info(f"  Max:      {max(vol):.4f}")
            logger.info(f"  Mean:     {sum(vol) / len(vol):.4f}")
            logger.info(f"  Median:   {sorted(vol)[len(vol) // 2]:.4f}")
            # Distribution — how many frames exceed common thresholds
            for threshold in [0.01, 0.05, 0.1, 0.2, 0.3, 0.4, 0.5]:
                count = sum(1 for v in vol if v >= threshold)
                pct = count / len(vol) * 100
                logger.info(f"  >= {threshold:.2f}:   {count:>6} frames ({pct:5.1f}%)")

        if self._llm_turns:
            logger.info("\n--- LLM Responses ---")
            for i, text in enumerate(self._llm_turns, 1):
                logger.info(f"  Turn {i}: {text!r}")

        logger.info("=" * 70)


class FrameLogger(FrameProcessor):
    """Logs frames passing through the pipeline at a specific point.

    Place multiple instances at different pipeline positions to trace
    frame flow without impacting performance.
    """

    _SYSTEM_FRAME_TYPES = (
        VADUserStartedSpeakingFrame,
        VADUserStoppedSpeakingFrame,
        UserStartedSpeakingFrame,
        UserStoppedSpeakingFrame,
        BotStartedSpeakingFrame,
        BotStoppedSpeakingFrame,
        StartInterruptionFrame,
        MetricsFrame,
        ErrorFrame,
        StartFrame,
        EndFrame,
        CancelFrame,
    )

    def __init__(self, position: str, metrics: CallMetrics, *, log_system_frames: bool = True, **kwargs):
        super().__init__(name=f"FrameLogger-{position}", **kwargs)
        self._pos = position
        self._call_metrics = metrics
        self._log_system_frames = log_system_frames
        self._audio_in_count = 0
        self._audio_out_count = 0
        self._AUDIO_LOG_INTERVAL = 50

    async def process_frame(self, frame, direction: FrameDirection):
        await super().process_frame(frame, direction)

        if not self._log_system_frames and isinstance(frame, self._SYSTEM_FRAME_TYPES):
            await self.push_frame(frame, direction)
            return

        if isinstance(frame, InputAudioRawFrame):
            rms = _compute_rms(frame.audio, frame.num_channels)
            self._call_metrics.record_volume(rms)
            self._audio_in_count += 1
            if self._audio_in_count % self._AUDIO_LOG_INTERVAL == 1:
                logger.debug(
                    f"[{self._pos}] InputAudio #{self._audio_in_count} "
                    f"rms={rms:.4f} size={len(frame.audio)} "
                    f"rate={frame.sample_rate} ch={frame.num_channels}"
                )

        # --- Output audio: periodic log ---
        elif isinstance(frame, (OutputAudioRawFrame, TTSAudioRawFrame)):
            self._audio_out_count += 1
            if self._audio_out_count % self._AUDIO_LOG_INTERVAL == 1:
                logger.debug(
                    f"[{self._pos}] OutputAudio #{self._audio_out_count} "
                    f"size={len(frame.audio)} rate={frame.sample_rate}"
                )

        # --- VAD events ---
        elif isinstance(frame, VADUserStartedSpeakingFrame):
            logger.info(
                f"[{self._pos}] VAD: user speech START "
                f"(start_secs={frame.start_secs}, ts={frame.timestamp:.3f})"
            )
            self._call_metrics.mark("vad_speech_start")

        elif isinstance(frame, VADUserStoppedSpeakingFrame):
            logger.info(
                f"[{self._pos}] VAD: user speech STOP "
                f"(stop_secs={frame.stop_secs}, ts={frame.timestamp:.3f})"
            )
            self._call_metrics.mark("vad_speech_stop")

        # --- User turn events ---
        elif isinstance(frame, UserStartedSpeakingFrame):
            logger.info(f"[{self._pos}] User STARTED speaking")
            self._call_metrics.mark("user_started_speaking")

        elif isinstance(frame, UserStoppedSpeakingFrame):
            logger.info(f"[{self._pos}] User STOPPED speaking")
            self._call_metrics.mark("user_stopped_speaking")

        # --- Bot speech events ---
        elif isinstance(frame, BotStartedSpeakingFrame):
            logger.info(f"[{self._pos}] Bot STARTED speaking")
            self._call_metrics.mark("bot_started_speaking")

        elif isinstance(frame, BotStoppedSpeakingFrame):
            logger.info(f"[{self._pos}] Bot STOPPED speaking")
            self._call_metrics.mark("bot_stopped_speaking")

        # --- STT transcription ---
        elif isinstance(frame, TranscriptionFrame):
            logger.info(
                f"[{self._pos}] STT FINAL: {frame.text!r} "
                f"(lang={frame.language}, finalized={frame.finalized})"
            )
            self._call_metrics.mark(f"stt_final: {frame.text!r}")

        elif isinstance(frame, InterimTranscriptionFrame):
            logger.info(f"[{self._pos}] STT interim: {frame.text!r}")

        # --- LLM events ---
        elif isinstance(frame, LLMFullResponseStartFrame):
            logger.info(f"[{self._pos}] LLM response START")
            self._call_metrics.mark("llm_response_start")

        elif isinstance(frame, LLMTextFrame):
            logger.debug(f"[{self._pos}] LLM token: {frame.text!r}")
            self._call_metrics.append_llm_text(frame.text)

        elif isinstance(frame, LLMFullResponseEndFrame):
            self._call_metrics.finalize_llm_turn()
            logger.info(f"[{self._pos}] LLM response END")
            self._call_metrics.mark("llm_response_end")

        # --- TTS events ---
        elif isinstance(frame, TTSTextFrame):
            logger.info(f"[{self._pos}] TTS text: {frame.text!r}")

        elif isinstance(frame, TTSStartedFrame):
            logger.info(f"[{self._pos}] TTS STARTED (ctx={frame.context_id})")
            self._call_metrics.mark("tts_started")

        elif isinstance(frame, TTSStoppedFrame):
            logger.info(f"[{self._pos}] TTS STOPPED (ctx={frame.context_id})")
            self._call_metrics.mark("tts_stopped")

        # --- Interruptions ---
        elif isinstance(frame, StartInterruptionFrame):
            logger.warning(f"[{self._pos}] INTERRUPTION")
            self._call_metrics.mark("interruption")

        # --- Metrics from pipeline processors ---
        elif isinstance(frame, MetricsFrame):
            for m in frame.data:
                if isinstance(m, TTFBMetricsData):
                    logger.info(
                        f"[{self._pos}] METRIC TTFB: {m.processor} = {m.value:.3f}s"
                    )
                elif isinstance(m, ProcessingMetricsData):
                    logger.info(
                        f"[{self._pos}] METRIC processing: {m.processor} = {m.value:.3f}s"
                    )
                elif isinstance(m, LLMUsageMetricsData):
                    logger.info(
                        f"[{self._pos}] METRIC LLM usage: {m.processor} "
                        f"prompt={m.value.prompt_tokens} "
                        f"completion={m.value.completion_tokens} "
                        f"total={m.value.total_tokens}"
                    )
                elif isinstance(m, TTSUsageMetricsData):
                    logger.info(
                        f"[{self._pos}] METRIC TTS usage: {m.processor} = {m.value} chars"
                    )
                elif isinstance(m, TextAggregationMetricsData):
                    logger.info(
                        f"[{self._pos}] METRIC text aggregation: {m.processor} = {m.value:.3f}s"
                    )
                elif isinstance(m, TurnMetricsData):
                    logger.info(
                        f"[{self._pos}] METRIC turn: {m.processor} "
                        f"complete={m.is_complete} prob={m.probability:.3f} "
                        f"e2e={m.e2e_processing_time_ms:.1f}ms"
                    )
                else:
                    logger.info(f"[{self._pos}] METRIC {type(m).__name__}: {m}")

        # --- Errors ---
        elif isinstance(frame, ErrorFrame):
            logger.error(f"[{self._pos}] ERROR: {frame.error} (fatal={isinstance(frame, ErrorFrame)})")
            self._call_metrics.mark(f"error: {frame.error}")

        # --- Pipeline lifecycle ---
        elif isinstance(frame, StartFrame):
            logger.info(f"[{self._pos}] Pipeline START")

        elif isinstance(frame, (EndFrame, CancelFrame)):
            logger.info(f"[{self._pos}] Pipeline {type(frame).__name__}")
            self._call_metrics.mark(f"pipeline_{type(frame).__name__}")

        await self.push_frame(frame, direction)


class AudioCapture(FrameProcessor):
    """Captures audio frames to WAV files for post-call analysis.

    Audio is buffered in memory and written to disk when the call ends.
    The write is awaited so the file reflects end-of-call state even if
    the pipeline shuts down immediately after (e.g. via CancelFrame).
    """

    # Log progress every ~10s of audio (50 frames/s at 20ms each).
    _PROGRESS_INTERVAL_FRAMES = 500

    def __init__(self, label: str, call_dir: Path, **kwargs):
        super().__init__(name=f"AudioCapture-{label}", **kwargs)
        self._label = label
        self._call_dir = call_dir
        self._frames: list[bytes] = []
        self._sample_rate: int = 0
        self._num_channels: int = 0
        self._frame_count: int = 0
        self._first_frame_at: float | None = None
        self._last_frame_at: float | None = None
        self._written = False

    async def process_frame(self, frame, direction: FrameDirection):
        await super().process_frame(frame, direction)

        if isinstance(frame, (InputAudioRawFrame, OutputAudioRawFrame)):
            now = time.monotonic()
            self._frames.append(frame.audio)
            self._frame_count += 1
            self._last_frame_at = now

            if self._sample_rate == 0:
                self._sample_rate = frame.sample_rate
                self._num_channels = frame.num_channels
                self._first_frame_at = now
                logger.info(
                    f"[AudioCapture-{self._label}] First frame: "
                    f"rate={frame.sample_rate} ch={frame.num_channels} "
                    f"size={len(frame.audio)} type={type(frame).__name__}"
                )
            elif self._frame_count % self._PROGRESS_INTERVAL_FRAMES == 0:
                elapsed = now - (self._first_frame_at or now)
                bytes_total = sum(len(f) for f in self._frames)
                audio_secs = bytes_total / max(self._sample_rate * self._num_channels * 2, 1)
                logger.info(
                    f"[AudioCapture-{self._label}] Progress: "
                    f"{self._frame_count} frames, {audio_secs:.1f}s audio, "
                    f"{elapsed:.1f}s wall"
                )

        elif isinstance(frame, (EndFrame, CancelFrame)):
            logger.info(
                f"[AudioCapture-{self._label}] {type(frame).__name__} received "
                f"with {self._frame_count} frames buffered"
            )
            await self._flush()

        await self.push_frame(frame, direction)

    async def _flush(self):
        """Write buffered audio to disk. Safe to call multiple times."""
        if self._written or not self._frames:
            return
        self._written = True
        # Run the blocking wave write in a thread but AWAIT it so the
        # pipeline doesn't tear down before the file is closed.
        try:
            await asyncio.to_thread(self._write_wav)
        except Exception:
            logger.exception(f"[AudioCapture-{self._label}] Flush failed")

    def _write_wav(self):
        """Write buffered audio to WAV file (runs in thread pool)."""
        self._call_dir.mkdir(parents=True, exist_ok=True)
        path = self._call_dir / f"{self._label}.wav"
        try:
            audio_data = b"".join(self._frames)
            with wave.open(str(path), "wb") as wf:
                wf.setnchannels(self._num_channels)
                wf.setsampwidth(2)  # 16-bit PCM
                wf.setframerate(self._sample_rate)
                wf.writeframes(audio_data)
            duration = len(audio_data) / max(self._sample_rate * self._num_channels * 2, 1)
            wall = (self._last_frame_at or 0) - (self._first_frame_at or 0)
            logger.info(
                f"[AudioCapture-{self._label}] Saved {path} "
                f"({self._frame_count} frames, {duration:.1f}s audio, "
                f"{wall:.1f}s wall, {len(audio_data)} bytes)"
            )
        except Exception:
            logger.exception(f"[AudioCapture-{self._label}] Failed to write {path}")
