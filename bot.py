"""
Telegram-бот: отслеживание новых релизов на GitHub.

Команды:
  /add  <owner/repo или ссылка>  — начать следить за репозиторием.
  /rm   <owner/repo>             — перестать следить.
  /list                          — показать список отслеживаемых.
  /now                           — проверить релизы прямо сейчас.
"""
from __future__ import annotations

import asyncio
import logging

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandObject
from aiogram.types import LinkPreviewOptions, Message

import config
from services.github import GitHubClient, GitHubError, Release, parse_repo
from services.notify import format_release
from services.storage import Storage

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("ginnel")

router = Router()
storage = Storage()
is_owner = F.from_user.id == config.OWNER_ID


# ------------------------------------------------------------------ helpers
async def _notify(message: Message, text: str) -> None:
    """Отправляет ответ с HTML. Если разметка битая — отправляет как текст."""
    try:
        await message.answer(text)
    except Exception:
        await message.answer(text, parse_mode=None)


def _repo_arg(command: CommandObject) -> str | None:
    return (command.args or "").strip() or None


async def _get_latest_or_none(full_name: str) -> Release | None:
    """Безопасно берёт последний релиз; None при любой ошибке."""
    try:
        async with GitHubClient() as gh:
            return await gh.get_latest_release(full_name)
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------- commands
@router.message(is_owner, Command("start"))
async def cmd_start(message: Message) -> None:
    await _notify(
        message,
        "Привет! Я слежу за новыми релизами GitHub.\n\n"
        "Команды:\n"
        "  /add owner/repo — начать следить (можно вставить ссылку)\n"
        "  /rm  owner/repo — перестать следить\n"
        "  /list           — список репозиториев\n"
        "  /now            — проверить релизы сейчас",
    )


@router.message(is_owner, Command("add"))
async def cmd_add(message: Message, command: CommandObject) -> None:
    raw = _repo_arg(command)
    if not raw:
        await _notify(
            message,
            "Укажи репозиторий: /add owner/repo\n"
            "Можно вставить и полную ссылку github.com/owner/repo",
        )
        return

    full_name = parse_repo(raw)
    if not full_name:
        await _notify(
            message,
            f"Не понял «{raw}». Формат: owner/repo или полная ссылка на GitHub.",
        )
        return

    if storage.get(full_name):
        await _notify(message, f"За {full_name} я уже слежу.")
        return

    async with GitHubClient() as gh:
        exists = await gh.get_repo_exists(full_name)
    if not exists:
        await _notify(message, f"Репозиторий «{full_name}» не найден на GitHub.")
        return

    last = await _get_latest_or_none(full_name)
    await storage.add(full_name, last.id if last else None)

    if last:
        note = f"\nПоследний релиз: {last.tag_name} (уже вышел — про него не оповещаю)."
    else:
        note = "\nРелизов пока нет — сообщу, как появится."
    await _notify(message, f"✅ Теперь слежу за {full_name}.{note}")


@router.message(is_owner, Command("rm"))
async def cmd_rm(message: Message, command: CommandObject) -> None:
    raw = _repo_arg(command)
    if not raw:
        await _notify(message, "Укажи репозиторий: /rm owner/repo")
        return

    full_name = parse_repo(raw)
    if not full_name:
        await _notify(message, f"Не понял «{raw}». Формат: owner/repo")
        return

    if await storage.remove(full_name):
        await _notify(message, f"⚪ Больше не слежу за {full_name}.")
    else:
        await _notify(message, f"«{full_name}» нет в списке отслеживаемых.")


@router.message(is_owner, Command("list"))
async def cmd_list(message: Message) -> None:
    repos = storage.all()
    if not repos:
        await _notify(message, "Пока ни за кем не слежу. Добавь: /add owner/repo")
        return

    lines = ["📋 Отслеживаемые репозитории:\n"]
    for i, repo in enumerate(repos, 1):
        marker = "🏷" if repo.last_release_id is not None else "⏳"
        lines.append(f"{i}. {marker} {repo.full_name}")
    await _notify(message, "\n".join(lines))


@router.message(is_owner, Command("now"))
async def cmd_now(message: Message) -> None:
    repos = storage.all()
    if not repos:
        await _notify(message, "Список пуст. Добавь репозиторий: /add owner/repo")
        return

    await _notify(message, "Проверяю релизы…")
    found_new = 0
    seen = 0
    async with GitHubClient() as gh:
        for repo in repos:
            try:
                release = await gh.get_latest_release(repo.full_name)
            except GitHubError as exc:
                log.warning("%s: %s", repo.full_name, exc)
                continue
            if release is None:
                continue
            seen += 1
            await message.answer(
                format_release(repo.full_name, release),
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
            if release.id != repo.last_release_id:
                found_new += 1
            await storage.set_last_release_id(repo.full_name, release.id)

    if seen == 0:
        await message.answer("Ни в одном репозитории пока нет релизов.")
    else:
        await message.answer(
            f"Проверено репозиториев с релизами: {seen}. Новых: {found_new}."
        )


# ---------------------------------------------------- periodic polling loop
async def _check_once(bot: Bot) -> None:
    repos = storage.all()
    if not repos:
        return

    async with GitHubClient() as gh:
        for repo in repos:
            try:
                latest = await gh.get_latest_release(repo.full_name)
            except GitHubError as exc:
                log.warning("%s: %s", repo.full_name, exc)
                continue
            if latest is None or repo.last_release_id == latest.id:
                continue

            await bot.send_message(
                config.OWNER_ID,
                format_release(repo.full_name, latest),
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
            await storage.set_last_release_id(repo.full_name, latest.id)
            log.info("Уведомил о %s@%s", repo.full_name, latest.tag_name)


async def check_releases_loop(bot: Bot) -> None:
    log.info(
        "Фоновая проверка запущена (интервал %s мин)",
        config.CHECK_INTERVAL_MINUTES,
    )
    while True:
        try:
            await _check_once(bot)
        except Exception as exc:  # noqa: BLE001 — петля не должна умирать
            log.exception("Ошибка в цикле проверки: %s", exc)
        await asyncio.sleep(config.CHECK_INTERVAL_MINUTES * 60)


# ---------------------------------------------------------------------- main
async def _amain(bot: Bot, dp: Dispatcher) -> None:
    poller = asyncio.create_task(check_releases_loop(bot))
    try:
        await dp.start_polling(bot)
    finally:
        poller.cancel()


def main() -> None:
    session: AiohttpSession | None = None
    if config.PROXY_URL:
        log.info("Использую прокси для Telegram API: %s", config.PROXY_URL)
        session = AiohttpSession(proxy=config.PROXY_URL)

    bot = Bot(
        token=config.BOT_TOKEN,
        session=session,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher()
    dp.include_router(router)
    asyncio.run(_amain(bot, dp))


if __name__ == "__main__":
    main()
