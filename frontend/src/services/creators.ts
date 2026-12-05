import { apiClient } from '@/lib/api';
import type { Creator } from '@/types';

export const getCreators = async (
  force = false,
  signal?: AbortSignal,
): Promise<Creator[]> => {
  const response = await apiClient.get('/creators', {
    params: { limit: 500, ...(force ? { refresh: 1 } : {}) },
    signal,
  });
  return response.data;
};

export const addCreator = async (url: string, signal?: AbortSignal): Promise<{status: 'created' | 'exists'; creator: Creator}> => {
  const response = await apiClient.post('/creators', { url }, { signal });
  return response.data;
};

export const deleteCreator = async (
  creatorUid: string,
  options?: { keepContent?: boolean; signal?: AbortSignal },
): Promise<{ status: string; mode?: string; message?: string; deleted_assets?: number }> => {
  const keepContent = options?.keepContent ?? false;
  const response = await apiClient.delete(`/creators/${creatorUid}`, {
    params: { keep_content: keepContent },
    signal: options?.signal,
  });
  return response.data;
};

export const toggleCreatorAutoSync = async (creatorUid: string, autoSync: boolean, signal?: AbortSignal): Promise<{ status: string; auto_sync: boolean }> => {
  const response = await apiClient.patch(`/creators/${creatorUid}/auto-sync`, { auto_sync: autoSync }, { signal });
  return response.data;
};

export const bulkSetCreatorAutoSync = async (
  autoSync: boolean,
  signal?: AbortSignal,
): Promise<{ status: string; auto_sync: boolean; updated: number }> => {
  const response = await apiClient.post('/creators/auto-sync/bulk', { auto_sync: autoSync }, { signal });
  return response.data;
};

/** 对账报告：数据库记录 vs 磁盘实际文件。 */
export interface CreatorReconcileReport {
  creator_uid: string;
  folder: string;
  skipped: boolean;
  skipped_reason?: string;
  checked: number;
  present: number;
  repaired_paths: number;
  missing_marked: number;
  restored: number;
  adopted: number;
  pending_archived: number;
  archived_normalized: number;
  imported: number;
  missing_total: number;
  orphan_archived: number;
  missing_items: { asset_id: string; title: string; reason: string }[];
  imported_items: { title: string; path: string }[];
  changes: number;
  applied: boolean;
}

/** 预览对账结果（不写库）。 */
export const previewCreatorReconcile = async (
  creatorUid: string,
  signal?: AbortSignal,
): Promise<CreatorReconcileReport> => {
  const response = await apiClient.get(`/creators/${creatorUid}/reconcile`, { signal });
  return response.data;
};

/** 执行对账：只改状态/路径，不移动、不删除任何文件。 */
export const reconcileCreator = async (
  creatorUid: string,
  signal?: AbortSignal,
): Promise<CreatorReconcileReport> => {
  const response = await apiClient.post(`/creators/${creatorUid}/reconcile`, null, { signal });
  return response.data;
};

export const refollowCreator = async (
  creatorUid: string,
  signal?: AbortSignal,
): Promise<{ status: string; refollowed: boolean }> => {
  const response = await apiClient.post(`/creators/${creatorUid}/refollow`, null, { signal });
  return response.data;
};
