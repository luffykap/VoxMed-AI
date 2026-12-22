"""
tests/test_notifications.py
---------------------------
Unit & integration tests for WhatsApp / SMS confirmation notifications
across booking, cancellation, rescheduling, and Bolna caller phone capture.
"""

from datetime import date, timedelta
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from api.server import app
from api import bolna_routes
from database import get_connection, init_db
from processing.orchestrator import ConversationOrchestrator
from services import notifications


def test_normalize_phone_variants():
    assert notifications.normalize_phone("9876543210") == "+919876543210"
    assert notifications.normalize_phone("09876543210") == "+919876543210"
    assert notifications.normalize_phone("919876543210") == "+919876543210"
    assert notifications.normalize_phone("+91 98765-43210") == "+919876543210"
    assert notifications.normalize_phone("whatsapp:+919876543210") == "+919876543210"
    assert notifications.normalize_phone("+1 (415) 555-1234") == "+14155551234"
    assert notifications.normalize_phone("{{from_number}}") is None
    assert notifications.normalize_phone("null") is None
    assert notifications.normalize_phone("12345") is None
    assert notifications.normalize_phone(None) is None


def test_extract_bolna_caller_phone_outbound_and_inbound(monkeypatch):
    monkeypatch.delenv("BOLNA_AGENT_NUMBER", raising=False)

    # Outbound Bolna test call: from = Bolna Bangalore DID, to = Indian mobile
    sys_out = "You are VoxMed AI. CALLER_INFO: from=+918035731234 to=+919876543210"
    assert notifications.extract_bolna_caller_phone({}, {}, sys_out) == "+919876543210"

    # Inbound call: from = Indian mobile, to = Bolna DID
    sys_in = "You are VoxMed AI. CALLER_INFO: from=+919876543210 to=+918035731234"
    assert notifications.extract_bolna_caller_phone({}, {}, sys_in) == "+919876543210"

    # Explicit BOLNA_AGENT_NUMBER disambiguates even two mobile-looking numbers
    monkeypatch.setenv("BOLNA_AGENT_NUMBER", "+919000011111")
    sys_both = "CALLER_INFO: from=+919000011111 to=+919876543210"
    assert notifications.extract_bolna_caller_phone({}, {}, sys_both) == "+919876543210"

    # Explicit header beats everything
    assert (
        notifications.extract_bolna_caller_phone({"X-Bolna-User-Number": "9876543210"}, {}, "")
        == "+919876543210"
    )

    # Unresolved placeholders return None
    assert (
        notifications.extract_bolna_caller_phone(
            {}, {}, "CALLER_INFO: from={{from_number}} to={{to_number}}"
        )
        is None
    )


@pytest.mark.parametrize("lang", ["English", "Hindi", "Kannada", "Telugu"])
def test_format_confirmation_messages_all_events_and_languages(lang):
    booked = notifications.format_confirmation_message(
        event="booked",
        language=lang,
        patient_name="Kapil",
        hospital="Apollo Hospital",
        doctor="Dr. Deepti",
        department="General Medicine",
        date="2026-12-23",
        time="10:00",
        appointment_id=42,
    )
    assert "Apollo Hospital" in booked
    assert "Kapil" in booked
    assert "Dr. Deepti" in booked
    assert "2026-12-23" in booked
    assert "10:00" in booked
    assert "#VM-42" in booked

    canceled = notifications.format_confirmation_message(
        event="canceled",
        language=lang,
        patient_name="Kapil",
        hospital="Apollo Hospital",
        date="2026-12-23",
    )
    assert "Apollo Hospital" in canceled
    assert "Kapil" in canceled
    assert "2026-12-23" in canceled

    rescheduled = notifications.format_confirmation_message(
        event="rescheduled",
        language=lang,
        patient_name="Kapil",
        hospital="Apollo Hospital",
        old_date="2026-12-23",
        date="2026-12-24",
        time="11:00",
    )
    assert "Apollo Hospital" in rescheduled
    assert "2026-12-23" in rescheduled
    assert "2026-12-24" in rescheduled
    assert "11:00" in rescheduled


