"use strict";

const elements = {
  form: document.querySelector("#run-form"),
  fileInput: document.querySelector("#file-input"),
  dropZone: document.querySelector("#drop-zone"),
  fileList: document.querySelector("#file-list"),
  fileCount: document.querySelector("#file-count"),
  question: document.querySelector("#question"),
  maxActions: document.querySelector("#max-actions"),
  runButton: document.querySelector("#run-button"),
  runButtonLabel: document.querySelector("#run-button span"),
  formMessage: document.querySelector("#form-message"),
  systemState: document.querySelector("#system-state"),
  systemLabel: document.querySelector("#system-label"),
  emptyState: document.querySelector("#empty-state"),
  runContent: document.querySelector("#run-content"),
  runId: document.querySelector("#run-id"),
  runStatus: document.querySelector("#run-status"),
  runClock: document.querySelector("#run-clock"),
  loopCount: document.querySelector("#loop-count"),
  loopLimit: document.querySelector("#loop-limit"),
  eventCount: document.querySelector("#event-count"),
  trace: document.querySelector("#trace"),
  stageRail: document.querySelector("#stage-rail"),
  resultSection: document.querySelector("#result-section"),
  resultTitle: document.querySelector("#result-title"),
  resultBadge: document.querySelector("#result-badge"),
  resultBody: document.querySelector("#result-body"),
  resultError: document.querySelector("#result-error"),
  resultMeta: document.querySelector("#result-meta"),
  consoleOutput: document.querySelector("#console-output"),
};

const MAX_CONSOLE_CHARS = 100_000;
const LLM_STREAM_EVENTS = ["llm", "llm-delta", "llm_delta", "llm-output", "token"];

const state = {
  files: [],
  configured: false,
  checkingConfig: true,
  running: false,
  source: null,
  seenEvents: new Set(),
  timer: null,
  startedAt: 0,
  runId: "",
  terminal: false,
  maxActions: 8,
};

function formatBytes(bytes) {
  if (bytes < 1024) return `${bytes} B`;
  const units = ["KB", "MB", "GB"];
  let value = bytes / 1024;
  let unit = units[0];
  for (let index = 0; value >= 1024 && index < units.length - 1; index += 1) {
    value /= 1024;
    unit = units[index + 1];
  }
  return `${value.toFixed(value >= 10 ? 0 : 1)} ${unit}`;
}

function formatElapsed(totalSeconds) {
  const seconds = Math.max(0, Math.floor(totalSeconds));
  const minutes = Math.floor(seconds / 60);
  return `${String(minutes).padStart(2, "0")}:${String(seconds % 60).padStart(2, "0")}`;
}

function fileKey(file) {
  return `${file.name}:${file.size}:${file.lastModified}`;
}

function addFiles(fileList) {
  const existing = new Set(state.files.map(fileKey));
  for (const file of Array.from(fileList)) {
    const key = fileKey(file);
    if (!existing.has(key) && state.files.length < 50) {
      state.files.push(file);
      existing.add(key);
    }
  }
  elements.fileInput.value = "";
  renderFiles();
}

function removeFile(index) {
  state.files.splice(index, 1);
  renderFiles();
}

function renderFiles() {
  elements.fileList.replaceChildren();
  state.files.forEach((file, index) => {
    const item = document.createElement("li");
    item.className = "file-item";

    const type = document.createElement("span");
    type.className = "file-type";
    const extension = file.name.includes(".")
      ? file.name.split(".").pop().slice(0, 3)
      : "file";
    type.textContent = extension;

    const name = document.createElement("span");
    name.className = "file-name";
    name.textContent = file.name;
    name.title = file.name;

    const meta = document.createElement("span");
    meta.className = "file-size";
    meta.textContent = formatBytes(file.size);

    const remove = document.createElement("button");
    remove.type = "button";
    remove.className = "remove-file";
    remove.setAttribute("aria-label", `Remove ${file.name}`);
    remove.textContent = "×";
    remove.addEventListener("click", () => removeFile(index));

    item.append(type, name, meta, remove);
    elements.fileList.append(item);
  });

  elements.fileCount.textContent = `${state.files.length} selected`;
  updateSubmitState();
}

function updateSubmitState() {
  const hasInput = state.files.length > 0 && elements.question.value.trim().length > 0;
  elements.runButton.disabled =
    state.running || state.checkingConfig || !state.configured || !hasInput;
}

function setSystemState(kind, label) {
  elements.systemState.classList.remove("ready", "error");
  if (kind) elements.systemState.classList.add(kind);
  elements.systemLabel.textContent = label;
}

