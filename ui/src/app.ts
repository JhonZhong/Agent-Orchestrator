import {
  App,
  applyDocumentTheme,
  applyHostStyleVariables,
} from "@modelcontextprotocol/ext-apps";

type TaskSummary = {
  id: string;
  title: string;
  description?: string;
  status: string;
  adapter: string;
  adapter_version?: string;
  role?: string;
  model?: string | null;
  resolved_model?: string;
  reasoning_effort?: string | null;
  resolved_reasoning_effort?: string;
  scope: string[];
  depends_on: string[];
  retry_count: number;
  max_retries: number;
  worktree_path?: string | null;
  branch_name?: string | null;
  worker_pid?: number | null;
  last_error?: string | null;
  attempt_no?: number;
  started_at?: number | null;
  finished_at?: number | null;
  duration_sec?: number | null;
  termination_reason?: string | null;
  command_argv?: string[];
  token_usage?: { input_tokens?: number; cached_input_tokens?: number; output_tokens?: number } | null;
  last_progress?: string;
  prompt_path?: string | null;
  log_path?: string | null;
  contract_status?: string | null;
  scope_violations?: string[];
  latest_feedback?: string | null;
  is_reviewing?: boolean;
};

type NotificationItem = {
  notification_id: number;
  run_id: string;
  task_id?: string | null;
  level: string;
  code: string;
  message: string;
  acknowledged: boolean;
  created_at: number;
};

type ReviewItem = {
  attempt_no: number;
  decision: string;
  feedback: string;
  reviewer_adapter?: string | null;
  reviewer_model?: string | null;
  summary?: string | null;
  issues?: Array<{ severity: string; file: string; message: string }>;
  tests_verified?: Array<{ command: string; passed: boolean; notes: string }>;
  created_at: number;
};

type RunEntry = {
  run_id: string;
  repo_path: string;
  repo_name?: string;
  base_branch: string;
  goal: string;
  status: string;
  created_at?: number;
  updated_at?: number;
  counts?: Record<string, number>;
};

type RuntimeSettings = {
  default_adapter: string;
  default_model: string | null;
  default_reasoning_effort: string | null;
  max_concurrency: number;
  auto_review: boolean;
  auto_rework: boolean;
  available_adapters: string[];
  codex_defaults?: { model?: string | null; reasoning_effort?: string | null };
  suggested_models?: string[];
  reasoning_effort_options?: string[];
};

type Snapshot = {
  repo_path: string;
  max_concurrency?: number;
  active_reviews?: string[];
  notifications?: NotificationItem[];
  run: {
    run_id: string;
    base_branch: string;
    goal: string;
    status: string;
    auto_review?: boolean;
    auto_rework?: boolean;
    created_at?: number;
    updated_at?: number;
  } | null;
  tasks: TaskSummary[];
};

type BoardState = {
  selected_repo: string | null;
  selected_run_id: string | null;
  runs: RunEntry[];
  snapshot: Snapshot | null;
  notifications?: NotificationItem[];
  available_adapters: string[];
  settings?: RuntimeSettings;
};

type AttemptDetail = {
  attempt_no: number;
  adapter_name: string;
  adapter_version: string;
  requested_model?: string | null;
  resolved_model?: string;
  reasoning_effort?: string | null;
  command_argv?: string[];
  prompt_path?: string | null;
  log_path?: string | null;
  duration_sec?: number | null;
  exit_code?: number | null;
  termination_reason?: string | null;
  contract_status?: string | null;
  token_usage?: { input_tokens?: number; cached_input_tokens?: number; output_tokens?: number } | null;
  events_summary?: Array<{ type: string; summary: string }>;
  prompt_text?: string;
  log_tail?: string;
};

type TaskDebug = {
  repo_path: string;
  run_id: string;
  task_id: string;
  task: TaskSummary;
  attempts: Array<{
    attempt_no: number;
    adapter_name: string;
    resolved_model?: string;
    exit_code?: number | null;
    contract_status?: string | null;
    duration_sec?: number | null;
  }>;
  selected_attempt: AttemptDetail | null;
  contract_status?: string | null;
  worker_result?: {
    status?: string;
    summary?: string;
    files_changed?: string[];
    tests_run?: Array<{ command: string; passed: boolean; notes: string }>;
    known_risks?: string[];
    follow_up_notes?: string;
  } | null;
  git_facts?: {
    head_sha?: string;
    commit_count?: number;
    is_dirty?: boolean;
    changed_files?: string[];
    diff_stat?: string;
    scope_violations?: string[];
  } | null;
  scope_violations: string[];
  diff: string;
  reviews: ReviewItem[];
};

const TASK_STATUS_LABEL: Record<string, string> = {
  PENDING: "等待前置",
  READY: "就绪",
  RUNNING: "执行中",
  REVIEW: "待审查",
  APPROVED: "已通过",
  INTEGRATING: "集成中",
  MERGED: "已合并",
  BLOCKED: "已阻塞",
  FAILED: "失败",
  NEEDS_HUMAN: "需人工介入",
};

const RUN_STATUS_LABEL: Record<string, string> = {
  ACTIVE: "进行中",
  COMPLETED: "已完成",
  FAILED: "失败",
  NEEDS_HUMAN: "需人工介入",
};

const CONTRACT_LABEL: Record<string, string> = {
  VALID: "契约完整",
  PARTIAL_CONTRACT: "部分契约",
  MISSING: "无结果",
  INVALID: "格式无效",
};

const EFFORT_LABELS: Record<string, string> = {
  "": "默认",
  low: "低",
  medium: "中",
  high: "高",
  xhigh: "超高",
};

const REVIEW_DECISION_LABEL: Record<string, string> = {
  approve: "通过",
  request_changes: "退回修改",
  needs_human: "转人工",
};

const SEVERITY_LABEL: Record<string, string> = {
  blocker: "阻塞",
  warning: "警告",
  nit: "建议",
};

