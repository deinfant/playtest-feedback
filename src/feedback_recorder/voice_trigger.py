"""Real-time Silero VAD voice trigger + local GPU faster-whisper transcriber.

Uses faster-whisper's bundled Silero VAD ONNX model (streaming 32 ms frames via onnxruntime)
and CTranslate2 CUDA inference — no PyTorch required, keeping RAM usage minimal.
"""

from __future__ import annotations

import collections
import logging
import os
import pathlib
import queue
import re
import threading
import time
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

import numpy as np
import sounddevice as sd

from .config import AudioConfig, WhisperConfig
from .media_processor import WordTimestamp
from .window_router import is_discord_call_active

log = logging.getLogger(__name__)

# Common Whisper hallucinations on brief non-speech sounds / mic bumps
HALLUCINATION_PHRASES = {
    "thank you",
    "thank you.",
    "thanks for watching",
    "thanks for watching.",
    "you",
    "you.",
    "bye",
    "bye.",
    "mbc",
    "subtitles by",
    "amara.org",
    "...",
}


def register_cuda_dll_dirs() -> list[str]:
    """Ensure pip-installed nvidia cuBLAS/cuDNN DLLs are discoverable by CTranslate2 on Windows."""
    added: list[str] = []
    try:
        import nvidia  # type: ignore

        for base in getattr(nvidia, "__path__", []):
            for bin_dir in pathlib.Path(base).rglob("bin"):
                if bin_dir.is_dir():
                    s = str(bin_dir)
                    if hasattr(os, "add_dll_directory"):
                        try:
                            os.add_dll_directory(s)
                        except OSError:
                            pass
                    if s not in os.environ.get("PATH", ""):
                        os.environ["PATH"] = s + os.pathsep + os.environ.get("PATH", "")
                    added.append(s)
    except ImportError:
        pass
    return added


class StreamingSileroVAD:
    """Stateful frame-by-frame Silero VAD (512 samples @ 16 kHz = 32 ms per step)."""

    NUM_SAMPLES = 512
    CONTEXT_SAMPLES = 64

    def __init__(self) -> None:
        from faster_whisper.vad import get_vad_model

        self._model = get_vad_model()
        self._session = self._model.session
        self.reset()

    def reset(self) -> None:
        self._h = np.zeros((1, 1, 128), dtype=np.float32)
        self._c = np.zeros((1, 1, 128), dtype=np.float32)
        self._context = np.zeros((1, self.CONTEXT_SAMPLES), dtype=np.float32)

    def prob(self, frame_512: np.ndarray) -> float:
        x = np.asarray(frame_512, dtype=np.float32).reshape(1, self.NUM_SAMPLES)
        inp = np.concatenate([self._context, x], axis=1)
        out, self._h, self._c = self._session.run(
            None,
            {"input": inp, "h": self._h, "c": self._c},
        )
        self._context = x[:, -self.CONTEXT_SAMPLES :]
        return float(out.reshape(-1)[0])


@dataclass
class Utterance:
    audio_f32: np.ndarray
    sample_rate: int
    started_at: float  # wall-clock epoch time when speech actually began
    ended_at: float  # wall-clock epoch time when speech ended (before trailing silence)
    closed_at: float  # wall-clock epoch time when silence threshold completed


@dataclass
class TranscriptResult:
    text: str
    words: list[WordTimestamp]
    language: str
    avg_no_speech_prob: float
    duration_sec: float
    is_valid: bool
    discard_reason: str = ""


def write_wav(path: Path, audio_f32: np.ndarray, sample_rate: int = 16000) -> None:
    clipped = np.clip(audio_f32, -1.0, 1.0)
    pcm16 = (clipped * 32767.0).astype(np.int16)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm16.tobytes())