async function checkConfiguration() {
  state.checkingConfig = true;
  updateSubmitState();
  try {
    const response = await fetch("/api/health", { cache: "no-store" });
    const payload = await response.json();
    state.configured = response.ok && payload.configured === true;
    if (state.configured) {
      setSystemState("ready", `${payload.model} ready`);
    } else {
      setSystemState("error", "API key not configured");
      elements.formMessage.textContent =
        payload.detail || payload.error || "DEEPSEEK_API_KEY is not configured.";
    }
  } catch (error) {
    state.configured = false;
    setSystemState("error", "Server unavailable");
    elements.formMessage.textContent = `Could not reach the local server: ${error.message}`;
  } finally {
    state.checkingConfig = false;
    updateSubmitState();
  }
}

function resetRunView() {
  state.seenEvents.clear();
  state.terminal = false;
  state.runId = "";
  state.maxActions = Number.parseInt(elements.maxActions.value, 10) || 8;
  state.startedAt = Date.now();
  elements.emptyState.hidden = true;
  elements.runContent.hidden = false;
  elements.trace.replaceChildren();
  elements.resultSection.hidden = true;
  elements.resultBody.replaceChildren();
  elements.resultError.hidden = true;
  elements.resultError.textContent = "";
  elements.resultMeta.replaceChildren();
  elements.consoleOutput.textContent = "";
  elements.runId.textContent = "run —";
  elements.runStatus.className = "run-status live";
  elements.runStatus.textContent = "Uploading";
  elements.loopCount.textContent = "0";
  elements.loopLimit.textContent = String(state.maxActions);
  elements.eventCount.textContent = "Waiting for events";
  resetStages();
  setStage("think");
}

function startClock() {
  window.clearInterval(state.timer);
  const tick = () => {
    elements.runClock.textContent = formatElapsed((Date.now() - state.startedAt) / 1000);
  };
  tick();
  state.timer = window.setInterval(tick, 1000);
}

function stopClock() {
  window.clearInterval(state.timer);
  state.timer = null;
  if (state.startedAt) {
    elements.runClock.textContent = formatElapsed((Date.now() - state.startedAt) / 1000);
  }
}

async function submitRun(event) {
  event.preventDefault();
  elements.formMessage.textContent = "";
  if (!state.configured) {
    elements.formMessage.textContent = "Configure DEEPSEEK_API_KEY before starting a run.";
    return;
  }
  if (!state.files.length) {
    elements.formMessage.textContent = "Choose at least one data file.";
    return;
  }
  if (!elements.question.value.trim()) {
    elements.formMessage.textContent = "Enter an analysis question.";
    elements.question.focus();
    return;
  }

  state.running = true;
  elements.runButton.classList.add("is-running");
  elements.runButtonLabel.textContent = "Running";
  updateSubmitState();
  resetRunView();
  startClock();

  const body = new FormData();
  body.append("question", elements.question.value.trim());
  body.append("max_actions", String(state.maxActions));
  state.files.forEach((file) => body.append("files", file, file.name));

  try {
    const response = await fetch("/api/runs", {
      method: "POST",
      body,
    });
    const payload = await response.json();
    if (!response.ok) {
      throw new Error(payload.error || `Server returned ${response.status}`);
    }
    state.runId = payload.run_id;
    elements.runId.textContent = `run ${payload.run_id}`;
    elements.runStatus.textContent = "Running";
    connectToRun(payload.events_url);
  } catch (error) {
    state.running = false;
    elements.runButton.classList.remove("is-running");
    elements.runButtonLabel.textContent = "Run analysis";
    updateSubmitState();
    stopClock();
    elements.runStatus.className = "run-status failure";
    elements.runStatus.textContent = "Error";
    elements.formMessage.textContent = error.message;
    appendLocalError(error.message);
  }
}

function connectToRun(eventsUrl) {
  if (state.source) state.source.close();
  const source = new EventSource(eventsUrl);
  state.source = source;

  source.addEventListener("update", (event) => {
    const runEvent = JSON.parse(event.data);
    handleRunEvent(runEvent);
  });

  for (const eventName of LLM_STREAM_EVENTS) {
    source.addEventListener(eventName, (event) => {
      appendLlmStream(event.data);
    });
  }
  source.onmessage = (event) => appendLlmStream(event.data);

  source.addEventListener("done", () => {
    state.terminal = true;
    appendConsole("[done] stream closed");
    source.close();
    state.source = null;
    finishRunUi();
  });

  source.onerror = () => {
    if (state.terminal) return;
    elements.runStatus.textContent = "Reconnecting";
    elements.eventCount.textContent = "Stream interrupted";
  };
}

