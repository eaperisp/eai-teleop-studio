"""Exercise signaling error handling without opening cameras or CAN devices."""
import ast
import asyncio
import errno
import json
from pathlib import Path
from types import SimpleNamespace
import traceback
import unittest
from unittest.mock import AsyncMock, Mock

from aiohttp import web


SOURCE = Path(__file__).resolve().parents[1] / "src/teleimager/image_server.py"
tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
publisher = next(node for node in tree.body if isinstance(node, ast.ClassDef)
                 and node.name == "WebRTC_PublisherThread")
offer_method = next(node for node in publisher.body if isinstance(node, ast.AsyncFunctionDef)
                    and node.name == "_offer")


class SignalingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.pc = object()
        self.factory = Mock(return_value=self.pc)
        namespace = dict(web=web, asyncio=asyncio, errno=errno, traceback=traceback,
                         RTCPeerConnection=self.factory, RTCConfiguration=dict, logger_mp=Mock())
        exec(compile(ast.Module(body=[offer_method], type_ignores=[]), str(SOURCE), "exec"), namespace)
        self.offer = namespace["_offer"]
        self.server = SimpleNamespace(_pcs=set(), _port=60001,
                                      _create_answer=AsyncMock(), _cleanup_pc=AsyncMock())
        self.request = SimpleNamespace(json=AsyncMock(return_value={"type": "offer", "sdp": "v=0\r\n"}))

    async def test_success_returns_answer(self):
        answer = web.json_response({"type": "answer", "sdp": "v=0"})
        self.server._create_answer.return_value = answer
        self.assertIs(await self.offer(self.server, self.request), answer)
        self.factory.assert_called_once_with({"iceServers": []})
        self.server._cleanup_pc.assert_not_called()

    async def test_invalid_json_is_400_without_peer(self):
        self.request.json.side_effect = ValueError("bad JSON")
        response = await self.offer(self.server, self.request)
        self.assertEqual(response.status, 400)
        self.factory.assert_not_called()

    async def test_invalid_offer_is_400_without_peer(self):
        for payload in [None, [], {}, {"type": "answer", "sdp": "x"}, {"type": "offer", "sdp": 42}]:
            self.request.json.return_value = payload
            response = await self.offer(self.server, self.request)
            self.assertEqual(response.status, 400)
        self.factory.assert_not_called()

    async def test_missing_mdns_route_is_503_and_closes_peer(self):
        self.server._create_answer.side_effect = OSError(errno.ENODEV, "No such device")
        response = await self.offer(self.server, self.request)
        self.assertEqual(response.status, 503)
        self.assertIn("224.0.0.251", json.loads(response.text)["error"])
        self.assertEqual(response.content_type, "application/json")
        self.server._cleanup_pc.assert_awaited_once_with(self.pc)

    async def test_negotiation_failure_is_json_and_closes_peer(self):
        self.server._create_answer.side_effect = ValueError("private SDP details")
        response = await self.offer(self.server, self.request)
        self.assertEqual(response.status, 500)
        self.assertNotIn("private SDP", response.text)
        self.server._cleanup_pc.assert_awaited_once_with(self.pc)

    async def test_timeout_is_504_and_closes_peer(self):
        self.server._create_answer.side_effect = asyncio.TimeoutError()
        response = await self.offer(self.server, self.request)
        self.assertEqual(response.status, 504)
        self.server._cleanup_pc.assert_awaited_once_with(self.pc)

    async def test_cancellation_closes_peer(self):
        self.server._create_answer.side_effect = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await self.offer(self.server, self.request)
        self.server._cleanup_pc.assert_awaited_once_with(self.pc)


if __name__ == "__main__":
    unittest.main()
