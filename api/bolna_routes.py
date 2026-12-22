"""
api/bolna_routes.py
-------------------
OpenAI-compatible Custom LLM endpoint for Bolna AI (and Vapi / Retell / any OpenAI client).

Bolna Dashboard Configuration:
  - Provider  : Custom LLM / Other (OpenAI-compatible)
  - Base URL  : https://voxmed-ai.onrender.com/v1
  - Model     : voxmed-ai
  - API Key   : voxmed-bolna-key  (or set BOLNA_API_KEY on Render to enforce a custom secret)

How it works:
  - Bolna handles PSTN/+91 calling, Indian STT, Indian neural TTS, and barge-in with
    ZERO hop limits.
  - On every caller turn, Bolna sends POST /v1/chat/completions with stream=true and the
    growing OpenAI messages[] array.
  - This router maps each live call cleanly to its own stateful ConversationOrchestrator
    (via explicit call/execution IDs when present, or normalized message-prefix matching),
    auto-detects English / Hindi / Kannada / Telugu, resolves the hospital (Apollo /
    Manipal / Fortis), executes real bookings/cancellations/reschedules against NeonDB
    PostgreSQL, and streams back valid OpenAI SSE chunks ending with `data: [DONE]`.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import secrets
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, AsyncGenerator

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import JSONResponse, StreamingResponse

from database import get_all_hospitals, get_hospital_by_id, resolve_hospital
from processing.orchestrator import ConversationOrchestrator
from services.notifications import extract_bolna_caller_phone, mask_phone
from utils.logger import get_logger

logger = get_logger(__name__)
router = APIRouter()

_SESSION_TTL_SEC = 1200.0  # 20 minutes idle expiry


@dataclass
class _BolnaSession:
    session_id: str
    created_at: float = field(default_factory=time.time)
    last_used: float = field(default_factory=time.time)
    stage: str = "language"  # language -> hospital -> conversation
    language: str = "English"
    lang_code: str = "en"
    hospital_id: int | None = None
    hospital_name: str | None = None
    caller_phone: str | None = None
    dm: ConversationOrchestrator | None = None
    pending_utterance: str | None = None
    completed: bool = False
    keys: set[str] = field(default_factory=set)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    last_turn_key: tuple[int, str] | None = None
    last_turn_ts: float = 0.0
    last_turn_reply: str = ""
    last_turn_action: str | None = None


def _dedup_norm(text: str) -> str:
    return re.sub(r"[^\w\s]", "", (text or "").lower()).strip()


# Maps multiple lookup keys (explicit call_id, prefix hashes) -> _BolnaSession
_bolna_sessions: dict[str, _BolnaSession] = {}


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip().lower()


def _msg_content_to_str(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text", "")))
            elif isinstance(item, str):
                parts.append(item)
        return " ".join(parts)
    return str(content or "")


def _fingerprint(msgs: list[tuple[str, str]]) -> str:
    joined = "\n".join(f"{r}:{_norm(c)}" for r, c in msgs if c and c.strip())
    return "fp:" + hashlib.sha256(joined.encode("utf-8")).hexdigest()[:24]


def _cleanup_expired_sessions() -> None:
    now = time.time()
    dead_sessions = {
        id(s) for s in _bolna_sessions.values() if (now - s.last_used) > _SESSION_TTL_SEC
    }
    if not dead_sessions:
        return
    for k in [k for k, s in _bolna_sessions.items() if id(s) in dead_sessions]:
        _bolna_sessions.pop(k, None)


_EXPLICIT_LANG_SWITCH = re.compile(
    r"\b(?:speak|talk|switch|change(?:\s+language)?|reply|respond)\s+(?:in|to)\s+(english|hindi|kannada|telugu)\b"
    r"|\b(hindi\s+mein|kannada\s+alli|telugu\s+lo)\b",
    re.IGNORECASE,
)


def _detect_language(text: str, current_lang: str, current_code: str, allow_digits_and_script: bool = True) -> tuple[str, str]:
    """Detect Indian language during Stage 1 (digits/script/name), or ONLY on explicit switch mid-call.

    Never lets dates/times like '2 PM', '3 o'clock', or accidental Whisper Devanagari
    transcriptions hijack an already-chosen English/Kannada/Telugu call!
    """
    if not text:
        return current_lang, current_code

    lo = text.lower().strip()

    if not allow_digits_and_script:
        # Mid-call (Stage 2/3): ONLY switch if caller explicitly asks to change language
        m = _EXPLICIT_LANG_SWITCH.search(lo)
        if not m:
            return current_lang, current_code
        matched = (m.group(1) or m.group(2) or "").lower()
        if "hindi" in matched:
            return "Hindi", "hi"
        if "kannada" in matched:
            return "Kannada", "kn"
        if "telugu" in matched:
            return "Telugu", "te"
        if "english" in matched:
            return "English", "en"
        return current_lang, current_code

    # Stage 1 (initial language selection): native script, digits 1-4, or language name
    if re.search(r"[\u0900-\u097F]", text):
        return "Hindi", "hi"
    if re.search(r"[\u0C80-\u0CFF]", text):
        return "Kannada", "kn"
    if re.search(r"[\u0C00-\u0C7F]", text):
        return "Telugu", "te"

    if re.search(r"\b(hindi|हिंदी|हिन्दी|hinglish|2|two)\b", lo):
        return "Hindi", "hi"
    if re.search(r"\b(kannada|canara|ಕನ್ನಡ|3|three)\b", lo):
        return "Kannada", "kn"
    if re.search(r"\b(telugu|తెలుగు|4|four)\b", lo):
        return "Telugu", "te"
    if re.search(r"\b(english|1|one)\b", lo):
        return "English", "en"

    return current_lang, current_code


_HOSPITAL_ONLY_PATTERN = re.compile(
    r"^(?:i\s+want|select|choose|pick|for|at|in|please|hospital|the|my|is)?\s*"
    r"(?:apollo|manipal|fortis|अपोलो|मणिपाल|फोर्टिस|ಅಪೋಲೋ|ಮಣಿಪಾಲ್|ಫೋರ್ಟಿಸ್|అపోలో|మణిపాల్|ఫోర్టిస్|1|2|3)"
    r"(?:\s+hospital|\s+अस्पताल|\s+ಆಸ್ಪತ್ರೆ|\s+ఆసుపత్రి)?[\s.,!?]*$",
    re.IGNORECASE,
)

_EMERGENCY_PATTERN = re.compile(
    r"\b(emergency|heart attack|not breathing|unconscious|severe bleeding|ambulance|stroke|suicide|critical)\b"
    r"|(आपातकाल|इमरजेंसी|ಎಮರ್ಜೆನ್ಸಿ|ಅಪಘಾತ|అత్యవసర|ఎమర్జెన్సీ)",
    re.IGNORECASE,
)

_ASK_HOSPITAL_PROMPT = {
    "en": "Please select a hospital. Press 1 or say Apollo Hospital. Press 2 or say Manipal Hospital. Press 3 or say Fortis Hospital.",
    "hi": "कृपया अस्पताल चुनें। अपोलो हॉस्पिटल के लिए 1 दबाएं या नाम बोलें। मणिपाल हॉस्पिटल के लिए 2 दबाएं या नाम बोलें। फोर्टिस हॉस्पिटल के लिए 3 दबाएं या नाम बोलें।",
    "kn": "ದಯವಿಟ್ಟು ಆಸ್ಪತ್ರೆಯನ್ನು ಆಯ್ಕೆಮಾಡಿ. ಅಪೋಲೋ ಆಸ್ಪತ್ರೆಗಾಗಿ 1 ಒತ್ತಿರಿ ಅಥವಾ ಹೆಸರನ್ನು ಹೇಳಿ. ಮಣಿಪಾಲ್ ಆಸ್ಪತ್ರೆಗಾಗಿ 2 ಒತ್ತಿರಿ ಅಥವಾ ಹೆಸರನ್ನು ಹೇಳಿ. ಫೋರ್ಟಿಸ್ ಆಸ್ಪತ್ರೆಗಾಗಿ 3 ಒತ್ತಿರಿ ಅಥವಾ ಹೆಸರನ್ನು ಹೇಳಿ.",
    "te": "దయచేసి ఆసుపత్రిని ఎంచుకోండి. అపోలో హాస్పిటల్ కోసం 1 నొక్కండి లేదా పేరు చెప్పండి. మణిపాల్ హాస్పిటల్ కోసం 2 నొక్కండి లేదా పేరు చెప్పండి. ఫోర్టిస్ హాస్పిటల్ కోసం 3 నొక్కండి లేదా పేరు చెప్పండి.",
}

_EMERGENCY_TRANSFER_REPLY = {
    "en": "Please hold while I connect you directly with our human receptionist. If the call does not connect, please dial 112 or 108 immediately.",
    "hi": "कृपया लाइन पर बने रहें, मैं आपको सीधे हमारे रिसेप्शनिस्ट से जोड़ रहा हूं। यदि कॉल न लगे, तो कृपया तुरंत 112 या 108 डायल करें।",
    "kn": "ದಯವಿಟ್ಟು ಹೋಲ್ಡ್ ಮಾಡಿ, ನಾನು ನಿಮ್ಮನ್ನು ನೇರವಾಗಿ ನಮ್ಮ ರಿಸೆಪ್ಷನಿಸ್ಟ್‌ಗೆ ಸಂಪರ್ಕಿಸುತ್ತಿದ್ದೇನೆ. ಕರೆ ಸಂಪರ್ಕವಾಗದಿದ್ದರೆ ತಕ್ಷಣ 112 ಅಥವಾ 108 ಕ್ಕೆ ಕರೆ ಮಾಡಿ.",
    "te": "దయచేసి హోల్డ్ చేయండి, నేను మిమ్మల్ని నేరుగా మా రిసెప్షనిస్ట్‌తో కనెక్ట్ చేస్తున్నాను. కాల్ కనెక్ట్ కాకపోతే వెంటనే 112 లేదా 108 కి డయల్ చేయండి.",
}

_INITIAL_GREETING = (
    "Welcome to VoxMed AI. If this is a medical emergency, press 0 or say emergency to connect directly with "
    "our human receptionist. Press 1 or say English. Hindi ke liye 2 dabaye ya Hindi boliye. "
    "Kannada gaagi 3 otti athava Kannada heli. Telugu kosam 4 nokkandi leda Telugu cheppandi."
)

_DTMF_PATTERN = re.compile(
    r"^(?:\[?\s*(?:dtmf|keypad|digit|pressed|user\s+pressed|dtmf\s+input|dtmf\s+digits?|user\s+entered(?:\s+dtmf)?(?:\s+digits?)?)\s*[:=-]?\s*)?([0-9])+[#*]?\s*\]?[\s.,!?]*$",
    re.IGNORECASE,
)


def _extract_dtmf_digit(text: str) -> str | None:
    """Extract a 0-9 keypad digit from any Bolna DTMF payload ('2', '2#', '[DTMF: 2]', 'DTMF digits: 2', '<dtmf>2</dtmf>')."""
    raw = (text or "").strip()
    if not raw:
        return None
    # Strip optional XML-like tags e.g. <dtmf>2</dtmf>
    cleaned = re.sub(r"<[^>]+>", " ", raw).strip()
    m = _DTMF_PATTERN.match(cleaned)
    if m:
        return m.group(1)
    # Catch phrasing like "the user pressed 2 on the keypad" or "dtmf received: 2#"
    if any(k in cleaned.lower() for k in ("dtmf", "keypad", "pressed")):
        dm = re.search(r"\b([0-9])\b|([0-9])[#*]", cleaned)
        if dm:
            return dm.group(1) or dm.group(2)
    return None

_LANG_ONLY_PATTERN = re.compile(
    r"^(?:i\s+want|select|choose|speak|in|please|press|number|option)?\s*"
    r"(?:english|hindi|hinglish|kannada|canara|telugu|हिंदी|हिन्दी|ಕನ್ನಡ|తెలుగు|1|2|3|4|one|two|three|four)[\s.,!?]*$",
    re.IGNORECASE,
)

_EXPLICIT_LANG_CHOICE = re.compile(
    r"\b(english|hindi|hinglish|kannada|canara|telugu|1|2|3|4|one|two|three|four)\b"
    r"|(हिंदी|हिन्दी|ಕನ್ನಡ|తెలుగు)",
    re.IGNORECASE,
)

_GOODBYE_SUFFIX = {
    "en": "Thank you for calling VoxMed AI. Goodbye!",
    "hi": "वॉक्समेड एआई को कॉल करने के लिए धन्यवाद। अलविदा!",
    "kn": "ವಾಕ್ಸ್‌ಮೆಡ್ ಎಐ ಗೆ ಕರೆ ಮಾಡಿದ್ದಕ್ಕಾಗಿ ಧನ್ಯವಾದಗಳು. ವಿದಾಯ!",
    "te": "వాక్స్‌మెడ్ ఏఐ కి కాల్ చేసినందుకు ధన్యవాదాలు. వీడ్కోలు!",
}

_NEW_TASK_PATTERN = re.compile(
    r"\b(another|one more|book again|new appointment|also book|also cancel|also reschedule|different doctor)\b"
    r"|(एक और|दूसरा अपॉइंटमेंट|ಮತ್ತೊಂದು|ಇನ್ನೊಂದು|మరొక|ఇంకొక)",
    re.IGNORECASE,
)

_FAREWELL_ONLY_PATTERN = re.compile(
    r"\b(bye|goodbye|thank you|thanks|ok|okay|done|nothing else|that'?s all|no thanks|hang up|cut the call)\b"
    r"|(धन्यवाद|शुक्रिया|अलविदा|ठीक है|बस इतना ही|ಧನ್ಯವಾದ|ಸರಿ|ಇಲ್ಲ|ధన్యవాదాలు|సరే|అంతే)",
    re.IGNORECASE,
)

_FILLER_NOISE_PATTERN = re.compile(
    r"^(?:uh+|um+|umm+|ah+|er+|hm+|hmm+|mhm+|oh+|a+|o+|आ+|अ+|उ+|हम्म+|हाँ\?|ఆ+|అ+|ಆ+|ಅ+)[\s.,!?]*$",
    re.IGNORECASE,
)

_REPEAT_PROMPT = {
    "en": "I'm listening. Please go ahead.",
    "hi": "जी, मैं सुन रहा हूं। कृपया आगे बताएं।",
    "kn": "ನಾನು ಕೇಳುತ್ತಿದ್ದೇನೆ. ದಯವಿಟ್ಟು ಮುಂದುವರಿಸಿ.",
    "te": "నేను వింటున్నాను. దయచేసి చెప్పండి.",
}


def _is_filler_noise(text: str) -> bool:
    """Detect 1-syllable thinking pauses / noise bursts like 'आ', 'uh', 'um', 'hmm'."""
    stripped = (text or "").strip(" .,!?-–—")
    if not stripped:
        return True
    if _FILLER_NOISE_PATTERN.match(stripped):
        return True
    # Single non-digit character (e.g. 'आ', 'a') is never a complete booking utterance
    if len(stripped) == 1 and not stripped.isdigit():
        return True
    return False


def _extract_explicit_call_id(request: Request, body: dict) -> str | None:
    for hdr in ("x-bolna-call-id", "x-execution-id", "x-call-id", "x-conversation-id"):
        val = (request.headers.get(hdr) or "").strip()
        if val:
            return f"id:{val}"
    for key in ("call_id", "execution_id", "conversation_id", "session_id", "user"):
        val = body.get(key)
        if isinstance(val, str) and val.strip():
            return f"id:{val.strip()}"
    meta = body.get("metadata")
    if isinstance(meta, dict):
        for key in ("call_id", "execution_id", "conversation_id"):
            val = meta.get(key)
            if isinstance(val, str) and val.strip():
                return f"id:{val.strip()}"
    return None


def _get_or_create_session(
    request: Request,
    body: dict,
    non_sys_msgs: list[tuple[str, str]],
) -> _BolnaSession:
    _cleanup_expired_sessions()

    explicit_id = _extract_explicit_call_id(request, body)
    if explicit_id and explicit_id in _bolna_sessions:
        sess = _bolna_sessions[explicit_id]
        sess.last_used = time.time()
        return sess

    # Match against previous turn prefixes (longest first -> immune to barge-in truncation on the latest assistant message!)
    if len(non_sys_msgs) >= 2:
        prev_prefix = non_sys_msgs[:-1]
        for cut in range(len(prev_prefix), 0, -1):
            fp_k = _fingerprint(prev_prefix[:cut])
            if fp_k in _bolna_sessions:
                sess = _bolna_sessions[fp_k]
                sess.last_used = time.time()
                return sess

        tail_key = _fingerprint(prev_prefix[-2:])
        if tail_key in _bolna_sessions:
            sess = _bolna_sessions[tail_key]
            sess.last_used = time.time()
            return sess

    # Fresh session (also check if conversation history already shows a completed booking/cancel/reschedule)
    sid = explicit_id or f"bolna_{uuid.uuid4().hex[:12]}"
    sess = _BolnaSession(session_id=sid)
    prior_asst = " ".join(c.lower() for r, c in non_sys_msgs[:-1] if r == "assistant")
    if any(m in prior_asst for m in (
        "thank you for calling voxmed ai", "appointment has been booked",
        "appointment has been cancelled", "appointment has been canceled",
        "has been rescheduled", "अपॉइंटमेंट बुक हो गया", "बुक कर दिया गया",
    )):
        sess.completed = True
    if explicit_id:
        _bolna_sessions[explicit_id] = sess
        sess.keys.add(explicit_id)
    logger.info("Bolna new session created | session_id=%s | completed_from_history=%s", sid, sess.completed)
    return sess


def _index_session_after_reply(
    sess: _BolnaSession,
    non_sys_msgs: list[tuple[str, str]],
    reply: str,
) -> None:
    full_after = list(non_sys_msgs) + [("assistant", reply)]
    for key in (_fingerprint(full_after), _fingerprint(full_after[-2:])):
        _bolna_sessions[key] = sess
        sess.keys.add(key)
    sess.last_used = time.time()


def _verify_bolna_bearer(request: Request) -> None:
    expected = os.getenv("BOLNA_API_KEY", "").strip()
    if not expected:
        return  # Open by default if BOLNA_API_KEY is not enforced on Render
    auth = (request.headers.get("authorization") or "").strip()
    token = auth[7:].strip() if auth.lower().startswith("bearer ") else auth
    if not secrets.compare_digest(token.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid Bolna API key",
        )


async def _handle_bolna_turn(sess: _BolnaSession, user_text: str) -> tuple[str, str | None]:
    """Process one spoken user turn through VoxMed AI's exact 3-stage flow:
      Stage 1 (language)     : Emergency transfer OR English/Hindi/Kannada/Telugu selection
      Stage 2 (hospital)     : Localized Apollo / Manipal / Fortis selection
      Stage 3 (conversation) : ConversationOrchestrator (book/reschedule/cancel/availability)

    Returns:
        (reply_text, action) where action is None | "hangup" | "transfer"
    """
    user_text = (user_text or "").strip()
    if not user_text:
        if sess.completed:
            return _GOODBYE_SUFFIX.get(sess.lang_code, _GOODBYE_SUFFIX["en"]), "hangup"
        return _INITIAL_GREETING, None

    # 1. Ignore 1-syllable filler noises / thinking pauses ('आ', 'uh', 'um') without wasting LLM calls
    if _is_filler_noise(user_text):
        logger.info("Bolna ignoring filler noise | session=%s | text=%r", sess.session_id, user_text)
        if sess.completed:
            return _GOODBYE_SUFFIX.get(sess.lang_code, _GOODBYE_SUFFIX["en"]), "hangup"
        return _REPEAT_PROMPT.get(sess.lang_code, _REPEAT_PROMPT["en"]), None

    # 2. Normalize Bolna DTMF keypad input (e.g. '2#', '[DTMF: 2]', '0#')
    dtmf_digit = _extract_dtmf_digit(user_text)
    clean_input = dtmf_digit if dtmf_digit is not None else user_text

    # Lock language after Stage 1: only allow digits/script auto-detection during Stage 1!
    sess.language, sess.lang_code = _detect_language(
        clean_input,
        sess.language,
        sess.lang_code,
        allow_digits_and_script=(sess.stage == "language"),
    )
    if sess.dm is not None:
        sess.dm.memory.language = sess.language

    # 2. If the operation already completed in this call, DO NOT loop back!
    if sess.completed:
        if _NEW_TASK_PATTERN.search(user_text):
            sess.completed = False
            sess.stage = "hospital"
            sess.dm = None
            sess.hospital_id = None
            sess.hospital_name = None
            logger.info("Bolna caller requested another task | session=%s", sess.session_id)
            return _ASK_HOSPITAL_PROMPT.get(sess.lang_code, _ASK_HOSPITAL_PROMPT["en"]), None
        logger.info("Bolna call already completed — sending goodbye/hangup | session=%s | text=%r", sess.session_id, user_text)
        return _GOODBYE_SUFFIX.get(sess.lang_code, _GOODBYE_SUFFIX["en"]), "hangup"

    # 3. Immediate Tier-1 Emergency Check (Press 0 or say Emergency at ANY stage -> transfer to human receptionist!)
    if _EMERGENCY_PATTERN.search(user_text) or clean_input in ("0", "zero"):
        logger.info("Bolna emergency triggered -> receptionist transfer | session=%s | text=%r", sess.session_id, user_text)
        sess.completed = True
        return _EMERGENCY_TRANSFER_REPLY.get(sess.lang_code, _EMERGENCY_TRANSFER_REPLY["en"]), "transfer"

    # 4. Farewell before any flow started
    if sess.dm is None and _FAREWELL_ONLY_PATTERN.search(user_text) and not resolve_hospital(clean_input):
        sess.completed = True
        return _GOODBYE_SUFFIX.get(sess.lang_code, _GOODBYE_SUFFIX["en"]), "hangup"

    # 5. Simple connectivity test ping (e.g. Bolna 'Test' button sending 'Say hello')
    if sess.dm is None and re.fullmatch(r"(?:say\s+)?(?:hi|hello|hey|test|ping)[.!?]*", user_text.strip(), re.I):
        return _INITIAL_GREETING, None

    # 6. STAGE 1: Language selection (asks Hospital in chosen language next)
    if sess.stage == "language":
        # Note: digits 1-4 in Stage 1 are ALWAYS language choices, not hospital IDs!
        matched_hosp = None if dtmf_digit is not None else resolve_hospital(user_text)
        if matched_hosp:
            # Caller already named a hospital in Turn 1 — advance straight into Stage 2/3!
            sess.stage = "hospital"
        elif dtmf_digit in ("1", "2", "3", "4") or _LANG_ONLY_PATTERN.match(clean_input) or _EXPLICIT_LANG_CHOICE.search(clean_input) or re.search(r"[\u0900-\u097F\u0C00-\u0C7F\u0C80-\u0CFF]", user_text):
            sess.stage = "hospital"
            if dtmf_digit is None and not _LANG_ONLY_PATTERN.match(clean_input):
                sess.pending_utterance = user_text
            logger.info("Bolna language selected | session=%s | lang=%s | dtmf=%s", sess.session_id, sess.language, dtmf_digit)
            return _ASK_HOSPITAL_PROMPT.get(sess.lang_code, _ASK_HOSPITAL_PROMPT["en"]), None
        else:
            # Caller jumped straight into a medical symptom in English without naming a hospital
            sess.stage = "hospital"
            sess.pending_utterance = user_text
            return _ASK_HOSPITAL_PROMPT.get(sess.lang_code, _ASK_HOSPITAL_PROMPT["en"]), None

    # 7. STAGE 2: Hospital resolution (supports keypad 1/2/3 OR spoken hospital name!)
    if sess.dm is None:
        matched_hosp = resolve_hospital(clean_input)
        if matched_hosp:
            sess.hospital_id = matched_hosp["id"]
            sess.hospital_name = matched_hosp["name"]
            sess.stage = "conversation"
            sess.dm = ConversationOrchestrator(
                language=sess.language,
                hospital_id=sess.hospital_id,
                hospital_name=sess.hospital_name,
                caller_phone=sess.caller_phone,
            )
            logger.info(
                "Bolna hospital resolved | session=%s | hospital=%s (id=%s) | lang=%s | dtmf=%s",
                sess.session_id, sess.hospital_name, sess.hospital_id, sess.language, dtmf_digit,
            )
            if sess.pending_utterance:
                combined = sess.pending_utterance
                sess.pending_utterance = None
                reply = await sess.dm.process(combined)
            elif dtmf_digit is not None or _HOSPITAL_ONLY_PATTERN.match(clean_input):
                return sess.dm.get_greeting(lang_code=sess.lang_code), None
            else:
                reply = await sess.dm.process(user_text)

            if sess.dm.is_finished:
                sess.completed = True
                goodbye = _GOODBYE_SUFFIX.get(sess.lang_code, _GOODBYE_SUFFIX["en"])
                if "goodbye" not in reply.lower() and "अलविदा" not in reply:
                    reply = f"{reply.rstrip()} {goodbye}"
                return reply, "hangup"
            return reply, None

        if not _LANG_ONLY_PATTERN.match(user_text) and not re.fullmatch(r"(?:yes|ok|okay)[.!?]*", user_text.strip(), re.I):
            sess.pending_utterance = user_text
        return _ASK_HOSPITAL_PROMPT.get(sess.lang_code, _ASK_HOSPITAL_PROMPT["en"]), None

    # 8. STAGE 3: Active conversation -> ConversationOrchestrator
    reply = await sess.dm.process(user_text)
    logger.info(
        "Bolna turn | session=%s | hospital=%s | user=%r | reply=%r | finished=%s",
        sess.session_id, sess.hospital_name, user_text, reply, sess.dm.is_finished,
    )
    if sess.dm.is_finished:
        sess.completed = True
        goodbye = _GOODBYE_SUFFIX.get(sess.lang_code, _GOODBYE_SUFFIX["en"])
        if "goodbye" not in reply.lower() and "अलविदा" not in reply and "ವಿದಾಯ" not in reply and "వీడ్కోలు" not in reply:
            reply = f"{reply.rstrip()} {goodbye}"
        return reply, "hangup"
    return reply, None


def _find_tool_name(tools: list[dict] | None, keywords: tuple[str, ...]) -> str | None:
    """Detect if Bolna passed a matching OpenAI function tool (hangup or transfer) in the request."""
    if not isinstance(tools, list):
        return None
    for t in tools:
        if not isinstance(t, dict):
            continue
        fn = t.get("function") if t.get("type") == "function" else t
        name = (fn or {}).get("name", "") if isinstance(fn, dict) else ""
        if any(k in name.lower() for k in keywords):
            return name
    return None


def _find_hangup_tool_name(tools: list[dict] | None) -> str | None:
    return _find_tool_name(tools, ("hangup", "hang_up", "end_call", "terminate", "disconnect"))


def _find_transfer_tool_name(tools: list[dict] | None) -> str | None:
    return _find_tool_name(tools, ("transfer", "forward", "receptionist", "escalate", "dial"))


def _is_bolna_hangup_classifier(system_text: str, raw_messages: list[dict]) -> bool:
    """Detect Bolna's internal 'Hangup Using Prompt' side-request asking for a JSON hangup verdict."""
    combined = (system_text + " " + " ".join(_msg_content_to_str(m.get("content", "")) for m in raw_messages[-2:])).lower()
    return ("hangup" in combined or "hang up" in combined) and ("json" in combined or "yes" in combined and "no" in combined)


