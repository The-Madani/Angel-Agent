"""Per-chat message batching, ordering, and worker isolation."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

import config
import tools
from handlers import BotHandlers
from memory import Memory
from pyrogram.enums import ChatType


def incoming(chat_id: int, message_id: int, text: str):
    async def reply(text: str, **kwargs) -> SentMessage:
        return SentMessage(text)

    return NS(
        id=message_id,
        chat=NS(id=chat_id, type=ChatType.PRIVATE),
        from_user=NS(id=chat_id, is_bot=False, is_self=False),
        outgoing=False,
        service=None,
        sender_chat=None,
        via_bot=None,
        text=text,
        caption=None,
        document=None,
        photo=None,
        voice=None,
        audio=None,
        reply_to_message=None,
        reply=reply,
    )


class SentMessage:
    def __init__(self, text: str) -> None:
        self.text = text

    async def edit_text(self, text: str, **kwargs) -> None:
        self.text = text

    async def delete(self) -> None:
        pass


class Client:
    async def send_message(self, chat_id: int, text: str, **kwargs) -> SentMessage:
        return SentMessage(text)

    async def send_chat_action(self, *args, **kwargs) -> None:
        pass


class MessageQueueTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.memory = Memory(str(Path(self.tmp.name) / "history.db"))
        self.addCleanup(self.memory.close)
        tools.set_memory(self.memory)
        self.addCleanup(tools.set_memory, None)
        self.overrides = patch.multiple(
            config,
            MESSAGE_DEBOUNCE_SECONDS=0.02,
            MESSAGE_BATCH_MAX_MESSAGES=8,
            MESSAGE_BATCH_MAX_CHARS=12_000,
        )
        self.overrides.start()
        self.addCleanup(self.overrides.stop)
        self.client = Client()
        self.requests: list[str] = []
        self.router = NS(transcribe=None, stream=self.stream)
        self.handler = BotHandlers(
            self.client, self.memory, self.router, NS(schedule=lambda *_: None), NS(), "bot"
        )

    async def asyncTearDown(self) -> None:
        await self.handler._cancel_all()

    async def stream(self, messages, **kwargs):
        self.requests.append(str(messages[-1]["content"]))
        yield "content", "جواب"

    async def send(self, chat_id: int, message_id: int, text: str) -> None:
        await self.handler.on_private_message(
            self.client, incoming(chat_id, message_id, text)
        )

    async def finish_chat(self, chat_id: int = 11) -> None:
        task = self.handler._tasks[chat_id]
        await asyncio.wait_for(task, timeout=2)

    async def test_quick_messages_are_preserved_in_one_batched_turn(self) -> None:
        await self.send(11, 1, "بخش اول")
        await self.send(11, 2, "بخش دوم")
        await self.send(11, 3, "بخش سوم")

        await self.finish_chat()

        self.assertEqual(self.requests, ["بخش اول\n\nبخش دوم\n\nبخش سوم"])
        context = self.memory.get_context(11, 10_000)[1]
        self.assertEqual(
            [(item["role"], item["content"]) for item in context],
            [("user", "بخش اول\n\nبخش دوم\n\nبخش سوم"), ("assistant", "جواب")],
        )

    async def test_message_during_answer_waits_for_the_previous_turn(self) -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        async def blocked_stream(messages, **kwargs):
            text = str(messages[-1]["content"])
            self.requests.append(text)
            if text == "اول":
                started.set()
                await release.wait()
            yield "content", f"پاسخ {text}"

        self.router.stream = blocked_stream
        await self.send(11, 1, "اول")
        worker = self.handler._tasks[11]
        await asyncio.wait_for(started.wait(), timeout=1)

        await self.send(11, 2, "دوم")
        self.assertIs(self.handler._tasks[11], worker)
        self.assertFalse(worker.done())

        release.set()
        await asyncio.wait_for(worker, timeout=2)

        self.assertEqual(self.requests, ["اول", "دوم"])
        context = self.memory.get_context(11, 10_000)[1]
        self.assertEqual(
            [item["role"] for item in context],
            ["user", "assistant", "user", "assistant"],
        )
        self.assertEqual(
            [item["content"] for item in context],
            ["اول", "پاسخ اول", "دوم", "پاسخ دوم"],
        )

    async def test_slow_chat_does_not_block_another_chat(self) -> None:
        first_started = asyncio.Event()
        second_finished = asyncio.Event()
        release_first = asyncio.Event()

        async def independent_stream(messages, **kwargs):
            text = str(messages[-1]["content"])
            self.requests.append(text)
            if text == "کند":
                first_started.set()
                await release_first.wait()
            else:
                second_finished.set()
            yield "content", "جواب"

        self.router.stream = independent_stream
        await self.send(11, 1, "کند")
        await asyncio.wait_for(first_started.wait(), timeout=1)
        await self.send(22, 2, "سریع")

        await asyncio.wait_for(second_finished.wait(), timeout=1)
        await self.finish_chat(22)
        self.assertEqual(self.memory.count(22), 2)
        self.assertFalse(self.handler._tasks[11].done())

        release_first.set()
        await asyncio.wait_for(self.handler._tasks[11], timeout=2)
        self.assertIn("کند", self.requests)
        self.assertIn("سریع", self.requests)

    async def test_reset_cancels_active_answer_and_discards_older_queued_messages(self) -> None:
        started = asyncio.Event()

        async def blocked_stream(messages, **kwargs):
            text = str(messages[-1]["content"])
            self.requests.append(text)
            started.set()
            await asyncio.Event().wait()
            yield "content", "هرگز به اینجا نمی‌رسد"

        self.router.stream = blocked_stream
        await self.send(11, 1, "پاسخ طولانی")
        await asyncio.wait_for(started.wait(), timeout=1)
        await self.send(11, 2, "این پیام پیش از بازنشانی است")

        await self.handler.on_private_message(self.client, incoming(11, 3, "/reset"))

        self.assertEqual(self.memory.count(11), 0)
        self.router.stream = self.stream
        await self.send(11, 4, "پیام تازه")
        await self.finish_chat()

        self.assertEqual(self.requests, ["پاسخ طولانی", "پیام تازه"])
        self.assertEqual(
            [item["content"] for item in self.memory.get_context(11, 10_000)[1]],
            ["پیام تازه", "جواب"],
        )

    async def test_message_limit_keeps_excess_text_in_the_next_ordered_batch(self) -> None:
        with patch.object(config, "MESSAGE_BATCH_MAX_MESSAGES", 2):
            await self.send(11, 1, "اول")
            await self.send(11, 2, "دوم")
            await self.send(11, 3, "سوم")
            await self.finish_chat()

        self.assertEqual(self.requests, ["اول\n\nدوم", "سوم"])
        self.assertEqual(self.memory.count(11), 4)


if __name__ == "__main__":
    unittest.main()
