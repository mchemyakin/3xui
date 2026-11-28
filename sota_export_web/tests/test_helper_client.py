import asyncio
import json
import os
import struct

import pytest

from app.helper_client import HelperClient, HelperError, HelperUnavailable

pytestmark = pytest.mark.skipif(os.name == "nt", reason="Unix domain sockets are unavailable on Windows")


def test_uds_framing_and_response(tmp_path):
    async def scenario():
        requests = []

        async def handle(reader, writer):
            size = struct.unpack(">I", await reader.readexactly(4))[0]
            request = json.loads(await reader.readexactly(size))
            requests.append(request)
            response = json.dumps(
                {"id": request["id"], "ok": True, "result": {"status": "ok"}}
            ).encode()
            writer.write(struct.pack(">I", len(response)) + response)
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        path = tmp_path / "helper.sock"
        server = await asyncio.start_unix_server(handle, path=str(path))
        try:
            result = await HelperClient(path, timeout=1).call("system.status")
            assert result == {"status": "ok"}
            assert requests == [
                {"version": 1, "id": 1, "method": "system.status", "params": {}}
            ]
        finally:
            server.close()
            await server.wait_closed()

    asyncio.run(scenario())


def test_uds_timeout_is_sanitized(tmp_path):
    async def scenario():
        async def handle(reader, writer):
            await asyncio.sleep(0.05)
            writer.close()
            await writer.wait_closed()

        path = tmp_path / "helper.sock"
        server = await asyncio.start_unix_server(handle, path=str(path))
        try:
            with pytest.raises(HelperUnavailable) as caught:
                await HelperClient(path, timeout=0.01).call("system.status")
            assert str(path) not in str(caught.value)
            await asyncio.sleep(0.06)
        finally:
            server.close()
            await server.wait_closed()

    asyncio.run(scenario())


def test_uds_limit_and_helper_error_are_sanitized(tmp_path):
    async def scenario():
        async def oversized(reader, writer):
            await reader.readexactly(4)
            writer.write(struct.pack(">I", 1025))
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        path = tmp_path / "helper.sock"
        server = await asyncio.start_unix_server(oversized, path=str(path))
        try:
            with pytest.raises(HelperError) as caught:
                await HelperClient(path, timeout=1, max_response_bytes=1024).call("system.status")
            assert caught.value.code == "protocol_error"
        finally:
            server.close()
            await server.wait_closed()

        async def stale(reader, writer):
            size = struct.unpack(">I", await reader.readexactly(4))[0]
            request = json.loads(await reader.readexactly(size))
            response = json.dumps({
                "id": request["id"],
                "ok": False,
                "error": {"code": "stale_conflict", "message": "private detail"},
            }).encode()
            writer.write(struct.pack(">I", len(response)) + response)
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        server = await asyncio.start_unix_server(stale, path=str(path))
        try:
            with pytest.raises(HelperError) as caught:
                await HelperClient(path, timeout=1).call("generation.apply")
            assert caught.value.code == "stale_conflict"
            assert "private detail" not in str(caught.value)
        finally:
            server.close()
            await server.wait_closed()

    asyncio.run(scenario())
