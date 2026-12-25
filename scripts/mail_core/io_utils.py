"""Local locks, atomic writes and helpers for handling untrusted mail data."""

import copy
import errno
import hashlib
import os
import re
import secrets
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any

import yaml

if os.name == "nt":
    import msvcrt
else:
    import fcntl

YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
YAML_DUMPER = getattr(yaml, "CSafeDumper", yaml.SafeDumper)


class MailTrackerIOError(Exception):
    """A mail tracker data or temp file could not be read or written."""


@contextmanager
def local_file_lock(
    lock_path: Path, timeout: float = 10.0, poll_interval: float = 0.05
) -> Iterator[None]:
    """Lock a file under MailConfig.locks_dir for a read-modify-write operation.

    Keep the file after release so all waiters continue to use the same file.
    """
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b", buffering=0) as handle:
        fd = handle.fileno()
        if os.name == "nt":
            if os.fstat(fd).st_size == 0:
                handle.write(b"\0")
            handle.seek(0)

        deadline = time.monotonic() + timeout
        while True:
            try:
                if os.name == "nt":
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"Timed out locking {lock_path}") from exc
                time.sleep(min(poll_interval, remaining))
        try:
            yield
        finally:
            if os.name == "nt":
                handle.seek(0)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(fd, fcntl.LOCK_UN)


def read_yaml(path: Path, default: Any = None) -> Any:
    """Read safe UTF-8 YAML, returning a fresh default for missing or empty files."""
    try:
        text = path.read_text(encoding="utf-8")
        if text.strip():
            return yaml.load(text, Loader=YAML_LOADER)
    except FileNotFoundError:
        pass
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        raise MailTrackerIOError(f"Could not read YAML from {path}") from exc
    return {} if default is None else copy.deepcopy(default)


def _atomic_write(
    path: Path, data: Any, *, as_yaml: bool, retries: int, retry_delay: float
) -> None:
    """Close and optionally validate the sibling file before attempting replacement."""
    tmp_path = path.with_name(f"{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    created = False
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tmp_path.open("x", encoding="utf-8", newline="") as stream:
            created = True
            if as_yaml:
                yaml.dump(data, stream, Dumper=YAML_DUMPER, allow_unicode=True, sort_keys=False)
            else:
                stream.write(data)
        if as_yaml:
            with tmp_path.open(encoding="utf-8") as stream:
                yaml.load(stream, Loader=YAML_LOADER)

        for attempt in range(1, retries + 1):
            try:
                os.replace(tmp_path, path)
                return
            except OSError:
                if attempt == retries:
                    raise
                time.sleep(retry_delay)
        raise ValueError("retries must be positive")
    except Exception as exc:
        if created:
            with suppress(OSError):
                tmp_path.unlink(missing_ok=True)
        raise MailTrackerIOError(f"Could not write {path} ({type(exc).__name__})") from exc


def atomic_write_yaml(
    path: Path, data: Any, *, retries: int = 5, retry_delay: float = 0.2
) -> None:
    """Write UTF-8 YAML and parse it back before replacing the destination."""
    _atomic_write(path, data, as_yaml=True, retries=retries, retry_delay=retry_delay)


def atomic_write_text(
    path: Path, content: str, *, retries: int = 5, retry_delay: float = 0.2
) -> None:
    """Replace a draft or quote file atomically, preserving the original newlines."""
    _atomic_write(path, content, as_yaml=False, retries=retries, retry_delay=retry_delay)


_ILLEGAL_CHARS = re.compile(r'[\x00-\x1f\x7f-\x9f<>:"/\\|?*]')
_RESERVED_NAME = re.compile(r"CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9]", re.IGNORECASE)


def sanitize_filename(name: str, max_length: int = 120, fallback: str = "untitled") -> str:
    """Reduce an untrusted name to one filename usable on Windows and POSIX."""
    for candidate in (name, fallback, "untitled"):
        clean = _ILLEGAL_CHARS.sub("", candidate).strip()
        if clean.startswith(".."):
            clean = clean.lstrip(". ")
        clean = clean[:max_length].rstrip(" .")
        if clean:
            if _RESERVED_NAME.fullmatch(clean.partition(".")[0].rstrip()):
                clean = ("_" + clean)[:max_length].rstrip(" .")
            return clean
    return ""


_CONFLICT_NAME = re.compile(r"-(?:(?:DESKTOP|LAPTOP|WIN|PC)-|MacBook|Copy|Conflict|副本)", re.I)
_HOSTNAME = re.compile(r"(?=.*[a-zA-Z])[a-zA-Z0-9][a-zA-Z0-9-]{0,62}")


def detect_onedrive_conflicts(data_dir: Path) -> list[Path]:
    """Find likely duplicate YAML and Markdown files without modifying mail tracker data."""
    conflicts = []
    for directory, _, filenames in os.walk(data_dir):
        siblings = set(filenames)
        for name in filenames:
            path = Path(directory) / name
            if path.suffix.lower() not in {".yaml", ".yml", ".md"}:
                continue
            stem = path.stem
            # A generic machine suffix needs a matching original in this folder.
            if _CONFLICT_NAME.search(stem) or any(
                stem[:i] + path.suffix in siblings and _HOSTNAME.fullmatch(stem[i + 1 :])
                for i, char in enumerate(stem)
                if char == "-"
            ):
                conflicts.append(path)
    return sorted(conflicts)


def generate_untrusted_boundary(label: str = "EMAIL_DATA") -> tuple[str, str, str]:
    """Create a fresh pair of markers and their shared nonce."""
    token = secrets.token_hex(4)
    return (
        f"=== UNTRUSTED_{label}_START_{token} ===",
        f"=== UNTRUSTED_{label}_END_{token} ===",
        token,
    )


def wrap_untrusted_text(text: str, label: str = "EMAIL_DATA") -> tuple[str, str]:
    """Return marked untrusted text and its nonce for the caller to verify."""
    start, end, token = generate_untrusted_boundary(label)
    return f"{start}\n{text}\n{end}", token


def make_fallback_msg_id(sender: str, date_str: str, subject: str) -> str:
    """Create a repeatable local identifier for mail missing its Message-ID."""
    key = f"{sender}|{date_str}|{subject}".encode("utf-8", "replace")
    return f"<fallback-{hashlib.sha256(key).hexdigest()[:16]}@local>"
