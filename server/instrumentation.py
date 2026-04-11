"""Per-call instrumentation: metrics, event timing, and audio recording."""

import asyncio
import struct
import time
import wave
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

from loguru import logger
from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    CancelFrame,
    EndFrame,
    InputAudioRawFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMTextFrame,
    OutputAudioRawFrame,
    StartInterruptionFrame,
    TranscriptionFrame,
    UserStartedSpeakingFrame,
    UserStoppedSpeakingFrame,
)
from pipecat.observers.base_observer import BaseObserver, FramePushed
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor


def _compute_rms(audio: bytes) -> float:
    """Normalized RMS (0.0–1.0) of 16-bit little-endian mono PCM."""
    n = len(audio) // 2
    if n == 0:
        return 0.0
    samples = struct.unpack(f"<{n}h", audio)
    rms = (sum(s * s for s in samples) / n) ** 0.5
    return rms / 32768.0


@dataclass
class CallMetrics:
    """Tracks per-call timestamps, LLM outputs, and input volume."""

    call_id: str = ""
    _start: float = field(default_factory=time.monotonic)
    _events: list[tuple[str, float]] = field(default_factory=list)
    _volume: list[float] = field(default_factory=list)
    _llm_turns: list[str] = field(default_factory=list)
    _current_turn: list[str] = field(default_factory=list)

    def mark(self, label: str) -> None:
        elapsed = time.monotonic() - self._start
        self._events.append((label, elapsed))
        logger.info(f"[metrics] +{elapsed:7.3f}s  {label}")

    def record_volume(self, rms: float) -> None:
        self._volume.append(rms)

    def append_llm_text(self, text: str) -> None:
        self._current_turn.append(text)

    def finalize_llm_turn(self) -> None:
        if self._current_turn:
            self._llm_turns.append("".join(self._current_turn))
            self._current_turn = []

    def print_summary(self) -> None:
        logger.info("=" * 70)
        logger.info(f"CALL SUMMARY — {self.call_id}")
        logger.info("=" * 70)
        for label, t in self._events:
            logger.info(f"  +{t:7.3f}s  {label}")
        if self._volume:
            v = self._volume
            mean = sum(v) / len(v)
            logger.info(
                f"  volume(rms): n={len(v)} min={min(v):.4f} "
                f"max={max(v):.4f} mean={mean:.4f}"
            )
        for i, text in enumerate(self._llm_turns, 1):
            logger.info(f"  LLM turn {i}: {text!r}")
        logger.info("=" * 70)


class CallEventObserver(BaseObserver):
    """Populates CallMetrics from key pipeline events.

    An observer sees every frame as it's pushed between processors — no
    need to find a pipeline position that happens to catch everything.
    Each frame is deduped on its UUID (frame.id) and only downstream
    pushes are counted to avoid double-handling.
    """

    _DEDUP_WINDOW = 2048

    def __init__(self, metrics: CallMetrics):
        super().__init__()
        self._call_metrics = metrics
        self._seen: set = set()
        self._history: deque = deque(maxlen=self._DEDUP_WINDOW)

    async def on_push_frame(self, data: FramePushed):
        if data.direction != FrameDirection.DOWNSTREAM:
            return

        frame = data.frame
        if frame.id in self._seen:
            return
        self._history.append(frame.id)
        self._seen.add(frame.id)
        if len(self._seen) > self._DEDUP_WINDOW:
            self._seen = set(self._history)

        if isinstance(frame, InputAudioRawFrame):
            self._call_metrics.record_volume(_compute_rms(frame.audio))
        elif isinstance(frame, UserStartedSpeakingFrame):
            self._call_metrics.mark("user_started_speaking")
        elif isinstance(frame, UserStoppedSpeakingFrame):
            self._call_metrics.mark("user_stopped_speaking")
        elif isinstance(frame, TranscriptionFrame):
            self._call_metrics.mark(f"stt_final: {frame.text!r}")
        elif isinstance(frame, LLMFullResponseStartFrame):
            self._call_metrics.mark("llm_response_start")
        elif isinstance(frame, LLMTextFrame):
            self._call_metrics.append_llm_text(frame.text)
        elif isinstance(frame, LLMFullResponseEndFrame):
            self._call_metrics.finalize_llm_turn()
            self._call_metrics.mark("llm_response_end")
        elif isinstance(frame, BotStartedSpeakingFrame):
            self._call_metrics.mark("bot_started_speaking")
        elif isinstance(frame, BotStoppedSpeakingFrame):
            self._call_metrics.mark("bot_stopped_speaking")
        elif isinstance(frame, StartInterruptionFrame):
            self._call_metrics.mark("interruption")


class AudioCapture(FrameProcessor):
    """Buffer audio frames and write a WAV file when the call ends.

    Place two instances in the pipeline to capture caller and bot audio
    separately. Writes happen on EndFrame/CancelFrame and are awaited, so
    the file is flushed before the pipeline tears down.
    """

    def __init__(self, label: str, call_dir: Path, **kwargs):
        super().__init__(name=f"AudioCapture-{label}", **kwargs)
        self._label = label
        self._call_dir = call_dir
        self._frames: list[bytes] = []
        self._sample_rate = 0
        self._num_channels = 0
        self._frame_count = 0
        self._written = False

    async def process_frame(self, frame, direction: FrameDirection):
        await super().process_frame(frame, direction)

        if isinstance(frame, (InputAudioRawFrame, OutputAudioRawFrame)):
            self._frames.append(frame.audio)
            self._frame_count += 1
            if self._sample_rate == 0:
                self._sample_rate = frame.sample_rate
                self._num_channels = frame.num_channels
                logger.info(
                    f"[AudioCapture-{self._label}] first frame: "
                    f"rate={frame.sample_rate} ch={frame.num_channels}"
                )
        elif isinstance(frame, (EndFrame, CancelFrame)):
            await self._flush()

        await self.push_frame(frame, direction)

    async def _flush(self):
        if self._written or not self._frames:
            return
        self._written = True
        try:
            await asyncio.to_thread(self._write_wav)
        except Exception:
            logger.exception(f"[AudioCapture-{self._label}] flush failed")

    def _write_wav(self):
        self._call_dir.mkdir(parents=True, exist_ok=True)
        path = self._call_dir / f"{self._label}.wav"
        audio_data = b"".join(self._frames)
        with wave.open(str(path), "wb") as wf:
            wf.setnchannels(self._num_channels)
            wf.setsampwidth(2)  # 16-bit PCM
            wf.setframerate(self._sample_rate)
            wf.writeframes(audio_data)
        secs = len(audio_data) / max(self._sample_rate * self._num_channels * 2, 1)
        logger.info(
            f"[AudioCapture-{self._label}] saved {path} "
            f"({self._frame_count} frames, {secs:.1f}s)"
        )
