"""Unit: delegate_to_agent_backend resolves the runtime's configured backend
and routes to it (ADR-0005) -- the generic wiring, not any one backend's own
mechanics (see tests/unit/agents/ for those).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from cuttlefish import runtime
from cuttlefish.agents.outcome import DelegationError, DelegationOutcome
from cuttlefish.agents.registry import UnknownBackendError
from cuttlefish.broker import BrokerRoute, Lease
from cuttlefish.episodic.store import EpisodicStore
from cuttlefish.requests import RequestBroker, RequestContext
from cuttlefish.secrets.store import SecretsStore, generate_key
from cuttlefish.tasks.delegate import delegate_to_agent_backend


@pytest.fixture(autouse=True)
def _reset_runtime() -> None:
    yield
    runtime.reset()


async def test_the_kopicode_backend_is_used_by_default(tmp_path: Path) -> None:
    store = EpisodicStore.open(tmp_path / "episodic.db")
    runtime.configure(
        runtime.Runtime(
            episodic_store=store,
            kopicode_binary="kopicode-binary-that-does-not-exist",
        )
    )

    with pytest.raises(DelegationError, match="kopicode binary"):
        await delegate_to_agent_backend("add a .gitignore entry", str(tmp_path))

    store.close()


async def test_the_claude_code_backend_is_used_when_configured(tmp_path: Path) -> None:
    store = EpisodicStore.open(tmp_path / "episodic.db")
    runtime.configure(
        runtime.Runtime(
            episodic_store=store,
            kopicode_binary="kopicode",
            claude_code_binary="claude-binary-that-does-not-exist",
            agent_backend="claude-code",
        )
    )

    with pytest.raises(DelegationError, match="Claude Code binary"):
        await delegate_to_agent_backend("add a .gitignore entry", str(tmp_path))

    store.close()


async def test_the_codex_backend_is_used_when_configured(tmp_path: Path) -> None:
    store = EpisodicStore.open(tmp_path / "episodic.db")
    runtime.configure(
        runtime.Runtime(
            episodic_store=store,
            kopicode_binary="kopicode",
            codex_binary="codex-binary-that-does-not-exist",
            agent_backend="codex",
        )
    )

    with pytest.raises(DelegationError, match="Codex binary"):
        await delegate_to_agent_backend("add a .gitignore entry", str(tmp_path))

    store.close()


async def test_secrets_are_resolved_from_the_store_scoped_to_the_declared_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR-0006: `project`/`secret_names` reach `SecretsStore.resolve`, unioned
    with the backend's own always-relevant credential names."""
    store = EpisodicStore.open(tmp_path / "episodic.db")
    secrets_store = SecretsStore.open(tmp_path / "secrets.db", key=generate_key())
    secrets_store.set("demo-project", "HUGGINGFACE_TOKEN", "hf_value")

    calls: list[tuple[str, list[str]]] = []
    original_resolve = secrets_store.resolve

    def spy(project: str, names: list[str]) -> dict[str, str]:
        calls.append((project, sorted(names)))
        return original_resolve(project, names)

    monkeypatch.setattr(secrets_store, "resolve", spy)

    runtime.configure(
        runtime.Runtime(
            episodic_store=store,
            kopicode_binary="kopicode-binary-that-does-not-exist",
            secrets_store=secrets_store,
        )
    )

    with pytest.raises(DelegationError):
        await delegate_to_agent_backend(
            "add a .gitignore entry",
            str(tmp_path),
            project="demo-project",
            secret_names=["HUGGINGFACE_TOKEN"],
        )

    assert calls == [
        ("demo-project", ["HUGGINGFACE_TOKEN", "KOPICODE_PROVIDER_API_KEY", "OPENROUTER_API_KEY"])
    ]

    store.close()
    secrets_store.close()


