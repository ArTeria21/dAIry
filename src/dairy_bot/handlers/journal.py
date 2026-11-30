import asyncio
import logging
import re
import tempfile
from datetime import date, datetime, timedelta
from html import escape
from pathlib import Path
from typing import Awaitable, Callable, Iterable, TypeVar

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from dairy_bot.config import Settings
from dairy_bot.services.enrichment import (
    DayEnrichmentFailure,
    NoteEnrichmentRun,
    enrich_day_summary,
)
from dairy_bot.services.enrichment_client import build_enrichment_client
from dairy_bot.services.enrichment_db import EnrichmentStore
from dairy_bot.services.ai_service import transcribe_audio
from dairy_bot.services.git_sync import GitService, GitSyncError
from dairy_bot.services.journal_lock import get_journal_lock as _get_journal_lock
from dairy_bot.services.journal_save import (
    JournalSaveProgress,
    save_entry_with_sync as run_save_entry_pipeline,
)
from dairy_bot.services.language_store import get_language, set_language
from dairy_bot.services.storage import daily_note_path, read_daily_note_entries
from dairy_bot.services.toc_service import reconcile_toc
from dairy_bot.texts import LANG_BUTTONS, messages

router = Router()
logger = logging.getLogger(__name__)
MAX_TG_MESSAGE_LEN = 4000
T = TypeVar("T")


class VoiceStates(StatesGroup):
    waiting_decision = State()
    waiting_edit = State()


CONFIRM_CALLBACK = "voice_confirm"
EDIT_CALLBACK = "voice_edit"
CANCEL_CALLBACK = "voice_cancel"
LANG_EN_CALLBACK = "lang_en"
LANG_RU_CALLBACK = "lang_ru"
LANG_CALLBACKS = {LANG_EN_CALLBACK, LANG_RU_CALLBACK}
ENTRY_TARGET_DATE_KEY = "entry_target_date"
DAY_COMMAND_RE = re.compile(r"^/day\s+(\d{2}-\d{2}-\d{4})\s*$")


async def _safe_telegram_request(
    action: str, op: Callable[[], Awaitable[T]]
) -> T | None:
    """Run a Telegram request without failing on temporary network errors."""
    try:
        return await op()
    except TelegramNetworkError:
        logger.warning("Telegram request failed during %s", action, exc_info=True)
    except TelegramBadRequest as exc:
        if "message is not modified" in str(exc):
            # Harmless: the message already shows this exact text.
            logger.debug("Telegram reported an unchanged message during %s", action)
        else:
            logger.exception("Unexpected error during %s", action)
    except Exception:  # pragma: no cover - defensive boundary
        logger.exception("Unexpected error during %s", action)
    return None


async def _safe_respond(action: str, op: Callable[[], Awaitable[object]]) -> None:
    """Send a Telegram response without failing on temporary network errors."""
    await _safe_telegram_request(action, op)


def _user_lang(user_id: int | None) -> str:
    return get_language(user_id or 0)


def _split_text_by_html_length(text: str, max_len: int) -> list[str]:
    """Split text without loss, preferring whitespace within an HTML-safe limit."""
    if not text:
        return []
    if max_len <= 0:
        raise ValueError("max_len must be positive")

    chunks: list[str] = []
    start = 0
    while start < len(text):
        escaped_len = 0
        end = start
        last_whitespace_end: int | None = None
        while end < len(text):
            char_len = len(escape(text[end]))
            if escaped_len + char_len > max_len:
                break
            escaped_len += char_len
            end += 1
            if text[end - 1].isspace():
                last_whitespace_end = end

        if end == len(text):
            chunks.append(text[start:end])
            break
        if last_whitespace_end is not None and last_whitespace_end > start:
            end = last_whitespace_end
        elif end == start:
            end += 1
        chunks.append(text[start:end])
        start = end
    return chunks


def _numbered_payload_chunks(text: str, base_overhead: int) -> list[str]:
    """Reserve room for markup and stable N/N numbering, then split payload."""
    expected_total = 2
    while True:
        marker_len = len(f"\n{expected_total}/{expected_total}")
        chunks = _split_text_by_html_length(
            text, MAX_TG_MESSAGE_LEN - base_overhead - marker_len
        )
        actual_total = len(chunks)
        if actual_total == expected_total:
            return chunks
        expected_total = actual_total