const app = new App({ name: "智能体编排看板", version: "0.2.0" }, {});

const state: {
  board: BoardState | null;
  selectedTaskId: string | null;
  inspectorOpen: boolean;
  selectedAttemptNo: number | null;
  debug: TaskDebug | null;
  activeTab: "overview" | "logs" | "changes";
  autoRefresh: boolean;
  inFlight: boolean;
  toast: { text: string; isError: boolean } | null;
  feedbackDraft: string;
  taskModelDraft: string;
  taskEffortDraft: string;
  deleteBranchDraft: boolean;
  customModelMode: boolean;
  customModelDraft: string;
} = {
  board: null,
  selectedTaskId: null,
  inspectorOpen: false,
  selectedAttemptNo: null,
  debug: null,
  activeTab: "overview",
  autoRefresh: true,
  inFlight: false,
  toast: null,
  feedbackDraft: "",
  taskModelDraft: "",
  taskEffortDraft: "",
  deleteBranchDraft: false,
  customModelMode: false,
  customModelDraft: "",
};

function esc(value: unknown): string {
  const s = value == null ? "" : String(value);
  return s
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

function statusLabel(status: string): string {
  return TASK_STATUS_LABEL[status] || status;
}

function runStatusLabel(status: string): string {
  return RUN_STATUS_LABEL[status] || status;
}

function formatEffort(val?: string | null): string {
  if (!val) return "默认";
  const cleaned = val.replace(/\s*\(默认\)\s*$/, "").trim();
  const mapped = EFFORT_LABELS[cleaned] || cleaned;
  return val.includes("(默认)") ? `${mapped}(默认)` : mapped;
}

function formatRelativeTime(ts?: number): string {
  if (!ts) return "刚刚";
  const diffSec = Math.max(0, Math.floor(Date.now() / 1000 - ts));
  if (diffSec < 60) return "刚刚";
  if (diffSec < 3600) return `${Math.floor(diffSec / 60)}分钟前`;
  if (diffSec < 86400) return `${Math.floor(diffSec / 3600)}小时前`;
  const d = new Date(ts * 1000);
  const mm = String(d.getMonth() + 1).padStart(2, "0");
  const dd = String(d.getDate()).padStart(2, "0");
  const hh = String(d.getHours()).padStart(2, "0");
  const mi = String(d.getMinutes()).padStart(2, "0");
  return `${mm}-${dd} ${hh}:${mi}`;
}

function truncateText(text: string, maxLen = 20): string {
  const cleaned = text.trim().replace(/\s+/g, " ");
  if (cleaned.length <= maxLen) return cleaned;
  return `${cleaned.slice(0, maxLen)}…`;
}

function formatSessionOption(r: RunEntry): string {
  const proj = r.repo_name || r.repo_path;
  const goalShort = truncateText(r.goal || "未命名会话", 18);
  const relTime = formatRelativeTime(r.updated_at || r.created_at);
  const total = r.counts?.total ?? 0;
  const done = (r.counts?.APPROVED ?? 0) + (r.counts?.MERGED ?? 0);
  const progress = total > 0 ? `${done}/${total}` : "0/0";
  return `【${proj}】${goalShort} · ${relTime} · ${progress} · ${runStatusLabel(r.status)}`;
}

function fmtDuration(sec: number | null | undefined, startedAt?: number | null, status?: string): string {
  let effective = sec;
  if (status === "RUNNING" && startedAt) {
    effective = Math.max(0, Date.now() / 1000 - startedAt);
  }
  if (effective == null || Number.isNaN(effective)) return "-";
  if (effective < 60) return `${effective.toFixed(1)}秒`;
  const m = Math.floor(effective / 60);
  const s = Math.floor(effective % 60);
  return `${m}分${s}秒`;
}

function toFileUri(winOrPosixPath: string): string {
  const normalized = winOrPosixPath.replaceAll("\\", "/");
  if (/^[a-zA-Z]:\//.test(normalized)) {
    return `file:///${encodeURI(normalized)}`;
  }
  return `file://${encodeURI(normalized)}`;
}

function parseToolPayload(result: any): any {
  if (!result) return null;
  if (result.structuredContent) return result.structuredContent;
  const txt = result?.content?.[0]?.text;
  if (typeof txt === "string" && txt.trim().startsWith("{")) {
    try {
      return JSON.parse(txt);
    } catch {
      return null;
    }
  }
  return null;
}

function applyIncomingBoardPayload(payload: any): void {
  if (!payload) return;
  if (Array.isArray(payload.runs) && "snapshot" in payload) {
    state.board = payload as BoardState;
  } else if (payload.run && Array.isArray(payload.tasks)) {
    const repo = payload.repo_path || state.board?.selected_repo || null;
    const runId = payload.run.run_id;
    state.board = {
      selected_repo: repo,
      selected_run_id: runId,
      runs: state.board?.runs || [],
      snapshot: payload as Snapshot,
      available_adapters: state.board?.available_adapters || ["codex"],
      settings: state.board?.settings,
    };
  }
  const tasks = state.board?.snapshot?.tasks || [];
  if (state.selectedTaskId && !tasks.some((t) => t.id === state.selectedTaskId)) {
    state.selectedTaskId = null;
    state.inspectorOpen = false;
    state.debug = null;
  }
}

async function callToolJson(name: string, args: Record<string, unknown>): Promise<any> {
  const res = await app.callServerTool({ name, arguments: args });
  if (res.isError) {
    const msg = (res.content?.[0] as any)?.text || `工具 ${name} 调用失败`;
    throw new Error(msg);
  }
  return parseToolPayload(res);
}

async function refreshBoard(repoPath?: string | null, runId?: string | null): Promise<void> {
  if (state.inFlight) return;
  state.inFlight = true;
  render();
  try {
    const payload = await callToolJson("app_get_board_state", {
      repo_path: repoPath ?? state.board?.selected_repo ?? null,
      run_id: runId ?? state.board?.selected_run_id ?? null,
    });
    applyIncomingBoardPayload(payload);
    if (state.inspectorOpen && state.selectedTaskId && state.board?.selected_repo && state.board?.selected_run_id) {
      await loadTaskDebug(state.selectedTaskId, state.selectedAttemptNo, false);
    }
  } catch (err: any) {
    state.toast = { text: err?.message || String(err), isError: true };
  } finally {
    state.inFlight = false;
    render();
  }
}

async function loadTaskDebug(
  taskId: string,
  attemptNo: number | null = null,
  manageFlight = true
): Promise<void> {
  const repo = state.board?.selected_repo;
  const runId = state.board?.selected_run_id;
  if (!repo || !runId) return;
  if (manageFlight) {
    if (state.inFlight) return;
    state.inFlight = true;
    render();
  }
  try {
    const dbg = await callToolJson("app_get_task_debug", {
      repo_path: repo,
      run_id: runId,
      task_id: taskId,
      attempt_no: attemptNo,
    });
    if (dbg) {
      state.debug = dbg as TaskDebug;
      state.taskModelDraft = state.debug.task?.model || "";
      state.taskEffortDraft = state.debug.task?.reasoning_effort || "";
    }
  } catch (err: any) {
    state.toast = { text: err?.message || String(err), isError: true };
  } finally {
    if (manageFlight) {
      state.inFlight = false;
      render();
    }
  }
}

async function updateGlobalSettings(patch: {
  default_adapter?: string;
  default_model?: string;
  default_reasoning_effort?: string;
}): Promise<void> {
  if (state.inFlight) return;
  state.inFlight = true;
  state.toast = null;
  render();
  try {
    const payload = await callToolJson("app_update_settings", {
      ...patch,
      repo_path: state.board?.selected_repo ?? null,
      run_id: state.board?.selected_run_id ?? null,
    });
    if (payload?.board_state) {
      applyIncomingBoardPayload(payload.board_state);
    }
    state.customModelMode = false;
    state.toast = { text: "默认执行配置已更新并保存", isError: false };
  } catch (err: any) {
    state.toast = { text: err?.message || String(err), isError: true };
  } finally {
    state.inFlight = false;
    render();
  }
}

async function runAction(
  taskId: string,
  action: "dispatch" | "retry" | "cancel" | "approve" | "request_changes" | "cleanup" | "run_review",
  opts: { feedback?: string; model?: string; reasoningEffort?: string; deleteBranch?: boolean } = {}
): Promise<void> {
  const repo = state.board?.selected_repo;
  const runId = state.board?.selected_run_id;
  if (!repo || !runId || state.inFlight) return;
  state.inFlight = true;
  state.toast = null;
  render();
  try {
    const payload = await callToolJson("app_task_action", {
      repo_path: repo,
      run_id: runId,
      task_id: taskId,
      action,
      feedback: opts.feedback ?? "",
      model: opts.model !== undefined ? opts.model : null,
      reasoning_effort: opts.reasoningEffort !== undefined ? opts.reasoningEffort : null,
      delete_branch: Boolean(opts.deleteBranch),
    });
    if (payload?.board_state) {
      applyIncomingBoardPayload(payload.board_state);
    }
    const actionNames: Record<string, string> = {
      dispatch: "派发执行",
      retry: "重试执行",
      cancel: "取消任务",
      approve: "审批通过",
      request_changes: "退回修改",
      cleanup: "清理工作区",
      run_review: "启动 AI 审查",
    };
    if (payload && payload.ok === false) {
      state.toast = { text: `${actionNames[action] || action}未执行：${payload.error}`, isError: true };
    } else {
      state.toast = { text: `已${actionNames[action] || action}`, isError: false };
      if (action === "request_changes" || action === "approve") {
        state.feedbackDraft = "";
      }
    }
    if (state.inspectorOpen && state.selectedTaskId) {
      await loadTaskDebug(state.selectedTaskId, null, false);
    }
  } catch (err: any) {
    state.toast = { text: err?.message || String(err), isError: true };
  } finally {
    state.inFlight = false;
    render();
  }
}

async function dispatchReadyParallel(): Promise<void> {
  const repo = state.board?.selected_repo;
  const runId = state.board?.selected_run_id;
  if (!repo || !runId || state.inFlight) return;
  state.inFlight = true;
  state.toast = null;
  render();
  try {
    const payload = await callToolJson("app_dispatch_ready", {
      repo_path: repo,
      run_id: runId,
    });
    if (payload?.board_state) {
      applyIncomingBoardPayload(payload.board_state);
    }
    const dr = payload?.dispatch_result;
    const started = (dr?.dispatched_tasks || []).length;
    const scopeDef = (dr?.deferred_due_to_scope_conflict || []).length;
    const parts = [started > 0 ? `已并行启动 ${started} 个任务` : "当前无可执行任务"];
    if (scopeDef > 0) parts.push(`${scopeDef} 个因目录范围重叠自动延后串行`);
    state.toast = { text: parts.join("；"), isError: false };
    if (state.inspectorOpen && state.selectedTaskId) {
      await loadTaskDebug(state.selectedTaskId, null, false);
    }
  } catch (err: any) {
    state.toast = { text: err?.message || String(err), isError: true };
  } finally {
    state.inFlight = false;
    render();
  }
}

async function ackNotification(notificationId: number): Promise<void> {
  const repo = state.board?.selected_repo;
  if (!repo || state.inFlight) return;
  state.inFlight = true;
  render();
  try {
    const payload = await callToolJson("app_ack_notification", {
      repo_path: repo,
      notification_id: notificationId,
    });
    if (payload?.board_state) {
      applyIncomingBoardPayload(payload.board_state);
    }
  } catch (err: any) {
    state.toast = { text: err?.message || String(err), isError: true };
  } finally {
    state.inFlight = false;
    render();
  }
}

async function openFileInPane(filePath: string): Promise<void> {
  try {
    const res: any = await app.request(
      {
        method: "com.google.antigravity/toggle-aux-pane",
        params: { tabType: "fileView", uri: toFileUri(filePath) },
      } as any,
      { parse: (v: unknown) => v } as any
    );
    if (res?.isError) {
      state.toast = { text: `无法在侧边打开文件：${filePath}`, isError: true };
      render();
    }
  } catch {
    state.toast = { text: `文件路径：${filePath}`, isError: false };
    render();
  }
}

function renderDiffHtml(diffText: string): string {
  if (!diffText.trim()) return `<div class="muted">暂无代码变更。</div>`;
  const lines = diffText.split("\n").map((ln) => {
    const safe = esc(ln);
    if (ln.startsWith("+") && !ln.startsWith("+++")) return `<span class="diff-add">${safe}</span>`;
    if (ln.startsWith("-") && !ln.startsWith("---")) return `<span class="diff-del">${safe}</span>`;
    if (ln.startsWith("@@") || ln.startsWith("diff --git")) return `<span class="diff-hunk">${safe}</span>`;
    return safe;
  });
  return `<pre class="code-box">${lines.join("\n")}</pre>`;
}

function renderQuickSettingsBar(): string {
  const settings = state.board?.settings;
  const adapters = settings?.available_adapters || state.board?.available_adapters || ["codex"];
  const currentAdapter = settings?.default_adapter || "codex";
  const codexDefaultModel = settings?.codex_defaults?.model || "未配置";
  const currentModel = settings?.default_model || "";
  const suggested = settings?.suggested_models || [];
  const effortOptions = ["", "low", "medium", "high", "xhigh"];
  const currentEffort = settings?.default_reasoning_effort || "";

  const adapterOpts = adapters
    .filter((a) => a !== "mock" || currentAdapter === "mock")
    .map((a) => `<option value="${esc(a)}" ${a === currentAdapter ? "selected" : ""}>${esc(a)}</option>`)
    .join("");

  const modelChoices = Array.from(new Set([...suggested, ...(currentModel ? [currentModel] : [])]));
  const modelOpts = [
    `<option value="" ${currentModel === "" && !state.customModelMode ? "selected" : ""}>默认 (${esc(
      codexDefaultModel
    )})</option>`,
    ...modelChoices.map(
      (m) =>
        `<option value="${esc(m)}" ${
          currentModel === m && !state.customModelMode ? "selected" : ""
        }>${esc(m)}</option>`
    ),
    `<option value="__custom__" ${state.customModelMode ? "selected" : ""}>自定义模型…</option>`,
  ].join("");

  const effortBtns = effortOptions
    .map((eff) => {
      const label =
        eff === "" && settings?.codex_defaults?.reasoning_effort
          ? `默认(${EFFORT_LABELS[settings.codex_defaults.reasoning_effort] || settings.codex_defaults.reasoning_effort})`
          : EFFORT_LABELS[eff] || eff;
      return `<button class="seg-btn ${currentEffort === eff ? "active" : ""}" data-set-effort="${esc(
        eff
      )}" ${state.inFlight ? "disabled" : ""}>${esc(label)}</button>`;
    })
    .join("");

  return `
    <div class="quick-settings">
      <div class="field-group">
        <span class="field-label">执行器</span>
        <select id="setting-adapter" ${state.inFlight ? "disabled" : ""}>${adapterOpts}</select>
      </div>
      <div class="field-group">
        <span class="field-label">模型</span>
        <select id="setting-model" ${state.inFlight ? "disabled" : ""}>${modelOpts}</select>
        ${
          state.customModelMode
            ? `<input id="custom-model-input" type="text" style="width:130px;" placeholder="输入模型名" value="${esc(
                state.customModelDraft
              )}" />
               <button id="apply-custom-model" class="primary" ${state.inFlight ? "disabled" : ""}>应用</button>`
            : ""
        }
      </div>
      <div class="field-group">
        <span class="field-label">思考强度</span>
        <div class="seg-group">${effortBtns}</div>
      </div>
    </div>
  `;
}

