"""Best-effort update check against GitHub releases.

Network failures degrade to (None, None); never raises.
"""

import json
import os
import re
import urllib.parse
import urllib.request

from fanalinux.core.persistence import load_json_dict, save_json_dict

REPO = "DavideDonadio/fanalinux"
LATEST_URL = f"https://github.com/{REPO}/releases/latest"
API_URL = f"https://api.github.com/repos/{REPO}/releases/latest"
STATE_PATH = os.path.expanduser("~/.config/fanalinux/update_state.json")


def get_local_version() -> str:
    from fanalinux import __version__
    return __version__


def _parse(tag: str) -> tuple[tuple[int, ...], int, tuple[tuple[int, int | str], ...]]:
    cleaned = tag.strip().lstrip("vV").split("+", 1)[0]
    core, sep, pre = cleaned.partition("-")
    release = []
    for piece in core.split("."):
        digits = "".join(c for c in piece if c.isdigit())
        release.append(int(digits) if digits else 0)
    if not sep or not pre:
        return tuple(release), 1, ()
    pre_tokens: list[tuple[int, int | str]] = []
    for part in re.split(r"[.-]", pre):
        if not part:
            continue
        for tok in re.findall(r"\d+|[A-Za-z]+", part):
            if tok.isdigit():
                pre_tokens.append((0, int(tok)))
            else:
                pre_tokens.append((1, tok.lower()))
    return tuple(release), 0, tuple(pre_tokens)


def is_newer(local: str, remote: str) -> bool:
    """True if remote version tag is newer than local (pure, offline-testable)."""
    a_rel, a_final, a_pre = _parse(local)
    b_rel, b_final, b_pre = _parse(remote)
    width = max(len(a_rel), len(b_rel))
    a_key = (a_rel + (0,) * (width - len(a_rel)), a_final, a_pre)
    b_key = (b_rel + (0,) * (width - len(b_rel)), b_final, b_pre)
    return b_key > a_key


def _tag_from_release_url(url: str) -> str | None:
    """Extract the tag from a resolved GitHub .../releases/tag/<tag> URL."""
    marker = "/releases/tag/"
    if marker not in url:
        return None
    tail = url.split(marker, 1)[1].split("?", 1)[0].split("#", 1)[0].strip("/")
    tag = urllib.parse.unquote(tail)
    return tag or None


def check_github_latest(repo: str, timeout: int = 8):
    """Return (tag, url) of the latest GitHub release for `owner/repo`, or (None, None).

    Resolves the web redirect at /releases/latest first to avoid GitHub's
    60 req/hr unauthenticated API rate limit, falling back to the REST API.
    """
    headers = {"User-Agent": "fanalinux"}
    latest_url = f"https://github.com/{repo}/releases/latest"
    api_url = f"https://api.github.com/repos/{repo}/releases/latest"
    try:
        req = urllib.request.Request(latest_url, headers=headers, method="HEAD")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            final_url = resp.geturl()
        tag = _tag_from_release_url(final_url)
        if tag:
            return tag, final_url
    except Exception:
        pass

    try:
        req = urllib.request.Request(api_url, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        tag = data.get("tag_name")
        url = data.get("html_url")
        if tag:
            return tag, url
    except Exception:
        pass
    return None, None


def check_latest(timeout: int = 8):
    """Return (tag, url) of the latest FanaLinux GitHub release, or (None, None)."""
    return check_github_latest(REPO, timeout=timeout)


def load_update_state() -> dict:
    """Last known release from a previous check ({} when never checked)."""
    data = load_json_dict(STATE_PATH)
    if data and data.get("tag"):
        return data
    return {}


def save_update_state(tag: str, url: str) -> None:
    """Persist latest release so the update button survives restarts."""
    save_json_dict(STATE_PATH, {"tag": tag, "url": url})
