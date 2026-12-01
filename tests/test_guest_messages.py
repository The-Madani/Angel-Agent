"""Guest transport and context isolation without Telegram or model access."""

from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from pyrogram.enums import ChatType

import config
import guest
from guest import GUEST_HELP, GUEST_TOOL_NAMES, GuestMessages


def message(query_id: str, text: str, *, chat_id: int = 11):
    return NS(
        guest_query_id=query_id,
        from_user=NS(id=100, is_bot=False, is_self=False),
        chat=NS(id=chat_id, type=ChatType.PRIVATE),
        service=None,
        sender_chat=None,
        text=text,
        caption=None,
        reply_to_message=None,
    )


class GuestMessageTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        override = patch.object(config, "MESSAGE_DEBOUNCE_SECONDS", 0)
        override.start()
        self.addCleanup(override.stop)
        self.client = NS(
            answer_guest_query=AsyncMock(return_value=NS(inline_message_id="guest")),
            send_message=AsyncMock(),
        )
        self.requests = []
        self.quote = AsyncMock(return_value=("", "", []))
        self.router = NS(stream=self.stream)
        self.handler = GuestMessages(
            self.router,
            "Angel_AIagent_bot",
            quote=self.quote,
            rate_check=lambda _: (True, False),
            maintenance=lambda: False,
        )
        self.addAsyncCleanup(self.handler.cancel_pending)

    async def stream(self, messages, **kwargs):
        self.requests.append((messages, kwargs))
        yield "content", "جواب مهمان"

    async def finish(self) -> None:
        tasks = list(self.handler._tasks.values())
        if tasks:
            await asyncio.wait_for(asyncio.gather(*tasks), timeout=2)

    async def test_answer_uses_guest_transport_and_strips_mention(self) -> None:
        await self.handler.on_message(
            self.client, message("101", "@Angel_AIagent_bot سلام")
        )
        await self.finish()
        self.assertEqual(self.requests[0][0][-1]["content"], "سلام")
        call = self.client.answer_guest_query.call_args
        self.assertEqual(call.args, ("101",))
        self.assertEqual(call.kwargs["result"].input_message_content.message_text, "جواب مهمان")
        self.client.send_message.assert_not_awaited()
        self.assertEqual(self.handler._queues, {})
        self.assertEqual(self.handler._tasks, {})

    async def test_empty_mention_gets_immediate_reply_without_model(self) -> None:
        await self.handler.on_message(
            self.client, message("102", "@Angel_AIagent_bot")
        )
        call = self.client.answer_guest_query.call_args
        self.assertEqual(call.kwargs["result"].input_message_content.message_text, GUEST_HELP)
        self.assertEqual(self.requests, [])
        self.quote.assert_not_awaited()

    async def test_duplicate_query_is_answered_once(self) -> None:
        incoming = message("103", "سؤال")
        await self.handler.on_message(self.client, incoming)
        await self.handler.on_message(self.client, incoming)
        await self.finish()
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.client.answer_guest_query.await_count, 1)

    async def test_quoted_message_and_images_are_used_as_request_context(self) -> None:
        image = {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AA=="}}
        quoted = NS(id=5)
        self.quote.return_value = ("پیام", "متن مورد سؤال", [image])
        incoming = message("104", "این حرف درسته؟")
        incoming.reply_to_message = quoted
        await self.handler.on_message(self.client, incoming)
        await self.finish()
        content = self.requests[0][0][-1]["content"]
        self.assertIn("متن مورد سؤال", content[0]["text"])
        self.assertEqual(content[1], image)
        self.quote.assert_awaited_once_with(self.client, quoted)

    async def test_each_queued_query_gets_its_own_answer_in_order(self) -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_stream(messages, **kwargs):
            if messages[-1]["content"] == "اول":
                started.set()
                await release.wait()
            yield "content", messages[-1]["content"]

        self.router.stream = slow_stream
        await self.handler.on_message(self.client, message("105", "اول"))
        await asyncio.wait_for(started.wait(), timeout=1)
        await self.handler.on_message(self.client, message("106", "دوم"))
        self.assertEqual(len(self.handler._tasks), 1)
        release.set()
        await self.finish()
        calls = self.client.answer_guest_query.call_args_list
        self.assertEqual([call.args[0] for call in calls], ["105", "106"])
        self.assertEqual(
            [call.kwargs["result"].input_message_content.message_text for call in calls],
            ["اول", "دوم"],
        )

    async def test_private_memory_tools_cannot_be_executed(self) -> None:
        async def tool_stream(messages, **kwargs):
            if messages[-1]["role"] == "tool":
                self.assertIn("مجاز نیست", messages[-1]["content"])
                yield "content", "حافظهٔ خصوصی در دسترس نیست."
            else:
                self.assertTrue(all(
                    schema["function"]["name"] in GUEST_TOOL_NAMES
                    for schema in (kwargs.get("tools") or [])
                ))
                yield "tool_calls", [{
                    "id": "memory",
                    "function": {"name": "search_history", "arguments": '{"query":"راز"}'},
                }]

        self.router.stream = tool_stream
        with patch.object(config, "TOOLS_ENABLED", True):
            with patch("guest.tools.call", new_callable=AsyncMock) as tool:
                await self.handler.on_message(self.client, message("107", "حافظه"))
                await self.finish()
                tool.assert_not_awaited()

    async def test_guest_send_failure_never_falls_back_to_private_send(self) -> None:
        self.client.answer_guest_query.side_effect = RuntimeError("expired")
        with self.assertLogs("guest", level="WARNING"):
            await self.handler.on_message(self.client, message("108", ""))
        self.client.send_message.assert_not_awaited()

    async def test_timeout_is_reported_without_blocking_the_next_query(self) -> None:
        async def stalled_stream(messages, **kwargs):
            await asyncio.Event().wait()
            yield "content", "unused"

        self.router.stream = stalled_stream
        with patch.object(guest, "GUEST_RESPONSE_TIMEOUT", 0.01):
            with self.assertLogs("guest", level="WARNING"):
                await self.handler.on_message(self.client, message("109", "صبر"))
                await self.finish()
        self.router.stream = self.stream
        await self.handler.on_message(self.client, message("110", "سؤال بعدی"))
        await self.finish()
        self.assertEqual(self.client.answer_guest_query.await_count, 2)


if __name__ == "__main__":
    unittest.main()
