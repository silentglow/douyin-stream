import type { StateCreator } from 'zustand';
import type { Task } from '@/lib/api';
import { API_WS_URL } from '@/lib/api';
import type { StoreState } from '../useStore';

const WS_BASE_DELAY = 1000;
const WS_MAX_DELAY = 30_000;
const WS_POLL_INTERVAL = 15_000;

export type ParsedTaskWsMessage =
  | { kind: 'ignore' }
  | { kind: 'ping' }
  | { kind: 'priority'; taskId: string; priority: number }
  | { kind: 'task_update'; update: Partial<Task> & { task_id: string } };

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function peekTaskId(data: Record<string, unknown>): string {
  const body = data.type === 'task_update' && isPlainObject(data.payload) ? data.payload : data;
  return typeof body.task_id === 'string' ? body.task_id : '';
}

/**
 * 解析后端 WebSocket 消息为 store 可消费的指令。
 * 兼容 `{type:"task_update", payload:{...}}` 信封与旧扁平结构，忽略 ping 外的脏数据。
 */
export function parseTaskWsMessage(raw: string, existingTask?: Task): ParsedTaskWsMessage {
  if (!raw) return { kind: 'ignore' };
  let data: unknown;
  try {
    data = JSON.parse(raw);
  } catch {
    return { kind: 'ignore' };
  }
  if (!isPlainObject(data)) return { kind: 'ignore' };

  if (data.type === 'ping') {
    return { kind: 'ping' };
  }

  if (data.type === 'task_priority_change') {
    const body = isPlainObject(data.payload) ? data.payload : data;
    const taskId = typeof body.task_id === 'string' ? body.task_id : '';
    const priority = typeof body.priority === 'number' && Number.isFinite(body.priority) ? body.priority : null;
    if (!taskId || priority === null) return { kind: 'ignore' };
    return { kind: 'priority', taskId, priority };
  }

  const body = data.type === 'task_update' && isPlainObject(data.payload) ? data.payload : data;
  const taskId = typeof body.task_id === 'string' ? body.task_id : '';
  if (!taskId) return { kind: 'ignore' };

  const hasRevision = typeof body.revision === 'number' && Number.isFinite(body.revision);
  const revision = hasRevision ? (body.revision as number) : undefined;

  // 阶段 1 账本模式（带 revision）：直接采用帧内 task 快照，与 REST 序列化完全一致，不合并旧 payload
  if (hasRevision && isPlainObject(body.task)) {
    const t = body.task;
    let payloadStr: string | undefined;
    if (typeof t.payload === 'string') {
      payloadStr = t.payload;
    } else if (isPlainObject(t.payload)) {
      payloadStr = JSON.stringify(t.payload);
    }
    const update: Partial<Task> & { task_id: string } = {
      task_id: taskId,
      revision,
      update_time:
        typeof t.update_time === 'string' && t.update_time
          ? t.update_time
          : typeof body.update_time === 'string' && body.update_time
            ? body.update_time
            : new Date().toISOString(),
    };
    if (typeof t.progress === 'number' && Number.isFinite(t.progress)) update.progress = t.progress;
    if (typeof t.status === 'string' && t.status) update.status = t.status;
    if (typeof t.task_type === 'string' && t.task_type && t.task_type !== 'unknown') update.task_type = t.task_type;
    if (payloadStr !== undefined) update.payload = payloadStr;
    if (typeof t.error_msg === 'string' && t.error_msg) update.error_msg = t.error_msg;
    return { kind: 'task_update', update };
  }

  const update: Partial<Task> & { task_id: string } = {
    ...(hasRevision ? { revision } : {}),
    task_id: taskId,
    update_time: typeof body.update_time === 'string' && body.update_time ? body.update_time : new Date().toISOString(),
  };
  if (typeof body.progress === 'number' && Number.isFinite(body.progress)) {
    update.progress = body.progress;
  }
  if (typeof body.status === 'string' && body.status) {
    update.status = body.status;
  }
  if (typeof body.task_type === 'string' && body.task_type && body.task_type !== 'unknown') {
    update.task_type = body.task_type;
  }
  if (typeof body.priority === 'number' && Number.isFinite(body.priority)) {
    update.priority = body.priority;
  }

  const msg = typeof body.msg === 'string' ? body.msg : '';
  const hasPipelineProgress = isPlainObject(body.pipeline_progress);
  const hasStage = typeof body.stage === 'string' && body.stage.length > 0;
  const hasResultSummary = isPlainObject(body.result_summary) && Object.keys(body.result_summary).length > 0;

  if (hasRevision || 'msg' in body || hasPipelineProgress || hasStage || hasResultSummary || Array.isArray(body.subtasks)) {
    let payload: Record<string, unknown> = {};
    // 带 revision 的帧不信任本地旧 payload（可能带估算覆盖），只使用帧内字段
    if (!hasRevision && existingTask?.payload) {
      try {
        const parsed: unknown = JSON.parse(existingTask.payload);
        if (isPlainObject(parsed)) {
          payload = parsed;
        }
      } catch {
        payload = {};
      }
    }
    if ('msg' in body) payload.msg = msg;
    // 带 revision 时允许空数组清空；旧帧仅非空 subtasks 覆盖
    if (Array.isArray(body.subtasks) && (hasRevision || body.subtasks.length > 0)) {
      payload.subtasks = body.subtasks;
    }
    if (hasResultSummary) {
      payload.result_summary = body.result_summary;
    }
    // pipeline_progress 以后端广播的合并完整对象为准（stage 放在 pipeline_progress.stage）
    if (hasPipelineProgress) {
      payload.pipeline_progress = { ...(body.pipeline_progress as Record<string, unknown>) };
    } else if (hasStage) {
      const base = isPlainObject(payload.pipeline_progress) ? payload.pipeline_progress : {};
      payload.pipeline_progress = { ...base, stage: body.stage };
    }
    delete payload.stage;
    update.payload = JSON.stringify(payload);
  }

  if (update.status === 'FAILED' || update.status === 'PARTIAL_FAILED') {
    const errMsg = (typeof body.error_msg === 'string' && body.error_msg) || msg;
    if (errMsg) {
      update.error_msg = errMsg;
    }
  }

  return { kind: 'task_update', update };
}

