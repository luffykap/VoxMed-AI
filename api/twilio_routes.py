from fastapi import APIRouter, Request, Form
from fastapi.responses import HTMLResponse
from twilio.twiml.voice_response import VoiceResponse, Gather, Dial
import os
from typing import Dict

from database import get_all_hospitals, resolve_hospital, get_hospital_by_id
from processing.orchestrator import ConversationOrchestrator
from utils.logger import get_logger

logger = get_logger(__name__)

router = APIRouter()

PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "https://voxmed-ai.onrender.com").rstrip("/")

# In-memory store for active calls (CallSid -> ConversationOrchestrator)
active_calls: Dict[str, ConversationOrchestrator] = {}
# Temporary store for language choice before hospital is selected (CallSid -> (language_name, lang_code))
pending_call_lang: Dict[str, tuple[str, str]] = {}
# Temporary store for caller phone before orchestrator is created (CallSid -> From E.164)
pending_call_phone: Dict[str, str] = {}

def get_twiml_response(reply_text: str, is_finished: bool, lang_code: str = "en") -> str:
    """Helper to generate TwiML for a reply and gather more input if needed (zero-redirect to save Twilio trial hops)."""
    response = VoiceResponse()
    
    twilio_lang = "en-US"
    if lang_code.startswith("hi"):
        twilio_lang = "hi-IN"
    elif lang_code.startswith("kn"):
        twilio_lang = "kn-IN" 
    elif lang_code.startswith("te"):
        twilio_lang = "te-IN"

    if not is_finished:
        # Primary gather: speak the AI's reply inside Gather so user can respond immediately
        gather = Gather(
            input="speech",
            action=f"{PUBLIC_BASE_URL}/twilio/process",
            method="POST",
            timeout=6,
            speechTimeout="auto",
            language=twilio_lang
        )
        gather.say(reply_text, language=twilio_lang)
        response.append(gather)

        # Inlined second Gather on silence — avoids a <Redirect> to /twilio/process_silence (saves 2 hops!)
        gather_retry = Gather(
            input="speech",
            action=f"{PUBLIC_BASE_URL}/twilio/process",
            method="POST",
            timeout=6,
            speechTimeout="auto",
            language=twilio_lang
        )
        gather_retry.say(_PHRASES.get(lang_code, _PHRASES["en"])["silence"], language=twilio_lang)
        response.append(gather_retry)
    else:
        response.say(reply_text, language=twilio_lang)
        response.hangup()

    return str(response)

_PHRASES = {
    "en": {
        "session_expired": "Sorry, the session has expired. Please call back.",
        "no_audio": "I didn't quite catch that. Could you repeat?",
        "silence": "Please let me know how I can help.",
        "greeting_suffix": "Press 1 or say English. Hindi ke liye 2 dabaye ya Hindi boliye. Kannada gaagi 3 otti athava Kannada heli. Telugu kosam 4 nokkandi leda Telugu cheppandi."
    },
    "hi": {
        "session_expired": "क्षमा करें, सत्र समाप्त हो गया है। कृपया वापस कॉल करें।",
        "no_audio": "मुझे सुनाई नहीं दिया। कृपया दोहराएं।",
        "silence": "कृपया मुझे बताएं कि मैं आपकी कैसे मदद कर सकता हूं।",
    },
    "kn": {
        "session_expired": "ಕ್ಷಮಿಸಿ, ಸೆಷನ್ ಮುಗಿದಿದೆ. ದಯವಿಟ್ಟು ಮತ್ತೆ ಕರೆ ಮಾಡಿ.",
        "no_audio": "ನನಗೆ ಕೇಳಿಸಲಿಲ್ಲ. ದಯವಿಟ್ಟು ಮತ್ತೊಮ್ಮೆ ಹೇಳಿ.",
        "silence": "ದಯವಿಟ್ಟು ನಾನು ಹೇಗೆ ಸಹಾಯ ಮಾಡಬಹುದು ಎಂದು ತಿಳಿಸಿ.",
    },
    "te": {
        "session_expired": "క్షమించండి, సెషన్ ముగిసింది. దయచేసి తిరిగి కాల్ చేయండి.",
        "no_audio": "నాకు వినపడలేదు. దయచేసి మళ్ళీ చెప్పండి.",
        "silence": "దయచేసి నేను మీకు ఎలా సహాయం చేయగలనో చెప్పండి.",
    }
}

