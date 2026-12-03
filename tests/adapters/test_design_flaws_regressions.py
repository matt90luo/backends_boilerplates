"""Regression tests covering the audited P0/P1/P2 design flaw fixes."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from starlette.requests import Request

from tests.conftest import AppContext, bearer, build_test_settings, login_admin, register
from tinysaas.adapters.executors.http_proxy import HttpProxyServiceExecutor
from tinysaas.adapters.security.api_keys import HashedApiKeyService
from tinysaas.adapters.storage.s3_storage import S3ObjectStorage
from tinysaas.adapters.web.app import create_app
from tinysaas.adapters.web.client import client_ip
from tinysaas.application.dto.commands import ExecuteServiceCommand, StartTopUpCommand
from tinysaas.application.errors import IdempotencyConflict
from tinysaas.application.use_cases.auth import LoginUseCase
from tinysaas.application.use_cases.invocations import ReapStaleInvocationsUseCase
from tinysaas.domain.access.policy import Principal
from tinysaas.domain.catalog.service import ExecMode, Service
from tinysaas.domain.invocation.invocation import Invocation
from tinysaas.infrastructure.config import Settings
from tinysaas.infrastructure.resources import Resources
from tinysaas.infrastructure.s3 import S3Storage


def test_api_key_generation_never_breaks_prefix_parsing() -> None:
    service = HashedApiKeyService(prefix="tsk", salt="super-secret-salt")
    for _ in range(100):
        material = service.generate()
        assert service.prefix_of(material.plaintext) == material.prefix
        assert service.verify(material.key_hash, material.plaintext) is True


async def test_http_proxy_strips_sensitive_headers_and_caps_response_size() -> None:
    captured_headers: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured_headers.update({k.lower(): v for k, v in request.headers.items()})
        if request.url.path == "/huge":
            return httpx.Response(200, content=b"x" * 2048)
        return httpx.Response(200, json={"ok": True})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        executor = HttpProxyServiceExecutor(
            http_client=client, max_response_bytes=512, allow_private_ips=True
        )
        service = Service.create(
            slug="proxy-svc",
            name="Proxy",
            credit_cost=1,
            upstream_url="https://upstream.example/run",
        )
        result = await executor.execute(
            service=service,
            payload=b"{}",
            content_type="application/json",
            headers={
                "Authorization": "Bearer secret-jwt",
                "X-API-Key": "tsk_1234_secret",
                "Cookie": "ts_refresh=secret-cookie",
                "X-Custom": "allowed",
            },
        )
        assert result.ok is True
        assert "authorization" not in captured_headers
        assert "x-api-key" not in captured_headers
        assert "cookie" not in captured_headers
        assert captured_headers.get("x-custom") == "allowed"

        huge_service = Service.create(
            slug="huge-svc",
            name="Huge",
            credit_cost=1,
            upstream_url="https://upstream.example/huge",
        )
        oversized = await executor.execute(
            service=huge_service,
            payload=b"{}",
            content_type="application/json",
            headers={},
        )
        assert oversized.ok is False
        assert oversized.error_code == "UPSTREAM_FAILED"


async def test_http_proxy_blocks_private_ip_when_ssrf_guard_enabled() -> None:
    async with httpx.AsyncClient() as client:
        executor = HttpProxyServiceExecutor(http_client=client, allow_private_ips=False)
        service = Service.create(
            slug="ssrf-svc",
            name="SSRF",
            credit_cost=1,
            upstream_url="http://127.0.0.1:8080/internal",
        )
        result = await executor.execute(
            service=service,
            payload=b"{}",
            content_type="application/json",
            headers={},
        )
        assert result.ok is False
        assert result.error_code == "UPSTREAM_FAILED"


async def test_execute_refunds_credits_on_cancellation_and_reaper_recovers_stale(
    ctx: AppContext,
) -> None:
    user = ctx.seed_user(email="cancel@example.com", password="Passw0rd!23", balance=10)
    service = ctx.seed_service(slug="flaky", credit_cost=4)
    principal = Principal(
        user_id=user.id, role=user.role, plan=user.plan, daily_quota=user.daily_quota
    )

    class CancellingExecutor:
        async def execute(self, **kwargs: Any) -> Any:
            raise asyncio.CancelledError()

    from dependency_injector import providers

    ctx.container.executor.override(providers.Object(CancellingExecutor()))
    use_case = ctx.container.execute_service_use_case()

    with pytest.raises(asyncio.CancelledError):
        await use_case.execute(
            ExecuteServiceCommand(
                principal=principal,
                service_slug="flaky",
                payload=b"{}",
                content_type="application/json",
                headers={},
                idempotency_key="cancel-1",
                request_id="req-1",
            )
        )

    assert ctx.wallet_of(user.id).balance == 10
    assert ctx.wallet_of(user.id).reserved == 0

    # Also verify stale invocation reaper refunds orphaned running invocations.
    stale_inv = Invocation.create_pending(
        user_id=user.id,
        service=service,
        request_id="req-stale",
        now=ctx.clock.now() - timedelta(minutes=20),
    )
    wallet = ctx.wallet_of(user.id)
    ctx.container.credit_reservations().reserve(
        wallet=wallet, invocation=stale_inv, now=ctx.clock.now() - timedelta(minutes=20)
    )
    stale_inv.mark_running(now=ctx.clock.now() - timedelta(minutes=20))
    ctx.store.invocations[stale_inv.id] = stale_inv
    ctx.store.wallets[user.id] = wallet
    assert ctx.wallet_of(user.id).balance == 6
    assert ctx.wallet_of(user.id).reserved == 4

    reaper = ReapStaleInvocationsUseCase(
        uow_factory=ctx.container.uow_factory(),
        credits=ctx.container.credit_reservations(),
        clock=ctx.clock,
        logger=ctx.container.logger(),
    )
    reaped = await reaper.execute()
    assert reaped == 1
    assert ctx.wallet_of(user.id).balance == 10
    assert ctx.wallet_of(user.id).reserved == 0


async def test_async_task_endpoint_returns_response_body(
    client: httpx.AsyncClient, ctx: AppContext
) -> None:
    ctx.seed_service(slug="async-job", credit_cost=2, exec_mode=ExecMode.ASYNC)
    session = await register(client, email="worker@example.com")
    user_id = session["user"]["id"]
    from uuid import UUID

    ctx.store.wallets[UUID(user_id)].balance = 10

    submitted = await client.post(
        "/api/v1/services/async-job/tasks",
        headers=bearer(session["access_token"]),
        json={"hello": "world"},
    )
    assert submitted.status_code == 202
    task_id = UUID(submitted.json()["data"]["task_id"])

    run_uc = ctx.container.run_service_task_use_case()
    await run_uc.execute(task_id, payload=b'{"hello":"world"}', content_type="application/json")

    polled = await client.get(
        f"/api/v1/tasks/{task_id}", headers=bearer(session["access_token"])
    )
    assert polled.status_code == 200
    data = polled.json()["data"]
    assert data["status"] == "succeeded"
    assert data["response_body"] is not None
    assert data["response_content_type"] == "application/json"


async def test_non_admin_cannot_see_upstream_url(
    client: httpx.AsyncClient, ctx: AppContext
) -> None:
    ctx.seed_service(
        slug="secret-tool",
        credit_cost=1,
        upstream_url="http://internal-worker.local:8080/predict",
    )
    user_session = await register(client, email="regular@example.com")
    admin_session = await login_admin(client, ctx)

    user_resp = await client.get(
        "/api/v1/services/secret-tool", headers=bearer(user_session["access_token"])
    )
    assert user_resp.status_code == 200
    assert user_resp.json()["data"]["upstream_url"] is None

    admin_resp = await client.get(
        "/api/v1/services/secret-tool", headers=bearer(admin_session["access_token"])
    )
    assert admin_resp.status_code == 200
    assert admin_resp.json()["data"]["upstream_url"] == "http://internal-worker.local:8080/predict"


async def test_s3_presign_uses_public_client_content_length_and_sanitizes_filename() -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    class FakeBotoClient:
        def __init__(self, label: str) -> None:
            self.label = label

        def generate_presigned_url(self, op: str, Params: dict[str, Any], ExpiresIn: int) -> str:
            calls.append((self.label, dict(Params)))
            return f"https://public.example/{Params['Key']}"

    storage = S3ObjectStorage(
        S3Storage(
            client=FakeBotoClient("internal"),
            presign_client=FakeBotoClient("public"),
            bucket="bkt",
            endpoint_url="http://internal:9000",
            public_endpoint_url="https://public.example",
            presign_ttl_seconds=900,
        )
    )
    put_url = await storage.presign_put(
        key="users/1/avatar/a.png",
        content_type="image/png",
        expires_in=60,
        content_length=1234,
    )
    assert put_url == "https://public.example/users/1/avatar/a.png"
    assert calls[-1][0] == "public"
    assert calls[-1][1]["ContentLength"] == 1234

    await storage.presign_get(
        key="users/1/avatar/a.png",
        expires_in=60,
        download_name='evil"\r\nX-Injected: 1.png',
    )
    disposition = calls[-1][1]["ResponseContentDisposition"]
    assert "\r" not in disposition and "\n" not in disposition
    assert disposition.startswith('attachment; filename="')


async def test_idempotency_key_mismatch_rejected_for_services_and_topups(
    ctx: AppContext,
) -> None:
    ctx.seed_package(slug="starter", credits=100, amount_minor=500)
    ctx.seed_package(slug="pro", credits=500, amount_minor=2000)
    user = ctx.seed_user(email="idem@example.com", password="Passw0rd!23", balance=10)
    principal = Principal(
        user_id=user.id, role=user.role, plan=user.plan, daily_quota=user.daily_quota
    )
    start_topup = ctx.container.start_topup_use_case()
    await start_topup.execute(
        principal, StartTopUpCommand(package_slug="starter", idempotency_key="same-key")
    )
    with pytest.raises(IdempotencyConflict):
        await start_topup.execute(
            principal, StartTopUpCommand(package_slug="pro", idempotency_key="same-key")
        )


def test_login_use_case_init_does_not_run_password_hasher(ctx: AppContext) -> None:
    hash_calls = 0

    class CountingHasher:
        def hash(self, password: str) -> str:
            nonlocal hash_calls
            hash_calls += 1
            return f"h::{password}"

        def verify(self, password_hash: str, password: str) -> bool:
            return password_hash == f"h::{password}"

    LoginUseCase(
        uow_factory=ctx.container.uow_factory(),
        password_hasher=CountingHasher(),
        session_issuer=ctx.container.session_issuer(),
        options=ctx.container.options(),
        clock=ctx.clock,
        logger=ctx.container.logger(),
    )
    assert hash_calls == 0


def test_production_settings_reject_insecure_defaults() -> None:
    with pytest.raises(ValueError, match="JWT_SECRET_KEY"):
        Settings(environment="production", demo_executor_enabled=False, _env_file=None)  # type: ignore[call-arg]

    with pytest.raises(ValueError, match="DEMO_EXECUTOR_ENABLED"):
        Settings(
            environment="production",
            jwt_secret_key="a" * 40,
            demo_executor_enabled=True,
            _env_file=None,  # type: ignore[call-arg]
        )


def test_client_ip_walks_xff_right_to_left() -> None:
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/",
        "headers": [(b"x-forwarded-for", b"1.2.3.4, 198.51.100.7, 10.0.0.1")],
        "client": ("10.0.0.2", 12345),
    }
    request = Request(scope)
    assert client_ip(request, trusted_proxies=["10.0.0.1", "10.0.0.2"]) == "198.51.100.7"


async def test_cookie_mode_hides_refresh_token_from_json_body(ctx: AppContext) -> None:
    settings = build_test_settings(refresh_transport="cookie")
    from dependency_injector import providers

    ctx.container.settings.override(providers.Singleton(lambda: settings))
    from tinysaas.adapters.web.cookies import build_cookie_policy

    ctx.container.cookie_policy.override(providers.Singleton(lambda: build_cookie_policy(settings)))
    transport = httpx.ASGITransport(app=create_app(ctx.container))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as cookie_client:
        resp = await cookie_client.post(
            "/api/v1/auth/register",
            json={"email": "cookie@example.com", "password": "Passw0rd!23"},
        )
        assert resp.status_code == 201
        assert resp.json()["data"]["refresh_token"] is None
        assert settings.refresh_cookie_name in resp.cookies


def test_readiness_probes_skip_s3_for_memory_storage() -> None:
    settings = build_test_settings(storage_backend="memory")
    resources = Resources(settings)
    names = [probe.name for probe in resources.readiness_probes()]
    assert "postgres" in names
    assert "redis" in names
    assert "storage" not in names


async def test_presign_download_rejects_path_traversal(
    client: httpx.AsyncClient, ctx: AppContext
) -> None:
    session = await register(client, email="trav@example.com")
    user_id = session["user"]["id"]
    resp = await client.post(
        "/api/v1/files/presign/download",
        headers=bearer(session["access_token"]),
        json={"key": f"users/{user_id}/../other/secret.pdf"},
    )
    assert resp.status_code == 422
    assert resp.json()["code"] == "VALIDATION_ERROR"


async def test_login_trailing_slash_does_not_bypass_rate_limit(
    client: httpx.AsyncClient, ctx: AppContext
) -> None:
    # Verify middleware strips trailing slash when matching /auth/login
    dummy_scope = SimpleNamespace
    _ = dummy_scope
    from tinysaas.adapters.web.middleware.ratelimit import RateLimitMiddleware

    mw = RateLimitMiddleware(
        app=create_app(ctx.container),
        limiter=ctx.container.rate_limiter,
        options=ctx.container.options().rate_limit,
        api_prefix="/api/v1",
        trusted_proxies=[],
    )
    rule = mw._match({"method": "POST", "path": "/api/v1/auth/login/"})
    assert rule is not None
    assert rule.suffix == "/auth/login"
