"""
tests/test_twilio_stream.py
---------------------------
End-to-end verification tests for 1-hop Twilio Bidirectional Media Streams
(api/twilio_stream.py + api/twilio_routes.py).
"""
import base64
import math
import struct
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from api.server import app
from api import twilio_stream


@pytest.fixture
def client():
    return TestClient(app, raise_server_exceptions=True)


def test_ulaw_codec_roundtrip_and_rms():
    # Generate 20ms (160 samples) of 440Hz sine wave at 8kHz
    samples = [int(10000 * math.sin(2 * math.pi * 440 * i / 8000)) for i in range(160)]
    pcm_in = struct.pack("<160h", *samples)
    ulaw = twilio_stream.pcm16_to_ulaw(pcm_in)
    assert len(ulaw) == 160

    pcm_out = twilio_stream.ulaw_to_pcm16(ulaw)
    assert len(pcm_out) == 320
    rms_in = twilio_stream.pcm16_rms(pcm_in)
    rms_out = twilio_stream.pcm16_rms(pcm_out)
    assert abs(rms_in - rms_out) / rms_in < 0.05


def test_incoming_uses_media_stream_for_twilio_and_gather_for_web(client):
    # Explicit ?mode=stream -> 1-hop <Connect><Stream>
    r_pstn = client.post("/twilio/incoming?mode=stream", data={"CallSid": "CA999999999"})
    assert r_pstn.status_code == 200
    assert "<Connect" in r_pstn.text
    assert "<Stream" in r_pstn.text
    assert "/twilio/stream" in r_pstn.text
    assert "/twilio/stream_ended" in r_pstn.text

    # Default / Web Simulator (CA_WEB_*) -> classic <Gather> preserved untouched
    r_web = client.post("/twilio/incoming", data={"CallSid": "CA_WEB_TEST1"})
    assert r_web.status_code == 200
    assert "<Gather" in r_web.text
    assert "Welcome to VoxMed AI" in r_web.text

    # Explicit ?mode=gather -> classic <Gather>
    r_gather = client.post("/twilio/incoming?mode=gather", data={"CallSid": "CA888888888"})
    assert r_gather.status_code == 200
    assert "<Gather" in r_gather.text


def test_websocket_full_multiturn_and_emergency_transfer(client):
    fake_ulaw = bytes([0xFF] * 3200)  # 400ms dummy mu-law audio
    spoken_texts: list[str] = []

    async def fake_synth(text: str, lang_code: str = "en", cache: bool = False) -> bytes:
        spoken_texts.append(f"[{lang_code}] {text}")
        return fake_ulaw

    async def fake_stt(pcm_bytes: bytes, lang_code=None, prompt_hint=None) -> str:
        return "I have chest pain tomorrow at 10 AM"

    async def fake_process(self, text: str) -> str:
        return "Booking Dr. Joshi in Cardiology tomorrow at 10 AM. What is the patient's name?"

    with (
        patch.object(twilio_stream, "synthesize_to_ulaw", side_effect=fake_synth),
        patch.object(twilio_stream, "transcribe_pcm_groq", side_effect=fake_stt),
        patch.object(twilio_stream.ConversationOrchestrator, "process", new=fake_process),
    ):
        with client.websocket_connect("/twilio/stream", subprotocols=["audio.twilio.com"]) as ws:
            ws.send_json({"event": "connected", "protocol": "Call", "version": "1.0.0"})
            ws.send_json({
                "event": "start",
                "streamSid": "MZ_TEST_1",
                "start": {
                    "callSid": "CA_STREAM_TEST_1",
                    "streamSid": "MZ_TEST_1",
                    "customParameters": {"call_sid": "CA_STREAM_TEST_1"},
                },
            })

            # 1. Expect greeting media chunks + mark
            marks = []
            media_chunks = 0
            while not marks:
                msg = ws.receive_json()
                if msg["event"] == "media":
                    media_chunks += 1
                elif msg["event"] == "mark":
                    marks.append(msg["mark"]["name"])
            assert media_chunks >= 2
            ws.send_json({"event": "mark", "streamSid": "MZ_TEST_1", "mark": {"name": marks[-1]}})

            # 2. Press 1 (English) via DTMF -> expect Hospital Menu
            ws.send_json({"event": "dtmf", "streamSid": "MZ_TEST_1", "dtmf": {"digit": "1"}})
            marks.clear()
            while not marks:
                msg = ws.receive_json()
                if msg["event"] == "mark":
                    marks.append(msg["mark"]["name"])
            ws.send_json({"event": "mark", "streamSid": "MZ_TEST_1", "mark": {"name": marks[-1]}})
            assert any("Apollo Hospital" in t for t in spoken_texts)

            # 3. Press 2 (Manipal Hospital) via DTMF -> expect Hospital Greeting
            ws.send_json({"event": "dtmf", "streamSid": "MZ_TEST_1", "dtmf": {"digit": "2"}})
            marks.clear()
            while not marks:
                msg = ws.receive_json()
                if msg["event"] == "mark":
                    marks.append(msg["mark"]["name"])
            ws.send_json({"event": "mark", "streamSid": "MZ_TEST_1", "mark": {"name": marks[-1]}})
            assert any("Manipal Hospital" in t for t in spoken_texts)

            # 4. Stream 20 voiced frames (400ms tone) + 46 silent frames (920ms silence) -> triggers VAD + STT + Orchestrator
            tone_pcm = struct.pack("<160h", *[int(8000 * math.sin(2 * math.pi * 500 * i / 8000)) for i in range(160)])
            tone_b64 = base64.b64encode(twilio_stream.pcm16_to_ulaw(tone_pcm)).decode("ascii")
            silent_b64 = base64.b64encode(twilio_stream.pcm16_to_ulaw(b"\x00" * 320)).decode("ascii")

            for _ in range(20):
                ws.send_json({"event": "media", "streamSid": "MZ_TEST_1", "media": {"track": "inbound", "payload": tone_b64}})
            for _ in range(48):
                ws.send_json({"event": "media", "streamSid": "MZ_TEST_1", "media": {"track": "inbound", "payload": silent_b64}})

            marks.clear()
            while not marks:
                msg = ws.receive_json()
                if msg["event"] == "mark":
                    marks.append(msg["mark"]["name"])
            ws.send_json({"event": "mark", "streamSid": "MZ_TEST_1", "mark": {"name": marks[-1]}})
            assert any("Dr. Joshi" in t for t in spoken_texts)

            # 5. Press 0 (Emergency escape) -> plays transfer notice, waits for mark, closes cleanly
            ws.send_json({"event": "dtmf", "streamSid": "MZ_TEST_1", "dtmf": {"digit": "0"}})
            marks.clear()
            while not marks:
                msg = ws.receive_json()
                if msg["event"] == "mark":
                    marks.append(msg["mark"]["name"])
            ws.send_json({"event": "mark", "streamSid": "MZ_TEST_1", "mark": {"name": marks[-1]}})

        # 6. Verify post-stream webhook issues <Dial> to human receptionist
        r_end = client.post("/twilio/stream_ended", data={"CallSid": "CA_STREAM_TEST_1"})
        assert r_end.status_code == 200
        assert "<Dial" in r_end.text

        # 7. Normal call ending (not emergency) -> returns <Hangup/>
        r_normal = client.post("/twilio/stream_ended", data={"CallSid": "CA_NORMAL_DONE"})
        assert r_normal.status_code == 200
        assert "<Hangup" in r_normal.text
