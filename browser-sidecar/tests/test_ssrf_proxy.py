import asyncio
import ipaddress
import socket
import pytest

from app.ssrf_proxy import SSRFProxy


async def _start_echo_server():
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            first_line = head.split(b"\r\n", 1)[0].decode("latin1")
            if first_line.startswith("GET /echo"):
                body = b"hello-from-upstream"
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Length: "
                    + str(len(body)).encode()
                    + b"\r\nConnection: close\r\n\r\n"
                    + body
                )
                await writer.drain()
            elif first_line.startswith("CONNECT-ECHO"):
                writer.write(b"ECHO:" + first_line.encode("latin1") + b"\r\n")
                await writer.drain()
            else:
                data = await reader.read(1024)
                writer.write(b"RAW:" + head + data)
                await writer.drain()
        except Exception:
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    return server, port


async def _send_raw_to_proxy(proxy_port: int, payload: bytes) -> bytes:
    reader, writer = await asyncio.open_connection("127.0.0.1", proxy_port)
    writer.write(payload)
    await writer.drain()
    data = await asyncio.wait_for(reader.read(4096), timeout=3.0)
    writer.close()
    await writer.wait_closed()
    return data


def test_proxy_blocks_private_dns_and_single_label_hosts():
    async def run():
        async def fake_resolver(host: str, port: int) -> list[str]:
            if host == "rebind.example.com":
                return ["93.184.216.34", "127.0.0.1"]  # mixed public + private
            if host == "meta.example.com":
                return ["169.254.169.254"]
            return ["93.184.216.34"]

        proxy = SSRFProxy(
            allowed_ports=frozenset({80, 443}),
            resolver=fake_resolver,
        )
        await proxy.start()
        try:
            # HTTP to single-label host
            resp = await _send_raw_to_proxy(
                proxy.port,
                b"GET http://redis/ HTTP/1.1\r\nHost: redis\r\n\r\n",
            )
            assert b"403 Forbidden" in resp

            # HTTP to DNS returning mixed public + loopback (must reject!)
            resp = await _send_raw_to_proxy(
                proxy.port,
                b"GET http://rebind.example.com/ HTTP/1.1\r\nHost: rebind.example.com\r\n\r\n",
            )
            assert b"403 Forbidden" in resp

            # CONNECT to metadata IP
            resp = await _send_raw_to_proxy(
                proxy.port,
                b"CONNECT 169.254.169.254:443 HTTP/1.1\r\nHost: 169.254.169.254:443\r\n\r\n",
            )
            assert b"403 Forbidden" in resp

            # CONNECT to hostname resolving to metadata IP
            resp = await _send_raw_to_proxy(
                proxy.port,
                b"CONNECT meta.example.com:443 HTTP/1.1\r\nHost: meta.example.com:443\r\n\r\n",
            )
            assert b"403 Forbidden" in resp

            # Disallowed port
            resp = await _send_raw_to_proxy(
                proxy.port,
                b"CONNECT example.com:22 HTTP/1.1\r\nHost: example.com:22\r\n\r\n",
            )
            assert b"403 Forbidden" in resp

            # Non-http scheme
            resp = await _send_raw_to_proxy(
                proxy.port,
                b"GET ftp://example.com/a HTTP/1.1\r\nHost: example.com\r\n\r\n",
            )
            assert b"403 Forbidden" in resp

            # Credentials in URL
            resp = await _send_raw_to_proxy(
                proxy.port,
                b"GET http://u:p@example.com/ HTTP/1.1\r\nHost: example.com\r\n\r\n",
            )
            assert b"403 Forbidden" in resp

            assert proxy.blocked_count >= 7
        finally:
            await proxy.stop()

    asyncio.run(run())


def test_proxy_forwards_http_and_connect_to_validated_ip():
    async def run():
        echo, echo_port = await _start_echo_server()
        resolved_calls: list[tuple[str, int]] = []

        async def test_resolver(host: str, port: int) -> list[str]:
            resolved_calls.append((host, port))
            if host == "allowed.example.test":
                return ["127.0.0.1"]
            return ["127.0.0.1"]

        # Only allow loopback in this unit test via injected ip_checker (no env var bypass)
        def test_ip_checker(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
            return str(ip) == "127.0.0.1"

        proxy = SSRFProxy(
            allowed_ports=frozenset({echo_port}),
            resolver=test_resolver,
            ip_checker=test_ip_checker,
        )
        await proxy.start()
        try:
            # HTTP forward
            resp = await _send_raw_to_proxy(
                proxy.port,
                f"GET http://allowed.example.test:{echo_port}/echo HTTP/1.1\r\n"
                f"Host: allowed.example.test:{echo_port}\r\n"
                f"Proxy-Connection: keep-alive\r\n\r\n".encode(),
            )
            assert b"200 OK" in resp
            assert b"hello-from-upstream" in resp
            assert ("allowed.example.test", echo_port) in resolved_calls

            # CONNECT tunnel
            reader, writer = await asyncio.open_connection("127.0.0.1", proxy.port)
            writer.write(
                f"CONNECT allowed.example.test:{echo_port} HTTP/1.1\r\n"
                f"Host: allowed.example.test:{echo_port}\r\n\r\n".encode()
            )
            await writer.drain()
            status_line = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=3.0)
            assert b"200 Connection Established" in status_line

            writer.write(b"GET /echo HTTP/1.1\r\nHost: allowed.example.test\r\n\r\n")
            await writer.drain()
            tunneled = await asyncio.wait_for(reader.read(4096), timeout=3.0)
            assert b"hello-from-upstream" in tunneled
            writer.close()
            await writer.wait_closed()
        finally:
            await proxy.stop()
            echo.close()
            await echo.wait_closed()

    asyncio.run(run())


def test_proxy_rejects_oversized_and_malformed_requests():
    async def run():
        proxy = SSRFProxy(allowed_ports=frozenset({80, 443}))
        await proxy.start()
        try:
            resp = await _send_raw_to_proxy(proxy.port, b"BADLINE\r\n\r\n")
            assert b"400 Bad Request" in resp

            huge = b"GET http://example.com/ HTTP/1.1\r\nX-Big: " + b"a" * 70000 + b"\r\n\r\n"
            resp = await _send_raw_to_proxy(proxy.port, huge)
            assert b"400" in resp or b"431" in resp or resp == b""
        finally:
            await proxy.stop()

    asyncio.run(run())
