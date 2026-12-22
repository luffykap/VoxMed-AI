"""
tests/test_bolna.py
-------------------
Tests for the OpenAI-compatible Bolna AI Custom LLM endpoint (/v1/models and /v1/chat/completions).
"""
import json
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from api.server import app
from api import bolna_routes


@pytest.fixture(autouse=True)
def clear_bolna_sessions():
    bolna_routes._bolna_sessions.clear()
    yield
    bolna_routes._bolna_sessions.clear()


@pytest.fixture
def client():
    return TestClient(app, raise_server_exceptions=True)


def _parse_sse(raw_text: str) -> tuple[str, bool]:
    """Reassemble assistant text from OpenAI SSE stream and verify [DONE] terminator."""
    chunks = []
    saw_done = False
    for line in raw_text.splitlines():
        line = line.strip()
        if not line.startswith("data: "):
            continue
        payload = line[6:].strip()
        if payload == "[DONE]":
            saw_done = True
            break
        obj = json.loads(payload)
        assert obj["object"] == "chat.completion.chunk"
        delta = obj["choices"][0]["delta"]
        if "content" in delta:
            chunks.append(delta["content"])
    return "".join(chunks), saw_done


def test_v1_models_endpoint(client):
    r = client.get("/v1/models")
    assert r.status_code == 200
    data = r.json()
    assert data["object"] == "list"
    assert any(m["id"] == "voxmed-ai" for m in data["data"])


def test_bolna_sse_streaming_and_multiturn_session_tracking(client):
    # Turn 1: Bolna sends greeting test / hospital choice with stream=true
    r1 = client.post(
        "/v1/chat/completions",
        json={
            "model": "voxmed-ai",
            "stream": True,
            "messages": [
                {"role": "system", "content": "You are VoxMed AI."},
                {"role": "assistant", "content": "Welcome to VoxMed AI! Which hospital?"},
                {"role": "user", "content": "Manipal Hospital"},
            ],
        },
    )
    assert r1.status_code == 200
    assert "text/event-stream" in r1.headers["content-type"]
    reply1, saw_done1 = _parse_sse(r1.text)
    assert saw_done1 is True
    assert "Manipal Hospital" in reply1

    # Turn 2: Bolna sends growing messages[] WITHOUT any explicit call_id header -> must match session!
    async def fake_process(self, text: str) -> str:
        assert self.hospital_name == "Manipal Hospital"
        return f"Checked {self.hospital_name}: Dr. Joshi is free tomorrow at 10 AM for '{text}'."

    with patch.object(bolna_routes.ConversationOrchestrator, "process", new=fake_process):
        r2 = client.post(
            "/v1/chat/completions",
            json={
                "model": "voxmed-ai",
                "stream": True,
                "messages": [
                    {"role": "system", "content": "You are VoxMed AI."},
                    {"role": "assistant", "content": "Welcome to VoxMed AI! Which hospital?"},
                    {"role": "user", "content": "Manipal Hospital"},
                    {"role": "assistant", "content": reply1},
                    {"role": "user", "content": "I have chest pain"},
                ],
            },
        )
    assert r2.status_code == 200
    reply2, saw_done2 = _parse_sse(r2.text)
    assert saw_done2 is True
    assert "Manipal Hospital" in reply2
    assert "Dr. Joshi" in reply2


def test_bolna_hindi_and_emergency_detection(client):
    # Hindi symptom before naming hospital -> asks hospital in Hindi, then remembers symptom!
    r1 = client.post(
        "/v1/chat/completions",
        json={
            "model": "voxmed-ai",
            "stream": False,
            "call_id": "bolna_hi_1",
            "messages": [{"role": "user", "content": "मुझे बुखार है"}],
        },
    )
    assert r1.status_code == 200
    reply1 = r1.json()["choices"][0]["message"]["content"]
    assert "अपोलो" in reply1

    # Emergency short-circuit
    r_em = client.post(
        "/v1/chat/completions",
        json={
            "model": "voxmed-ai",
            "stream": False,
            "call_id": "bolna_em_1",
            "messages": [{"role": "user", "content": "This is a heart attack emergency"}],
        },
    )
    assert r_em.status_code == 200
    assert "112" in r_em.json()["choices"][0]["message"]["content"]


def test_bolna_bearer_auth_when_configured(client, monkeypatch):
    monkeypatch.setenv("BOLNA_API_KEY", "super-secret-bolna-key")
    r_bad = client.post(
        "/v1/chat/completions",
        headers={"Authorization": "Bearer wrong-key"},
        json={"model": "voxmed-ai", "messages": [{"role": "user", "content": "hello"}]},
    )
    assert r_bad.status_code == 401

    r_ok = client.post(
        "/v1/chat/completions",
        headers={"Authorization": "Bearer super-secret-bolna-key"},
        json={"model": "voxmed-ai", "messages": [{"role": "user", "content": "hello"}]},
    )
    assert r_ok.status_code == 200