class LocalTranscriber:
    """Lazy-loaded GPU faster-whisper transcriber."""

    def __init__(self, cfg: WhisperConfig) -> None:
        self.cfg = cfg
        self._model = None
        self._lock = threading.Lock()
        self.active_device = cfg.device

    def load(self) -> None:
        with self._lock:
            if self._model is not None:
                return
            os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
            register_cuda_dll_dirs()
            from faster_whisper import WhisperModel

            device = self.cfg.device
            compute = self.cfg.compute_type
            if device == "cuda":
                try:
                    import ctranslate2

                    if ctranslate2.get_cuda_device_count() == 0:
                        log.warning("No CUDA device found by CTranslate2; falling back to CPU int8.")
                        device, compute = "cpu", "int8"
                except Exception:
                    device, compute = "cpu", "int8"

            log.info("Loading faster-whisper model=%s device=%s compute=%s...", self.cfg.model, device, compute)
            try:
                self._model = WhisperModel(self.cfg.model, device=device, compute_type=compute)
                self.active_device = device
            except Exception as exc:
                if device == "cuda":
                    log.warning("CUDA Whisper load failed (%s); falling back to CPU int8.", exc)
                    self._model = WhisperModel(self.cfg.model, device="cpu", compute_type="int8")
                    self.active_device = "cpu"
                else:
                    raise
            log.info("Whisper model ready on %s.", self.active_device)

    def unload(self) -> None:
        with self._lock:
            self._model = None

    def transcribe_full_session(self, wav_path: Path) -> list[dict]:
        """Fast full-session GPU transcription on mic.wav for unclipped footage-aligned speech spans."""
        if not wav_path.exists() or wav_path.stat().st_size <= 128:
            return []
        self.load()
        assert self._model is not None
        with wave.open(str(wav_path), "rb") as wf:
            raw = wf.readframes(wf.getnframes())
            sr = wf.getframerate()
        if not raw:
            return []
        audio_f32 = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
        if sr != 16000 or len(audio_f32) < 4000:
            return []

        segments_iter, _info = self._model.transcribe(
            audio_f32,
            language=self.cfg.language or None,
            beam_size=5,
            word_timestamps=True,
            vad_filter=True,
            vad_parameters={"min_silence_duration_ms": 900, "speech_pad_ms": 250},
            condition_on_previous_text=False,
        )
        raw_segs: list[dict] = []
        for seg in segments_iter:
            txt = (seg.text or "").strip()
            if not txt:
                continue
            nsp = float(getattr(seg, "no_speech_prob", 0.0))
            if txt.lower() in HALLUCINATION_PHRASES or (nsp > self.cfg.max_no_speech_prob and len(txt.split()) <= 3):
                continue
            # Use exact word boundaries so silent gaps never inflate span start/end
            seg_start = float(seg.words[0].start) if seg.words else float(seg.start)
            seg_end = float(seg.words[-1].end) if seg.words else float(seg.end)
            words = [
                {
                    "word": (w.word or "").strip(),
                    "start": round(float(w.start) - seg_start, 3),
                    "end": round(float(w.end) - seg_start, 3),
                    "abs_start": round(float(w.start), 3),
                    "abs_end": round(float(w.end), 3),
                    "probability": round(float(getattr(w, "probability", 1.0)), 3),
                }
                for w in (seg.words or [])
            ]
            raw_segs.append(
                {
                    "start": round(seg_start, 3),
                    "end": round(seg_end, 3),
                    "text": txt,
                    "words": words,
                }
            )

        # Merge adjacent segments separated by < 1.2s pause into cohesive commentary spans (up to ~18s)
        merged: list[dict] = []
        for seg in raw_segs:
            if (
                merged
                and (seg["start"] - merged[-1]["end"]) <= 1.2
                and (seg["end"] - merged[-1]["start"]) <= 18.0
            ):
                prev = merged[-1]
                prev["text"] = (prev["text"] + " " + seg["text"]).strip()
                prev["end"] = seg["end"]
                base = prev["start"]
                for w in seg["words"]:
                    w_copy = dict(w)
                    w_copy["start"] = round(w["abs_start"] - base, 3)
                    w_copy["end"] = round(w["abs_end"] - base, 3)
                    prev["words"].append(w_copy)
            else:
                merged.append(seg)
        return merged

    def transcribe(
        self,
        audio_f32: np.ndarray,
        sample_rate: int = 16000,
        start_word_enabled: bool = False,
        start_words: Optional[list[str]] = None,
    ) -> TranscriptResult:
        self.load()
        assert self._model is not None

        duration_sec = float(len(audio_f32)) / float(sample_rate)
        segments_iter, info = self._model.transcribe(
            audio_f32,
            language=self.cfg.language or None,
            beam_size=5,
            word_timestamps=True,
            vad_filter=False,  # Already gated by streaming Silero VAD
            condition_on_previous_text=False,
        )

        texts: list[str] = []
        words: list[WordTimestamp] = []
        no_speech_probs: list[float] = []

        for seg in segments_iter:
            seg_text = (seg.text or "").strip()
            if seg_text:
                texts.append(seg_text)
            no_speech_probs.append(float(getattr(seg, "no_speech_prob", 0.0)))
            if seg.words:
                for w in seg.words:
                    words.append(
                        WordTimestamp(
                            word=(w.word or "").strip(),
                            start=float(w.start),
                            end=float(w.end),
                            probability=float(getattr(w, "probability", 1.0)),
                        )
                    )

        full_text = " ".join(texts).strip()
        avg_no_speech = float(np.mean(no_speech_probs)) if no_speech_probs else 1.0
        cleaned_lower = re.sub(r"\s+", " ", full_text.lower()).strip()

        if not cleaned_lower:
            return TranscriptResult(
                text="",
                words=[],
                language=getattr(info, "language", self.cfg.language),
                avg_no_speech_prob=avg_no_speech,
                duration_sec=duration_sec,
                is_valid=False,
                discard_reason="empty_transcript",
            )

        if cleaned_lower in HALLUCINATION_PHRASES or (
            avg_no_speech > self.cfg.max_no_speech_prob and len(cleaned_lower.split()) <= 3
        ):
            return TranscriptResult(
                text=full_text,
                words=words,
                language=getattr(info, "language", self.cfg.language),
                avg_no_speech_prob=avg_no_speech,
                duration_sec=duration_sec,
                is_valid=False,
                discard_reason=f"likely_hallucination(no_speech={avg_no_speech:.2f})",
            )

        if start_word_enabled and start_words:
            first_tokens = re.findall(r"[a-z0-9']+", cleaned_lower)
            allowed = {w.lower() for w in start_words}
            if not first_tokens or first_tokens[0] not in allowed:
                return TranscriptResult(
                    text=full_text,
                    words=words,
                    language=getattr(info, "language", self.cfg.language),
                    avg_no_speech_prob=avg_no_speech,
                    duration_sec=duration_sec,
                    is_valid=False,
                    discard_reason="missing_start_word",
                )
            # Strip trigger phrase ("note here", "note this", "mark here", "note", etc.)
            # Bare trigger phrases like "note here" are valid empty-text pins for timeline review!
            stripped = re.sub(
                rf"^\s*{re.escape(first_tokens[0])}(?:\s+(?:here|this|that|it))?[\s,.:-]*",
                "",
                full_text,
                flags=re.I,
            ).strip()
            full_text = stripped

        return TranscriptResult(
            text=full_text,
            words=words,
            language=getattr(info, "language", self.cfg.language),
            avg_no_speech_prob=avg_no_speech,
            duration_sec=duration_sec,
            is_valid=True,
        )


