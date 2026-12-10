const queue = document.querySelector("#questions");
const detail = document.querySelector("#detail");
const workspace = document.querySelector(".workspace");
const filters = [...document.querySelectorAll("[data-state]")];
const labels = { pending: "待回答", ready: "待审核", skipped: "已跳过", answered: "已回答" };
const sourceNames = { zhidao: "百度知道", tieba: "百度贴吧" };
const startCollection = document.querySelector("#start-collection");
const startTiebaInvitations = document.querySelector("#start-tieba-invitations");
const stopCollection = document.querySelector("#stop-collection");
const resumeCollection = document.querySelector("#resume-collection");
const collectionMessage = document.querySelector("#collection-message");
const verification = document.querySelector("#collection-verification");
const settingsForm = document.querySelector("#collection-settings");
const settingsMessage = document.querySelector("#collection-settings-message");
const openSettings = document.querySelector("#open-collection-settings");
const closeSettings = document.querySelector("#close-collection-settings");

function showSettingsMessage(message) {
  settingsMessage.textContent = message;
  settingsMessage.hidden = !message;
}

openSettings.addEventListener("click", async () => {
  openSettings.disabled = true;
  showSettingsMessage("");
  try {
    const settings = await api("collection/settings");
    for (const source of settingsForm.elements.sources) {
      source.checked = settings.sources.includes(source.value);
    }
    settingsForm.elements.search_queries.value = settings.search_queries.join("\n");
    settingsForm.elements.max_questions_per_query.value = settings.max_questions_per_query;
    settingsForm.elements.request_interval.value = settings.request_interval;
    settingsForm.hidden = false;
    settingsForm.elements.search_queries.focus();
  } catch (error) {
    showSettingsMessage(error.message);
  } finally {
    openSettings.disabled = !settingsForm.hidden;
  }
});

closeSettings.addEventListener("click", () => {
  settingsForm.hidden = true;
  openSettings.disabled = false;
  openSettings.focus();
  showSettingsMessage("");
});

settingsForm.addEventListener("submit", async event => {
  event.preventDefault();
  const data = new FormData(settingsForm);
  const save = settingsForm.querySelector("[type=submit]");
  save.disabled = closeSettings.disabled = true;
  try {
    await api("collection/settings", {
      sources: data.getAll("sources"),
      search_queries: data.get("search_queries").split("\n"),
      max_questions_per_query: Number(data.get("max_questions_per_query")),
      request_interval: Number(data.get("request_interval")),
    });
    showSettingsMessage("采集设置已保存，下次启动时生效。");
  } catch (error) {
    showSettingsMessage(error.message);
  } finally {
    save.disabled = closeSettings.disabled = false;
  }
});
let questions = [];
let filter = "pending";
let selection = null;
let busy = false;
let polling = false;
let collectionAction = false;
let collectionRunning = false;
let detailPreparation = null;

function make(tag, content, className) {
  const element = document.createElement(tag);
  if (content) element.textContent = content;
  if (className) element.className = className;
  return element;
}

function button(label, handler, className) {
  const element = make("button", label, className);
  element.type = "button";
  element.addEventListener("click", handler);
  return element;
}

function link(label, url, external = true) {
  const element = make("a", label);
  element.href = url;
  if (external) {
    element.target = "_blank";
    element.rel = "noopener noreferrer";
  }
  return element;
}

function field(label, value, length) {
  const wrapper = make("div", "", "field");
  const caption = make("label", label);
  const input = make("input");
  input.value = value;
  input.maxLength = length;
  caption.append(input);
  wrapper.append(caption);
  return { wrapper, input };
}

async function api(path, body) {
  const options = body ? {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Review-Request": "1" },
    body: JSON.stringify(body),
  } : {};
  const response = await fetch("/review/api/" + path, options);
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = new Error(data.error || "请求失败，请稍后重试。");
    error.unconfirmed = data.unconfirmed === true;
    throw error;
  }
  return data;
}

function questionMetadata(question) {
  return [
    sourceNames[question.source], question.resource_type,
    question.asked_at || (question.source === "tieba" ? "发帖时间未知" : "提问时间未知"),
    question.source !== "tieba" && question.answers,
  ].filter(Boolean);
}