def test_bolna_no_loop_after_completion_and_hangup_support(client):
    # Turn 1: Select hospital
    r1 = client.post(
        "/v1/chat/completions",
        json={
            "model": "voxmed-ai",
            "stream": False,
            "call_id": "bolna_done_1",
            "messages": [{"role": "user", "content": "Apollo Hospital"}],
        },
    )
    assert r1.status_code == 200
    reply1 = r1.json()["choices"][0]["message"]["content"]

    # Turn 2: Simulate completed booking (dm.is_finished = True) with a Bolna hangup tool provided
    async def fake_finish(self, text: str) -> str:
        self._finished = True
        return "Your appointment has been booked with Dr. Sharma tomorrow at 10:00."

    hangup_tools = [{"type": "function", "function": {"name": "end_call", "parameters": {}}}]
    with patch.object(bolna_routes.ConversationOrchestrator, "process", new=fake_finish):
        r2 = client.post(
            "/v1/chat/completions",
            json={
                "model": "voxmed-ai",
                "stream": False,
                "call_id": "bolna_done_1",
                "tools": hangup_tools,
                "messages": [
                    {"role": "user", "content": "Apollo Hospital"},
                    {"role": "assistant", "content": reply1},
                    {"role": "user", "content": "Yes confirm"},
                ],
            },
        )
    assert r2.status_code == 200
    c2 = r2.json()["choices"][0]
    assert "Goodbye" in c2["message"]["content"]
    assert c2["finish_reason"] == "tool_calls"
    assert c2["message"]["tool_calls"][0]["function"]["name"] == "end_call"

    # Turn 3: User says "Thank you" -> MUST NOT loop back to asking for hospital!
    r3 = client.post(
        "/v1/chat/completions",
        json={
            "model": "voxmed-ai",
            "stream": False,
            "call_id": "bolna_done_1",
            "messages": [
                {"role": "user", "content": "Apollo Hospital"},
                {"role": "assistant", "content": reply1},
                {"role": "user", "content": "Yes confirm"},
                {"role": "assistant", "content": c2["message"]["content"]},
                {"role": "user", "content": "Thank you"},
            ],
        },
    )
    assert r3.status_code == 200
    reply3 = r3.json()["choices"][0]["message"]["content"]
    assert "Goodbye" in reply3
    assert "Which hospital" not in reply3

    # Turn 4: Bolna internal "Hangup Using Prompt" JSON classifier check
    r4 = client.post(
        "/v1/chat/completions",
        json={
            "model": "voxmed-ai",
            "stream": False,
            "messages": [
                {"role": "system", "content": "Determine if the call should hangup. Return JSON with Yes or No."},
                {"role": "assistant", "content": c2["message"]["content"]},
                {"role": "user", "content": "Thank you"},
            ],
        },
    )
    assert r4.status_code == 200
    verdict = json.loads(r4.json()["choices"][0]["message"]["content"])
    assert verdict["hangup"] == "Yes"


def test_bolna_language_first_and_emergency_transfer_tool(client):
    # Turn 1: Caller picks Hindi first -> asks hospital in Hindi
    r1 = client.post(
        "/v1/chat/completions",
        json={
            "model": "voxmed-ai",
            "stream": False,
            "call_id": "bolna_lang_1",
            "messages": [{"role": "user", "content": "Hindi"}],
        },
    )
    assert r1.status_code == 200
    reply1 = r1.json()["choices"][0]["message"]["content"]
    assert "अपोलो" in reply1

    # Turn 2: Caller says Emergency -> invokes Bolna transfer_call tool!
    transfer_tools = [{"type": "function", "function": {"name": "transfer_call", "parameters": {}}}]
    r_em = client.post(
        "/v1/chat/completions",
        json={
            "model": "voxmed-ai",
            "stream": False,
            "call_id": "bolna_em_transfer_1",
            "tools": transfer_tools,
            "messages": [{"role": "user", "content": "Emergency"}],
        },
    )
    assert r_em.status_code == 200
    choice = r_em.json()["choices"][0]
    assert "receptionist" in choice["message"]["content"].lower()
    assert choice["finish_reason"] == "tool_calls"
    assert choice["message"]["tool_calls"][0]["function"]["name"] == "transfer_call"