function renderTaskCard(t: TaskSummary): string {
  const isSel = state.inspectorOpen && state.selectedTaskId === t.id;
  const dur = fmtDuration(t.duration_sec, t.started_at, t.status);
  const modelLabel = t.resolved_model || t.model || `默认 (${t.adapter})`;
  const effortLabel = formatEffort(t.resolved_reasoning_effort || t.reasoning_effort);
  const vioTag =
    t.scope_violations && t.scope_violations.length > 0
      ? `<span class="tag warn">越界 ${t.scope_violations.length} 项</span>`
      : "";
  const errTag = t.last_error ? `<span class="tag warn" title="${esc(t.last_error)}">有异常/反馈</span>` : "";

  let quickBtns = "";
  if (t.status === "READY") {
    quickBtns += `<button class="primary" data-action="dispatch" data-task="${esc(t.id)}">执行</button>`;
  } else if (t.status === "FAILED") {
    quickBtns += `<button class="primary" data-action="retry" data-task="${esc(t.id)}">重试</button>`;
  } else if (t.status === "RUNNING") {
    quickBtns += `<button class="danger" data-action="cancel" data-task="${esc(t.id)}">取消</button>`;
  } else if (t.status === "REVIEW") {
    if (!t.is_reviewing) {
      quickBtns += `<button class="primary" data-action="run_review" data-task="${esc(t.id)}">AI 审查</button>`;
    }
    quickBtns += `<button class="success" data-action="approve" data-task="${esc(t.id)}">通过</button>`;
  }

  return `
    <div class="task-card ${isSel ? "selected" : ""}" data-select-task="${esc(t.id)}">
      <div class="task-head">
        <div class="task-title">${esc(t.title)}</div>
        <div style="display:flex;gap:4px;align-items:center;">
          ${t.is_reviewing ? `<span class="badge status-RUNNING">AI 审查中</span>` : ""}
          <span class="badge status-${esc(t.status)}">${esc(statusLabel(t.status))}</span>
        </div>
      </div>
      <div class="tag-row">
        <span class="tag">${esc(t.adapter)}</span>
        <span class="tag">${esc(modelLabel)}</span>
        <span class="tag">思考: ${esc(effortLabel)}</span>
        <span class="tag">耗时 ${esc(dur)}</span>
        ${vioTag}
        ${errTag}
      </div>
      <div class="card-footer">
        <div class="card-actions">${quickBtns}</div>
        <button class="ghost" data-open-detail="${esc(t.id)}">${isSel ? "已展开" : "详情"}</button>
      </div>
    </div>
  `;
}

