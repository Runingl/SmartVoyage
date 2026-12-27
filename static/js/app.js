// SmartVoyage 前端主控制器

import { api, streamChat } from "./api.js?v=20261226-11";
import { escapeHtml, renderMarkdown } from "./markdown.js?v=20261226-11";
import { formatDuration, formatTime, icon, statusLabel } from "./render.js?v=20261226-11";
import { createPanels } from "./panels.js?v=20261226-11";

const $ = (id) => document.getElementById(id);

const els = {
  sidebar: $("sidebar"),
  sidebarBackdrop: $("sidebarBackdrop"),
  sidebarClose: $("sidebarClose"),
  menuBtn: $("menuBtn"),
  sidebarStatus: $("sidebarStatus"),
  sidebarMeta: $("sidebarMeta"),
  topbarSubtitle: $("topbarSubtitle"),
  newChatBtn: $("newChatBtn"),
  clearMemoryBtn: $("clearMemoryBtn"),
  openPanelBtn: $("openPanelBtn"),
  chatScroll: $("chatScroll"),
  hero: $("hero"),
  messages: $("messages"),
  composer: $("composer"),
  composerMeta: $("composerMeta"),
  composerMetaText: $("composerMetaText"),
  input: $("input"),
  sendBtn: $("sendBtn"),
  navChat: $("navChat"),
  navMemory: $("navMemory"),
  navRuns: $("navRuns"),
  navAgents: $("navAgents"),
  navMemoryBadge: $("navMemoryBadge"),
  modal: $("modal"),
  modalTitle: $("modalTitle"),
  modalText: $("modalText"),
  modalCancel: $("modalCancel"),
  modalConfirm: $("modalConfirm"),
  toasts: $("toasts"),
  profileKey: $("profileKey"),
  profileVal: $("profileVal"),
};

const state = {
  sending: false,
  confirmResolver: null,
};

// ========== 轻提示 ==========
function toast(message, type = "info") {
  const node = document.createElement("div");
  node.className = `toast${type === "error" ? " toast--error" : type === "warn" ? " toast--warn" : ""}`;
  const iconName = type === "error" ? "alert" : type === "warn" ? "info" : "check";
  node.innerHTML = `${icon(iconName)}<span>${escapeHtml(message)}</span>`;
  els.toasts.appendChild(node);
  window.setTimeout(() => {
    node.classList.add("is-leaving");
    window.setTimeout(() => node.remove(), 260);
  }, 3200);
}

// ========== 确认弹窗 ==========
function openConfirm({ title, text, confirmText = "确认" }) {
  els.modalTitle.textContent = title;
  els.modalText.textContent = text;
  els.modalConfirm.textContent = confirmText;
  els.modal.hidden = false;
  els.modalConfirm.focus();
  return new Promise((resolve) => {
    state.confirmResolver = resolve;
  });
}

function closeConfirm(result) {
  els.modal.hidden = true;
  if (state.confirmResolver) {
    state.confirmResolver(result);
    state.confirmResolver = null;
  }
}

els.modalCancel.addEventListener("click", () => closeConfirm(false));
els.modalConfirm.addEventListener("click", () => closeConfirm(true));
els.modal.addEventListener("click", (event) => {
  if (event.target === els.modal) closeConfirm(false);
});

// ========== 面板 ==========
const panels = createPanels({
  toast,
  onMemoryCount: (count) => {
    els.navMemoryBadge.textContent = count;
    els.navMemoryBadge.hidden = !count;
  },
  onClose: () => setActiveNav("chat"),
  onTabChange: (tab) => setActiveNav(tab),
});

// ========== 侧边栏（移动端） ==========
function setSidebarOpen(open) {
  els.sidebar.classList.toggle("is-open", open);
  els.sidebarBackdrop.classList.toggle("is-open", open);
}

els.menuBtn.addEventListener("click", () => setSidebarOpen(true));
els.sidebarClose.addEventListener("click", () => setSidebarOpen(false));
els.sidebarBackdrop.addEventListener("click", () => setSidebarOpen(false));

