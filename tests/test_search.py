from fastapi.testclient import TestClient


def _admin_id(client: TestClient) -> str:
    return client.get("/api/v1/auth/me").json()["id"]


def _task(
    client: TestClient, owner_id: str, title: str, description: str | None = None
):
    response = client.post(
        "/api/v1/tasks",
        json={"owner_id": owner_id, "title": title, "description": description},
    )
    assert response.status_code == 201, response.text
    return response.json()


def test_full_text_search_matches_title_and_description(client: TestClient) -> None:
    owner = _admin_id(client)
    _task(client, owner, "Deploy the API", "Roll out the new release safely")
    _task(client, owner, "Write docs", "Document the deploy checklist")

    response = client.get("/api/v1/search/tasks", params={"q": "deploy"})
    assert response.status_code == 200, response.text
    hits = response.json()
    assert len(hits) == 2
    assert hits[0]["title"] == "Deploy the API"
    assert hits[0]["rank"] > hits[1]["rank"]


def test_search_uses_trigram_fallback_for_typos(client: TestClient) -> None:
    owner = _admin_id(client)
    _task(client, owner, "Deploy the API")

    response = client.get("/api/v1/search/tasks", params={"q": "deplyo"})
    assert response.status_code == 200, response.text
    hits = response.json()
    assert hits and hits[0]["title"] == "Deploy the API"


def test_search_scopes_members_to_their_own_tasks(
    client: TestClient, member_token: dict
) -> None:
    admin_id = _admin_id(client)
    member_id = str(member_token["id"])
    _task(client, admin_id, "Admin deploy notes")
    _task(client, member_id, "Member deploy notes")

    response = client.get(
        "/api/v1/search/tasks",
        params={"q": "deploy"},
        headers=member_token["headers"],
    )
    assert response.status_code == 200, response.text
    titles = [hit["title"] for hit in response.json()]
    assert titles == ["Member deploy notes"]
