import { apiClient } from '@/lib/api';

export const getSettings = async (signal?: AbortSignal): Promise<{
  qwen_configured: boolean;
  douyin_accounts: Array<{id: string; status: string; last_used: string | null; remark: string; create_time: string; nickname: string}>;
  qwen_accounts: Array<{id: string; status: string; last_used: string | null; remark: string; create_time: string; nickname: string}>;
  bilibili_accounts: Array<{id: string; status: string; last_used: string | null; remark: string; create_time: string; nickname: string}>;
  youtube_accounts: Array<{id: string; status: string; last_used: string | null; remark: string; create_time: string; nickname: string}>;
  global_settings: {
    concurrency: number;
    auto_delete: boolean;
    auto_transcribe: boolean;
    export_format: string;
    transcript_output_dir: string;
    youtube_proxy: string;
    bilibili_proxy: string;
    download_engine: string;
    task_ledger_enabled?: boolean;
    auto_pipeline_enabled?: boolean;
    pipeline_max_concurrent_tasks?: number;
    pipeline_download_concurrency?: number;
    pipeline_transcribe_concurrency?: number;
  };
  status_summary: {
    qwen_ready: boolean;
    douyin_ready: boolean;
    bilibili_ready: boolean;
    youtube_ready: boolean;
    douyin_accounts_count: number;
    douyin_active_accounts_count: number;
    douyin_primary_configured: boolean;
    douyin_cookie_source: 'config' | 'pool' | 'none';
    qwen_accounts_count: number;
    qwen_active_accounts_count: number;
    bilibili_accounts_count: number;
    bilibili_active_accounts_count: number;
    youtube_accounts_count: number;
    youtube_active_accounts_count: number;
    can_download: boolean;
    can_transcribe: boolean;
    can_run_pipeline: boolean;
  };
}> => {
  const response = await apiClient.get('/settings', { signal });
  return response.data;
};

export const updateQwenKey = async (cookieString: string, signal?: AbortSignal): Promise<unknown> => {
  const response = await apiClient.post('/settings/qwen', { cookie_string: cookieString }, { signal });
  return response.data;
};

export const addQwenAccount = async (
  cookieString: string,
  remark?: string,
  signal?: AbortSignal
): Promise<import('@/types').AddQwenAccountResponse> => {
  const response = await apiClient.post('/settings/qwen/accounts', { cookie_string: cookieString, remark: remark || '' }, { signal });
  return response.data;
};

export const deleteQwenAccount = async (accountId: string, signal?: AbortSignal): Promise<unknown> => {
  const response = await apiClient.delete(`/settings/qwen/accounts/${accountId}`, { signal });
  return response.data;
};

export const updateQwenAccountRemark = async (accountId: string, remark: string, signal?: AbortSignal): Promise<unknown> => {
  const response = await apiClient.put(`/settings/qwen/accounts/${accountId}/remark`, { remark }, { signal });
  return response.data;
};

export type CookieCheckResult = {
  valid: boolean;
  status: 'valid' | 'expired' | 'blocked' | 'missing' | 'error';
  message: string;
  http_status: number | null;
  missing_keys?: string[];
  nickname: string;
};

export type DouyinCookieCheckResult = CookieCheckResult;

export const checkDouyinCookie = async (
  payload: { cookie?: string; account?: string } = {},
  signal?: AbortSignal
): Promise<{ status: string; source: string; result: DouyinCookieCheckResult }> => {
  const response = await apiClient.post(
    '/douyin/cookie/check',
    { cookie_string: payload.cookie ?? null, account_id: payload.account ?? null },
    { signal }
  );
  return response.data;
};

export const checkBilibiliCookie = async (
  payload: { cookie?: string; account?: string } = {},
  signal?: AbortSignal
): Promise<{ status: string; source: string; result: CookieCheckResult }> => {
  const response = await apiClient.post(
    '/settings/bilibili/cookie/check',
    { cookie_string: payload.cookie ?? null, account_id: payload.account ?? null },
    { signal }
  );
  return response.data;
};