function renderInspector(): string {
  if (!state.inspectorOpen) return "";
  const dbg = state.debug;
  if (!dbg) {
    return `<div class="panel inspector"><div class="empty-state">正在加载任务详情…</div></div>`;
  }
  const t = dbg.task;
  const att = dbg.selected_attempt;
  const attemptsOpts = dbg.attempts
    .map(
      (a) =>
        `<option value="${a.attempt_no}" ${
          att && att.attempt_no === a.attempt_no ? "selected" : ""
        }>第 ${a.attempt_no} 次 · ${esc(a.adapter_name)} · ${esc(
          a.contract_status ? CONTRACT_LABEL[a.contract_status] || a.contract_status : "运行中"
        )}</option>`
    )
    .join("");

  let tabBody = "";
  if (state.activeTab === "overview") {
    const canDispatch = t.status === "READY" || t.status === "FAILED";
    const canCancel = t.status === "RUNNING";
    const canReview = t.status === "REVIEW";
    const canCleanup = Boolean(t.worktree_path) && t.status !== "RUNNING";

    const reviewsHtml =
      dbg.reviews.length > 0
        ? dbg.reviews
            .map((rv) => {
              const who = rv.reviewer_adapter
                ? `${rv.reviewer_adapter}${rv.reviewer_model ? ` · ${rv.reviewer_model}` : ""}`
                : "人工审查";
              const issuesHtml =
                rv.issues && rv.issues.length > 0
                  ? rv.issues
                      .map(
                        (iss) =>
                          `<div class="issue-row"><span class="tag ${
                            iss.severity === "blocker" ? "warn" : ""
                          }">${esc(SEVERITY_LABEL[iss.severity] || iss.severity)} · ${esc(
                            iss.file
                          )}</span><span>${esc(iss.message)}</span></div>`
                      )
                      .join("")
                  : "";
              return `<div class="issue-row">
                <div><span class="timeline-type">第 ${rv.attempt_no} 次 · ${esc(
                REVIEW_DECISION_LABEL[rv.decision] || rv.decision
              )}</span> <span class="muted">(${esc(who)})</span></div>
                <div>${esc(rv.feedback || rv.summary || "")}</div>
                ${issuesHtml}
              </div>`;
            })
            .join("")
        : `<div class="muted">暂无审查记录。</div>`;

    tabBody = `
      <div class="kv-grid">
        <div class="kv-k">执行器/模型</div><div class="mono">${esc(t.adapter)} · ${esc(
      att?.resolved_model || t.resolved_model || "-"
    )}</div>
        <div class="kv-k">思考强度</div><div class="mono">${esc(
      formatEffort(att?.reasoning_effort || t.reasoning_effort || "默认")
    )}</div>
        <div class="kv-k">允许范围</div><div class="mono">${t.scope.map(esc).join("，")}</div>
        <div class="kv-k">任务分支</div><div class="mono">${esc(t.branch_name || "-")}</div>
      </div>
      <div>
        <div class="muted" style="margin-bottom:4px;">任务说明</div>
        <pre class="code-box">${esc(t.description || "-")}</pre>
      </div>
      <div class="action-box">
        <div class="kv-grid">
          <div class="kv-k">单任务模型</div>
          <input id="model-override" type="text" placeholder="留空则跟随顶部全局模型" value="${esc(
            state.taskModelDraft
          )}" />
          <div class="kv-k">单任务思考</div>
          <select id="effort-override">
            <option value="" ${state.taskEffortDraft === "" ? "selected" : ""}>跟随全局设置</option>
            <option value="low" ${state.taskEffortDraft === "low" ? "selected" : ""}>低 (low)</option>
            <option value="medium" ${state.taskEffortDraft === "medium" ? "selected" : ""}>中 (medium)</option>
            <option value="high" ${state.taskEffortDraft === "high" ? "selected" : ""}>高 (high)</option>
            <option value="xhigh" ${state.taskEffortDraft === "xhigh" ? "selected" : ""}>超高 (xhigh)</option>
          </select>
        </div>
        <textarea id="review-feedback" placeholder="填写审查意见或返工修改建议…">${esc(
          state.feedbackDraft
        )}</textarea>
        <label class="toggle-label">
          <input id="delete-branch-chk" type="checkbox" ${state.deleteBranchDraft ? "checked" : ""} />
          清理工作区时一并删除本地任务分支
        </label>
        <div class="card-actions">
          <button class="primary" data-action="${t.status === "FAILED" ? "retry" : "dispatch"}" data-task="${esc(
      t.id
    )}" ${canDispatch && !state.inFlight ? "" : "disabled"}>${
      t.status === "FAILED" ? "重新执行" : "派发执行"
    }</button>
          <button class="danger" data-action="cancel" data-task="${esc(t.id)}" ${
      canCancel && !state.inFlight ? "" : "disabled"
    }>终止任务</button>
          <button class="primary" data-action="run_review" data-task="${esc(t.id)}" ${
      canReview && !state.inFlight ? "" : "disabled"
    }>AI 审查</button>
          <button class="success" data-action="approve" data-task="${esc(t.id)}" ${
      canReview && !state.inFlight ? "" : "disabled"
    }>审批通过</button>
          <button class="warn" data-action="request_changes" data-task="${esc(t.id)}" ${
      canReview && !state.inFlight ? "" : "disabled"
    }>退回修改 (${t.retry_count}/${t.max_retries})</button>
          <button data-action="cleanup" data-task="${esc(t.id)}" ${
      canCleanup && !state.inFlight ? "" : "disabled"
    }>清理工作区</button>
        </div>
      </div>
      <div>
        <div class="muted" style="margin-bottom:4px;">审查历史</div>
        <div class="timeline">${reviewsHtml}</div>
      </div>
    `;
  } else if (state.activeTab === "logs") {
    const usage = att?.token_usage
      ? `输入 ${att.token_usage.input_tokens ?? 0}（缓存 ${att.token_usage.cached_input_tokens ?? 0}）/ 输出 ${
          att.token_usage.output_tokens ?? 0
        }`
      : "-";
    const timelineHtml =
      att?.events_summary && att.events_summary.length > 0
        ? `<div class="timeline">${att.events_summary
            .map(
              (ev) =>
                `<div class="timeline-item"><span class="timeline-type">${esc(ev.type)}</span><span>${esc(
                  ev.summary
                )}</span></div>`
            )
            .join("")}</div>`
        : `<div class="muted">暂无结构化执行事件。</div>`;

    tabBody = `
      <div class="kv-grid">
        <div class="kv-k">状态 / 退出码</div><div class="mono">${esc(statusLabel(t.status))} (exit=${esc(
      att?.exit_code ?? "-"
    )}, 原因=${esc(att?.termination_reason || (t.status === "RUNNING" ? "运行中" : "-"))})</div>
        <div class="kv-k">耗时</div><div class="mono">${esc(
      fmtDuration(att?.duration_sec, t.started_at, t.status)
    )}</div>
        <div class="kv-k">Token 用量</div><div class="mono">${esc(usage)}</div>
      </div>
      <div>
        <div class="muted" style="margin-bottom:4px;">执行步骤时间线</div>
        ${timelineHtml}
      </div>
      <div>
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:4px;">
          <span class="muted">日志尾部（最近 120 行）</span>
          <div style="display:flex;gap:6px;">
            <button data-refresh-debug="${esc(t.id)}">刷新日志</button>
            ${att?.log_path ? `<button data-open-file="${esc(att.log_path)}">打开日志文件</button>` : ""}
          </div>
        </div>
        <pre class="code-box">${esc(att?.log_tail || "(暂无日志输出)")}</pre>
      </div>
    `;
  } else {
    const cmdText = att?.command_argv?.length ? att.command_argv.join(" ") : "(尚未启动)";
    const wr = dbg.worker_result;
    tabBody = `
      <div class="kv-grid">
        <div class="kv-k">契约状态</div><div class="mono">${esc(
      dbg.contract_status ? CONTRACT_LABEL[dbg.contract_status] || dbg.contract_status : "-"
    )}</div>
        <div class="kv-k">提交数 / 脏区</div><div class="mono">${esc(
      dbg.git_facts?.commit_count ?? 0
    )} 次提交 · 未提交修改=${dbg.git_facts?.is_dirty ? "是" : "否"}</div>
        <div class="kv-k">改动文件</div><div class="mono">${
      dbg.git_facts?.changed_files?.length ? dbg.git_facts.changed_files.map(esc).join("，") : "-"
    }</div>
        <div class="kv-k">范围检查</div><div class="mono">${
      dbg.scope_violations.length
        ? `<span style="color:#f87171;">越界文件：${dbg.scope_violations.map(esc).join("，")}</span>`
        : "正常（均在声明范围内）"
    }</div>
      </div>
      ${
        wr?.summary
          ? `<div><div class="muted" style="margin-bottom:4px;">Worker 完成摘要</div><pre class="code-box">${esc(
              wr.summary
            )}</pre></div>`
          : ""
      }
      <div>
        <div class="muted" style="margin-bottom:4px;">代码 Diff</div>
        ${renderDiffHtml(dbg.diff)}
      </div>
      <details class="fold">
        <summary>展开完整提示词（Prompt）与执行命令</summary>
        <div style="display:flex;flex-direction:column;gap:8px;margin-top:8px;">
          <div class="muted">执行命令</div>
          <pre class="code-box">${esc(cmdText)}</pre>
          <div style="display:flex;justify-content:space-between;align-items:center;">
            <span class="muted">分发提示词</span>
            ${att?.prompt_path ? `<button data-open-file="${esc(att.prompt_path)}">打开 prompt.md</button>` : ""}
          </div>
          <pre class="code-box">${esc(att?.prompt_text || "(暂无提示词记录)")}</pre>
        </div>
      </details>
    `;
  }

  return `
    <div class="panel inspector">
      <div class="inspector-head">
        <div>
          <div class="task-title">${esc(t.title)}</div>
          <div class="muted">${esc(statusLabel(t.status))} · 重试 ${t.retry_count}/${t.max_retries} · <span class="mono">${esc(
    t.id
  )}</span></div>
        </div>
        <div style="display:flex;gap:6px;align-items:center;">
          ${dbg.attempts.length > 0 ? `<select id="attempt-select">${attemptsOpts}</select>` : ""}
          <button id="close-inspector-btn" class="ghost">✕ 收起</button>
        </div>
      </div>
      <div class="tabs">
        <button class="tab-btn ${state.activeTab === "overview" ? "active" : ""}" data-tab="overview">概览与操作</button>
        <button class="tab-btn ${state.activeTab === "logs" ? "active" : ""}" data-tab="logs">运行日志</button>
        <button class="tab-btn ${state.activeTab === "changes" ? "active" : ""}" data-tab="changes">变更与提示词</button>
      </div>
      ${tabBody}
    </div>
  `;
}

