"""Telegram rejects an edit that does not change the message text ("message is not
modified"). With Git sync disabled the final progress status equals the previous
one, so the bot must skip that edit and never log an error for it."""

import asyncio
import logging
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError

from dairy_bot.handlers import journal
from dairy_bot.services import storage
from dairy_bot.services.enrichment_schemas import Mood, NoteEnrichment, Topic
from dairy_bot.services.git_sync import GitService
from dairy_bot.texts import LANG_RU

TZ = ZoneInfo("Europe/Vienna")
NOW = datetime(2026, 6, 16, 21, 55, tzinfo=TZ)


class FrozenDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW.replace(tzinfo=None) if tz is None else NOW.astimezone(tz)


class FakeSettings:
    def __init__(self, journal_dir: Path):
        self.journal_dir = journal_dir
        self.timezone = TZ
        self.toc_enabled = False
        self.toc_filename = "table_of_contents.md"
        self.toc_extra_dirs = []
        self.toc_model = "test/model"
        self.toc_max_tags = 5
        self.enrichment_enabled = True
        self.enrichment_db_path = journal_dir.parent / "state" / "enrichment.sqlite3"


class FakeState:
    def __init__(self):
        self.data = {}

    async def clear(self):
        self.data.clear()

    async def set_state(self, state):
        pass

    async def update_data(self, **kwargs):
        self.data.update(kwargs)

    async def get_data(self):
        return dict(self.data)


class TelegramLikeSentMessage:
    """Behaves like Telegram: editing to the same text raises TelegramBadRequest."""

    def __init__(self, text: str):
        self.text = text
        self.edits: list[str] = []

    async def edit_text(self, text, **kwargs):
        if text == self.text:
            raise TelegramBadRequest(
                method=None,
                message="Bad Request: message is not modified: specified new message content "
                "and reply markup are exactly the same",
            )
        self.text = text
        self.edits.append(text)
        return self


class FakeMessage:
    def __init__(self, text: str):
        self.text = text
        self.answers: list[TelegramLikeSentMessage] = []
        self.from_user = SimpleNamespace(id=123)

    async def answer(self, text, **kwargs):
        sent = TelegramLikeSentMessage(text)
        self.answers.append(sent)
        return sent


class FakeNoteClient:
    async def enrich_note(self, text: str) -> NoteEnrichment:
        return NoteEnrichment(
            gist="A synthetic note.",
            mood_evidence="Calm wording.",
            mood=Mood.calm,
            mood_confidence=0.77,
            topics=[Topic.reflection],
        )

    async def embed_note(self, text: str) -> list[float]:
        return [0.1, 0.2]


class FakeGit:
    """Git enabled: the final status differs ("Synced with git")."""

    enabled = True

    def prepare_for_write(self):
        pass

    def commit_and_push(self, paths):
        return SimpleNamespace(pushed=True, enabled=True)


def _setup(tmp_path, monkeypatch, lang=None):
    monkeypatch.setattr(journal, "datetime", FrozenDateTime)
    monkeypatch.setattr(storage, "datetime", FrozenDateTime)
    monkeypatch.setattr(journal, "build_enrichment_client", lambda settings: FakeNoteClient())
    if lang:
        monkeypatch.setattr(journal, "get_language", lambda user_id: lang)
    root = tmp_path / "vault" / "09 Journal"
    root.mkdir(parents=True)
    return root, FakeSettings(root)


def _errors(caplog):
    return [r for r in caplog.records if r.levelno >= logging.ERROR]


def test_git_disabled_progress_skips_unchanged_final_edit(tmp_path, monkeypatch, caplog):
    root, settings = _setup(tmp_path, monkeypatch)
    message = FakeMessage("Synthetic entry")
    caplog.set_level(logging.DEBUG)

    asyncio.run(journal.handle_text(message, FakeState(), settings, GitService(root, enabled=False)))

    status = message.answers[0]
    assert status.edits == [
        "✅ Note written to file\n⏳ Processing note with LLM...",
        "✅ Note written to file\n✅ LLM processed note. Mood: calm (0.77), topics: reflection",
    ]
    assert _errors(caplog) == []


