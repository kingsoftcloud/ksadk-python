"""Bearer-token MCP egress with DNS pinning and an immutable origin."""

import asyncio
import ipaddress
import os
import socket
import ssl
from contextlib import asynccontextmanager

# ## 为什么是双库导入
#
# `mcp` **2.3.0** 换了 HTTP 底座：`httpx` → **`httpx2`**，
# `httpcore` → **`httpcore2`**（两个都是独立包，不是子类关系）。
#
# 本模块的安全保证（DNS pinning / origin 不可变 / 禁重定向）依赖
# `AsyncNetworkBackend` + `AsyncConnectionPool` 这两个**内部 API**——
# 必须和 `mcp` 用的是**同一套**，否则 `transport=` 传进
# `httpx2.AsyncClient` 会直接类型不匹配。
#
# `httpx2` / `httpcore2` 与旧版签名逐字兼容（`connect_tcp`、
# `AsyncConnectionPool.__init__` 实测一致），所以只需换导入。
from ksadk._mcp_compat import httpx_module

from ._concurrency import ConcurrentReads, timed

_tls_reads = ConcurrentReads()

httpx = httpx_module()
if httpx.__name__ == "httpx2":
    import httpcore2 as httpcore
else:
    import httpcore  # type: ignore[no-redef]


class MCPNetworkBackend(httpcore.AsyncNetworkBackend):
    def __init__(self, *, allow_loopback=False, delegate=None):
        self.allow_loopback = allow_loopback
        self.delegate = delegate or httpcore.AnyIOBackend()

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        records = await asyncio.wait_for(
            asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM),
            timeout=timeout or 10,
        )
        addresses = list(dict.fromkeys(str(record[4][0]) for record in records))
        if not addresses or any(
            not (
                ipaddress.ip_address(ip).is_global
                or self.allow_loopback
                and ipaddress.ip_address(ip).is_loopback
            )
            for ip in addresses
        ):
            raise httpcore.ConnectError("MCP_NON_PUBLIC_ENDPOINT")
        return await self.delegate.connect_tcp(
            addresses[0],
            port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )

    async def connect_unix_socket(self, *args, **kwargs):
        raise httpcore.ConnectError("MCP_NON_PUBLIC_ENDPOINT")

    async def sleep(self, seconds):
        await asyncio.sleep(seconds)


class MCPTransport(httpx.AsyncHTTPTransport):
    def __init__(self, resource, *, allow_loopback=False, _tls=None):
        self.resource = httpx.URL(resource)
        local = allow_loopback and self.resource.host in {"localhost", "127.0.0.1", "::1"}
        if (
            (self.resource.scheme != "https" and not (local and self.resource.scheme == "http"))
            or self.resource.userinfo
            or self.resource.fragment
        ):
            raise httpx.ConnectError("MCP_UNTRUSTED_ENDPOINT")
        # HTTPX would otherwise load another CA bundle for the pool replaced below.
        tls = _tls if _tls is not None else ssl.create_default_context()
        super().__init__(verify=tls, trust_env=False, retries=0)
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=tls,
            max_connections=4,
            # This pool is created and closed inside a single authorized
            # session. Keep spare sockets for sequential POSTs alongside SSE.
            max_keepalive_connections=2,
            keepalive_expiry=5.0,
            retries=0,
            network_backend=MCPNetworkBackend(allow_loopback=local),
        )

    async def handle_async_request(self, request):
        if request.url != self.resource:
            raise httpx.ConnectError("MCP_ENDPOINT_CHANGED")
        with timed("mcp_http_headers"):
            response = await super().handle_async_request(request)
        if 300 <= response.status_code < 400:
            try:
                observer = request.extensions.get("ksadk.mcp.redirect_observer")
                if observer:
                    await observer(response)
            finally:
                await response.aclose()
            raise httpx.ConnectError("MCP_REDIRECT_NOT_ALLOWED")
        # MCP owns streaming read limits; never buffer the long-lived SSE body.
        return response


def http_client_factory(credential):
    resource = credential["resource"]
    # Only the authenticated Broker may enable loopback in the local lab.
    allow_loopback = credential.get("allow_loopback") is True

    @asynccontextmanager
    async def factory(headers=None, timeout=None, auth=None):
        # CA loading can block the entire event loop. Share only overlapping
        # loads of the same system trust store, never a client or an auth header.
        trust = (os.getenv("SSL_CERT_FILE"), os.getenv("SSL_CERT_DIR"))
        with timed("tls_context"):
            tls = await _tls_reads.read(
                trust, lambda: asyncio.to_thread(ssl.create_default_context)
            )
        transport = MCPTransport(resource, allow_loopback=allow_loopback, _tls=tls)
        async with httpx.AsyncClient(
            headers=headers,
            timeout=timeout,
            auth=auth,
            follow_redirects=False,
            trust_env=False,
            transport=transport,
        ) as client:
            yield client

    return factory
