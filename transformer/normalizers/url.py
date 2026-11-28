"""Normalize web URLs and recognize profile hosts."""
from __future__ import annotations

import re
from urllib.parse import urlsplit, urlunsplit

_SCHEME = re.compile(r"^[a-z][a-z0-9+.-]*://", re.IGNORECASE)
_HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.IGNORECASE | re.ASCII)
_GITHUB_USERNAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*", re.IGNORECASE | re.ASCII)
_GITHUB_RESERVED = {"orgs", "teams", "marketplace", "features", "pricing"}


def normalize_url(raw: str | None) -> tuple[str | None, float]:
    """Return an HTTPS URL with a normalized host and no trailing path slash."""
    if not isinstance(raw, str):
        return None, 0.0
    url = raw.strip()
    if not url or _invalid_url_chars(url) or any(char.isspace() for char in url):
        return None, 0.0

    try:
        parsed = urlsplit(url if _SCHEME.match(url) else f"https://{url.removeprefix('//')}")
        port = parsed.port
        host = parsed.hostname
    except ValueError:
        return None, 0.0

    if parsed.scheme not in ("http", "https") or not host or parsed.username is not None:
        return None, 0.0
    if ":" in host:
        if not re.fullmatch(r"[a-f0-9:.]+", host):
            return None, 0.0
        authority = f"[{host}]"
    else:
        try:
            authority = host.encode("idna").decode("ascii")
        except UnicodeError:
            return None, 0.0
        labels = authority.removesuffix(".").split(".")
        if (len(labels) < 2 and authority != "localhost") or len(authority.removesuffix(".")) > 253:
            return None, 0.0
        if not all(_HOST_LABEL.fullmatch(label) for label in labels):
            return None, 0.0
    if port is not None:
        authority += f":{port}"
    return urlunsplit(("https", authority, parsed.path.rstrip("/"), parsed.query, parsed.fragment)), 1.0


def classify_url(url: str | None) -> str:
    """Classify by the parsed hostname."""
    if not url:
        return "other"
    try:
        host = (urlsplit(url).hostname or "").rstrip(".")
    except ValueError:
        return "other"
    if host in ("github.com", "www.github.com"):
        return "github"
    if host == "linkedin.com" or host.endswith(".linkedin.com"):
        return "linkedin"
    return "other"


def extract_github_username(url: str) -> str | None:
    """Extract one account name from an HTTP(S) GitHub profile URL."""
    if not isinstance(url, str) or _invalid_url_chars(url) or any(char.isspace() for char in url):
        return None
    try:
        parsed = urlsplit(url)
        invalid = parsed.port is not None or parsed.username is not None
    except ValueError:
        return None
    if invalid or parsed.scheme not in ("http", "https") or classify_url(url) != "github":
        return None
    username = parsed.path.removeprefix("/").removesuffix("/")
    if len(username) > 39 or not _GITHUB_USERNAME.fullmatch(username):
        return None
    return username if username.lower() not in _GITHUB_RESERVED else None


def _invalid_url_chars(url: str) -> bool:
    return any(char == "\\" or ord(char) < 32 or ord(char) == 127 for char in url)