def test_git_disabled_progress_russian_no_error(tmp_path, monkeypatch, caplog):
    root, settings = _setup(tmp_path, monkeypatch, lang=LANG_RU)
    message = FakeMessage("Синтетическая запись")
    caplog.set_level(logging.DEBUG)

    asyncio.run(journal.handle_text(message, FakeState(), settings, GitService(root, enabled=False)))

    assert message.answers[0].text.startswith("✅ Заметка записана в файл\n✅ Заметка обработана LLM.")
    assert all(a != b for a, b in zip(message.answers[0].edits, message.answers[0].edits[1:]))
    assert _errors(caplog) == []


class FlakyTelegramSentMessage(TelegramLikeSentMessage):
    """The first attempt to show the LLM result fails with a network error."""

    def __init__(self, text: str):
        super().__init__(text)
        self.attempts: list[str] = []
        self.failed_once = False

    async def edit_text(self, text, **kwargs):
        self.attempts.append(text)
        if "LLM processed" in text and not self.failed_once:
            self.failed_once = True
            raise TelegramNetworkError(method=None, message="temporary outage")
        return await super().edit_text(text, **kwargs)


class FlakyMessage(FakeMessage):
    async def answer(self, text, **kwargs):
        sent = FlakyTelegramSentMessage(text)
        self.answers.append(sent)
        return sent


def test_git_disabled_failed_result_edit_is_retried_by_final_event(tmp_path, monkeypatch, caplog):
    root, settings = _setup(tmp_path, monkeypatch)
    message = FlakyMessage("Synthetic entry")
    caplog.set_level(logging.DEBUG)

    asyncio.run(journal.handle_text(message, FakeState(), settings, GitService(root, enabled=False)))

    status = message.answers[0]
    processed = "✅ Note written to file\n✅ LLM processed note. Mood: calm (0.77), topics: reflection"
    # note_processed edit failed (network), the final event with the same text retried it
    assert status.attempts == [
        "✅ Note written to file\n⏳ Processing note with LLM...",
        processed,
        processed,
    ]
    assert status.text == processed  # the user ends up with the result, not "processing..."
    assert _errors(caplog) == []  # the network failure is a warning, not an error


def test_git_enabled_progress_unchanged(tmp_path, monkeypatch, caplog):
    root, settings = _setup(tmp_path, monkeypatch)
    message = FakeMessage("Synthetic entry")
    caplog.set_level(logging.DEBUG)

    asyncio.run(journal.handle_text(message, FakeState(), settings, FakeGit()))

    assert message.answers[0].edits == [
        "✅ Note written to file\n⏳ Processing note with LLM...\n⏳ Syncing with git...",
        "✅ Note written to file\n✅ LLM processed note. Mood: calm (0.77), topics: reflection\n⏳ Syncing with git...",
        "✅ Note written to file\n✅ LLM processed note. Mood: calm (0.77), topics: reflection\n✅ Synced with git",
    ]
    assert _errors(caplog) == []


def test_safe_request_treats_not_modified_as_benign(caplog):
    caplog.set_level(logging.DEBUG)

    async def not_modified():
        raise TelegramBadRequest(method=None, message="Bad Request: message is not modified")

    assert asyncio.run(journal._safe_telegram_request("progress status edit", not_modified)) is None
    assert _errors(caplog) == []


def test_safe_request_still_logs_other_bad_requests(caplog):
    async def other_bad_request():
        raise TelegramBadRequest(method=None, message="Bad Request: message to edit not found")

    assert asyncio.run(journal._safe_telegram_request("progress status edit", other_bad_request)) is None
    assert len(_errors(caplog)) == 1
