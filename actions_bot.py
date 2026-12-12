"""
Ginnel — версия для GitHub Actions: один «тик» по расписанию.

Каждый запуск:
  1. Забирает накопившиеся команды Telegram (/add, /rm, /list, /start).
  2. Проверяет релизы отслеживаемых репозиториев через GitHub API.
  3. Шлёт уведомления о новых релизах.
  4. Сохраняет состояние в state.json (его коммитит workflow).

Переменные окружения (задаются через Secrets в workflow):
  TG_BOT_TOKEN     — токен бота от BotFather (обязателен)
  TG_OWNER_ID      — твой Telegram ID (обязателен)
  GITHUB_API_TOKEN — необязательный PAT для лимита 5000/час
"""
from __future__ import annotations

import html
import json
import os
import re
import sys
import traceback
import urllib.parse
import urllib.request

TG_API = "https://api.telegram.org"
GH_API = "https://api.github.com"
STATE_PATH = os.getenv("STATE_PATH", "state.json")

BOT_TOKEN = os.getenv("TG_BOT_TOKEN", "").strip()
OWNER_ID = int(os.getenv("TG_OWNER_ID", "0") or 0)
GH_TOKEN = os.getenv("GITHUB_API_TOKEN", "").strip()

MAX_MESSAGE = 4000
TRUNC_SUFFIX = "\n\n…(сообщение обрезано)"

_REPO_RE = re.compile(
    r"^(?:https?://)?(?:www\.)?github\.com/"
    r"(?P<owner>[A-Za-z0-9_.-]+)/(?P<repo>[A-Za-z0-9_.-]+?)(?:\.git)?/?(?:[?#].*)?$",
    re.IGNORECASE,
)
_SHORT_RE = re.compile(r"^(?P<owner>[A-Za-z0-9_.-]+)/(?P<repo>[A-Za-z0-9_.-]+)$")


def log(msg: str) -> None:
    print(msg, flush=True)


def parse_repo(text: str) -> str | None:
    text = text.strip()
    m = _REPO_RE.match(text) or _SHORT_RE.match(text)
    return f"{m.group('owner')}/{m.group('repo')}" if m else None


# ---------------------------------------------------------------- telegram
def _http_json(url: str, payload: dict | None = None, headers: dict | None = None) -> object:
    """POST/GET и разбор JSON. Никаких внешних зависимостей (urllib)."""
    data = None
    req_headers = {"User-Agent": "ginnel"}
    if headers:
        req_headers.update(headers)
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        req_headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=req_headers)
    with urllib.request.urlopen(req, timeout=25) as resp:
        return json.loads(resp.read().decode("utf-8"))


def tg(method: str, **params: object) -> dict | None:
    """Вызов Telegram Bot API. None при любой ошибке (не роняем тик)."""
    if not BOT_TOKEN:
        return None
    try:
        data = _http_json(f"{TG_API}/bot{BOT_TOKEN}/{method}", payload=params)
        if not isinstance(data, dict) or not data.get("ok"):
            desc = data.get("description") if isinstance(data, dict) else data
            log(f"TG {method}: {desc}")
            return None
        return data["result"]
    except Exception as exc:  # noqa: BLE001
        log(f"TG {method}: {exc}")
        return None


def send_message(text: str) -> None:
    result = tg(
        "sendMessage",
        chat_id=OWNER_ID,
        text=text,
        parse_mode="HTML",
        link_preview_options={"is_disabled": True},
    )
    if result is None and OWNER_ID:
        tg("sendMessage", chat_id=OWNER_ID, text=text.replace("<", "").replace(">", ""))


# ----------------------------------------------------------------- github
def gh_get(url: str, **params: str) -> object | None:
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "ginnel"}
    if GH_TOKEN:
        headers["Authorization"] = f"Bearer {GH_TOKEN}"
    if params:
        url = url + "?" + urllib.parse.urlencode(params)
    try:
        return _http_json(url, headers=headers)
    except Exception as exc:  # noqa: BLE001
        log(f"GH {url}: {exc}")
        return None


def published_releases(full_name: str, n: int = 5) -> list[dict]:
    """Последние опубликованные релизы (drafts пропускаем, pre-release ок)."""
    data = gh_get(f"{GH_API}/repos/{full_name}/releases", per_page=str(n))
    if not isinstance(data, list):
        return []
    return [item for item in data if not item.get("draft")]


def repo_exists(full_name: str) -> bool:
    return gh_get(f"{GH_API}/repos/{full_name}") is not None


