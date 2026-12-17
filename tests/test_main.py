from fastapi.testclient import TestClient
from twilio.request_validator import RequestValidator

from app.main import create_app
from tests.conftest import FakeAnthropic, FakeSTT


def client_for(settings, make_deps):
    app = create_app(lambda s: make_deps(FakeAnthropic([]), FakeSTT()), settings=settings)
    return TestClient(app)


def test_incoming_call_returns_media_stream_twiml(settings, make_deps):
    with client_for(settings, make_deps) as c:
        r = c.post("/twilio/voice", data={"From": "+919812345678", "CallSid": "CA1"})
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/xml")
    assert '<Stream url="wss://example.ngrok.app/media-stream">' in r.text
    assert '<Parameter name="caller" value="+919812345678" />' in r.text


def test_twilio_signature_is_checked(settings, make_deps):
    s = settings.model_copy(update={"twilio_auth_token": "secret-token", "public_base_url": "https://clinic.example"})
    form = {"From": "+919812345678", "CallSid": "CA1"}
    good = RequestValidator("secret-token").compute_signature("https://clinic.example/twilio/voice", form)
    with client_for(s, make_deps) as c:
        assert c.post("/twilio/voice", data=form, headers={"X-Twilio-Signature": "nope"}).status_code == 403
        assert c.post("/twilio/voice", data=form, headers={"X-Twilio-Signature": good}).status_code == 200


def test_metrics_endpoint(settings, make_deps):
    with client_for(settings, make_deps) as c:
        body = c.get("/metrics").json()
    assert body["calls"] == 0 and body["task_completion_rate"] is None
