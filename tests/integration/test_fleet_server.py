"""Integration: the fleet daemon's HTTP surface (ADR-0009) -- a real FastAPI app
over a real `FleetDaemon`/`ProjectStore`, exercised with Starlette's `TestClient`
(in-process, no real socket). Token auth (`x-cuttlefish-token`) is real, reusing
`satay.control.SecurityPolicy` directly rather than a stub.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import satay.control
from starlette.testclient import TestClient

from cuttlefish.fleet.daemon import FleetDaemon
from cuttlefish.fleet.fs import FolderBrowser
from cuttlefish.fleet.server import TOKEN_HEADER, create_app
from cuttlefish.projects.store import ProjectStore


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    for name in ("demo", "a", "b", "d"):
        (tmp_path / name).mkdir()  # a registered root must exist
    daemon = FleetDaemon(ProjectStore.open(tmp_path / "projects.db"))
    security = satay.control.SecurityPolicy(token="test-token")
    app = create_app(daemon, security=security)
    return TestClient(app, base_url="http://127.0.0.1", headers={TOKEN_HEADER: "test-token"})


def test_missing_token_is_rejected(tmp_path: Path) -> None:
    daemon = FleetDaemon(ProjectStore.open(tmp_path / "projects.db"))
    security = satay.control.SecurityPolicy(token="real-token")
    app = create_app(daemon, security=security)
    response = TestClient(app, base_url="http://127.0.0.1").get("/api/projects")
    assert response.status_code == 401


def test_wrong_token_is_rejected(tmp_path: Path) -> None:
    daemon = FleetDaemon(ProjectStore.open(tmp_path / "projects.db"))
    security = satay.control.SecurityPolicy(token="real-token")
    app = create_app(daemon, security=security)
    response = TestClient(app, base_url="http://127.0.0.1", headers={TOKEN_HEADER: "wrong"}).get(
        "/api/projects"
    )
    assert response.status_code == 401


def test_registering_a_root_that_is_missing_or_a_file_is_400_and_says_which(
    client: TestClient, tmp_path: Path
) -> None:
    missing = client.post("/api/projects", json={"name": "x", "root": str(tmp_path / "nope")})
    assert missing.status_code == 400
    assert "does not exist" in missing.json()["detail"]
    (tmp_path / "afile").write_text("x")
    a_file = client.post("/api/projects", json={"name": "x", "root": str(tmp_path / "afile")})
    assert a_file.status_code == 400
    assert "is not a directory" in a_file.json()["detail"]
    assert client.get("/api/projects").json()["projects"] == []


def test_register_then_list_round_trips(client: TestClient, tmp_path: Path) -> None:
    response = client.post(
        "/api/projects",
        json={
            "name": "demo",
            "root": str(tmp_path / "demo"),
            "roles": [{"name": "builder", "persona": "ships fast"}],
        },
    )
    assert response.status_code == 201
    body = response.json()
    assert body["name"] == "demo"
    assert body["roles"] == [
        {
            "name": "builder",
            "persona": "ships fast",
            "backend": None,
            "access": None,
            "limits": {},
            "secrets": None,
            "default_prompt": False,
        }
    ]
    assert body["running"] is False
    assert body["require_approval"] is False

    listing = client.get("/api/projects").json()
    assert [p["id"] for p in listing["projects"]] == [body["id"]]


def test_register_with_allow_round_trips(client: TestClient, tmp_path: Path) -> None:
    response = client.post(
        "/api/projects",
        json={
            "name": "demo",
            "root": str(tmp_path / "demo"),
            "allow": [["uv", "run", "pytest"]],
        },
    )
    assert response.status_code == 201
    body = response.json()
    assert body["allow"] == [["uv", "run", "pytest"]]

    fetched = client.get(f"/api/projects/{body['id']}").json()
    assert fetched["allow"] == [["uv", "run", "pytest"]]


def test_update_allow_replaces_the_whole_set(client: TestClient, tmp_path: Path) -> None:
    created = client.post(
        "/api/projects",
        json={"name": "demo", "root": str(tmp_path / "demo"), "allow": [["go", "test"]]},
    )
    project_id = created.json()["id"]

    response = client.patch(
        f"/api/projects/{project_id}/allow", json={"allow": [["uv", "run", "pytest"]]}
    )
    assert response.status_code == 200
    assert response.json()["allow"] == [["uv", "run", "pytest"]]


@pytest.mark.parametrize(
    "allow",
    [[["sudo", "make"]], [["make", "a;b"]], [[]], [["git", "push", "--force"]], ["make"], "make"],
)
def test_update_allow_refuses_an_entry_the_consent_policy_would_refuse(
    client: TestClient, tmp_path: Path, allow: object
) -> None:
    created = client.post(
        "/api/projects", json={"name": "demo", "root": str(tmp_path / "demo")}
    ).json()
    response = client.patch(f"/api/projects/{created['id']}/allow", json={"allow": allow})
    assert response.status_code == 400
    assert client.get(f"/api/projects/{created['id']}").json()["allow"] == []


def test_update_allow_names_the_entry_and_the_reason_it_was_refused(
    client: TestClient, tmp_path: Path
) -> None:
    created = client.post(
        "/api/projects", json={"name": "demo", "root": str(tmp_path / "demo")}
    ).json()
    for entry, reason in ((["sh"], "too broad"), (["sudo", "apt", "x"], "sudo")):
        response = client.patch(f"/api/projects/{created['id']}/allow", json={"allow": [entry]})
        assert response.status_code == 400
        detail = response.json()["detail"]
        assert detail.startswith(repr(" ".join(entry))) and reason in detail


def test_register_refuses_a_bad_allow_entry(client: TestClient, tmp_path: Path) -> None:
    response = client.post(
        "/api/projects",
        json={"name": "demo", "root": str(tmp_path / "demo"), "allow": [["sudo", "x"]]},
    )
    assert response.status_code == 400


def test_update_allow_for_an_unknown_project_is_404(client: TestClient) -> None:
    response = client.patch("/api/projects/no-such-id/allow", json={"allow": []})
    assert response.status_code == 404


def test_register_with_budget_round_trips(client: TestClient, tmp_path: Path) -> None:
    response = client.post(
        "/api/projects",
        json={
            "name": "demo",
            "root": str(tmp_path / "demo"),
            "max_tokens": 50_000,
            "max_cost_usd": 5.0,
        },
    )
    assert response.status_code == 201
    body = response.json()
    assert body["budget"] == {"max_tokens": 50_000, "max_cost_usd": 5.0}

    fetched = client.get(f"/api/projects/{body['id']}").json()
    assert fetched["budget"] == {"max_tokens": 50_000, "max_cost_usd": 5.0}


def test_register_with_no_budget_defaults_to_no_ceiling(client: TestClient, tmp_path: Path) -> None:
    response = client.post(
        "/api/projects", json={"name": "demo", "root": str(tmp_path / "demo"), "roles": []}
    )
    body = response.json()
    assert body["budget"] == {"max_tokens": None, "max_cost_usd": None}
    assert body["usage"] == {}


def test_a_project_that_never_ran_has_no_last_event_time(
    client: TestClient, tmp_path: Path
) -> None:
    """The portfolio card shows "active 12 s ago" only once a team has written something."""
    body = client.post(
        "/api/projects", json={"name": "demo", "root": str(tmp_path / "demo"), "roles": []}
    ).json()
    assert body["last_event_at"] is None


def test_update_budget_replaces_both_fields(client: TestClient, tmp_path: Path) -> None:
    created = client.post(
        "/api/projects",
        json={"name": "demo", "root": str(tmp_path / "demo"), "max_tokens": 1000},
    )
    project_id = created.json()["id"]

    response = client.patch(
        f"/api/projects/{project_id}/budget",
        json={"max_tokens": 2000, "max_cost_usd": 1.5},
    )
    assert response.status_code == 200
    assert response.json()["budget"] == {"max_tokens": 2000, "max_cost_usd": 1.5}


def test_update_budget_for_an_unknown_project_is_404(client: TestClient) -> None:
    response = client.patch("/api/projects/no-such-id/budget", json={"max_tokens": 100})
    assert response.status_code == 404


def test_update_budget_with_a_non_numeric_max_tokens_is_400(
    client: TestClient, tmp_path: Path
) -> None:
    created = client.post("/api/projects", json={"name": "demo", "root": str(tmp_path / "demo")})
    project_id = created.json()["id"]

    response = client.patch(
        f"/api/projects/{project_id}/budget", json={"max_tokens": "not a number"}
    )
    assert response.status_code == 400


def test_register_requires_name_and_root(client: TestClient) -> None:
    response = client.post("/api/projects", json={"name": "demo"})
    assert response.status_code == 400


def test_events_for_a_project_with_no_team_yet_is_empty(client: TestClient, tmp_path: Path) -> None:
    created = client.post("/api/projects", json={"name": "demo", "root": str(tmp_path / "demo")})
    project_id = created.json()["id"]

    response = client.get(f"/api/projects/{project_id}/events")
    assert response.status_code == 200
    assert response.json() == {"events": []}


def test_events_for_an_unknown_project_is_404(client: TestClient) -> None:
    assert client.get("/api/projects/no-such-id/events").status_code == 404


def test_a_browser_cors_preflight_from_a_loopback_origin_succeeds_without_a_token(
    tmp_path: Path,
) -> None:
    """A real browser's preflight `OPTIONS` never carries `x-cuttlefish-token` at
    all -- it must be answered by CORS middleware itself, not rejected by the same
    token check a real request goes through (ADR-0009)."""
    daemon = FleetDaemon(ProjectStore.open(tmp_path / "projects.db"))
    app = create_app(daemon, security=satay.control.SecurityPolicy(token="real-token"))
    client = TestClient(app, base_url="http://127.0.0.1")

    response = client.options(
        "/api/projects",
        headers={
            "Origin": "http://127.0.0.1:5173",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": TOKEN_HEADER,
        },
    )
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "http://127.0.0.1:5173"


def test_a_cors_preflight_from_a_non_loopback_origin_is_rejected(tmp_path: Path) -> None:
    daemon = FleetDaemon(ProjectStore.open(tmp_path / "projects.db"))
    app = create_app(daemon, security=satay.control.SecurityPolicy(token="real-token"))
    client = TestClient(app, base_url="http://127.0.0.1")

    response = client.options(
        "/api/projects",
        headers={"Origin": "http://evil.example", "Access-Control-Request-Method": "POST"},
    )
    assert "access-control-allow-origin" not in response.headers


def test_get_unknown_project_is_404(client: TestClient) -> None:
    assert client.get("/api/projects/no-such-id").status_code == 404


def test_deregister_then_get_is_404(client: TestClient, tmp_path: Path) -> None:
    created = client.post("/api/projects", json={"name": "demo", "root": str(tmp_path / "demo")})
    project_id = created.json()["id"]

    assert client.delete(f"/api/projects/{project_id}").status_code == 204
    assert client.get(f"/api/projects/{project_id}").status_code == 404


def test_steer_a_project_with_no_running_team_is_409(client: TestClient, tmp_path: Path) -> None:
    created = client.post("/api/projects", json={"name": "demo", "root": str(tmp_path / "demo")})
    project_id = created.json()["id"]

    response = client.post(
        f"/api/projects/{project_id}/steer", json={"role": "builder", "text": "hi"}
    )
    assert response.status_code == 409


def test_approve_a_project_with_no_running_team_is_409(client: TestClient, tmp_path: Path) -> None:
    created = client.post("/api/projects", json={"name": "demo", "root": str(tmp_path / "demo")})
    project_id = created.json()["id"]

    response = client.post(
        f"/api/projects/{project_id}/approve", json={"role": "builder", "approved": True}
    )
    assert response.status_code == 409


def test_approve_with_no_body_is_400_not_500(client: TestClient, tmp_path: Path) -> None:
    created = client.post("/api/projects", json={"name": "demo", "root": str(tmp_path / "demo")})
    project_id = created.json()["id"]

    response = client.post(f"/api/projects/{project_id}/approve", content=b"")
    assert response.status_code == 400


def test_approve_with_malformed_json_is_400_not_500(client: TestClient, tmp_path: Path) -> None:
    created = client.post("/api/projects", json={"name": "demo", "root": str(tmp_path / "demo")})
    project_id = created.json()["id"]

    response = client.post(f"/api/projects/{project_id}/approve", content=b"not json at all")
    assert response.status_code == 400


def test_approve_with_no_role_is_400(client: TestClient, tmp_path: Path) -> None:
    created = client.post("/api/projects", json={"name": "demo", "root": str(tmp_path / "demo")})
    project_id = created.json()["id"]

    response = client.post(f"/api/projects/{project_id}/approve", json={"approved": True})
    assert response.status_code == 400


def test_approve_with_a_non_bool_approved_is_400(client: TestClient, tmp_path: Path) -> None:
    created = client.post("/api/projects", json={"name": "demo", "root": str(tmp_path / "demo")})
    project_id = created.json()["id"]

    response = client.post(
        f"/api/projects/{project_id}/approve", json={"role": "builder", "approved": "yes"}
    )
    assert response.status_code == 400


def test_rejecting_with_no_comment_is_400(client: TestClient, tmp_path: Path) -> None:
    created = client.post("/api/projects", json={"name": "demo", "root": str(tmp_path / "demo")})
    project_id = created.json()["id"]

    response = client.post(
        f"/api/projects/{project_id}/approve", json={"role": "builder", "approved": False}
    )
    assert response.status_code == 400


def test_start_an_unregistered_project_is_404(client: TestClient) -> None:
    response = client.post(
        "/api/projects/no-such-id/start", json={"roles": [{"name": "builder", "text": "do it"}]}
    )
    assert response.status_code == 404


def test_start_with_no_roles_is_400(client: TestClient, tmp_path: Path) -> None:
    created = client.post("/api/projects", json={"name": "demo", "root": str(tmp_path / "demo")})
    project_id = created.json()["id"]

    response = client.post(f"/api/projects/{project_id}/start", json={"roles": []})
    assert response.status_code == 400


def test_register_with_no_body_is_400_not_500(client: TestClient) -> None:
    # A bare `curl -X POST .../projects` with no body at all -- reproduced live,
    # this used to raise an unhandled JSONDecodeError (a raw 500).
    response = client.post("/api/projects", content=b"")
    assert response.status_code == 400


def test_register_with_malformed_json_is_400_not_500(client: TestClient) -> None:
    response = client.post("/api/projects", content=b"{not json")
    assert response.status_code == 400


def test_register_with_a_json_array_body_is_400_not_500(client: TestClient) -> None:
    # Valid JSON, but not an object -- `body.get(...)` would otherwise raise
    # AttributeError instead of the intended "missing 'name'/'root'" 400.
    response = client.post("/api/projects", content=b"[1, 2, 3]")
    assert response.status_code == 400


def test_start_with_no_body_is_400_not_500(client: TestClient, tmp_path: Path) -> None:
    created = client.post("/api/projects", json={"name": "demo", "root": str(tmp_path / "demo")})
    project_id = created.json()["id"]

    response = client.post(f"/api/projects/{project_id}/start", content=b"")
    assert response.status_code == 400


def test_steer_with_no_body_is_400_not_500(client: TestClient, tmp_path: Path) -> None:
    created = client.post("/api/projects", json={"name": "demo", "root": str(tmp_path / "demo")})
    project_id = created.json()["id"]

    response = client.post(f"/api/projects/{project_id}/steer", content=b"")
    assert response.status_code == 400


def test_steer_with_malformed_json_is_400_not_500(client: TestClient, tmp_path: Path) -> None:
    created = client.post("/api/projects", json={"name": "demo", "root": str(tmp_path / "demo")})
    project_id = created.json()["id"]

    response = client.post(f"/api/projects/{project_id}/steer", content=b"not json at all")
    assert response.status_code == 400


def test_update_roles_with_no_body_is_400_not_500(client: TestClient, tmp_path: Path) -> None:
    created = client.post("/api/projects", json={"name": "demo", "root": str(tmp_path / "demo")})
    project_id = created.json()["id"]

    response = client.patch(f"/api/projects/{project_id}/roles", content=b"")
    assert response.status_code == 400


def test_update_allow_with_no_body_is_400_not_500(client: TestClient, tmp_path: Path) -> None:
    created = client.post("/api/projects", json={"name": "demo", "root": str(tmp_path / "demo")})
    project_id = created.json()["id"]

    response = client.patch(f"/api/projects/{project_id}/allow", content=b"")
    assert response.status_code == 400


def test_usage_cost_is_null_not_zero_when_no_backend_reported_one(
    client: TestClient, tmp_path: Path
) -> None:
    """KAN-1810: a role with no reported dollar figure is "unknown", not "free"."""
    response = client.post(
        "/api/projects",
        json={"name": "demo", "root": str(tmp_path / "demo"), "roles": [{"name": "builder"}]},
    )
    assert response.json()["usage"]["builder"] == {"tokens": 0, "cost_usd": None}


def test_register_with_no_roles_gets_the_default_template(
    client: TestClient, tmp_path: Path
) -> None:
    body = client.post("/api/projects", json={"name": "demo", "root": str(tmp_path / "d")}).json()
    assert [r["name"] for r in body["roles"]] == ["builder", "reviewer"]
    assert [r["access"] for r in body["roles"]] == [None, "read-only"]
    assert all(r["default_prompt"] for r in body["roles"])


def test_register_with_a_template_gets_that_teams_roles(client: TestClient, tmp_path: Path) -> None:
    body = client.post(
        "/api/projects",
        json={"name": "demo", "root": str(tmp_path / "d"), "template": "full-crew"},
    ).json()
    assert [r["name"] for r in body["roles"]] == ["planner", "builder", "tester", "reviewer"]


def test_register_with_an_unknown_template_is_400(client: TestClient, tmp_path: Path) -> None:
    response = client.post(
        "/api/projects", json={"name": "demo", "root": str(tmp_path / "d"), "template": "nope"}
    )
    assert response.status_code == 400
    assert "solo-builder" in response.json()["detail"]


def test_explicit_empty_roles_stay_empty(client: TestClient, tmp_path: Path) -> None:
    body = client.post(
        "/api/projects", json={"name": "demo", "root": str(tmp_path / "d"), "roles": []}
    ).json()
    assert body["roles"] == []


def test_an_edited_builtin_is_no_longer_the_default_prompt(
    client: TestClient, tmp_path: Path
) -> None:
    created = client.post(
        "/api/projects", json={"name": "demo", "root": str(tmp_path / "d")}
    ).json()
    updated = client.patch(
        f"/api/projects/{created['id']}/roles",
        json={"roles": [{"name": "builder", "persona": "ship it"}]},
    ).json()
    assert updated["roles"][0]["default_prompt"] is False


def test_a_role_with_an_unknown_access_level_is_400(client: TestClient, tmp_path: Path) -> None:
    response = client.post(
        "/api/projects",
        json={"name": "d", "root": str(tmp_path / "d"), "roles": [{"name": "x", "access": "root"}]},
    )
    assert response.status_code == 400


def test_the_role_library_and_templates_are_served(client: TestClient) -> None:
    roles = client.get("/api/roles").json()["roles"]
    assert {r["name"] for r in roles} == {"builder", "reviewer", "tester", "planner", "docs-writer"}
    assert all(r["prompt"] for r in roles)
    templates = client.get("/api/templates").json()
    assert templates["default"] == "builder-reviewer"
    assert [t["name"] for t in templates["templates"]] == [
        "solo-builder",
        "builder-reviewer",
        "full-crew",
    ]


def test_a_project_defaults_to_standard_and_the_mode_can_be_set_at_register_and_patched(
    client: TestClient, tmp_path: Path
) -> None:
    plain = client.post("/api/projects", json={"name": "a", "root": str(tmp_path / "a")}).json()
    assert plain["mode"] == "standard"
    auto = client.post(
        "/api/projects", json={"name": "b", "root": str(tmp_path / "b"), "mode": "auto"}
    ).json()
    assert auto["mode"] == "auto"
    patched = client.patch(f"/api/projects/{plain['id']}/mode", json={"mode": "ask-first"}).json()
    assert patched["mode"] == "ask-first"
    assert client.get(f"/api/projects/{plain['id']}").json()["mode"] == "ask-first"


def test_an_unknown_mode_is_400_and_read_only_is_not_a_project_mode(
    client: TestClient, tmp_path: Path
) -> None:
    for bad in ("yolo", "read-only"):
        response = client.post(
            "/api/projects", json={"name": "a", "root": str(tmp_path / "a"), "mode": bad}
        )
        assert response.status_code == 400
    created = client.post("/api/projects", json={"name": "a", "root": str(tmp_path / "a")}).json()
    assert (
        client.patch(f"/api/projects/{created['id']}/mode", json={"mode": "x"}).status_code == 400
    )


def test_patching_the_mode_of_an_unknown_project_is_404(client: TestClient) -> None:
    assert client.patch("/api/projects/nope/mode", json={"mode": "auto"}).status_code == 404


def test_a_role_can_carry_an_explicit_access_override(client: TestClient, tmp_path: Path) -> None:
    body = client.post(
        "/api/projects",
        json={
            "name": "a",
            "root": str(tmp_path / "a"),
            "mode": "auto",
            "roles": [
                {"name": "r", "access": "read-only"},
                {"name": "s", "access": "standard"},
                {"name": "t"},
            ],
        },
    ).json()
    assert [r["access"] for r in body["roles"]] == ["read-only", "standard", None]


@pytest.fixture
def browsing_client(tmp_path: Path) -> TestClient:
    home = tmp_path / "home"
    (home / "proj" / ".git").mkdir(parents=True)
    (home / "plain").mkdir()
    daemon = FleetDaemon(ProjectStore.open(tmp_path / "projects.db"))
    app = create_app(
        daemon,
        security=satay.control.SecurityPolicy(token="test-token"),
        folders=FolderBrowser([home]),
    )
    return TestClient(app, base_url="http://127.0.0.1", headers={TOKEN_HEADER: "test-token"})


def test_the_folder_listing_is_served_with_its_roots(
    browsing_client: TestClient, tmp_path: Path
) -> None:
    body = browsing_client.get("/api/fs").json()
    assert body["root"] == str((tmp_path / "home").resolve())
    assert body["roots"] == [body["root"]]
    assert body["parent"] is None
    assert [(f["name"], f["is_git"]) for f in body["folders"]] == [("plain", False), ("proj", True)]


def test_a_subfolder_is_listed_by_path(browsing_client: TestClient, tmp_path: Path) -> None:
    path = str((tmp_path / "home" / "proj").resolve())
    body = browsing_client.get("/api/fs", params={"path": path}).json()
    assert body["path"] == path
    assert body["parent"] == str((tmp_path / "home").resolve())


def test_a_path_outside_the_roots_is_403_and_a_missing_one_404(
    browsing_client: TestClient, tmp_path: Path
) -> None:
    assert browsing_client.get("/api/fs", params={"path": "/etc"}).status_code == 403
    missing = str(tmp_path / "home" / "nope")
    assert browsing_client.get("/api/fs", params={"path": missing}).status_code == 404


def test_inspect_is_served_and_guarded(browsing_client: TestClient, tmp_path: Path) -> None:
    path = str((tmp_path / "home" / "plain").resolve())
    body = browsing_client.get("/api/fs/inspect", params={"path": path}).json()
    assert body["name"] == "plain" and body["is_git"] is False and body["languages"] == []
    assert browsing_client.get("/api/fs/inspect", params={"path": "/etc"}).status_code == 403
    assert browsing_client.get("/api/fs/inspect").status_code == 422


def test_the_folder_routes_need_the_token(tmp_path: Path) -> None:
    daemon = FleetDaemon(ProjectStore.open(tmp_path / "projects.db"))
    app = create_app(
        daemon,
        security=satay.control.SecurityPolicy(token="real"),
        folders=FolderBrowser([tmp_path]),
    )
    assert TestClient(app, base_url="http://127.0.0.1").get("/api/fs").status_code == 401


def test_a_daemon_with_no_folder_browser_answers_404(client: TestClient) -> None:
    assert client.get("/api/fs").status_code == 404
    assert client.get("/api/fs/inspect", params={"path": "/"}).status_code == 404


def test_the_permissions_catalogue_lists_modes_presets_blocked_and_backends(
    client: TestClient,
) -> None:
    body = client.get("/api/permissions").json()
    assert [m["name"] for m in body["modes"]] == ["ask-first", "standard", "auto"]
    presets = {p["name"]: p for p in body["presets"]}
    assert presets["python"]["default"] is True and presets["containers"]["default"] is False
    assert "uv run pytest" in presets["python"]["commands"]
    assert any("sudo" in item["label"] for item in body["never_allowed"])
    assert [b["name"] for b in body["backends"]] == ["kopicode", "claude-code", "codex", "acp"]


def test_a_project_reports_the_default_presets_until_it_chooses_others(
    client: TestClient, tmp_path: Path
) -> None:
    created = client.post("/api/projects", json={"name": "a", "root": str(tmp_path / "a")}).json()
    assert "python" in created["presets"] and "containers" not in created["presets"]
    patched = client.patch(
        f"/api/projects/{created['id']}/presets", json={"presets": ["containers", "inspect"]}
    ).json()
    assert patched["presets"] == ["inspect", "containers"]  # catalogue order
    assert client.get(f"/api/projects/{created['id']}").json()["presets"] == [
        "inspect",
        "containers",
    ]


def test_register_can_choose_presets_and_a_bad_name_is_400(
    client: TestClient, tmp_path: Path
) -> None:
    ok = client.post(
        "/api/projects",
        json={"name": "a", "root": str(tmp_path / "a"), "presets": ["inspect"]},
    ).json()
    assert ok["presets"] == ["inspect"]
    bad = client.post(
        "/api/projects", json={"name": "b", "root": str(tmp_path / "b"), "presets": ["nope"]}
    )
    assert bad.status_code == 400 and "inspect" in bad.json()["detail"]


def test_patching_presets_validates_and_404s(client: TestClient, tmp_path: Path) -> None:
    created = client.post("/api/projects", json={"name": "a", "root": str(tmp_path / "a")}).json()
    url = f"/api/projects/{created['id']}/presets"
    assert client.patch(url, json={"presets": "inspect"}).status_code == 400
    assert client.patch(url, json={"presets": ["nope"]}).status_code == 400
    assert client.patch("/api/projects/nope/presets", json={"presets": []}).status_code == 404
    assert client.patch(url, json={"presets": []}).json()["presets"] == []


def test_environment_route_reads_the_projects_files(client: TestClient, tmp_path: Path) -> None:
    root = tmp_path / "demo"
    root.mkdir(exist_ok=True)
    (root / "pyproject.toml").write_text('[project]\nname = "demo"\n')
    (root / "uv.lock").write_text("")
    project = client.post("/api/projects", json={"name": "demo", "root": str(root)}).json()

    body = client.get(f"/api/projects/{project['id']}/environment").json()

    assert body["root"] == str(root)
    assert body["root_exists"] is True
    assert [(e["ecosystem"], e["tool"], e["installed"]) for e in body["ecosystems"]] == [
        ("python", "uv", False)
    ]


def test_environment_route_for_an_unknown_project_is_404(client: TestClient) -> None:
    assert client.get("/api/projects/nope/environment").status_code == 404


def test_environment_route_says_when_the_project_folder_is_gone(
    client: TestClient, tmp_path: Path
) -> None:
    root = tmp_path / "demo"
    root.mkdir(exist_ok=True)
    project = client.post("/api/projects", json={"name": "demo", "root": str(root)}).json()
    root.rmdir()

    body = client.get(f"/api/projects/{project['id']}/environment").json()

    assert (body["root_exists"], body["ecosystems"]) == (False, [])


def test_the_limits_catalogue_says_what_each_setting_reads_now(client: TestClient) -> None:
    body = client.get("/api/limits").json()["limits"]
    by_key = {item["key"]: item for item in body}
    assert list(by_key) == [
        "max_turns",
        "session_token_budget",
        "context_limit_percent",
        "round_timeout_minutes",
        "max_continuations",
        "max_idle_rounds",
    ]
    assert by_key["max_turns"]["default"] == 100 and by_key["max_turns"]["minimum"] == 1
    assert by_key["round_timeout_minutes"]["default"] == 120
    assert by_key["context_limit_percent"]["maximum"] == 95


def test_a_projects_limits_are_set_cleared_and_validated(
    client: TestClient, tmp_path: Path
) -> None:
    created = client.post("/api/projects", json={"name": "a", "root": str(tmp_path / "a")}).json()
    assert created["limits"] == {}
    url = f"/api/projects/{created['id']}/limits"
    set_ = client.patch(url, json={"limits": {"max_turns": 40, "max_idle_rounds": None}}).json()
    assert set_["limits"] == {"max_turns": 40}
    assert client.get(f"/api/projects/{created['id']}").json()["limits"] == {"max_turns": 40}
    assert client.patch(url, json={"limits": {"max_turns": 0}}).status_code == 400
    assert client.patch(url, json={"limits": {"context_limit_percent": 99}}).status_code == 400
    assert client.patch(url, json={"limits": {"max_turns": "ten"}}).status_code == 400
    bad = client.patch(url, json={"limits": {"turns": 5}})
    assert bad.status_code == 400 and "max_turns" in bad.json()["detail"]
    assert client.patch("/api/projects/nope/limits", json={"limits": {}}).status_code == 404
    # Forgetting the key must not silently clear what is set.
    assert client.patch(url, json={}).status_code == 400
    assert client.get(f"/api/projects/{created['id']}").json()["limits"] == {"max_turns": 40}
    assert client.patch(url, json={"limits": {}}).json()["limits"] == {}


def test_a_roles_own_limits_round_trip_and_a_bad_one_is_400(
    client: TestClient, tmp_path: Path
) -> None:
    created = client.post(
        "/api/projects",
        json={
            "name": "a",
            "root": str(tmp_path / "a"),
            "roles": [{"name": "builder", "limits": {"max_turns": 30}}, {"name": "reviewer"}],
        },
    ).json()
    assert [r["limits"] for r in created["roles"]] == [{"max_turns": 30}, {}]
    bad = client.patch(
        f"/api/projects/{created['id']}/roles",
        json={"roles": [{"name": "builder", "limits": {"max_continuations": -1}}]},
    )
    assert bad.status_code == 400


def test_a_second_project_on_the_same_root_is_400_and_names_the_first(
    client: TestClient, tmp_path: Path
) -> None:
    first = client.post("/api/projects", json={"name": "one", "root": str(tmp_path / "a")})
    assert first.status_code == 201
    again = client.post("/api/projects", json={"name": "two", "root": str(tmp_path / "a" / ".")})
    assert again.status_code == 400
    assert "already used by project 'one'" in again.json()["detail"]
    assert len(client.get("/api/projects").json()["projects"]) == 1


def test_starting_a_role_the_project_never_registered_is_400_and_lists_its_roles(
    client: TestClient, tmp_path: Path
) -> None:
    created = client.post(
        "/api/projects",
        json={"name": "demo", "root": str(tmp_path / "demo"), "roles": [{"name": "builder"}]},
    )
    response = client.post(
        f"/api/projects/{created.json()['id']}/start",
        json={"roles": [{"name": "ghost", "text": "do it"}]},
    )
    assert response.status_code == 400
    assert "'ghost'" in response.json()["detail"]
    assert "builder" in response.json()["detail"]


def test_artifacts_are_listed_and_served_as_data_and_nothing_outside_the_folder(
    client: TestClient, tmp_path: Path
) -> None:
    project = client.post(
        "/api/projects", json={"name": "demo", "root": str(tmp_path / "demo")}
    ).json()
    base = f"/api/projects/{project['id']}/artifacts"
    assert client.get(base).json() == {"artifacts": []}

    folder = tmp_path / "demo" / ".cuttlefish" / "artifacts"
    folder.mkdir(parents=True)
    (folder / "plan.md").write_text("# Plan")
    (folder / "page.html").write_text("<script>1</script>")
    (folder / "run.sh").write_text("echo hi")
    (folder / "present.json").write_text('{"items": []}')
    (tmp_path / "secret.md").write_text("no")
    (folder / "link.md").symlink_to(tmp_path / "secret.md")

    listed = {a["path"]: a["kind"] for a in client.get(base).json()["artifacts"]}
    assert listed == {
        "plan.md": "markdown",
        "page.html": "html",
        "run.sh": "other",
        "present.json": "manifest",
    }

    served = client.get(f"{base}/file", params={"path": "plan.md"})
    assert served.status_code == 200 and served.text == "# Plan"
    assert served.headers["x-content-type-options"] == "nosniff"
    assert "sandbox" in served.headers["content-security-policy"]
    html = client.get(f"{base}/file", params={"path": "page.html"})
    assert html.status_code == 200 and html.headers["content-type"].startswith("text/plain")
    assert "sandbox" in html.headers["content-security-policy"]
    assert client.get(f"{base}/file", params={"path": "present.json"}).status_code == 200
    assert client.get(f"{base}/file", params={"path": "run.sh"}).status_code == 415
    assert client.get(f"{base}/file", params={"path": "link.md"}).status_code == 404
    assert client.get(f"{base}/file", params={"path": "../../secret.md"}).status_code == 404
    assert client.get("/api/projects/nope/artifacts").status_code == 404
    unauthenticated = TestClient(client.app, base_url="http://127.0.0.1")
    assert unauthenticated.get(f"{base}/file", params={"path": "plan.md"}).status_code == 401


def test_a_roles_secret_grants_round_trip_and_reject_a_bad_name(
    client: TestClient, tmp_path: Path
) -> None:
    (tmp_path / "g").mkdir()
    (tmp_path / "h").mkdir()
    roles = [
        {"name": "builder", "secrets": ["B_KEY", "A_KEY", "A_KEY"]},
        {"name": "reviewer", "secrets": []},
        {"name": "scribe"},
    ]
    created = client.post(
        "/api/projects", json={"name": "g", "root": str(tmp_path / "g"), "roles": roles}
    )
    assert created.status_code == 201
    assert [r["secrets"] for r in created.json()["roles"]] == [["A_KEY", "B_KEY"], [], None]

    bad = client.post(
        "/api/projects",
        json={
            "name": "h",
            "root": str(tmp_path / "h"),
            "roles": [{"name": "x", "secrets": ["no"]}],
        },
    )
    assert bad.status_code == 400