// ========== 导航 ==========
els.navChat.addEventListener("click", () => {
  panels.close();
  setSidebarOpen(false);
  setActiveNav("chat");
});
els.navMemory.addEventListener("click", () => {
  setSidebarOpen(false);
  setActiveNav("memory");
  panels.open("memory");
});
els.navRuns.addEventListener("click", () => {
  setSidebarOpen(false);
  setActiveNav("runs");
  panels.open("runs");
});
els.navAgents.addEventListener("click", () => {
  setSidebarOpen(false);
  setActiveNav("agents");
  panels.open("agents");
});
els.openPanelBtn.addEventListener("click", () => {
  const tab = panels.state.activeTab || "memory";
  setActiveNav(tab);
  panels.open(tab);
});

function setActiveNav(name) {
  const keys = ["chat", "memory", "runs", "agents"];
  keys.forEach((key) => {
    const nav = $("nav" + key[0].toUpperCase() + key.slice(1));
    if (nav) nav.classList.toggle("is-active", key === name);
  });
}

// ========== 提示词快捷入口 ==========
document.querySelectorAll("[data-prompt]").forEach((btn) => {
  btn.addEventListener("click", () => {
    setSidebarOpen(false);
    sendMessage(btn.dataset.prompt || "");
  });
});

// ========== 输入框 ==========
function autoResize() {
  els.input.style.height = "auto";
  els.input.style.height = `${Math.min(els.input.scrollHeight, 180)}px`;
}

function updateComposer() {
  const hasText = els.input.value.trim().length > 0;
  els.sendBtn.disabled = state.sending || !hasText;
}

els.input.addEventListener("input", () => {
  autoResize();
  updateComposer();
});

els.input.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    if (!state.sending) els.composer.requestSubmit();
  }
});

els.composer.addEventListener("submit", (event) => {
  event.preventDefault();
  sendMessage(els.input.value);
});

// ========== 滚动 ==========
function scrollToBottom(smooth = true) {
  const el = els.chatScroll;
  el.scrollTo({ top: el.scrollHeight, behavior: smooth ? "smooth" : "auto" });
}

// ========== 消息渲染 ==========
function hideHero() {
  if (!els.hero.hidden) els.hero.hidden = true;
}

function createUserMessage(text) {
  const article = document.createElement("article");
  article.className = "msg msg--user";
  article.innerHTML = `
    <div class="msg__body">
      <div class="msg__meta">
        <span class="msg__name">你</span>
        <span class="msg__time">${formatTime()}</span>
      </div>
      <div class="msg__bubble">${escapeHtml(text)}</div>
    </div>
    <div class="msg__avatar" aria-hidden="true">${icon("user")}</div>`;
  els.messages.appendChild(article);
  return article;
}

function createAssistantMessage() {
  const article = document.createElement("article");
  article.className = "msg msg--assistant";
  const time = formatTime();
  article.innerHTML = `
    <div class="msg__avatar" aria-hidden="true">${icon("compass")}</div>
    <div class="msg__body">
      <div class="msg__meta">
        <span class="msg__name">SmartVoyage 向导</span>
        <span class="msg__time">${time}</span>
      </div>
      <div class="msg__bubble markdown">
        <div class="thinking" aria-live="polite">
          <div class="thinking__head">
            <span class="thinking__spinner" aria-hidden="true"></span>
            <span class="thinking__label">正在理解你的需求…</span>
          </div>
          <ol class="thinking__steps"></ol>
        </div>
      </div>
      <div class="msg__actions" hidden></div>
    </div>`;
  els.messages.appendChild(article);
  return article;
}

// 把后端推送的阶段事件画成一条逐步推进的进度轨迹。
// 顶部展示“当前阶段”，下方只记录已经完成的阶段，避免同一条文案重复出现。
function renderProgress(assistant, event) {
  const thinking = assistant.querySelector(".thinking");
  if (!thinking) return;
  const label = thinking.querySelector(".thinking__label");
  const steps = thinking.querySelector(".thinking__steps");
  const text = String(event?.label || "").trim();
  if (!text) return;
  const detail = String(event?.detail || "").trim();
  const previousLabel = thinking.dataset.currentLabel || "";
  const previousDetail = thinking.dataset.currentDetail || "";

  if (previousLabel === text && previousDetail === detail) return;

  // 上一个阶段已经完成，再移入下方轨迹；当前阶段只显示在顶部。
  if (previousLabel) {
    const last = steps.lastElementChild;
    if (!last || last.dataset.label !== previousLabel || last.dataset.detail !== previousDetail) {
      const item = document.createElement("li");
      item.className = "thinking__step is-done";
      item.dataset.label = previousLabel;
      item.dataset.detail = previousDetail;
      item.innerHTML = `<span class="thinking__text">${escapeHtml(previousLabel)}</span>${
        previousDetail ? `<span class="thinking__detail">${escapeHtml(previousDetail)}</span>` : ""
      }`;
      steps.appendChild(item);
      // 只保留最近 4 个已完成阶段，避免长时间任务把气泡撑高。
      while (steps.children.length > 4) steps.removeChild(steps.firstElementChild);
    }
  }

  thinking.dataset.currentLabel = text;
  thinking.dataset.currentDetail = detail;
  label.textContent = detail ? `${text} · ${detail}` : `${text}…`;
}

