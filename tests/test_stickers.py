"""Sticker decoding, vision input, and quoted-sticker handling."""

from __future__ import annotations

import asyncio
import base64
import io
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

from PIL import Image
from pyrogram.enums import ChatType

import config
import files
import tools
from handlers import BotHandlers
from memory import Memory


def image_bytes(format: str = "WEBP") -> bytes:
    image = Image.new("RGBA", (48, 48), (0, 0, 0, 0))
    red = Image.new("RGBA", (24, 24), (255, 0, 0, 255))
    image.paste(red, (24, 24))
    buffer = io.BytesIO()
    image.save(buffer, format=format, **({"lossless": True} if format == "WEBP" else {}))
    return buffer.getvalue()


def incoming_message(message_id: int, *, sticker=None, text=None, caption=None, reply_to=None):
    return NS(
        id=message_id,
        chat=NS(id=11, type=ChatType.PRIVATE),
        from_user=NS(id=11, is_bot=False, is_self=False),
        outgoing=False,
        service=None,
        sender_chat=None,
        via_bot=None,
        text=text,
        caption=caption,
        document=None,
        photo=None,
        voice=None,
        audio=None,
        sticker=sticker,
        reply_to_message=reply_to,
    )


class StickerImageTests(unittest.TestCase):
    def test_static_webp_becomes_a_jpeg_with_transparency_on_white(self) -> None:
        result = files.sticker_to_image(image_bytes(), animated=False, video=False)

        with Image.open(io.BytesIO(result)) as rendered:
            self.assertEqual(rendered.format, "JPEG")
            self.assertEqual(rendered.mode, "RGB")
            red, green, blue = rendered.getpixel((4, 4))
            self.assertGreater(red, 240)
            self.assertGreater(green, 240)
            self.assertGreater(blue, 240)

    def test_tgs_sticker_requires_animation_renderer(self) -> None:
        with self.assertRaisesRegex(files.FileError, "متحرک"):
            files.sticker_to_image(b"compressed tgs", animated=True, video=False)

    def test_video_sticker_extracts_and_optimizes_one_bounded_frame(self) -> None:
        png = image_bytes("PNG")
        with patch.object(
            files.subprocess,
            "run",
            return_value=NS(returncode=0, stdout=png, stderr=b""),
        ) as run:
            result = files.sticker_to_image(b"webm bytes", animated=False, video=True)

        command = run.call_args.args[0]
        self.assertEqual(command[0], "ffmpeg")
        self.assertEqual(command[command.index("-frames:v") + 1], "1")
        self.assertIn("1024", command[command.index("-vf") + 1])
        self.assertEqual(run.call_args.kwargs["input"], b"webm bytes")
        self.assertEqual(run.call_args.kwargs["timeout"], 15)
        with Image.open(io.BytesIO(result)) as rendered:
            self.assertEqual(rendered.format, "JPEG")

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg is not installed")
    def test_video_sticker_converts_a_real_vp9_webm(self) -> None:
        fixture = subprocess.run(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-nostdin",
                "-threads",
                "1",
                "-f",
                "lavfi",
                "-i",
                "color=c=red:s=64x64:d=0.1",
                "-frames:v",
                "1",
                "-c:v",
                "libvpx-vp9",
                "-deadline",
                "realtime",
                "-f",
                "webm",
                "pipe:1",
            ],
            capture_output=True,
            timeout=15,
            check=False,
        )
        if fixture.returncode or not fixture.stdout:
            self.skipTest("ffmpeg has no usable VP9 encoder")

        result = files.sticker_to_image(
            fixture.stdout, animated=False, video=True
        )
        with Image.open(io.BytesIO(result)) as rendered:
            self.assertEqual(rendered.format, "JPEG")
            self.assertEqual(rendered.size, (64, 64))

    def test_video_conversion_reports_missing_ffmpeg(self) -> None:
        with patch.object(files.subprocess, "run", side_effect=FileNotFoundError):
            with self.assertRaisesRegex(files.FileError, "ffmpeg"):
                files.sticker_to_image(b"webm bytes", animated=False, video=True)

    def test_invalid_webp_and_oversized_stickers_are_rejected(self) -> None:
        with self.assertRaises(files.FileError):
            files.sticker_to_image(b"not an image", animated=False, video=False)

        with patch.object(files, "MAX_FILE_BYTES", 1):
            with self.assertRaisesRegex(files.FileError, "بزرگ"):
                files.sticker_to_image(b"too big", animated=False, video=False)


class StickerHandlerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.memory = Memory(str(Path(self.tmp.name) / "history.db"))
        self.addCleanup(self.memory.close)
        tools.set_memory(self.memory)
        self.addCleanup(tools.set_memory, None)
        self.debounce = patch.object(config, "MESSAGE_DEBOUNCE_SECONDS", 0.01)
        self.debounce.start()
        self.addCleanup(self.debounce.stop)
        self.client = self.Client(image_bytes())
        self.requests: list[list[dict]] = []
        self.router = NS(transcribe=None, stream=self.stream)
        self.handler = BotHandlers(
            self.client, self.memory, self.router, NS(schedule=lambda *_: None), NS(), "bot"
        )

    async def asyncTearDown(self) -> None:
        await self.handler._cancel_all()

    async def stream(self, messages, **kwargs):
        self.requests.append(messages)
        yield "content", "استیکر دریافت شد"

    class SentMessage:
        def __init__(self, text: str) -> None:
            self.text = text

        async def edit_text(self, text: str, **kwargs) -> None:
            self.text = text

        async def delete(self) -> None:
            pass

    class Client:
        def __init__(self, raw: bytes) -> None:
            self.raw = raw
            self.downloads: list[Path] = []

        async def download_media(self, message, file_name):
            path = Path(file_name)
            path.write_bytes(self.raw)
            self.downloads.append(path)
            return str(path)

        async def send_message(self, chat_id, text, **kwargs):
            return StickerHandlerTests.SentMessage(text)

        async def send_chat_action(self, *args, **kwargs) -> None:
            pass

    @staticmethod
    def sticker(**overrides):
        values = dict(
            file_size=500,
            is_animated=False,
            is_video=False,
            emoji="😺",
            set_name="friendly_cats",
        )
        values.update(overrides)
        return NS(**values)

    async def test_static_sticker_is_accepted_and_sent_as_jpeg(self) -> None:
        await self.handler.on_private_message(
            self.client, incoming_message(1, caption="این چیه؟", sticker=self.sticker())
        )
        await asyncio.wait_for(self.handler._tasks[11], timeout=2)

        content = self.requests[0][-1]["content"]
        self.assertIsInstance(content, list)
        self.assertIn("ایموجی: 😺", content[0]["text"])
        self.assertIn("مجموعه: friendly_cats", content[0]["text"])
        data_url = content[1]["image_url"]["url"]
        self.assertTrue(data_url.startswith("data:image/jpeg;base64,"))
        rendered = base64.b64decode(data_url.partition(",")[2])
        with Image.open(io.BytesIO(rendered)) as image:
            self.assertEqual(image.format, "JPEG")
        history = self.memory.get_context(11, 10_000)[1][0]["content"]
        self.assertIn("😺", history)
        self.assertIn("friendly_cats", history)
        self.assertFalse(self.client.downloads[0].exists())

    async def test_animated_sticker_uses_metadata_without_downloading(self) -> None:
        animated_sticker = self.sticker(is_animated=True, file_size=800)
        await self.handler.on_private_message(
            self.client, incoming_message(1, caption="این چیه؟", sticker=animated_sticker)
        )
        await asyncio.wait_for(self.handler._tasks[11], timeout=2)

        content = self.requests[0][-1]["content"]
        self.assertIsInstance(content, str)
        self.assertIn("استیکر متحرک", content)
        self.assertIn("😺", content)
        self.assertIn("friendly_cats", content)
        self.assertIn("در دسترس نیست", content)
        self.assertEqual(self.client.downloads, [])

    async def test_replied_to_sticker_adds_image_and_metadata_to_quote(self) -> None:
        label, body, images = await self.handler._quote(
            self.client, incoming_message(1, sticker=self.sticker())
        )

        self.assertEqual(label, "پیام خودت")
        self.assertIn("😺", body)
        self.assertIn("friendly_cats", body)
        self.assertEqual(len(images), 1)
        self.assertTrue(images[0]["image_url"]["url"].startswith("data:image/jpeg;base64,"))


if __name__ == "__main__":
    unittest.main()
