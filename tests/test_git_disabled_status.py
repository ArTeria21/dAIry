"""GIT_ENABLED=false: the journal is saved locally and the bot must never claim it was synced.

Typical setup: JOURNAL_DIR is a sub-folder of a larger vault that another tool
synchronizes/commits, so the journal directory is not a Git repository at all.
"""

import asyncio
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from dairy_bot.handlers import journal
from dairy_bot.services import storage
from dairy_bot.services.enrichment_schemas import Mood, NoteEnrichment, Topic
from dairy_bot.services.git_sync import GitService
from dairy_bot.services.journal_save import save_entry_with_sync
from dairy_bot.services.toc_service import reconcile_toc
from dairy_bot.texts import LANG_RU

TZ = ZoneInfo("Europe/Vienna")
NOW = datetime(2026, 6, 16, 21, 55, tzinfo=TZ)
SYNC_WORDS = ("git", "sync", "синхрон")


class FrozenDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        if tz is None:
            return NOW.replace(tzinfo=None)
        return NOW.astimezone(tz)


class FakeSettings:
    def __init__(self, journal_dir: Path, *, enrichment_enabled: bool):
        self.journal_dir = journal_dir
        self.timezone = TZ
        self.toc_enabled = False
        self.toc_filename = "table_of_contents.md"
        self.toc_extra_dirs = []
        self.toc_model = "test/model"
        self.toc_max_tags = 5
        self.enrichment_enabled = enrichment_enabled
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


class FakeSentMessage:
    def __init__(self, text: str):
        self.text = text
        self.edits: list[str] = []

    async def edit_text(self, text, **kwargs):
        self.text = text
        self.edits.append(text)
        return self


class FakeMessage:
    def __init__(self, text: str):
        self.text = text
        self.answers: list[FakeSentMessage] = []
        self.from_user = SimpleNamespace(id=123)

    async def answer(self, text, **kwargs):
        sent = FakeSentMessage(text)
        self.answers.append(sent)
        return sent

    async def edit_reply_markup(self, **kwargs):
        return self


class FakeCallback:
    def __init__(self):
        self.answers: list[str] = []
        self.message = FakeMessage("")
        self.from_user = SimpleNamespace(id=123)

    async def answer(self, text=None, **kwargs):
        self.answers.append(text or "")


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


def run(coro):
    return asyncio.run(coro)


def freeze(monkeypatch):
    monkeypatch.setattr(journal, "datetime", FrozenDateTime)
    monkeypatch.setattr(storage, "datetime", FrozenDateTime)


def journal_dir(tmp_path: Path) -> Path:
    # A sub-folder of a bigger vault; neither it nor the vault is a Git repository.
    path = tmp_path / "vault" / "09 Journal"
    path.mkdir(parents=True)
    return path


def all_texts(message: FakeMessage) -> list[str]:
    texts: list[str] = []
    for sent in message.answers:
        texts.append(sent.text)
        texts.extend(sent.edits)
    return texts


def assert_no_sync_claim(texts: list[str]) -> None:
    for text in texts:
        lowered = text.lower()
        assert not any(word in lowered for word in SYNC_WORDS), text


def test_disabled_git_service_reports_disabled_not_pushed(tmp_path):
    service = GitService(journal_dir(tmp_path), enabled=False)

    result = service.commit_and_push([tmp_path / "x.md"])

    assert result.enabled is False
    assert result.pushed is False
    assert service.sync_from_remote() is True
    service.prepare_for_write()  # must not require a repository


def test_enabled_result_defaults_to_enabled():
    from dairy_bot.services.git_sync import GitSyncResult

    assert GitSyncResult(pushed=True).enabled is True


def test_save_returns_saved_state_when_git_disabled(tmp_path, monkeypatch):
    freeze(monkeypatch)
    root = journal_dir(tmp_path)
    settings = FakeSettings(root, enrichment_enabled=False)

    state = run(
        save_entry_with_sync(
            "Synthetic entry", settings, GitService(root, enabled=False), moment=NOW
        )
    )

    assert state == "saved"
    assert "Synthetic entry" in (root / "2026" / "06" / "2026-06-16.md").read_text(
        encoding="utf-8"
    )
    assert not (root / ".git").exists()


