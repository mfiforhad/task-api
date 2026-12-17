from typing import cast

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.email import render_email


def test_email_templates_render_text_and_html() -> None:
    text, html = render_email(
        "action",
        {
            "display_name": "Ada",
            "action": "Verify",
            "link": "https://example.test/x?token=abc",
        },
    )
    assert "Hi Ada" in text
    assert "https://example.test/x?token=abc" in text
    assert '<a href="https://example.test/x?token=abc">' in html


def test_registration_email_is_delivered_by_the_worker(
    client: TestClient, run_worker, monkeypatch
) -> None:
    app = cast(FastAPI, client.app)
    app.state.settings = app.state.settings.model_copy(
        update={"email_via_worker": True}
    )
    sent: list[dict] = []

    def fake_send(settings, to, subject, body, html_body=None):
        sent.append({"to": to, "subject": subject, "body": body, "html": html_body})

    monkeypatch.setattr("app.services.email_jobs.send_email", fake_send)

    response = client.post(
        "/api/v1/auth/register",
        json={
            "email": "worker-email@example.com",
            "display_name": "Worker",
            "password": "correct-horse-battery-1",
        },
    )
    assert response.status_code == 201, response.text
    assert sent == []
    assert run_worker() >= 1
    assert sent and sent[0]["to"] == "worker-email@example.com"
    assert "token=" in sent[0]["body"]