def test_bolna_dtmf_keypad_language_hospital_and_emergency(client):
    # Turn 1: Caller presses 2# (Hindi) on phone keypad -> Hindi hospital menu (NOT Manipal Hospital!)
    r1 = client.post(
        "/v1/chat/completions",
        json={
            "model": "voxmed-ai",
            "stream": False,
            "call_id": "bolna_dtmf_1",
            "messages": [{"role": "user", "content": "2#"}],
        },
    )
    assert r1.status_code == 200
    reply1 = r1.json()["choices"][0]["message"]["content"]
    assert "1 दबाएं" in reply1 and "2 दबाएं" in reply1 and "3 दबाएं" in reply1

    # Turn 2: Caller presses [DTMF: 3] (Fortis Hospital) -> Fortis Hospital Hindi greeting (stays Hindi, NOT Kannada!)
    r2 = client.post(
        "/v1/chat/completions",
        json={
            "model": "voxmed-ai",
            "stream": False,
            "call_id": "bolna_dtmf_1",
            "messages": [
                {"role": "user", "content": "2#"},
                {"role": "assistant", "content": reply1},
                {"role": "user", "content": "[DTMF: 3]"},
            ],
        },
    )
    assert r2.status_code == 200
    reply2 = r2.json()["choices"][0]["message"]["content"]
    assert "Fortis Hospital" in reply2
    assert "स्वागत" in reply2

    # Emergency via keypad 0#
    transfer_tools = [{"type": "function", "function": {"name": "transfer_call", "parameters": {}}}]
    r0 = client.post(
        "/v1/chat/completions",
        json={
            "model": "voxmed-ai",
            "stream": False,
            "call_id": "bolna_dtmf_0",
            "tools": transfer_tools,
            "messages": [{"role": "user", "content": "0#"}],
        },
    )
    assert r0.status_code == 200
    assert r0.json()["choices"][0]["message"]["tool_calls"][0]["function"]["name"] == "transfer_call"


def test_bolna_language_stays_locked_on_dates_times_and_whisper_script(client):
    # Turn 1: Caller picks English
    r1 = client.post(
        "/v1/chat/completions",
        json={"model": "voxmed-ai", "stream": False, "call_id": "bolna_lock_en", "messages": [{"role": "user", "content": "English"}]},
    )
    assert r1.status_code == 200
    # Turn 2: Caller picks Apollo Hospital
    r2 = client.post(
        "/v1/chat/completions",
        json={
            "model": "voxmed-ai", "stream": False, "call_id": "bolna_lock_en",
            "messages": [{"role": "user", "content": "English"}, {"role": "assistant", "content": r1.json()["choices"][0]["message"]["content"]}, {"role": "user", "content": "Apollo Hospital"}],
        },
    )
    assert r2.status_code == 200

    # Turn 3: Caller says "December 2 at 3 PM" (contains "2" and "3"!) and Turn 4 Whisper outputs Devanagari "कपिल"
    seen_langs = []
    async def spy_process(self, text: str) -> str:
        seen_langs.append(self.memory.language)
        return "Got it."

    with patch.object(bolna_routes.ConversationOrchestrator, "process", new=spy_process):
        for utterance in ("Tomorrow at 2 PM or 3 PM", "24 दिसंबर", "two o'clock"):
            r = client.post(
                "/v1/chat/completions",
                json={"model": "voxmed-ai", "stream": False, "call_id": "bolna_lock_en", "messages": [{"role": "user", "content": utterance}]},
            )
            assert r.status_code == 200

    assert seen_langs == ["English", "English", "English"]


def test_bolna_ignores_filler_noise_without_llm_call(client):
    # Setup Telugu session at Apollo Hospital
    client.post("/v1/chat/completions", json={"model": "voxmed-ai", "call_id": "bolna_filler", "messages": [{"role": "user", "content": "dtmf_number: 4"}]})
    client.post("/v1/chat/completions", json={"model": "voxmed-ai", "call_id": "bolna_filler", "messages": [{"role": "user", "content": "dtmf_number: 1"}]})

    called = []
    async def fail_if_called(self, text: str) -> str:
        called.append(text)
        return "should not run"

    with patch.object(bolna_routes.ConversationOrchestrator, "process", new=fail_if_called):
        for noise in ("आ", "uh", "hmm", "a"):
            r = client.post("/v1/chat/completions", json={"model": "voxmed-ai", "call_id": "bolna_filler", "messages": [{"role": "user", "content": noise}]})
            assert r.status_code == 200
            assert "వింటున్నాను" in r.json()["choices"][0]["message"]["content"]
    assert called == []


