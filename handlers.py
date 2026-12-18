"""Message and command handlers."""

from __future__ import annotations

import asyncio
import base64
import logging
import mimetypes
import re
import tempfile
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Protocol

from pyrogram import Client, filters
from pyrogram.enums import ChatType
from pyrogram.handlers import MessageHandler
from pyrogram.types import Message

import config
import files
import tools
from backups import BackupError, BackupManager
from compactor import Compactor
from guest import GuestMessages
from memory import Memory
from router import Router, RouterError
from streamer import TelegramStreamer

log = logging.getLogger(__name__)

USER_HELP = """👋 سلام!
هر سؤالی داری همین‌جا بپرس، جواب می‌دم.

می‌تونی فایل هم بفرستی: PDF، Word، Excel، PowerPoint، فایل متنی/کد، عکس و استیکر.
ویس یا فایل صوتی هم بفرست؛ حرفت رو به متن تبدیل می‌کنم و جواب می‌دم.
اسمش رو هم بنویس چی می‌خوای (مثلاً «خلاصه‌ش کن»).
اگه روی یک پیام (مال خودت یا من) ریپلای کنی، همون پیام رو هم می‌بینم.

چیزهایی که خودم یادم می‌مونه:
- واقعیت‌های ثابتت رو (اسم، شهر، علاقه، قرارها) ذخیره می‌کنم و یادم می‌مونه.
- اگه بگی «۲ ساعت دیگه یادم بنداز…»، خودم سر وقت بهت پیام می‌دم.
- می‌تونی روتین بسازی: «هر روز ساعت ۹ یادم بنداز…» یا «هر ۲ ساعت…»؛ برای لغو هم بگو «یادآورم رو لغو کن».
- توی اینترنت جست‌وجو می‌کنم و لینک‌ها رو می‌خونم.
- توی همهٔ پیام‌های قبلی‌مون می‌تونم بگردم.

دستورها:
/reset — پاک کردن حافظهٔ گفتگو
/help — همین راهنما"""

ADMIN_HELP = """

🛠 پنل ادمین:
/stats — آمار مصرف و حافظه
/compact — خلاصه‌سازی دستی
/backup — بکاپ روی گیت‌هاب
/backups — لیست بکاپ‌ها
/restore — بازگردانی آخرین بکاپ
/ping — تست سرعت مدل
/id — آیدی"""

