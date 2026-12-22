"""
services/notifications.py
-------------------------
Non-blocking WhatsApp & SMS appointment confirmation notifications via Twilio REST API.

Supports:
  - Booking confirmations (booked)
  - Cancellation confirmations (canceled / cancelled)
  - Reschedule confirmations (rescheduled)

Localized into English, Hindi, Kannada, and Telugu.

Environment variables:
  TWILIO_ACCOUNT_SID    : Twilio Account SID (AC...)
  TWILIO_AUTH_TOKEN     : Twilio Auth Token
  TWILIO_WHATSAPP_FROM  : WhatsApp sender (default: whatsapp:+14155238886 for Twilio Sandbox)
  TWILIO_PHONE_NUMBER   : SMS sender E.164 number (e.g. +1XXXXXXXXXX)
  NOTIFY_CHANNEL        : "whatsapp" (default) | "sms" | "both" | "auto" (WhatsApp -> SMS fallback) | "off"
  NOTIFY_FALLBACK_PHONE : Optional default recipient (+91...) if caller phone is absent (e.g. browser/mic demo)
  BOLNA_AGENT_NUMBER    : Optional Bolna agent DID so outbound vs inbound caller resolution is unambiguous
"""

from __future__ import annotations

import asyncio
import os
import re
from typing import Any, Mapping

import httpx

import config
from database import save_ai_log
from utils.logger import get_logger

logger = get_logger(__name__)

# Hold strong references to fire-and-forget tasks until they finish
_background_tasks: set[asyncio.Task] = set()

_TWILIO_MESSAGES_URL = "https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json"

# Landline / DID prefixes commonly used by virtual telephony agents (US +1 or Indian metro landlines)
_LIKELY_AGENT_DID_RE = re.compile(
    r"^(?:\+1\d{10}|\+91(?:11|20|22|33|40|44|79|80[2346])\d+)$"
)


def mask_phone(phone: str | None) -> str:
    """Mask middle digits for safe logging (e.g. +91******4321)."""
    if not phone:
        return "none"
    clean = phone.replace("whatsapp:", "")
    if len(clean) <= 6:
        return "***"
    return f"{clean[:3]}{'*' * (len(clean) - 7)}{clean[-4:]}"


def normalize_phone(raw: str | None, default_country_code: str = "+91") -> str | None:
    """Normalize a phone string into strict E.164 format (+<country><number>), or None if invalid."""
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s or "{" in s or "}" in s:
        # Reject unresolved prompt placeholders like {{from_number}}
        return None
    if s.lower().startswith("whatsapp:"):
        s = s[9:].strip()
    if s.lower() in ("none", "null", "unknown", "anonymous", "restricted", "private", "n/a"):
        return None

    # Strip visual formatting characters
    cleaned = re.sub(r"[\s\-().]", "", s)
    has_plus = cleaned.startswith("+")
    digits = cleaned[1:] if has_plus else cleaned

    if not digits.isdigit():
        return None

    if has_plus:
        if 10 <= len(digits) <= 15:
            return f"+{digits}"
        return None

    # No leading '+': apply smart Indian/E.164 normalization
    cc = default_country_code if default_country_code.startswith("+") else f"+{default_country_code}"
    if len(digits) == 10:
        return f"{cc}{digits}"
    if len(digits) == 11 and digits.startswith("0"):
        return f"{cc}{digits[1:]}"
    if len(digits) == 12 and digits.startswith("91"):
        return f"+{digits}"
    if 10 <= len(digits) <= 15:
        return f"+{digits}"
    return None


def _is_likely_agent_did(e164: str) -> bool:
    return bool(_LIKELY_AGENT_DID_RE.match(e164))


