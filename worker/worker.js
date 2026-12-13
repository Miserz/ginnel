/**
 * Ginnel — Telegram-бот для отслеживания GitHub-релизов.
 * Платформа: Cloudflare Workers (free plan), хранилище: Workers KV.
 *
 * Переменные (Settings → Variables → Variables/Secrets):
 *   TG_TOKEN      — токен бота от BotFather (обязательно)
 *   OWNER_ID      — твой числовой Telegram ID (обязательно)
 *   GH_TOKEN      — необязательный PAT для лимита GitHub 5000/час
 *   WEBHOOK_SECRET— необязательный секрет GitHub-webhook (проверка подписи)
 *
 * Эндпоинты:
 *   POST /telegram  — webhook Telegram (setWebhook на этот URL)
 *   POST /webhook   — webhook GitHub (событие release)
 *   GET  /health    — проверка живости
 *   GET  /cron-info — состояние (для отладки)
 */

const TG_API = "https://api.telegram.org";
const GH_API = "https://api.github.com";
const PW_URL = "https://portwatch-vi.xyz/data/community.json";
const MAX_MESSAGE = 4000;
const TRUNC_SUFFIX = "\n\n…(сообщение обрезано)";

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    try {
      if (url.pathname === "/telegram") return await handleTelegram(request, env);
      if (url.pathname === "/webhook") return await handleGitHub(request, env);
      if (url.pathname === "/health") return json({ ok: true });
      return new Response("ginnel is alive", { status: 200 });
    } catch (err) {
      console.error("fatal:", err);
      return json({ ok: false, error: String(err) }, 500);
    }
  },

  async scheduled(event, env, ctx) {
    // Основной механизм оповещений о релизах (раз в 10 минут). Для чужих
    // репозиториев вебхуки недоступны, поэтому опрашиваем сами.
    await ctx.waitUntil(cronCheck(env));
  },
};

/* ----------------------------- helpers ----------------------------- */

const json = (obj, status = 200) =>
  new Response(JSON.stringify(obj), {
    status,
    headers: { "content-type": "application/json" },
  });

async function tgCall(env, method, params = {}) {
  const res = await fetch(`${TG_API}/bot${env.TG_TOKEN}/${method}`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(params),
  });
  const data = await res.json().catch(() => null);
  if (!data || data.ok !== true) {
    console.error(`tg ${method}:`, data?.description || "bad response");
    return null;
  }
  return data.result;
}