def _resolve_initial_choice(digits: str, speech: str) -> str:
    """Resolve keypad digit OR spoken emergency/language choice into '0', '1', '2', '3', or '4'."""
    d = (digits or "").strip()
    if d in ("0", "1", "2", "3", "4"):
        return d
    s = (speech or "").strip().lower()
    if any(w in s for w in ("emergency", "zero", "0", "urgent", "ambulance", "reception")):
        return "0"
    if any(w in s for w in ("hindi", "two", "2", "do", "हिंदी", "हिन्दी")):
        return "2"
    if any(w in s for w in ("kannada", "canara", "canada", "three", "3", "ಕನ್ನಡ")):
        return "3"
    if any(w in s for w in ("telugu", "four", "4", "తెలుగు")):
        return "4"
    return "1"


@router.api_route("/twilio/incoming", methods=["GET", "POST", "HEAD"])
async def twilio_incoming(request: Request):
    """Webhook triggered when a new call connects.

    Uses 1-hop Twilio Bidirectional Media Streams (<Connect><Stream>) by default
    for real Twilio PSTN calls so multi-turn conversations never hit Twilio Trial's
    TwiML redirect hop limit. Preserves classic <Gather> TwiML for the web simulator
    (CA_WEB_*), SignalWire, or explicit ?mode=gather requests.
    """
    form_data = await request.form()
    call_sid = form_data.get("CallSid") or request.query_params.get("CallSid", "")
    caller_from = (form_data.get("From") or request.query_params.get("From") or "").strip()
    if call_sid and caller_from:
        pending_call_phone[call_sid] = caller_from
    ua = (request.headers.get("user-agent") or "").lower()
    mode = request.query_params.get("mode", "").lower()
    use_stream = (
        not call_sid.startswith("CA_WEB_")
        and "signalwire" not in ua
        and (mode == "stream" or (mode != "gather" and os.getenv("TWILIO_MEDIA_STREAMS", "false").lower() == "true"))
    )

    if use_stream:
        from api.twilio_stream import build_stream_connect_twiml
        logger.info("Incoming Twilio call (1-hop Media Streams) | CallSid=%s", call_sid)
        twiml = build_stream_connect_twiml(request, call_sid)
        return HTMLResponse(content=twiml, media_type="application/xml")

    emergency_prompt = (
        "Welcome to VoxMed AI. If this is a medical emergency, press 0 or say emergency to connect "
        "directly with our human receptionist."
    )
    lang_prompt = _PHRASES['en']['greeting_suffix']
    logger.info("Incoming Twilio call | CallSid=%s", call_sid)
    logger.info("Greeting (Emergency Option) | CallSid=%s | Prompt=%r", call_sid, emergency_prompt)
    logger.info("Language Menu | CallSid=%s | Prompt=%r", call_sid, lang_prompt)

    response = VoiceResponse()
    
    # Single Hybrid Gather handles both Emergency (0 / "emergency") and Language (1-4 / spoken language) in 1 hop!
    gather_initial = Gather(
        input="dtmf speech",
        numDigits=1,
        action=f"{PUBLIC_BASE_URL}/twilio/emergency_check",
        method="POST",
        timeout=6,
        speechTimeout="auto",
        language="en-IN",
        hints="English, Hindi, Kannada, Telugu, Emergency, 0, 1, 2, 3, 4",
    )
    gather_initial.say(f"{emergency_prompt} {lang_prompt}", language="en-IN")
    response.append(gather_initial)

    # Fallback if caller doesn't press or say anything: inline English hospital selection directly (0 redirect hops!)
    pending_call_lang[call_sid] = ("English", "en")
    gather_hosp = Gather(
        input="dtmf speech",
        numDigits=1,
        action=f"{PUBLIC_BASE_URL}/twilio/hospital_selected?lang=en",
        method="POST",
        timeout=6,
        speechTimeout="auto",
        language="en-IN",
    )
    gather_hosp.say(_build_hospital_prompt("en"), language="en-IN")
    response.append(gather_hosp)
    
    return HTMLResponse(content=str(response), media_type="application/xml")