def extract_bolna_caller_phone(
    headers: Mapping[str, str] | None,
    body: dict[str, Any] | None,
    system_text: str = "",
) -> str | None:
    """Extract the patient's E.164 phone number from Bolna headers, JSON body/metadata, or System Prompt.

    Recommended line in Bolna Agent System Prompt:
      CALLER_INFO: from={{from_number}} to={{to_number}}
    """
    hdrs = {k.lower(): v for k, v in (headers or {}).items()}
    b = body if isinstance(body, dict) else {}
    meta = b.get("metadata") if isinstance(b.get("metadata"), dict) else {}

    # 1. Explicit customer/patient phone headers or body fields (highest confidence)
    for h_key in ("x-bolna-user-number", "x-user-number", "x-caller-phone", "x-caller-number", "x-recipient-phone"):
        cand = normalize_phone(hdrs.get(h_key))
        if cand:
            return cand

    for src in (b, meta):
        for k in ("user_number", "recipient_phone_number", "caller_phone", "customer_number", "patient_phone"):
            cand = normalize_phone(str(src.get(k, "")))
            if cand:
                return cand

    # 2. Explicit patient/user key inside rendered System Prompt
    if system_text:
        m_explicit = re.search(
            r"(?:patient(?:_phone|_number)?|user_number|caller_phone)\s*[:=]\s*([+\d][\d\s\-()]{8,20})",
            system_text,
            re.IGNORECASE,
        )
        if m_explicit:
            cand = normalize_phone(m_explicit.group(1))
            if cand:
                return cand

    # 3. Collect from_number & to_number from system prompt, body, or metadata
    from_num: str | None = None
    to_num: str | None = None

    if system_text:
        m_from = re.search(r"\bfrom(?:_number)?\s*[:=]\s*([+\d][\d\s\-()]{8,20})", system_text, re.IGNORECASE)
        m_to = re.search(r"\bto(?:_number)?\s*[:=]\s*([+\d][\d\s\-()]{8,20})", system_text, re.IGNORECASE)
        if m_from:
            from_num = normalize_phone(m_from.group(1))
        if m_to:
            to_num = normalize_phone(m_to.group(1))

    for src in (b, meta):
        if not from_num:
            from_num = normalize_phone(str(src.get("from_number") or src.get("from") or ""))
        if not to_num:
            to_num = normalize_phone(str(src.get("to_number") or src.get("to") or ""))

    agent_num = normalize_phone(os.getenv("BOLNA_AGENT_NUMBER") or config.BOLNA_AGENT_NUMBER)
    if agent_num:
        if from_num == agent_num:
            from_num = None
        if to_num == agent_num:
            to_num = None

    if from_num and to_num and from_num != to_num:
        # Distinguish Bolna's virtual DID/landline from the patient's mobile number
        from_is_did = _is_likely_agent_did(from_num)
        to_is_did = _is_likely_agent_did(to_num)
        if from_is_did and not to_is_did:
            return to_num
        if to_is_did and not from_is_did:
            return from_num

        # Check explicit outbound hints (e.g. Bolna 'Get a call from agent')
        direction_blob = f"{b.get('call_type', '')} {meta.get('call_type', '')} {system_text}".lower()
        if "outbound" in direction_blob:
            return to_num
        return from_num

    return from_num or to_num


def _lang_key(language: str | None) -> str:
    lo = (language or "english").strip().lower()
    if lo.startswith("hi") or "hindi" in lo:
        return "hi"
    if lo.startswith("kn") or "kannada" in lo:
        return "kn"
    if lo.startswith("te") or "telugu" in lo:
        return "te"
    return "en"