function setupCopyButton(button, text) {
  button.addEventListener("click", async () => {
    try {
      if (navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(text);
      } else {
        const area = document.createElement("textarea");
        area.value = text;
        area.setAttribute("readonly", "");
        area.className = "sr-only";
        document.body.appendChild(area);
        area.select();
        document.execCommand("copy");
        area.remove();
      }
      button.innerHTML = `${icon("check")}<span>已复制</span>`;
      window.setTimeout(() => {
        button.innerHTML = `${icon("copy")}<span>复制</span>`;
      }, 1600);
    } catch {
      toast("复制失败，请手动选择文本", "warn");
    }
  });
}

function buildAssistantActions(article, text, runId) {
  const actions = article.querySelector(".msg__actions");
  actions.hidden = false;
  actions.innerHTML = "";

  const copyBtn = document.createElement("button");
  copyBtn.type = "button";
  copyBtn.className = "msg__action";
  copyBtn.innerHTML = `${icon("copy")}<span>复制</span>`;
  setupCopyButton(copyBtn, text);
  actions.appendChild(copyBtn);

  if (runId) {
    const traceBtn = document.createElement("button");
    traceBtn.type = "button";
    traceBtn.className = "msg__action";
    traceBtn.innerHTML = `${icon("trace")}<span>查看咨询详情</span>`;
    traceBtn.addEventListener("click", () => {
      setActiveNav("runs");
      panels.open("runs");
      panels.showRun(runId);
    });
    actions.appendChild(traceBtn);

    const badge = document.createElement("span");
    badge.className = "msg__badge";
    badge.innerHTML = `${icon("clock")}<span>统计中…</span>`;
    actions.appendChild(badge);

    api
      .runDetail(runId)
      .then((run) => {
        const status = run?.status || "completed";
        if (status === "completed") {
          badge.innerHTML = `${icon("clock")}<span>${escapeHtml(formatDuration(run.duration_ms))}</span>`;
        } else {
          badge.className = "msg__badge msg__badge--warn";
          badge.innerHTML = `${icon("info")}<span>${escapeHtml(statusLabel(status))}${
            run?.duration_ms ? " · " + formatDuration(run.duration_ms) : ""
          }</span>`;
        }
      })
      .catch(() => {
        badge.remove();
      });
  }
}

function setComposerBusy(busy) {
  els.composerMeta.hidden = !busy;
  if (busy) els.composerMetaText.textContent = "向导正在理解需求并调度专家…";
}

async function sendMessage(rawText) {
  const text = String(rawText || "").trim();
  if (!text || state.sending) return;

  state.sending = true;
  hideHero();
  createUserMessage(text);
  els.input.value = "";
  autoResize();
  updateComposer();
  scrollToBottom();

  const assistant = createAssistantMessage();
  const bubble = assistant.querySelector(".msg__bubble");
  setComposerBusy(true);
  scrollToBottom();

  let runId = null;
  try {
    const reply = await streamChat(text, {
      onProgress: (event) => {
        renderProgress(assistant, event);
        const detail = String(event?.detail || "").trim();
        els.composerMetaText.textContent = detail
          ? `${event.label} · ${detail}`
          : `${event.label}…`;
        scrollToBottom(false);
      },
      onRunId: (id) => {
        runId = id;
        assistant.dataset.runId = id;
      },
      onChunk: (_chunk, all) => {
        bubble.innerHTML = `${renderMarkdown(all)}<span class="caret"></span>`;
        scrollToBottom(false);
      },
    });
    const finalText = (reply || "").trim() || "抱歉，这次没有收到有效回复，请稍后重试。";
    bubble.innerHTML = renderMarkdown(finalText);
    buildAssistantActions(assistant, finalText, runId);
    panels.refreshMemory();
    panels.refreshRuns();
  } catch (err) {
    if (err?.name === "AbortError") return;
    const message = err?.message || "请求失败，请稍后重试";
    assistant.classList.add("msg--error");
    bubble.innerHTML = `<p><strong>请求未能完成</strong></p><p>${escapeHtml(message)}</p>`;
    const actions = assistant.querySelector(".msg__actions");
    actions.hidden = false;
    actions.innerHTML = "";
    const retryBtn = document.createElement("button");
    retryBtn.type = "button";
    retryBtn.className = "msg__action";
    retryBtn.innerHTML = `${icon("refresh")}<span>重试</span>`;
    retryBtn.addEventListener("click", () => {
      assistant.remove();
      sendMessage(text);
    });
    actions.appendChild(retryBtn);
    toast(message, "error");
  } finally {
    state.sending = false;
    setComposerBusy(false);
    updateComposer();
    scrollToBottom();
  }
}

