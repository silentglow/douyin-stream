import { describe, it, expect } from 'vitest';
import { parseTaskWsMessage } from './wsSlice';
import type { Task } from '@/lib/api';

function makeTask(partial: Partial<Task> & { task_id: string }): Task {
  return {
    task_id: partial.task_id,
    task_type: partial.task_type || 'creator_sync_incremental',
    status: partial.status || 'RUNNING',
    progress: partial.progress ?? 0.3,
    payload: partial.payload ?? '{}',
    error_msg: partial.error_msg,
    update_time: partial.update_time,
  };
}

describe('parseTaskWsMessage', () => {
  it('unpacks { type: "task_update", payload: {...} } envelope', () => {
    const res = parseTaskWsMessage(
      JSON.stringify({
        type: 'task_update',
        payload: {
          task_id: 't1',
          task_type: 'creator_sync_incremental',
          status: 'RUNNING',
          progress: 0.42,
          msg: '下载中',
          update_time: '2026-12-26T10:00:00',
        },
      }),
    );
    expect(res.kind).toBe('task_update');
    if (res.kind !== 'task_update') return;
    expect(res.update.task_id).toBe('t1');
    expect(res.update.task_type).toBe('creator_sync_incremental');
    expect(res.update.progress).toBe(0.42);
    expect(res.update.status).toBe('RUNNING');
    expect(res.update.update_time).toBe('2026-12-26T10:00:00');
    expect(JSON.parse(res.update.payload || '{}').msg).toBe('下载中');
  });

  it('supports legacy flat payload without envelope', () => {
    const res = parseTaskWsMessage(
      JSON.stringify({ task_id: 'flat1', status: 'RUNNING', progress: 0.6, task_type: 'download' }),
    );
    expect(res.kind).toBe('task_update');
    if (res.kind !== 'task_update') return;
    expect(res.update.task_id).toBe('flat1');
    expect(res.update.progress).toBe(0.6);
    expect(res.update.task_type).toBe('download');
  });

  it('parses ping and priority change messages', () => {
    expect(parseTaskWsMessage(JSON.stringify({ type: 'ping' }))).toEqual({ kind: 'ping' });
    expect(
      parseTaskWsMessage(JSON.stringify({ type: 'task_priority_change', payload: { task_id: 't9', priority: 3 } })),
    ).toEqual({ kind: 'priority', taskId: 't9', priority: 3 });
    expect(
      parseTaskWsMessage(JSON.stringify({ type: 'task_priority_change', task_id: 't9', priority: 1 })),
    ).toEqual({ kind: 'priority', taskId: 't9', priority: 1 });
  });

  it('ignores dirty payloads and messages without task_id', () => {
    for (const raw of ['', 'not json', 'null', '[]', '123', '"str"', '{}', '{"payload":{}}', '{"task_id":""}']) {
      expect(parseTaskWsMessage(raw).kind).toBe('ignore');
    }
    expect(parseTaskWsMessage(JSON.stringify({ type: 'task_priority_change', task_id: 't1', priority: 'high' })).kind).toBe(
      'ignore',
    );
  });

  it('drops task_type when unknown or empty', () => {
    for (const bad of ['unknown', '']) {
      const res = parseTaskWsMessage(JSON.stringify({ task_id: 't1', task_type: bad, progress: 0.5 }));
      expect(res.kind).toBe('task_update');
      if (res.kind === 'task_update') {
        expect('task_type' in res.update).toBe(false);
      }
    }
  });

  it('only overwrites subtasks with non-empty array', () => {
    const existing = makeTask({
      task_id: 't1',
      payload: JSON.stringify({ msg: '旧消息', subtasks: [{ title: 'v1', status: 'completed' }] }),
    });
    const emptySub = parseTaskWsMessage(JSON.stringify({ task_id: 't1', msg: '新消息', subtasks: [] }), existing);
    expect(emptySub.kind).toBe('task_update');
    if (emptySub.kind === 'task_update') {
      const p = JSON.parse(emptySub.update.payload || '{}');
      expect(p.subtasks).toEqual([{ title: 'v1', status: 'completed' }]);
      expect(p.msg).toBe('新消息');
    }

    const nonEmptySub = parseTaskWsMessage(
      JSON.stringify({ task_id: 't1', subtasks: [{ title: 'v2', status: 'failed' }] }),
      existing,
    );
    if (nonEmptySub.kind === 'task_update') {
      const p = JSON.parse(nonEmptySub.update.payload || '{}');
      expect(p.subtasks).toEqual([{ title: 'v2', status: 'failed' }]);
      expect(p.msg).toBe('旧消息');
    }
  });

  it('replaces pipeline_progress wholesale and keeps stage inside pipeline_progress, never top-level', () => {
    const existing = makeTask({
      task_id: 't1',
      payload: JSON.stringify({
        stage: 'downloading',
        pipeline_progress: { download: { done: 5, total: 10 }, stage: 'downloading' },
      }),
    });
    const res = parseTaskWsMessage(
      JSON.stringify({
        type: 'task_update',
        payload: {
          task_id: 't1',
          status: 'RUNNING',
          pipeline_progress: { transcribe: { done: 1, total: 4 }, stage: 'transcribe' },
          stage: 'transcribe',
        },
      }),
      existing,
    );
    expect(res.kind).toBe('task_update');
    if (res.kind !== 'task_update') return;
    const payload = JSON.parse(res.update.payload || '{}');
    expect('stage' in payload).toBe(false);
    expect(payload.pipeline_progress.stage).toBe('transcribe');
    expect(payload.pipeline_progress.transcribe).toEqual({ done: 1, total: 4 });
    expect('download' in payload.pipeline_progress).toBe(false);
  });

  it('uses error_msg or msg fallback for FAILED and PARTIAL_FAILED', () => {
    const failed = parseTaskWsMessage(
      JSON.stringify({ task_id: 't1', status: 'FAILED', msg: '下载失败: 403', error_msg: 'cookie 失效' }),
    );
    if (failed.kind === 'task_update') {
      expect(failed.update.error_msg).toBe('cookie 失效');
    }

    const partial = parseTaskWsMessage(
      JSON.stringify({ type: 'task_update', payload: { task_id: 't2', status: 'PARTIAL_FAILED', msg: '转写失败 2 个' } }),
    );
    if (partial.kind === 'task_update') {
      expect(partial.update.error_msg).toBe('转写失败 2 个');
    }

    const running = parseTaskWsMessage(JSON.stringify({ task_id: 't3', status: 'RUNNING', error_msg: '临时告警' }));
    if (running.kind === 'task_update') {
      expect(running.update.error_msg).toBeUndefined();
    }
  });
});