export const addDouyinAccount = async (cookieString: string, remark?: string, signal?: AbortSignal): Promise<unknown> => {
  const response = await apiClient.post('/settings/douyin', { cookie_string: cookieString, remark: remark || '' }, { signal });
  return response.data;
};

export const deleteDouyinAccount = async (accountId: string, signal?: AbortSignal): Promise<unknown> => {
  const response = await apiClient.delete(`/settings/douyin/${accountId}`, { signal });
  return response.data;
};

export const updateDouyinAccountRemark = async (accountId: string, remark: string, signal?: AbortSignal): Promise<unknown> => {
  const response = await apiClient.put(`/settings/douyin/${accountId}/remark`, { remark }, { signal });
  return response.data;
};

export const addBilibiliAccount = async (cookieString: string, remark?: string, signal?: AbortSignal): Promise<unknown> => {
  const response = await apiClient.post('/settings/bilibili/accounts', { cookie_string: cookieString, remark: remark || '' }, { signal });
  return response.data;
};

export const deleteBilibiliAccount = async (accountId: string, signal?: AbortSignal): Promise<unknown> => {
  const response = await apiClient.delete(`/settings/bilibili/accounts/${accountId}`, { signal });
  return response.data;
};

export const updateBilibiliAccountRemark = async (accountId: string, remark: string, signal?: AbortSignal): Promise<unknown> => {
  const response = await apiClient.put(`/settings/bilibili/accounts/${accountId}/remark`, { remark }, { signal });
  return response.data;
};

export const addYoutubeAccount = async (cookieString: string, remark?: string, signal?: AbortSignal): Promise<unknown> => {
  const response = await apiClient.post('/settings/youtube/accounts', { cookie_string: cookieString, remark: remark || '' }, { signal });
  return response.data;
};

export const deleteYoutubeAccount = async (accountId: string, signal?: AbortSignal): Promise<unknown> => {
  const response = await apiClient.delete(`/settings/youtube/accounts/${accountId}`, { signal });
  return response.data;
};

export const updateYoutubeAccountRemark = async (accountId: string, remark: string, signal?: AbortSignal): Promise<unknown> => {
  const response = await apiClient.put(`/settings/youtube/accounts/${accountId}/remark`, { remark }, { signal });
  return response.data;
};

export type GlobalSettingsPatch = {
  concurrency?: number;
  auto_delete?: boolean;
  auto_transcribe?: boolean;
  export_format?: string;
  transcript_output_dir?: string;
  youtube_proxy?: string;
  bilibili_proxy?: string;
  download_engine?: string;
  task_ledger_enabled?: boolean;
  auto_pipeline_enabled?: boolean;
  pipeline_max_concurrent_tasks?: number;
  pipeline_download_concurrency?: number;
  pipeline_transcribe_concurrency?: number;
};

export type PipelineConcurrency = Required<Pick<GlobalSettingsPatch,
  'pipeline_max_concurrent_tasks' | 'pipeline_download_concurrency' | 'pipeline_transcribe_concurrency'
>>;

export const updateGlobalSettings = async (
  payload: GlobalSettingsPatch,
  signal?: AbortSignal
): Promise<unknown> => {
  const response = await apiClient.post('/settings/global', payload, { signal });
  return response.data;
};

export const getQwenStatus = async (signal?: AbortSignal): Promise<import('@/types').QwenStatusResponse> => {
  const response = await apiClient.get('/settings/qwen/status', { signal });
  return response.data;
};

export const claimQwenQuota = async (
  signal?: AbortSignal
): Promise<{ status: string; results: Array<{ account_id: string; status: string; reason: string }> }> => {
  const response = await apiClient.post('/settings/qwen/claim', null, { signal });
  return response.data;
};

export const updateQwenAccountCookie = async (accountId: string, cookieString: string, signal?: AbortSignal): Promise<unknown> => {
  const response = await apiClient.put(`/settings/qwen/accounts/${accountId}/cookie`, { cookie_string: cookieString }, { signal });
  return response.data;
};

export const rehydrateQwenAccounts = async (signal?: AbortSignal): Promise<unknown> => {
  const response = await apiClient.post('/settings/qwen/accounts/rehydrate', null, { signal });
  return response.data;
};