def _format_numbered_voice_previews(transcription: str, lang: str) -> list[str]:
    base_overhead = len(messages.format_transcription_preview("", lang))
    chunks = _numbered_payload_chunks(transcription, base_overhead)
    total = len(chunks)
    title = escape(messages.t("voice_preview_title", lang))
    question = escape(messages.t("voice_preview_question", lang))
    previews: list[str] = []
    for index, chunk in enumerate(chunks, start=1):
        prefix = f"<b>{title}</b>\n" if index == 1 else ""
        suffix = f"\n{question}" if index == total else ""
        previews.append(
            f"{prefix}<blockquote>{escape(chunk)}</blockquote>"
            f"{suffix}\n{index}/{total}"
        )
    return previews


def _format_numbered_today_messages(title: str, content: str) -> list[str]:
    base_overhead = len(f"{title}\n\n")
    chunks = _numbered_payload_chunks(content, base_overhead)
    total = len(chunks)
    return [
        f"{title}\n\n{escape(chunk)}\n{index}/{total}"
        if index == 1
        else f"{escape(chunk)}\n{index}/{total}"
        for index, chunk in enumerate(chunks, start=1)
    ]


async def _notify_delivery_error(message: Message, lang: str) -> None:
    await _safe_respond(
        "telegram delivery error notice",
        lambda: message.answer(messages.t("telegram_delivery_error", lang)),
    )


def get_journal_lock() -> asyncio.Lock:
    return _get_journal_lock()


def _save_status_key(save_state: str) -> str:
    if save_state == "empty":
        return "nothing_to_save"
    if save_state == "blocked":
        return "repo_sync_blocked"
    if save_state == "synced":
        return "save_synced"
    if save_state == "saved":
        return "save_saved"
    return "save_local_only"


async def _set_entry_target_date(state: FSMContext, target_date: date) -> None:
    await state.update_data(**{ENTRY_TARGET_DATE_KEY: target_date.isoformat()})


async def _get_entry_target_date(state: FSMContext) -> date | None:
    data = await state.get_data()
    value = data.get(ENTRY_TARGET_DATE_KEY)
    if not value:
        return None
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        return None


async def _clear_entry_target_date(state: FSMContext) -> None:
    await state.update_data(**{ENTRY_TARGET_DATE_KEY: None})


def _parse_day_command(text: str | None) -> date | None:
    if not text:
        return None
    match = DAY_COMMAND_RE.match(text)
    if not match:
        return None
    try:
        return datetime.strptime(match.group(1), "%d-%m-%Y").date()
    except ValueError:
        return None


def _format_display_date(value: date) -> str:
    return value.strftime("%d-%m-%Y")


async def _save_entry_with_sync(
    content: str,
    settings: Settings,
    git_service: GitService,
    target_date: date | None = None,
    moment: datetime | None = None,
    entry_kind: str | None = None,
    status_message: Message | None = None,
    lang: str | None = None,
) -> str:
    progress = None
    if status_message is not None:
        # Telegram rejects an edit that does not change the text ("message is
        # not modified"); with Git sync disabled the final status can equal the
        # previous one, so identical consecutive edits are skipped.
        last_text: list[str | None] = [getattr(status_message, "text", None)]

        async def progress(event: JournalSaveProgress) -> None:
            await _update_save_progress(status_message, event, lang, last_text)

    return await run_save_entry_pipeline(
        content,
        settings,
        git_service,
        target_date=target_date,
        moment=moment,
        entry_kind=entry_kind,
        progress=progress,
        client_factory=build_enrichment_client,
        reconcile_toc_func=reconcile_toc,
    )


async def _sync_for_read(git_service: GitService, action: str) -> None:
    try:
        await asyncio.to_thread(git_service.sync_from_remote, allow_dirty=True)
    except GitSyncError:
        logger.warning("Git sync failed before %s; using local view", action, exc_info=True)


@router.message(CommandStart())
async def handle_start(message: Message, state: FSMContext) -> None:
    await state.clear()
    lang = _user_lang(message.from_user.id if message.from_user else None)

    keyboard = InlineKeyboardBuilder()
    for code, label in LANG_BUTTONS:
        keyboard.button(text=label, callback_data=f"lang_{code}")
    keyboard.adjust(2)

    await _safe_respond(
        "start prompt",
        lambda: message.answer(
            messages.t("start_prompt", lang), reply_markup=keyboard.as_markup()
        ),
    )


