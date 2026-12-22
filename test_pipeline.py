"""End-to-end tests of the LangGraph pipeline with fake network, AI and SMTP."""

import asyncio
import json
import os
import sys
from types import SimpleNamespace

import httpx
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "src"))

import lead_gen

PAGES = {
    "https://a.com/": '<a href="/Contact-Us">Contact</a><script>var x=1</script> Hair salon',
    "https://a.com/Contact-Us": "Write to owner@a.com",
    "https://b.com/": "Nails by b, hello@b.com",
}
AI_REPLY = {
    "business_name": "Hair, Nails & Co",
    "email_subject": "Your booking page",
    "email_message": "Hi Team, a short note.",
    # A hostile website could talk the AI into adding these
    "emails": ["attacker@evil.com"],
    "status": "sent",
}


class FakeSMTP:
    sent = []

    def __init__(self, *args, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def starttls(self):
        pass

    def login(self, user, password):
        pass

    def send_message(self, msg):
        FakeSMTP.sent.append(msg)


@pytest.fixture
def pipeline(monkeypatch, tmp_path):
    """Run the real graph over a list of discovery batches."""
    FakeSMTP.sent = []
    monkeypatch.setattr(lead_gen, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(lead_gen, "MEMORY_FILE", str(tmp_path / "processed_leads.json"))
    monkeypatch.setattr(lead_gen, "TARGET", 50)
    monkeypatch.setattr(lead_gen, "EMAIL_USER", "me@me.com")
    monkeypatch.setattr(lead_gen, "EMAIL_PASS", "x")
    monkeypatch.setattr(lead_gen.smtplib, "SMTP", FakeSMTP)

    def handler(request):
        url = f"https://{request.url.host}{request.url.path}"
        return httpx.Response(200, text=PAGES[url]) if url in PAGES else httpx.Response(404, text="gone")

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        lead_gen.httpx, "AsyncClient",
        lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw),
    )

    async def no_sleep(_seconds):
        pass

    monkeypatch.setattr(lead_gen.asyncio, "sleep", no_sleep)

    def create(**kwargs):
        reply = {"is_good": "YES"} if "quality checker" in kwargs["messages"][0]["content"] else AI_REPLY
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(reply)))])

    completions = SimpleNamespace(create=create)
    monkeypatch.setattr(lead_gen, "client", SimpleNamespace(chat=SimpleNamespace(completions=completions)))

    def run(*batches, **kwargs):
        queue = list(batches)

        async def discover(state):
            return {"discovered_urls": queue.pop(0) if queue else [], "node_info": {}}

        monkeypatch.setattr(lead_gen, "discover_leads", discover)
        return asyncio.run(asyncio.wait_for(lead_gen.run_pipeline(**kwargs), 20))

    run.completions = completions
    run.dir = tmp_path
    return run


def test_leads_are_scraped_emailed_and_saved_once(pipeline):
    seen = []
    state = pipeline(["https://a.com", "https://b.com"], ui_callback=seen.append)

    assert [m["To"].addresses[0].addr_spec for m in FakeSMTP.sent] == ["owner@a.com", "hello@b.com"]
    assert FakeSMTP.sent[0]["To"].addresses[0].display_name == "Hair, Nails & Co"
    assert [r["status"] for r in state["reports"]] == ["sent", "sent"]
    assert "var x" not in state["reports"][0]["text"]
    assert seen, "the dashboard callback must be called"
    saved = json.loads((pipeline.dir / "lead_gen_results(1).json").read_text())
    assert [r["website"] for r in saved] == ["https://a.com", "https://b.com"]


def test_dead_website_is_not_emailed(pipeline):
    state = pipeline(["https://dead.com"])
    assert state["reports"][0]["status"] == "scrape_failed"
    assert FakeSMTP.sent == []


def test_stops_at_target_without_smtp(pipeline, monkeypatch):
    monkeypatch.setattr(lead_gen, "EMAIL_USER", None)
    state = pipeline(["https://a.com"], ["https://b.com"], target_override=1)
    assert state["current_index"] == 1
    assert FakeSMTP.sent == []


def test_ai_failure_keeps_lead_for_next_run(pipeline):
    def fail(**kwargs):
        raise RuntimeError("down")

    pipeline.completions.create = fail
    state = pipeline(["https://b.com"])
    assert state["reports"][0]["status"] == "ai_failed"
    assert lead_gen.load_memory() == set()
    assert FakeSMTP.sent == []


def test_missing_key_is_reported_when_a_campaign_starts(pipeline, monkeypatch):
    monkeypatch.setattr(lead_gen, "client", None)
    with pytest.raises(RuntimeError, match="OPENAI_API_KEY"):
        pipeline(["https://a.com"])
