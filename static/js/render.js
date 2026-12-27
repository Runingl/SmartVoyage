// 面板与卡片渲染（全部经过转义，避免注入）

import { escapeHtml } from "./markdown.js?v=20261226-11";

export const icon = (name, extra = "") =>
  `<svg class="icon${extra ? " " + extra : ""}"><use href="#i-${name}"/></svg>`;

export const INTENT_LABELS = {
  weather: "天气",
  flight: "机票",
  train: "火车票",
  concert: "演出票",
  order: "票务订单",
  car_rental: "租车",
  tour_group: "旅游团",
  insurance: "旅行保险",
  trip_order: "行程订单",
  attraction: "景点推荐",
  out_of_scope: "超出范围",
};

const AGENT_META = {
  WeatherQueryAssistant: {
    label: "天气顾问",
    icon: "weather",
    description: "了解目的地天气、气温变化和穿衣建议，让出发更从容。",
    skills: ["目的地天气", "穿衣建议", "出行提醒"],
  },
  TicketAssistant: {
    label: "票务顾问",
    icon: "ticket",
    description: "帮你查询火车票、机票和演出票，快速找到合适的出行选择。",
    skills: ["火车票", "机票", "演出票"],
  },
  TripAssistant: {
    label: "行程顾问",
    icon: "mountain",
    description: "为你整理租车、旅游团、旅行保险和景点路线建议。",
    skills: ["租车", "旅游团", "旅行保险"],
  },
};

const STATUS_LABELS = {
  completed: "已完成",
  running: "执行中",
  failed: "失败",
  input_required: "待补充",
  cleared: "已清空",
};

export function intentLabel(intent) {
  return INTENT_LABELS[intent] || intent || "未知";
}

export function statusLabel(status) {
  return STATUS_LABELS[status] || status || "未知";
}

