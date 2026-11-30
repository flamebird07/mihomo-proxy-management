"""Atomic, mode-0600 file writes and strict permission checks.

Rules enforced here:

* secret files are written as ``tmp in the same directory`` -> ``0600`` ->
  ``os.replace`` (atomic on the same filesystem)
* temporary directories get a random name and mode ``0700``
* secret *inputs* must be a regular file, must not be a symlink, must be owned
  by root for the system profile and must have zero group/other permission bits
* text is normalised to UTF-8, no BOM, LF endings
"""

from __future__ import annotations

import contextlib
import errno
import os
import secrets
import shutil
import stat
from typing import Callable, Iterator

from .errors import FailClosed

TEXT_MODE = 0o600
DIR_MODE = 0o700


def strip_bom(text: str) -> str:
    """Remove a leading BOM and normalise CRLF/CR to LF."""
    if text.startswith("\ufeff"):
        text = text[1:]
    return text.replace("\r\n", "\n").replace("\r", "\n")


def normalize_text(text: str) -> str:
    """BOM-free, LF-only, guaranteed trailing newline."""
    text = strip_bom(text)
    if text and not text.endswith("\n"):
        text += "\n"
    return text


def tmp_name(prefix: str = "tmp") -> str:
    return f"{prefix}.{secrets.token_hex(8)}"


@contextlib.contextmanager
def secure_tempdir(parent: str, prefix: str = "staging") -> Iterator[str]:
    """Create a ``0700`` directory with a random name under ``parent``."""
    os.makedirs(parent, exist_ok=True)
    os.chmod(parent, DIR_MODE)
    path = os.path.join(parent, tmp_name(prefix))
    os.mkdir(path, DIR_MODE)
    os.chmod(path, DIR_MODE)
    try:
        yield path
    finally:
        with contextlib.suppress(FileNotFoundError):
            shutil.rmtree(path, ignore_errors=True)


def write_atomic(path: str, content: str | bytes, *, mode: int = 0o644, mkdir: bool = True) -> None:
    """Write ``content`` then atomically replace ``path`` with mode ``mode``."""
    directory = os.path.dirname(path) or "."
    if mkdir:
        os.makedirs(directory, exist_ok=True)
    if isinstance(content, str):
        data = normalize_text(content).encode("utf-8")
    else:
        data = content
    tmp = os.path.join(directory, tmp_name(".mpm"))
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
        os.chmod(path, mode)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise


def read_text_strict(path: str) -> str:
    try:
        with open(path, "rb") as handle:
            raw = handle.read()
    except FileNotFoundError as exc:
        raise FailClosed(f"missing file: {path}") from exc
    except OSError as exc:
        raise FailClosed(f"cannot read file: {path} ({_errno_name(exc)})") from exc
    try:
        return strip_bom(raw.decode("utf-8"))
    except UnicodeDecodeError as exc:
        raise FailClosed(f"file is not valid UTF-8: {path}") from exc


def _errno_name(exc: OSError) -> str:
    if isinstance(exc, PermissionError) or getattr(exc, "errno", None) == errno.EACCES:
        return "EACCES"
    if getattr(exc, "errno", None) == errno.EPERM:
        return "EPERM"
    return f"errno={getattr(exc, 'errno', '?')}"


def check_secret_input(path: str, *, require_root_owned: bool = True) -> os.stat_result:
    """Fail closed unless ``path`` is a safe secret input file."""
    if not os.path.exists(path) and not os.path.islink(path):
        raise FailClosed(f"secret input not found: {path}")
    if os.path.islink(path):
        raise FailClosed(f"refusing symlinked secret input: {path}")
    if not os.path.isfile(path):
        raise FailClosed(f"secret input is not a regular file: {path}")
    info = os.stat(path, follow_symlinks=False)
    if stat.S_IMODE(info.st_mode) & 0o077:
        raise FailClosed(
            "secret input permissions too wide: %s (mode %o, need no group/other bits)"
            % (path, stat.S_IMODE(info.st_mode))
        )
    if require_root_owned and (info.st_uid != 0 or info.st_gid != 0):
        raise FailClosed(
            f"secret input must be owned by root:wheel for the system profile: {path}"
        )
    return info