RATE_WARNING = "یه کم آرومتر 🙂"
QUOTE_MAX_CHARS = 20_000
TOOL_RESULT_MAX = min(
    config.TOOL_RESULT_MAX_CHARS, max(2_000, config.CONTEXT_MAX_CHARS // 4)
)
TOOL_TZ = timezone(timedelta(hours=3, minutes=30), "Asia/Tehran")


class StickerData(Protocol):
    """Sticker metadata used to prepare image input and conversation context."""

    emoji: str | None
    set_name: str | None
    is_animated: bool
    is_video: bool
    file_size: int | None


def _media_file_size(media: object | None) -> int:
    """Return the reported media size, or zero when it is unavailable."""
    return getattr(media, "file_size", None) or 0


class BotHandlers:
    def __init__(
        self,
        client: Client,
        memory: Memory,
        router: Router,
        compactor: Compactor,
        backups: BackupManager,
        username: str,
        maintenance_lock: asyncio.Lock | None = None,
    ) -> None:
        self.client = client
        self.memory = memory
        self.router = router
        self.compactor = compactor
        self.backups = backups
        self.username = username
        self._tasks: dict[int, asyncio.Task] = {}
        self._queues: dict[int, asyncio.Queue[Message]] = {}
        self._queue_locks: dict[int, asyncio.Lock] = {}
        self._seen: set[tuple[int, int]] = set()
        self._seen_order: deque[tuple[int, int]] = deque()
        self._rate: dict[int, deque[float]] = {}
        self._rate_warned: dict[int, float] = {}
        self._mention = re.compile(re.escape(f"@{username}"), re.IGNORECASE) if username else None
        self._restore_until: dict[tuple[int, int], float] = {}
        self._maintenance_lock = maintenance_lock or asyncio.Lock()
        self._maintenance = False
        self.guest_messages = GuestMessages(
            router,
            username,
            quote=self._quote,
            rate_check=self._rate_check,
            maintenance=lambda: self._maintenance,
            memory=memory,
            compactor=compactor,
        )
        self.handled = 0
        tools.set_memory(memory)

    def register(self, app: Client) -> None:
        app.add_handler(MessageHandler(self.on_private_message, filters.private))

    async def on_guest_message(self, client: Client, message: Message) -> None:
        """Handle Kurigram guest messages through the guest-only transport."""
        await self.guest_messages.on_message(client, message)

    # ------------------------------------------------------------------ filter
    async def on_private_message(self, client: Client, message: Message) -> None:
        if config.DEBUG:
            log.info(
                "update: chat=%s type=%s user=%s text=%r",
                message.chat.id,
                message.chat.type,
                message.from_user.id if message.from_user else None,
                (message.text or "")[:40],
            )
        if not self._eligible(message):
            return
        if not self._remember(message):
            return
        self.handled += 1
        text = (message.text or "").strip()
        if not text and not any((
            message.document,
            message.photo,
            message.voice,
            message.audio,
            getattr(message, "sticker", None),
        )):
            return

        chat_id = message.chat.id
        # Serialize intake with /reset: a message arriving while reset cancels
        # its worker must be queued after the reset, not silently lost.
        lock = self._queue_locks.setdefault(chat_id, asyncio.Lock())
        async with lock:
            if self._maintenance:
                await self._reply(message, "⏳ در حال بازگردانی اطلاعات؛ چند لحظه صبر کن.")
                return

            if self._is_reset_command(text):
                await self._cancel(chat_id)
                await self._command(client, message, text)
                return

            if not text.startswith("/"):
                allowed, warn = self._rate_check(message.from_user.id)
                if not allowed:
                    if warn:
                        await self._reply(message, RATE_WARNING)
                    return

            queue = self._queues.setdefault(chat_id, asyncio.Queue())
            queue.put_nowait(message)
            task = self._tasks.get(chat_id)
            if task is None or task.done():
                task = asyncio.create_task(self._process_queue(client, chat_id))
                self._tasks[chat_id] = task
                task.add_done_callback(
                    lambda finished, cid=chat_id: self._queue_worker_done(cid, finished)
                )

    @staticmethod
    def _is_reset_command(text: str) -> bool:
        parts = text.split(maxsplit=1)
        if not parts:
            return False
        command = parts[0].split("@", 1)[0].lower()
        return command == "/reset"

    @staticmethod
    def _can_batch(message: Message) -> bool:
        """Only combine ordinary, standalone text—not commands, media, or replies."""
        return bool(
            (message.text or "").strip()
            and not (message.text or "").lstrip().startswith("/")
            and not (message.caption or "").strip()
            and not any(
                media is not None
                for media in (
                    message.document,
                    message.photo,
                    message.voice,
                    message.audio,
                    getattr(message, "sticker", None),
                )
            )
            and getattr(message, "reply_to_message", None) is None
        )

    async def _process_queue(self, client: Client, chat_id: int) -> None:
        """Process one chat in order; briefly collect adjacent standalone texts."""
        queue = self._queues[chat_id]
        deferred: Message | None = None

        try:
            while True:
                if deferred is not None:
                    message, deferred = deferred, None
                else:
                    try:
                        message = await asyncio.wait_for(
                            queue.get(), timeout=config.MESSAGE_DEBOUNCE_SECONDS
                        )
                    except asyncio.TimeoutError:
                        return

                batch = [message]
                batch_chars = len((message.text or "").strip())
                if self._can_batch(message):
                    for _ in range(config.MESSAGE_BATCH_MAX_MESSAGES - 1):
                        try:
                            following = await asyncio.wait_for(
                                queue.get(), timeout=config.MESSAGE_DEBOUNCE_SECONDS
                            )
                        except asyncio.TimeoutError:
                            break

                        following_text = (following.text or "").strip()
                        added_chars = batch_chars + len(following_text) + 2
                        if (
                            not self._can_batch(following)
                            or added_chars > config.MESSAGE_BATCH_MAX_CHARS
                        ):
                            deferred = following
                            break

                        batch.append(following)
                        batch_chars = added_chars

                try:
                    if message.text and message.text.strip().startswith("/"):
                        await self._command(client, message, message.text.strip())
                        continue

                    parts = [
                        self._strip_mention(item.text.strip())
                        for item in batch
                        if (item.text or "").strip()
                    ]
                    text = "\n\n".join(part for part in parts if part)
                    # Keep all inputs, including a mention-only message, rather than
                    # silently consuming them if there is nothing left to answer.
                    if not text and self._can_batch(message):
                        continue
                    await self._respond(
                        client, batch[-1], text, (batch[-1].caption or "").strip()
                    )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception("queued message failed in chat %s", chat_id)
                    await self._reply(batch[-1], "⚠️ پیام پردازش نشد. دوباره بفرست.")

        except asyncio.CancelledError:
            if deferred is not None:
                try:
                    self._queues.setdefault(chat_id, asyncio.Queue()).put_nowait(deferred)
                except Exception:
                    pass
            raise

    def _queue_worker_done(self, chat_id: int, task: asyncio.Task) -> None:
        lock = self._queue_locks.get(chat_id)
        if lock is None:
            lock = self._queue_locks.setdefault(chat_id, asyncio.Lock())
        asyncio.ensure_future(self._queue_worker_done_locked(chat_id, task, lock))

    async def _queue_worker_done_locked(
        self, chat_id: int, task: asyncio.Task, lock: asyncio.Lock
    ) -> None:
        async with lock:
            if self._tasks.get(chat_id) is not task:
                return
            self._tasks.pop(chat_id, None)
            if task.cancelled():
                return
            error = task.exception()
            if error is not None:
                log.error(
                    "message queue stopped unexpectedly in chat %s",
                    chat_id,
                    exc_info=(type(error), error, error.__traceback__),
                )
            queue = self._queues.get(chat_id)
            if queue is None or queue.empty():
                self._queues.pop(chat_id, None)
                return
            replacement = asyncio.create_task(self._process_queue(self.client, chat_id))
            self._tasks[chat_id] = replacement
            replacement.add_done_callback(
                lambda finished, cid=chat_id: self._queue_worker_done(cid, finished)
            )

    def _eligible(self, message: Message) -> bool:
        if message.chat.type != ChatType.PRIVATE:
            return False
        if message.outgoing or message.service:
            return False
        user = message.from_user
        if user is None or user.is_bot or user.is_self:
            return False
        if message.sender_chat is not None or message.via_bot is not None:
            return False
        return bool((message.text or "").strip()) or any(
            media is not None
            for media in (
                message.document,
                message.photo,
                message.voice,
                message.audio,
                getattr(message, "sticker", None),
            )
        )

    def _remember(self, message: Message) -> bool:
        key = (message.chat.id, message.id)
        if key in self._seen:
            return False
        self._seen.add(key)
        self._seen_order.append(key)
        if len(self._seen_order) > 4000:
            self._seen.discard(self._seen_order.popleft())
        return True

    def _rate_check(self, user_id: int) -> tuple[bool, bool]:
        """Return (allowed, should_warn)."""
        now = time.monotonic()
        window = self._rate.setdefault(user_id, deque())
        while window and now - window[0] > config.RATE_WINDOW:
            window.popleft()
        if len(window) < config.RATE_MAX_MESSAGES:
            window.append(now)
            return True, False
        if now - self._rate_warned.get(user_id, 0.0) > 8.0:
            self._rate_warned[user_id] = now
            return False, True
        return False, False

    def _strip_mention(self, text: str) -> str:
        if self._mention:
            text = self._mention.sub(" ", text)
        return " ".join(text.split())

    # ------------------------------------------------------------------ media
    async def _respond(
        self, client: Client, message: Message, text: str, caption: str
    ) -> None:
        """Build one model turn from text, media, and any quoted reply."""
        attachment: list[dict] = []
        stored: str | None = None
        streamer: TelegramStreamer | None = None
        sticker: StickerData | None = getattr(message, "sticker", None)

        if self._audio_media(message) is not None:
            streamer = TelegramStreamer(client, message.chat.id)
            await streamer.show_status("🎙 دارم صدا رو به متن تبدیل می‌کنم…")
            transcript = await self._audio_text(client, message, streamer=streamer)
            if transcript is None:
                return
            label = "ویس" if message.voice is not None else "فایل صوتی"
            question = text or caption
            text = f"[متن {label} کاربر]\n{transcript}"
            if question:
                text = question + "\n\n" + text
            stored = self._history_excerpt(text)
        elif message.document is not None:
            parsed = await self._document(client, message)
            if parsed is None:
                return
            name, body, doc_images = parsed
            attachment.extend(doc_images)
            question = text or caption or "این فایل رو بخون و خلاصه‌اش رو بگو."
            text = f"فایل «{name}» رو فرستادم. {question}\n\n--- محتوای فایل ---\n{body}"
            stored = self._history_excerpt(text)
        elif message.photo is not None:
            raw = await self._photo_bytes(client, message)
            if raw is None:
                return
            attachment.append(self._image_part(raw))
            if (text or "").strip():
                question = text
            elif (caption or "").strip():
                question = (
                    "به این عکس واکنش نشون بده (هر جور دوست داری پاسخ بده، توضیح محتوا نده). "
                    + caption
                )
            else:
                question = (
                    "به این عکس واکنش نشون بده (هر جور دوست داری پاسخ بده، توضیح محتوا نده)."
                )
            stored = f"[عکس] {question}"
            text = question
        elif sticker is not None:
            is_video = sticker.is_video
            is_animated = sticker.is_animated and not is_video
            sticker_context = self._sticker_context(sticker, animated=is_animated)
            if (text or "").strip():
                question = text
            elif (caption or "").strip():
                question = (
                    "به این استیکر واکنش نشون بده (هر جور دوست داری پاسخ بده، توضیح محتوا نده). "
                    + caption
                )
            else:
                question = (
                    "به این استیکر واکنش نشون بده (هر جور دوست داری پاسخ بده، توضیح محتوا نده)."
                )

            if is_animated:
                text = (
                    f"{question}\n\n[{sticker_context}؛ تصویر این استیکر متحرک "
                    "در دسترس نیست. بر اساس emoji و نام مجموعه، محتوای تصویر را حدس نزن.]"
                )
            else:
                raw = await self._sticker_bytes(client, message)
                if raw is None:
                    return
                attachment.append(self._image_part(raw))
                text = f"{question}\n\n[اطلاعات استیکر: {sticker_context}]"

            image_note = "؛ تصویر قابل‌خواندن نیست" if is_animated else ""
            stored = f"[{sticker_context}{image_note}] {question}"

        if not text.strip():
            return

        quoted = message.reply_to_message
        if quoted is not None and self._audio_media(quoted) is not None and streamer is None:
            streamer = TelegramStreamer(client, message.chat.id)
            await streamer.show_status("🎙 دارم صدا رو به متن تبدیل می‌کنم…")
        quote_label, quote_text, quote_images = await self._quote(client, quoted)
        attachment = [*quote_images, *attachment]
        if quote_text:
            header = f"[در پاسخ به {quote_label}]:\n«{quote_text}»"
            text = header + "\n\n" + text
            if stored:
                stored = header + "\n\n" + stored

        await self._answer(
            client, message, text, attachment=attachment or None, stored=stored, streamer=streamer
        )

    async def _quote(self, client: Client, quoted: Message | None) -> tuple[str, str, list[dict]]:
        """Text and images of the message the user replied to (if any)."""
        if quoted is None or getattr(quoted, "empty", False) or quoted.service:
            return "", "", []
        is_bot = bool(quoted.from_user and quoted.from_user.is_self) or quoted.outgoing
        label = "پیام خودم" if is_bot else "پیام خودت"
        body = (quoted.text or quoted.caption or "").strip()
        images: list[dict] = []
        sticker: StickerData | None = getattr(quoted, "sticker", None)

        if self._audio_media(quoted) is not None:
            transcript = await self._audio_text(client, quoted, report=False)
            content = (
                f"[متن ویس/صدا]\n{transcript}"
                if transcript
                else "[متن این صدا قابل دریافت نبود]"
            )
            body = (body + "\n\n" if body else "") + content
        elif quoted.document is not None:
            parsed = await self._document(client, quoted, report=False)
            if parsed:
                name, content, doc_images = parsed
                images.extend(doc_images)
                body = (body + "\n\n" if body else "") + f"[فایل «{name}»]\n{content}"
        elif quoted.photo is not None:
            raw = await self._photo_bytes(client, quoted, report=False)
            if raw:
                images.append(self._image_part(raw))
                body = (body + "\n\n" if body else "") + "[عکس]"
        elif sticker is not None:
            is_video = sticker.is_video
            is_animated = sticker.is_animated and not is_video
            sticker_context = self._sticker_context(sticker, animated=is_animated)
            if not is_animated:
                raw = await self._sticker_bytes(client, quoted, report=False)
                if raw:
                    images.append(self._image_part(raw))
            image_note = "؛ تصویر استیکر متحرک در دسترس نیست" if is_animated else ""
            sticker_text = f"[{sticker_context}{image_note}]"
            body = (body + "\n\n" if body else "") + sticker_text

        body = body[:QUOTE_MAX_CHARS].strip()
        if not body and not images:
            return "", "", []
        return label, body, images

    async def _document(
        self, client: Client, message: Message, *, report: bool = True
    ) -> tuple[str, str, list[dict]] | None:
        """Return (filename, extracted text, image parts)."""
        document = message.document
        name = document.file_name or "file"
        size = _media_file_size(document)
        if size > files.MAX_FILE_BYTES:
            if report:
                await self._reply(
                    message,
                    "⚠️ فایل بزرگ‌تر از ۲۰ مگابایته و تلگرام اجازهٔ دانلودش رو نمی‌ده.",
                )
            return None

        try:
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / self._safe_name(name)
                downloaded = await client.download_media(message, file_name=str(path))
                if not downloaded:
                    raise files.FileError("فایل دانلود نشد.")
                downloaded_path = Path(downloaded)
                actual_size = await asyncio.to_thread(
                    lambda: downloaded_path.stat().st_size
                )
                if actual_size > files.MAX_FILE_BYTES:
                    raise files.FileError("فایل بزرگ‌تر از ۲۰ مگابایت است.")

                try:
                    body = await asyncio.to_thread(
                        files.extract_text, downloaded_path, name
                    )
                except files.UnsupportedFile as exc:
                    if report:
                        await self._reply(
                            message,
                            f"⚠️ {exc}\nفرمت‌های پشتیبانی‌شده: {files.SUPPORTED_HINT}.",
                        )
                    return None
                except files.FileError as exc:
                    # A scanned PDF has no text layer: render the same local
                    # download and let the vision model read its pages.
                    if Path(name).suffix.lower() != ".pdf":
                        raise
                    pages = await asyncio.to_thread(files.pdf_to_images, downloaded_path)
                    images = [self._image_part(page) for page in pages]
                    note = (
                        f"[این PDF متن قابل استخراج نداشت؛ {len(pages)} صفحهٔ اول "
                        "به‌صورت تصویر فرستاده شد — متنشان را از روی تصویر بخوان]"
                    )
                    return name, note, images
        except files.FileError as exc:
            if report:
                await self._reply(message, f"⚠️ {exc}")
            return None
        except Exception:
            log.exception("reading document failed in chat %s", message.chat.id)
            if report:
                await self._reply(message, "⚠️ خواندن فایل نشد. یه بار دیگه بفرست.")
            return None
        return name, body, []

    @staticmethod
    def _audio_media(message: Message):
        media = message.voice or message.audio
        if media is not None:
            return media
        document = message.document
        if document is not None and files.is_audio(
            document.file_name or "", document.mime_type or ""
        ):
            return document
        return None

    async def _audio_text(
        self, client: Client, message: Message, *, report: bool = True,
        streamer: TelegramStreamer | None = None,
    ) -> str | None:
        """Transcribe a temporary download; keep only text in conversation memory."""
        media = self._audio_media(message)
        if media is None:
            return None
        try:
            if _media_file_size(media) > config.AUDIO_MAX_BYTES:
                limit_mb = config.AUDIO_MAX_BYTES / (1024 * 1024)
                raise files.FileError(
                    f"حجم فایل صوتی بیشتر از {limit_mb:g} مگابایت است؛ "
                    "فایل کوتاه‌تری بفرست."
                )
            mime_type = media.mime_type or ""
            suffix = mimetypes.guess_extension(mime_type) or ".ogg"
            name = self._safe_name(getattr(media, "file_name", None) or f"audio{suffix}")
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / name
                downloaded = await asyncio.wait_for(
                    client.download_media(message, file_name=str(path)),
                    timeout=config.TRANSCRIPTION_TIMEOUT,
                )
                if not downloaded:
                    raise files.FileError("صدا دانلود نشد. یه بار دیگه بفرست.")
                return await self.router.transcribe(
                    Path(downloaded), filename=name, mime_type=mime_type
                )
        except (files.FileError, RouterError) as exc:
            error = str(exc)
            log.warning("audio transcription failed in chat %s: %s", message.chat.id, error)
        except asyncio.TimeoutError:
            error = "دانلود صدا طول کشید؛ دوباره امتحان کن."
        except Exception:
            log.exception("processing audio failed in chat %s", message.chat.id)
            error = "خواندن صدا نشد. یه بار دیگه بفرست."
        if report:
            if streamer is not None:
                await streamer.show_error(f"⚠️ {error}")
            else:
                await self._reply(message, f"⚠️ {error}")
        return None

    async def _download_media_bytes(
        self,
        client: Client,
        message: Message,
        *,
        media: object | None,
        filename: str,
        label: str,
    ) -> bytes:
        """Download bounded media bytes and remove the temporary file."""
        limit = files.MAX_FILE_BYTES
        too_large = f"{label} از حد مجاز بزرگ‌تر است."
        if _media_file_size(media) > limit:
            raise files.FileError(too_large)

        def read_bytes(path: Path) -> bytes:
            if path.stat().st_size > limit:
                raise files.FileError(too_large)
            with path.open("rb") as downloaded_file:
                raw = downloaded_file.read(limit + 1)
            if len(raw) > limit:
                raise files.FileError(too_large)
            return raw

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / self._safe_name(filename)
            downloaded = await client.download_media(message, file_name=str(path))
            if not downloaded:
                raise files.FileError(f"{label} دانلود نشد.")
            return await asyncio.to_thread(read_bytes, Path(downloaded))

    async def _photo_bytes(
        self, client: Client, message: Message, *, report: bool = True
    ) -> bytes | None:
        try:
            raw = await self._download_media_bytes(
                client,
                message,
                media=message.photo,
                filename="photo.jpg",
                label="عکس",
            )
            return await asyncio.to_thread(files.optimize_image, raw)
        except files.FileError as exc:
            if report:
                await self._reply(message, f"⚠️ {exc}")
            return None
        except Exception:
            log.exception("downloading photo failed in chat %s", message.chat.id)
            if report:
                await self._reply(message, "⚠️ عکس دانلود نشد. یه بار دیگه بفرست.")
            return None

    @staticmethod
    def _sticker_context(sticker: StickerData, *, animated: bool = False) -> str:
        """Build short, useful sticker metadata for both prompts and history."""
        details = ["استیکر متحرک" if animated else "استیکر"]
        emoji = (sticker.emoji or "").strip()[:32]
        set_name = (sticker.set_name or "").strip()[:128]
        if emoji:
            details.append(f"ایموجی: {emoji}")
        if set_name:
            details.append(f"مجموعه: {set_name}")
        return "، ".join(details)

    async def _sticker_bytes(
        self, client: Client, message: Message, *, report: bool = True
    ) -> bytes | None:
        """Download and render a sticker as a bounded JPEG for image input."""
        sticker: StickerData | None = getattr(message, "sticker", None)
        if sticker is None:
            return None
        is_video = sticker.is_video
        is_animated = sticker.is_animated and not is_video
        if is_animated:
            return None

        suffix = ".webm" if is_video else ".webp"
        try:
            raw = await self._download_media_bytes(
                client,
                message,
                media=sticker,
                filename=f"sticker{suffix}",
                label="استیکر",
            )
            return await asyncio.to_thread(
                files.sticker_to_image, raw, is_animated, is_video
            )
        except files.FileError as exc:
            if report:
                await self._reply(message, f"⚠️ {exc}")
            return None
        except Exception:
            log.exception("processing sticker failed in chat %s", message.chat.id)
            if report:
                await self._reply(message, "⚠️ خواندن استیکر نشد. یه بار دیگه بفرست.")
            return None

    @staticmethod
    def _image_part(raw: bytes) -> dict:
        return {
            "type": "image_url",
            "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(raw).decode()},
        }

    @staticmethod
    def _history_excerpt(text: str) -> str:
        if len(text) <= config.HISTORY_ATTACHMENT_MAX_CHARS:
            return text
        limit = config.HISTORY_ATTACHMENT_MAX_CHARS
        return text[:limit].rstrip() + "\n[… ادامهٔ فایل فقط در همان درخواست پردازش شد]"

    @staticmethod
    def _request_excerpt(text: str) -> str:
        """Keep the user question and bounded file text inside the context."""
        limit = max(2_000, config.CONTEXT_MAX_CHARS - 2_000)
        if len(text) <= limit:
            return text
        head = int(limit * 0.78)
        tail = limit - head
        return (
            text[:head].rstrip()
            + "\n[… میانهٔ متن برای رعایت سقف درخواست حذف شد …]\n"
            + text[-tail:].lstrip()
        )

    @staticmethod
    def _safe_name(name: str) -> str:
        cleaned = re.sub(r"[^\w.\- ]+", "_", Path(name).name).strip(" .")
        return (cleaned or "file")[:120]

    # ------------------------------------------------------------------ answer
    async def _answer(
        self,
        client: Client,
        message: Message,
        text: str,
        *,
        attachment: list[dict] | None = None,
        stored: str | None = None,
        streamer: TelegramStreamer | None = None,
    ) -> None:
        chat_id = message.chat.id
        started = time.perf_counter()
        if streamer is None:
            streamer = TelegramStreamer(client, chat_id)
        else:
            await streamer.show_status()
        msg_id = self.memory.add_message(chat_id, "user", stored or text)
        request_messages = self._build_messages(
            chat_id, attachment, current_text=text
        )

        prompt_tokens = 0
        completion_tokens = 0
        reasoning_tokens = 0
        reasoning_chars = 0
        rounds = 0
        answer = ""

        try:
            while True:
                if rounds:
                    await streamer.prepare_next_round()
                allow_tools = bool(config.TOOLS_ENABLED) and rounds < config.TOOL_MAX_ROUNDS
                answer = await streamer.run(
                    self.router.stream(
                        request_messages, tools=tools.SCHEMAS if allow_tools else None
                    ),
                    # A tool-only model pass has no visible content. Let the
                    # handler inspect tool_calls before deciding whether it
                    # was a valid empty pass or a real failure.
                    allow_empty=bool(config.TOOLS_ENABLED),
                )

                usage = streamer.usage or {}
                if usage:
                    details = usage.get("completion_tokens_details") or {}
                    prompt_tokens += int(usage.get("prompt_tokens") or 0)
                    completion_tokens += int(usage.get("completion_tokens") or 0)
                    reasoning_tokens += int(
                        usage.get("reasoning_tokens") or details.get("reasoning_tokens") or 0
                    )
                else:
                    prompt_tokens += estimate_tokens(request_messages)
                    if answer:
                        completion_tokens += estimate_tokens(answer)
                reasoning_chars += streamer.reasoning_chars

                calls = list(streamer.tool_calls)
                if not calls:
                    break
                if not allow_tools:
                    log.warning("model returned tool calls after tool budget in chat %s", chat_id)
                    break

                rounds += 1
                request_messages = await self._run_tools(request_messages, calls, chat_id=chat_id)
                log.info(
                    "tools in chat %s (round %s/%s): %s",
                    chat_id,
                    rounds,
                    config.TOOL_MAX_ROUNDS,
                    ", ".join(
                        tools.describe(
                            c.get("function", {}).get("name", ""),
                            c.get("function", {}).get("arguments", ""),
                        )
                        for c in calls
                    ),
                )
        except asyncio.CancelledError:
            self.memory.delete_message(msg_id)
            raise
        except Exception:
            self.memory.delete_message(msg_id)
            log.warning(
                "answer failed in chat %s after %s tool rounds",
                chat_id,
                rounds,
                exc_info=True,
            )
            return

        if not answer.strip():
            self.memory.delete_message(msg_id)
            if not streamer.error:
                await streamer.show_error("⚠️ پاسخی تولید نشد. دوباره بفرست.")
            return

        self.memory.add_message(chat_id, "assistant", answer)

        if prompt_tokens <= 0:
            prompt_tokens = estimate_tokens(request_messages)
        if completion_tokens <= 0:
            completion_tokens = estimate_tokens(answer)
        reasoning_tokens = reasoning_tokens or reasoning_chars // 3

        self.memory.bump_stats(
            chat_id,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            reasoning_tokens=reasoning_tokens,
            latency_ms=int((time.perf_counter() - started) * 1000),
        )
        self.compactor.schedule(chat_id)

    def _build_messages(
        self,
        chat_id: int,
        attachment: list[dict] | None = None,
        current_text: str | None = None,
    ) -> list[dict]:
        history_budget = config.CONTEXT_MAX_CHARS
        if current_text is not None:
            history_budget -= len(self._request_excerpt(current_text))
        summary, recent = self.memory.get_context(chat_id, history_budget)
        messages: list[dict] = [{"role": "system", "content": config.SYSTEM_PROMPT}]

        now = datetime.now(TOOL_TZ).strftime("%Y-%m-%d %H:%M")
        messages.append(
            {"role": "system", "content": f"الان {now} به وقت تهران است."}
        )

        facts = self.memory.get_facts(chat_id)
        if facts:
            lines = "\n".join(f"- {k}: {v[:300]}" for k, v in facts[:30])
            messages.append(
                {"role": "system", "content": "واقعیت‌های ذخیره‌شده دربارهٔ کاربر:\n" + lines}
            )

        if summary:
            messages.append(
                {"role": "system", "content": "خلاصهٔ گفتگوهای قبلی (برای زمینه):\n" + summary}
            )
        messages.extend(recent)
        if current_text is not None:
            current_text = self._request_excerpt(current_text)
            if messages and messages[-1].get("role") == "user":
                messages[-1] = {"role": "user", "content": current_text}
            else:
                messages.append({"role": "user", "content": current_text})
        if attachment:
            if messages and messages[-1].get("role") == "user":
                messages[-1] = {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": str(messages[-1].get("content") or "")},
                        *attachment,
                    ],
                }
            else:
                messages.append({"role": "user", "content": attachment})
        return messages

    async def _run_tools(
        self, messages: list[dict], calls: list[dict], chat_id: int = 0
    ) -> list[dict]:
        """Run the tool calls the model asked for and append their results."""
        assistant: dict = {"role": "assistant", "content": None, "tool_calls": []}
        for index, call in enumerate(calls):
            fn = call.get("function") or {}
            assistant["tool_calls"].append(
                {
                    "id": str(call.get("id") or f"call_{index}"),
                    "type": "function",
                    "function": {
                        "name": str(fn.get("name") or ""),
                        "arguments": str(fn.get("arguments") or "{}"),
                    },
                }
            )

        out = [*messages, assistant]
        result_limit = max(
            1_000,
            min(
                TOOL_RESULT_MAX,
                config.CONTEXT_MAX_CHARS // max(2, len(calls) * 2),
            ),
        )
        for call in assistant["tool_calls"]:
            fn = call["function"]
            result = await tools.call(fn["name"], fn["arguments"], chat_id=chat_id)
            out.append(
                {
                    "role": "tool",
                    "tool_call_id": call["id"],
                    "content": result[:result_limit],
                }
            )
        return out

    async def _cancel(self, chat_id: int) -> None:
        task = self._tasks.pop(chat_id, None)
        queue = self._queues.pop(chat_id, None)
        if queue is not None:
            while not queue.empty():
                queue.get_nowait()
        if task and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _cancel_all(self) -> None:
        tasks = [task for task in self._tasks.values() if not task.done()]
        self._tasks.clear()
        self._queues.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await self.guest_messages.cancel_pending()

    # ----------------------------------------------------------------- commands
    async def _command(self, client: Client, message: Message, text: str) -> None:
        parts = text.split(maxsplit=1)
        command = parts[0][1:].split("@", 1)[0].lower()
        arg = parts[1].strip().lower() if len(parts) > 1 else ""
        is_admin = message.from_user.id in config.ADMIN_IDS

        if command in ("start", "help"):
            await self._reply(message, USER_HELP + (ADMIN_HELP if is_admin else ""))
        elif command == "reset":
            self.memory.clear(message.chat.id)
            await self._reply(message, "🧹 حافظهٔ این گفتگو پاک شد.")
        elif command == "id":
            await self._reply(
                message,
                f"🪪 آیدی تو: `{message.from_user.id}`\nآیدی چت: `{message.chat.id}`",
            )
        elif command not in ("stats", "compact", "backup", "backups", "restore", "ping"):
            await self._reply(message, "دستور ناشناخته. /help")
        elif not is_admin:
            await self._reply(message, "این دستور فقط برای ادمین است.")
        elif command == "stats":
            await self._stats(message)
        elif command == "compact":
            await self._compact(message)
        elif command == "backup":
            await self._backup(message)
        elif command == "backups":
            await self._backups(message)
        elif command == "restore":
            await self._restore(message, arg)
        elif command == "ping":
            await self._ping(message)

    async def _stats(self, message: Message) -> None:
        chat_id = message.chat.id
        mine = self.memory.stats(chat_id)
        total = self.memory.global_stats()
        summary = self.memory.summary(chat_id)
        kb = total["bytes"] / 1024
        await self._reply(
            message,
            (
                f"📊 آمار این چت\n"
                f"پیام‌ها: {self.memory.count(chat_id)}\n"
                f"درخواست‌ها: {mine['requests']}\n"
                f"توکن ورودی: {mine['prompt_tokens']:,}\n"
                f"توکن خروجی: {mine['completion_tokens']:,} "
                f"(فکر کردن: {mine['reasoning_tokens']:,})\n"
                f"آخرین پاسخ: {mine['last_latency_ms']:,} ms\n"
                f"خلاصه: {len(summary):,} کاراکتر\n\n"
                f"🌍 کل ربات\n"
                f"چت‌ها: {total['chats']:,}\n"
                f"پیام‌ها: {total['messages']:,}\n"
                f"آرشیو کامل: {total['archived']:,}\n"
                f"حجم دیتابیس: {kb:.1f} KB\n"
                f"مدل: {config.MODEL}\n"
                f"بکاپ گیت‌هاب: {'فعال' if self.backups.enabled else 'غیرفعال'}"
            ),
        )

    async def _compact(self, message: Message) -> None:
        result = await self.compactor.compact(message.chat.id, force=True)
        if not result:
            await self._reply(message, "برای خلاصه‌سازی، پیام کافی وجود ندارد.")
            return
        await self._reply(
            message,
            (
                f"✅ خلاصه‌سازی انجام شد.\n"
                f"پیام‌ها: {result['before']} → {result['after']}\n"
                f"خلاصه: {result['summary_chars']:,} کاراکتر"
            ),
        )

    async def _backup(self, message: Message) -> None:
        if not self.backups.enabled:
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            path = Path(config.DB_PATH).parent / f"backup-{stamp}.db"
            try:
                self.memory.backup(path)
                await self.client.send_document(
                    message.chat.id,
                    str(path),
                    caption=f"💾 بکاپ دیتابیس — {stamp}",
                )
            except Exception:
                log.exception("backup failed")
                await self._reply(message, "⚠️ بکاپ گرفتن نشد.")
            finally:
                path.unlink(missing_ok=True)
            return

        await self._reply(message, "⏳ در حال ساخت و آپلود بکاپ…")
        try:
            info = await self.backups.create()
        except BackupError as exc:
            log.warning("github backup failed: %s", exc)
            await self._reply(message, f"⚠️ بکاپ نشد: {exc}")
            return
        except Exception:
            log.exception("github backup failed")
            await self._reply(message, "⚠️ بکاپ گیت‌هاب ناموفق بود.")
            return

        await self._reply(
            message,
            (
                f"✅ بکاپ ساخته شد\n"
                f"🏷 {info.tag}\n"
                f"📦 {info.size / 1024:.1f} KB (رمزنگاری‌شده)\n"
                f"🔗 {info.url}"
            ),
        )

    async def _backups(self, message: Message) -> None:
        if not self.backups.enabled:
            await self._reply(message, "بکاپ گیت‌هاب تنظیم نشده.")
            return
        try:
            infos = await self.backups.list(10)
        except BackupError as exc:
            await self._reply(message, f"⚠️ {exc}")
            return
        except Exception:
            log.exception("listing backups failed")
            await self._reply(message, "⚠️ گرفتن لیست بکاپ‌ها نشد.")
            return
        if not infos:
            await self._reply(message, "هنوز هیچ بکاپی روی گیت‌هاب نیست.")
            return
        lines = ["📦 آخرین بکاپ‌ها:"]
        for info in infos:
            stamp = info.tag.removeprefix("backup-")
            lines.append(f"• {stamp} — {info.size / 1024:.1f} KB")
        lines.append(f"\n🔗 {infos[0].url}")
        await self._reply(message, "\n".join(lines))

    async def _restore(self, message: Message, arg: str) -> None:
        if not self.backups.enabled:
            await self._reply(message, "بکاپ گیت‌هاب تنظیم نشده.")
            return
        confirmation_key = (message.chat.id, message.from_user.id)
        if arg != "confirm":
            self._restore_until[confirmation_key] = time.monotonic() + 120
            await self._reply(
                message,
                (
                    "⚠️ این کار دیتابیس فعلی را با آخرین بکاپ گیت‌هاب جایگزین می‌کند.\n"
                    "قبل از جایگزینی، از دیتابیس فعلی هم یک نسخهٔ موقت گرفته می‌شود.\n"
                    "برای تأیید تا ۲ دقیقه: /restore confirm"
                ),
            )
            return
        deadline = self._restore_until.pop(confirmation_key, 0.0)
        if time.monotonic() > deadline:
            await self._reply(message, "⌛️ زمان تأیید تمام شد. دوباره /restore را بزن.")
            return

        self._maintenance = True
        await self._reply(message, "⏳ در حال دانلود و بازگردانی…")
        await self._cancel_all()
        try:
            await self.compactor.cancel_pending()
            async with self._maintenance_lock:
                result = await self.backups.restore_latest()
        except BackupError as exc:
            log.warning("restore failed: %s", exc)
            await self._reply(message, f"⚠️ بازگردانی نشد: {exc}")
            return
        except Exception:
            log.exception("restore failed")
            await self._reply(message, "⚠️ بازگردانی ناموفق بود.")
            return
        finally:
            self._maintenance = False

        await self._reply(
            message,
            (
                f"✅ بازگردانی انجام شد از {result['tag']}\n"
                f"چت‌ها: {result['chats']:,}\n"
                f"پیام‌ها: {result['messages']:,}\n"
                f"آرشیو: {result['archived']:,}\n"
                f"نسخهٔ قبلی: {Path(result['pre_restore']).name}"
            ),
        )

    async def _ping(self, message: Message) -> None:
        try:
            ms = await asyncio.wait_for(self.router.ping(), timeout=25)
            await self._reply(message, f"⏱ اولین توکن: {ms:,.0f} ms")
        except asyncio.TimeoutError:
            await self._reply(message, "⚠️ مدل در زمان مقرر جواب نداد.")
        except Exception:
            log.warning("ping failed", exc_info=True)
            await self._reply(message, "⚠️ مدل جواب نداد.")

    # -------------------------------------------------------------------- utils
    async def _reply(self, message: Message, text: str) -> None:
        try:
            await message.reply(text, parse_mode=None)
        except Exception:
            log.warning("reply failed in chat %s", message.chat.id, exc_info=True)


def estimate_tokens(messages: list[dict] | str) -> int:
    if isinstance(messages, str):
        return max(1, len(messages) // 3)
    return max(1, sum(_content_chars(m.get("content")) for m in messages) // 3)


def _content_chars(content: object) -> int:
    if isinstance(content, str):
        return len(content)
    if isinstance(content, list):
        return sum(
            len(str(part.get("text") or ""))
            for part in content
            if isinstance(part, dict)
        )
    return 0