function render(): void {
  const root = document.getElementById("app");
  if (!root) return;

  const board = state.board;
  const runs = board?.runs || [];
  const snap = board?.snapshot;
  const tasks = snap?.tasks || [];

  const runOptions = runs
    .map(
      (r) =>
        `<option value="${esc(r.repo_path)}|||${esc(r.run_id)}" title="${esc(
          `${r.repo_path} (${r.run_id})`
        )}" ${r.run_id === board?.selected_run_id ? "selected" : ""}>${esc(
          formatSessionOption(r)
        )}</option>`
    )
    .join("");

  const counts: Record<string, number> = {};
  for (const t of tasks) counts[t.status] = (counts[t.status] || 0) + 1;
  const doneCount = (counts["APPROVED"] || 0) + (counts["MERGED"] || 0);
  const pct = tasks.length > 0 ? Math.round((doneCount / tasks.length) * 100) : 0;

  const maxConc = snap?.max_concurrency ?? board?.settings?.max_concurrency ?? 2;
  const runningCnt = counts["RUNNING"] || 0;
  const readyCnt = counts["READY"] || 0;
  const notifs = snap?.notifications || board?.notifications || [];
  const notifBanner =
    notifs.length > 0
      ? `<div class="alert-banner">${notifs
          .map(
            (n) => `<div class="alert-item">
              <div><strong>⚠ 需人工介入</strong> · ${esc(n.message)}</div>
              <div style="display:flex;gap:6px;">
                ${n.task_id ? `<button data-jump-task="${esc(n.task_id)}">查看任务</button>` : ""}
                <button data-ack-notif="${n.notification_id}">已知晓</button>
              </div>
            </div>`
          )
          .join("")}</div>`
      : "";

  const activeRunEntry = runs.find((r) => r.run_id === snap?.run?.run_id);
  const activeProjName = activeRunEntry?.repo_name || (snap?.repo_path ? snap.repo_path.split(/[\\/]/).pop() : "");

  root.innerHTML = `
    <div class="shell">
      <div class="panel topbar">
        <div class="topbar-row">
          <div class="brand">
            <span>⚙ 智能体编排看板</span>
            ${state.inFlight ? `<span class="muted">(同步中…)</span>` : ""}
          </div>
          <div class="controls">
            ${
              runs.length > 0
                ? `<select id="run-select" class="session-select">${runOptions}</select>`
                : `<span class="muted">暂无会话任务</span>`
            }
            <label class="toggle-label">
              <input id="auto-refresh-chk" type="checkbox" ${state.autoRefresh ? "checked" : ""} />
              自动刷新
            </label>
            <button id="refresh-btn" ${state.inFlight ? "disabled" : ""}>刷新</button>
          </div>
        </div>
        ${renderQuickSettingsBar()}
      </div>

      ${
        state.toast
          ? `<div class="toast ${state.toast.isError ? "error" : ""}">${esc(state.toast.text)}</div>`
          : ""
      }
      ${notifBanner}

      ${
        snap?.run
          ? `
            <div class="panel run-banner">
              <div class="run-meta">
                <div>
                  <div class="run-goal">${activeProjName ? `【${esc(activeProjName)}】` : ""}${esc(
              snap.run.goal
            )}</div>
                  <div class="muted">分支 ${esc(snap.run.base_branch)} · 已完成 ${doneCount}/${
              tasks.length
            } (${pct}%) · 并发 ${runningCnt}/${maxConc}</div>
                </div>
                <div style="display:flex;gap:6px;align-items:center;">
                  <button id="dispatch-ready-btn" class="primary" ${
                    readyCnt > 0 && !state.inFlight ? "" : "disabled"
                  }>并行执行 (${readyCnt})</button>
                  <span class="badge status-${esc(snap.run.status)}">${esc(
              runStatusLabel(snap.run.status)
            )}</span>
                </div>
              </div>
              <div class="progress-track"><div class="progress-fill" style="width:${pct}%"></div></div>
            </div>
            <div class="workspace ${state.inspectorOpen ? "has-inspector" : ""}">
              <div class="queue-col">
                ${tasks.map(renderTaskCard).join("")}
              </div>
              ${renderInspector()}
            </div>
          `
          : `<div class="empty-state">暂无运行中的任务队列。在对话中提出开发需求后，可在此实时查看队列状态与切换模型/思考强度。</div>`
      }
    </div>
  `;

  bindEvents(root);
}