def check_output_mode(path: str, *, max_mode: int = 0o600) -> None:
    """Assert the on-disk mode is no wider than ``max_mode``."""
    if not os.path.exists(path):
        raise FailClosed(f"expected file missing: {path}")
    mode = stat.S_IMODE(os.stat(path).st_mode)
    extra = mode & ~max_mode
    if extra:
        raise FailClosed(
            "file permission too wide: %s (mode %o, extra bits %o)" % (path, mode, extra)
        )


def ensure_dir(path: str, mode: int) -> None:
    """Create ``path`` (parents included) and force its mode."""
    os.makedirs(path, exist_ok=True)
    os.chmod(path, mode)


# ---- dir-fd anchored access (TOCTOU / symlink / FIFO safe) -----------------

_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)


def _errno_name(exc: OSError) -> str:
    try:
        return errno.errorcode.get(exc.errno or 0, "EIO")
    except Exception:
        return "EIO"


def _relative_parts(anchor: str, path: str) -> tuple[str, list[str], str]:
    """``(anchor_abs, components_below_anchor, basename)`` - never escapes."""
    base = os.path.abspath(anchor)
    target = os.path.abspath(path)
    if target == base:
        raise FailClosed("the trusted anchor cannot be the target itself")
    prefix = base.rstrip(os.sep) + os.sep
    if not target.startswith(prefix):
        raise FailClosed("path escapes the trusted anchor")
    relative = os.path.relpath(os.path.dirname(target), base)
    components = [] if relative == "." else relative.split(os.sep)
    return base, components, os.path.basename(target)


def open_parent_beneath(anchor: str, path: str) -> tuple[int, str]:
    """Open ``path``'s parent directory anchored below ``anchor``.

    Every component is opened relative to the previous directory descriptor
    with ``O_NOFOLLOW|O_DIRECTORY``, so a symlink swapped in after an earlier
    check is never followed and the caller's later operations cannot be
    redirected.  The returned descriptor must be closed by the caller.
    """
    base, components, name = _relative_parts(anchor, path)
    if not name:
        raise FailClosed("path has no file name")
    flags = os.O_RDONLY | _O_DIRECTORY | _NOFOLLOW
    try:
        descriptor = os.open(base, flags)
    except OSError as exc:
        raise FailClosed(f"cannot open the trusted anchor ({_errno_name(exc)})") from exc
    try:
        for part in components:
            try:
                child = os.open(part, flags, dir_fd=descriptor)
            except FileNotFoundError as exc:
                raise FailClosed("parent directory is missing") from exc
            except OSError as exc:
                raise FailClosed(
                    f"refusing a symlinked or unsafe parent directory ({_errno_name(exc)})"
                ) from exc
            os.close(descriptor)
            descriptor = child
        return descriptor, name
    except BaseException:
        os.close(descriptor)
        raise


def ensure_dir_beneath(anchor: str, path: str, mode: int) -> None:
    """Create ``path`` below ``anchor`` component by component, symlink-safe.

    Each missing component is created relative to the directory descriptor of
    its (already verified) parent, so a link planted between validation and
    creation can never redirect the mkdir.  Only the final directory gets
    ``mode``; parents are created ``0755``.
    """
    base, components, name = _relative_parts(anchor, path)
    flags = os.O_RDONLY | _O_DIRECTORY | _NOFOLLOW
    try:
        descriptor = os.open(base, flags)
    except OSError as exc:
        raise FailClosed(f"cannot open the trusted anchor ({_errno_name(exc)})") from exc
    try:
        for part in [*components, name]:
            try:
                child = os.open(part, flags, dir_fd=descriptor)
            except FileNotFoundError:
                try:
                    os.mkdir(part, 0o755, dir_fd=descriptor)
                    child = os.open(part, flags, dir_fd=descriptor)
                except OSError as exc:
                    raise FailClosed(
                        f"cannot create a managed directory ({_errno_name(exc)})"
                    ) from exc
            except OSError as exc:
                raise FailClosed(
                    f"refusing an unsafe managed directory ({_errno_name(exc)})"
                ) from exc
            os.close(descriptor)
            descriptor = child
        os.fchmod(descriptor, mode)
    except BaseException:
        os.close(descriptor)
        raise
    os.close(descriptor)


