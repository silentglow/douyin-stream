import { describe, it, expect } from 'vitest';
import {
  getTaskDisplayState,
  getTaskStatusLabel,
  isTaskStale,
  taskTypeLabel,
  getTaskError,
} from './display-state';
import { getStageInfo, getStageProgress } from './stages';
import type { Task } from '@/lib/api';

function makeTask(partial: Partial<Task> & { task_id: string }): Task {
  return {
    task_id: partial.task_id,
    task_type: partial.task_type || 'creator_sync_incremental',
    status: partial.status || 'RUNNING',
    progress: partial.progress ?? 0.5,
    payload: partial.payload || '{}',
    error_msg: partial.error_msg,
    update_time: partial.update_time ?? new Date().toISOString(),
  };
}

describe('display-state truthfulness (phase 0)', () => {
  it('never marks RUNNING/PENDING tasks success from msg keywords or download counts alone', () => {
    const cases = [
      { msg: '下载完成' },
      { msg: '全部下载完成，准备转写' },
      { msg: '转写完成' },
      { pipeline_progress: { download: { done: 10, total: 10 } } },
      { pipeline_progress: { download: { done: 12, total: 10 } } },
    ];
    for (const payload of cases) {
      expect(getTaskDisplayState(makeTask({ task_id: 'r1', status: 'RUNNING', payload: JSON.stringify(payload) }))).toBe(
        'running',
      );
      expect(getTaskDisplayState(makeTask({ task_id: 'p1', status: 'PENDING', payload: JSON.stringify(payload) }))).toBe(
        'running',
      );
    }
  });

  it('excludes PAUSED from stale detection even when update_time is old', () => {
    const old = new Date(Date.now() - 60 * 60 * 1000).toISOString();
    const paused = makeTask({ task_id: 'pa1', status: 'PAUSED', update_time: old });
    expect(isTaskStale(paused)).toBe(false);
    expect(getTaskDisplayState(paused)).toBe('paused');
  });

  it('keeps neutral stale wording for long-unupdated running tasks', () => {
    const old = new Date(Date.now() - 30 * 60 * 1000).toISOString();
    const running = makeTask({ task_id: 'r2', status: 'RUNNING', update_time: old });
    expect(isTaskStale(running)).toBe(true);
    expect(getTaskDisplayState(running)).toBe('stale');
    expect(getTaskError(running)).toContain('长时间没有更新');
  });

  it('treats CANCELLED as cancelled state rather than failure', () => {
    const cancelled = makeTask({ task_id: 'c1', status: 'CANCELLED', progress: 0.35 });
    expect(getTaskDisplayState(cancelled)).toBe('cancelled');
    expect(getTaskStatusLabel(cancelled)).toBe('已取消');
    expect(getTaskDisplayState(makeTask({ task_id: 'f1', status: 'FAILED' }))).toBe('failed');
  });

  it('provides labels for creator_sync / creator_sync_missing / full_sync_missing', () => {
    expect(taskTypeLabel('creator_sync')).toBe('创作者同步');
    expect(taskTypeLabel('creator_sync_missing')).toBe('创作者补下缺失');
    expect(taskTypeLabel('full_sync_missing')).toBe('补下缺失同步');
  });
});

describe('stages normalization (phase 0)', () => {
  const aliases: Array<[string, string]> = [
    ['download', '下载中'],
    ['transcribe', '转写中'],
    ['export', '导出中'],
    ['done', '已完成'],
    ['success', '已完成'],
    ['error', '失败'],
    ['canceled', '已取消'],
    ['scanning', '获取列表'],
    ['listing', '获取列表'],
    ['queued', '等待中'],
  ];

  it.each(aliases)('maps stage alias %s to label %s', (alias, label) => {
    expect(getStageInfo(alias).label).toBe(label);
  });

  it('configures cleanup, upload and uploading stages', () => {
    expect(getStageInfo('cleanup').label).toBe('清理中');
    expect(getStageInfo('upload').label).toBe('上传中');
    expect(getStageInfo('uploading').label).toBe('上传中');
  });

  it('falls back gracefully without ❓ for unknown stages', () => {
    const info = getStageInfo('custom_unknown_stage');
    expect(info.icon).not.toBe('❓');
    expect(info.icon).toBe('⏳');
    expect(getStageInfo('').icon).not.toBe('❓');
  });

  it('computes stage progress using normalized aliases', () => {
    expect(getStageProgress('download')).toEqual(getStageProgress('downloading'));
  });
});
