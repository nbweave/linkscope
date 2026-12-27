"""Small, secret-free input primitives. No pipeline algorithms or network access."""

from __future__ import annotations

import ipaddress
import json
import os
import re
import unicodedata
from decimal import Decimal, InvalidOperation
from pathlib import Path, PureWindowsPath
from typing import Any
from urllib.parse import urlsplit

MAX_JSON_BYTES = 65_536
TARGET_NAMES = ("starter", "standard", "growth", "scale")


class LaunchError(Exception):
    """Only fixed, nonsecret diagnostics may cross the terminal boundary."""


def text(value: Any, *, limit: int = 1000) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise LaunchError("Expected bounded nonempty text.")
    if any(unicodedata.category(char) in {"Cc", "Cf", "Cs"} for char in value):
        raise LaunchError("Control or invisible formatting characters are not allowed in inputs.")
    return value.strip()


def domain(value: Any) -> str:
    """Accept a DNS host or root HTTP(S) URL, never credentials, IPs or CLI flags."""
    raw = text(value, limit=2048)
    if "\\" in raw or any(char.isspace() for char in raw):
        raise LaunchError("Use a DNS domain or its root HTTP(S) URL.")
    try:
        parsed = urlsplit(raw if "://" in raw else "//" + raw)
        if (
            parsed.scheme not in ("", "http", "https")
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port is not None
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError
        host = (parsed.hostname or "").rstrip(".").encode("idna").decode("ascii").lower()
        if host.startswith("www."):
            host = host[4:]
        if len(host) > 253 or "." not in host:
            raise ValueError
        if not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", p) for p in host.split(".")):
            raise ValueError
        try:
            ipaddress.ip_address(host)
        except ValueError:
            return host
        raise ValueError
    except (ValueError, UnicodeError):
        raise LaunchError("Invalid domain; remove credentials, port, path and query.") from None


def money(value: Any) -> str:
    """Validate operator money; deliberately do not calculate tariff quantities."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        raise LaunchError("Money must be a positive decimal amount.")
    try:
        amount = Decimal(str(value))
        if not amount.is_finite() or not 0 < amount <= Decimal("1000000000"):
            raise ValueError
        if amount != amount.quantize(Decimal("0.01")):
            raise ValueError
        return format(amount, ".2f")
    except (InvalidOperation, ValueError):
        raise LaunchError("Money must be positive, finite and have at most two decimal places.") from None


def tariff_targets(
    value: Any,
    *,
    tier_order: tuple[str, ...] | list[str] | None = None,
) -> dict[str, str]:
    expected = tuple(tier_order) if tier_order is not None else TARGET_NAMES
    if not isinstance(value, dict) or set(value) != set(expected):
        raise LaunchError(f"Supply monetary targets for exactly {', '.join(expected)}.")
    result = {name: money(value[name]) for name in expected}
    amounts = [Decimal(result[name]) for name in expected]
    if amounts != sorted(amounts):
        raise LaunchError("Monetary targets must be non-decreasing in canonical order.")
    return result


def integer(value: Any, low: int, high: int) -> int:
    if type(value) is not int or not low <= value <= high:
        raise LaunchError("Integer input is outside its permitted range.")
    return value


def path_syntax(raw: str, *, windows: bool) -> None:
    """Pure native-syntax guard; tests of another OS are simulations only."""
    parsed = PureWindowsPath(raw)
    if parsed.drive.startswith("\\\\") or raw.startswith("//"):
        raise LaunchError("Use a local directory, not a network or device path.")
    if not windows and (parsed.drive or "\\" in raw):
        raise LaunchError("Use a path native to this operating system.")
    if windows and (
        bool(parsed.drive) != bool(parsed.root)
        or (parsed.drive and not re.fullmatch(r"[A-Za-z]:", parsed.drive))
    ):
        raise LaunchError("Use a relative path or a fully qualified local drive path.")
    reserved = {
        "CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$",
        *(f"COM{i}" for i in "123456789¹²³"),
        *(f"LPT{i}" for i in "123456789¹²³"),
    }
    parts = parsed.parts[1:] if parsed.anchor else parsed.parts
    for part in parts:
        if part in (".", ".."):
            continue
        if (
            part.split(".", 1)[0].upper() in reserved
            or part.endswith((".", " "))
            or any(char in '<>:"|?*' for char in part)
        ):
            raise LaunchError("Reserved path components, devices and alternate streams are not supported.")


def local_path(value: Any, *, base: Path | None = None) -> Path:
    """Local trusted filesystem only; refuse links/junctions before normalizing dots."""
    original = str(value) if isinstance(value, Path) else value
    raw = text(original, limit=4096)
    if raw != original:
        raise LaunchError("Do not use leading or trailing whitespace in a path.")
    path_syntax(raw, windows=os.name == "nt")
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = (base or Path.cwd()) / path
    # Check the original traversal: abspath alone would conceal link/../output.
    for item in (path, *path.parents):
        if item.is_symlink() or item.is_junction():
            raise LaunchError("Symlink and junction paths are not accepted for launch inputs or outputs.")
    path = Path(os.path.abspath(path))
    path_syntax(str(path), windows=os.name == "nt")
    return path


def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise LaunchError("Duplicate JSON fields are not allowed.")
        result[key] = value
    return result


def _constant(_value: str) -> None:
    raise LaunchError("Non-finite JSON numbers are not allowed.")


def read_json(path: Path, *, max_bytes: int = MAX_JSON_BYTES) -> Any:
    try:
        path = local_path(path)
        if not path.is_file():
            raise LaunchError("JSON input must be an existing regular local file.")
        with path.open("rb") as stream:
            payload = stream.read(max_bytes + 1)
        if len(payload) > max_bytes:
            raise LaunchError("JSON input exceeds its size limit.")
        return json.loads(payload.decode("utf-8"), object_pairs_hook=_pairs, parse_constant=_constant)
    except (OSError, UnicodeError, ValueError, RecursionError):
        raise LaunchError("Cannot read valid bounded JSON input.") from None


def write_new_json(path: Path, value: Any) -> None:
    """Exclusive create; never update a pipeline manifest or replace an existing file."""
    try:
        path = local_path(path)
        encoded = json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(encoded)
    except (OSError, ValueError, TypeError):
        raise LaunchError("Cannot create input record; existing files are never overwritten.") from None


def new_directory(path: Path) -> Path:
    path = local_path(path)
    try:
        path.mkdir(parents=True, exist_ok=False)
    except OSError:
        raise LaunchError("Choose a new local run directory; existing runs are never overwritten.") from None
    return path
