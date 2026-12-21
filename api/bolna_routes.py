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
from utils.logger import get_logger

logger = get_logger(__name__)
router = APIRouter()

_SESSION_TTL_SEC = 1200.0  # 20 minutes idle expiry


@dataclass
class _BolnaSession:
    session_id: str
    created_at: float = field(default_factory=time.time)
    last_used: float = field(default_factory=time.time)
    language: str = "English"
    lang_code: str = "en"
    hospital_id: int | None = None
    hospital_name: str | None = None
    dm: ConversationOrchestrator | None = None
    pending_utterance: str | None = None
    keys: set[str] = field(default_factory=set)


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


def _detect_language(text: str, current_lang: str, current_code: str) -> tuple[str, str]:
    """Detect Indian language from native Unicode script or explicit language request."""
    if not text:
        return current_lang, current_code
    # Native Unicode script ranges
    if re.search(r"[\u0900-\u097F]", text):
        return "Hindi", "hi"
    if re.search(r"[\u0C80-\u0CFF]", text):
        return "Kannada", "kn"
    if re.search(r"[\u0C00-\u0C7F]", text):
        return "Telugu", "te"

    lo = text.lower()
    if re.search(r"\b(hindi|हिंदी|हिन्दी|hinglish)\b", lo):
        return "Hindi", "hi"
    if re.search(r"\b(kannada|ಕನ್ನಡ)\b", lo):
        return "Kannada", "kn"
    if re.search(r"\b(telugu|తెలుగు)\b", lo):
        return "Telugu", "te"
    if re.search(r"\benglish\b", lo):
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
    "en": "Which hospital would you like to visit: Apollo Hospital, Manipal Hospital, or Fortis Hospital?",
    "hi": "आप किस अस्पताल में अपॉइंटमेंट चाहते हैं: अपोलो हॉस्पिटल, मणिपाल हॉस्पिटल, या फोर्टिस हॉस्पिटल?",
    "kn": "ನೀವು ಯಾವ ಆಸ್ಪತ್ರೆಗೆ ಭೇಟಿ ನೀಡಲು ಬಯಸುತ್ತೀರಿ: ಅಪೋಲೋ ಆಸ್ಪತ್ರೆ, ಮಣಿಪಾಲ್ ಆಸ್ಪತ್ರೆ, ಅಥವಾ ಫೋರ್ಟಿಸ್ ಆಸ್ಪತ್ರೆ?",
    "te": "మీరు ఏ ఆసుపత్రిని సందర్శించాలనుకుంటున్నారు: అపోలో హాస్పిటల్, మణిపాల్ హాస్పిటల్, లేదా ఫోర్టిస్ హాస్పిటల్?",
}

_EMERGENCY_REPLY = {
    "en": "This sounds like a medical emergency. Please hang up immediately and dial 112 or 108 for emergency ambulance services.",
    "hi": "यह मेडिकल इमरजेंसी लगती है। कृपया तुरंत कॉल काटें और आपातकालीन एम्बुलेंस के लिए 112 या 108 डायल करें।",
    "kn": "ಇದು ವೈದ್ಯಕೀಯ ತುರ್ತುಸ್ಥಿತಿಯಂತೆ ತೋರುತ್ತದೆ. ದಯವಿಟ್ಟು ತಕ್ಷಣ ಕರೆ ಕಡಿತಗೊಳಿಸಿ 112 ಅಥವಾ 108 ಕ್ಕೆ ಕರೆ ಮಾಡಿ.",
    "te": "ఇది వైద్య అత్యవసర పరిస్థితిలా ఉంది. దయచేసి వెంటనే కాల్ కట్ చేసి 112 లేదా 108 కి డయల్ చేయండి.",
}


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

    # Match against previous turn prefix (everything before the latest user message)
    if len(non_sys_msgs) >= 2:
        prev_prefix = non_sys_msgs[:-1]
        fp_prev = _fingerprint(prev_prefix)
        if fp_prev in _bolna_sessions:
            sess = _bolna_sessions[fp_prev]
            sess.last_used = time.time()
            return sess

        # Fallback: match against last assistant message + previous user message
        tail_key = _fingerprint(prev_prefix[-2:])
        if tail_key in _bolna_sessions:
            sess = _bolna_sessions[tail_key]
            sess.last_used = time.time()
            return sess

    # Fresh session
    sid = explicit_id or f"bolna_{uuid.uuid4().hex[:12]}"
    sess = _BolnaSession(session_id=sid)
    if explicit_id:
        _bolna_sessions[explicit_id] = sess
        sess.keys.add(explicit_id)
    logger.info("Bolna new session created | session_id=%s", sid)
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


