# config.py – Central configuration for VoxMed AI
import os
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()  # loads .env from the project root into os.environ

# ── Project Paths ──────────────────────────────────────────────
BASE_DIR = Path(__file__).resolve().parent
INPUT_DIR = BASE_DIR / "input"
OUTPUT_DIR = BASE_DIR / "output"

# ── Database Settings ──────────────────────────────────────────
# DATABASE_URL: set this env var to use PostgreSQL (production / Render).
# When not set the app falls back to the local SQLite file (voxmed.db).
DATABASE_URL: str = os.getenv("DATABASE_URL", "")
DB_PATH = BASE_DIR / "voxmed.db"  # Used only when DATABASE_URL is not set
DB_ECHO = False  # Set True to log all SQL queries (for debugging)

# ── Audio Settings ─────────────────────────────────────────────
AUDIO_CHUNK = 1024          # Number of frames per buffer
AUDIO_FORMAT_NAME = "int16" # Will be mapped to pyaudio format
AUDIO_CHANNELS = 1          # Mono audio (1 channel)
AUDIO_RATE = 44100          # Sample rate in Hz
AUDIO_DURATION = 50         # Default recording duration in seconds
TEMP_AUDIO_FILE = str(OUTPUT_DIR / "temp_recording.wav")
SILENCE_THRESHOLD = 500     # RMS amplitude below which audio is considered silent
SILENCE_DURATION  = 0.6     # Seconds of continuous silence before recording stops

# ── Language Settings ──────────────────────────────────────────
SUPPORTED_LANGUAGES = {
    "1": {"code": "en-US", "name": "English", "tts_lang": "en"},
    "2": {"code": "hi-IN", "name": "Hindi",   "tts_lang": "hi"},
    "3": {"code": "kn",    "name": "Kannada", "tts_lang": "kn"},
    "4": {"code": "te",    "name": "Telugu",  "tts_lang": "te"},
}
DEFAULT_LANGUAGE = "1"  # English

# ── Whisper (faster-whisper) ───────────────────────────────────
WHISPER_MODEL        = "tiny"  # Options: tiny, base, small, medium, large-v3 (tiny = fastest on CPU)
WHISPER_DEVICE       = "cpu"
WHISPER_COMPUTE_TYPE = "int8"

# ── Logging ────────────────────────────────────────────────────
LOG_FILE = str(BASE_DIR / "output" / "voxmed.log")
LOG_LEVEL = "INFO"

# ── Symptom → Department mapping ─────────────────────────────
# Each symptom keyword maps to (department_name, priority).
# When symptoms span multiple departments, highest total priority wins.
# Priority scale: higher number = more specific / urgent department.
SYMPTOM_TO_DEPARTMENT: dict[str, tuple[str, int]] = {
    # General Medicine (priority 1 — catch-all)
    "fever":           ("General Medicine", 1),
    "cold":            ("General Medicine", 1),
    "cough":           ("General Medicine", 1),
    "body ache":       ("General Medicine", 1),
    "weakness":        ("General Medicine", 1),
    "fatigue":         ("General Medicine", 1),
    "headache":        ("General Medicine", 1),
    "vomiting":        ("General Medicine", 1),
    "nausea":          ("General Medicine", 1),
    "diarrhea":        ("General Medicine", 1),
    "stomach ache":    ("General Medicine", 1),
    "loss of appetite": ("General Medicine", 1),
    # Cardiology (priority 3)
    "chest pain":      ("Cardiology", 3),
    "palpitations":    ("Cardiology", 3),
    "heart palpitation": ("Cardiology", 3),
    "breathlessness":  ("Cardiology", 3),
    "shortness of breath": ("Cardiology", 3),
    "irregular heartbeat": ("Cardiology", 3),
    # Dermatology (priority 2)
    "skin rash":       ("Dermatology", 2),
    "itching":         ("Dermatology", 2),
    "acne":            ("Dermatology", 2),
    "eczema":          ("Dermatology", 2),
    "psoriasis":       ("Dermatology", 2),
    "hair loss":       ("Dermatology", 2),
    # Orthopedics (priority 2)
    "joint pain":      ("Orthopedics", 2),
    "fracture":        ("Orthopedics", 2),
    "back pain":       ("Orthopedics", 2),
    "knee pain":       ("Orthopedics", 2),
    "bone pain":       ("Orthopedics", 2),
    "muscle pain":     ("Orthopedics", 2),
    # Ophthalmology (priority 2)
    "eye pain":        ("Ophthalmology", 2),
    "blurred vision":  ("Ophthalmology", 2),
    "red eye":         ("Ophthalmology", 2),
    "watery eyes":     ("Ophthalmology", 2),
    # ENT (priority 2)
    "ear pain":        ("ENT", 2),
    "hearing loss":    ("ENT", 2),
    "sore throat":     ("ENT", 2),
    "runny nose":      ("ENT", 2),
    "nasal congestion": ("ENT", 2),
    # Neurology (priority 3)
    "seizure":         ("Neurology", 3),
    "numbness":        ("Neurology", 3),
    "memory loss":     ("Neurology", 3),
    "dizziness":       ("Neurology", 2),
    "migraine":        ("Neurology", 2),
    # Gastroenterology (priority 2)
    "bloating":        ("Gastroenterology", 2),
    "acid reflux":     ("Gastroenterology", 2),
    "constipation":    ("Gastroenterology", 2),
    "abdominal pain":  ("Gastroenterology", 2),
}
DEFAULT_DEPARTMENT = "General Medicine"