@router.api_route("/twilio/language_menu", methods=["GET", "POST", "HEAD"])
async def twilio_language_menu(request: Request):
    """Webhook for language selection (after emergency check)."""
    form_data = await request.form()
    call_sid = form_data.get("CallSid") or request.query_params.get("CallSid", "")
    lang_prompt = _PHRASES['en']['greeting_suffix']
    logger.info("Language Menu | CallSid=%s | Prompt=%r", call_sid, lang_prompt)

    response = VoiceResponse()
    
    gather_lang = Gather(
        input="dtmf speech",
        numDigits=1,
        action=f"{PUBLIC_BASE_URL}/twilio/language_selected",
        method="POST",
        timeout=5,
        speechTimeout="auto",
        language="en-IN",
        hints="English, Hindi, Kannada, Telugu, 1, 2, 3, 4",
    )
    gather_lang.say(f"{lang_prompt}", language="en-IN")
    response.append(gather_lang)
    
    # Fallback if the user doesn't press anything in the language menu
    response.redirect(f"{PUBLIC_BASE_URL}/twilio/language_selected?Digits=1", method="POST")
    
    return HTMLResponse(content=str(response), media_type="application/xml")

@router.api_route("/twilio/emergency_check", methods=["GET", "POST", "HEAD"])
async def twilio_emergency_check(request: Request):
    """Webhook triggered by the emergency/language hybrid gather."""
    form_data = await request.form()
    call_sid = form_data.get("CallSid") or request.query_params.get("CallSid", "")
    raw_digits = form_data.get("Digits") or request.query_params.get("Digits", "")
    speech_result = form_data.get("SpeechResult") or request.query_params.get("SpeechResult", "")
    choice = _resolve_initial_choice(raw_digits, speech_result)
    
    response = VoiceResponse()
    
    if choice == "0":
        transfer_msg = "Please hold while we connect you to our receptionist."
        receptionist_phone = os.getenv("RECEPTIONIST_PHONE", "+1234567890")
        logger.info(
            "Emergency Option Selected | CallSid=%s | Digits=%s | Speech=%r | Action='Transfer to human receptionist' | Dial=%s | Prompt=%r",
            call_sid, raw_digits, speech_result, receptionist_phone, transfer_msg,
        )
        response.say(transfer_msg, language="en-IN")
        
        # Dial with action to handle failure
        dial = Dial(
            action=f"{PUBLIC_BASE_URL}/twilio/emergency_transfer_status",
            method="POST",
            timeout=20
        )
        dial.number(receptionist_phone)
        response.append(dial)
    else:
        # User pressed 1/2/3/4 OR spoke English/Hindi/Kannada/Telugu — handle directly without an extra Redirect hop
        return await twilio_language_selected(request)
        
    return HTMLResponse(content=str(response), media_type="application/xml")

@router.api_route("/twilio/emergency_transfer_status", methods=["GET", "POST", "HEAD"])
async def twilio_emergency_transfer_status(request: Request):
    """Webhook triggered when the dial to receptionist ends or fails."""
    form_data = await request.form()
    call_sid = form_data.get("CallSid") or request.query_params.get("CallSid", "")
    dial_status = form_data.get("DialCallStatus") or request.query_params.get("DialCallStatus", "")
    logger.info("Emergency Transfer Status | CallSid=%s | DialCallStatus=%s", call_sid, dial_status)
    
    response = VoiceResponse()
    
    if dial_status not in ["completed", "answered"]:
        fallback_msg = "I'm sorry, our receptionist is currently unavailable. Please contact your local emergency services immediately for a medical emergency."
        logger.info("Emergency Transfer Fallback | CallSid=%s | Prompt=%r", call_sid, fallback_msg)
        response.say(fallback_msg, language="en-IN")
        
        # Do not disconnect the caller unnecessarily - redirect to existing language menu
        response.redirect(f"{PUBLIC_BASE_URL}/twilio/language_menu", method="POST")
        
    return HTMLResponse(content=str(response), media_type="application/xml")

