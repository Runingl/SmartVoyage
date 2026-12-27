// 用户旅行档案：偏好 / 咨询记录 / 服务能力

import { api } from "./api.js?v=20261226-11";
import { escapeHtml } from "./markdown.js?v=20261226-11";
import {
  renderAgentCards,
  renderMemory,
  renderRunDetail,
  renderRunsList,
  renderSystemInfo,
} from "./render.js?v=20261226-11";

const $ = (id) => document.getElementById(id);

export function createPanels({ toast, onMemoryCount, onClose, onTabChange }) {
  const state = {
    config: null,
    health: null,
    memory: null,
    runs: [],
    activeRunId: null,
    activeTab: "memory",
  };

  const drawer = $("drawer");
  const drawerBackdrop = $("drawerBackdrop");
  const tabs = [...document.querySelectorAll(".drawer__tab")];
  const panels = [...document.querySelectorAll(".panel")];

  function setDrawerOpen(open) {
    drawer.classList.toggle("is-open", open);
    drawerBackdrop.classList.toggle("is-open", open);
    drawer.setAttribute("aria-hidden", open ? "false" : "true");
  }

  function showTab(tab) {
    if (!["memory", "runs", "agents"].includes(tab)) tab = "memory";
    state.activeTab = tab;
    tabs.forEach((btn) => btn.classList.toggle("is-active", btn.dataset.tab === tab));
    panels.forEach((panel) => {
      panel.hidden = panel.dataset.panel !== tab;
    });
    $("drawerBody").scrollTop = 0;
    onTabChange?.(tab);
    if (tab === "memory") refreshMemory();
    if (tab === "runs") refreshRuns();
    if (tab === "agents") refreshAgents();
  }

  function open(tab) {
    setDrawerOpen(true);
    showTab(tab || state.activeTab);
  }

  function close() {
    if (!drawer.classList.contains("is-open")) return;
    setDrawerOpen(false);
    onClose?.();
  }

  // ========== 我的偏好 ==========
  async function refreshMemory() {
    try {
      const memory = await api.memory();
      state.memory = memory;
      const view = renderMemory(memory);
      $("memoryProfile").innerHTML = view.profileHtml;
      $("memoryTask").innerHTML = view.taskHtml;
      $("memoryDialogue").innerHTML = view.dialogueHtml;
      $("memoryEntities").innerHTML = view.entityHtml;
      onMemoryCount?.(view.profileCount);
    } catch (err) {
      $("memoryProfile").innerHTML = `<div class="empty-state">偏好暂时加载失败，请稍后重试。</div>`;
    }
  }

  async function submitProfile(event) {
    event.preventDefault();
    const key = $("profileKey").value.trim();
    const value = $("profileVal").value.trim();
    if (!key || !value) {
      toast("请同时填写偏好名称与内容", "warn");
      return;
    }
    try {
      await api.updateProfile({ [key]: value });
      $("profileKey").value = "";
      $("profileVal").value = "";
      toast("已记住这条偏好");
      await refreshMemory();
    } catch (err) {
      toast(err.message || "保存偏好失败", "error");
    }
  }

  // ========== 咨询记录 ==========
  async function refreshRuns() {
    try {
      const runs = await api.runs();
      state.runs = runs || [];
      renderRuns();
    } catch (err) {
      $("runsList").innerHTML = `<div class="empty-state">咨询记录暂时加载失败，请稍后重试。</div>`;
    }
  }

  function renderRuns() {
    $("runsList").innerHTML = renderRunsList(state.runs, state.activeRunId);
    $("runsList").querySelectorAll(".run-item").forEach((btn) => {
      btn.addEventListener("click", () => showRun(btn.dataset.run));
    });
  }

  async function showRun(runId) {
    if (!runId) return;
    state.activeRunId = runId;
    renderRuns();
    const detail = $("runDetail");
    detail.hidden = false;
    detail.innerHTML = `<div class="skeleton-line"></div><div class="skeleton-line skeleton-line--short"></div>`;
    try {
      const run = await api.runDetail(runId);
      detail.innerHTML = renderRunDetail(run);
      if (state.activeRunId === runId) {
        detail.scrollIntoView({ behavior: "smooth", block: "nearest" });
      }
    } catch (err) {
      detail.innerHTML = `<div class="empty-state">本次咨询详情暂时无法加载，请稍后重试。</div>`;
    }
  }

  // ========== 服务能力 ==========
  async function refreshAgents() {
    try {
      const [agents, config, health] = await Promise.all([
        api.agents(),
        api.config().catch(() => state.config),
        api.health().catch(() => state.health),
      ]);
      state.config = config || state.config;
      state.health = health || state.health;
      $("agentsList").innerHTML = renderAgentCards(agents);
      $("systemInfo").innerHTML = renderSystemInfo(state.config);
    } catch (err) {
      $("agentsList").innerHTML = `<div class="empty-state">服务能力暂时无法加载，请稍后重试。</div>`;
    }
  }

  async function loadStatic() {
    try {
      const [config, health] = await Promise.all([api.config(), api.health()]);
      state.config = config;
      state.health = health;
      return { config, health };
    } catch (err) {
      return { error: err };
    }
  }

  // ========== 事件绑定 ==========
  tabs.forEach((btn) => btn.addEventListener("click", () => showTab(btn.dataset.tab)));
  $("drawerClose").addEventListener("click", close);
  drawerBackdrop.addEventListener("click", close);
  $("memoryRefresh").addEventListener("click", refreshMemory);
  $("profileForm").addEventListener("submit", submitProfile);
  $("runsRefresh").addEventListener("click", refreshRuns);
  $("agentsRefresh").addEventListener("click", refreshAgents);

  return {
    open,
    close,
    showTab,
    refreshMemory,
    refreshRuns,
    refreshAgents,
    showRun,
    loadStatic,
    state,
  };
}