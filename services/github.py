"""Минимальный клиент GitHub API для получения релизов."""
from __future__ import annotations

import re
from dataclasses import dataclass

import aiohttp

from config import GITHUB_TOKEN

API_ROOT = "https://api.github.com"

# "https://github.com/owner/repo", "github.com/owner/repo", "owner/repo"
_REPO_RE = re.compile(
    r"^(?:https?://)?(?:www\.)?github\.com/"
    r"(?P<owner>[A-Za-z0-9_.-]+)/(?P<repo>[A-Za-z0-9_.-]+?)(?:\.git)?/?(?:[?#].*)?$",
    re.IGNORECASE,
)
_SHORT_RE = re.compile(r"^(?P<owner>[A-Za-z0-9_.-]+)/(?P<repo>[A-Za-z0-9_.-]+)$")


class GitHubError(Exception):
    """Ошибка при обращении к GitHub (репозиторий не найден и т.п.)."""


def parse_repo(text: str) -> str | None:
    """Приводит любой ввод к виду 'owner/repo'. Если не удалось — None."""
    text = text.strip()
    m = _REPO_RE.match(text) or _SHORT_RE.match(text)
    if not m:
        return None
    return f"{m.group('owner')}/{m.group('repo')}"


@dataclass
class Release:
    id: int
    tag_name: str
    name: str
    body: str
    html_url: str
    prerelease: bool
    author: str
    published_at: str


class GitHubClient:
    def __init__(self, token: str | None = None) -> None:
        self._token = token or GITHUB_TOKEN
        self._session: aiohttp.ClientSession | None = None

    async def __aenter__(self) -> "GitHubClient":
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "ginnel-bot",
        }
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        self._session = aiohttp.ClientSession(headers=headers)
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._session:
            await self._session.close()

    async def _get_json(self, url: str, **params: object) -> object:
        assert self._session is not None
        async with self._session.get(url, params=params) as resp:
            if resp.status == 404:
                raise GitHubError("Репозиторий не найден или у него нет релизов.")
            if resp.status == 403:
                raise GitHubError(
                    "GitHub ограничил запросы (лимит). Проверь GITHUB_TOKEN."
                )
            if resp.status >= 400:
                text = await resp.text()
                raise GitHubError(f"GitHub вернул {resp.status}: {text[:200]}")
            return await resp.json()

    async def get_repo_exists(self, full_name: str) -> bool:
        """Проверяет, существует ли репозиторий."""
        try:
            await self._get_json(f"{API_ROOT}/repos/{full_name}")
            return True
        except GitHubError:
            return False

    async def get_latest_release(self, full_name: str) -> Release | None:
        """Возвращает самый свежий релиз (включая pre-release, без drafts).

        None — если релизов ещё не было.
        """
        data = await self._get_json(
            f"{API_ROOT}/repos/{full_name}/releases",
            per_page=10,
            page=1,
        )
        if not isinstance(data, list) or not data:
            return None

        # /releases возвращает включительно черновики (drafts). Отсеиваем их и
        # берём первый опубликованный — он самый новый.
        for item in data:
            if item.get("draft"):
                continue
            return Release(
                id=item["id"],
                tag_name=item.get("tag_name", ""),
                name=item.get("name") or item.get("tag_name", ""),
                body=item.get("body") or "",
                html_url=item.get("html_url", ""),
                prerelease=bool(item.get("prerelease")),
                author=(item.get("author") or {}).get("login", ""),
                published_at=item.get("published_at") or "",
            )
        return None