function renderQueue() {
  const shown = questions.filter(question => inFilter(question, filter));
  for (const tab of filters) {
    tab.setAttribute("aria-pressed", String(tab.dataset.state === filter));
    tab.querySelector("span").textContent = questions.filter(q => inFilter(q, tab.dataset.state)).length;
  }
  document.querySelector("#queue-message").textContent = shown.length ? "" : "暂无" + labels[filter] + "的问题。";
  queue.replaceChildren(...shown.map(question => {
    const item = make("li");
    const open = button(question.title, () => openQuestion(question.id));
    const summary = questionMetadata(question);
    if (question.draft_ready && question.state === "pending") summary.push("已有草稿");
    else if (question.state === "pending" && question.preparation) {
      summary.push({ ready: "候选待审核", queued: "准备中", failed: "准备失败" }[question.preparation]);
    }
    open.append(make("small", summary.join(" · ")));
    if (question.id === selection) open.setAttribute("aria-current", "true");
    item.append(open);
    return item;
  }));
}

function inFilter(question, state) {
  return state === "ready"
    ? question.state === "pending" && !question.draft_ready && question.preparation === "ready"
    : question.state === state;
}

async function refreshQueue() {
  try {
    questions = (await api("questions")).questions;
    renderQueue();
    const selected = questions.find(question => question.id === selection);
    if (!busy && selected && detailPreparation === "queued" && selected.preparation !== "queued") {
      await openQuestion(selection, false);
    }
  } catch (error) {
    document.querySelector("#queue-message").textContent = error.message;
  }
}

async function refreshCollection() {
  const job = await api("collection");
  const wasRunning = collectionRunning;
  collectionRunning = job.state === "running";
  startCollection.disabled = collectionRunning;
  startTiebaInvitations.disabled = collectionRunning;
  stopCollection.hidden = !collectionRunning;
  stopCollection.disabled = Boolean(job.stopping);
  verification.hidden = !job.paused || job.stopping;
  collectionMessage.textContent = job.message || (job.state === "completed"
    ? `采集完成，识别出 ${job.count} 道求资源问题。`
    : job.state === "stopped" ? "采集已停止。" : "");
  if (wasRunning || collectionRunning || questions.some(q => q.preparation === "queued")) {
    await refreshQueue();
  }
}

async function pollCollection() {
  if (polling || collectionAction) return;
  polling = true;
  try {
    await refreshCollection();
  } catch (error) {
    collectionMessage.textContent = error.message;
  } finally {
    polling = false;
  }
}

async function controlCollection(action) {
  if (collectionAction) return;
  collectionAction = true;
  startCollection.disabled = true;
  startTiebaInvitations.disabled = true;
  try {
    await api("collection", { action });
    await refreshCollection();
  } catch (error) {
    collectionMessage.textContent = error.message;
    startCollection.disabled = collectionRunning;
    startTiebaInvitations.disabled = collectionRunning;
  } finally {
    collectionAction = false;
  }
}

function showQueue() {
  if (busy) return;
  selection = null;
  detailPreparation = null;
  workspace.classList.remove("detail-open");
  detail.replaceChildren(make("p", "从队列选择一道问题。", "empty"));
  renderQueue();
}

async function openQuestion(id, focus = true) {
  if (busy) return;
  selection = id;
  detailPreparation = null;
  workspace.classList.add("detail-open");
  renderQueue();
  detail.replaceChildren(button("返回列表", showQueue, "back"), make("p", "正在加载问题…", "hint"));
  try {
    const result = await api("question?" + new URLSearchParams({ id }));
    if (selection !== id) return;
    renderQuestion(result);
    if (focus) detail.querySelector("h2").focus();
  } catch (error) {
    if (selection === id) detail.append(make("p", error.message, "progress error"));
  }
}