# ── Admin API ──────────────────────────────────────────────────
API_HOST = "127.0.0.1"
API_PORT = 8000
ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "admin")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "voxmed123")

# ── LLM — shared settings ──────────────────────────────────────
LLM_TEMPERATURE               = 0.1
LLM_MAX_TOKENS_UNDERSTANDING  = 250
LLM_MAX_TOKENS_RESPONSE       = 80
LLM_TIMEOUT                   = 2.8  # Seconds before giving up on a provider (kept <5s for Twilio trial timeout)

# ── LLM — per-provider credentials ────────────────────────────
# Each entry: (env_var_name, base_url, model)
LLM_PROVIDERS: dict[str, dict] = {
    "gemini": {
        "api_key":  os.getenv("GEMINI_API_KEY", ""),
        "base_url": "https://generativelanguage.googleapis.com/v1beta",
        "model":    "gemini-3.6-flash",
    },
    "gemini_2": {
        "api_key":  os.getenv("GEMINI_API_KEY_2", ""),
        "base_url": "https://generativelanguage.googleapis.com/v1beta",
        "model":    "gemini-3.6-flash",
    },
    "groq": {
        "api_key":  os.getenv("GROQ_API_KEY", ""),
        "base_url": "https://api.groq.com/openai/v1",
        "model":    "openai/gpt-oss-20b",  # verified active on this account (2026-08)
        "json_mode": False,  # gpt-oss returns 400 for response_format json_object
    },
    "groq_120b": {
        "api_key":  os.getenv("GROQ_API_KEY", ""),
        "base_url": "https://api.groq.com/openai/v1",
        "model":    "openai/gpt-oss-120b",  # verified active on this account (2026-08)
        "json_mode": False,
    },
    "groq_qwen": {
        "api_key":  os.getenv("GROQ_API_KEY", ""),
        "base_url": "https://api.groq.com/openai/v1",
        "model":    "qwen/qwen3.8-27b",  # verified active on this account (2026-08)
        "json_mode": True,
    },
    # ── Groq key 2 (second free-tier account — rate-limit fallback) ──────────────
    "groq_k2": {
        "api_key":  os.getenv("GROQ_API_KEY_2", ""),
        "base_url": "https://api.groq.com/openai/v1",
        "model":    "openai/gpt-oss-20b",
        "json_mode": False,
    },
    "groq_120b_k2": {
        "api_key":  os.getenv("GROQ_API_KEY_2", ""),
        "base_url": "https://api.groq.com/openai/v1",
        "model":    "openai/gpt-oss-120b",
        "json_mode": False,
    },
    "groq_qwen_k2": {
        "api_key":  os.getenv("GROQ_API_KEY_2", ""),
        "base_url": "https://api.groq.com/openai/v1",
        "model":    "qwen/qwen3.8-27b",
        "json_mode": True,
    },
    # ── Groq key 3 (third free-tier account — rate-limit fallback) ───────────────
    "groq_k3": {
        "api_key":  os.getenv("GROQ_API_KEY_3", ""),
        "base_url": "https://api.groq.com/openai/v1",
        "model":    "openai/gpt-oss-20b",
        "json_mode": False,
    },
    "groq_120b_k3": {
        "api_key":  os.getenv("GROQ_API_KEY_3", ""),
        "base_url": "https://api.groq.com/openai/v1",
        "model":    "openai/gpt-oss-120b",
        "json_mode": False,
    },
    "groq_qwen_k3": {
        "api_key":  os.getenv("GROQ_API_KEY_3", ""),
        "base_url": "https://api.groq.com/openai/v1",
        "model":    "qwen/qwen3.8-27b",
        "json_mode": True,
    },
    # ── Groq key 4 (fourth free-tier account — rate-limit fallback) ──────────────
    "groq_k4": {
        "api_key":  os.getenv("GROQ_API_KEY_4", ""),
        "base_url": "https://api.groq.com/openai/v1",
        "model":    "openai/gpt-oss-20b",
        "json_mode": False,
    },
    "groq_120b_k4": {
        "api_key":  os.getenv("GROQ_API_KEY_4", ""),
        "base_url": "https://api.groq.com/openai/v1",
        "model":    "openai/gpt-oss-120b",
        "json_mode": False,
    },
    "groq_qwen_k4": {
        "api_key":  os.getenv("GROQ_API_KEY_4", ""),
        "base_url": "https://api.groq.com/openai/v1",
        "model":    "qwen/qwen3.8-27b",
        "json_mode": True,
    },
    # cerebras: disabled — account requires payment (402)
    # mistral:  disabled — invalid API key (401)
    "openrouter": {
        "api_key":  os.getenv("OPENROUTER_API_KEY", ""),
        "base_url": "https://openrouter.ai/api/v1",
        "model":    "google/gemma-4-26b-a4b-it:free",
    },
}