def format_confirmation_message(
    event: str,
    language: str = "English",
    *,
    patient_name: str | None = None,
    hospital: str | None = None,
    doctor: str | None = None,
    department: str | None = None,
    date: str | None = None,
    time: str | None = None,
    old_date: str | None = None,
    appointment_id: int | str | None = None,
) -> str:
    """Format a clean WhatsApp/SMS confirmation message in English, Hindi, Kannada, or Telugu."""
    ev = (event or "").strip().lower()
    if ev == "cancelled":
        ev = "canceled"

    lk = _lang_key(language)
    hosp = hospital or "VoxMed Partner Hospital"
    pname = patient_name or "Patient"
    ref_line = f"Ref: #VM-{appointment_id}" if appointment_id else ""

    if ev == "booked":
        if lk == "hi":
            lines = [
                "VoxMed AI — अपॉइंटमेंट कन्फर्म हो गया ✅",
                f"अस्पताल: {hosp}",
                f"मरीज: {pname}",
            ]
            if doctor:
                lines.append(f"डॉक्टर: {doctor}" + (f" ({department})" if department else ""))
            elif department:
                lines.append(f"विभाग: {department}")
            lines.append(f"तारीख व समय: {date or '-'} | {time or '-'}")
            if ref_line:
                lines.append(ref_line)
            lines.append("कृपया 15 मिनट पहले पहुँचें। धन्यवाद!")
            return "\n".join(lines)

        if lk == "kn":
            lines = [
                "VoxMed AI — ಅಪಾಯಿಂಟ್‌ಮೆಂಟ್ ದೃಢೀಕರಿಸಲಾಗಿದೆ ✅",
                f"ಆಸ್ಪತ್ರೆ: {hosp}",
                f"ರೋಗಿ: {pname}",
            ]
            if doctor:
                lines.append(f"ವೈದ್ಯರು: {doctor}" + (f" ({department})" if department else ""))
            elif department:
                lines.append(f"ವಿಭಾಗ: {department}")
            lines.append(f"ದಿನಾಂಕ ಮತ್ತು ಸಮಯ: {date or '-'} | {time or '-'}")
            if ref_line:
                lines.append(ref_line)
            lines.append("ದಯವಿಟ್ಟು 15 ನಿಮಿಷ ಮುಂಚಿತವಾಗಿ ಬನ್ನಿ. ಧನ್ಯವಾದಗಳು!")
            return "\n".join(lines)

        if lk == "te":
            lines = [
                "VoxMed AI — అపాయింట్‌మెంట్ నిర్ధారించబడింది ✅",
                f"ఆసుపత్రి: {hosp}",
                f"రోగి: {pname}",
            ]
            if doctor:
                lines.append(f"వైద్యులు: {doctor}" + (f" ({department})" if department else ""))
            elif department:
                lines.append(f"విభాగం: {department}")
            lines.append(f"తేదీ & సమయం: {date or '-'} | {time or '-'}")
            if ref_line:
                lines.append(ref_line)
            lines.append("దయచేసి 15 నిమిషాలు ముందుగా రండి. ధన్యవాదాలు!")
            return "\n".join(lines)

        lines = [
            "VoxMed AI — Appointment Confirmed ✅",
            f"Hospital: {hosp}",
            f"Patient: {pname}",
        ]
        if doctor:
            lines.append(f"Doctor: {doctor}" + (f" ({department})" if department else ""))
        elif department:
            lines.append(f"Department: {department}")
        lines.append(f"Date & Time: {date or '-'} at {time or '-'}")
        if ref_line:
            lines.append(ref_line)
        lines.append("Please arrive 15 mins early. Thank you!")
        return "\n".join(lines)

    if ev == "canceled":
        if lk == "hi":
            lines = [
                "VoxMed AI — अपॉइंटमेंट रद्द कर दिया गया ❌",
                f"अस्पताल: {hosp}",
                f"मरीज: {pname}",
                f"रद्द की गई तारीख: {date or '-'}",
                "नया अपॉइंटमेंट बुक करने के लिए कभी भी कॉल करें।",
            ]
            return "\n".join(lines)

        if lk == "kn":
            lines = [
                "VoxMed AI — ಅಪಾಯಿಂಟ್‌ಮೆಂಟ್ ರದ್ದುಗೊಳಿಸಲಾಗಿದೆ ❌",
                f"ಆಸ್ಪತ್ರೆ: {hosp}",
                f"ರೋಗಿ: {pname}",
                f"ರದ್ದುಗೊಳಿಸಿದ ದಿನಾಂಕ: {date or '-'}",
                "ಹೊಸ ಅಪಾಯಿಂಟ್‌ಮೆಂಟ್ ಬುಕ್ ಮಾಡಲು ಯಾವಾಗ ಬೇಕಾದರೂ ಕರೆ ಮಾಡಿ.",
            ]
            return "\n".join(lines)

        if lk == "te":
            lines = [
                "VoxMed AI — అపాయింట్‌మెంట్ రద్దు చేయబడింది ❌",
                f"ఆసుపత్రి: {hosp}",
                f"రోగి: {pname}",
                f"రద్దు చేయబడిన తేదీ: {date or '-'}",
                "కొత్త అపాయింట్‌మెంట్ కోసం ఎప్పుడైనా కాల్ చేయండి.",
            ]
            return "\n".join(lines)

        lines = [
            "VoxMed AI — Appointment Canceled ❌",
            f"Hospital: {hosp}",
            f"Patient: {pname}",
            f"Canceled Date: {date or '-'}",
            "Call us anytime to book a new appointment.",
        ]
        return "\n".join(lines)

    # Default / rescheduled
    if lk == "hi":
        lines = [
            "VoxMed AI — अपॉइंटमेंट रीशेड्यूल हो गया 🔁",
            f"अस्पताल: {hosp}",
            f"मरीज: {pname}",
        ]
        if old_date:
            lines.append(f"पुरानी तारीख: {old_date}")
        lines.append(f"नई तारीख व समय: {date or '-'} | {time or '-'}")
        lines.append("कृपया 15 मिनट पहले पहुँचें। धन्यवाद!")
        return "\n".join(lines)

    if lk == "kn":
        lines = [
            "VoxMed AI — ಅಪಾಯಿಂಟ್‌ಮೆಂಟ್ ಮರುನಿಗದಿಗೊಳಿಸಲಾಗಿದೆ 🔁",
            f"ಆಸ್ಪತ್ರೆ: {hosp}",
            f"ರೋಗಿ: {pname}",
        ]
        if old_date:
            lines.append(f"ಹಿಂದಿನ ದಿನಾಂಕ: {old_date}")
        lines.append(f"ಹೊಸ ದಿನಾಂಕ ಮತ್ತು ಸಮಯ: {date or '-'} | {time or '-'}")
        lines.append("ದಯವಿಟ್ಟು 15 ನಿಮಿಷ ಮುಂಚಿತವಾಗಿ ಬನ್ನಿ. ಧನ್ಯವಾದಗಳು!")
        return "\n".join(lines)

    if lk == "te":
        lines = [
            "VoxMed AI — అపాయింట్‌మెంట్ రీషెడ్యూల్ చేయబడింది 🔁",
            f"ఆసుపత్రి: {hosp}",
            f"రోగి: {pname}",
        ]
        if old_date:
            lines.append(f"పాత తేదీ: {old_date}")
        lines.append(f"కొత్త తేదీ & సమయం: {date or '-'} | {time or '-'}")
        lines.append("దయచేసి 15 నిమిషాలు ముందుగా రండి. ధన్యవాదాలు!")
        return "\n".join(lines)

    lines = [
        "VoxMed AI — Appointment Rescheduled 🔁",
        f"Hospital: {hosp}",
        f"Patient: {pname}",
    ]
    if old_date:
        lines.append(f"Previous Date: {old_date}")
    lines.append(f"New Date & Time: {date or '-'} at {time or '-'}")
    lines.append("Please arrive 15 mins early. Thank you!")
    return "\n".join(lines)


