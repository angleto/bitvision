"""MCP server settings: the one place configuration is read.

Every module reads :func:`get_settings`; nothing reads the environment
itself. :func:`configuration_faults` lists what makes a configuration
unsafe to serve, and the HTTP entry point refuses to start while the
list is not empty, naming every fault at once.
"""

from __future__ import annotations

import ipaddress
from functools import lru_cache
from urllib.parse import urlsplit

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="BVP_MCP_",
        env_file=(".env", "../.env"),
        extra="ignore",
    )

    # The phoenix backend every tool call goes to. In the cluster, the
    # backend's Service, never the public ingress.
    backend_base_url: str = Field(default="http://localhost:8000")

    # --- stdio transport only ---
    # The credential the local process presents to the backend: an
    # assistant's secret or access token, or a person's token in dev.
    # The HTTP transport ignores both and forwards the caller's bearer.
    agent_token: str | None = Field(default=None)
    user_token: str = Field(default="")

    # --- HTTP transport ---
    # This server's public URL: the RFC 8707 resource the access tokens
    # are issued for, and the ``resource`` of its RFC 9728 metadata.
    # Must equal the backend's ``BVP_MCP_PUBLIC_URL``.
    public_url: str = Field(default="http://localhost:8080/mcp")
    # The OAuth authorization server's issuer: the backend's public
    # root (ADR 0024). Must equal the backend's ``BVP_OAUTH_ISSUER``.
    authorization_server: str = Field(default="http://localhost:8000")
    http_host: str = Field(default="0.0.0.0")
    http_port: int = Field(default=8080, ge=1, le=65535)
    http_log_level: str = Field(default="info")
    # Peers whose X-Forwarded-For and X-Forwarded-Proto are believed:
    # comma-separated addresses or CIDR networks. Production is the
    # ingress controller's pod network. Anything else is ignored, so a
    # client cannot choose its own address for the rate limit and the
    # audit trail.
    trusted_proxies: str = Field(default="127.0.0.1")

    # How long a resolved bearer is trusted without asking the backend
    # again. It bounds how late a revocation or a permission change is
    # seen by the tool list (the backend checks every tool call itself).
    principal_cache_ttl_seconds: float = Field(default=30.0, ge=0, le=300)
    # How long an unknown bearer is remembered as unknown, so a client
    # retrying with a dead token costs the backend one lookup per window.
    principal_cache_negative_ttl_seconds: float = Field(default=10.0, ge=0, le=300)
    # Bound on cached bearers; the least recently used is evicted.
    principal_cache_max_entries: int = Field(default=4096, ge=1)
    backend_timeout_seconds: float = Field(default=30.0, gt=0)
    # Lookups made to authenticate a request answer faster or the
    # request is refused with 503: the caller retries, a hung backend
    # does not hold the connection.
    backend_auth_timeout_seconds: float = Field(default=5.0, gt=0)

    rate_limit_per_token: int = Field(default=50, ge=1)
    rate_limit_per_ip: int = Field(default=200, ge=1)
    rate_limit_window_seconds: float = Field(default=1.0, gt=0)


def _url_fault(name: str, value: str) -> str | None:
    """A public URL must be absolute and https, or http on loopback."""
    parts = urlsplit(value)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        return f"{name}={value!r} is not an absolute http(s) URL"
    if parts.scheme == "https":
        return None
    host = parts.hostname
    loopback = host == "localhost"
    if not loopback:
        try:
            loopback = ipaddress.ip_address(host).is_loopback
        except ValueError:
            loopback = False
    if not loopback:
        return f"{name}={value!r} must be https outside loopback"
    return None


def configuration_faults(settings: Settings) -> list[str]:
    """Every reason ``settings`` is unsafe to serve over HTTP."""
    faults = [
        fault
        for fault in (
            _url_fault("BVP_MCP_PUBLIC_URL", settings.public_url),
            _url_fault("BVP_MCP_AUTHORIZATION_SERVER", settings.authorization_server),
        )
        if fault is not None
    ]
    backend = urlsplit(settings.backend_base_url)
    if backend.scheme not in {"http", "https"} or not backend.hostname:
        faults.append(
            f"BVP_MCP_BACKEND_BASE_URL={settings.backend_base_url!r} is not an absolute URL"
        )
    for entry in (e.strip() for e in settings.trusted_proxies.split(",")):
        if not entry:
            continue
        if entry == "*":
            faults.append(
                "BVP_MCP_TRUSTED_PROXIES must name the proxies; '*' lets every client "
                "choose its own address"
            )
            continue
        try:
            ipaddress.ip_network(entry, strict=False)
        except ValueError:
            faults.append(f"BVP_MCP_TRUSTED_PROXIES entry {entry!r} is not an address or network")
    if settings.agent_token or settings.user_token:
        faults.append(
            "BVP_MCP_AGENT_TOKEN / BVP_MCP_USER_TOKEN are for the stdio transport; over HTTP "
            "every request carries its own bearer, and a configured one would never be used"
        )
    return faults


@lru_cache
def get_settings() -> Settings:
    return Settings()


__all__ = ["Settings", "configuration_faults", "get_settings"]
