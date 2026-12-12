"""Формирование текста уведомления о релизе под лимиты Telegram."""
from __future__ import annotations

import html

from services.github import Release

# Лимит сообщения Telegram — 4096 символов. Оставляем запас.
MAX_MESSAGE = 4000
TRUNC_SUFFIX = "\n\n…(сообщение обрезано)"


def _escape(text: str) -> str:
    return html.escape(text, quote=False)


def format_release(repo_full_name: str, release: Release) -> str:
    """Собирает HTML-сообщение о новом релизе в пределах лимита Telegram."""
    title = release.name or release.tag_name
    lines: list[str] = []

    badge = "🧪 <b>Pre-release</b>\n" if release.prerelease else "🚀 <b>Новый релиз</b>\n"
    lines.append(badge)
    lines.append(f"<b>{_escape(title)}</b>")
    lines.append(f"📦 <code>{_escape(repo_full_name)}</code>")

    if release.tag_name and release.tag_name != title:
        lines.append(f"🏷 <code>{_escape(release.tag_name)}</code>")

    if release.published_at:
        lines.append(f"📅 {_escape(release.published_at[:10])}")

    footer = (
        "\n\n"
        f'🔗 <a href="{_escape(release.html_url)}">Открыть на GitHub</a>'
    )

    body = _escape((release.body or "").strip())
    header = "\n".join(lines)

    # Сколько символов остаётся на текст релиза с учётом заголовка и подписи.
    budget = MAX_MESSAGE - len(header) - len(footer) - 2
    if body:
        if len(body) > budget:
            budget = max(budget - len(TRUNC_SUFFIX), 0)
            body = body[:budget].rstrip() + TRUNC_SUFFIX
        text = f"{header}\n\n{body}{footer}"
    else:
        text = f"{header}{footer}"

    # Последняя страховка от превышения лимита Telegram.
    if len(text) > MAX_MESSAGE:
        text = text[:MAX_MESSAGE]
    return text
