"""Playwright harness for Chapter 12.

The Task API is a JSON service with no product UI, so this proves the two
things the chapter actually claims: a real Chromium renders a page, and
Playwright's API request context can drive the running service. It is a
verification harness, not a product-UI journey.
"""

import os

import pytest
from playwright.sync_api import Page, expect

pytestmark = pytest.mark.e2e


def test_static_page_renders(page: Page) -> None:
    page.goto("data:text/html,<h1>Sign in</h1>")
    expect(page.get_by_role("heading", name="Sign in")).to_be_visible()


@pytest.mark.skipif(
    not os.getenv("TASK_API_BASE_URL"),
    reason="set TASK_API_BASE_URL to a running server",
)
def test_api_health_with_request_context(playwright) -> None:
    context = playwright.request.new_context(
        base_url=os.environ["TASK_API_BASE_URL"],
        extra_http_headers={"Accept": "application/json"},
    )
    try:
        response = context.get("/api/v1/health")
        assert response.ok
        assert response.json()["status"] in {"ok", "degraded"}
    finally:
        context.dispose()