async def _send_green_api_message(
    *,
    recipient_e164: str,
    body: str,
    id_instance: str,
    api_token: str,
    api_url: str = "https://api.green-api.com",
) -> tuple[bool, str]:
    """POST a full custom WhatsApp message via Green-API. Returns (ok, idMessage_or_error)."""
    base = (api_url or "https://api.green-api.com").strip().rstrip("/")
    url = f"{base}/waInstance{id_instance}/sendMessage/{api_token}"
    chat_id = f"{recipient_e164.lstrip('+')}@c.us"
    try:
        async with httpx.AsyncClient(timeout=12.0, follow_redirects=True) as client:
            resp = await client.post(
                url,
                json={"chatId": chat_id, "message": body},
                headers={"Content-Type": "application/json"},
            )
        if 200 <= resp.status_code < 300:
            data = resp.json()
            return True, str(data.get("idMessage", "sent"))
        return False, f"Green-API error {resp.status_code}: {resp.text[:200]}"
    except Exception as exc:
        return False, f"Green-API network error: {exc}"


async def _send_twilio_message(
    *,
    to: str,
    from_: str,
    body: str,
    account_sid: str,
    auth_token: str,
    content_sid: str | None = None,
) -> tuple[bool, str]:
    """POST one message via Twilio REST API. Returns (ok, sid_or_error)."""
    url = _TWILIO_MESSAGES_URL.format(sid=account_sid)
    form_data: dict[str, str] = {"To": to, "From": from_}
    if content_sid:
        form_data["ContentSid"] = content_sid
    else:
        form_data["Body"] = body
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(
                url,
                data=form_data,
                auth=(account_sid, auth_token),
            )
        if 200 <= resp.status_code < 300:
            data = resp.json()
            return True, str(data.get("sid", "sent"))

        try:
            err_json = resp.json()
            code = err_json.get("code", resp.status_code)
            msg = err_json.get("message", resp.text[:200])
        except Exception:
            code = resp.status_code
            msg = resp.text[:200]

        hint = ""
        if str(code) == "63015":
            hint = " (Recipient must send the Twilio WhatsApp Sandbox join code to +14155238886 first)"
        elif str(code) == "21608":
            hint = " (Twilio Trial SMS only sends to verified Caller IDs)"
        return False, f"Twilio error {code}: {msg}{hint}"
    except Exception as exc:
        return False, f"Network/HTTP error: {exc}"