function bindEvents(root: HTMLElement): void {
  root.querySelector("#refresh-btn")?.addEventListener("click", () => {
    void refreshBoard();
  });

  root.querySelector("#auto-refresh-chk")?.addEventListener("change", (e) => {
    state.autoRefresh = (e.target as HTMLInputElement).checked;
  });

  root.querySelector("#run-select")?.addEventListener("change", (e) => {
    const val = (e.target as HTMLSelectElement).value;
    const [repo, runId] = val.split("|||");
    state.selectedTaskId = null;
    state.inspectorOpen = false;
    state.selectedAttemptNo = null;
    state.debug = null;
    void refreshBoard(repo, runId);
  });

  root.querySelector("#setting-adapter")?.addEventListener("change", (e) => {
    const val = (e.target as HTMLSelectElement).value;
    void updateGlobalSettings({ default_adapter: val });
  });

  root.querySelector("#setting-model")?.addEventListener("change", (e) => {
    const val = (e.target as HTMLSelectElement).value;
    if (val === "__custom__") {
      state.customModelMode = true;
      state.customModelDraft = state.board?.settings?.default_model || "";
      render();
      return;
    }
    state.customModelMode = false;
    void updateGlobalSettings({ default_model: val });
  });

  root.querySelector("#custom-model-input")?.addEventListener("input", (e) => {
    state.customModelDraft = (e.target as HTMLInputElement).value;
  });

  root.querySelector("#apply-custom-model")?.addEventListener("click", () => {
    void updateGlobalSettings({ default_model: state.customModelDraft.trim() });
  });

  root.querySelectorAll<HTMLElement>("[data-set-effort]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const eff = btn.dataset.setEffort ?? "";
      void updateGlobalSettings({ default_reasoning_effort: eff });
    });
  });

  root.querySelector("#dispatch-ready-btn")?.addEventListener("click", () => {
    void dispatchReadyParallel();
  });

  root.querySelectorAll<HTMLElement>("[data-ack-notif]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const nid = Number(btn.dataset.ackNotif);
      if (Number.isFinite(nid)) void ackNotification(nid);
    });
  });

  root.querySelectorAll<HTMLElement>("[data-jump-task]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const tid = btn.dataset.jumpTask;
      if (!tid) return;
      state.selectedTaskId = tid;
      state.inspectorOpen = true;
      state.selectedAttemptNo = null;
      state.activeTab = "overview";
      render();
      void loadTaskDebug(tid, null);
    });
  });

  root.querySelector("#close-inspector-btn")?.addEventListener("click", () => {
    state.inspectorOpen = false;
    render();
  });

  root.querySelector("#attempt-select")?.addEventListener("change", (e) => {
    const val = Number((e.target as HTMLSelectElement).value);
    state.selectedAttemptNo = Number.isFinite(val) ? val : null;
    if (state.selectedTaskId) {
      void loadTaskDebug(state.selectedTaskId, state.selectedAttemptNo);
    }
  });

  root.querySelector("#model-override")?.addEventListener("input", (e) => {
    state.taskModelDraft = (e.target as HTMLInputElement).value;
  });

  root.querySelector("#effort-override")?.addEventListener("change", (e) => {
    state.taskEffortDraft = (e.target as HTMLSelectElement).value;
  });

  root.querySelector("#review-feedback")?.addEventListener("input", (e) => {
    state.feedbackDraft = (e.target as HTMLTextAreaElement).value;
  });

  root.querySelector("#delete-branch-chk")?.addEventListener("change", (e) => {
    state.deleteBranchDraft = (e.target as HTMLInputElement).checked;
  });

  root.querySelectorAll<HTMLElement>("[data-tab]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.activeTab = (btn.dataset.tab as any) || "overview";
      render();
    });
  });

  root.querySelectorAll<HTMLElement>("[data-refresh-debug]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const tid = btn.dataset.refreshDebug;
      if (tid) void loadTaskDebug(tid, state.selectedAttemptNo);
    });
  });

  root.querySelectorAll<HTMLElement>("[data-open-file]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const fp = btn.dataset.openFile;
      if (fp) void openFileInPane(fp);
    });
  });

  root.querySelectorAll<HTMLElement>("[data-action]").forEach((btn) => {
    btn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      const action = btn.dataset.action as any;
      const tid = btn.dataset.task;
      if (!action || !tid) return;
      state.selectedTaskId = tid;
      const fromInspector = state.inspectorOpen && state.activeTab === "overview";
      void runAction(tid, action, {
        feedback: state.feedbackDraft,
        model: fromInspector ? state.taskModelDraft : undefined,
        reasoningEffort: fromInspector ? state.taskEffortDraft : undefined,
        deleteBranch: state.deleteBranchDraft,
      });
    });
  });

  root.querySelectorAll<HTMLElement>("[data-open-detail]").forEach((btn) => {
    btn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      const tid = btn.dataset.openDetail;
      if (!tid) return;
      if (state.inspectorOpen && state.selectedTaskId === tid) {
        state.inspectorOpen = false;
        render();
        return;
      }
      state.selectedTaskId = tid;
      state.inspectorOpen = true;
      state.selectedAttemptNo = null;
      render();
      void loadTaskDebug(tid, null);
    });
  });

  root.querySelectorAll<HTMLElement>("[data-select-task]").forEach((card) => {
    card.addEventListener("click", () => {
      const tid = card.dataset.selectTask;
      if (!tid) return;
      state.selectedTaskId = tid;
      state.inspectorOpen = true;
      state.selectedAttemptNo = null;
      render();
      void loadTaskDebug(tid, null);
    });
  });
}

