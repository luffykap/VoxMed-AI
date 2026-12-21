"""
api/twilio_stream.py
--------------------
Twilio Bidirectional Media Streams WebSocket handler (1-hop, unlimited turns!).

Architecture:
  - /twilio/incoming returns a single <Connect><Stream url="wss://.../twilio/stream"/>
    TwiML response (1 HTTP hop total for the entire phone call — permanently eliminates
    Twilio Trial's 8-10 redirect hop limit and 5-second webhook timeout).
  - Incoming audio (8 kHz 8-bit G.711 mu-law Base64) is decoded to 16-bit PCM,
    segmented via lightweight RMS Voice Activity Detection (VAD), and transcribed via
    Groq Whisper (whisper-large-v3-turbo) rotating across configured GROQ_API_KEYs.
  - Conversation state reuses ConversationOrchestrator unchanged (all 4 languages,
    multi-hospital isolation, 15-entry LLM failover, atomic NeonDB slot locking).
  - Outgoing replies are synthesized via gTTS (with optional edge-tts fallback),
    resampled to 8 kHz mono 16-bit PCM via self-contained PyAV (zero system ffmpeg
    dependency required on Render), encoded to G.711 mu-law, and streamed back over
    the same WebSocket with barge-in (`clear`) and completion (`mark`) support.
  - Emergency Press-0 / spoken "Emergency" closes the stream after marking the CallSid
    so Twilio's <Connect action="/twilio/stream_ended"> immediately issues <Dial> to
    RECEPTIONIST_PHONE.
"""

from __future__ import annotations

import asyncio
import base64
import collections
import io
import json
import math
import os
import struct
import time
import wave
from typing import Any

import httpx
from fastapi import APIRouter, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse
from twilio.twiml.voice_response import Connect, Dial, Stream, VoiceResponse

import config
from database import get_hospital_by_id, resolve_hospital
from processing.orchestrator import ConversationOrchestrator
from utils.logger import get_logger

logger = get_logger(__name__)
router = APIRouter()

PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "https://voxmed-ai.onrender.com").rstrip("/")

# Tracks calls that requested Tier-1 Emergency transfer before closing the WebSocket
emergency_transfer_calls: set[str] = set()

# In-memory cache of pre-synthesized 8kHz mu-law bytes for static menus (0 ms greeting latency!)
_TTS_CACHE: dict[tuple[str, str], bytes] = {}

# Groq Whisper rate-limit cooldown tracker (key_index -> unix timestamp)
_whisper_cooldowns: dict[int, float] = {}
_WHISPER_COOLDOWN_SEC = 60.0


# ── Pure-Python + C-Accelerated G.711 mu-law Codec (Python 3.10 -> 3.13+) ────

try:
    import audioop as _audioop  # type: ignore[import-not-found]
except ImportError:
    _audioop = None


def _build_ulaw_decode_table() -> tuple[int, ...]:
    table: list[int] = []
    for byte in range(256):
        u = ~byte & 0xFF
        sign = u & 0x80
        exponent = (u >> 4) & 0x07
        mantissa = u & 0x0F
        sample = ((mantissa << 3) + 0x84) << exponent
        sample -= 0x84
        table.append(-sample if sign else sample)
    return tuple(table)


_ULAW_DECODE_TABLE = _build_ulaw_decode_table()


def ulaw_to_pcm16(ulaw_bytes: bytes) -> bytes:
    """Decode 8-bit G.711 mu-law bytes into signed 16-bit little-endian PCM."""
    if _audioop is not None:
        return _audioop.ulaw2lin(ulaw_bytes, 2)
    lut = _ULAW_DECODE_TABLE
    samples = [lut[b] for b in ulaw_bytes]
    return struct.pack(f"<{len(samples)}h", *samples)


def _encode_one_ulaw(sample: int) -> int:
    bias = 0x84
    clip = 32635
    sign = 0x80 if sample < 0 else 0
    if sample < 0:
        sample = -sample
    if sample > clip:
        sample = clip
    sample += bias

    exponent = 7
    exp_mask = 0x4000
    while exponent > 0 and not (sample & exp_mask):
        exponent -= 1
        exp_mask >>= 1
    mantissa = (sample >> (exponent + 3)) & 0x0F
    return (~(sign | (exponent << 4) | mantissa)) & 0xFF


