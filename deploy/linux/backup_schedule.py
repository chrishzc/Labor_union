"""Pure renderer and atomic, local timer drop-in publisher; does not run systemd."""
import os
from pathlib import Path
import re
import stat
import tempfile


def timer_override(time_text: str) -> bytes:
    if not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", time_text):
        raise ValueError("backup schedule must be HH:MM")
    return f"[Timer]\nOnCalendar=\nOnCalendar=*-*-* {time_text}:00 Asia/Taipei\n".encode("ascii")


def set_timer_override(folder: Path, time_text: str) -> Path:
    return write_timer_override(folder, timer_override(time_text))


def write_timer_override(folder: Path, data: bytes | None) -> Path:
    folder.mkdir(mode=0o755, exist_ok=True)
    info = folder.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise PermissionError("timer configuration directory is not trusted")
    target = folder / "10-schedule.conf"
    try:
        prior = target.lstat()
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(prior.st_mode) or prior.st_uid != os.geteuid() or prior.st_mode & 0o022:
            raise PermissionError("timer override is not trusted")
    if data is None:
        target.unlink(missing_ok=True)
    else:
        _publish(folder, target, data)
    descriptor = os.open(folder, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    return target


def _publish(folder: Path, target: Path, data: bytes) -> None:
    with tempfile.NamedTemporaryFile(dir=folder, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fchmod(stream.fileno(), 0o644)
            os.fsync(stream.fileno())
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)
