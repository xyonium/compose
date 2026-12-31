"""In-container validating local HTTP/CONNECT proxy for SSRF defense.

Chrome is launched with --proxy-server=http://127.0.0.1:<port> and
--proxy-bypass-list=<-loopback>, forcing all HTTP/HTTPS/WS/WSS requests
through this proxy. Every destination is validated against host/port policy,
resolved via DNS once, checked so EVERY resolved IP is public, and connected
directly by IP literal to prevent DNS rebinding.
"""

from __future__ import annotations

import asyncio
import logging
from urllib.parse import urlsplit

from app.security import (
    DNSResolver,
    IPChecker,
    InvalidURLError,
    URLBlockedError,
    default_dns_resolver,
    is_public_ip,
    resolve_public_ips,
    validate_target_host,
    validate_url,
)

logger = logging.getLogger("browser_sidecar.ssrf_proxy")

MAX_HEADER_BYTES = 65_536
HEADER_READ_TIMEOUT_S = 10.0
UPSTREAM_CONNECT_TIMEOUT_S = 10.0
RELAY_BUFFER_BYTES = 65_536

_HOP_BY_HOP_HEADERS = frozenset(
    {
        "proxy-connection",
        "proxy-authorization",
        "proxy-authenticate",
        "keep-alive",
        "te",
        "trailer",
    }
)


def _http_error(status: int, reason: str, body: str) -> bytes:
    payload = body.encode("utf-8")
    return (
        f"HTTP/1.1 {status} {reason}\r\n"
        f"Content-Type: text/plain; charset=utf-8\r\n"
        f"Content-Length: {len(payload)}\r\n"
        f"Connection: close\r\n\r\n"
    ).encode("latin1") + payload


def _parse_connect_authority(target: str) -> tuple[str, int]:
    if not target or any(ch.isspace() for ch in target) or "/" in target:
        raise InvalidURLError("invalid_target", "Malformed CONNECT target")
    if target.startswith("["):
        end = target.find("]")
        if end == -1 or end + 1 >= len(target) or target[end + 1] != ":":
            raise InvalidURLError("invalid_target", "Malformed IPv6 CONNECT target")
        host = target[1:end]
        port_str = target[end + 2 :]
    else:
        if target.count(":") != 1:
            raise InvalidURLError("invalid_target", "CONNECT target must include host:port")
        host, port_str = target.rsplit(":", 1)
    try:
        port = int(port_str)
    except ValueError as exc:
        raise InvalidURLError("invalid_target", "Invalid CONNECT port") from exc
    return host, port


async def _read_http_head(reader: asyncio.StreamReader) -> tuple[bytes, bytes]:
    """Read HTTP request head up to CRLFCRLF with bounded size and timeout."""
    buf = bytearray()
    while True:
        chunk = await asyncio.wait_for(reader.read(4096), timeout=HEADER_READ_TIMEOUT_S)
        if not chunk:
            if not buf:
                return b"", b""
            raise ValueError("Incomplete HTTP headers")
        buf.extend(chunk)
        idx = buf.find(b"\r\n\r\n")
        if idx != -1:
            head = bytes(buf[:idx])
            rest = bytes(buf[idx + 4 :])
            return head, rest
        if len(buf) > MAX_HEADER_BYTES:
            raise OverflowError("HTTP headers exceed maximum size")


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while True:
            data = await reader.read(RELAY_BUFFER_BYTES)
            if not data:
                break
            writer.write(data)
            await writer.drain()
    except (ConnectionError, OSError, asyncio.CancelledError):
        pass
    finally:
        try:
            if writer.can_write_eof():
                writer.write_eof()
        except (ConnectionError, OSError):
            pass


async def _relay_bidirectional(
    client_reader: asyncio.StreamReader,
    client_writer: asyncio.StreamWriter,
    upstream_reader: asyncio.StreamReader,
    upstream_writer: asyncio.StreamWriter,
) -> None:
    t1 = asyncio.create_task(_pipe(client_reader, upstream_writer))
    t2 = asyncio.create_task(_pipe(upstream_reader, client_writer))
    try:
        await asyncio.gather(t1, t2)
    finally:
        for task in (t1, t2):
            if not task.done():
                task.cancel()


