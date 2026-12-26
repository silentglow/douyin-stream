import { describe, it, expect, vi, beforeEach } from 'vitest';
import type { StateCreator } from 'zustand';
import { createStore } from 'zustand/vanilla';
import { createTaskSlice, type TaskSlice } from './taskSlice';
import { parseTaskWsMessage } from './wsSlice';
import { getTaskHistory } from '@/lib/api';
import type { Task } from '@/lib/api';

vi.mock('@/lib/api', () => ({
  getTaskHistory: vi.fn(),
}));

function makeTask(partial: Partial<Task> & { task_id: string }): Task {
  return {
    task_id: partial.task_id,
    task_type: partial.task_type || 'download',
    status: partial.status || 'RUNNING',
    progress: partial.progress ?? 0,
    payload: partial.payload ?? '{}',
    error_msg: partial.error_msg,
    update_time: partial.update_time,
    revision: partial.revision,
  };
}

function createTaskStore(initial: Task[] = []) {
  const store = createStore<TaskSlice>(
    createTaskSlice as unknown as StateCreator<TaskSlice, [], [], TaskSlice>,
  );
  store.getState().setTasks(initial);
  return store;
}

describe('阶段 1 任务账本 revision 前端同步', () => {
  beforeEach(() => {
    vi.mocked(getTaskHistory).mockReset();
  });

  it('parseTaskWsMessage 带 revision + task：完全采用 task 快照，不合并旧 payload', () => {
    const existing = makeTask({
      task_id: 't1',
      progress: 0.88,
      payload: JSON.stringify({
        msg: '旧的估算进度',
        subtasks: [{ title: '旧子任务', status: 'completed' }],
        pipeline_progress: { download: { done: 9, total: 9 }, stage: 'transcribe' },
        params: { url: 'https://example.com/a' },
      }),
    });
    const ledgerPayload = {
      msg: '正在下载第 2 个：标题B',
      params: { url: 'https://example.com/a' },
      pipeline_progress: {
        stage: 'downloading',
        download: { done: 1, total: 4, skipped: 0 },
        ledger: { success: 1, skipped: 0, failed: 0, running: 1, pending: 2, discovered: 4, list_growing: false },
      },
    };
    const res = parseTaskWsMessage(
      JSON.stringify({
        type: 'task_update',
        payload: {
          task_id: 't1',
          revision: 7,
          progress: 0.33,
          status: 'RUNNING',
          task_type: 'download',
          // 故意在扁平层放旧值/假估算，验证不会被采用
          msg: '旧扁平进度 99%',
          pipeline_progress: { download: { done: 9, total: 9 } },
          task: {
            task_id: 't1',
            status: 'RUNNING',
            progress: 0.33,
            task_type: 'download',
            update_time: '2026-12-26T11:00:00',
            payload: ledgerPayload,
          },
        },
      }),
      existing,
    );

    expect(res.kind).toBe('task_update');
    if (res.kind !== 'task_update') return;
    expect(res.update.revision).toBe(7);
    expect(res.update.progress).toBe(0.33);
    expect(res.update.status).toBe('RUNNING');
    expect(res.update.task_type).toBe('download');
    expect(res.update.update_time).toBe('2026-12-26T11:00:00');
    expect(typeof res.update.payload).toBe('string');
    expect(JSON.parse(res.update.payload!)).toEqual(ledgerPayload);
    expect('subtasks' in JSON.parse(res.update.payload!)).toBe(false);
  });

  it('parseTaskWsMessage 带 revision 无 task：不读旧 payload，空 subtasks 可清空', () => {
    const existing = makeTask({
      task_id: 't1',
      payload: JSON.stringify({
        msg: '旧消息',
        subtasks: [{ title: 'v1', status: 'completed' }],
        legacy_only: true,
      }),
    });
    const res = parseTaskWsMessage(
      JSON.stringify({
        type: 'task_update',
        payload: {
          task_id: 't1',
          revision: 3,
          status: 'RUNNING',
          progress: 0.5,
          msg: '新消息',
          subtasks: [],
          pipeline_progress: { stage: 'downloading', ledger: { discovered: 0, success: 0, skipped: 0, failed: 0, running: 0, pending: 0 } },
        },
      }),
      existing,
    );

    expect(res.kind).toBe('task_update');
    if (res.kind !== 'task_update') return;
    expect(res.update.revision).toBe(3);
    const p = JSON.parse(res.update.payload || '{}');
    expect(p.msg).toBe('新消息');
    expect(p.subtasks).toEqual([]);
    expect(p.pipeline_progress.stage).toBe('downloading');
    expect('legacy_only' in p).toBe(false);
    expect('params' in p).toBe(false);
  });

  it('parseTaskWsMessage 无 revision：保持阶段 0 旧逻辑（合并旧 payload、空 subtasks 不覆盖）', () => {
    const existing = makeTask({
      task_id: 't1',
      payload: JSON.stringify({
        msg: '旧消息',
        subtasks: [{ title: 'v1', status: 'completed' }],
        params: { url: 'https://example.com/keep' },
      }),
    });
    const res = parseTaskWsMessage(
      JSON.stringify({
        task_id: 't1',
        status: 'RUNNING',
        progress: 0.4,
        msg: '新消息',
        subtasks: [],
      }),
      existing,
    );
    expect(res.kind).toBe('task_update');
    if (res.kind !== 'task_update') return;
    expect(res.update.revision).toBeUndefined();
    const p = JSON.parse(res.update.payload || '{}');
    expect(p.msg).toBe('新消息');
    expect(p.subtasks).toEqual([{ title: 'v1', status: 'completed' }]);
    expect(p.params).toEqual({ url: 'https://example.com/keep' });
  });

  it('updateTask 与 addTask 拒绝 revision <= 旧值，接受更大 revision', () => {
    const store = createTaskStore([
      makeTask({ task_id: 't1', revision: 5, progress: 0.5, status: 'RUNNING' }),
    ]);

    store.getState().updateTask({ task_id: 't1', revision: 5, progress: 0.1, status: 'FAILED' });
    expect(store.getState().tasks[0].progress).toBe(0.5);
    expect(store.getState().tasks[0].status).toBe('RUNNING');

    store.getState().updateTask({ task_id: 't1', revision: 4, progress: 0.2 });
    expect(store.getState().tasks[0].progress).toBe(0.5);

    store.getState().updateTask({ task_id: 't1', revision: 6, progress: 0.6 });
    expect(store.getState().tasks[0].progress).toBe(0.6);
    expect(store.getState().tasks[0].revision).toBe(6);

    // 无 revision 的更新仍可作用于有 revision 的任务（兼容旧广播）
    store.getState().updateTask({ task_id: 't1', priority: 2 });
    expect(store.getState().tasks[0].priority).toBe(2);

    store.getState().addTask(makeTask({ task_id: 't1', revision: 6, progress: 0.01 }));
    expect(store.getState().tasks[0].progress).toBe(0.6);

    store.getState().addTask(makeTask({ task_id: 't1', revision: 9, progress: 0.9 }));
    expect(store.getState().tasks[0].progress).toBe(0.9);
    expect(store.getState().tasks[0].revision).toBe(9);
  });

  it('fetchInitialTasks 按 revision 决定取 WS 还是 REST，无 revision 时走原 update_time 逻辑', async () => {
    const restA = makeTask({ task_id: 'a', revision: 8, progress: 0.8, update_time: '2026-12-26T12:00:10.000Z' });
    const restB = makeTask({ task_id: 'b', revision: 10, progress: 1, status: 'COMPLETED', update_time: '2026-12-26T12:00:10.000Z' });
    const restC = makeTask({ task_id: 'c', progress: 0.3, update_time: '2026-12-26T12:00:10.000Z' });
    const restD = makeTask({ task_id: 'd', revision: 5, progress: 0.4, update_time: '2026-12-26T12:00:10.000Z' });
    const restE = makeTask({
      task_id: 'e',
      progress: 0.5,
      update_time: '2026-12-26T12:00:10.000Z',
      payload: JSON.stringify({ pipeline_progress: { download: { done: 1, total: 2 } }, keep: 1 }),
    });

    const wsA = makeTask({ task_id: 'a', revision: 7, progress: 0.7, update_time: '2026-12-26T12:00:01.000Z' });
    const wsB = makeTask({ task_id: 'b', revision: 11, progress: 0.55, status: 'RUNNING', update_time: '2026-12-26T12:00:01.000Z' });
    const wsC = makeTask({ task_id: 'c', revision: 2, progress: 0.22, update_time: '2026-12-26T12:00:01.000Z' });
    const wsD = makeTask({ task_id: 'd', progress: 0.99, update_time: '2026-12-26T12:00:01.000Z' });
    const wsE = makeTask({
      task_id: 'e',
      progress: 0.5,
      update_time: '2026-12-26T12:00:10.000Z',
      payload: JSON.stringify({ msg: 'ws-original' }),
    });
    const wsOnly = makeTask({ task_id: 'ws-only', revision: 1, progress: 0.1 });

    vi.mocked(getTaskHistory).mockResolvedValueOnce([restA, restB, restC, restD, restE]);
    const store = createTaskStore([wsA, wsB, wsC, wsD, wsE, wsOnly]);

    await store.getState().fetchInitialTasks();
    const byId = new Map(store.getState().tasks.map((t) => [t.task_id, t]));

    expect(byId.get('a')!.progress).toBe(0.8); // wsRev 7 < restRev 8 -> REST
    expect(byId.get('b')!.progress).toBe(0.55); // wsRev 11 > restRev 10 -> WS
    expect(byId.get('b')!.status).toBe('RUNNING');
    expect(byId.get('c')!.progress).toBe(0.22); // 只有 wsRev -> WS
    expect(byId.get('d')!.progress).toBe(0.4); // wsRev 缺失 -> 回退原 update_time 逻辑（REST 更新）
    expect(JSON.parse(byId.get('e')!.payload || '{}')).toEqual({
      pipeline_progress: { download: { done: 1, total: 2 } },
      keep: 1,
      msg: 'ws-original',
    }); // 都无 revision -> 原 update_time 相同时合并 payload
    expect(byId.get('ws-only')!.revision).toBe(1);
  });
});