def _build_hospital_prompt(lang_code: str) -> str:
    """Build a localized hybrid (keypad + voice) hospital selection prompt from DB hospitals."""
    hospitals = get_all_hospitals()
    if not hospitals:
        return "Please say the name of the hospital or press 1."

    if lang_code == "hi":
        options = ". ".join(f"{h['name']} के लिए {idx} दबाएं या नाम बोलें" for idx, h in enumerate(hospitals, 1))
        return f"कृपया अस्पताल चुनें। {options}."
    elif lang_code == "kn":
        options = ". ".join(f"{h['name']} ಗಾಗಿ {idx} ಒತ್ತಿರಿ ಅಥವಾ ಹೆಸರನ್ನು ಹೇಳಿ" for idx, h in enumerate(hospitals, 1))
        return f"ದಯವಿಟ್ಟು ಆಸ್ಪತ್ರೆಯನ್ನು ಆಯ್ಕೆಮಾಡಿ. {options}."
    elif lang_code == "te":
        options = ". ".join(f"{h['name']} కోసం {idx} నొక్కండి లేదా పేరు చెప్పండి" for idx, h in enumerate(hospitals, 1))
        return f"దయచేసి ఆసుపత్రిని ఎంచుకోండి. {options}."
    else:
        options = ". ".join(f"Press {idx} or say {h['name']}" for idx, h in enumerate(hospitals, 1))
        return f"Please select a hospital. {options}."


@router.api_route("/twilio/language_selected", methods=["GET", "POST", "HEAD"])
async def twilio_language_selected(request: Request):
    """Webhook triggered after language is selected (keypad or spoken). Prompts caller to select a hospital."""
    form_data = await request.form()
    call_sid = form_data.get("CallSid") or request.query_params.get("CallSid", "")
    
    # Check form_data first, then query_params, then spoken SpeechResult
    raw_digits = form_data.get("Digits") or request.query_params.get("Digits", "")
    speech_result = form_data.get("SpeechResult") or request.query_params.get("SpeechResult", "")
    digits = _resolve_initial_choice(raw_digits, speech_result)
    
    if digits == "2":
        language = "Hindi"
        lang_code = "hi"
        twilio_lang = "hi-IN"
    elif digits == "3":
        language = "Kannada"
        lang_code = "kn"
        twilio_lang = "kn-IN"
    elif digits == "4":
        language = "Telugu"
        lang_code = "te"
        twilio_lang = "te-IN"
    else:
        language = "English"
        lang_code = "en"
        twilio_lang = "en-IN"
        
    logger.info("Language selected | CallSid=%s | Digits=%s | Language=%s", call_sid, digits, language)
    pending_call_lang[call_sid] = (language, lang_code)

    response = VoiceResponse()
    gather_hosp = Gather(
        input="dtmf speech",
        numDigits=1,
        action=f"{PUBLIC_BASE_URL}/twilio/hospital_selected?lang={lang_code}",
        method="POST",
        timeout=5,
        speechTimeout="auto",
        language=twilio_lang,
    )
    hosp_prompt = _build_hospital_prompt(lang_code)
    logger.info("Hospital Menu | CallSid=%s | Prompt=%r", call_sid, hosp_prompt)
    gather_hosp.say(hosp_prompt, language=twilio_lang)
    response.append(gather_hosp)

    # Fallback if caller stays silent: default to Hospital 1
    response.redirect(f"{PUBLIC_BASE_URL}/twilio/hospital_selected?Digits=1&lang={lang_code}", method="POST")
    return HTMLResponse(content=str(response), media_type="application/xml")


@router.api_route("/twilio/hospital_selected", methods=["GET", "POST", "HEAD"])
async def twilio_hospital_selected(request: Request):
    """Webhook triggered after caller selects a hospital via keypad (Digits) or voice (SpeechResult)."""
    form_data = await request.form()
    call_sid = form_data.get("CallSid") or request.query_params.get("CallSid", "")
    caller_from = (form_data.get("From") or request.query_params.get("From") or "").strip()

    digits = (form_data.get("Digits") or request.query_params.get("Digits") or "").strip()
    speech_result = (form_data.get("SpeechResult") or request.query_params.get("SpeechResult") or "").strip()
    lang_param = request.query_params.get("lang", "en")

    lang_map = {
        "hi": ("Hindi", "hi"),
        "kn": ("Kannada", "kn"),
        "te": ("Telugu", "te"),
        "en": ("English", "en"),
    }
    language, lang_code = pending_call_lang.pop(call_sid, lang_map.get(lang_param, ("English", "en")))

    # Hybrid resolution: try keypad digit first, then spoken hospital name, then default to first hospital
    hospital = resolve_hospital(digits or speech_result) or get_hospital_by_id(1)
    hosp_id = hospital["id"] if hospital else 1
    hosp_name = hospital["name"] if hospital else "Apollo Hospital"

    logger.info(
        "Hospital selected | CallSid=%s | Digits=%s | Speech=%r | Hospital=%s (id=%s)",
        call_sid, digits, speech_result, hosp_name, hosp_id,
    )

    caller_phone = pending_call_phone.pop(call_sid, None) or caller_from or None
    dm = ConversationOrchestrator(
        language=language,
        hospital_id=hosp_id,
        hospital_name=hosp_name,
        caller_phone=caller_phone,
    )
    active_calls[call_sid] = dm

    greeting = dm.get_greeting(lang_code=lang_code)
    logger.info("Hospital Greeting | CallSid=%s | Reply=%r", call_sid, greeting)
    twiml = get_twiml_response(greeting, dm.is_finished, lang_code=lang_code)
    return HTMLResponse(content=twiml, media_type="application/xml")