@router.message(Command("today"))
async def handle_today(
    message: Message, settings: Settings, git_service: GitService
) -> None:
    lang = _user_lang(message.from_user.id if message.from_user else None)

    async with get_journal_lock():
        await _sync_for_read(git_service, "/today")
        content = await read_daily_note_entries(
            settings.journal_dir, timezone=settings.timezone
        )
    if not content.strip():
        await _safe_respond(
            "today empty note", lambda: message.answer(messages.t("today_empty", lang))
        )
        return

    date_label = _format_display_date(datetime.now(settings.timezone).date())
    reply_text = messages.format_today_note(date_label, content, lang)
    if len(reply_text) <= MAX_TG_MESSAGE_LEN:
        sent = await _safe_telegram_request(
            "today note", lambda: message.answer(reply_text)
        )
        if sent is None:
            await _notify_delivery_error(message, lang)
        return

    title = messages.t("today_header", lang).format(date=escape(date_label))
    chunks = _format_numbered_today_messages(title, content.strip())
    for index, chunk in enumerate(chunks, start=1):
        sent = await _safe_telegram_request(
            f"today note chunk {index}",
            lambda chunk=chunk: message.answer(chunk),
        )
        if sent is None:
            await _notify_delivery_error(message, lang)
            return


@router.message(Command("yesterday"))
async def handle_yesterday(
    message: Message, state: FSMContext, settings: Settings
) -> None:
    lang = _user_lang(message.from_user.id if message.from_user else None)
    target_date = datetime.now(settings.timezone).date() - timedelta(days=1)
    await _set_entry_target_date(state, target_date)
    await _safe_respond(
        "yesterday target set",
        lambda: message.answer(
            messages.format_date_override_set(_format_display_date(target_date), lang)
        ),
    )


@router.message(Command("day"))
async def handle_day(message: Message, state: FSMContext, settings: Settings) -> None:
    lang = _user_lang(message.from_user.id if message.from_user else None)
    target_date = _parse_day_command(message.text)
    if target_date is None:
        await _safe_respond(
            "day target invalid",
            lambda: message.answer(messages.t("date_override_invalid", lang)),
        )
        return
    if target_date > datetime.now(settings.timezone).date():
        await _safe_respond(
            "day target future",
            lambda: message.answer(messages.t("date_override_future", lang)),
        )
        return

    await _set_entry_target_date(state, target_date)
    await _safe_respond(
        "day target set",
        lambda: message.answer(
            messages.format_date_override_set(_format_display_date(target_date), lang)
        ),
    )


@router.message(Command("back"))
async def handle_back(message: Message, state: FSMContext) -> None:
    lang = _user_lang(message.from_user.id if message.from_user else None)
    await _clear_entry_target_date(state)
    await _safe_respond(
        "date target cancelled",
        lambda: message.answer(messages.t("date_override_cancelled", lang)),
    )


@router.message(Command("enrich"))
async def handle_enrich(
    message: Message, settings: Settings, git_service: GitService
) -> None:
    lang = _user_lang(message.from_user.id if message.from_user else None)
    if not getattr(settings, "enrichment_enabled", False):
        await _safe_respond(
            "enrichment disabled",
            lambda: message.answer(messages.t("enrichment_disabled", lang)),
        )
        return

    async with get_journal_lock():
        try:
            await asyncio.to_thread(git_service.prepare_for_write)
        except GitSyncError:
            logger.warning("Git sync blocked /enrich", exc_info=True)
            await _safe_respond(
                "enrichment sync blocked",
                lambda: message.answer(messages.t("repo_sync_blocked", lang)),
            )
            return
        note_path = await _today_note_path_if_exists(settings)
        if note_path is None:
            await _safe_respond(
                "enrichment empty",
                lambda: message.answer(messages.t("today_empty", lang)),
            )
            return
        store = EnrichmentStore(settings.enrichment_db_path)
        client = build_enrichment_client(settings)
        try:
            try:
                changed = await enrich_day_summary(
                    note_path,
                    settings.journal_dir,
                    client,
                    store,
                    timezone=settings.timezone,
                )
            except DayEnrichmentFailure:
                logger.warning("/enrich day-level enrichment failed", exc_info=True)
                await _safe_respond(
                    "enrichment failed",
                    lambda: message.answer(messages.t("enrichment_failed", lang)),
                )
                return
        finally:
            close = getattr(client, "close", None)
            if close is not None:
                await close()
        paths = [note_path] if changed else []
        toc_paths = await reconcile_toc(
            settings.journal_dir, settings, target_paths=[note_path]
        )
        try:
            await asyncio.to_thread(
                git_service.commit_and_push, _unique_paths(paths + toc_paths)
            )
        except GitSyncError:
            logger.warning("Git push failed after /enrich", exc_info=True)
            await _safe_respond(
                "enrichment local only",
                lambda: message.answer(messages.t("save_local_only", lang)),
            )
            return
    await _safe_respond(
        "enrichment done",
        lambda: message.answer(messages.t("enrichment_done", lang)),
    )