def pcm16_to_ulaw(pcm_bytes: bytes) -> bytes:
    """Encode signed 16-bit little-endian PCM into 8-bit G.711 mu-law bytes."""
    if _audioop is not None:
        return _audioop.lin2ulaw(pcm_bytes, 2)
    count = len(pcm_bytes) // 2
    samples = struct.unpack(f"<{count}h", pcm_bytes[: count * 2])
    return bytes(_encode_one_ulaw(s) for s in samples)


def pcm16_rms(pcm_bytes: bytes) -> float:
    """Compute root-mean-square amplitude of a 16-bit PCM frame."""
    if not pcm_bytes:
        return 0.0
    if _audioop is not None:
        return float(_audioop.rms(pcm_bytes, 2))
    count = len(pcm_bytes) // 2
    if count == 0:
        return 0.0
    samples = struct.unpack(f"<{count}h", pcm_bytes[: count * 2])
    return math.sqrt(sum(s * s for s in samples) / count)


def pcm16_to_wav(pcm_bytes: bytes, sample_rate: int = 8000) -> bytes:
    """Wrap raw 16-bit mono PCM bytes with a standard 44-byte WAV header."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    return buf.getvalue()


# ── Speech-to-Text: Groq Whisper (whisper-large-v3-turbo, 4-key rotation) ────

def _get_groq_keys() -> list[str]:
    keys: list[str] = []
    for env_name in ("GROQ_API_KEY", "GROQ_API_KEY_2", "GROQ_API_KEY_3", "GROQ_API_KEY_4"):
        val = os.getenv(env_name, "").strip()
        if val and val not in keys:
            keys.append(val)
    return keys


# Common Whisper phantom outputs produced on silent/static phone audio
_WHISPER_PHANTOMS = {
    "", ".", "..", "...", "thank you", "thank you.", "thanks for watching",
    "thanks for watching.", "you", "you.", "mbc", "subtitles by", "amara.org",
}


async def transcribe_pcm_groq(
    pcm_bytes: bytes,
    lang_code: str | None = None,
    prompt_hint: str | None = None,
) -> str:
    """Transcribe 8 kHz mono 16-bit PCM via Groq Whisper API with 4-key failover."""
    keys = _get_groq_keys()
    if not keys:
        logger.error("MediaStream STT: No GROQ_API_KEY configured!")
        return ""

    wav_bytes = pcm16_to_wav(pcm_bytes, sample_rate=8000)
    data: dict[str, Any] = {
        "model": "whisper-large-v3-turbo",
        "response_format": "json",
        "temperature": "0.0",
    }
    if lang_code in ("en", "hi", "kn", "te"):
        data["language"] = lang_code
    if prompt_hint:
        data["prompt"] = prompt_hint

    now = time.time()
    async with httpx.AsyncClient(timeout=8.0) as client:
        for idx, api_key in enumerate(keys):
            if now < _whisper_cooldowns.get(idx, 0):
                continue
            try:
                t0 = time.perf_counter()
                resp = await client.post(
                    "https://api.groq.com/openai/v1/audio/transcriptions",
                    headers={"Authorization": f"Bearer {api_key}"},
                    files={"file": ("speech.wav", wav_bytes, "audio/wav")},
                    data=data,
                )
                if resp.status_code == 429:
                    _whisper_cooldowns[idx] = time.time() + _WHISPER_COOLDOWN_SEC
                    logger.warning("Groq Whisper key #%d rate-limited (429); trying next key", idx + 1)
                    continue
                resp.raise_for_status()
                text = (resp.json().get("text") or "").strip()
                ms = (time.perf_counter() - t0) * 1000
                logger.info("MediaStream STT (key#%d, %.0fms, lang=%s): %r", idx + 1, ms, lang_code, text)
                if text.lower().strip(" .!?,") in _WHISPER_PHANTOMS and len(pcm_bytes) < 16000:
                    return ""
                return text
            except Exception as exc:
                _whisper_cooldowns[idx] = time.time() + 15.0
                logger.warning("Groq Whisper key #%d failed: %s", idx + 1, exc)
                continue

    return ""


# ── Text-to-Speech: gTTS + PyAV 8 kHz mu-law (Zero system ffmpeg needed!) ────

def _mp3_bytes_to_ulaw_8khz(mp3_bytes: bytes) -> bytes:
    """Decode MP3 bytes into 8 kHz mono G.711 mu-law using self-contained PyAV (exact sample slice)."""
    import av

    container = av.open(io.BytesIO(mp3_bytes), format="mp3")
    resampler = av.AudioResampler(format="s16", layout="mono", rate=8000)
    pcm = bytearray()
    for frame in container.decode(audio=0):
        for rframe in resampler.resample(frame):
            pcm.extend(bytes(rframe.planes[0])[: rframe.samples * 2])
    for rframe in resampler.resample(None):
        pcm.extend(bytes(rframe.planes[0])[: rframe.samples * 2])
    container.close()
    return pcm16_to_ulaw(bytes(pcm))


def _gtts_sync_to_ulaw(text: str, lang_code: str) -> bytes:
    from gtts import gTTS

    gtts_lang = lang_code if lang_code in ("en", "hi", "kn", "te") else "en"
    buf = io.BytesIO()
    gTTS(text=text, lang=gtts_lang, tld="co.in", slow=False).write_to_fp(buf)
    return _mp3_bytes_to_ulaw_8khz(buf.getvalue())


async def synthesize_to_ulaw(text: str, lang_code: str = "en", cache: bool = False) -> bytes:
    """Synthesize spoken reply into 8 kHz G.711 mu-law bytes (async, non-blocking)."""
    key = (lang_code, text)
    if cache and key in _TTS_CACHE:
        return _TTS_CACHE[key]

    t0 = time.perf_counter()
    try:
        ulaw = await asyncio.to_thread(_gtts_sync_to_ulaw, text, lang_code)
    except Exception as exc:
        logger.warning("gTTS failed (%s); attempting edge-tts fallback", exc)
        import edge_tts

        voice_map = {
            "en": "en-IN-NeerjaNeural",
            "hi": "hi-IN-SwaraNeural",
            "kn": "kn-IN-SapnaNeural",
            "te": "te-IN-ShrutiNeural",
        }
        comm = edge_tts.Communicate(text, voice=voice_map.get(lang_code, "en-IN-NeerjaNeural"))
        mp3 = bytearray()
        async for chunk in comm.stream():
            if chunk["type"] == "audio":
                mp3.extend(chunk["data"])
        ulaw = await asyncio.to_thread(_mp3_bytes_to_ulaw_8khz, bytes(mp3))

    ms = (time.perf_counter() - t0) * 1000
    logger.debug("MediaStream TTS [%s] %.0fms -> %d ulaw bytes (%.2fs)", lang_code, ms, len(ulaw), len(ulaw) / 8000.0)
    if cache and ulaw:
        _TTS_CACHE[key] = ulaw
    return ulaw


# ── TwiML Helpers for 1-Hop Stream Entry & Post-Stream Emergency Transfer ────

def build_stream_connect_twiml(request: Request, call_sid: str) -> str:
    """Return single-hop TwiML connecting the call to our bidirectional WebSocket."""
    base = os.getenv("PUBLIC_BASE_URL", PUBLIC_BASE_URL).rstrip("/")
    if not base:
        base = str(request.base_url).rstrip("/")
    ws_base = base.replace("https://", "wss://").replace("http://", "ws://")

    response = VoiceResponse()
    connect = Connect(action=f"{base}/twilio/stream_ended", method="POST")
    stream = Stream(url=f"{ws_base}/twilio/stream")
    stream.parameter(name="call_sid", value=call_sid)
    connect.append(stream)
    response.append(connect)
    return str(response)


@router.api_route("/twilio/stream_incoming", methods=["GET", "POST", "HEAD"])
async def twilio_stream_incoming(request: Request):
    """Explicit 1-hop Media Streams entry endpoint."""
    form_data = await request.form()
    call_sid = form_data.get("CallSid") or request.query_params.get("CallSid", "")
    logger.info("Incoming Twilio Media Stream call | CallSid=%s", call_sid)
    twiml = build_stream_connect_twiml(request, call_sid)
    return HTMLResponse(content=twiml, media_type="application/xml")


@router.api_route("/twilio/stream_ended", methods=["GET", "POST", "HEAD"])
async def twilio_stream_ended(request: Request):
    """Invoked by Twilio after <Connect><Stream> closes (handles Emergency <Dial> or clean <Hangup>)."""
    form_data = await request.form()
    call_sid = form_data.get("CallSid") or request.query_params.get("CallSid", "")
    logger.info("MediaStream stream_ended | CallSid=%s | form=%s", call_sid, dict(form_data))
    response = VoiceResponse()

    if call_sid in emergency_transfer_calls:
        emergency_transfer_calls.discard(call_sid)
        receptionist_phone = os.getenv("RECEPTIONIST_PHONE", "+1234567890")
        base = os.getenv("PUBLIC_BASE_URL", PUBLIC_BASE_URL).rstrip("/")
        logger.info("MediaStream Emergency Dial | CallSid=%s | Dial=%s", call_sid, receptionist_phone)
        dial = Dial(action=f"{base}/twilio/emergency_transfer_status", method="POST", timeout=20)
        dial.number(receptionist_phone)
        response.append(dial)
    else:
        logger.info("MediaStream Call Completed | CallSid=%s -> Hangup", call_sid)
        response.hangup()

    return HTMLResponse(content=str(response), media_type="application/xml")


# ── Bidirectional Twilio Media Streams WebSocket Session ─────────────────────

class _StreamCallSession:
    """Manages audio VAD, DTMF, TTS playback, and VoxMed AI state for one live call."""

    # VAD tuning constants (8 kHz phone audio, 20 ms per Twilio media packet = 160 samples)
    FRAME_MS = 20
    MIN_SPEECH_RMS = 420.0
    BARGE_IN_RMS = 1900.0
    START_SPEECH_FRAMES = 3      # 60 ms speech to start recording
    BARGE_IN_FRAMES = 7          # 140 ms loud caller voice to barge in over bot
    END_SILENCE_FRAMES = 44      # 880 ms silence to finalize utterance
    MIN_UTTERANCE_FRAMES = 14    # 280 ms minimum speech to send to Whisper
    MAX_UTTERANCE_FRAMES = 500   # 10 s safety cap per utterance
    SILENCE_RETRY_SEC = 10.0
    MAX_SILENCE_RETRIES = 2

    def __init__(self, ws: WebSocket):
        self.ws = ws
        self.stream_sid: str = ""
        self.call_sid: str = ""

        # High-level IVR stage: initial -> hospital -> conversation
        self.stage: str = "initial"
        self.language: str = "English"
        self.lang_code: str = "en"
        self.dm: ConversationOrchestrator | None = None

        # Playback & synchronization state
        self.bot_speaking: bool = False
        self.processing_turn: bool = False
        self.closing: bool = False
        self._mark_seq: int = 0
        self._expected_mark: str = ""
        self._mark_done_event = asyncio.Event()
        self._send_lock = asyncio.Lock()

        # VAD state
        self._noise_floor: float = 120.0
        self._pre_roll: collections.deque[bytes] = collections.deque(maxlen=12)
        self._speech_buf = bytearray()
        self._in_speech: bool = False
        self._voiced_streak: int = 0
        self._barge_streak: int = 0
        self._silence_streak: int = 0
        self._speech_frames: int = 0
        self._last_activity_ts: float = time.time()
        self._silence_retries: int = 0
        self._turn_task: asyncio.Task | None = None

    async def send_clear(self) -> None:
        if not self.stream_sid:
            return
        async with self._send_lock:
            try:
                await self.ws.send_json({"event": "clear", "streamSid": self.stream_sid})
            except Exception:
                pass
        self.bot_speaking = False

    async def speak(self, text: str, lang_code: str | None = None, cache: bool = False, wait_done: bool = False) -> None:
        """Synthesize and stream audio to Twilio, tagging end-of-playback with a mark."""
        if not text or not self.stream_sid:
            return
        lang = lang_code or self.lang_code
        ulaw_audio = await synthesize_to_ulaw(text, lang_code=lang, cache=cache)
        if not ulaw_audio:
            return

        self._mark_seq += 1
        mark_name = f"m_{self._mark_seq}"
        self._expected_mark = mark_name
        self._mark_done_event.clear()
        self.bot_speaking = True

        # Stream in 1600-byte (200 ms) chunks for smooth Twilio jitter-buffer playback
        chunk_size = 1600
        async with self._send_lock:
            try:
                for offset in range(0, len(ulaw_audio), chunk_size):
                    chunk = ulaw_audio[offset : offset + chunk_size]
                    await self.ws.send_json({
                        "event": "media",
                        "streamSid": self.stream_sid,
                        "media": {"payload": base64.b64encode(chunk).decode("ascii")},
                    })
                await self.ws.send_json({
                    "event": "mark",
                    "streamSid": self.stream_sid,
                    "mark": {"name": mark_name},
                })
            except Exception as exc:
                logger.warning("MediaStream send failed | CallSid=%s | %s", self.call_sid, exc)
                self.bot_speaking = False
                return

        if wait_done:
            # Wait for Twilio to confirm audio finished playing before closing the socket
            expected_sec = max(2.0, (len(ulaw_audio) / 8000.0) + 2.5)
            try:
                await asyncio.wait_for(self._mark_done_event.wait(), timeout=expected_sec)
            except asyncio.TimeoutError:
                pass

    def _reset_vad(self) -> None:
        self._speech_buf.clear()
        self._in_speech = False
        self._voiced_streak = 0
        self._barge_streak = 0
        self._silence_streak = 0
        self._speech_frames = 0

    async def handle_start(self, data: dict) -> None:
        from api.twilio_routes import _PHRASES

        start_info = data.get("start") or {}
        self.stream_sid = data.get("streamSid") or start_info.get("streamSid", "")
        custom = start_info.get("customParameters") or {}
        self.call_sid = custom.get("call_sid") or start_info.get("callSid", "")
        logger.info("MediaStream started | CallSid=%s | StreamSid=%s", self.call_sid, self.stream_sid)

        greeting = (
            "Welcome to VoxMed AI. If this is a medical emergency, press 0 or say emergency to connect "
            "directly with our human receptionist. "
            + _PHRASES["en"]["greeting_suffix"]
        )
        self._last_activity_ts = time.time()
        await self.speak(greeting, lang_code="en", cache=True)

    async def handle_mark(self, data: dict) -> None:
        name = (data.get("mark") or {}).get("name", "")
        if name == self._expected_mark:
            self.bot_speaking = False
            self._last_activity_ts = time.time()
            self._mark_done_event.set()

    async def handle_dtmf(self, digit: str) -> None:
        if self.closing or not digit:
            return
        logger.info("MediaStream DTMF | CallSid=%s | Stage=%s | Digit=%s", self.call_sid, self.stage, digit)
        self._silence_retries = 0
        self._last_activity_ts = time.time()
        self._reset_vad()
        if self.bot_speaking:
            await self.send_clear()

        # Cancel any in-flight STT turn if user pressed a key
        if self._turn_task and not self._turn_task.done():
            self._turn_task.cancel()

        self._turn_task = asyncio.create_task(self._process_input(digits=digit, speech=""))

    async def handle_media(self, payload_b64: str) -> None:
        if self.closing or self.processing_turn or not payload_b64:
            return

        ulaw = base64.b64decode(payload_b64)
        pcm = ulaw_to_pcm16(ulaw)
        rms = pcm16_rms(pcm)

        # While bot is speaking, ignore soft echo; only barge in on clear loud voice
        if self.bot_speaking:
            if rms > self.BARGE_IN_RMS:
                self._barge_streak += 1
                self._pre_roll.append(pcm)
                if self._barge_streak >= self.BARGE_IN_FRAMES:
                    logger.debug("MediaStream barge-in detected | CallSid=%s | rms=%.0f", self.call_sid, rms)
                    await self.send_clear()
                    self._in_speech = True
                    self._speech_buf.clear()
                    for fr in self._pre_roll:
                        self._speech_buf.extend(fr)
                    self._speech_frames = len(self._pre_roll)
                    self._silence_streak = 0
                    self._barge_streak = 0
            else:
                self._barge_streak = 0
                self._pre_roll.append(pcm)
            return

        threshold = max(self.MIN_SPEECH_RMS, self._noise_floor * 2.6)

        if not self._in_speech:
            self._pre_roll.append(pcm)
            if rms > threshold:
                self._voiced_streak += 1
                if self._voiced_streak >= self.START_SPEECH_FRAMES:
                    self._in_speech = True
                    self._speech_buf.clear()
                    for fr in self._pre_roll:
                        self._speech_buf.extend(fr)
                    self._speech_frames = len(self._pre_roll)
                    self._silence_streak = 0
                    self._voiced_streak = 0
            else:
                self._voiced_streak = 0
                # Slowly adapt ambient noise floor during quiet frames
                self._noise_floor = min(320.0, 0.96 * self._noise_floor + 0.04 * rms)
                # Handle prolonged silence while awaiting user input
                if (time.time() - self._last_activity_ts) > self.SILENCE_RETRY_SEC:
                    self._last_activity_ts = time.time()
                    asyncio.create_task(self._handle_silence_timeout())
        else:
            self._speech_buf.extend(pcm)
            self._speech_frames += 1
            if rms > threshold * 0.78:
                self._silence_streak = 0
            else:
                self._silence_streak += 1

            if self._silence_streak >= self.END_SILENCE_FRAMES or self._speech_frames >= self.MAX_UTTERANCE_FRAMES:
                # Trim trailing silence frames except a 160 ms tail
                trim_frames = max(0, self._silence_streak - 8)
                end_idx = len(self._speech_buf) - (trim_frames * 320)
                utterance_pcm = bytes(self._speech_buf[: max(0, end_idx)])
                voiced_count = self._speech_frames - self._silence_streak
                self._reset_vad()

                if voiced_count >= self.MIN_UTTERANCE_FRAMES and len(utterance_pcm) >= 3200:
                    self._silence_retries = 0
                    self._last_activity_ts = time.time()
                    self._turn_task = asyncio.create_task(self._transcribe_and_process(utterance_pcm))

    async def _handle_silence_timeout(self) -> None:
        from api.twilio_routes import _PHRASES

        if self.closing or self.processing_turn or self.bot_speaking or self._in_speech:
            return
        self._silence_retries += 1
        if self._silence_retries > self.MAX_SILENCE_RETRIES:
            logger.info("MediaStream closing due to repeated silence | CallSid=%s", self.call_sid)
            self.closing = True
            await self.speak("Thank you for calling VoxMed AI. Goodbye.", lang_code="en", wait_done=True)
            await self._close_ws()
            return
        prompt = _PHRASES.get(self.lang_code, _PHRASES["en"])["silence"]
        await self.speak(prompt, lang_code=self.lang_code, cache=True)

    async def _transcribe_and_process(self, pcm_bytes: bytes) -> None:
        self.processing_turn = True
        try:
            hint = None
            stt_lang = self.lang_code
            if self.stage == "initial":
                stt_lang = None
                hint = "English, Hindi, Kannada, Telugu, Emergency, zero, one, two, three, four"
            elif self.stage == "hospital":
                hint = "Apollo Hospital, Manipal Hospital, Fortis Hospital"

            transcript = await transcribe_pcm_groq(pcm_bytes, lang_code=stt_lang, prompt_hint=hint)
            if not transcript:
                return
            await self._process_input(digits="", speech=transcript)
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.exception("MediaStream turn error | CallSid=%s | %s", self.call_sid, exc)
        finally:
            self.processing_turn = False
            self._last_activity_ts = time.time()

    async def _trigger_emergency_transfer(self) -> None:
        emergency_transfer_calls.add(self.call_sid)
        self.closing = True
        logger.info("MediaStream Emergency Triggered | CallSid=%s", self.call_sid)
        await self.speak(
            "Please hold while we connect you directly to our human receptionist.",
            lang_code="en",
            cache=True,
            wait_done=True,
        )
        await self._close_ws()

    async def _process_input(self, digits: str = "", speech: str = "") -> None:
        from api.twilio_routes import _build_hospital_prompt, _resolve_initial_choice, active_calls

        self.processing_turn = True
        try:
            # Universal Tier-1 Emergency Escape (Press 0 at ANY stage)
            if digits == "0":
                await self._trigger_emergency_transfer()
                return

            if self.stage == "initial":
                choice = _resolve_initial_choice(digits, speech)
                if choice == "0":
                    await self._trigger_emergency_transfer()
                    return

                lang_table = {
                    "1": ("English", "en"),
                    "2": ("Hindi", "hi"),
                    "3": ("Kannada", "kn"),
                    "4": ("Telugu", "te"),
                }
                self.language, self.lang_code = lang_table.get(choice, ("English", "en"))
                self.stage = "hospital"
                logger.info("MediaStream Language Selected | CallSid=%s | %s", self.call_sid, self.language)
                hosp_prompt = _build_hospital_prompt(self.lang_code)
                await self.speak(hosp_prompt, lang_code=self.lang_code, cache=True)
                return

            if self.stage == "hospital":
                hospital = resolve_hospital(digits or speech) or get_hospital_by_id(1)
                hosp_id = hospital["id"] if hospital else 1
                hosp_name = hospital["name"] if hospital else "Apollo Hospital"
                logger.info("MediaStream Hospital Selected | CallSid=%s | %s (id=%s)", self.call_sid, hosp_name, hosp_id)

                self.dm = ConversationOrchestrator(
                    language=self.language,
                    hospital_id=hosp_id,
                    hospital_name=hosp_name,
                )
                active_calls[self.call_sid] = self.dm
                self.stage = "conversation"
                greeting = self.dm.get_greeting(lang_code=self.lang_code)
                await self.speak(greeting, lang_code=self.lang_code)
                return

            if self.stage == "conversation" and self.dm is not None:
                user_text = speech or digits
                if not user_text:
                    return
                logger.info("MediaStream User | CallSid=%s | Text=%r", self.call_sid, user_text)
                reply = await self.dm.process(user_text)
                logger.info("MediaStream AI   | CallSid=%s | Reply=%r | Finished=%s", self.call_sid, reply, self.dm.is_finished)

                if self.dm.is_finished:
                    self.closing = True
                    await self.speak(reply, lang_code=self.lang_code, wait_done=True)
                    active_calls.pop(self.call_sid, None)
                    await self._close_ws()
                else:
                    await self.speak(reply, lang_code=self.lang_code)
        finally:
            self.processing_turn = False
            self._last_activity_ts = time.time()

    async def _close_ws(self) -> None:
        try:
            await self.ws.close()
        except Exception:
            pass

    def cleanup(self) -> None:
        from api.twilio_routes import active_calls

        self.closing = True
        if self._turn_task and not self._turn_task.done():
            self._turn_task.cancel()
        if self.call_sid:
            active_calls.pop(self.call_sid, None)


@router.websocket("/twilio/stream")
async def twilio_media_stream_ws(websocket: WebSocket):
    """Bidirectional Twilio Media Streams WebSocket endpoint (1 hop for unlimited turns)."""
    subprotocols = websocket.scope.get("subprotocols") or []
    chosen_subprotocol = subprotocols[0] if subprotocols else None
    logger.info("MediaStream WS upgrade | requested_subprotocols=%s | chosen=%s", subprotocols, chosen_subprotocol)
    await websocket.accept(subprotocol=chosen_subprotocol)
    session = _StreamCallSession(websocket)
    try:
        while True:
            raw_msg = await websocket.receive_text()
            data = json.loads(raw_msg)
            event = data.get("event")

            if event == "connected":
                logger.debug("MediaStream WebSocket connected")
            elif event == "start":
                await session.handle_start(data)
            elif event == "media":
                media = data.get("media") or {}
                # Process only caller's inbound voice track
                if media.get("track", "inbound") == "inbound":
                    await session.handle_media(media.get("payload", ""))
            elif event == "dtmf":
                digit = (data.get("dtmf") or {}).get("digit", "")
                await session.handle_dtmf(digit)
            elif event == "mark":
                await session.handle_mark(data)
            elif event == "stop":
                logger.info("MediaStream stopped by Twilio | CallSid=%s", session.call_sid)
                break
    except WebSocketDisconnect:
        logger.info("MediaStream disconnected | CallSid=%s", session.call_sid)
    except Exception as exc:
        logger.exception("MediaStream WebSocket error | CallSid=%s | %s", session.call_sid, exc)
    finally:
        session.cleanup()