def read_regular_beneath(
    anchor: str,
    path: str,
    *,
    max_bytes: int,
    validate: "Callable[[os.stat_result], None] | None" = None,
) -> bytes:
    """Read a regular file below ``anchor`` without ever blocking on a FIFO.

    ``O_NONBLOCK`` makes a FIFO open return immediately; the ``fstat`` that
    follows then rejects it (and any other non-regular target) before a single
    byte is read.  ``validate`` runs on that ``fstat`` result (ownership, mode)
    while the descriptor is still open, so a replace cannot slip in between the
    check and the read.
    """
    descriptor, name = open_parent_beneath(anchor, path)
    try:
        flags = os.O_RDONLY | _NOFOLLOW | _NONBLOCK
        try:
            file_fd = os.open(name, flags, dir_fd=descriptor)
        except OSError as exc:
            raise FailClosed(f"cannot open the file ({_errno_name(exc)})") from exc
        try:
            info = os.fstat(file_fd)
            if not stat.S_ISREG(info.st_mode):
                raise FailClosed("refusing a non-regular file")
            if validate is not None:
                validate(info)
            if info.st_size > max_bytes:
                raise FailClosed(f"file exceeds {max_bytes} bytes")
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = os.read(file_fd, 65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise FailClosed(f"file exceeds {max_bytes} bytes")
                chunks.append(chunk)
            return b"".join(chunks)
        finally:
            os.close(file_fd)
    finally:
        os.close(descriptor)


def write_atomic_beneath(
    anchor: str,
    path: str,
    content: str | bytes,
    *,
    mode: int,
    validate: "Callable[[os.stat_result], None] | None" = None,
    validate_parent: "Callable[[os.stat_result], None] | None" = None,
) -> None:
    """Atomically replace ``path`` below ``anchor`` (symlink/FIFO safe).

    An existing target must be a regular file: replacing a FIFO or a device
    node is refused instead of silently unlinking it.  ``validate`` runs on the
    ``fstat`` of the *same open descriptor* that was just written and
    ``fchmod``-ed, *before* the atomic replace, so ownership/mode are checked
    with no window in which a swap could land between the write and the check.
    """
    data = normalize_text(content).encode("utf-8") if isinstance(content, str) else content
    descriptor, name = open_parent_beneath(anchor, path)
    try:
        if validate_parent is not None:
            validate_parent(os.fstat(descriptor))
        try:
            existing = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
        except FileNotFoundError:
            existing = None
        if existing is not None and not stat.S_ISREG(existing.st_mode):
            raise FailClosed("refusing to replace a non-regular target")
        tmp = tmp_name(".mpm")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW
        file_fd = os.open(tmp, flags, mode, dir_fd=descriptor)
        try:
            with os.fdopen(file_fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
                # Check the very descriptor we wrote: fchmod first so the
                # validated mode is the installed mode (umask cannot skew it).
                os.fchmod(handle.fileno(), mode)
                if validate is not None:
                    validate(os.fstat(handle.fileno()))
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp, dir_fd=descriptor)
            raise
        os.replace(tmp, name, src_dir_fd=descriptor, dst_dir_fd=descriptor)
    finally:
        os.close(descriptor)


def is_noop(path: str, content: str | bytes, *, mode: int) -> bool:
    """True when the file already holds exactly ``content`` at ``mode``."""
    if not os.path.isfile(path):
        return False
    try:
        with open(path, "rb") as handle:
            existing = handle.read()
    except OSError:
        return False
    expected = normalize_text(content).encode("utf-8") if isinstance(content, str) else content
    if existing != expected:
        return False
    try:
        return stat.S_IMODE(os.stat(path).st_mode) == mode
    except OSError:
        return False


def remove_if_present(path: str) -> bool:
    try:
        if os.path.islink(path) or os.path.isfile(path):
            os.unlink(path)
            return True
        if os.path.isdir(path):
            shutil.rmtree(path)
            return True
    except FileNotFoundError:
        return False
    return False


def temp_path_in(directory: str, prefix: str = ".mpm") -> str:
    return os.path.join(directory, tmp_name(prefix))


__all__ = [
    "DIR_MODE",
    "TEXT_MODE",
    "check_output_mode",
    "check_secret_input",
    "ensure_dir",
    "is_noop",
    "normalize_text",
    "read_text_strict",
    "remove_if_present",
    "secure_tempdir",
    "strip_bom",
    "temp_path_in",
    "tmp_name",
    "write_atomic",
]