# ------------------------------------------------------------- formatting
def format_release(full_name: str, rel: dict) -> str:
    title = rel.get("name") or rel.get("tag_name") or ""
    tag = rel.get("tag_name", "")
    url = rel.get("html_url", "")
    badge = "🧪 <b>Pre-release</b>\n" if rel.get("prerelease") else "🚀 <b>Новый релиз</b>\n"

    lines = [badge, f"<b>{html.escape(title)}</b>", f"📦 <code>{html.escape(full_name)}</code>"]
    if tag and tag != title:
        lines.append(f"🏷 <code>{html.escape(tag)}</code>")
    published = rel.get("published_at") or ""
    if published:
        lines.append(f"📅 {published[:10]}")

    footer = "\n\n" + f'🔗 <a href="{html.escape(url)}">Открыть на GitHub</a>'
    body = html.escape((rel.get("body") or "").strip())
    header = "\n".join(lines)

    budget = MAX_MESSAGE - len(header) - len(footer) - 2
    if body:
        if len(body) > budget:
            body = body[: max(budget - len(TRUNC_SUFFIX), 0)].rstrip() + TRUNC_SUFFIX
        text = f"{header}\n\n{body}{footer}"
    else:
        text = f"{header}{footer}"
    return text[:MAX_MESSAGE]


# ------------------------------------------------------------------ state
def load_state() -> dict:
    if os.path.exists(STATE_PATH):
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    return {"update_offset": 0, "repos": {}}


def save_state(state: dict) -> None:
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2, sort_keys=True)
    print(f"state saved: {STATE_PATH}", flush=True)


# --------------------------------------------------------------- commands
HELP = (
    "Привет! Я слежу за новыми релизами GitHub.\n\n"
    "Команды:\n"
    "  /add owner/repo — начать следить (можно ссылку)\n"
    "  /rm owner/repo — перестать следить\n"
    "  /list — список репозиториев\n\n"
    "Проверка выполняется автоматически каждые 5 минут."
)


def handle_updates(state: dict, updates: list[dict]) -> None:
    max_id = state.get("update_offset", 0)
    for upd in updates:
        max_id = max(max_id, upd["update_id"] + 1)
        msg = upd.get("message")
        if not msg:
            continue
        if msg.get("chat", {}).get("id") != OWNER_ID:
            continue  # чужие игнорируем

        text = (msg.get("text") or "").strip()
        cmd, _, arg = text.partition(" ")
        cmd = cmd.lower().split("@")[0]
        arg = arg.strip()

        if cmd in ("/start", "/help"):
            send_message(HELP)

        elif cmd == "/add":
            full = parse_repo(arg) if arg else None
            if not full:
                send_message("Формат: /add owner/repo (или ссылка на GitHub)")
                continue
            repos = state["repos"]
            if full.lower() in repos:
                send_message(f"За {full} я уже слежу.")
                continue
            rels = published_releases(full, n=1)
            if not rels and repo_exists(full) is False:
                send_message(f"Репозиторий «{full}» не найден на GitHub.")
                continue
            repos[full.lower()] = {"last_release_id": rels[0]["id"] if rels else None}
            note = (
                f"\nПоследний релиз: {rels[0].get('tag_name')} (про него не оповещаю)."
                if rels
                else "\nРелизов пока нет — сообщу, как появится."
            )
            send_message(f"✅ Теперь слежу за {full}.{note}")

        elif cmd == "/rm":
            full = parse_repo(arg) if arg else None
            if not full:
                send_message("Формат: /rm owner/repo")
                continue
            if state["repos"].pop(full.lower(), None) is not None:
                send_message(f"⚪ Больше не слежу за {full}.")
            else:
                send_message(f"«{full}» нет в списке.")

        elif cmd == "/list":
            repos = state["repos"]
            if not repos:
                send_message("Пока ни за кем не слежу. Добавь: /add owner/repo")
            else:
                lines = ["📋 Отслеживаемые репозитории:\n"]
                for i, name in enumerate(sorted(repos), 1):
                    lines.append(f"{i}. {name}")
                send_message("\n".join(lines))

        elif cmd == "/now":
            send_message("Проверяю релизы при каждом запуске — каждые 5 минут.")

    state["update_offset"] = max_id


# ----------------------------------------------------------- release tick
def check_releases(state: dict) -> None:
    repos = state["repos"]
    for key in sorted(list(repos.keys())):
        info = repos[key]
        try:
            rels = published_releases(key)
        except Exception as exc:  # noqa: BLE001
            log(f"{key}: {exc}")
            continue
        if not rels:
            continue

        last = info.get("last_release_id")
        if last is None:
            # только что добавленный / первый тик: запоминаем, не спамим
            info["last_release_id"] = max(r["id"] for r in rels)
            log(f"{key}: запомнил последний релиз {info['last_release_id']}")
            continue

        fresh = sorted((r for r in rels if r["id"] > last), key=lambda r: r["id"])
        for rel in fresh:
            send_message(format_release(key, rel))
            log(f"уведомил: {key}@{rel.get('tag_name')}")

        info["last_release_id"] = max(last, max(r["id"] for r in rels))


# ------------------------------------------------------------------- main
def main() -> int:
    if not BOT_TOKEN or not OWNER_ID:
        log("Нет TG_BOT_TOKEN или TG_OWNER_ID — задай Secrets в настройках репо.")
        return 1

    state = load_state()

    updates = tg("getUpdates", offset=state.get("update_offset", 0), timeout=0) or []
    if updates:
        log(f"обновлений: {len(updates)}")
    handle_updates(state, updates)

    check_releases(state)
    save_state(state)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        traceback.print_exc()
        sys.exit(1)