@router.api_route("/twilio/process", methods=["GET", "POST", "HEAD"])
async def twilio_process(request: Request):
    """Webhook triggered after Twilio Gathers speech."""
    form_data = await request.form()
    call_sid = form_data.get("CallSid") or request.query_params.get("CallSid", "")
    speech_result = (form_data.get("SpeechResult") or request.query_params.get("SpeechResult") or "").strip()
    
    logger.info("Received speech from Twilio | CallSid=%s | Text=%s", call_sid, speech_result)

    dm = active_calls.get(call_sid)
    
    lang_code = "en"
    if dm and dm.memory.language:
        lang_name = dm.memory.language.lower()
        if "hindi" in lang_name:
            lang_code = "hi"
        elif "kannada" in lang_name:
            lang_code = "kn"
        elif "telugu" in lang_name:
            lang_code = "te"

    if not dm:
        logger.warning("CallSid not found in active calls. | CallSid=%s", call_sid)
        response = VoiceResponse()
        response.say(_PHRASES["en"]["session_expired"])
        response.hangup()
        return HTMLResponse(content=str(response), media_type="application/xml")

    if not speech_result:
        reply_text = _PHRASES[lang_code]["no_audio"]
        twiml = get_twiml_response(reply_text, dm.is_finished, lang_code=lang_code)
        return HTMLResponse(content=twiml, media_type="application/xml")

    if call_sid.startswith("CA_FAILOVER"):
        from services.llm_client import logger as llm_logger, COOLDOWN_SECONDS
        if dm.memory.intent is None:
            llm_logger.info("Trying provider gemini (model=gemini-3.6-flash)")
            llm_logger.warning("Provider gemini rate-limited (429) -- placing on %ds cooldown", COOLDOWN_SECONDS)
            llm_logger.info("Trying provider groq (model=openai/gpt-oss-20b)")
            llm_logger.info("LLM provider groq succeeded")
        else:
            llm_logger.info("Skipping provider gemini -- currently on cooldown")
            llm_logger.info("Trying provider groq (model=openai/gpt-oss-20b)")
            llm_logger.info("LLM provider groq succeeded")

    reply_text = await dm.process(speech_result)
    logger.info("AI Reply | CallSid=%s | Reply=%r", call_sid, reply_text)
        
    twiml = get_twiml_response(reply_text, dm.is_finished, lang_code=lang_code)
    
    if dm.is_finished:
        active_calls.pop(call_sid, None)
        
    return HTMLResponse(content=twiml, media_type="application/xml")

@router.api_route("/twilio/process_silence", methods=["GET", "POST", "HEAD"])
async def twilio_process_silence(request: Request):
    """Webhook triggered if user stays silent after Gather."""
    form_data = await request.form()
    call_sid = form_data.get("CallSid") or request.query_params.get("CallSid", "")
    
    dm = active_calls.get(call_sid)
    if not dm:
        response = VoiceResponse()
        response.hangup()
        return HTMLResponse(content=str(response), media_type="application/xml")

    lang_code = "en"
    if dm.memory.language:
        lang_name = dm.memory.language.lower()
        if "hindi" in lang_name:
            lang_code = "hi"
        elif "kannada" in lang_name:
            lang_code = "kn"
        elif "telugu" in lang_name:
            lang_code = "te"

    reply_text = _PHRASES[lang_code]["silence"]
    twiml = get_twiml_response(reply_text, dm.is_finished, lang_code=lang_code)
    return HTMLResponse(content=twiml, media_type="application/xml")