function renderQuestion(question) {
  detailPreparation = question.preparation;
  const header = make("div", "", "detail-header");
  const title = make("h2", question.title);
  title.tabIndex = -1;
  header.append(title, make("p", questionMetadata(question).join(" · "), "metadata"));
  if (question.resource_specs?.length) {
    header.append(make("p", "原帖提到的年份、版本或格式 · " + question.resource_specs.join("、"), "metadata"));
  }
  if (question.snippet) header.append(make("p", question.snippet, "snippet"));
  if (question.original) header.append(link(question.source === "tieba" ? "打开原帖" : "打开原问题", question.original));
  detail.replaceChildren(button("返回列表", showQueue, "back"), header);
  const notice = make("p", "", "progress");
  notice.setAttribute("role", "status");
  const card = make("section", "", "card");
  const controls = make("div", "", "actions");
  const act = (action, data) => api("action", { id: question.id, action, ...data });

  async function perform(operation, message, onError) {
    if (busy) return;
    busy = true;
    const buttons = [...detail.querySelectorAll("button:not(:disabled)")];
    buttons.forEach(item => { item.disabled = true; });
    notice.classList.remove("error");
    notice.textContent = message;
    try {
      await operation();
    } catch (error) {
      if (onError) await onError(error);
      notice.classList.add("error");
      notice.textContent = error.message;
    } finally {
      buttons.forEach(item => { item.disabled = false; });
      busy = false;
    }
  }

  const move = action => perform(async () => {
    await act(action);
    busy = false;
    showQueue();
    await refreshQueue();
  }, "正在更新问题状态…");

  if (question.state === "skipped") {
    controls.append(button("恢复为待回答", () => move("restore"), "primary"));
  } else if (question.state === "pending") {
    controls.append(button("跳过", () => move("skip")));
  }

  if (question.draft) {
    card.append(make("h3", "回答草稿"), make("pre", question.draft), link("打开新分享", question.share_url));
    if (question.share_attribution) card.append(make("p", question.share_attribution, "hint"));
    controls.prepend(button("复制草稿", async () => {
      try {
        await navigator.clipboard.writeText(question.draft);
        notice.textContent = "已复制。";
      } catch {
        notice.textContent = "请长按草稿文字复制。";
      }
    }, "primary"));
    if (question.state === "pending") {
      function showUnconfirmed() {
        controls.append(button("已核对未发布，允许重试", () => perform(async () => {
          await act("clear_unconfirmed_answer");
          busy = false;
          await openQuestion(question.id, false);
        }, "正在更新提交状态…")));
      }
      if (question.answer_unconfirmed) {
        notice.textContent = "已有一笔提交等待核对。请打开原问题确认发布结果。";
        showUnconfirmed();
      } else if (question.baidu_login) {
        const publish = button("确认并发布到百度知道", () => perform(async () => {
          await act("publish_answer", { draft: question.draft });
          busy = false;
          await openQuestion(question.id, false);
          await refreshQueue();
        }, "正在提交并等待百度确认…", error => {
          if (error.unconfirmed) {
            publish.remove();
            showUnconfirmed();
          }
        }), "primary");
        controls.prepend(publish);
      } else if (question.baidu_login === false) {
        controls.append(link("登录百度", "/review/accounts/#baidu", false));
      }
      controls.append(button("标记为已回答", () => move("answered")));
    }
    if (question.state === "answered") notice.textContent = "已回答。";
  } else if (question.state === "pending") {
    card.append(make("h3", "夸克资源审核"));
    if (question.quark_linked) renderReview();
    else card.append(link("绑定夸克账号", "/review/accounts/#quark", false));
  } else {
    card.append(make("p", labels[question.state], "hint"));
  }
  detail.append(card, notice, controls);

  function renderReview() {
    const status = make("p", "", "hint");
    status.setAttribute("role", "status");
    const candidateCard = make("div", "", "card");
    candidateCard.hidden = true;
    const searchFields = make("div", "", "fields");
    const keyword = field("资源关键词", question.keyword, 200);
    const searched = [];
    let currentKeyword = "";
    const manual = make("details");
    const manualFields = make("div", "", "fields");
    const candidateLink = field("夸克分享链接", "", 2048);
    const password = field("提取码（选填）", "", 64);
    const preview = (data, remember = false) => perform(async () => {
      const candidate = await act("preview", data);
      if (remember) searched.push(candidate.url);
      showCandidate(candidate);
      notice.textContent = "";
    }, "正在查找并预览候选…");
    const search = () => {
      if (currentKeyword !== keyword.input.value.trim()) {
        currentKeyword = keyword.input.value.trim();
        searched.length = 0;
      }
      return preview({ keyword: currentKeyword, exclude: searched }, true);
    };
    searchFields.append(keyword.wrapper, button("查找资源", search, "primary"));
    manualFields.append(candidateLink.wrapper, password.wrapper, button("预览链接", () => {
      const url = candidateLink.input.value.trim();
      if (url) preview({ link: url, password: password.input.value.trim() });
      else candidateLink.input.focus();
    }));
    manual.append(make("summary", "粘贴夸克分享"), manualFields);

    function showCandidate(candidate) {
      const files = make("ul", "", "file-list");
      files.append(...candidate.names.map(name => make("li", name)));
      const actions = make("div", "", "actions");
      actions.append(button("通过并转存", () => perform(async () => {
        const result = await act("transfer", { token: candidate.token });
        question.candidate = candidate.url;
        question.transfer = "confirmed";
        question.count = result.count;
        showTransferStatus();
        notice.textContent = "已转存 " + result.count + " 项，正在生成分享和草稿…";
        await finishShare();
      }, "正在转存到夸克…", reloadTransfer), "primary"), button("换一个", search));
      candidateCard.replaceChildren(make("h3", candidate.title), link("打开候选分享", candidate.url), files);
      if (candidate.more) candidateCard.append(make("p", "仅预览分享根目录前 10 项。", "hint"));
      candidateCard.append(actions);
      candidateCard.hidden = false;
    }

    async function finishShare() {
      await act("share", { link: question.candidate });
      busy = false;
      await openQuestion(question.id, false);
      await refreshQueue();
    }

    async function reloadTransfer() {
      try {
        const updated = await api("question?" + new URLSearchParams({ id: question.id }));
        question.transfer = updated.transfer;
        question.count = updated.count;
        question.candidate = updated.candidate;
        showTransferStatus();
      } catch {
        // Keep the last confirmed state if refreshing status fails.
      }
    }

    function showTransferStatus() {
      status.replaceChildren();
      if (question.transfer === "confirmed") {
        status.append(make("p", "夸克已确认转存 " + question.count + " 项到绑定账号根目录。"));
        status.append(button("生成分享和草稿", () => perform(finishShare, "正在生成分享和草稿…")));
      } else if (question.transfer === "pending") {
        status.textContent = "转存已提交，等待夸克确认。可预览已保存候选后继续。";
      } else if (question.transfer === "unknown") {
        status.textContent = "上次转存结果未知，请到夸克根目录核对。";
      }
    }

    card.append(status);
    if (question.preparation === "queued") {
      card.append(make("p", "正在后台查找并验证候选。", "hint"));
    } else if (question.preparation_message) {
      card.append(make("p", question.preparation_message, "hint"));
    }
    if (question.preparation && question.preparation !== "queued" && !question.prepared) {
      card.append(button("重新准备候选", () => perform(async () => {
        await act("prepare");
        busy = false;
        await openQuestion(question.id, false);
        await refreshQueue();
      }, "正在加入准备队列…")));
    }
    card.append(searchFields);
    if (question.candidate) {
      searchFields.append(button("预览已保存候选", () => preview({ existing: true })));
    }
    card.append(candidateCard, manual);
    showTransferStatus();
    if (question.prepared) {
      searched.push(question.prepared.url);
      currentKeyword = keyword.input.value.trim();
      showCandidate(question.prepared);
    }
  }
}

for (const tab of filters) {
  tab.addEventListener("click", () => {
    if (busy) return;
    filter = tab.dataset.state;
    showQueue();
  });
}
document.querySelector("#refresh").addEventListener("click", refreshQueue);
startCollection.addEventListener("click", () => controlCollection("start"));
startTiebaInvitations.addEventListener("click", () => controlCollection("start_tieba_invitations"));
stopCollection.addEventListener("click", () => controlCollection("stop"));
resumeCollection.addEventListener("click", () => controlCollection("resume"));
refreshQueue().then(pollCollection);
window.setInterval(pollCollection, 3000);
