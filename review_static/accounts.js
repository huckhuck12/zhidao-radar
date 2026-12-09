const notice = document.querySelector("#accounts-notice");
const aliasInput = document.querySelector("#alias");
const aliasForm = document.querySelector("#quark-alias");
const cards = ["quark", "baidu"].map(provider => document.getElementById(provider));
let savedAlias = "";
let aliasEdited = false;
let requested = false;
let polling = null;
const actionErrors = new Map();

for (const card of cards) {
  card.querySelector("[data-controls]").append(document.querySelector("#account-controls").content.cloneNode(true));
  for (const button of card.querySelectorAll("[data-action]")) {
    button.addEventListener("click", () => control(card.id, { action: button.dataset.action }));
  }
}

aliasInput.addEventListener("input", () => { aliasEdited = true; });
aliasForm.addEventListener("submit", event => {
  event.preventDefault();
  control("quark", { action: "save_alias", alias: aliasInput.value.trim() });
});

async function api(path, body) {
  const options = body ? {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Review-Request": "1" },
    body: JSON.stringify(body),
  } : {};
  const response = await fetch("/review/api/accounts" + path, options);
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.error || "账号服务暂时不可用，请稍后重试。");
  return data;
}

async function refresh() {
  const state = await api("");
  notice.textContent = state.available ? "" : "当前环境未启用远程登录。";
  const quark = state.providers.quark;
  savedAlias = quark.alias;
  if (!aliasEdited) aliasInput.value = savedAlias;
  aliasInput.disabled = quark.running;
  aliasForm.querySelector("button").disabled = quark.running;

  for (const card of cards) {
    const provider = card.id;
    const account = state.providers[provider];
    const start = card.querySelector('[data-action="start"]');
    const stop = card.querySelector('[data-action="stop"]');
    const saved = card.querySelector("[data-saved]");
    saved.textContent = account.saved
      ? (account.nickname ? "已绑定 · " + account.nickname : "已保存登录会话")
      : (account.cookie_configured ? "已配置百度 Cookie" : "尚未登录");
    start.textContent = account.saved ? "重新登录" : "开始登录";
    start.disabled = !state.available || state.busy || (provider === "quark" && !savedAlias);
    stop.hidden = !account.running;
    stop.disabled = Boolean(account.stopping);
    card.querySelector("[data-window]").hidden = !account.ready;
    const message = card.querySelector("[data-message]");
    message.classList.toggle("error", actionErrors.has(provider));
    message.textContent = actionErrors.get(provider) || account.message || "";

    const qr = card.querySelector("[data-qr]");
    const image = qr.querySelector("img");
    const download = qr.querySelector("a");
    qr.hidden = !account.qr;
    if (account.qr) {
      const url = "/review/api/accounts/" + provider + "/qr?v=" + encodeURIComponent(account.qr);
      if (image.getAttribute("src") !== url) image.setAttribute("src", url);
      download.setAttribute("href", url);
    } else {
      image.removeAttribute("src");
      download.removeAttribute("href");
    }
  }
}

async function poll() {
  if (requested || polling) return;
  polling = refresh();
  try {
    await polling;
  } catch (error) {
    notice.textContent = error.message;
  } finally {
    polling = null;
  }
}

async function control(provider, body) {
  if (requested) return;
  requested = true;
  const card = document.getElementById(provider);
  const message = card.querySelector("[data-message]");
  message.classList.remove("error");
  try {
    if (polling) await polling.catch(() => {});
    actionErrors.delete(provider);
    await api("/" + provider, body);
    if (body.action === "save_alias") aliasEdited = false;
    await refresh();
  } catch (error) {
    actionErrors.set(provider, error.message);
    message.classList.add("error");
    message.textContent = error.message;
  } finally {
    requested = false;
  }
}

poll();
window.setInterval(poll, 2000);
