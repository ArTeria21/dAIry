"""The base Compose file must start the bot without any SSH key; Git over SSH is an opt-in override."""

import os
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).parents[1]
BASE = ROOT / "docker-compose.yml"
OVERRIDE = ROOT / "docker-compose.git-ssh.yml"


def _service(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))["services"]["dairy-bot"]


def _startup_script() -> str:
    command = _service(BASE)["command"]
    assert command[:2] == ["/bin/sh", "-lc"]
    # Compose turns "$$" into a literal "$" before the shell sees the script.
    return command[2].replace("$$", "$")


def test_base_compose_mounts_no_ssh_material():
    service = _service(BASE)
    assert not any("/tmp/ssh" in str(v) for v in service["volumes"])
    assert not any("SSH_KEY_PATH" in str(v) or ".ssh" in str(v) for v in service["volumes"])
    assert "GIT_SSH_COMMAND" not in service["environment"]
    assert "${HOST_JOURNAL_DIR:-/path/to/obsidian/repo}:/data" in service["volumes"]


def test_override_adds_key_known_hosts_and_ssh_command():
    service = _service(OVERRIDE)
    volumes = service["volumes"]
    assert any(v.startswith("${SSH_KEY_PATH:?") and v.endswith(":/tmp/ssh/github_ed25519:ro") for v in volumes)
    assert any(v.endswith(":/tmp/ssh/known_hosts:ro") for v in volumes)
    assert "/tmp/runtime_ssh/github_ed25519" in service["environment"]["GIT_SSH_COMMAND"]


def _run_startup(
    tmp_path: Path,
    *,
    git_enabled: str | None,
    key: str | None,
    known_hosts: bool = True,
    unreadable: list[str] | None = None,
    initial_umask: str = "0022",
    prelude: str = "",
):
    ssh_dir = tmp_path / "ssh"
    runtime = tmp_path / "runtime_ssh"
    ssh_dir.mkdir()
    if key == "file":
        (ssh_dir / "github_ed25519").write_text("synthetic-key\n")
    elif key == "dir":
        (ssh_dir / "github_ed25519").mkdir()
    if known_hosts:
        (ssh_dir / "known_hosts").write_text("synthetic-host\n")
    for name in unreadable or []:
        (ssh_dir / name).chmod(0)
    # The container's initial umask is simulated first; the stand-in for the bot
    # reports the umask it inherits.
    script = f"umask {initial_umask}\n{prelude}\n" + (
        _startup_script()
        .replace("/tmp/runtime_ssh", str(runtime))
        .replace("/tmp/ssh", str(ssh_dir))
        .replace(
            "exec /app/.venv/bin/python src/bot.py", 'echo "BOT_STARTED umask=$(umask)"'
        )
    )
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    if git_enabled is not None:
        env["GIT_ENABLED"] = git_enabled
    proc = subprocess.run(["/bin/sh", "-c", script], env=env, capture_output=True, text=True)
    return proc, runtime


@pytest.mark.parametrize("value", ["false", "False", "FALSE", "0", "no", "off"])
def test_startup_without_key_and_git_disabled_is_silent(tmp_path, value):
    proc, runtime = _run_startup(tmp_path, git_enabled=value, key=None)
    assert proc.returncode == 0
    assert proc.stdout.strip() == "BOT_STARTED umask=0022"
    assert proc.stderr == ""
    assert not runtime.exists()


@pytest.mark.parametrize("value", [None, "true"])
def test_startup_without_key_and_git_enabled_warns_but_starts(tmp_path, value):
    proc, _ = _run_startup(tmp_path, git_enabled=value, key=None)
    assert proc.returncode == 0
    assert proc.stdout.strip() == "BOT_STARTED umask=0022"
    assert "docker-compose.git-ssh.yml" in proc.stderr


def test_startup_with_key_prepares_private_runtime_copy(tmp_path):
    proc, runtime = _run_startup(tmp_path, git_enabled="true", key="file")
    assert proc.returncode == 0
    assert proc.stdout.strip() == "BOT_STARTED umask=0022"
    assert (runtime / "github_ed25519").read_text() == "synthetic-key\n"
    assert (runtime / "known_hosts").read_text() == "synthetic-host\n"
    assert oct((runtime / "github_ed25519").stat().st_mode & 0o777) == "0o600"
    assert oct(runtime.stat().st_mode & 0o777) == "0o700"