function handleRunEvent(runEvent) {
  if (state.seenEvents.has(runEvent.seq)) return;
  state.seenEvents.add(runEvent.seq);

  appendConsole(JSON.stringify(runEvent));
  appendTrace(runEvent);
  updateStages(runEvent);
  elements.eventCount.textContent = `${state.seenEvents.size} event${state.seenEvents.size === 1 ? "" : "s"}`;

  if (runEvent.index) {
    elements.loopCount.textContent = String(runEvent.index);
  }

  if (runEvent.kind === "result") {
    if (runEvent.data?.status === "completed") {
      elements.runStatus.className = "run-status success";
      elements.runStatus.textContent = "Complete";
      renderResult(runEvent);
    } else {
      elements.runStatus.className = "run-status failure";
      elements.runStatus.textContent = "Failed";
      renderFailure(runEvent);
    }
  } else if (runEvent.kind === "error") {
    elements.runStatus.className = "run-status failure";
    elements.runStatus.textContent = "Failed";
    renderFailure(runEvent);
  } else if (runEvent.kind !== "thinking") {
    elements.runStatus.className = "run-status live";
    elements.runStatus.textContent = statusLabel(runEvent.kind);
  }

  if (runEvent.terminal) {
    state.terminal = true;
  }
}

function statusLabel(kind) {
  const labels = {
    queued: "Queued",
    phase: "Preparing",
    action: "Decided",
    executing: "Executing",
    observation: "Observed",
    review: "Reviewing",
    warning: "Recovering",
  };
  return labels[kind] || "Running";
}

function appendLlmStream(raw) {
  let text = raw;
  try {
    const decoded = JSON.parse(raw);
    if (decoded && typeof decoded === "object") {
      text =
        decoded.text ??
        decoded.delta ??
        decoded.content ??
        decoded.output ??
        JSON.stringify(decoded);
    } else {
      text = String(decoded);
    }
  } catch {
    text = raw;
  }
  elements.consoleOutput.textContent += String(text);
  trimConsole();
  elements.consoleOutput.scrollTop = elements.consoleOutput.scrollHeight;
}