def _evaluate_hangup_verdict(non_sys_msgs: list[tuple[str, str]], sess: _BolnaSession | None) -> str:
    if sess and sess.completed:
        return json.dumps({"hangup": "Yes"})
    last_asst = " ".join(c.lower() for r, c in non_sys_msgs[-2:] if r == "assistant")
    last_user = " ".join(c.lower() for r, c in non_sys_msgs[-2:] if r == "user")
    done_markers = ("goodbye", "अलविदा", "ವಿದಾಯ", "వీడ్కోలు", "has been booked", "has been cancelled", "has been rescheduled", "dial 112")
    if any(m in last_asst for m in done_markers) or _FAREWELL_ONLY_PATTERN.search(last_user):
        return json.dumps({"hangup": "Yes"})
    return json.dumps({"hangup": "No"})


def _split_for_sse(text: str) -> list[str]:
    """Split text into natural small chunks so Bolna TTS begins speaking with minimal latency."""
    words = text.split(" ")
    chunks: list[str] = []
    step = 4
    for i in range(0, len(words), step):
        piece = " ".join(words[i : i + step])
        if i + step < len(words):
            piece += " "
        chunks.append(piece)
    return chunks or [text]


async def _sse_generator(reply: str, model: str, hangup_tool_name: str | None = None) -> AsyncGenerator[str, None]:
    completion_id = f"chatcmpl-{uuid.uuid4().hex[:20]}"
    created = int(time.time())

    # 1. Initial role delta chunk
    head = {
        "id": completion_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}, "finish_reason": None}],
    }
    yield f"data: {json.dumps(head, ensure_ascii=False)}\n\n"

    # 2. Content delta chunks (so caller hears the full booking confirmation + goodbye first)
    for piece in _split_for_sse(reply):
        chunk = {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [{"index": 0, "delta": {"content": piece}, "finish_reason": None}],
        }
        yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"

    # 3. Optional OpenAI tool_call to trigger automatic hangup if Bolna provided a hangup tool
    if hangup_tool_name:
        tc_chunk = {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [{
                "index": 0,
                "delta": {
                    "tool_calls": [{
                        "index": 0,
                        "id": f"call_{uuid.uuid4().hex[:16]}",
                        "type": "function",
                        "function": {"name": hangup_tool_name, "arguments": "{}"},
                    }]
                },
                "finish_reason": None,
            }],
        }
        yield f"data: {json.dumps(tc_chunk, ensure_ascii=False)}\n\n"
        finish_reason = "tool_calls"
    else:
        finish_reason = "stop"

    # 4. Final stop chunk + [DONE]
    tail = {
        "id": completion_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}],
    }
    yield f"data: {json.dumps(tail, ensure_ascii=False)}\n\n"
    yield "data: [DONE]\n\n"