def test_startup_with_key_without_known_hosts_still_starts(tmp_path):
    proc, runtime = _run_startup(tmp_path, git_enabled="true", key="file", known_hosts=False)
    assert proc.returncode == 0
    assert (runtime / "github_ed25519").exists()
    assert not (runtime / "known_hosts").exists()


@pytest.mark.parametrize("initial_umask", ["0022", "0002"])
@pytest.mark.parametrize("key", ["file", None])
def test_bot_inherits_original_umask(tmp_path, initial_umask, key):
    # The private umask used for the runtime key copy must not leak into the bot,
    # otherwise new journal files would become owner-only.
    proc, runtime = _run_startup(
        tmp_path, git_enabled="true", key=key, initial_umask=initial_umask
    )
    assert proc.returncode == 0
    assert proc.stdout.strip() == f"BOT_STARTED umask={initial_umask}"
    if key == "file":
        assert oct(runtime.stat().st_mode & 0o777) == "0o700"
        assert oct((runtime / "github_ed25519").stat().st_mode & 0o777) == "0o600"
        assert oct((runtime / "known_hosts").stat().st_mode & 0o777) == "0o600"


def test_runtime_key_is_private_even_with_permissive_umask(tmp_path):
    proc, runtime = _run_startup(tmp_path, git_enabled="true", key="file", initial_umask="0000")
    assert proc.returncode == 0
    assert proc.stdout.strip() == "BOT_STARTED umask=0000"
    assert oct(runtime.stat().st_mode & 0o777) == "0o700"
    assert oct((runtime / "github_ed25519").stat().st_mode & 0o777) == "0o600"


# Shell functions shadow one command so that only that step fails (fault injection).
FAIL_CHMOD_700 = 'chmod() { if [ "$1" = "700" ]; then return 1; fi; command chmod "$@"; }'
FAIL_CHMOD_600 = 'chmod() { if [ "$1" = "600" ]; then return 1; fi; command chmod "$@"; }'
FAIL_MKDIR = "mkdir() { return 1; }"


@pytest.mark.parametrize(
    "prelude", [FAIL_CHMOD_700, FAIL_CHMOD_600, FAIL_MKDIR], ids=["chmod700", "chmod600", "mkdir"]
)
def test_any_failure_while_preparing_the_key_stops_startup(tmp_path, prelude):
    proc, _ = _run_startup(tmp_path, git_enabled="true", key="file", prelude=prelude)
    assert proc.returncode != 0
    assert "BOT_STARTED" not in proc.stdout


@pytest.mark.parametrize(
    "prelude", [FAIL_CHMOD_700, FAIL_CHMOD_600, FAIL_MKDIR], ids=["chmod700", "chmod600", "mkdir"]
)
def test_key_preparation_faults_do_not_affect_startup_without_key(tmp_path, prelude):
    proc, _ = _run_startup(tmp_path, git_enabled="false", key=None, prelude=prelude)
    assert proc.returncode == 0
    assert proc.stdout.strip() == "BOT_STARTED umask=0022"


needs_non_root = pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0, reason="root can read chmod 000 files"
)


@needs_non_root
def test_startup_with_unreadable_key_does_not_start_bot(tmp_path):
    ssh_key = tmp_path / "ssh" / "github_ed25519"
    proc, runtime = _run_startup(tmp_path, git_enabled="true", key="file", unreadable=["github_ed25519"])
    assert proc.returncode != 0
    assert "BOT_STARTED" not in proc.stdout
    assert "Cannot read the mounted SSH key" in proc.stderr
    assert not (runtime / "github_ed25519").exists()
    assert ssh_key.exists()


@needs_non_root
def test_startup_with_unreadable_known_hosts_does_not_start_bot(tmp_path):
    proc, _ = _run_startup(tmp_path, git_enabled="true", key="file", unreadable=["known_hosts"])
    assert proc.returncode != 0
    assert "BOT_STARTED" not in proc.stdout
    assert "Cannot read the mounted known_hosts file" in proc.stderr


def test_startup_with_key_path_that_is_a_directory_fails_clearly(tmp_path):
    proc, _ = _run_startup(tmp_path, git_enabled="true", key="dir")
    assert proc.returncode == 1
    assert "BOT_STARTED" not in proc.stdout
    assert "SSH private key is not a file" in proc.stderr
