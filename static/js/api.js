// SmartVoyage 前端 API 封装

async function parseError(res) {
  let payload = null;
  try {
    payload = await res.json();
  } catch {
    payload = null;
  }
  const message = payload?.message || "服务暂时没有响应，请稍后再试";
  const error = new Error(message);
  error.code = payload?.code || "http_error";
  error.status = res.status;
  error.errors = payload?.errors || [];
  throw error;
}

async function request(path, options = {}) {
  const init = {
    method: options.method || "GET",
    headers: { Accept: "application/json" },
    signal: options.signal,
  };
  if (options.body !== undefined) {
    init.headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(options.body);
  }
  let res;
  try {
    res = await fetch(path, init);
  } catch (err) {
    if (err?.name === "AbortError") throw err;
    const error = new Error("暂时没能连上旅行助手，请检查网络后再试");
    error.code = "network_error";
    throw error;
  }
  if (!res.ok) await parseError(res);
  const payload = await res.json();
  return payload?.data !== undefined ? payload.data : payload;
}

export const api = {
  health: () => request("/api/health"),
  config: () => request("/api/config"),
  dependencies: () => request("/api/health/dependencies"),
  agents: () => request("/api/agents"),
  memory: () => request("/api/memory"),
  clearMemory: () => request("/api/memory/clear", { method: "POST", body: {} }),
  updateProfile: (profile) =>
    request("/api/memory/profile", { method: "POST", body: { profile } }),
  runs: () => request("/api/runs"),
  runDetail: (runId) => request(`/api/runs/${encodeURIComponent(runId)}`),
  chat: (message) => request("/api/chat", { method: "POST", body: { message } }),
};

// 流式对话：解析 SSE，实时回调阶段进度与逐片内容
export async function streamChat(message, { onChunk, onRunId, onProgress, signal } = {}) {
  let res;
  try {
    res = await fetch("/api/chat/stream", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Accept: "text/event-stream",
      },
      body: JSON.stringify({ message }),
      signal,
    });
  } catch (err) {
    if (err?.name === "AbortError") throw err;
    const error = new Error("暂时没能连上旅行助手，请检查网络后再试");
    error.code = "network_error";
    throw error;
  }
  if (!res.ok) await parseError(res);
  if (!res.body) throw new Error("当前浏览器不支持流式响应");

  const reader = res.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let buffer = "";
  let fullText = "";
  let streamError = null;

  // 收到 [DONE] 或流结束时统一收尾，避免错误事件被读取循环吞掉
  const finish = () => {
    if (streamError) throw streamError;
    return fullText;
  };

  const handleEvent = (raw) => {
    const dataLines = raw
      .split("\n")
      .filter((line) => line.startsWith("data:"))
      .map((line) => line.slice(5).trimStart());
    if (!dataLines.length) return false;
    const payload = dataLines.join("\n");
    if (payload === "[DONE]") return true;
    let event;
    try {
      event = JSON.parse(payload);
    } catch {
      // 忽略无法解析的心跳或注释行
      return false;
    }
    if (event.type === "error") {
      streamError = new Error(event.message || "请求失败，请稍后重试");
      return true;
    }
    // reset：正文已经流式输出过，这里用服务端权威文本对齐一次，避免残留
    if (event.type === "reset") {
      fullText = typeof event.text === "string" ? event.text : "";
      if (onChunk) onChunk("", fullText);
      return false;
    }
    if (event.run_id && onRunId) onRunId(event.run_id);
    if (event.type === "progress" && onProgress) onProgress(event);
    if (typeof event.chunk === "string" && event.chunk) {
      fullText += event.chunk;
      if (onChunk) onChunk(event.chunk, fullText);
    }
    return false;
  };

  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    let index;
    while ((index = buffer.indexOf("\n\n")) !== -1) {
      const raw = buffer.slice(0, index);
      buffer = buffer.slice(index + 2);
      if (handleEvent(raw)) {
        try {
          await reader.cancel();
        } catch {
          // 忽略取消异常
        }
        return finish();
      }
    }
  }
  if (buffer.trim()) handleEvent(buffer);
  return finish();
}