// 模块级兜底轮询 timer：不污染 store 类型，多个 connectWebSocket 调用共享同一个 timer。
let wsFallbackPollTimer: ReturnType<typeof setInterval> | null = null;

function startFallbackPolling(get: () => StoreState) {
  if (wsFallbackPollTimer) return;
  wsFallbackPollTimer = setInterval(() => {
    const state = get();
    const hasActiveTasks = state.tasks.some((t) => t.status === 'RUNNING' || t.status === 'PENDING');
    if (!state.wsConnected || hasActiveTasks) {
      void state.fetchInitialTasks();
    }
  }, WS_POLL_INTERVAL);
}

function stopFallbackPolling() {
  if (wsFallbackPollTimer) {
    clearInterval(wsFallbackPollTimer);
    wsFallbackPollTimer = null;
  }
}

export interface WsSlice {
  wsConnected: boolean;
  _wsRetryCount: number;
  _wsInstance: WebSocket | null;
  _wsRetryTimer: ReturnType<typeof setTimeout> | null;
  _wsClosing: boolean;
  _lastWsErrorLog: number;
  connectWebSocket: () => void;
  disconnectWebSocket: () => void;
}

export const createWsSlice: StateCreator<StoreState, [], [], WsSlice> = (set, get) => ({
  wsConnected: false,
  _wsRetryCount: 0,
  _wsInstance: null,
  _wsRetryTimer: null,
  _wsClosing: false,
  _lastWsErrorLog: 0,

  connectWebSocket: () => {
    startFallbackPolling(get);

    // 已有有效连接或正在连接：直接返回
    const { _wsInstance, wsConnected } = get();
    if (wsConnected || (_wsInstance && (_wsInstance.readyState === WebSocket.OPEN || _wsInstance.readyState === WebSocket.CONNECTING))) {
      return;
    }

    // 重置 StrictMode 残留的 _wsClosing 状态，确保新连接不会被误判为主动断开
    if (get()._wsClosing) {
      set({ _wsClosing: false });
    }

    const ws = new WebSocket(API_WS_URL);
    set({ _wsInstance: ws });

    ws.onopen = () => {
      console.warn('Task WebSocket connected');
      set({ wsConnected: true, _wsRetryCount: 0 });
      get().fetchInitialTasks();
      get().fetchSettings();
    };

    ws.onmessage = (event) => {
      const raw = typeof event.data === 'string' ? event.data : '';
      let existingTask: Task | undefined;
      try {
        const peek: unknown = JSON.parse(raw);
        if (isPlainObject(peek)) {
          const tid = peekTaskId(peek);
          if (tid) existingTask = get().tasks.find((t) => t.task_id === tid);
        }
      } catch {
        // parseTaskWsMessage 会统一忽略脏数据
      }

      const parsed = parseTaskWsMessage(raw, existingTask);
      if (parsed.kind === 'ignore') return;
      if (parsed.kind === 'ping') {
        // 收到 ping 立即回 pong，让服务端能基于 _last_activity 判定连接存活
        if (ws.readyState === WebSocket.OPEN) {
          try {
            ws.send(JSON.stringify({ type: 'pong' }));
          } catch {
            // ignore: client send errors will surface via onclose
          }
        }
        return;
      }
      if (parsed.kind === 'priority') {
        get().updateTaskPriority(parsed.taskId, parsed.priority);
        return;
      }
      get().updateTask(parsed.update);
    };

    ws.onclose = () => {
      // 如果已有新连接，忽略旧连接的 onclose（React StrictMode 会 mount→unmount→mount）
      if (get()._wsInstance !== ws) return;
      set({ wsConnected: false, _wsInstance: null });
      // 主动断开则不重连
      if (get()._wsClosing) {
        set({ _wsClosing: false });
        return;
      }
      // 清理已有的重连 timer，避免多个 timer 累积
      const existingTimer = get()._wsRetryTimer;
      if (existingTimer) {
        clearTimeout(existingTimer);
      }
      const retryCount = get()._wsRetryCount;
      // 无限重连，指数退避封顶 30s，避免长时间断网后永久失联
      const delay = Math.min(WS_BASE_DELAY * Math.pow(2, Math.min(retryCount, 10)), WS_MAX_DELAY);
      console.warn(`Task WebSocket disconnected, reconnecting in ${delay}ms (attempt ${retryCount + 1})`);
      set({ _wsRetryCount: retryCount + 1 });
      const timer = setTimeout(() => {
        get().connectWebSocket();
      }, delay);
      set({ _wsRetryTimer: timer });
    };

    ws.onerror = () => {
      const now = Date.now();
      if (now - get()._lastWsErrorLog < 1000) return;
      set({ _lastWsErrorLog: now });
      console.error('Task WebSocket error');
      ws.close();
    };
  },

  disconnectWebSocket: () => {
    stopFallbackPolling();
    const { _wsInstance, _wsRetryTimer } = get();
    if (_wsRetryTimer) {
      clearTimeout(_wsRetryTimer);
    }
    if (_wsInstance) {
      set({ _wsClosing: true });
      _wsInstance.close();
    }
    set({ _wsInstance: null, wsConnected: false, _wsRetryTimer: null, _wsRetryCount: 0, _wsClosing: false, _lastWsErrorLog: 0 });
  },
});