class SSRFProxy:
    """Loopback-only HTTP/CONNECT proxy enforcing strict SSRF rules."""

    def __init__(
        self,
        *,
        allowed_ports: frozenset[int] = frozenset({80, 443}),
        resolver: DNSResolver = default_dns_resolver,
        ip_checker: IPChecker = is_public_ip,
    ) -> None:
        self.allowed_ports = allowed_ports
        self._resolver = resolver
        self._ip_checker = ip_checker
        self._server: asyncio.AbstractServer | None = None
        self._port: int = 0
        self._tasks: set[asyncio.Task[None]] = set()
        self.blocked_count: int = 0

    @property
    def port(self) -> int:
        return self._port

    @property
    def url(self) -> str:
        if not self._server or not self._port:
            raise RuntimeError("SSRFProxy is not running")
        return f"http://127.0.0.1:{self._port}"

    @property
    def running(self) -> bool:
        return self._server is not None and self._server.is_serving()

    async def start(self) -> None:
        if self.running:
            return
        self._server = await asyncio.start_server(
            self._handle_client_wrapper,
            host="127.0.0.1",
            port=0,
            limit=MAX_HEADER_BYTES,
        )
        sock = self._server.sockets[0]
        self._port = int(sock.getsockname()[1])
        logger.info("SSRF validating proxy listening on 127.0.0.1:%d", self._port)

    async def stop(self) -> None:
        server = self._server
        self._server = None
        if server is not None:
            server.close()
            try:
                await server.wait_closed()
            except Exception:
                pass
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        self._port = 0

    def _handle_client_wrapper(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        task = asyncio.create_task(self._handle_client(reader, writer))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _connect_validated(self, host: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        ips = await resolve_public_ips(
            host,
            port,
            resolver=self._resolver,
            ip_checker=self._ip_checker,
        )
        last_exc: Exception | None = None
        for ip_str in ips:
            try:
                return await asyncio.wait_for(
                    asyncio.open_connection(ip_str, port),
                    timeout=UPSTREAM_CONNECT_TIMEOUT_S,
                )
            except (OSError, asyncio.TimeoutError) as exc:
                last_exc = exc
        raise OSError(f"Failed to connect to resolved upstream: {last_exc}")

    async def _handle_client(
        self,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
    ) -> None:
        upstream_writer: asyncio.StreamWriter | None = None
        try:
            try:
                head, leftover = await _read_http_head(client_reader)
            except OverflowError:
                client_writer.write(_http_error(431, "Request Header Fields Too Large", "Headers too large\n"))
                await client_writer.drain()
                return
            except (ValueError, asyncio.TimeoutError):
                client_writer.write(_http_error(400, "Bad Request", "Malformed request\n"))
                await client_writer.drain()
                return

            if not head:
                return

            lines = head.split(b"\r\n")
            try:
                request_line = lines[0].decode("latin1")
                method, target, version = request_line.split(" ", 2)
            except ValueError:
                client_writer.write(_http_error(400, "Bad Request", "Malformed request line\n"))
                await client_writer.drain()
                return

            if not version.startswith("HTTP/1."):
                client_writer.write(_http_error(400, "Bad Request", "Unsupported HTTP version\n"))
                await client_writer.drain()
                return

            if method.upper() == "CONNECT":
                upstream_writer = await self._handle_connect(target, client_reader, client_writer)
            else:
                upstream_writer = await self._handle_http(
                    method, target, version, lines[1:], leftover, client_reader, client_writer
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("Proxy connection error", exc_info=True)
        finally:
            if upstream_writer is not None:
                upstream_writer.close()
                try:
                    await upstream_writer.wait_closed()
                except Exception:
                    pass
            client_writer.close()
            try:
                await client_writer.wait_closed()
            except Exception:
                pass

    async def _handle_connect(
        self,
        target: str,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
    ) -> asyncio.StreamWriter | None:
        try:
            raw_host, port = _parse_connect_authority(target)
            host = validate_target_host(
                raw_host,
                port,
                self.allowed_ports,
                ip_checker=self._ip_checker,
            )
        except URLBlockedError:
            self.blocked_count += 1
            client_writer.write(_http_error(403, "Forbidden", "Blocked by SSRF policy\n"))
            await client_writer.drain()
            return None
        except InvalidURLError:
            client_writer.write(_http_error(400, "Bad Request", "Invalid CONNECT target\n"))
            await client_writer.drain()
            return None

        try:
            upstream_reader, upstream_writer = await self._connect_validated(host, port)
        except URLBlockedError:
            self.blocked_count += 1
            client_writer.write(_http_error(403, "Forbidden", "Blocked by SSRF policy\n"))
            await client_writer.drain()
            return None
        except OSError:
            client_writer.write(_http_error(502, "Bad Gateway", "Upstream connection failed\n"))
            await client_writer.drain()
            return None

        client_writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        await client_writer.drain()
        await _relay_bidirectional(client_reader, client_writer, upstream_reader, upstream_writer)
        return upstream_writer

    async def _handle_http(
        self,
        method: str,
        target: str,
        version: str,
        header_lines: list[bytes],
        leftover: bytes,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
    ) -> asyncio.StreamWriter | None:
        parsed_scheme = urlsplit(target).scheme.lower()
        if parsed_scheme not in ("http", "ws"):
            self.blocked_count += 1
            client_writer.write(_http_error(403, "Forbidden", "Blocked by SSRF policy\n"))
            await client_writer.drain()
            return None

        # Normalize ws:// to http:// for shared validation if ever sent directly.
        validation_target = target
        if parsed_scheme == "ws":
            validation_target = "http" + target[2:]

        try:
            validated = validate_url(
                validation_target,
                self.allowed_ports,
                ip_checker=self._ip_checker,
            )
        except URLBlockedError:
            self.blocked_count += 1
            client_writer.write(_http_error(403, "Forbidden", "Blocked by SSRF policy\n"))
            await client_writer.drain()
            return None
        except InvalidURLError:
            client_writer.write(_http_error(400, "Bad Request", "Invalid request URL\n"))
            await client_writer.drain()
            return None

        try:
            upstream_reader, upstream_writer = await self._connect_validated(
                validated.host, validated.port
            )
        except URLBlockedError:
            self.blocked_count += 1
            client_writer.write(_http_error(403, "Forbidden", "Blocked by SSRF policy\n"))
            await client_writer.drain()
            return None
        except OSError:
            client_writer.write(_http_error(502, "Bad Gateway", "Upstream connection failed\n"))
            await client_writer.drain()
            return None

        is_upgrade = False
        out_headers: list[bytes] = []
        has_host = False
        for raw_line in header_lines:
            if b":" not in raw_line:
                continue
            name, value = raw_line.split(b":", 1)
            lower_name = name.strip().lower().decode("latin1")
            if lower_name in _HOP_BY_HOP_HEADERS:
                continue
            if lower_name == "connection":
                if b"upgrade" in value.lower():
                    is_upgrade = True
                    out_headers.append(raw_line)
                continue
            if lower_name == "upgrade":
                is_upgrade = True
            if lower_name == "host":
                has_host = True
            out_headers.append(raw_line)

        if not has_host:
            default_port = 80 if validated.scheme == "http" else 443
            host_header = (
                validated.host
                if validated.port == default_port
                else f"{validated.host}:{validated.port}"
            )
            out_headers.append(f"Host: {host_header}".encode("latin1"))

        if not is_upgrade:
            # Force Connection: close to prevent cross-host reuse confusion.
            out_headers.append(b"Connection: close")

        origin_target = validated.origin_target
        upstream_head = (
            f"{method} {origin_target} {version}\r\n".encode("latin1")
            + b"\r\n".join(out_headers)
            + b"\r\n\r\n"
        )
        upstream_writer.write(upstream_head)
        if leftover:
            upstream_writer.write(leftover)
        await upstream_writer.drain()

        await _relay_bidirectional(client_reader, client_writer, upstream_reader, upstream_writer)
        return upstream_writer
