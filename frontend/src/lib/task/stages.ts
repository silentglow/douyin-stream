import type { TaskStage } from '@/types';

export interface StageInfo {
  label: string;
  icon: string;
  color: 'primary' | 'success' | 'destructive' | 'muted';
  description: string;
}

const STAGE_CONFIG: Record<TaskStage, StageInfo> = {
  created: {
    label: '等待中',
    icon: '⏳',
    color: 'muted',
    description: '任务已创建，等待后台处理'
  },
  fetching: {
    label: '获取列表',
    icon: '📋',
    color: 'primary',
    description: '正在从服务器获取视频列表'
  },
  auditing: {
    label: '对账中',
    icon: '✔️',
    color: 'primary',
    description: '比对本地已有文件，确定待下载内容'
  },
  downloading: {
    label: '下载中',
    icon: '⬇️',
    color: 'primary',
    description: '正在下载视频文件'
  },
  transcribing: {
    label: '转写中',
    icon: '✍️',
    color: 'primary',
    description: '正在将语音转为文字'
  },
  exporting: {
    label: '导出中',
    icon: '📤',
    color: 'primary',
    description: '正在导出字幕文件'
  },
  completed: {
    label: '已完成',
    icon: '✅',
    color: 'success',
    description: '任务全部完成'
  },
  failed: {
    label: '失败',
    icon: '❌',
    color: 'destructive',
    description: '任务执行失败'
  },
  cancelled: {
    label: '已取消',
    icon: '🚫',
    color: 'muted',
    description: '任务已被取消'
  },
};

const EXTRA_STAGE_CONFIG: Record<string, StageInfo> = {
  cleanup: {
    label: '清理中',
    icon: '🧹',
    color: 'primary',
    description: '正在清理源文件与临时文件'
  },
  upload: {
    label: '上传中',
    icon: '📤',
    color: 'primary',
    description: '正在上传音视频文件'
  },
  uploading: {
    label: '上传中',
    icon: '📤',
    color: 'primary',
    description: '正在上传音视频文件'
  },
};

// 后端不同阶段上报的英文别名，统一映射到 TaskStage（不改 DB 原始字符串）。
const STAGE_ALIASES: Record<string, TaskStage> = {
  download: 'downloading',
  transcribe: 'transcribing',
  export: 'exporting',
  done: 'completed',
  success: 'completed',
  error: 'failed',
  canceled: 'cancelled',
  scanning: 'fetching',
  listing: 'fetching',
  queued: 'created',
};

function normalizeStage(stage: TaskStage | string): string {
  const raw = String(stage || '').trim();
  if (STAGE_CONFIG[raw as TaskStage]) return raw;
  if (EXTRA_STAGE_CONFIG[raw]) return raw;
  const alias = STAGE_ALIASES[raw];
  return alias || raw;
}

export const STAGE_ORDER: TaskStage[] = [
  'created',
  'fetching',
  'auditing',
  'downloading',
  'transcribing',
  'exporting',
  'completed',
];

export function getStageInfo(stage: TaskStage | string): StageInfo {
  const normalized = normalizeStage(stage);
  if (STAGE_CONFIG[normalized as TaskStage]) {
    return STAGE_CONFIG[normalized as TaskStage];
  }
  if (EXTRA_STAGE_CONFIG[normalized]) {
    return EXTRA_STAGE_CONFIG[normalized];
  }
  return {
    label: stage ? String(stage) : '处理中',
    icon: '⏳',
    color: 'muted',
    description: ''
  };
}

export function getStageProgress(currentStage: TaskStage | string): { current: number; total: number } {
  const index = STAGE_ORDER.indexOf(normalizeStage(currentStage) as TaskStage);
  return {
    current: index >= 0 ? index + 1 : STAGE_ORDER.length,
    total: STAGE_ORDER.length,
  };
}
