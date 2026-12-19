from __future__ import annotations

import json
import os
import re

import pytest


@pytest.mark.e2e
def test_keycloak_authorization_code_pkce_login_and_state_replay() -> None:
    """Exercise the real browser redirect/callback against a local Keycloak realm.

    Start the API with the OIDC settings documented in README.md, then opt in with
    RUN_KEYCLOAK_E2E=1. This test is intentionally skipped in ordinary CI runs.
    """
    if os.getenv("RUN_KEYCLOAK_E2E") != "1":
        pytest.skip("set RUN_KEYCLOAK_E2E=1 to run the live Keycloak integration test")

    from playwright.sync_api import sync_playwright

    base_url = os.getenv("TASK_API_BASE_URL", "http://localhost:8000").rstrip("/")
    username = os.getenv("KEYCLOAK_TEST_USERNAME", "oidc-test")
    password = os.getenv("KEYCLOAK_TEST_PASSWORD", "local-only-oidc-password")

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context()
        page = context.new_page()
        try:
            page.goto(
                f"{base_url}/api/v1/auth/oauth/login",
                wait_until="domcontentloaded",
            )
            assert "/realms/task-api/protocol/openid-connect/auth" in page.url, (
                "Task API did not redirect to the configured Keycloak realm; "
                f"current URL: {page.url}"
            )

            page.locator("#username").fill(username)
            page.locator("#password").fill(password)
            page.locator("#kc-login").click()
            callback_url = f"{base_url}/api/v1/auth/oauth/callback"
            page.wait_for_url(
                re.compile(re.escape(callback_url) + r"\?.*"),
                timeout=30_000,
            )
            page.wait_for_load_state("domcontentloaded")

            assert page.url.startswith(callback_url)
            payload = json.loads(page.locator("body").inner_text())
            access_token = payload.get("access_token")
            assert isinstance(access_token, str) and access_token

            me = page.request.get(
                f"{base_url}/api/v1/auth/me",
                headers={"Authorization": f"Bearer {access_token}"},
            )
            assert me.status == 200, me.text()
            assert me.json()["email"] == "oidc-test@example.test"

            refresh_cookie = next(
                (
                    cookie
                    for cookie in context.cookies()
                    if cookie["name"] == "refresh_token"
                ),
                None,
            )
            assert refresh_cookie is not None, (
                "successful OIDC login did not set refresh cookie"
            )
            assert refresh_cookie["httpOnly"] is True

            # The callback state is one-use; reloading the same callback must not
            # exchange the authorization code or mint another session.
            replay = page.reload(wait_until="domcontentloaded")
            assert replay is not None and replay.status == 401
        finally:
            context.close()
            browser.close()
