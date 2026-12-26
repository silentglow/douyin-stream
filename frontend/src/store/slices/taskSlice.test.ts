import { describe, it, expect, vi, beforeEach } from 'vitest';
import type { StateCreator } from 'zustand';
import { createStore } from 'zustand/vanilla';
import { createTaskSlice, type TaskSlice } from './taskSlice';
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
    payload: partial.payload || '{}',
    error_msg: partial.error_msg,
    update_time: partial.update_time,
  };
}

function createTaskStore(initial: Task[] = []) {
  const store = createStore<TaskSlice>(
    createTaskSlice as unknown as StateCreator<TaskSlice, [], [], TaskSlice>,
  );
  store.getState().setTasks(initial);
  return store;
}

describe('taskSlice phase0 truth', () => {
  beforeEach(() => {
    vi.mocked(getTaskHistory).mockReset();
  });

  it('updateTask ignores unknown or empty task_type without dropping other updates', () => {
    const store = createTaskStore([makeTask({ task_id: 't1', task_type: 'creator_sync_incremental', progress: 0.2 })]);
    store.getState().updateTask({ task_id: 't1', task_type: 'unknown', progress: 0.5 });
    expect(store.getState().tasks[0].task_type).toBe('creator_sync_incremental');
    expect(store.getState().tasks[0].progress).toBe(0.5);

    store.getState().updateTask({ task_id: 't1', task_type: '', progress: 0.7 });
    expect(store.getState().tasks[0].task_type).toBe('creator_sync_incremental');
    expect(store.getState().tasks[0].progress).toBe(0.7);

    store.getState().updateTask({ task_id: 't1', task_type: 'download', progress: 0.8 });
    expect(store.getState().tasks[0].task_type).toBe('download');
  });

  it('updateTask does not trigger creator refresh for creator_sync variants unless terminal', () => {
    const store = createTaskStore([makeTask({ task_id: 'cs1', task_type: 'creator_sync_missing', status: 'RUNNING' })]);
    store.getState().updateTask({ task_id: 'cs1', status: 'COMPLETED', progress: 1 });
    expect(store.getState().lastCompletedTaskType).toBe('creator_sync_missing');
    expect(store.getState().lastCompletedTaskTime).toBeGreaterThan(0);
  });

  it('fetchInitialTasks prefers newer update_time over stale WS progress', async () => {
    const wsTask = makeTask({
      task_id: 't1',
      status: 'RUNNING',
      progress: 0.9,
      update_time: '2026-12-26T10:00:00.000Z',
    });
    const restTask = makeTask({
      task_id: 't1',
      status: 'COMPLETED',
      progress: 1,
      update_time: '2026-12-26T10:00:05.000Z',
    });
    vi.mocked(getTaskHistory).mockResolvedValueOnce([restTask]);
    const store = createTaskStore([wsTask]);

    await store.getState().fetchInitialTasks();
    expect(store.getState().tasks).toHaveLength(1);
    expect(store.getState().tasks[0].status).toBe('COMPLETED');
    expect(store.getState().tasks[0].progress).toBe(1);
  });

  it('fetchInitialTasks takes WS entry when WS update_time is strictly newer', async () => {
    const wsTask = makeTask({
      task_id: 't1',
      status: 'RUNNING',
      progress: 0.85,
      update_time: '2026-12-26T10:00:10.000Z',
    });
    const restTask = makeTask({
      task_id: 't1',
      status: 'PENDING',
      progress: 0.2,
      update_time: '2026-12-26T10:00:05.000Z',
    });
    vi.mocked(getTaskHistory).mockResolvedValueOnce([restTask]);
    const store = createTaskStore([wsTask]);

    await store.getState().fetchInitialTasks();
    expect(store.getState().tasks[0].progress).toBe(0.85);
  });

  it('fetchInitialTasks prefers the side with valid update_time, falls back to progress when both invalid', async () => {
    const wsOnlyValid = makeTask({
      task_id: 't1',
      progress: 0.4,
      update_time: '2026-12-26T10:00:00Z',
    });
    const restInvalid = makeTask({
      task_id: 't1',
      progress: 0.95,
      update_time: 'not-a-date',
    });
    vi.mocked(getTaskHistory).mockResolvedValueOnce([restInvalid]);
    let store = createTaskStore([wsOnlyValid]);
    await store.getState().fetchInitialTasks();
    expect(store.getState().tasks[0].progress).toBe(0.4);

    const wsOlder = makeTask({ task_id: 't2', progress: 0.3 });
    const restOlder = makeTask({ task_id: 't2', progress: 0.2 });
    vi.mocked(getTaskHistory).mockResolvedValueOnce([restOlder]);
    store = createTaskStore([wsOlder]);
    await store.getState().fetchInitialTasks();
    expect(store.getState().tasks[0].progress).toBe(0.3);
  });

  it('fetchInitialTasks keeps WS-only tasks not yet returned by REST', async () => {
    const wsOnly = makeTask({ task_id: 'ws-new', status: 'RUNNING', progress: 0.05 });
    vi.mocked(getTaskHistory).mockResolvedValueOnce([]);
    const store = createTaskStore([wsOnly]);

    await store.getState().fetchInitialTasks();
    expect(store.getState().tasks.map((t) => t.task_id)).toContain('ws-new');
  });

  it('fetchInitialTasks does not overwrite real pipeline_progress with REST estimates on equal update_time', async () => {
    const wsPp = { stage: 'download', download: { done: 4, total: 20 } };
    const restPp = { stage: 'downloading', download: { done: 0, total: 1 } };
    const wsTask = makeTask({
      task_id: 'eq1',
      status: 'RUNNING',
      progress: 0.35,
      payload: JSON.stringify({ msg: '下载第4个', pipeline_progress: wsPp }),
      update_time: '2026-12-26T10:34:22.586216',
    });
    const restTask = makeTask({
      task_id: 'eq1',
      status: 'RUNNING',
      progress: 0.35,
      payload: JSON.stringify({ msg: '下载第4个', pipeline_progress: restPp }),
      update_time: '2026-12-26T10:34:22.586216',
    });
    vi.mocked(getTaskHistory).mockResolvedValueOnce([restTask]);
    const store = createTaskStore([wsTask]);

    await store.getState().fetchInitialTasks();
    const t = store.getState().tasks[0];
    expect(t.progress).toBe(0.35);
    expect(JSON.parse(t.payload).pipeline_progress).toEqual(wsPp);
  });

  it('fetchInitialTasks keeps WS payload when heartbeat advances REST update_time without status change', async () => {
    const wsPp = { stage: 'download', download: { done: 4, total: 20 } };
    const restPp = { stage: 'downloading', download: { done: 0, total: 1 } };
    const wsTask = makeTask({
      task_id: 'hb1',
      status: 'RUNNING',
      progress: 0.35,
      payload: JSON.stringify({ msg: '真实消息', pipeline_progress: wsPp, subtasks: [{ title: 's1', status: 'completed' }] }),
      update_time: '2026-12-26T10:00:00.000Z',
    });
    const restTask = makeTask({
      task_id: 'hb1',
      status: 'RUNNING',
      progress: 0.35,
      payload: JSON.stringify({ msg: '估算消息', pipeline_progress: restPp }),
      update_time: '2026-12-26T10:00:30.000Z',
    });
    vi.mocked(getTaskHistory).mockResolvedValueOnce([restTask]);
    const store = createTaskStore([wsTask]);

    await store.getState().fetchInitialTasks();
    const t = store.getState().tasks[0];
    expect(t.update_time).toBe('2026-12-26T10:00:30.000Z');
    const p = JSON.parse(t.payload);
    expect(p.pipeline_progress).toEqual(wsPp);
    expect(p.subtasks).toEqual([{ title: 's1', status: 'completed' }]);
    expect(p.msg).toBe('真实消息');
  });
});