function appendConsole(text) {
  const timestamp = new Date().toLocaleTimeString([], {
    hour12: false,
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
  elements.consoleOutput.textContent += `[${timestamp}] ${text}\n`;
  trimConsole();
  elements.consoleOutput.scrollTop = elements.consoleOutput.scrollHeight;
}

function trimConsole() {
  const output = elements.consoleOutput;
  if (output.textContent.length > MAX_CONSOLE_CHARS) {
    output.textContent = output.textContent.slice(-MAX_CONSOLE_CHARS);
  }
}

function appendLocalError(message) {
  const runEvent = {
    seq: -Date.now(),
    at: new Date().toISOString(),
    elapsed: (Date.now() - state.startedAt) / 1000,
    kind: "error",
    title: "Could not start the run",
    detail: message,
    terminal: true,
  };
  appendConsole(JSON.stringify(runEvent));
  appendTrace(runEvent);
}

function appendTrace(runEvent) {
  const traceWrap = elements.trace.closest(".trace-wrap");
  const wasNearBottom =
    traceWrap.scrollHeight - traceWrap.scrollTop - traceWrap.clientHeight < 80;

  const item = document.createElement("article");
  item.className = "trace-item";
  item.dataset.kind = runEvent.kind;

  const node = document.createElement("span");
  node.className = "trace-node";
  node.setAttribute("aria-hidden", "true");

  const card = document.createElement("div");
  card.className = "trace-card";

  const meta = document.createElement("div");
  meta.className = "trace-meta";
  if (runEvent.index) {
    const loop = document.createElement("span");
    loop.textContent = `loop ${String(runEvent.index).padStart(2, "0")}`;
    meta.append(loop);
  }
  const type = document.createElement("span");
  type.className = "trace-type";
  type.textContent = runEvent.kind;
  const time = document.createElement("time");
  time.className = "trace-time";
  time.dateTime = runEvent.at;
  time.textContent = new Date(runEvent.at).toLocaleTimeString([], {
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
  meta.append(type, time);

  const title = document.createElement("h4");
  title.textContent = runEvent.title;

  const detail = document.createElement("p");
  detail.className = "trace-detail";
  detail.textContent = runEvent.detail || "";

  card.append(meta, title);
  if (runEvent.detail) card.append(detail);
  const details = traceDetails(runEvent);
  if (details) card.append(details);

  item.append(node, card);
  elements.trace.append(item);

  if (wasNearBottom) {
    requestAnimationFrame(() => {
      traceWrap.scrollTop = traceWrap.scrollHeight;
    });
  }
}

function traceDetails(runEvent) {
  const data = runEvent.data || {};
  if (runEvent.kind === "action" && data.action) {
    const action = data.action;
    if (action.action === "run_python") {
      return detailsBlock("View Python", action.code);
    }
    if (action.action === "run_skill") {
      return detailsBlock(
        "View skill arguments",
        JSON.stringify(action.arguments || {}, null, 2),
      );
    }
    if (action.action === "answer") {
      return detailsBlock("View candidate answer", action.answer);
    }
  }

  if (runEvent.kind === "observation" && data.result) {
    const wrapper = document.createElement("details");
    wrapper.className = "trace-details";
    const summary = document.createElement("summary");
    summary.textContent = "View output";
    wrapper.append(summary);

    const result = data.result;
    if (result.stdout) {
      wrapper.append(outputBlock("stdout", result.stdout));
    }
    if (result.stderr) {
      wrapper.append(outputBlock("stderr", result.stderr));
    }
    if (!result.stdout && !result.stderr) {
      wrapper.append(outputBlock("output", "No console output."));
    }
    return wrapper;
  }

  if (runEvent.kind === "review" && data.review) {
    return detailsBlock(
      "View review",
      JSON.stringify(data.review, null, 2),
    );
  }
  return null;
}

function detailsBlock(label, content) {
  const wrapper = document.createElement("details");
  wrapper.className = "trace-details";
  const summary = document.createElement("summary");
  summary.textContent = label;
  const pre = document.createElement("pre");
  pre.textContent = String(content || "");
  wrapper.append(summary, pre);
  return wrapper;
}

function outputBlock(label, content) {
  const wrapper = document.createElement("div");
  wrapper.className = "output-block";
  const heading = document.createElement("span");
  heading.className = "output-label";
  heading.textContent = label;
  const pre = document.createElement("pre");
  pre.textContent = content;
  wrapper.append(heading, pre);
  return wrapper;
}

function updateStages(runEvent) {
  if (runEvent.kind === "thinking") {
    setStage("think");
  } else if (runEvent.kind === "action") {
    const actionType = runEvent.data?.action?.action;
    if (actionType === "answer") {
      markComplete(["think", "act"]);
      setStage("answer");
    } else {
      markComplete(["think"]);
      setStage("act");
    }
  } else if (runEvent.kind === "executing") {
    markComplete(["think", "act"]);
    setStage("observe");
  } else if (runEvent.kind === "observation") {
    markComplete(["think", "act", "observe"]);
    setStage("think");
  } else if (runEvent.kind === "review") {
    markComplete(["think", "act", "observe"]);
    setStage("answer");
  } else if (runEvent.kind === "result" || runEvent.kind === "error") {
    markComplete(["think", "act", "observe", "answer"]);
  }
}

function setStage(activeStage) {
  for (const item of elements.stageRail.querySelectorAll("li")) {
    const active = item.dataset.stage === activeStage;
    item.classList.toggle("active", active);
    if (active) item.classList.remove("complete");
  }
}

function resetStages() {
  for (const item of elements.stageRail.querySelectorAll("li")) {
    item.classList.remove("active", "complete");
  }
}

function markComplete(stages) {
  for (const item of elements.stageRail.querySelectorAll("li")) {
    if (stages.includes(item.dataset.stage)) {
      item.classList.add("complete");
      item.classList.remove("active");
    } else {
      item.classList.remove("complete");
    }
  }
}

function renderResult(runEvent) {
  const data = runEvent.data || {};
  elements.resultSection.hidden = false;
  elements.resultTitle.textContent = "Analysis answer";
  elements.resultBadge.className = "result-badge";
  elements.resultBadge.textContent = "Complete";
  elements.resultBody.replaceChildren();
  elements.resultError.hidden = true;
  elements.resultBody.innerHTML = renderMarkdown(data.answer || "No answer text was returned.");
  elements.resultMeta.replaceChildren();
  addMeta("actions", String(data.action_count ?? 0));
  addMeta("iteration", String(data.iteration ?? 1));
  if (data.review?.accepted) addMeta("review", "accepted");
  elements.resultSection.scrollIntoView({ behavior: "smooth", block: "nearest" });
}

function renderFailure(runEvent) {
  const data = runEvent.data || {};
  elements.resultSection.hidden = false;
  elements.resultTitle.textContent = "Run did not complete";
  elements.resultBadge.className = "result-badge failure";
  elements.resultBadge.textContent = "Failed";
  elements.resultBody.replaceChildren();
  elements.resultError.hidden = false;
  elements.resultError.textContent = data.error || runEvent.detail || "Unknown error.";
  elements.resultMeta.replaceChildren();
  if (data.action_count !== undefined) {
    addMeta("actions", String(data.action_count));
  }
  if (data.iteration !== undefined) {
    addMeta("iteration", String(data.iteration));
  }
}

function addMeta(label, value) {
  const item = document.createElement("span");
  item.textContent = `${label}: ${value}`;
  elements.resultMeta.append(item);
}

function finishRunUi() {
  state.running = false;
  elements.runButton.classList.remove("is-running");
  elements.runButtonLabel.textContent = "Run analysis";
  stopClock();
  updateSubmitState();
}

function escapeHtml(value) {
  return String(value)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#039;");
}

function renderInline(value) {
  return escapeHtml(value)
    .replace(/`([^`\n]+)`/g, "<code>$1</code>")
    .replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>")
    .replace(/(^|[^*])\*([^*\n]+)\*(?!\*)/g, "$1<em>$2</em>")
    .replace(
      /\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g,
      '<a href="$2" target="_blank" rel="noreferrer">$1</a>',
    );
}

function renderMarkdown(source) {
  const lines = String(source).replaceAll("\r\n", "\n").split("\n");
  const output = [];
  let paragraph = [];
  let listType = "";
  let codeFence = false;
  let codeLines = [];

  const flushParagraph = () => {
    if (paragraph.length) {
      output.push(`<p>${renderInline(paragraph.join(" "))}</p>`);
      paragraph = [];
    }
  };
  const flushList = () => {
    if (listType) {
      output.push(`</${listType}>`);
      listType = "";
    }
  };
  const flushBlocks = () => {
    flushParagraph();
    flushList();
  };

  for (const line of lines) {
    if (line.trim().startsWith("```")) {
      flushBlocks();
      if (codeFence) {
        output.push(`<pre><code>${escapeHtml(codeLines.join("\n"))}</code></pre>`);
        codeLines = [];
        codeFence = false;
      } else {
        codeFence = true;
      }
      continue;
    }
    if (codeFence) {
      codeLines.push(line);
      continue;
    }

    if (!line.trim()) {
      flushBlocks();
      continue;
    }

    const heading = line.match(/^(#{1,4})\s+(.+)$/);
    if (heading) {
      flushBlocks();
      const level = heading[1].length;
      output.push(`<h${level}>${renderInline(heading[2])}</h${level}>`);
      continue;
    }

    if (/^\s*([-*_])\1\1+\s*$/.test(line)) {
      flushBlocks();
      output.push("<hr>");
      continue;
    }

    const unordered = line.match(/^\s*[-*+]\s+(.+)$/);
    const ordered = line.match(/^\s*\d+[.)]\s+(.+)$/);
    if (unordered || ordered) {
      flushParagraph();
      const nextType = unordered ? "ul" : "ol";
      if (listType !== nextType) {
        flushList();
        output.push(`<${nextType}>`);
        listType = nextType;
      }
      output.push(`<li>${renderInline((unordered || ordered)[1])}</li>`);
      continue;
    }

    const quote = line.match(/^\s*>\s?(.*)$/);
    if (quote) {
      flushBlocks();
      output.push(`<blockquote>${renderInline(quote[1])}</blockquote>`);
      continue;
    }

    paragraph.push(line.trim());
  }

  if (codeFence) {
    output.push(`<pre><code>${escapeHtml(codeLines.join("\n"))}</code></pre>`);
  }
  flushBlocks();
  return output.join("");
}

elements.fileInput.addEventListener("change", (event) => addFiles(event.target.files));
elements.question.addEventListener("input", updateSubmitState);
elements.form.addEventListener("submit", submitRun);

for (const eventName of ["dragenter", "dragover"]) {
  elements.dropZone.addEventListener(eventName, (event) => {
    event.preventDefault();
    elements.dropZone.classList.add("is-dragging");
  });
}

for (const eventName of ["dragleave", "drop"]) {
  elements.dropZone.addEventListener(eventName, (event) => {
    event.preventDefault();
    elements.dropZone.classList.remove("is-dragging");
  });
}

elements.dropZone.addEventListener("drop", (event) => {
  if (event.dataTransfer?.files?.length) addFiles(event.dataTransfer.files);
});

renderFiles();
checkConfiguration();