// Register handlers BEFORE connect() so no initial notification is missed.
app.ontoolinput = () => {
  if (!state.board) render();
};

app.ontoolresult = (result) => {
  const payload = parseToolPayload(result);
  if (payload) {
    applyIncomingBoardPayload(payload);
    render();
    if (state.inspectorOpen && state.selectedTaskId && state.board?.selected_repo && state.board?.selected_run_id) {
      void loadTaskDebug(state.selectedTaskId, state.selectedAttemptNo, false);
    }
  }
};

app.onhostcontextchanged = (ctx) => {
  if (ctx.theme) applyDocumentTheme(ctx.theme);
  if (ctx.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
};

async function init(): Promise<void> {
  render();
  await app.connect();
  const ctx = app.getHostContext();
  if (ctx?.theme) applyDocumentTheme(ctx.theme);
  if (ctx?.styles?.variables) applyHostStyleVariables(ctx.styles.variables);

  if (!state.board) {
    await refreshBoard();
  }

  // Live 1s timer for RUNNING duration readout + 3s poll while tasks are RUNNING or REVIEWING.
  let tick = 0;
  setInterval(() => {
    const hasRunning = (state.board?.snapshot?.tasks || []).some(
      (t) => t.status === "RUNNING" || t.is_reviewing
    );
    if (!hasRunning) return;
    tick += 1;
    if (tick % 3 === 0 && state.autoRefresh && !state.inFlight) {
      void refreshBoard();
    } else {
      render();
    }
  }, 1000);
}

void init();
