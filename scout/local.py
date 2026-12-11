"""Local configuration and private state paths."""

import os
import stat
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path


class ScoutError(Exception):
    """An error with a safe, operator-facing message."""

    exit_code = 1


@dataclass(frozen=True)
class TelegramConfig:
    api_id: int
    api_hash: str = field(repr=False)
    session_path: Path

    @classmethod
    def from_environment(cls):
        raw_id = os.environ.get("SCOUT_TELEGRAM_API_ID", "")
        api_hash = os.environ.get("SCOUT_TELEGRAM_API_HASH", "")
        if (
            not raw_id.isascii()
            or not raw_id.isdecimal()
            or len(raw_id) > 10
            or not 0 < int(raw_id) < 2**31
            or len(api_hash) != 32
            or any(char not in "0123456789abcdefABCDEF" for char in api_hash)
        ):
            raise ScoutError("Set a valid SCOUT_TELEGRAM_API_ID and SCOUT_TELEGRAM_API_HASH locally.")
        default = Path("secrets/scout.session")
        if os.name == "nt":
            app_data = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
            default = app_data / "Scout" / "secrets" / "scout.session"
        session_path = Path(os.environ.get("SCOUT_TELEGRAM_SESSION_PATH") or default).expanduser().absolute()
        if session_path.suffix != ".session":
            raise ScoutError("SCOUT_TELEGRAM_SESSION_PATH must end in .session.")
        return cls(int(raw_id), api_hash, session_path)


def private_directory(path: Path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise ScoutError("Scout state must be in a private directory.")
    if os.name != "nt" and (info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise ScoutError("Scout state directories must be owned by you and have permissions 0700.")


def private_file(path: Path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ScoutError("Scout state files must be regular files without links.")
    if os.name != "nt" and (info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise ScoutError("Scout state files must be owned by you and have permissions 0600.")


def prepare_database(path: Path):
    private_directory(path.parent)
    for suffix in ("", "-journal", "-wal", "-shm"):
        private_file(path.with_name(path.name + suffix))
    descriptor = os.open(path, os.O_CREAT | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600)
    os.close(descriptor)


@contextmanager
def exclusive_use(path: Path):
    """Keep one Scout process in charge of a database or Telegram session."""
    private_directory(path.parent)
    private_file(path)
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise ScoutError("Another Scout command is using this state. Stop it before retrying.") from None
        yield descriptor
    finally:
        os.close(descriptor)