# Failover order: Groq key 1→2→3→4 → Gemini → Gemini 2 → OpenRouter
# Each key set only activates when the previous key is rate-limited (429 → 60s cooldown).
# Keys with no api_key configured are automatically skipped.
LLM_PROVIDER_CHAIN: list[str] = [
    "groq",    "groq_qwen",    "groq_120b",    # Groq API key 1
    "groq_k2", "groq_qwen_k2", "groq_120b_k2", # Groq API key 2
    "groq_k3", "groq_qwen_k3", "groq_120b_k3", # Groq API key 3
    "groq_k4", "groq_qwen_k4", "groq_120b_k4", # Groq API key 4
    "gemini", "gemini_2",                        # Gemini fallback
    "openrouter",                                # Last resort
]

# ── Admin Dashboard Credentials ────────────────────────────────
ADMIN_USERNAME: str = os.getenv("ADMIN_USERNAME", "admin")
ADMIN_PASSWORD: str = os.getenv("ADMIN_PASSWORD", "voxmed123")

# ── Twilio (Phase 10) ─────────────────────────────────────────
TWILIO_ACCOUNT_SID:  str = os.getenv("TWILIO_ACCOUNT_SID",  "")
TWILIO_AUTH_TOKEN:   str = os.getenv("TWILIO_AUTH_TOKEN",   "")
TWILIO_PHONE_NUMBER: str = os.getenv("TWILIO_PHONE_NUMBER", "")

# ── Confirmation Notifications (WhatsApp / SMS) ───────────────
# NOTIFY_CHANNEL: "greenapi", "whatsapp" (default), "sms", "both", "auto", or "off"
NOTIFY_CHANNEL:              str = os.getenv("NOTIFY_CHANNEL",              "whatsapp").strip().lower()
TWILIO_WHATSAPP_FROM:        str = os.getenv("TWILIO_WHATSAPP_FROM",        "whatsapp:+14155238886")
TWILIO_WHATSAPP_CONTENT_SID: str = os.getenv("TWILIO_WHATSAPP_CONTENT_SID", "")
NOTIFY_FALLBACK_PHONE:       str = os.getenv("NOTIFY_FALLBACK_PHONE",       "")
BOLNA_AGENT_NUMBER:          str = os.getenv("BOLNA_AGENT_NUMBER",          "")

# Green-API (free Developer WhatsApp instance — full custom multilingual confirmations)
GREEN_API_ID_INSTANCE:       str = os.getenv("GREEN_API_ID_INSTANCE",       "")
GREEN_API_TOKEN:             str = os.getenv("GREEN_API_TOKEN",             "")
GREEN_API_URL:               str = os.getenv("GREEN_API_URL",               "https://api.green-api.com")

# ── Cloud STT — OpenAI Whisper API (Phase 10) ─────────────────
# If OPENAI_API_KEY is set, processing/stt.py uses the Whisper API
# instead of the local faster-whisper model.
OPENAI_API_KEY:       str = os.getenv("OPENAI_API_KEY", "")
OPENAI_WHISPER_MODEL: str = os.getenv("OPENAI_WHISPER_MODEL", "whisper-1")

# ── Cloud TTS (Phase 10) ──────────────────────────────────────
# Provider chain: ElevenLabs → gTTS+pygame → pyttsx3
ELEVENLABS_API_KEY:  str = os.getenv("ELEVENLABS_API_KEY",  "")
ELEVENLABS_VOICE_ID: str = os.getenv("ELEVENLABS_VOICE_ID", "Rachel")
GOOGLE_APPLICATION_CREDENTIALS: str = os.getenv("GOOGLE_APPLICATION_CREDENTIALS", "")

# ── Deployment (Phase 10) ─────────────────────────────────────
# Set to your public Railway/Render URL once deployed (used for Twilio callbacks
# and CORS origin enforcement).
PUBLIC_BASE_URL: str = os.getenv("PUBLIC_BASE_URL", "http://localhost:8000")