@router.callback_query(F.data.in_(LANG_CALLBACKS))
async def choose_language(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    lang = messages.LANG_EN if callback.data == LANG_EN_CALLBACK else messages.LANG_RU
    set_language(callback.from_user.id, lang)

    await _safe_respond(
        "language set callback answer",
        lambda: callback.answer(messages.t("start_set_language", lang)),
    )
    if callback.message:
        await _safe_respond(
            "language set remove markup",
            lambda: callback.message.edit_reply_markup(reply_markup=None),
        )
        await _safe_respond(
            "language set confirmation",
            lambda: callback.message.answer(messages.t("start_set_language", lang)),
        )


@router.message(StateFilter(VoiceStates.waiting_decision))
async def handle_pending_decision(message: Message, state: FSMContext) -> None:
    lang = _user_lang(message.from_user.id if message.from_user else None)
    await _safe_respond(
        "voice pending decision",
        lambda: message.answer(messages.t("voice_pending_decision", lang)),
    )


async def _save_text_message(
    message: Message,
    state: FSMContext,
    settings: Settings,
    git_service: GitService,
    *,
    action: str,
    confirm_with_optional_edit: bool,
) -> None:
    lang = _user_lang(message.from_user.id if message.from_user else None)
    target_date = await _get_entry_target_date(state)
    status_message = None
    now = datetime.now(settings.timezone)
    if getattr(settings, "enrichment_enabled", False):
        status_message = await _safe_telegram_request(
            f"{action} progress message",
            lambda: message.answer(messages.t("progress_writing_note", lang)),
        )
    save_state = await _save_entry_with_sync(
        message.text,
        settings,
        git_service,
        target_date=target_date,
        moment=now,
        entry_kind="text",
        status_message=status_message,
        lang=lang,
    )
    status_key = _save_status_key(save_state)
    if status_message is None:
        text = messages.t(status_key, lang)
        if confirm_with_optional_edit:
            await _safe_respond(
                f"{action} save confirmation",
                lambda: _answer_and_optionally_edit(message, text),
            )
        else:
            await _safe_respond(
                f"{action} save confirmation",
                lambda: message.answer(text),
            )
    await state.clear()


@router.message(F.text, StateFilter(VoiceStates.waiting_edit))
async def handle_edit(
    message: Message, state: FSMContext, settings: Settings, git_service: GitService
) -> None:
    await _save_text_message(
        message,
        state,
        settings,
        git_service,
        action="edit",
        confirm_with_optional_edit=False,
    )


@router.message(F.text, StateFilter(None))
async def handle_text(
    message: Message, state: FSMContext, settings: Settings, git_service: GitService
) -> None:
    await _save_text_message(
        message,
        state,
        settings,
        git_service,
        action="text",
        confirm_with_optional_edit=True,
    )


@router.message(F.voice, StateFilter(None))
async def handle_voice(message: Message, state: FSMContext, settings: Settings) -> None:
    with tempfile.NamedTemporaryFile(delete=False, suffix=".oga") as temp_oga:
        temp_oga_path = Path(temp_oga.name)
    with tempfile.NamedTemporaryFile(delete=False, suffix=".wav") as temp_wav:
        temp_wav_path = Path(temp_wav.name)

    try:
        await message.bot.download(message.voice, destination=temp_oga_path)
        # Telegram sends OGG Opus, while the model accepts WAV.
        process = await asyncio.create_subprocess_exec(
            "ffmpeg",
            "-y",
            "-i", str(temp_oga_path),
            "-ar", "16000",
            "-ac", "1",
            str(temp_wav_path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, _ = await process.communicate()
        if process.returncode != 0:
            raise RuntimeError("FFmpeg conversion failed")
        transcription = await transcribe_audio(temp_wav_path, settings)
    except Exception:
        lang = _user_lang(message.from_user.id if message.from_user else None)
        await _safe_respond(
            "transcription error notice",
            lambda: message.answer(messages.t("transcription_error", lang)),
        )
        return
    finally:
        temp_oga_path.unlink(missing_ok=True)
        temp_wav_path.unlink(missing_ok=True)

    if not transcription:
        lang = _user_lang(message.from_user.id if message.from_user else None)
        await _safe_respond(
            "transcription empty notice",
            lambda: message.answer(messages.t("transcription_empty", lang)),
        )
        return

    lang = _user_lang(message.from_user.id if message.from_user else None)
    keyboard = InlineKeyboardBuilder()
    keyboard.button(text=messages.t("btn_save", lang), callback_data=CONFIRM_CALLBACK)
    keyboard.button(text=messages.t("btn_edit", lang), callback_data=EDIT_CALLBACK)
    keyboard.button(text=messages.t("btn_cancel", lang), callback_data=CANCEL_CALLBACK)
    keyboard.adjust(3)

    preview = messages.format_transcription_preview(transcription, lang)
    previews = (
        [preview]
        if len(preview) <= MAX_TG_MESSAGE_LEN
        else _format_numbered_voice_previews(transcription, lang)
    )
    markup = keyboard.as_markup()
    for index, preview_part in enumerate(previews, start=1):
        reply_markup = markup if index == len(previews) else None
        sent = await _safe_telegram_request(
            f"transcription preview part {index}",
            lambda preview_part=preview_part, reply_markup=reply_markup: message.answer(
                preview_part, reply_markup=reply_markup
            ),
        )
        if sent is None:
            await _notify_delivery_error(message, lang)
            return
    await state.set_state(VoiceStates.waiting_decision)
    await state.update_data(transcription=transcription)


@router.callback_query(
    F.data == CONFIRM_CALLBACK, StateFilter(VoiceStates.waiting_decision)
)
async def confirm_voice(
    callback: CallbackQuery,
    state: FSMContext,
    settings: Settings,
    git_service: GitService,
) -> None:
    data = await state.get_data()
    transcription = data.get("transcription", "")
    lang = _user_lang(callback.from_user.id if callback.from_user else None)
    if not transcription:
        await _safe_respond(
            "nothing to save alert",
            lambda: callback.answer(
                messages.t("nothing_to_save", lang), show_alert=True
            ),
        )
        await state.clear()
        return

    await _safe_respond(
        "voice confirm immediate callback answer",
        lambda: callback.answer(messages.t("save_started", lang)),
    )
    if callback.message:
        await _safe_respond(
            "voice confirm remove markup",
            lambda: callback.message.edit_reply_markup(reply_markup=None),
        )

    target_date = await _get_entry_target_date(state)
    status_message = None
    now = datetime.now(settings.timezone)
    if callback.message and getattr(settings, "enrichment_enabled", False):
        status_message = await _safe_telegram_request(
            "voice confirm progress message",
            lambda: callback.message.answer(
                messages.t("progress_writing_note", lang)
            ),
        )
    save_state = await _save_entry_with_sync(
        transcription,
        settings,
        git_service,
        target_date=target_date,
        moment=now,
        entry_kind="voice",
        status_message=status_message,
        lang=lang,
    )
    status_key = _save_status_key(save_state)
    if callback.message:
        if status_message is None:
            await _safe_respond(
                "voice confirm status message",
                lambda: callback.message.answer(messages.t(status_key, lang)),
            )
    await state.clear()


async def _answer_and_optionally_edit(message: Message, text: str) -> None:
    sent = await message.answer(text)
    edit = getattr(sent, "edit_text", None)
    if edit is not None:
        await edit(text)


async def _edit_status_message(message: Message, text: str) -> bool:
    """Edit the status message. Returns True only when Telegram confirmed that the
    message now shows `text` (edited, or "message is not modified")."""
    edit = getattr(message, "edit_text", None)
    if edit is None:
        return False
    try:
        await edit(text)
        return True
    except TelegramBadRequest as exc:
        if "message is not modified" in str(exc):
            return True  # it already shows exactly this text
        logger.exception("Unexpected error during progress status edit")
    except TelegramNetworkError:
        logger.warning("Telegram request failed during progress status edit", exc_info=True)
    except Exception:  # pragma: no cover - defensive boundary
        logger.exception("Unexpected error during progress status edit")
    return False


async def _update_save_progress(
    message: Message,
    event: JournalSaveProgress,
    lang: str | None,
    last_text: list[str | None] | None = None,
) -> None:
    text = _save_progress_text(event, lang)
    if text is None:
        return
    if last_text is not None and text == last_text[0]:
        return  # already confirmed on screen; Telegram would reject the same text
    confirmed = await _edit_status_message(message, text)
    if confirmed and last_text is not None:
        # Remember only confirmed text: after a failed edit the next event with the
        # same text must try again.
        last_text[0] = text


def _save_progress_text(
    event: JournalSaveProgress,
    lang: str | None,
) -> str | None:
    if event.event == "repo_sync_blocked":
        return messages.t("repo_sync_blocked", lang)
    git_line = (
        [messages.t("progress_git_syncing", lang)] if event.git_enabled else []
    )
    if event.event == "note_written":
        return _progress_status(
            [
                messages.t("progress_note_written", lang),
                messages.t("progress_note_processing", lang),
                *git_line,
            ]
        )
    if event.event == "note_processed":
        summary = _format_note_enrichment_status(event.note_run, lang)
        return _progress_status(
            [
                messages.t("progress_note_written", lang),
                messages.t("progress_note_processed", lang).format(summary=summary),
                *git_line,
            ]
        )
    if event.event == "note_failed":
        return _progress_status(
            [
                messages.t("progress_note_written", lang),
                messages.t("progress_note_failed", lang),
                *git_line,
            ]
        )
    if event.event == "final":
        return _final_progress_status(
            _format_note_enrichment_status(event.note_run, lang),
            event.enrichment_failed,
            synced=bool(event.synced) if event.git_enabled else None,
            lang=lang,
        )
    return None


def _progress_status(lines: Iterable[str]) -> str:
    return "\n".join(lines)


def _format_note_enrichment_status(
    result: NoteEnrichmentRun | None, lang: str | None = None
) -> str:
    if result is None or not result.results:
        return messages.t("progress_note_summary", lang).format(
            mood=messages.mood_label("neutral", lang),
            confidence=0.0,
            topics="",
        )
    latest = result.results[-1]
    mood = latest.mood
    confidence = latest.mood_confidence
    topics = ", ".join(
        messages.topic_label(topic, lang) for topic in latest.topics
    )
    return messages.t("progress_note_summary", lang).format(
        mood=messages.mood_label(mood, lang),
        confidence=confidence,
        topics=topics,
    )


def _final_progress_status(
    enrichment_summary: str | None,
    enrichment_failed: bool,
    *,
    synced: bool | None,
    lang: str | None = None,
) -> str:
    """Render the final progress status; synced=None means Git sync is disabled."""
    if enrichment_failed:
        enrichment_line = messages.t("progress_note_failed", lang)
    else:
        enrichment_line = (
            messages.t("progress_note_processed", lang).format(
                summary=enrichment_summary
            )
            if enrichment_summary
            else messages.t("progress_note_processed", lang).format(
                summary=messages.t("progress_note_summary", lang).format(
                    mood=messages.mood_label("neutral", lang),
                    confidence=0.0,
                    topics="",
                )
            )
        )
    lines = [messages.t("progress_note_written", lang), enrichment_line]
    if synced is not None:
        lines.append(
            messages.t("progress_git_synced", lang)
            if synced
            else messages.t("progress_git_local_only", lang)
        )
    return _progress_status(lines)


def _unique_paths(paths: list[Path]) -> list[Path]:
    unique: list[Path] = []
    seen: set[Path] = set()
    for path in paths:
        if path in seen:
            continue
        seen.add(path)
        unique.append(path)
    return unique


async def _today_note_path_if_exists(settings: Settings) -> Path | None:
    current = datetime.now(settings.timezone)
    note_path = daily_note_path(settings.journal_dir, current, settings.timezone)
    return note_path if note_path.exists() else None


@router.callback_query(
    F.data == EDIT_CALLBACK, StateFilter(VoiceStates.waiting_decision)
)
async def edit_voice(callback: CallbackQuery, state: FSMContext) -> None:
    lang = _user_lang(callback.from_user.id if callback.from_user else None)
    await _safe_respond("edit voice callback answer", callback.answer)
    if callback.message:
        await _safe_respond(
            "edit voice remove markup",
            lambda: callback.message.edit_reply_markup(reply_markup=None),
        )
        await _safe_respond(
            "edit voice prompt",
            lambda: callback.message.answer(messages.t("voice_prompt_edit", lang)),
        )
    await state.set_state(VoiceStates.waiting_edit)


@router.callback_query(
    F.data == CANCEL_CALLBACK, StateFilter(VoiceStates.waiting_decision)
)
async def cancel_voice(callback: CallbackQuery, state: FSMContext) -> None:
    await _safe_respond("cancel voice callback answer", callback.answer)
    if callback.message:
        await _safe_respond("cancel voice delete message", callback.message.delete)
    await state.clear()