async def _handle_bolna_turn(sess: _BolnaSession, user_text: str) -> str:
    """Process one spoken user turn through VoxMed AI's hospital router & orchestrator."""
    user_text = (user_text or "").strip()
    if not user_text:
        return "Hello! Welcome to VoxMed AI. Which hospital would you like to book with — Apollo, Manipal, or Fortis Hospital?"

    # 1. Detect or update caller language
    sess.language, sess.lang_code = _detect_language(user_text, sess.language, sess.lang_code)
    if sess.dm is not None:
        sess.dm.memory.language = sess.language

    # 2. Immediate emergency safety check
    if _EMERGENCY_PATTERN.search(user_text):
        logger.info("Bolna emergency phrase detected | session=%s | text=%r", sess.session_id, user_text)
        return _EMERGENCY_REPLY.get(sess.lang_code, _EMERGENCY_REPLY["en"])

    # 3. Simple connectivity test ping (e.g. Bolna 'Test' button sending 'Say hello')
    if sess.dm is None and re.fullmatch(r"(?:say\s+)?(?:hi|hello|hey|test|ping)[.!?]*", user_text.strip(), re.I):
        return (
            "Hello! Welcome to VoxMed AI. Which hospital would you like to book with — "
            "Apollo Hospital, Manipal Hospital, or Fortis Hospital?"
        )

    # 4. Hospital resolution before starting ConversationOrchestrator
    if sess.dm is None:
        matched_hosp = resolve_hospital(user_text)
        if matched_hosp:
            sess.hospital_id = matched_hosp["id"]
            sess.hospital_name = matched_hosp["name"]
            sess.dm = ConversationOrchestrator(
                language=sess.language,
                hospital_id=sess.hospital_id,
                hospital_name=sess.hospital_name,
            )
            logger.info(
                "Bolna hospital resolved | session=%s | hospital=%s (id=%s) | lang=%s",
                sess.session_id, sess.hospital_name, sess.hospital_id, sess.language,
            )
            # If user previously stated a symptom before picking a hospital, process it now!
            if sess.pending_utterance:
                combined = sess.pending_utterance
                sess.pending_utterance = None
                return await sess.dm.process(combined)
            # If user ONLY named the hospital (e.g. "Manipal Hospital"), greet & ask how to help
            if _HOSPITAL_ONLY_PATTERN.match(user_text):
                return sess.dm.get_greeting(lang_code=sess.lang_code)
            # User named hospital AND stated symptoms/booking in one sentence -> process immediately!
            return await sess.dm.process(user_text)

        # User hasn't specified a hospital yet — save their medical request and ask which hospital
        if not re.fullmatch(r"(?:english|hindi|kannada|telugu|yes|ok|okay)[.!?]*", user_text.strip(), re.I):
            sess.pending_utterance = user_text
        return _ASK_HOSPITAL_PROMPT.get(sess.lang_code, _ASK_HOSPITAL_PROMPT["en"])

    # 5. Active conversation -> hand off directly to ConversationOrchestrator
    reply = await sess.dm.process(user_text)
    logger.info(
        "Bolna turn | session=%s | hospital=%s | user=%r | reply=%r | finished=%s",
        sess.session_id, sess.hospital_name, user_text, reply, sess.dm.is_finished,
    )
    if sess.dm.is_finished:
        # Reset orchestrator so if the caller says "I want to book another appointment", it starts fresh
        sess.dm = None
        sess.hospital_id = None
        sess.hospital_name = None
    return reply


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


async def _sse_generator(reply: str, model: str) -> AsyncGenerator[str, None]:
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

    # 2. Content delta chunks
    for piece in _split_for_sse(reply):
        chunk = {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [{"index": 0, "delta": {"content": piece}, "finish_reason": None}],
        }
        yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"

    # 3. Stop chunk + [DONE]
    tail = {
        "id": completion_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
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

    non_sys_msgs: list[tuple[str, str]] = []
    for m in raw_messages:
        role = (m.get("role") or "").lower()
        if role in ("user", "assistant"):
            non_sys_msgs.append((role, _msg_content_to_str(m.get("content", ""))))

    # Extract latest user message
    user_text = ""
    for role, content in reversed(non_sys_msgs):
        if role == "user" and content.strip():
            user_text = content.strip()
            break

    sess = _get_or_create_session(request, body, non_sys_msgs)
    reply = await _handle_bolna_turn(sess, user_text)
    _index_session_after_reply(sess, non_sys_msgs, reply)

    if stream:
        return StreamingResponse(
            _sse_generator(reply, model),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    return JSONResponse({
        "id": f"chatcmpl-{uuid.uuid4().hex[:20]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": reply},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    })
