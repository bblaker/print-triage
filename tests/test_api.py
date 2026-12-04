"""End-to-end API tests with a scripted stand-in for the Claude client."""

import io
import json
from types import SimpleNamespace

import pytest
from anthropic.types.beta import BetaTextBlock, BetaToolUseBlock
from fastapi.testclient import TestClient
from PIL import Image

from app import assistant

PRUSA_FLAT = b"filament_type = PETG\ntemperature = 245\nbed_temperature = 80\nperimeters = 2\n"


class FakeStream:
    def __init__(self, message):
        self.message = message

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def __aiter__(self):
        async def gen():
            for block in self.message.content:
                if block.type == "text":
                    yield SimpleNamespace(type="content_block_delta",
                                          delta=SimpleNamespace(type="text_delta", text=block.text))
        return gen()

    async def get_final_message(self):
        return self.message


class FakeClient:
    """Replays scripted responses and records every request."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(stream=self._stream))

    def _stream(self, **kwargs):
        self.requests.append(json.loads(json.dumps(kwargs["messages"])))
        return FakeStream(self.responses.pop(0))


def msg(stop_reason, *blocks):
    return SimpleNamespace(stop_reason=stop_reason, content=list(blocks))


@pytest.fixture()
def client(app_env):
    from app.main import app
    with TestClient(app) as c:
        yield c


def _sse(resp):
    return [json.loads(line[6:]) for line in resp.text.splitlines() if line.startswith("data: ")]


def _jpeg():
    buf = io.BytesIO()
    Image.new("RGB", (64, 48), "red").save(buf, "PNG")
    return buf.getvalue()


def test_full_troubleshooting_flow(client, monkeypatch):
    case = client.post("/api/cases", json={"title": "PETG warping"}).json()
    cid = case["id"]

    [prof] = client.post(f"/api/cases/{cid}/profiles", files={"file": ("petg.ini", PRUSA_FLAT)}).json()
    assert prof["material"] == "PETG"
    assert client.get(f"/api/cases/{cid}").json()["material"] == "PETG"

    image_id = client.post(f"/api/cases/{cid}/images", files={"file": ("p.png", _jpeg())}).json()["id"]

    fake = FakeClient([
        msg("tool_use",
            BetaTextBlock(type="text", text="Let me check your temps."),
            BetaToolUseBlock(type="tool_use", id="t1", name="get_profile_settings",
                             input={"profile_id": prof["id"], "keys": ["bed_temperature"], "search": None}),
            BetaToolUseBlock(type="tool_use", id="t2", name="propose_setting_change",
                             input={"profile_id": prof["id"], "key": "bed_temperature", "new_value": "85",
                                    "reason": "More bed heat to reduce corner lift."}),
            BetaToolUseBlock(type="tool_use", id="t3", name="propose_setting_change",
                             input={"profile_id": prof["id"], "key": "temperature", "new_value": "300",
                                    "reason": "too hot"}),
            BetaToolUseBlock(type="tool_use", id="t4", name="log_troubleshooting_step",
                             input={"category": "bed_surface", "action": "Clean PEI with dish soap",
                                    "outcome": "suggested", "notes": None})),
        msg("end_turn", BetaTextBlock(type="text", text="Try those and report back.")),
    ])
    monkeypatch.setattr(assistant, "get_client", lambda: fake)

    events = _sse(client.post(f"/api/cases/{cid}/chat", json={"text": "Corners lift", "image_ids": [image_id]}))
    assert events[-1] == {"type": "done"}
    tools = {e["result"].get("key") or e["name"]: e for e in events if e["type"] == "tool"}
    assert tools["get_profile_settings"]["result"]["settings"] == {"bed_temperature": "80"}
    assert tools["bed_temperature"]["is_error"] is False
    rejected = [e for e in events if e["type"] == "tool" and e["is_error"]]
    assert len(rejected) == 1 and "safety check" in rejected[0]["result"]["error"]

    # First request: user turn with the image expanded to base64, then the context system message.
    first = fake.requests[0]
    assert first[0]["role"] == "user" and first[0]["content"][0]["type"] == "image"
    assert first[1]["role"] == "system" and f"profile_id={prof['id']}" in first[1]["content"]
    # Second request replays history append-only and ends with the tool results.
    second = fake.requests[1]
    assert second[:2] == first
    assert [r["tool_use_id"] for r in second[-1]["content"]] == ["t1", "t2", "t3", "t4"]

    details = client.get(f"/api/cases/{cid}").json()
    [change] = details["changes"]
    assert (change["key"], change["old_value"], change["new_value"], change["status"]) == ("bed_temperature", "80", "85", "pending")
    [step] = details["steps"]
    assert step["action"] == "Clean PEI with dish soap"

    # Export before acceptance leaves the profile unchanged; after acceptance it carries the change.
    assert "bed_temperature = 80" in client.get(f"/api/profiles/{prof['id']}/export").text
    client.post(f"/api/changes/{change['id']}", json={"status": "accepted"})
    exported = client.get(f"/api/profiles/{prof['id']}/export")
    assert "bed_temperature = 85" in exported.text
    assert 'filename="petg-triage.ini"' in exported.headers["content-disposition"]

    # User updates the log in the UI; the next turn tells the model via a fresh context message.
    client.patch(f"/api/steps/{step['id']}", json={"outcome": "helped"})
    fake.responses.append(msg("end_turn", BetaTextBlock(type="text", text="Great.")))
    _sse(client.post(f"/api/cases/{cid}/chat", json={"text": "That fixed it"}))
    last = fake.requests[-1]
    assert last[-1]["role"] == "system" and "helped" in last[-1]["content"] and "[accepted]" in last[-1]["content"]

    items = client.get(f"/api/cases/{cid}/messages").json()
    kinds = [(i["role"], i["kind"]) for i in items]
    assert kinds[:2] == [("user", "image"), ("user", "text")]
    assert ("assistant", "tool") in kinds and items[-1]["text"] == "Great."

    report = client.get(f"/api/cases/{cid}/report").text
    assert "Clean PEI with dish soap" in report and "bed_temperature" in report


def test_api_error_is_reported(client, monkeypatch):
    import anthropic
    import httpx2

    class Boom:
        beta = SimpleNamespace(messages=SimpleNamespace(stream=None))

    def raise_conn(**kwargs):
        raise anthropic.APIConnectionError(request=httpx2.Request("POST", "https://api.anthropic.com"))

    Boom.beta.messages.stream = raise_conn
    monkeypatch.setattr(assistant, "get_client", lambda: Boom())
    cid = client.post("/api/cases", json={"title": "x"}).json()["id"]
    events = _sse(client.post(f"/api/cases/{cid}/chat", json={"text": "hi"}))
    assert events[-1]["type"] == "error" and "Anthropic API" in events[-1]["message"]


def test_slicer_dir_import_is_confined(client, app_env, tmp_path):
    (app_env["slicer_dir"] / "filament").mkdir()
    (app_env["slicer_dir"] / "filament" / "petg.ini").write_bytes(PRUSA_FLAT)
    outside = tmp_path / "secret.ini"
    outside.write_bytes(PRUSA_FLAT)
    cid = client.post("/api/cases", json={"title": "x"}).json()["id"]

    listed = client.get("/api/slicer-profiles").json()
    assert [f["relative"] for f in listed] == ["filament/petg.ini"]
    assert client.post(f"/api/cases/{cid}/profiles/from-slicer", json={"path": listed[0]["path"]}).status_code == 201
    bad = client.post(f"/api/cases/{cid}/profiles/from-slicer",
                      json={"path": str(app_env["slicer_dir"] / ".." / "secret.ini")})
    assert bad.status_code == 400


def test_image_must_belong_to_case(client):
    a = client.post("/api/cases", json={"title": "a"}).json()["id"]
    b = client.post("/api/cases", json={"title": "b"}).json()["id"]
    img = client.post(f"/api/cases/{a}/images", files={"file": ("p.png", _jpeg())}).json()["id"]
    assert client.post(f"/api/cases/{b}/chat", json={"text": "hi", "image_ids": [img]}).status_code == 400
    assert client.post(f"/api/cases/{a}/images", files={"file": ("x.png", b"nope")}).status_code == 400


def test_missing_credentials_reported(client, monkeypatch):
    def no_auth(**kwargs):
        raise TypeError('"Could not resolve authentication method. Expected one of api_key..."')

    monkeypatch.setattr(assistant, "get_client",
                        lambda: SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(stream=no_auth))))
    cid = client.post("/api/cases", json={"title": "x"}).json()["id"]
    events = _sse(client.post(f"/api/cases/{cid}/chat", json={"text": "hi"}))
    assert events[-1]["type"] == "error" and "ANTHROPIC_API_KEY" in events[-1]["message"]


def test_unexpected_error_still_ends_stream(client, monkeypatch):
    def boom(**kwargs):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(assistant, "get_client",
                        lambda: SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(stream=boom))))
    cid = client.post("/api/cases", json={"title": "x"}).json()["id"]
    events = _sse(client.post(f"/api/cases/{cid}/chat", json={"text": "hi"}))
    assert events == [{"type": "error", "message": "Internal error; see server logs."}]


def _valid_system_placement(messages):
    for i, m in enumerate(messages):
        if m["role"] == "system":
            assert i > 0, "system message cannot be first"
            assert i == len(messages) - 1 or messages[i + 1]["role"] == "assistant", messages


def test_failed_turn_does_not_poison_history(client, monkeypatch):
    import anthropic
    import httpx2

    def fail(**kwargs):
        req = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
        raise anthropic.BadRequestError("bad", response=httpx2.Response(400, request=req), body=None)

    cid = client.post("/api/cases", json={"title": "x"}).json()["id"]
    monkeypatch.setattr(assistant, "get_client",
                        lambda: SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(stream=fail))))
    assert _sse(client.post(f"/api/cases/{cid}/chat", json={"text": "first"}))[-1]["type"] == "error"

    # Context changes between the failed turn and the retry.
    client.patch(f"/api/cases/{cid}", json={"material": "PETG"})
    fake = FakeClient([msg("end_turn", BetaTextBlock(type="text", text="ok"))])
    monkeypatch.setattr(assistant, "get_client", lambda: fake)
    events = _sse(client.post(f"/api/cases/{cid}/chat", json={"text": "second"}))
    assert events[-1] == {"type": "done"}

    sent = fake.requests[0]
    _valid_system_placement(sent)
    assert [m["role"] for m in sent] == ["user", "user", "system"]
    assert "PETG" in sent[-1]["content"]  # newest snapshot wins

    # Next turn replays the same prefix byte-for-byte (append-only for caching).
    fake.responses.append(msg("end_turn", BetaTextBlock(type="text", text="ok2")))
    _sse(client.post(f"/api/cases/{cid}/chat", json={"text": "third"}))
    second = fake.requests[1]
    _valid_system_placement(second)
    assert second[:3] == sent


def test_profile_secrets_hidden_from_assistant_and_viewer(client):
    cid = client.post("/api/cases", json={"title": "x"}).json()["id"]
    ini = PRUSA_FLAT + b"printhost_apikey = SECRETKEY\nprint_host = 192.168.1.50\n"
    [prof] = client.post(f"/api/cases/{cid}/profiles", files={"file": ("p.ini", ini)}).json()
    result, is_error = assistant.run_tool(cid, "get_profile_settings",
                                          {"profile_id": prof["id"], "keys": None, "search": "host"})
    assert not is_error and "SECRETKEY" not in result and "192.168.1.50" not in result
    assert "SECRETKEY" not in client.get(f"/api/profiles/{prof['id']}").text
    assert "SECRETKEY" in client.get(f"/api/profiles/{prof['id']}/export").text  # user's own file keeps it


def test_orca_bundle_upload_creates_profiles_and_sets_material(client):
    from tests.test_profiles import _orca_bundle
    cid = client.post("/api/cases", json={"title": "x"}).json()["id"]
    resp = client.post(f"/api/cases/{cid}/profiles", files={"file": ("mk4.orca_printer", _orca_bundle())})
    assert resp.status_code == 201
    assert [p["kind"] for p in resp.json()] == ["printer", "filament", "filament", "print"]
    assert client.get(f"/api/cases/{cid}").json()["material"] == "PETG"
    printer_id = resp.json()[0]["id"]
    assert "SECRET" not in client.get(f"/api/profiles/{printer_id}").text