// ========== 历史消息恢复 ==========
function renderHistory(memory) {
  const items = memory?.short_term_messages || [];
  if (!items.length) return;
  hideHero();
  items.forEach((msg) => {
    const isUser = msg.role === "用户" || msg.role === "user";
    if (isUser) {
      createUserMessage(msg.content || "");
      return;
    }
    const article = createAssistantMessage();
    const bubble = article.querySelector(".msg__bubble");
    bubble.innerHTML = renderMarkdown(msg.content || "");
    buildAssistantActions(article, msg.content || "", null);
  });
  scrollToBottom(false);
}

// ========== 顶部操作 ==========
els.newChatBtn.addEventListener("click", () => {
  if (state.sending) {
    toast("请等待当前回复完成", "warn");
    return;
  }
  els.messages.innerHTML = "";
  els.hero.hidden = false;
  els.chatScroll.scrollTo({ top: 0, behavior: "smooth" });
  setActiveNav("chat");
  toast("已开启新对话，之前的偏好仍会保留");
});

els.clearMemoryBtn.addEventListener("click", async () => {
  if (state.sending) {
    toast("请等待当前回复完成", "warn");
    return;
  }
  const confirmed = await openConfirm({
    title: "清空全部记录？",
    text: "将清空已保存的对话、偏好和当前旅行计划，此操作不可恢复。",
    confirmText: "清空记录",
  });
  if (!confirmed) return;
  try {
    await api.clearMemory();
    els.messages.innerHTML = "";
    els.hero.hidden = false;
    els.chatScroll.scrollTo({ top: 0, behavior: "smooth" });
    setActiveNav("chat");
    panels.refreshMemory();
    panels.refreshRuns();
    toast("已清空已保存的旅行记录");
  } catch (err) {
    toast("清空记录没有成功，请稍后再试", "error");
  }
});

// ========== 键盘快捷键 ==========
document.addEventListener("keydown", (event) => {
  if (event.key !== "Escape") return;
  if (!els.modal.hidden) {
    closeConfirm(false);
    return;
  }
  panels.close();
  setSidebarOpen(false);
});

// ========== 启动 ==========
async function bootstrap() {
  autoResize();
  updateComposer();
  const { error } = await panels.loadStatic();
  const sidebarDot = els.sidebarStatus.querySelector(".status-dot");
  const sidebarText = els.sidebarStatus.querySelector(".status-pill__text");
  if (error) {
    sidebarDot.className = "status-dot is-err";
    sidebarText.textContent = "旅行助手暂时未能连接";
    els.sidebarMeta.textContent = "请稍后刷新页面，或重新打开旅行助手";
    toast("旅行助手暂时无法连接，请稍后重试", "error");
  } else {
    sidebarDot.className = "status-dot is-ok";
    sidebarText.textContent = "旅行助手已在线";
    els.sidebarMeta.textContent = "天气、票务、行程都能问我";
  }

  try {
    const memory = await api.memory();
    renderHistory(memory);
    const count = Object.keys(memory?.user_profile || {}).length;
    els.navMemoryBadge.textContent = count;
    els.navMemoryBadge.hidden = !count;
  } catch {
    // 记忆加载失败不影响对话
  }

  els.input.focus();
}

bootstrap();