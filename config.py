"""Загрузка настроек бота из .env и константы."""
from __future__ import annotations

import os

from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN: str = os.getenv("BOT_TOKEN", "")
OWNER_ID: int = int(os.getenv("OWNER_ID", "0"))
GITHUB_TOKEN: str = os.getenv("GITHUB_TOKEN", "")
CHECK_INTERVAL_MINUTES: int = int(os.getenv("CHECK_INTERVAL_MINUTES", "5"))

# Прокси для доступа к Telegram Bot API (если api.telegram.org блокируется).
# Формат: socks5://user:pass@host:port  или  http://host:port
# Пример: socks5://127.0.0.1:9050  (Tor в Termux)
PROXY_URL: str = os.getenv("PROXY_URL", "").strip()

# Проверка обязательных настроек
if not BOT_TOKEN:
    raise SystemExit("Нет BOT_TOKEN в .env — загляни в .env.example")

if not OWNER_ID:
    raise SystemExit("Нет OWNER_ID в .env — загляни в .env.example")

if not GITHUB_TOKEN:
    print("ВНИМАНИЕ: не задан GITHUB_TOKEN. Лимит GitHub будет 60 запросов/час, "
          "это хватит примерно на десяток репозиториев.")

# Путь к файлу с данными.
# На хостингах с постоянным диском задай DATA_DIR (например, /data),
# чтобы список репозиториев не терялся при передеплое.
_base = os.getenv("DATA_DIR") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "data"
)
DATA_FILE: str = os.path.join(_base, "repos.json")