async def test_the_runtimes_secret_names_are_resolved_too_without_being_task_arguments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The daemon hands every secret a project can use through the runtime, so the recorded
    task arguments (and a replay of them) do not change."""
    store = EpisodicStore.open(tmp_path / "episodic.db")
    secrets_store = SecretsStore.open(tmp_path / "secrets.db", key=generate_key())
    secrets_store.set("demo-project", "GITHUB_TOKEN", "gh_value")
    calls: list[list[str]] = []
    original_resolve = secrets_store.resolve

    def spy(project: str, names: list[str]) -> dict[str, str]:
        calls.append(sorted(names))
        return original_resolve(project, names)

    monkeypatch.setattr(secrets_store, "resolve", spy)
    runtime.configure(
        runtime.Runtime(
            episodic_store=store,
            kopicode_binary="kopicode-binary-that-does-not-exist",
            secrets_store=secrets_store,
            secret_names=("GITHUB_TOKEN",),
        )
    )
    with pytest.raises(DelegationError):
        await delegate_to_agent_backend("x", str(tmp_path), project="demo-project")
    assert calls == [["GITHUB_TOKEN", "KOPICODE_PROVIDER_API_KEY", "OPENROUTER_API_KEY"]]
    store.close()
    secrets_store.close()


async def test_an_unknown_configured_backend_raises_rather_than_silently_falling_back(
    tmp_path: Path,
) -> None:
    store = EpisodicStore.open(tmp_path / "episodic.db")
    runtime.configure(
        runtime.Runtime(
            episodic_store=store,
            kopicode_binary="kopicode",
            agent_backend="not-a-real-backend",
        )
    )

    with pytest.raises(UnknownBackendError):
        await delegate_to_agent_backend("add a .gitignore entry", str(tmp_path))

    store.close()


class _RecordingBackend:
    CREDENTIAL_ENV_VARS: tuple[str, ...] = ()

    def __init__(self) -> None:
        self.allow: list[list[str]] | None = None
        self.mode: str | None = None

    async def delegate(
        self, *, allow: list[list[str]] | None, mode: str | None = None, **_: object
    ) -> object:
        self.allow = allow
        self.mode = mode
        return object()


async def _delegate_with(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, access: str | None
) -> _RecordingBackend:
    backend = _RecordingBackend()
    monkeypatch.setattr("cuttlefish.tasks.delegate.resolve_backend", lambda *a, **k: backend)
    store = EpisodicStore.open(tmp_path / "episodic.db")
    runtime.configure(runtime.Runtime(episodic_store=store, kopicode_binary="kopicode"))
    kwargs = {"access": access} if access else {}
    await delegate_to_agent_backend("t", str(tmp_path), allow=[["go", "test"]], **kwargs)
    store.close()
    return backend


async def test_standard_gets_the_presets_plus_declared_and_passes_no_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = await _delegate_with(tmp_path, monkeypatch, None)
    assert backend.allow is not None
    assert ["git", "add"] in backend.allow
    assert ["go", "test"] in backend.allow
    assert backend.mode is None


async def test_read_only_gets_inspection_only_and_ignores_declarations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = await _delegate_with(tmp_path, monkeypatch, "read-only")
    assert backend.allow is not None
    assert ["git", "status"] in backend.allow
    assert ["git", "add"] not in backend.allow
    assert ["go", "test"] not in backend.allow
    assert backend.mode == "read-only"


async def test_ask_first_gets_no_commands_and_passes_no_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = await _delegate_with(tmp_path, monkeypatch, "ask-first")
    assert backend.allow == []
    assert backend.mode is None


async def test_auto_gets_the_presets_so_a_list_driven_backend_still_has_one_and_the_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = await _delegate_with(tmp_path, monkeypatch, "auto")
    assert backend.allow
    assert backend.mode == "auto"


async def test_chosen_presets_reach_the_backend_in_place_of_the_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = _RecordingBackend()
    monkeypatch.setattr("cuttlefish.tasks.delegate.resolve_backend", lambda *a, **k: backend)
    store = EpisodicStore.open(tmp_path / "episodic.db")
    runtime.configure(runtime.Runtime(episodic_store=store, kopicode_binary="kopicode"))
    await delegate_to_agent_backend(
        "t", str(tmp_path), allow=[["go", "test"]], presets=["inspect", "containers"]
    )
    store.close()
    assert backend.allow is not None
    assert ["ls"] in backend.allow and ["docker", "compose", "up"] in backend.allow
    assert ["go", "test"] in backend.allow
    assert ["uv", "run", "pytest"] not in backend.allow


class _StuckBackend(_RecordingBackend):
    NAME = "kopicode"

    def __init__(self, failure_kind: str | None) -> None:
        super().__init__()
        self._kind = failure_kind

    async def delegate(self, **_: object) -> DelegationOutcome:
        return DelegationOutcome(
            kind="failed",
            summary="s",
            reason="stopped after 5 shell commands in a row failed",
            failure_kind=self._kind,
            detail="No module named 'numpy'",
        )


async def _stuck_round(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str | None, *, closed: bool = False
) -> RequestBroker:
    backend = _StuckBackend(kind)
    monkeypatch.setattr("cuttlefish.tasks.delegate.resolve_backend", lambda *a, **k: backend)
    store = EpisodicStore.open(tmp_path / "episodic.db")
    broker = RequestBroker(lambda team, payload: store.append(team, payload))
    context = RequestContext(broker, "p1", "t1", 60.0)
    context.note_role("builder", "do it")
    if closed:
        broker.end_team("t1", "cancelled")
    runtime.configure(
        runtime.Runtime(
            episodic_store=store,
            kopicode_binary="kopicode",
            requests=context,
        )
    )
    await delegate_to_agent_backend("do it", str(tmp_path))
    store.close()
    return broker


async def test_an_agent_stuck_on_its_environment_raises_a_blocked_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    broker = await _stuck_round(tmp_path, monkeypatch, "environment_stuck")
    (pending,) = broker.pending("p1")
    assert pending.record.kind == "blocked"
    assert pending.record.role == "builder"
    assert pending.record.detail == "No module named 'numpy'"
    assert pending.record.answers == []


async def test_any_other_failure_raises_no_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert (await _stuck_round(tmp_path, monkeypatch, "max_turns")).pending() == []


async def test_a_stopped_team_raises_no_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    broker = await _stuck_round(tmp_path, monkeypatch, "environment_stuck", closed=True)
    assert broker.pending() == []


class _AskerBackend:
    CREDENTIAL_ENV_VARS: tuple[str, ...] = ()

    def __init__(self, name: str) -> None:
        self.NAME = name
        self.kwargs: dict[str, object] = {}

    async def delegate(self, **kwargs: object) -> DelegationOutcome:
        self.kwargs = kwargs
        return DelegationOutcome(kind="completed", summary="s")


@pytest.mark.parametrize(
    ("name", "access", "gets_asker"),
    [
        ("kopicode", None, True),
        ("codex", None, True),
        ("codex", "ask-first", True),
        ("codex", "auto", False),
        ("codex", "read-only", False),
        ("claude-code", None, True),
        ("claude-code", "ask-first", True),
        ("claude-code", "read-only", False),
    ],
)
async def test_only_a_backend_that_can_pause_is_given_someone_to_ask(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, access: str | None, gets_asker: bool
) -> None:
    backend = _AskerBackend(name)
    monkeypatch.setattr("cuttlefish.tasks.delegate.resolve_backend", lambda *a, **k: backend)
    store = EpisodicStore.open(tmp_path / "episodic.db")
    broker = RequestBroker(lambda team, payload: store.append(team, payload))
    runtime.configure(
        runtime.Runtime(
            episodic_store=store,
            kopicode_binary="kopicode",
            requests=RequestContext(broker, "p1", "t1", 60.0),
        )
    )
    await delegate_to_agent_backend(
        "do it", str(tmp_path), **({"access": access} if access else {})
    )
    store.close()
    assert ("asker" in backend.kwargs) is gets_asker


class _FakeBroker:
    def __init__(self) -> None:
        self.leased: list[dict[str, object]] = []
        self.revoked: list[object] = []

    def lease(self, upstream: str, key: str, *, base: str | None, project: str | None) -> object:
        lease = Lease(
            token="cfb_t", upstream=upstream, base=base or "", header="x", url="u", key=key
        )
        self.leased.append({"upstream": upstream, "key": key, "base": base, "project": project})
        return lease

    def revoke(self, lease: object) -> None:
        self.revoked.append(lease)


class _BrokeredBackend:
    NAME = "claude-code"
    CREDENTIAL_ENV_VARS: tuple[str, ...] = ("ANTHROPIC_API_KEY",)
    BROKER_ROUTE = BrokerRoute("anthropic", "ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL")

    def __init__(self, fail: bool = False) -> None:
        self.kwargs: dict[str, Any] = {}
        self.fail = fail

    async def delegate(self, **kwargs: Any) -> DelegationOutcome:
        self.kwargs = kwargs
        if self.fail:
            raise DelegationError("boom")
        return DelegationOutcome(kind="completed", summary="s")


async def _brokered(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    backend: _BrokeredBackend,
    broker: _FakeBroker | None,
    key_in_env: str | None = "real-env-key",
    sandbox: bool = False,
) -> None:
    monkeypatch.setattr("cuttlefish.tasks.delegate.resolve_backend", lambda *a, **k: backend)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    if key_in_env:
        monkeypatch.setenv("ANTHROPIC_API_KEY", key_in_env)
        monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://gateway.example")
    store = EpisodicStore.open(tmp_path / "episodic.db")
    runtime.configure(
        runtime.Runtime(
            episodic_store=store,
            kopicode_binary="kopicode",
            broker=broker,  # type: ignore[arg-type]
            sandbox_provider=object() if sandbox else None,  # type: ignore[arg-type]
        )
    )
    try:
        await delegate_to_agent_backend("do it", str(tmp_path))
    finally:
        store.close()


async def test_a_brokered_backend_is_leased_its_key_and_never_handed_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend, broker = _BrokeredBackend(), _FakeBroker()
    await _brokered(tmp_path, monkeypatch, backend=backend, broker=broker)
    assert broker.leased == [
        {
            "upstream": "anthropic",
            "key": "real-env-key",
            "base": "https://gateway.example",
            "project": "default",
        }
    ]
    assert backend.kwargs["lease"].token == "cfb_t"
    assert "ANTHROPIC_API_KEY" not in backend.kwargs["secrets"]
    assert broker.revoked == [backend.kwargs["lease"]]


async def test_a_lease_is_closed_even_when_the_round_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    broker = _FakeBroker()
    with pytest.raises(DelegationError):
        await _brokered(tmp_path, monkeypatch, backend=_BrokeredBackend(fail=True), broker=broker)
    assert len(broker.revoked) == 1


@pytest.mark.parametrize("case", ["no broker", "no key", "sandbox"])
async def test_no_lease_is_taken_without_a_broker_a_key_or_on_the_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    backend, broker = _BrokeredBackend(), _FakeBroker()
    await _brokered(
        tmp_path,
        monkeypatch,
        backend=backend,
        broker=None if case == "no broker" else broker,
        key_in_env=None if case == "no key" else "real-env-key",
        sandbox=case == "sandbox",
    )
    assert broker.leased == []
    assert "lease" not in backend.kwargs


class _AmbientOffBackend(_BrokeredBackend):
    NAME = "codex"
    CREDENTIAL_ENV_VARS: tuple[str, ...] = ("OPENAI_API_KEY",)
    BROKER_ROUTE = BrokerRoute("openai", "OPENAI_API_KEY", "OPENAI_BASE_URL", ambient=False)


@pytest.mark.parametrize(
    ("in_secrets", "in_env", "leased"), [(True, False, True), (False, True, False)]
)
async def test_a_key_the_backend_does_not_use_from_the_environment_is_not_brokered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, in_secrets: bool, in_env: bool, leased: bool
) -> None:
    """Codex ignores `OPENAI_API_KEY` under a ChatGPT login: leasing an ambient one would move a
    subscription user onto a metered key. Only a key set on purpose in Secrets is brokered."""
    backend, broker = _AmbientOffBackend(), _FakeBroker()
    monkeypatch.setattr("cuttlefish.tasks.delegate.resolve_backend", lambda *a, **k: backend)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    if in_env:
        monkeypatch.setenv("OPENAI_API_KEY", "ambient-key")
    store = EpisodicStore.open(tmp_path / "episodic.db")
    secrets_store = SecretsStore.open(tmp_path / "secrets.db", key=generate_key())
    if in_secrets:
        secrets_store.set("default", "OPENAI_API_KEY", "stored-key")
    runtime.configure(
        runtime.Runtime(
            episodic_store=store,
            kopicode_binary="kopicode",
            secrets_store=secrets_store,
            broker=broker,  # type: ignore[arg-type]
        )
    )
    await delegate_to_agent_backend("do it", str(tmp_path))
    store.close()
    secrets_store.close()
    assert [lease["key"] for lease in broker.leased] == (["stored-key"] if leased else [])


class _NamedRecordingBackend(_RecordingBackend):
    NAME = "codex"

    def __init__(self) -> None:
        super().__init__()
        self.kwargs: dict[str, object] = {}

    async def delegate(self, **kwargs: object) -> object:  # type: ignore[override]
        self.kwargs = kwargs
        return object()


@pytest.mark.parametrize(("switch", "expected"), [("1", True), (None, False)])
async def test_a_codex_round_is_given_its_session_only_when_resume_is_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, switch: str | None, expected: bool
) -> None:
    backend = _NamedRecordingBackend()
    monkeypatch.setattr("cuttlefish.tasks.delegate.resolve_backend", lambda *a, **k: backend)
    if switch:
        monkeypatch.setenv("CUTTLEFISH_RESUME", switch)
    else:
        monkeypatch.delenv("CUTTLEFISH_RESUME", raising=False)
        monkeypatch.delenv("CUTTLEFISH_CODEX_RESUME", raising=False)
    store = EpisodicStore.open(tmp_path / "episodic.db")
    runtime.configure(runtime.Runtime(episodic_store=store, kopicode_binary="kopicode"))
    await delegate_to_agent_backend("t", str(tmp_path), allow=[["go", "test"]])
    store.close()
    assert ("session" in backend.kwargs) is expected


async def test_a_file_secret_reaches_the_agent_as_a_path_that_is_gone_after_the_round(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pem = "-----BEGIN KEY-----\nAAAABBBBCCCC\n-----END KEY-----\n"
    seen: dict[str, Any] = {}

    class _Backend(_BrokeredBackend):
        async def delegate(self, **kwargs: Any) -> DelegationOutcome:
            path = Path(kwargs["secrets"]["DEPLOY_KEY_FILE"])
            seen["path"], seen["text"] = path, path.read_text()
            raise DelegationError("agent crashed")

    monkeypatch.setattr("cuttlefish.tasks.delegate.resolve_backend", lambda *a, **k: _Backend())
    store = EpisodicStore.open(tmp_path / "episodic.db")
    secrets_store = SecretsStore.open(tmp_path / "secrets.db", key=generate_key())
    secrets_store.set("demo", "DEPLOY_KEY_FILE", pem)
    runtime.configure(
        runtime.Runtime(
            episodic_store=store,
            kopicode_binary="kopicode",
            secrets_store=secrets_store,
            secret_names=("DEPLOY_KEY_FILE",),
        )
    )
    with pytest.raises(DelegationError):
        await delegate_to_agent_backend("do it", str(tmp_path), project="demo")
    assert seen["text"] == pem
    assert not seen["path"].exists()
    store.close()
    secrets_store.close()


async def test_a_file_secret_is_refused_for_a_sandboxed_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "cuttlefish.tasks.delegate.resolve_backend", lambda *a, **k: _BrokeredBackend()
    )
    store = EpisodicStore.open(tmp_path / "episodic.db")
    secrets_store = SecretsStore.open(tmp_path / "secrets.db", key=generate_key())
    secrets_store.set("demo", "DEPLOY_KEY_FILE", "-----BEGIN KEY-----")
    runtime.configure(
        runtime.Runtime(
            episodic_store=store,
            kopicode_binary="kopicode",
            secrets_store=secrets_store,
            secret_names=("DEPLOY_KEY_FILE",),
            sandbox_provider=object(),  # type: ignore[arg-type]
        )
    )
    with pytest.raises(ValueError, match="sandboxed"):
        await delegate_to_agent_backend("do it", str(tmp_path), project="demo")
    store.close()
    secrets_store.close()


async def test_a_role_with_grants_resolves_only_what_it_was_granted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CUT-326: no value outside the grant reaches the role's agent, and none is even decrypted;
    the backend's own model key still does."""
    seen: dict[str, Any] = {}

    class _Backend(_BrokeredBackend):
        async def delegate(self, **kwargs: Any) -> DelegationOutcome:
            seen.update(kwargs["secrets"])
            return DelegationOutcome(kind="completed", summary="s")

    monkeypatch.setattr("cuttlefish.tasks.delegate.resolve_backend", lambda *a, **k: _Backend())
    store = EpisodicStore.open(tmp_path / "episodic.db")
    secrets_store = SecretsStore.open(tmp_path / "secrets.db", key=generate_key())
    for name in ("GITHUB_TOKEN", "AWS_SECRET", "ANTHROPIC_API_KEY"):
        secrets_store.set("demo", name, f"value-of-{name}")
    asked: list[list[str]] = []
    original = secrets_store.resolve
    monkeypatch.setattr(
        secrets_store,
        "resolve",
        lambda project, names, *a, **k: (asked.append(sorted(names)), original(project, names))[1],
    )
    runtime.configure(
        runtime.Runtime(
            episodic_store=store,
            kopicode_binary="kopicode",
            secrets_store=secrets_store,
            secret_names=("GITHUB_TOKEN", "AWS_SECRET"),
        )
    )
    await delegate_to_agent_backend(
        "do it", str(tmp_path), project="demo", secret_grants=["GITHUB_TOKEN"]
    )
    assert seen == {
        "GITHUB_TOKEN": "value-of-GITHUB_TOKEN",
        "ANTHROPIC_API_KEY": "value-of-ANTHROPIC_API_KEY",
    }
    assert asked == [["ANTHROPIC_API_KEY", "GITHUB_TOKEN"]]

    seen.clear()
    await delegate_to_agent_backend("do it", str(tmp_path), project="demo", secret_grants=[])
    assert list(seen) == ["ANTHROPIC_API_KEY"]
    store.close()
    secrets_store.close()