@pytest.mark.asyncio
async def test_send_confirmation_channels_and_auto_fallback(monkeypatch):
    monkeypatch.setenv("TWILIO_ACCOUNT_SID", "AC_TEST_SID")
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "TEST_TOKEN")
    monkeypatch.setenv("TWILIO_WHATSAPP_FROM", "whatsapp:+14155238886")
    monkeypatch.setenv("TWILIO_PHONE_NUMBER", "+15550001111")

    calls: list[dict] = []

    async def fake_send(*, to, from_, body, account_sid, auth_token, content_sid=None):
        calls.append({"to": to, "from_": from_, "body": body})
        return True, "SM_FAKE_123"

    monkeypatch.setattr(notifications, "_send_twilio_message", fake_send)

    # 1. WhatsApp mode
    monkeypatch.setenv("NOTIFY_CHANNEL", "whatsapp")
    res = await notifications.send_confirmation(
        event="booked",
        phone="9876543210",
        language="English",
        patient_name="Kapil",
        hospital="Apollo Hospital",
        doctor="Dr. Deepti",
        date="2026-12-23",
        time="10:00",
        appointment_id=7,
    )
    assert res["sent"] is True
    assert len(calls) == 1
    assert calls[0]["to"] == "whatsapp:+919876543210"
    assert calls[0]["from_"] == "whatsapp:+14155238886"

    # 2. Both mode (WhatsApp + SMS)
    calls.clear()
    monkeypatch.setenv("NOTIFY_CHANNEL", "both")
    res_both = await notifications.send_confirmation(
        event="canceled",
        phone="+919876543210",
        language="Hindi",
        patient_name="Kapil",
        hospital="Apollo Hospital",
        date="2026-12-23",
    )
    assert res_both["sent"] is True
    assert {c["channel"] for c in res_both["channels"]} == {"whatsapp", "sms"}
    assert [c["to"] for c in calls] == ["whatsapp:+919876543210", "+919876543210"]

    # 3. Auto mode: WhatsApp fails -> falls back to SMS automatically
    calls.clear()

    async def fake_wa_fail_sms_ok(*, to, from_, body, account_sid, auth_token, content_sid=None):
        calls.append({"to": to, "from_": from_})
        if to.startswith("whatsapp:"):
            return False, "Twilio error 63015: not in sandbox"
        return True, "SM_FALLBACK_456"

    monkeypatch.setattr(notifications, "_send_twilio_message", fake_wa_fail_sms_ok)
    monkeypatch.setenv("NOTIFY_CHANNEL", "auto")
    res_auto = await notifications.send_confirmation(
        event="rescheduled",
        phone="+919876543210",
        language="Telugu",
        patient_name="Kapil",
        hospital="Apollo Hospital",
        old_date="2026-12-23",
        date="2026-12-24",
        time="11:00",
    )
    assert res_auto["sent"] is True
    assert res_auto["channels"] == [{"channel": "sms", "sid": "SM_FALLBACK_456"}]
    assert len(calls) == 2

    # 4. Off mode skips completely
    calls.clear()
    monkeypatch.setenv("NOTIFY_CHANNEL", "off")
    res_off = await notifications.send_confirmation(event="booked", phone="+919876543210")
    assert res_off["skipped"] is True
    assert calls == []


