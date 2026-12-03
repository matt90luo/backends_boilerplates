"""HTTP reverse proxy executor for registered ``upstream_url`` services."""

from __future__ import annotations

import ipaddress
import socket
import time
from collections.abc import Mapping
from urllib.parse import urlparse

import httpx

from tinysaas.application.ports.external import ExecutionResult
from tinysaas.domain.catalog.service import Service

_HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "transfer-encoding",
    "upgrade",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "content-length",
    "host",
    "authorization",
    "x-api-key",
    "cookie",
    "set-cookie",
}

DEFAULT_MAX_RESPONSE_BYTES = 10 * 1024 * 1024


def _is_forbidden_ip(raw_ip: str) -> bool:
    addr = ipaddress.ip_address(raw_ip)
    return (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    )


def _check_upstream_host(url: str) -> str | None:
    parsed = urlparse(url)
    host = parsed.hostname
    if not host:
        return "无效的 upstream_url 主机名"
    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80))
    except socket.gaierror:
        return f"无法解析上游主机 {host}"
    for info in infos:
        sockaddr = info[4]
        if sockaddr and _is_forbidden_ip(str(sockaddr[0])):
            return "禁止访问内网或保留地址的上游服务"
    return None


class HttpProxyServiceExecutor:
    """Forwards the request body to the upstream and maps failures."""

    def __init__(
        self,
        *,
        http_client: httpx.AsyncClient,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
        allow_private_ips: bool = True,
    ) -> None:
        self._client = http_client
        self._max_response_bytes = max_response_bytes
        self._allow_private_ips = allow_private_ips

    async def execute(
        self,
        *,
        service: Service,
        payload: bytes,
        content_type: str,
        headers: Mapping[str, str],
    ) -> ExecutionResult:
        if not service.upstream_url:
            return ExecutionResult(
                ok=False,
                status_code=None,
                body=b"",
                content_type="application/json",
                latency_ms=0,
                error_code="SERVICE_HANDLER_MISSING",
                error_message="该服务没有配置 upstream_url",
            )
        if not self._allow_private_ips:
            blocked = _check_upstream_host(service.upstream_url)
            if blocked is not None:
                return ExecutionResult(
                    ok=False,
                    status_code=None,
                    body=b"",
                    content_type="application/json",
                    latency_ms=0,
                    error_code="UPSTREAM_FAILED",
                    error_message=blocked,
                )
        forwarded = {
            key: value
            for key, value in headers.items()
            if key.lower() not in _HOP_BY_HOP and key.lower() != "content-type"
        }
        forwarded["Content-Type"] = content_type
        forwarded["X-Service-Slug"] = service.slug
        started = time.perf_counter()
        try:
            async with self._client.stream(
                "POST",
                service.upstream_url,
                content=payload,
                headers=forwarded,
                timeout=float(service.timeout_secs),
            ) as response:
                chunks: list[bytes] = []
                total = 0
                async for chunk in response.aiter_bytes():
                    total += len(chunk)
                    if total > self._max_response_bytes:
                        return ExecutionResult(
                            ok=False,
                            status_code=502,
                            body=b"",
                            content_type="application/json",
                            latency_ms=_ms(started),
                            error_code="UPSTREAM_FAILED",
                            error_message="上游响应体超过大小限制",
                        )
                    chunks.append(chunk)
                body = b"".join(chunks)
                status_code = response.status_code
                content_type_out = response.headers.get("content-type", "application/json")
                resp_headers = {
                    key: value
                    for key, value in response.headers.items()
                    if key.lower() not in _HOP_BY_HOP
                }
        except httpx.TimeoutException:
            return ExecutionResult(
                ok=False,
                status_code=504,
                body=b"",
                content_type="application/json",
                latency_ms=_ms(started),
                error_code="UPSTREAM_TIMEOUT",
                error_message=f"上游 {service.slug} 超时",
            )
        except httpx.HTTPError as error:
            return ExecutionResult(
                ok=False,
                status_code=None,
                body=b"",
                content_type="application/json",
                latency_ms=_ms(started),
                error_code="UPSTREAM_FAILED",
                error_message=str(error),
            )

        ok = 200 <= status_code < 300
        return ExecutionResult(
            ok=ok,
            status_code=status_code,
            body=body,
            content_type=content_type_out,
            latency_ms=_ms(started),
            error_code=None if ok else "UPSTREAM_FAILED",
            error_message=None if ok else body.decode("utf-8", errors="replace")[:200],
            headers=resp_headers,
        )


def _ms(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)