def resolve_input_device(device_name_substr: str) -> tuple[Optional[int], str]:
    """Find matching input device index by substring, or None for system default."""
    devices = sd.query_devices()
    if device_name_substr:
        target = device_name_substr.lower()
        for idx, dev in enumerate(devices):
            if dev["max_input_channels"] > 0 and target in dev["name"].lower():
                return idx, str(dev["name"])
    default_idx = sd.default.device[0]
    if default_idx is not None and default_idx >= 0:
        return int(default_idx), str(devices[default_idx]["name"])
    return None, "default"


class VoiceTriggerListener:
    """Listens to the microphone while armed, firing callbacks on speech start and utterance end."""

    FRAME_SAMPLES = 512  # 32 ms at 16 kHz

    def __init__(
        self,
        cfg: AudioConfig,
        on_speech_start: Callable[[float], None],
        on_utterance_ready: Callable[[Utterance], None],
        on_raw_chunk: Optional[Callable[[np.ndarray], None]] = None,
    ) -> None:
        self.cfg = cfg
        self.on_speech_start = on_speech_start
        self.on_utterance_ready = on_utterance_ready
        self.on_raw_chunk = on_raw_chunk
        self._armed = threading.Event()
        self._muted = threading.Event()
        self._stop = threading.Event()
        self._audio_q: queue.Queue[np.ndarray] = queue.Queue(maxsize=250)
        self._stream: Optional[sd.InputStream] = None
        self._worker: Optional[threading.Thread] = None
        self._vad: Optional[StreamingSileroVAD] = None
        self.device_name_resolved = ""

    @property
    def is_armed(self) -> bool:
        return self._armed.is_set()

    @property
    def is_muted(self) -> bool:
        return self._muted.is_set()

    def set_muted(self, muted: bool) -> None:
        if muted:
            self._muted.set()
        else:
            self._muted.clear()

    def set_armed(self, armed: bool) -> None:
        if armed:
            self._armed.set()
        else:
            self._armed.clear()

    def start(self) -> None:
        if self._worker is not None:
            return
        self._stop.clear()
        self._vad = StreamingSileroVAD()
        dev_idx, dev_name = resolve_input_device(self.cfg.device_name)
        self.device_name_resolved = dev_name
        log.info("Opening microphone stream: [%s] %s @ %d Hz", dev_idx, dev_name, self.cfg.sample_rate)

        self._stream = sd.InputStream(
            device=dev_idx,
            samplerate=self.cfg.sample_rate,
            channels=1,
            dtype="float32",
            blocksize=self.FRAME_SAMPLES,
            callback=self._audio_callback,
        )
        self._stream.start()
        self._worker = threading.Thread(target=self._process_loop, name="vad-listener", daemon=True)
        self._worker.start()

    def stop(self) -> None:
        self._stop.set()
        self._armed.clear()
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:
                pass
            self._stream = None
        if self._worker is not None:
            self._worker.join(timeout=2.0)
            self._worker = None

    def _audio_callback(self, indata: np.ndarray, frames: int, time_info, status) -> None:
        if status:
            log.debug("Audio input status: %s", status)
        if not self._armed.is_set():
            return
        muted = self._muted.is_set()
        # Keep mic.wav 100% time-aligned with session.mkv by writing silence while muted
        chunk = np.zeros(len(indata), dtype=np.float32) if muted else indata[:, 0].copy()
        if self.on_raw_chunk is not None:
            try:
                self.on_raw_chunk(chunk)
            except Exception:
                pass
        if muted:
            return
        try:
            self._audio_q.put_nowait(chunk)
        except queue.Full:
            pass

    def _process_loop(self) -> None:
        assert self._vad is not None
        frame_ms = (self.FRAME_SAMPLES / float(self.cfg.sample_rate)) * 1000.0
        # Keep ~800 ms of pre-speech audio so the first word ("note...", etc.) is NEVER clipped!
        pre_frames = collections.deque(maxlen=max(12, int(800.0 / frame_ms)))
        pending_speech_frames: list[np.ndarray] = []
        active_frames: list[np.ndarray] = []

        in_speech = False
        speech_ms = 0.0
        silence_ms = 0.0
        speech_started_at = 0.0
        last_voice_at = 0.0
        last_discord_check = 0.0
        discord_muted = False

        while not self._stop.is_set():
            if not self._armed.is_set():
                if in_speech:
                    # Disarmed mid-speech: discard cleanly
                    in_speech = False
                    active_frames.clear()
                    pending_speech_frames.clear()
                    self._vad.reset()
                # Drain any queued frames
                while not self._audio_q.empty():
                    try:
                        self._audio_q.get_nowait()
                    except queue.Empty:
                        break
                time.sleep(0.05)
                continue

            # Optional Discord call check (cached every 3 seconds)
            now = time.time()
            if self.cfg.ignore_during_discord_call and (now - last_discord_check > 3.0):
                last_discord_check = now
                discord_muted = is_discord_call_active()

            try:
                chunk = self._audio_q.get(timeout=0.1)
            except queue.Empty:
                continue

            if len(chunk) != self.FRAME_SAMPLES:
                continue
            if discord_muted:
                if in_speech:
                    in_speech = False
                    active_frames.clear()
                    pending_speech_frames.clear()
                    self._vad.reset()
                continue

            rms = float(np.sqrt(np.mean(chunk * chunk)))
            prob = self._vad.prob(chunk) if rms >= self.cfg.min_rms or in_speech else 0.0
            is_voice = prob >= self.cfg.vad_threshold and rms >= self.cfg.min_rms

            if not in_speech:
                if is_voice:
                    pending_speech_frames.append(chunk)
                    speech_ms += frame_ms
                    if speech_ms >= self.cfg.min_speech_ms:
                        in_speech = True
                        silence_ms = 0.0
                        now = time.time()
                        speech_started_at = now - (len(pending_speech_frames) * frame_ms / 1000.0)
                        last_voice_at = now
                        active_frames = list(pre_frames) + pending_speech_frames
                        pending_speech_frames = []
                        pre_frames.clear()
                        log.info("Speech started (VAD=%.2f, RMS=%.4f)", prob, rms)
                        try:
                            self.on_speech_start(speech_started_at)
                        except Exception as exc:
                            log.error("on_speech_start failed: %s", exc)
                else:
                    if pending_speech_frames:
                        for f in pending_speech_frames:
                            pre_frames.append(f)
                        pending_speech_frames.clear()
                    speech_ms = 0.0
                    pre_frames.append(chunk)
            else:
                active_frames.append(chunk)
                now = time.time()
                if is_voice:
                    silence_ms = 0.0
                    last_voice_at = now
                else:
                    silence_ms += frame_ms

                total_speech_sec = (len(active_frames) * frame_ms) / 1000.0
                if silence_ms >= self.cfg.silence_end_ms or total_speech_sec >= self.cfg.max_speech_sec:
                    audio_f32 = np.concatenate(active_frames, axis=0)
                    utt = Utterance(
                        audio_f32=audio_f32,
                        sample_rate=self.cfg.sample_rate,
                        started_at=speech_started_at,
                        ended_at=last_voice_at,
                        closed_at=now,
                    )
                    log.info(
                        "Speech ended (%.1fs audio, %.0fms trailing silence)",
                        len(audio_f32) / float(self.cfg.sample_rate),
                        silence_ms,
                    )
                    in_speech = False
                    speech_ms = 0.0
                    silence_ms = 0.0
                    active_frames = []
                    self._vad.reset()
                    try:
                        self.on_utterance_ready(utt)
                    except Exception as exc:
                        log.error("on_utterance_ready failed: %s", exc)