@router.get("/v1/models", tags=["bolna"])
async def list_models(request: Request):
    """OpenAI-compatible models list endpoint for Bolna connection checks."""
    _verify_bolna_bearer(request)
    return {
        "object": "list",
        "data": [
            {
                "id": "voxmed-ai",
                "object": "model",
                "created": 1700000000,
                "owned_by": "voxmed-ai",
            }
        ],
    }


@router.post("/v1/chat/completions", tags=["bolna"])
async def bolna_chat_completions(request: Request):
    """OpenAI-compatible Custom LLM endpoint for Bolna AI (supports both SSE stream=true and JSON)."""
    _verify_bolna_bearer(request)

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON request body")

    model = body.get("model") or "voxmed-ai"
    stream = bool(body.get("stream", False))
    raw_messages = body.get("messages") or []
    tools = body.get("tools")

    system_parts: list[str] = []
    non_sys_msgs: list[tuple[str, str]] = []
    for m in raw_messages:
        role = (m.get("role") or "").lower()
        txt = _msg_content_to_str(m.get("content", ""))
        if role == "system":
            system_parts.append(txt)
        elif role in ("user", "assistant"):
            non_sys_msgs.append((role, txt))

    system_text = " ".join(system_parts)

    # Intercept Bolna's internal "Hangup Using Prompt" JSON evaluation calls
    if _is_bolna_hangup_classifier(system_text, raw_messages):
        sess_probe = _bolna_sessions.get(_fingerprint(non_sys_msgs)) or (
            _bolna_sessions.get(_fingerprint(non_sys_msgs[-2:])) if len(non_sys_msgs) >= 2 else None
        )
        verdict = _evaluate_hangup_verdict(non_sys_msgs, sess_probe)
        logger.info("Bolna hangup classifier evaluated -> %s", verdict)
        if stream:
            return StreamingResponse(
                _sse_generator(verdict, model),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
            )
        return JSONResponse({
            "id": f"chatcmpl-{uuid.uuid4().hex[:20]}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": verdict}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        })

    # Extract latest user message
    user_text = ""
    for role, content in reversed(non_sys_msgs):
        if role == "user" and content.strip():
            user_text = content.strip()
            break

    sess = _get_or_create_session(request, body, non_sys_msgs)
    if not sess.caller_phone:
        detected_phone = extract_bolna_caller_phone(request.headers, body, system_text)
        if detected_phone:
            sess.caller_phone = detected_phone
            if sess.dm is not None:
                sess.dm.caller_phone = detected_phone
            logger.info("Bolna caller phone captured | session=%s | phone=%s", sess.session_id, mask_phone(detected_phone))
    tool_names = [
        (t.get("function") or {}).get("name")
        for t in (tools or [])
        if isinstance(t, dict)
    ]
    logger.info(
        "Bolna IN | session=%s | stage=%s | msgs=%d | phone=%s | user_text=%r | tools=%s",
        sess.session_id, sess.stage, len(non_sys_msgs), mask_phone(sess.caller_phone), user_text, tool_names,
    )
    # Serialize concurrent/overlapping Bolna requests on the same call so dm.memory can never race
    async with sess.lock:
        turn_key = (len(non_sys_msgs), _dedup_norm(user_text))
        now_ts = time.time()
        if (
            turn_key[1]
            and sess.last_turn_key == turn_key
            and (now_ts - sess.last_turn_ts) < 8.0
            and sess.last_turn_reply
        ):
            logger.info(
                "Bolna deduplicating identical turn | session=%s | msgs=%d | text=%r",
                sess.session_id, len(non_sys_msgs), user_text,
            )
            reply, action = sess.last_turn_reply, sess.last_turn_action
        else:
            reply, action = await _handle_bolna_turn(sess, user_text)
            sess.last_turn_key = turn_key
            sess.last_turn_ts = time.time()
            sess.last_turn_reply = reply
            sess.last_turn_action = action
            _index_session_after_reply(sess, non_sys_msgs, reply)

    invoked_tool: str | None = None
    if action == "transfer":
        invoked_tool = _find_transfer_tool_name(tools)
    elif action == "hangup":
        invoked_tool = _find_hangup_tool_name(tools)
    if invoked_tool:
        logger.info("Bolna invoking tool %r (action=%s) | session=%s", invoked_tool, action, sess.session_id)

    if stream:
        return StreamingResponse(
            _sse_generator(reply, model, hangup_tool_name=invoked_tool),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    msg_obj: dict[str, Any] = {"role": "assistant", "content": reply}
    finish_reason = "stop"
    if invoked_tool:
        msg_obj["tool_calls"] = [{
            "id": f"call_{uuid.uuid4().hex[:16]}",
            "type": "function",
            "function": {"name": invoked_tool, "arguments": "{}"},
        }]
        finish_reason = "tool_calls"

    return JSONResponse({
        "id": f"chatcmpl-{uuid.uuid4().hex[:20]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": msg_obj,
                "finish_reason": finish_reason,
            }
        ],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    })