def test_text_save_without_enrichment_says_saved_not_synced(tmp_path, monkeypatch):
    freeze(monkeypatch)
    root = journal_dir(tmp_path)
    settings = FakeSettings(root, enrichment_enabled=False)
    message = FakeMessage("Synthetic entry")

    run(journal.handle_text(message, FakeState(), settings, GitService(root, enabled=False)))

    assert len(message.answers) == 1
    assert message.answers[0].text == "✅ Saved."
    assert_no_sync_claim(all_texts(message))


def test_text_save_without_enrichment_russian(tmp_path, monkeypatch):
    freeze(monkeypatch)
    monkeypatch.setattr(journal, "get_language", lambda user_id: LANG_RU)
    root = journal_dir(tmp_path)
    settings = FakeSettings(root, enrichment_enabled=False)
    message = FakeMessage("Синтетическая запись")

    run(journal.handle_text(message, FakeState(), settings, GitService(root, enabled=False)))

    assert message.answers[0].text == "✅ Сохранено."
    assert_no_sync_claim(all_texts(message))


def test_progress_with_enrichment_has_no_git_lines(tmp_path, monkeypatch):
    freeze(monkeypatch)
    monkeypatch.setattr(journal, "build_enrichment_client", lambda settings: FakeNoteClient())
    root = journal_dir(tmp_path)
    settings = FakeSettings(root, enrichment_enabled=True)
    message = FakeMessage("Synthetic entry")

    run(journal.handle_text(message, FakeState(), settings, GitService(root, enabled=False)))

    status = message.answers[0]
    assert status.edits[0] == "✅ Note written to file\n⏳ Processing note with LLM..."
    assert status.text == (
        "✅ Note written to file\n"
        "✅ LLM processed note. Mood: calm (0.77), topics: reflection"
    )
    assert_no_sync_claim(all_texts(message))


def test_progress_with_enrichment_russian_has_no_git_lines(tmp_path, monkeypatch):
    freeze(monkeypatch)
    monkeypatch.setattr(journal, "build_enrichment_client", lambda settings: FakeNoteClient())
    monkeypatch.setattr(journal, "get_language", lambda user_id: LANG_RU)
    root = journal_dir(tmp_path)
    settings = FakeSettings(root, enrichment_enabled=True)
    message = FakeMessage("Синтетическая запись")

    run(journal.handle_text(message, FakeState(), settings, GitService(root, enabled=False)))

    assert message.answers[0].text.splitlines()[0] == "✅ Заметка записана в файл"
    assert_no_sync_claim(all_texts(message))


def test_voice_confirm_without_enrichment_says_saved(tmp_path, monkeypatch):
    freeze(monkeypatch)
    root = journal_dir(tmp_path)
    settings = FakeSettings(root, enrichment_enabled=False)
    state = FakeState()
    callback = FakeCallback()
    run(state.update_data(transcription="Synthetic voice text"))

    run(journal.confirm_voice(callback, state, settings, GitService(root, enabled=False)))

    assert callback.message.answers[-1].text == "✅ Saved."
    assert_no_sync_claim(all_texts(callback.message))


def test_post_factum_save_with_git_disabled(tmp_path, monkeypatch):
    freeze(monkeypatch)
    root = journal_dir(tmp_path)
    settings = FakeSettings(root, enrichment_enabled=False)
    state = FakeState()
    run(journal._set_entry_target_date(state, date(2026, 6, 13)))
    message = FakeMessage("Synthetic post-factum entry")

    run(journal.handle_text(message, state, settings, GitService(root, enabled=False)))

    assert message.answers[0].text == "✅ Saved."
    assert "Synthetic post-factum entry" in (
        root / "2026" / "06" / "2026-06-13.md"
    ).read_text(encoding="utf-8")


def test_toc_disabled_creates_no_toc_files(tmp_path, monkeypatch):
    freeze(monkeypatch)
    root = journal_dir(tmp_path)
    settings = FakeSettings(root, enrichment_enabled=False)
    assert settings.toc_enabled is False

    run(
        journal.handle_text(
            FakeMessage("Synthetic entry"), FakeState(), settings, GitService(root, enabled=False)
        )
    )
    changed = run(reconcile_toc(root, settings))

    assert changed == []
    names = {p.name for p in root.rglob("*")}
    assert "table_of_contents.md" not in names
    assert ".toc_index.json" not in names
    # Only the daily note (and its year/month folders) exist in the journal folder.
    assert sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()) == [
        "2026/06/2026-06-16.md"
    ]