async def send_confirmation(
    *,
    event: str,
    phone: str | None,
    language: str = "English",
    patient_name: str | None = None,
    hospital: str | None = None,
    doctor: str | None = None,
    department: str | None = None,
    date: str | None = None,
    time: str | None = None,
    old_date: str | None = None,
    appointment_id: int | str | None = None,
    channel_override: str | None = None,
) -> dict[str, Any]:
    """Send a localized WhatsApp and/or SMS confirmation message via Twilio.

    Never raises — always returns a structured status dict so call flows stay resilient.
    """
    channel = (channel_override or os.getenv("NOTIFY_CHANNEL") or config.NOTIFY_CHANNEL or "whatsapp").strip().lower()
    if channel in ("off", "none", "disabled", "false", "0"):
        return {"sent": False, "skipped": True, "reason": "NOTIFY_CHANNEL=off", "channels": [], "errors": []}

    fallback_phone = os.getenv("NOTIFY_FALLBACK_PHONE") or config.NOTIFY_FALLBACK_PHONE
    recipient = normalize_phone(phone) or normalize_phone(fallback_phone)
    if not recipient:
        logger.info("Notification skipped (%s): no recipient phone number available", event)
        return {"sent": False, "skipped": True, "reason": "no_recipient_phone", "channels": [], "errors": []}

    sid = (os.getenv("TWILIO_ACCOUNT_SID") or config.TWILIO_ACCOUNT_SID or "").strip()
    token = (os.getenv("TWILIO_AUTH_TOKEN") or config.TWILIO_AUTH_TOKEN or "").strip()
    has_twilio = bool(sid and token)

    green_id = (os.getenv("GREEN_API_ID_INSTANCE") or config.GREEN_API_ID_INSTANCE or "").strip()
    green_token = (os.getenv("GREEN_API_TOKEN") or config.GREEN_API_TOKEN or "").strip()
    green_url = (os.getenv("GREEN_API_URL") or config.GREEN_API_URL or "https://api.green-api.com").strip()
    has_green_api = bool(green_id and green_token)

    if not has_green_api and not has_twilio:
        logger.warning("Notification skipped (%s): neither Green-API nor Twilio credentials configured", event)
        return {"sent": False, "skipped": True, "reason": "missing_notification_credentials", "channels": [], "errors": []}

    wa_from = (os.getenv("TWILIO_WHATSAPP_FROM") or config.TWILIO_WHATSAPP_FROM or "whatsapp:+14155238886").strip()
    if wa_from and not wa_from.lower().startswith("whatsapp:"):
        wa_from = f"whatsapp:{wa_from}"
    wa_content_sid = (os.getenv("TWILIO_WHATSAPP_CONTENT_SID") or config.TWILIO_WHATSAPP_CONTENT_SID or "").strip() or None
    sms_from = (os.getenv("TWILIO_PHONE_NUMBER") or config.TWILIO_PHONE_NUMBER or "").strip()

    body = format_confirmation_message(
        event=event,
        language=language,
        patient_name=patient_name,
        hospital=hospital,
        doctor=doctor,
        department=department,
        date=date,
        time=time,
        old_date=old_date,
        appointment_id=appointment_id,
    )

    sent_channels: list[dict[str, str]] = []
    errors: list[str] = []

    async def _try_green_api() -> bool:
        if not has_green_api:
            errors.append("greenapi: GREEN_API_ID_INSTANCE or GREEN_API_TOKEN not configured")
            return False
        ok, info = await _send_green_api_message(
            recipient_e164=recipient,
            body=body,
            id_instance=green_id,
            api_token=green_token,
            api_url=green_url,
        )
        if ok:
            sent_channels.append({"channel": "whatsapp_greenapi", "sid": info})
            logger.info("Green-API WhatsApp confirmation sent | event=%s | to=%s | id=%s", event, mask_phone(recipient), info)
            return True
        errors.append(f"greenapi: {info}")
        logger.warning("Green-API WhatsApp confirmation failed | event=%s | to=%s | %s", event, mask_phone(recipient), info)
        return False

    async def _try_twilio_whatsapp() -> bool:
        if not has_twilio:
            errors.append("whatsapp: TWILIO_ACCOUNT_SID or TWILIO_AUTH_TOKEN not configured")
            return False
        if not wa_from:
            errors.append("whatsapp: TWILIO_WHATSAPP_FROM not configured")
            return False
        ok, info = await _send_twilio_message(
            to=f"whatsapp:{recipient}",
            from_=wa_from,
            body=body,
            account_sid=sid,
            auth_token=token,
            content_sid=wa_content_sid,
        )
        if ok:
            sent_channels.append({"channel": "whatsapp", "sid": info})
            logger.info("Twilio WhatsApp confirmation sent | event=%s | to=%s | sid=%s", event, mask_phone(recipient), info)
            return True
        errors.append(f"whatsapp: {info}")
        logger.warning("Twilio WhatsApp confirmation failed | event=%s | to=%s | %s", event, mask_phone(recipient), info)
        return False

    async def _try_whatsapp() -> bool:
        # Prefer Green-API when configured (supports full custom multilingual text without trial template locks)
        if has_green_api:
            if await _try_green_api():
                return True
            if has_twilio:
                return await _try_twilio_whatsapp()
            return False
        return await _try_twilio_whatsapp()

    async def _try_sms() -> bool:
        if not has_twilio:
            errors.append("sms: TWILIO_ACCOUNT_SID or TWILIO_AUTH_TOKEN not configured")
            return False
        if not sms_from:
            errors.append("sms: TWILIO_PHONE_NUMBER not configured")
            return False
        ok, info = await _send_twilio_message(
            to=recipient,
            from_=sms_from,
            body=body,
            account_sid=sid,
            auth_token=token,
        )
        if ok:
            sent_channels.append({"channel": "sms", "sid": info})
            logger.info("SMS confirmation sent | event=%s | to=%s | sid=%s", event, mask_phone(recipient), info)
            return True
        errors.append(f"sms: {info}")
        logger.warning("SMS confirmation failed | event=%s | to=%s | %s", event, mask_phone(recipient), info)
        return False

    if channel in ("greenapi", "green_api", "green-api"):
        await _try_green_api()
    elif channel == "whatsapp":
        await _try_whatsapp()
    elif channel == "sms":
        await _try_sms()
    elif channel == "both":
        await _try_whatsapp()
        await _try_sms()
    elif channel == "auto":
        if not await _try_whatsapp():
            await _try_sms()
    else:
        await _try_whatsapp()

    result = {
        "sent": bool(sent_channels),
        "skipped": False,
        "recipient": mask_phone(recipient),
        "channels": sent_channels,
        "errors": errors,
    }

    try:
        if sent_channels:
            ch_names = ",".join(c["channel"] for c in sent_channels)
            save_ai_log("NOTIFY", "INFO", f"Sent {event} confirmation via {ch_names} to {mask_phone(recipient)}")
        elif errors:
            save_ai_log("NOTIFY", "WARNING", f"Failed {event} confirmation to {mask_phone(recipient)}: {'; '.join(errors)[:200]}")
    except Exception:
        pass

    return result


def schedule_confirmation(**kwargs: Any) -> asyncio.Task | None:
    """Fire-and-forget confirmation delivery on the running event loop (0 ms added to voice latency)."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        logger.debug("No running event loop — skipping async confirmation scheduling")
        return None

    task = loop.create_task(send_confirmation(**kwargs))
    _background_tasks.add(task)

    def _on_done(t: asyncio.Task) -> None:
        _background_tasks.discard(t)
        if not t.cancelled():
            exc = t.exception()
            if exc is not None:
                logger.warning("Background confirmation task raised: %s", exc)

    task.add_done_callback(_on_done)
    return task