@pytest.mark.asyncio
async def test_hallucinated_doctor_discarded_and_closest_slots_ranked():
    from datetime import date, timedelta
    import database
    from processing.orchestrator import ConversationOrchestrator
    from services import llm_client

    # Seed Apollo Hospital with real General Medicine doctors at 09:00, 10:00, 11:00, 12:00
    conn = database.get_connection()
    cur = conn.cursor()
    cur.execute("INSERT OR IGNORE INTO Departments (name, hospital_id) VALUES ('General Medicine', 1)")
    dept_id = cur.execute("SELECT id FROM Departments WHERE name = 'General Medicine' AND hospital_id = 1").fetchone()["id"]
    tomorrow = (date.today() + timedelta(days=1)).isoformat()
    for doc_name in ("Dr. Deepti", "Dr. Meera", "Dr. Rahul"):
        cur.execute("INSERT INTO Doctors (name, department_id, hospital_id) VALUES (?, ?, 1)", (doc_name, dept_id))
        doc_id = cur.lastrowid
        for t in ("09:00", "10:00", "11:00", "12:00"):
            cur.execute("INSERT OR IGNORE INTO Slots (doctor_id, slot_date, slot_time, is_booked) VALUES (?, ?, ?, 0)", (doc_id, tomorrow, t))
    conn.commit()
    conn.close()

    dm = ConversationOrchestrator(language="English", hospital_id=1, hospital_name="Apollo Hospital")

    # 1. Hallucinated "Dr. King" from garbled STT must be discarded and NOT satisfy medical_need
    async def fake_understand_hallucinated(memory, text, detect_intent=True):
        return {"intent": "book_appointment", "entities": {"doctor": "Dr. King"}, "confidence": 0.9}

    with patch.object(llm_client, "understand", side_effect=fake_understand_hallucinated):
        reply = await dm.process("माकू हिड्डे king का")
    assert dm.memory.entities.get("doctor") is None
    assert dm.memory.entities.get("medical_need") is None
    assert "symptoms" in reply.lower()

    # 2. Asking for 11:00 when 3 doctors have 09:00 free MUST be recognized as exact match (returns None!)
    dm.memory.entities.update({"department": "General Medicine", "date": tomorrow, "time": "11:00", "medical_need": True})
    check_11 = await dm._check_slot_before_name()
    assert check_11 is None  # 11:00 is genuinely free!

    # 3. Asking for 10:30 (half-hour) -> closest ranked alternatives MUST be 10:00, 11:00 (closest to 10:30, NOT 3x 09:00!)
    alts = dm._find_alternative_slots(tomorrow, requested_time="10:30", limit=3)
    alt_times = [a["slot_time"] for a in alts]
    assert "10:00" in alt_times
    assert "11:00" in alt_times
    assert alt_times[:2] in (["10:00", "11:00"], ["11:00", "10:00"])


@pytest.mark.asyncio
async def test_symptom_fallback_and_extract_prompt_include_symptoms():
    from processing.orchestrator import ConversationOrchestrator
    from services import llm_client

    assert "symptoms:" in llm_client._SYSTEM_EXTRACT_ENTITIES
    assert "department:" in llm_client._SYSTEM_EXTRACT_ENTITIES

    dm = ConversationOrchestrator(language="English", hospital_id=3, hospital_name="Fortis Hospital")
    dm.memory.intent = "book_appointment"

    # Even if LLM returns empty entities for "i am having back pain", deterministic fallback captures it!
    async def fake_understand_empty(memory, text, detect_intent=False):
        return {"entities": {}, "intent_switch": False, "side_query": None}

    with patch.object(llm_client, "understand", side_effect=fake_understand_empty):
        reply = await dm.process("i am having back pain")

    assert dm.memory.entities["symptoms"] == ["back pain"]
    assert dm.memory.entities["department"] == "Orthopedics"
    assert dm.memory.entities["medical_need"] is True
    assert "date" in reply.lower() or "time" in reply.lower()


def test_bolna_deduplicates_instant_punctuation_refinement(client):
    client.post("/v1/chat/completions", json={"model": "voxmed-ai", "call_id": "bolna_dedup", "messages": [{"role": "user", "content": "dtmf_number: 1"}]})
    client.post("/v1/chat/completions", json={"model": "voxmed-ai", "call_id": "bolna_dedup", "messages": [{"role": "user", "content": "dtmf_number: 3"}]})

    calls = []

    async def spy_process(self, text: str) -> str:
        calls.append(text)
        return "What symptoms are you experiencing?"

    with patch.object(bolna_routes.ConversationOrchestrator, "process", new=spy_process):
        r1 = client.post(
            "/v1/chat/completions",
            json={"model": "voxmed-ai", "call_id": "bolna_dedup", "messages": [{"role": "user", "content": "i want to book an appointment"}]},
        )
        r2 = client.post(
            "/v1/chat/completions",
            json={"model": "voxmed-ai", "call_id": "bolna_dedup", "messages": [{"role": "user", "content": "I want to book an appointment."}]},
        )

    assert r1.status_code == 200 and r2.status_code == 200
    assert calls == ["i want to book an appointment"]
    assert r1.json()["choices"][0]["message"]["content"] == r2.json()["choices"][0]["message"]["content"]