function esc(text) {
  return String(text ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;");
}

function parseRepo(text) {
  const s = String(text || "").trim();
  let m = s.match(
    /^(?:https?:\/\/)?(?:www\.)?github\.com\/([A-Za-z0-9_.-]+)\/([A-Za-z0-9_.-]+?)(?:\.git)?\/?(?:[?#].*)?$/i
  );
  if (!m) m = s.match(/^([A-Za-z0-9_.-]+)\/([A-Za-z0-9_.-]+)$/);
  return m ? `${m[1]}/${m[2]}` : null;
}

/* ----------------------------- storage ----------------------------- */

async function getState(env) {
  const raw = await env.STATE.get("state");
  return raw
    ? JSON.parse(raw)
    : { repos: {}, update_offset: 0 };
}

async function saveState(env, state) {
  await env.STATE.put("state", JSON.stringify(state));
}

/* --------------------------- telegram hook -------------------------- */

async function handleTelegram(request, env) {
  const update = await request.json().catch(() => null);
  if (!update) return json({ ok: true });

  const state = await getState(env);

  // подтверждаем обработку только не чужих сообщений
  const msg = update.message;
  if (msg && msg.chat && String(msg.chat.id) === String(env.OWNER_ID)) {
    const text = (msg.text || "").trim();
    const spaceIdx = text.indexOf(" ");
    const cmd = (spaceIdx === -1 ? text : text.slice(0, spaceIdx))
      .toLowerCase()
      .split("@")[0];
    const arg = spaceIdx === -1 ? "" : text.slice(spaceIdx + 1).trim();
    await runCommand(env, state, cmd, arg);
  }

  // offset не критичен для webhook-схемы, но храним на всякий случай
  if (typeof update.update_id === "number") {
    state.update_offset = update.update_id + 1;
    await saveState(env, state);
  }
  return json({ ok: true });
}

async function runCommand(env, state, cmd, arg) {
  const chatId = env.OWNER_ID;

  if (cmd === "/start" || cmd === "/help") {
    await tgCall(env, "sendMessage", {
      chat_id: chatId,
      text:
        "Привет! Я слежу за новыми релизами GitHub.\n\n" +
        "Команды:\n" +
        "  /add owner/repo — начать следить (можно ссылку)\n" +
        "  /rm owner/repo — перестать следить\n" +
        "  /list — список репозиториев\n" +
        "  /port — рейтинг GTA VI PC-портов (PortWatch VI)\n" +
        "  /porton — уведомлять об изменениях рейтинга\n" +
        "  /portoff — выключить эти уведомления\n\n" +
        "Уведомления приходят мгновенно при выходе релиза.",
    });
  } else if (cmd === "/add") {
    const full = parseRepo(arg);
    if (!full) {
      await tgCall(env, "sendMessage", {
        chat_id: chatId,
        text: "Формат: /add owner/repo (или ссылка на GitHub)",
      });
      return;
    }
    const key = full.toLowerCase();
    if (state.repos[key]) {
      await tgCall(env, "sendMessage", {
        chat_id: chatId,
        text: `За ${full} я уже слежу.`,
      });
      return;
    }
    const exists = await ghRequest(env, `/repos/${full}`);
    if (exists === null) {
      await tgCall(env, "sendMessage", {
        chat_id: chatId,
        text: `Репозиторий «${full}» не найден на GitHub.`,
      });
      return;
    }
    // Берём текущий последний релиз и запоминаем, чтобы не спамить старьем.
    const rels = await ghReleases(env, full, 1);
    state.repos[key] = {
      last_release_id: rels && rels.length ? rels[0].id : null,
    };
    await saveState(env, state);
    const note = rels && rels.length
      ? `\nПоследний релиз: ${rels[0].tag_name} (про него не оповещаю).`
      : "\nРелизов пока нет — сообщу, как появится.";
    await tgCall(env, "sendMessage", {
      chat_id: chatId,
      text: `✅ Теперь слежу за ${full}.${note}`,
    });
  } else if (cmd === "/rm") {
    const full = parseRepo(arg);
    if (!full) {
      await tgCall(env, "sendMessage", {
        chat_id: chatId,
        text: "Формат: /rm owner/repo",
      });
      return;
    }
    const key = full.toLowerCase();
    if (state.repos[key]) {
      delete state.repos[key];
      await saveState(env, state);
      await tgCall(env, "sendMessage", {
        chat_id: chatId,
        text: `⚪ Больше не слежу за ${full}.`,
      });
    } else {
      await tgCall(env, "sendMessage", {
        chat_id: chatId,
        text: `«${full}» нет в списке.`,
      });
    }
  } else if (cmd === "/list") {
    const keys = Object.keys(state.repos).sort();
    if (!keys.length) {
      await tgCall(env, "sendMessage", {
        chat_id: chatId,
        text: "Пока ни за кем не слежу. Добавь: /add owner/repo",
      });
      return;
    }
    const lines = ["📋 Отслеживаемые репозитории:\n"];
    keys.forEach((k, i) =>
      lines.push(`${i + 1}. ${state.repos[k].last_release_id ? "🏷" : "⏳"} ${k}`)
    );
    await tgCall(env, "sendMessage", { chat_id: chatId, text: lines.join("\n") });
  } else if (cmd === "/now") {
    await tgCall(env, "sendMessage", { chat_id: chatId, text: "Проверяю…" });
    await cronCheck(env, 100); // полный обход списка по требованию
  } else if (cmd === "/port") {
    const msg = await portwatchMessage();
    await tgCall(env, "sendMessage", {
      chat_id: chatId,
      text: msg,
      parse_mode: "HTML",
      link_preview_options: { is_disabled: true },
    });
  } else if (cmd === "/porton") {
    const pw = state.portwatch || {};
    if (!pw.watching) {
      // запоминаем текущее состояние, чтобы не спамить старыми изменениями
      const data = await fetchPortwatch();
      if (data) {
        pw.lastHash = hashSnapshot(data.builds);
        pw.lastUpdated = data.updated;
      }
      pw.watching = true;
      state.portwatch = pw;
      await saveState(env, state);
    }
    await tgCall(env, "sendMessage", {
      chat_id: chatId,
      text: "📊 Слежу за рейтингом PortWatch VI. Сообщу при изменении позиций или очков (данные обновляются раз в ~3 часа).",
    });
  } else if (cmd === "/portoff") {
    if (state.portwatch) state.portwatch.watching = false;
    await saveState(env, state);
    await tgCall(env, "sendMessage", {
      chat_id: chatId,
      text: "⚪ Больше не слежу за рейтингом PortWatch VI.",
    });
  }
}

/* ---------------------------- github hook --------------------------- */

async function verifyGitHubSignature(request, env, rawBody) {
  const secret = env.WEBHOOK_SECRET;
  if (!secret) return true; // секрет не задан — не проверяем
  const sigHeader = request.headers.get("x-hub-signature-256");
  if (!sigHeader) return false;
  const expected = await hmacSha256Hex(secret, rawBody);
  return sigHeader === `sha256=${expected}`;
}

async function hmacSha256Hex(secret, body) {
  const enc = new TextEncoder();
  const key = await crypto.subtle.importKey(
    "raw",
    enc.encode(secret),
    { name: "HMAC", hash: "SHA-256" },
    false,
    ["sign"]
  );
  const sig = await crypto.subtle.sign("HMAC", key, enc.encode(body));
  return [...new Uint8Array(sig)]
    .map((b) => b.toString(16).padStart(2, "0"))
    .join("");
}

async function handleGitHub(request, env) {
  const rawBody = await request.text();
  if (!(await verifyGitHubSignature(request, env, rawBody))) {
    return json({ ok: false, error: "bad signature" }, 401);
  }

  const event = request.headers.get("x-github-event");
  if (event !== "release") return json({ ok: true });

  const payload = JSON.parse(rawBody);
  const action = payload.action; // published / prereleased / edited
  if (action !== "published" && action !== "prereleased") return json({ ok: true });

  const rel = payload.release;
  const full = payload.repository?.full_name;
  if (!rel || !full) return json({ ok: true });

  const state = await getState(env);
  const key = full.toLowerCase();
  const info = state.repos[key];
  if (!info) return json({ ok: true }); // не отслеживаем — молча игнор

  if (info.last_release_id && rel.id <= info.last_release_id) {
    return json({ ok: true }); // уже видели
  }

  await tgCall(env, "sendMessage", {
    chat_id: env.OWNER_ID,
    text: formatRelease(full, rel),
    parse_mode: "HTML",
    link_preview_options: { is_disabled: true },
  });

  info.last_release_id = rel.id;
  await saveState(env, state);
  return json({ ok: true });
}

/* -------------------------- release checking ------------------------ */

async function ghRequest(env, path) {
  const headers = {
    "Accept": "application/vnd.github+json",
    "User-Agent": "ginnel",
  };
  if (env.GH_TOKEN) headers.Authorization = `Bearer ${env.GH_TOKEN}`;
  try {
    const res = await fetch(`${GH_API}${path}`, { headers });
    if (res.status === 404) return null;
    if (!res.ok) {
      console.error(`gh ${path}: HTTP ${res.status}`);
      return undefined; // ошибка (не 404)
    }
    return await res.json();
  } catch (err) {
    console.error(`gh ${path}:`, err);
    return undefined;
  }
}

async function ghReleases(env, full, n = 5) {
  const data = await ghRequest(env, `/repos/${full}/releases?per_page=${n}`);
  if (!Array.isArray(data)) return null;
  return data.filter((r) => !r.draft);
}

function formatRelease(full, rel) {
  const title = rel.name || rel.tag_name || "";
  const tag = rel.tag_name || "";
  const badge = rel.prerelease ? "🧪 <b>Pre-release</b>\n" : "🚀 <b>Новый релиз</b>\n";

  const lines = [
    badge,
    `<b>${esc(title)}</b>`,
    `📦 <code>${esc(full)}</code>`,
  ];
  if (tag && tag !== title) lines.push(`🏷 <code>${esc(tag)}</code>`);
  if (rel.published_at) lines.push(`📅 ${esc(rel.published_at.slice(0, 10))}`);

  const footer = `\n\n🔗 <a href="${esc(rel.html_url)}">Открыть на GitHub</a>`;
  const body = esc((rel.body || "").trim());
  const header = lines.join("\n");

  const budget = MAX_MESSAGE - header.length - footer.length - 2;
  let text;
  if (body) {
    const trimmed =
      body.length > budget
        ? body.slice(0, Math.max(budget - TRUNC_SUFFIX.length, 0)).trimEnd() + TRUNC_SUFFIX
        : body;
    text = `${header}\n\n${trimmed}${footer}`;
  } else {
    text = `${header}${footer}`;
  }
  return text.slice(0, MAX_MESSAGE);
}

/* --------------------------- portwatch ----------------------------- */

async function fetchPortwatch() {
  try {
    const res = await fetch(PW_URL, { headers: { "User-Agent": "ginnel" } });
    if (!res.ok) {
      console.error(`portwatch: HTTP ${res.status}`);
      return null;
    }
    return await res.json();
  } catch (err) {
    console.error("portwatch:", err);
    return null;
  }
}

// Компактный «слепок» рейтинга для сравнения: id:score:testers
function snapshotOf(buildsObj) {
  return Object.entries(buildsObj)
    .map(([id, b]) => `${id}:${b.lab?.score ?? -1}:${b.testers ?? 0}`)
    .sort()
    .join("|");
}

function hashSnapshot(str) {
  // простая детерминированная свёртка, чтобы не хранить всю строку в KV
  let h = 5381;
  for (let i = 0; i < str.length; i++) h = ((h << 5) + h + str.charCodeAt(i)) | 0;
  return String(h);
}

async function portwatchMessage() {
  const data = await fetchPortwatch();
  if (!data) return "Не смог получить данные PortWatch VI — сайт недоступен?";

  const builds = Object.entries(data.builds)
    .map(([id, b]) => ({ id, ...b }))
    .filter((b) => b.lab && b.lab.score > 0)
    .sort((a, b) => b.lab.score - a.lab.score)
    .slice(0, 10);

  if (!builds.length) return "PortWatch VI: пока нет ни одной протестированной сборки.";

  const lines = ["🏁 <b>GTA VI PC-порты — топ PortWatch VI</b>\n"];
  builds.forEach((b, i) => {
    const stage = b.lab.reached === "playable" ? "▶️ playable" : "🧱 " + (b.lab.reached || "groundwork");
    const fps = b.gta?.fps != null ? ` · ${b.gta.fps} fps` : "";
    const st = b.status === "testing" ? " 🟢" : "";
    lines.push(
      `${i + 1}. <b>${esc(b.name)}</b> — <b>${b.lab.score}%</b>${st}\n` +
      `   ${stage}${fps} · 👥 ${b.testers}`
    );
  });
  const t = data.totals || {};
  lines.push(
    `\n👥 тестеров: ${t.testers ?? "?"} · отчётов: ${t.reports ?? "?"}` +
    `\n🔗 <a href="https://portwatch-vi.xyz/">portwatch-vi.xyz</a>`
  );
  return lines.join("\n");
}

async function portwatchCron(env, state) {
  const pw = state.portwatch;
  if (!pw || !pw.watching) return;

  const data = await fetchPortwatch();
  if (!data) return;

  const hash = hashSnapshot(snapshotOf(data.builds));
  if (pw.lastHash && pw.lastHash !== hash) {
    const diff = portwatchDiff(pw.prev || {}, data.builds);
    const text =
      "📊 <b>PortWatch VI: рейтинг обновился</b>\n\n" +
      (diff || "Изменились очки/позиции — смотри /port") +
      `\n\n🔗 <a href="https://portwatch-vi.xyz/">portwatch-vi.xyz</a>`;
    await tgCall(env, "sendMessage", {
      chat_id: env.OWNER_ID,
      text,
      parse_mode: "HTML",
      link_preview_options: { is_disabled: true },
    });
  }
  pw.prev = topScores(data.builds, 12);
  pw.lastHash = hash;
  pw.lastUpdated = data.updated;
  await saveState(env, state);
}

function topScores(buildsObj, n) {
  return Object.fromEntries(
    Object.entries(buildsObj)
      .map(([id, b]) => [id, { s: b.lab?.score ?? -1, t: b.testers ?? 0 }])
      .sort((a, b) => b[1].s - a[1].s)
      .slice(0, n)
  );
}

function portwatchDiff(prev, buildsObj) {
  const lines = [];
  const cur = Object.entries(buildsObj)
    .map(([id, b]) => ({ id, score: b.lab?.score ?? -1, testers: b.testers ?? 0, name: b.name || id }))
    .filter((b) => b.score > 0)
    .sort((a, b) => b.score - a.score);

  cur.forEach((b, i) => {
    const oldIdx = Object.keys(prev)
      .sort((x, y) => prev[y].s - prev[x].s)
      .indexOf(b.id);
    const parts = [];
    if (oldIdx !== -1 && oldIdx !== i) {
      parts.push(oldIdx > i ? `⬆ +${oldIdx - i}` : `⬇ ${oldIdx - i}`);
    }
    const old = prev[b.id];
    if (old && old.s !== b.score) {
      parts.push(`${old.s}% → <b>${b.score}%</b>`);
    }
    if (parts.length) {
      lines.push(`${i + 1}. <b>${esc(b.name)}</b> ${parts.join(", ")}`);
    }
  });
  return lines.slice(0, 15).join("\n");
}

/* ------------------------------ cron ------------------------------- */

async function cronCheck(env, budget = 25) {
  // Опрашиваем за раз не весь список, а порцию: так минутный cron
  // вписывается в лимит 50 subrequests на вызов, а курсор двигается
  // по кругу, охватывая весь список за несколько минут.
  const state = await getState(env);
  const keys = Object.keys(state.repos).sort();
  if (!keys.length) return;

  const start = state.cron_cursor ?? 0;
  const slice = [];
  for (let i = 0; i < keys.length && slice.length < budget; i++) {
    slice.push(keys[(start + i) % keys.length]);
  }
  state.cron_cursor = (start + slice.length) % Math.max(keys.length, 1);

  for (const key of slice) {
    const info = state.repos[key];
    const rels = await ghReleases(env, key, 5);
    if (!rels || !rels.length) continue;

    const last = info.last_release_id;
    if (last == null) {
      info.last_release_id = Math.max(...rels.map((r) => r.id));
      continue;
    }

    const fresh = rels
      .filter((r) => r.id > last)
      .sort((a, b) => a.id - b.id);
    for (const rel of fresh) {
      await tgCall(env, "sendMessage", {
        chat_id: env.OWNER_ID,
        text: formatRelease(key, rel),
        parse_mode: "HTML",
        link_preview_options: { is_disabled: true },
      });
    }
    if (fresh.length) {
      info.last_release_id = Math.max(...rels.map((r) => r.id));
    }
  }

  await portwatchCron(env, state);
  await saveState(env, state);
}