@pytest.mark.asyncio
async def test_orchestrator_triggers_notifications_for_book_reschedule_cancel(monkeypatch):
    init_db()
    tomorrow = (date.today() + timedelta(days=1)).isoformat()
    day_after = (date.today() + timedelta(days=2)).isoformat()

    # Ensure clean department, doctor, patient, & free slots for deterministic booking -> reschedule -> cancel
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("SELECT id, name FROM Doctors WHERE hospital_id = 1 LIMIT 1")
    doc = cur.fetchone()
    if not doc:
        cur.execute(
            "INSERT INTO Departments (name, hospital_id) VALUES (?, ?)",
            ("General Medicine", 1),
        )
        dept_id = cur.lastrowid
        cur.execute(
            "INSERT INTO Doctors (name, department_id, hospital_id) VALUES (?, ?, ?)",
            ("Dr. Deepti", dept_id, 1),
        )
        doc_id = cur.lastrowid
        doc_name = "Dr. Deepti"
    else:
        doc_id = doc["id"]
        doc_name = doc["name"]
    cur.execute("DELETE FROM Appointments WHERE patient_id IN (SELECT id FROM Patients WHERE lower(name) = 'notify test user')")
    cur.execute("DELETE FROM Patients WHERE lower(name) = 'notify test user'")
    for d, t in ((tomorrow, "15:00"), (day_after, "16:00")):
        cur.execute(
            "SELECT id FROM Slots WHERE doctor_id = ? AND slot_date = ? AND slot_time = ?",
            (doc_id, d, t),
        )
        row = cur.fetchone()
        if row:
            cur.execute("UPDATE Slots SET is_booked = 0 WHERE id = ?", (row["id"],))
        else:
            cur.execute(
                "INSERT INTO Slots (doctor_id, slot_date, slot_time, is_booked) VALUES (?, ?, ?, 0)",
                (doc_id, d, t),
            )
    conn.commit()
    conn.close()

    scheduled: list[dict] = []
    monkeypatch.setattr(notifications, "schedule_confirmation", lambda **kw: scheduled.append(kw))

    from services import llm_client
    monkeypatch.setattr(
        llm_client,
        "generate_reply",
        AsyncMock(side_effect=lambda *a, **kw: (kw.get("backend_result") or {}).get("message", "Done")),
    )

    # 1. Book appointment -> fires 'booked' notification AND persists phone in Patients table
    dm_book = ConversationOrchestrator(
        language="English",
        hospital_id=1,
        hospital_name="Apollo Hospital",
        caller_phone="+919876543210",
    )
    dm_book.memory.intent = "book_appointment"
    dm_book.memory.entities.update({
        "patient_name": "Notify Test User",
        "doctor": doc_name,
        "date": tomorrow,
        "time": "15:00",
        "medical_need": True,
    })
    await dm_book._execute_intent()
    assert len(scheduled) == 1
    assert scheduled[0]["event"] == "booked"
    assert scheduled[0]["phone"] == "+919876543210"
    assert scheduled[0]["hospital"] == "Apollo Hospital"
    assert scheduled[0]["date"] == tomorrow
    assert scheduled[0]["time"] == "15:00"
    assert scheduled[0]["appointment_id"] is not None

    conn = get_connection()
    cur = conn.cursor()
    cur.execute("SELECT phone FROM Patients WHERE lower(name) = 'notify test user'")
    assert cur.fetchone()["phone"] == "+919876543210"
    conn.close()

    # 2. Reschedule -> fires 'rescheduled' notification
    dm_resched = ConversationOrchestrator(
        language="Hindi",
        hospital_id=1,
        hospital_name="Apollo Hospital",
        caller_phone="+919876543210",
    )
    dm_resched.memory.intent = "reschedule_appointment"
    dm_resched.memory.entities.update({
        "patient_name": "Notify Test User",
        "current_date": tomorrow,
        "new_date": day_after,
        "new_time": "16:00",
    })
    await dm_resched._execute_intent()
    assert len(scheduled) == 2
    assert scheduled[1]["event"] == "rescheduled"
    assert scheduled[1]["language"] == "Hindi"
    assert scheduled[1]["old_date"] == tomorrow
    assert scheduled[1]["date"] == day_after
    assert scheduled[1]["time"] == "16:00"

    # 3. Cancel -> fires 'canceled' notification
    dm_cancel = ConversationOrchestrator(
        language="Telugu",
        hospital_id=1,
        hospital_name="Apollo Hospital",
        caller_phone="+919876543210",
    )
    dm_cancel.memory.intent = "cancel_appointment"
    dm_cancel.memory.entities.update({
        "patient_name": "Notify Test User",
        "date": day_after,
    })
    await dm_cancel._execute_intent()
    assert len(scheduled) == 3
    assert scheduled[2]["event"] == "canceled"
    assert scheduled[2]["language"] == "Telugu"
    assert scheduled[2]["date"] == day_after