export function formatTime(date = new Date()) {
  const pad = (n) => String(n).padStart(2, "0");
  return `${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

export function formatDuration(ms) {
  if (ms === null || ms === undefined || Number.isNaN(Number(ms))) return "";
  const total = Math.round(Number(ms) / 1000);
  if (total <= 0) return "不到 1 秒";
  if (total < 60) return `${total} 秒`;
  const minutes = Math.floor(total / 60);
  const seconds = total % 60;
  return seconds ? `${minutes} 分 ${seconds} 秒` : `${minutes} 分`;
}

function shortTime(text) {
  const raw = String(text || "");
  const match = raw.match(/(\d{4})-(\d{2})-(\d{2}) (\d{2}):(\d{2})/);
  if (!match) return raw || "—";
  return `${match[2]}-${match[3]} ${match[4]}:${match[5]}`;
}

export function renderAgentCards(agents) {
  if (!agents?.length) {
    return `<div class="empty-state"><strong>服务能力暂时不可用</strong>请稍后刷新再试。</div>`;
  }
  return agents
    .map((agent) => {
      const meta = AGENT_META[agent.name] || {
        label: "专属旅行顾问",
        icon: "agents",
        description: "为你提供旅行相关的查询与建议。",
        skills: [],
      };
      const online = agent.status === "在线";
      const skills = (meta.skills || [])
        .map((skill) => `<li>${escapeHtml(skill)}</li>`)
        .join("");
      return `
        <article class="agent-card">
          <div class="agent-card__head">
            <span class="agent-card__icon">${icon(meta.icon)}</span>
            <div>
              <div class="agent-card__name">${escapeHtml(meta.label)}</div>
            </div>
            <span class="agent-card__status">
              <span class="status-dot ${online ? "is-ok" : "is-err"}"></span>${online ? "在线" : "稍后可用"}
            </span>
          </div>
          <p class="agent-card__desc">${escapeHtml(meta.description)}</p>
          ${skills ? `<ul class="agent-card__skills">${skills}</ul>` : ""}
        </article>`;
    })
    .join("");
}

export function renderSystemInfo(config) {
  const agents = Array.isArray(config?.agents) ? config.agents : [];
  const online = agents.filter((agent) => agent.status === "在线").length;
  const rows = [
    ["咨询范围", "天气 · 票务 · 行程 · 旅行保险"],
    ["服务状态", agents.length && online === agents.length ? "全部旅行服务可用" : agents.length ? `${online}/${agents.length} 项服务可用` : "正在准备"],
    ["旅行记忆", config?.persistent_memory ? "已开启，可记住你的偏好" : "仅保留当前对话"],
    ["时间参考", config?.weather_timezone === "Asia/Shanghai" ? "中国标准时间" : "本地时间"],
  ];
  return rows
    .map(
      ([key, val]) => `
      <div class="info-row">
        <span class="info-row__key">${escapeHtml(key)}</span>
        <span class="info-row__val">${escapeHtml(val)}</span>
      </div>`
    )
    .join("");
}

const TASK_FIELD_LABELS = {
  type: "旅行类型",
  query: "你的需求",
  intent: "咨询类型",
  origin: "出发地",
  destination: "目的地",
  city: "城市",
  date: "日期",
};
export function renderMemory(memory) {
  const profile = memory?.user_profile || {};
  const profileEntries = Object.entries(profile);
  const profileHtml = profileEntries.length
    ? profileEntries
        .map(
          ([key, val]) => `
          <span class="profile-chip">
            <span class="profile-chip__key">${escapeHtml(key)}</span>
            <span class="profile-chip__val">${escapeHtml(val)}</span>
          </span>`
        )
        .join("")
    : `<div class="empty-state">还没有记住偏好。对话中提到的座位、舱位等偏好会自动沉淀，也可以在上方手动添加。</div>`;

  const task = memory?.current_task || {};
  const taskEntries = Object.entries(task).filter(
    ([, val]) => val !== null && val !== undefined && val !== ""
  );
  const taskHtml = taskEntries.length
    ? taskEntries
        .map(([key, val]) => {
          const label = TASK_FIELD_LABELS[key] || key;
          const text = key === "type" ? intentLabel(val) : describeValue(val);
          if (!text) return "";
          return `<span class="task-chip"><b>${escapeHtml(label)}</b>${escapeHtml(text)}</span>`;
        })
        .join("")
    : `<div class="empty-state">暂时没有正在进行的行程。</div>`;

  const dialogue = memory?.short_term_messages || [];
  const dialogueHtml = dialogue.length
    ? dialogue
        .map(
          (msg) => `
          <div class="dialogue-row ${msg.role === "助手" ? "dialogue-row--assistant" : ""}">
            <div class="dialogue-row__head">
              <span class="dialogue-row__role">${escapeHtml(msg.role || "")}</span>
              <span>${escapeHtml(shortTime(msg.timestamp))}</span>
            </div>
            <div class="dialogue-row__content">${escapeHtml(msg.content || "")}</div>
          </div>`
        )
        .join("")
    : `<div class="empty-state">还没有对话记录。</div>`;

  const entities = memory?.entity_history || [];
  const entityHtml = entities.length
    ? [...entities]
        .reverse()
        .map(
          (item) => `
          <div class="entity-row">
            <div class="entity-row__top">
              <span class="intent-tag">${escapeHtml(intentLabel(item.type))}</span>
              <span class="entity-row__time">${escapeHtml(shortTime(item.timestamp))}</span>
            </div>
            <div class="entity-row__query">${escapeHtml(item.query || "")}</div>
          </div>`
        )
        .join("")
    : `<div class="empty-state">还没有查询记录。</div>`;

  return {
    profileHtml,
    profileCount: profileEntries.length,
    taskHtml,
    dialogueHtml,
    entityHtml,
  };
}

export function renderRunsList(runs, activeId) {
  if (!runs?.length) {
    return `<div class="empty-state"><strong>还没有咨询记录</strong>发送一条旅行需求后，这里会保存本次咨询的概要。</div>`;
  }
  return runs
    .map(
      (run) => `
      <button class="run-item ${run.id === activeId ? "is-active" : ""}" type="button" data-run="${escapeHtml(run.id)}">
        <span class="run-item__dot run-item__dot--${escapeHtml(run.status || "completed")}"></span>
        <span class="run-item__main">
          <span class="run-item__id">旅行咨询</span>
          <span class="run-item__time"> · ${escapeHtml(shortTime(run.created_at))}</span>
          <div class="run-item__time">${escapeHtml(statusLabel(run.status))}</div>
        </span>
        <span class="run-item__ms">${escapeHtml(formatDuration(run.duration_ms))}</span>
      </button>`
    )
    .join("");
}

function describeValue(value) {
  if (value === null || value === undefined || value === "") return "";
  if (Array.isArray(value)) return value.map(describeValue).filter(Boolean).join("、");
  if (typeof value === "object") {
    return Object.entries(value)
      .map(([key, val]) => {
        const text = describeValue(val);
        return text ? `${key} ${text}` : "";
      })
      .filter(Boolean)
      .join("；");
  }
  return String(value);
}
function quoteBlock(text) {
  return `<div class="run-quote">${escapeHtml(text || "—")}</div>`;
}

export function renderRunDetail(run) {
  const trace = run?.trace || {};
  const intents = trace.intents || [];
  const userQueries = trace.user_queries || {};
  const plan = trace.plan || {};
  const steps = trace.steps || [];
  const directResults = trace.direct_results || [];

  const intentHtml = intents.length
    ? intents
        .map((intent) => `<span class="intent-tag">${escapeHtml(intentLabel(intent))}</span>`)
        .join("")
    : `<span class="meta-tag">未识别到意图</span>`;

  let processHtml = "";
  if (Array.isArray(plan.steps) && plan.steps.length) {
    const stepItems = steps.length
      ? steps
          .map(
            (step, idx) => `
          <div class="trace-step">
            <span class="trace-step__num">${escapeHtml(step.step ?? idx + 1)}</span>
            <div class="trace-step__desc">${escapeHtml(step.description || "")}</div>
            <div class="trace-step__result">${escapeHtml(step.result || "")}</div>
          </div>`
          )
          .join("")
      : plan.steps
          .map(
            (step, idx) => `
          <div class="trace-step">
            <span class="trace-step__num">${escapeHtml(step.step ?? idx + 1)}</span>
            <div class="trace-step__desc">${escapeHtml(step.description || step.action || "")}</div>
            <div class="trace-step__result">${escapeHtml(intentLabel(step.intent))}</div>
          </div>`
          )
          .join("");
    processHtml = `<div class="run-block__label">为你安排（${plan.steps.length} 步）</div><div class="trace-steps">${stepItems}</div>`;
  }

  let resultsHtml = "";
  if (directResults.length) {
    resultsHtml = directResults
      .map(
        (item, idx) => `
        <div class="trace-step">
          <span class="trace-step__num">${idx + 1}</span>
          <div class="trace-step__desc">${escapeHtml(intentLabel(item.intent))}</div>
          <div class="trace-step__result">${escapeHtml(item.result || "")}</div>
        </div>`
      )
      .join("");
  }

  if (!processHtml && !resultsHtml) {
    const keys = Object.keys(userQueries);
    if (keys.length) {
      processHtml = `<div class="run-block__label">我理解的需求</div>${quoteBlock(
        keys.map((k) => `${intentLabel(k)}：${describeValue(userQueries[k])}`).join("\n")
      )}`;
    }
  }

  return `
    <div class="run-detail__head">
      <span class="run-detail__id">本次旅行咨询</span>
      <span class="status-badge status-badge--${escapeHtml(run.status || "completed")}">${escapeHtml(statusLabel(run.status))}</span>
    </div>
    <div class="meta-row">
      <span class="meta-tag">${icon("clock")}${escapeHtml(run.created_at || "—")}</span>
      <span class="meta-tag">${icon("trace")}${escapeHtml(formatDuration(run.duration_ms))}</span>
    </div>
    <div class="run-block">
      <div class="run-block__label">你说的话</div>
      ${quoteBlock(run.user_input || trace.user_input)}
    </div>
    <div class="run-block">
      <div class="run-block__label">涉及的服务</div>
      <div class="intent-row">${intentHtml}</div>
    </div>
    ${trace.follow_up_message ? `<div class="run-block"><div class="run-block__label">需要你确认</div>${quoteBlock(trace.follow_up_message)}</div>` : ""}
    ${processHtml ? `<div class="run-block">${processHtml}</div>` : ""}
    ${resultsHtml ? `<div class="run-block"><div class="run-block__label">服务结果</div><div class="trace-steps">${resultsHtml}</div></div>` : ""}
    ${!processHtml && !resultsHtml ? `<div class="run-block"><div class="empty-state">本次咨询无需额外服务。</div></div>` : ""}
    <div class="run-block">
      <div class="run-block__label">完整答复</div>
      <div class="run-quote run-quote--reply">${escapeHtml(run.message || "—")}</div>
    </div>`;
}