def test_bolna_route_captures_caller_phone_from_system_prompt():
    bolna_routes._bolna_sessions.clear()
    client = TestClient(app)

    sys_prompt = "You are VoxMed AI. CALLER_INFO: from=+918035731234 to=+919876543210"
    # Stage 1: English
    r1 = client.post(
        "/v1/chat/completions",
        json={
            "model": "voxmed-ai",
            "stream": False,
            "call_id": "call-phone-capture-1",
            "messages": [
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": "dtmf_number: 1"},
            ],
        },
    )
    assert r1.status_code == 200

    # Stage 2: Apollo Hospital -> creates ConversationOrchestrator with caller_phone
    r2 = client.post(
        "/v1/chat/completions",
        json={
            "model": "voxmed-ai",
            "stream": False,
            "call_id": "call-phone-capture-1",
            "messages": [
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": "dtmf_number: 1"},
                {"role": "assistant", "content": r1.json()["choices"][0]["message"]["content"]},
                {"role": "user", "content": "dtmf_number: 1"},
            ],
        },
    )
    assert r2.status_code == 200
    sess = bolna_routes._bolna_sessions["id:call-phone-capture-1"]
    assert sess.caller_phone == "+919876543210"
    assert sess.dm is not None
    assert sess.dm.caller_phone == "+919876543210"


def test_admin_notifications_test_endpoint(monkeypatch):
    import config

    captured: dict = {}

    async def fake_send_confirmation(**kwargs):
        captured.update(kwargs)
        return {"sent": True, "skipped": False, "channels": [{"channel": "whatsapp", "sid": "SM_ADMIN_1"}], "errors": []}

    monkeypatch.setattr(notifications, "send_confirmation", fake_send_confirmation)
    client = TestClient(app)

    # Requires Basic Auth
    unauth = client.post("/api/notifications/test", json={"phone": "+919876543210"})
    assert unauth.status_code == 401

    resp = client.post(
        "/api/notifications/test",
        auth=(config.ADMIN_USERNAME, config.ADMIN_PASSWORD),
        json={"phone": "+919876543210", "event": "booked", "language": "Kannada", "channel": "whatsapp"},
    )
    assert resp.status_code == 200
    assert resp.json()["sent"] is True
    assert captured["phone"] == "+919876543210"
    assert captured["language"] == "Kannada"
    assert captured["channel_override"] == "whatsapp"


@pytest.mark.asyncio
async def test_send_confirmation_via_green_api_without_twilio(monkeypatch):
    # Even with Twilio credentials cleared, Green-API sends full custom multilingual WhatsApp confirmations
    monkeypatch.setenv("TWILIO_ACCOUNT_SID", "")
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "")
    monkeypatch.setenv("GREEN_API_ID_INSTANCE", "7105123456")
    monkeypatch.setenv("GREEN_API_TOKEN", "fake_green_token")
    monkeypatch.setenv("GREEN_API_URL", "https://7105.api.greenapi.com")
    monkeypatch.setenv("NOTIFY_CHANNEL", "whatsapp")

    sent_payloads: list[dict] = []

    async def fake_green_send(*, recipient_e164, body, id_instance, api_token, api_url):
        sent_payloads.append({
            "recipient_e164": recipient_e164,
            "body": body,
            "id_instance": id_instance,
            "api_url": api_url,
        })
        return True, "GREEN_MSG_999"

    monkeypatch.setattr(notifications, "_send_green_api_message", fake_green_send)

    res = await notifications.send_confirmation(
        event="booked",
        phone="+917458948639",
        language="Hindi",
        patient_name="Kapil",
        hospital="Fortis Hospital",
        doctor="Dr. Sharma",
        department="Orthopedics",
        date="2026-12-23",
        time="10:00",
        appointment_id=55,
    )
    assert res["sent"] is True
    assert res["channels"] == [{"channel": "whatsapp_greenapi", "sid": "GREEN_MSG_999"}]
    assert len(sent_payloads) == 1
    assert sent_payloads[0]["recipient_e164"] == "+917458948639"
    assert "Fortis Hospital" in sent_payloads[0]["body"]
    assert "Dr. Sharma" in sent_payloads[0]["body"]
    assert "#VM-55" in sent_payloads[0]["body"]


