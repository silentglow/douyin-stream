import { useState } from 'react';
import { Trash2, Info, Clock } from 'lucide-react';
import { useStore } from '@/store/useStore';
import { toast } from 'sonner';
import { cleanupMissingAssets } from '@/lib/api';
import { useSettings } from '@/hooks/useSettings';
import { SettingsGroup, SettingsItem } from '@/components/settings/SettingsLayout';
import { AccountSettingsSection } from '@/components/settings/AccountSettingsSection';
import { PreferenceSettingsSection } from '@/components/settings/PreferenceSettingsSection';
import { ScheduleSettings } from '@/components/settings/ScheduleSettings';
import { DeleteConfirmDialog } from '@/components/settings/DeleteConfirmDialog';

export default function Settings() {
  const [editingRemarkDouyin, setEditingRemarkDouyin] = useState<{ id: string } | null>(null);
  const [editingRemarkBilibili, setEditingRemarkBilibili] = useState<{ id: string } | null>(null);
  const [editingRemarkYoutube, setEditingRemarkYoutube] = useState<{ id: string } | null>(null);
  const [editingRemarkQwen, setEditingRemarkQwen] = useState<{ id: string } | null>(null);

  const {
    settings,
    refreshSettings,
    qwenCookie,
    setQwenCookie,
    douyinCookie,
    setDouyinCookie,
    bilibiliCookie,
    setBilibiliCookie,
    youtubeCookie,
    setYoutubeCookie,
    qwenRemark,
    setQwenRemark,
    douyinRemark,
    setDouyinRemark,
    bilibiliRemark,
    setBilibiliRemark,
    youtubeRemark,
    setYoutubeRemark,
    isAddingQwen,
    isAddingDouyin,
    isAddingBilibili,
    isAddingYoutube,
    isDeleting,
    isClaimingQuota,
    qwenCookieError,
    setQwenCookieError,
    douyinCookieError,
    setDouyinCookieError,
    bilibiliCookieError,
    setBilibiliCookieError,
    youtubeCookieError,
    setYoutubeCookieError,
    autoDeleteVideo,
    autoTranscribe,
    exportFormat,
    downloadEngine,
    autoPipelineEnabled,
    pipelineConcurrency,
    savingConcurrency,
    handleChangeConcurrency,
    taskLedgerEnabled,
    transcriptOutputDir,
    setTranscriptOutputDir,
    youtubeProxy,
    setYoutubeProxy,
    bilibiliProxy,
    setBilibiliProxy,
    qwenRemainingHoursById,
    isLoadingQwenStatus,
    qwenStatusError,
    loadQwenStatus,
    schedules,
    isLoadingSchedules,
    newCronExpr,
    setNewCronExpr,
    isAddingSchedule,
    confirmDelete,
    setConfirmDelete,
    editInputRef,
    handleAddSchedule,
    handleToggleSchedule,
    handleDeleteSchedule,
    handleSaveQwen,
    handleDeleteQwen,
    handleAddDouyin,
    handleDeleteDouyin,
    douyinCookieChecks,
    checkingDouyinId,
    douyinInputCheck,
    isCheckingDouyinInput,
    handleCheckDouyinCookie,
    handleCheckDouyinInput,
    bilibiliCookieChecks,
    checkingBilibiliId,
    bilibiliInputCheck,
    isCheckingBilibiliInput,
    handleCheckBilibiliCookie,
    handleCheckBilibiliInput,
    handleAddBilibili,
    handleDeleteBilibili,
    handleAddYoutube,
    handleDeleteYoutube,
    handleToggleAutoTranscribe,
    handleToggleAutoDelete,
    handleChangeExportFormat,
    handleChangeDownloadEngine,
    handleToggleAutoPipeline,
    handleToggleTaskLedger,
    handleSaveTranscriptOutputDir,
    handleSaveYoutubeProxy,
    handleSaveBilibiliProxy,
    handleClaimQuota,
    handleSaveRemark,
    handleUpdateQwenCookie,
  } = useSettings();

  if (!settings) {
    return (
      <div className="h-full flex items-center justify-center">
        <div className="text-[var(--color-smoke)]">加载中...</div>
      </div>
    );
  }

  const qwenReady = settings?.status_summary?.qwen_ready ?? false;
  const douyinReady = settings?.status_summary?.douyin_ready ?? false;
  const bilibiliReady = settings?.status_summary?.bilibili_ready ?? false;
  const youtubeReady = settings?.status_summary?.youtube_ready ?? false;

  return (
    <div className="h-full overflow-y-auto page-enter">
      {/* ═══ PRO HEADER ═══════════════════════════════════════════ */}
      <header className="px-10 py-5 border-b border-[var(--color-hairline)] sticky top-0 z-10 backdrop-blur-md bg-[var(--color-ink)]/80">
        <h1 className="font-sans text-[20px] font-bold text-[var(--color-bone)]">
          系统设置
        </h1>
      </header>

      <div className="px-10 py-8 w-full max-w-4xl">
        {/* Account Settings Section */}
        <AccountSettingsSection
          settings={settings} douyinReady={douyinReady}
          douyinCookie={douyinCookie} setDouyinCookie={setDouyinCookie}
          douyinRemark={douyinRemark} setDouyinRemark={setDouyinRemark}
          isAddingDouyin={isAddingDouyin} douyinCookieError={douyinCookieError}
          setDouyinCookieError={setDouyinCookieError}
          editingRemarkDouyin={editingRemarkDouyin} setEditingRemarkDouyin={setEditingRemarkDouyin}
          handleAddDouyin={handleAddDouyin}
          douyinCookieChecks={douyinCookieChecks} checkingDouyinId={checkingDouyinId}
          douyinInputCheck={douyinInputCheck} isCheckingDouyinInput={isCheckingDouyinInput}
          handleCheckDouyinCookie={handleCheckDouyinCookie} handleCheckDouyinInput={handleCheckDouyinInput}
          setConfirmDelete={setConfirmDelete}
          editingRemarkBilibili={editingRemarkBilibili} setEditingRemarkBilibili={setEditingRemarkBilibili}
          bilibiliReady={bilibiliReady}
          bilibiliCookie={bilibiliCookie} setBilibiliCookie={setBilibiliCookie}
          bilibiliRemark={bilibiliRemark} setBilibiliRemark={setBilibiliRemark}
          isAddingBilibili={isAddingBilibili} bilibiliCookieError={bilibiliCookieError}
          setBilibiliCookieError={setBilibiliCookieError} handleAddBilibili={handleAddBilibili}
          bilibiliCookieChecks={bilibiliCookieChecks} checkingBilibiliId={checkingBilibiliId}
          bilibiliInputCheck={bilibiliInputCheck} isCheckingBilibiliInput={isCheckingBilibiliInput}
          handleCheckBilibiliCookie={handleCheckBilibiliCookie} handleCheckBilibiliInput={handleCheckBilibiliInput}
          editingRemarkYoutube={editingRemarkYoutube} setEditingRemarkYoutube={setEditingRemarkYoutube}
          youtubeReady={youtubeReady}
          youtubeCookie={youtubeCookie} setYoutubeCookie={setYoutubeCookie}
          youtubeRemark={youtubeRemark} setYoutubeRemark={setYoutubeRemark}
          isAddingYoutube={isAddingYoutube}
          youtubeCookieError={youtubeCookieError} setYoutubeCookieError={setYoutubeCookieError}
          handleAddYoutube={handleAddYoutube} qwenReady={qwenReady}
          qwenRemainingHoursById={qwenRemainingHoursById} qwenCookie={qwenCookie}
          setQwenCookie={setQwenCookie} qwenRemark={qwenRemark} setQwenRemark={setQwenRemark}
          isAddingQwen={isAddingQwen} qwenCookieError={qwenCookieError} setQwenCookieError={setQwenCookieError}
          handleSaveQwen={handleSaveQwen} handleUpdateQwenCookie={handleUpdateQwenCookie}
          editingRemarkQwen={editingRemarkQwen} setEditingRemarkQwen={setEditingRemarkQwen}
          editInputRef={editInputRef} handleSaveRemark={handleSaveRemark}
          isLoadingQwenStatus={isLoadingQwenStatus} qwenStatusError={qwenStatusError}
          loadQwenStatus={loadQwenStatus} handleClaimQuota={handleClaimQuota}
          isClaimingQuota={isClaimingQuota} isDeleting={isDeleting}
        />

        {/* Preferences Settings Section */}
        <PreferenceSettingsSection
          autoTranscribe={autoTranscribe}
          handleToggleAutoTranscribe={handleToggleAutoTranscribe}
          autoDeleteVideo={autoDeleteVideo}
          handleToggleAutoDelete={handleToggleAutoDelete}
          exportFormat={exportFormat}
          handleChangeExportFormat={handleChangeExportFormat}
          downloadEngine={downloadEngine}
          handleChangeDownloadEngine={handleChangeDownloadEngine}
          autoPipelineEnabled={autoPipelineEnabled}
          handleToggleAutoPipeline={handleToggleAutoPipeline}
          pipelineConcurrency={pipelineConcurrency}
          savingConcurrency={savingConcurrency}
          handleChangeConcurrency={handleChangeConcurrency}
          taskLedgerEnabled={taskLedgerEnabled}
          handleToggleTaskLedger={handleToggleTaskLedger}
          transcriptOutputDir={transcriptOutputDir}
          setTranscriptOutputDir={setTranscriptOutputDir}
          handleSaveTranscriptOutputDir={handleSaveTranscriptOutputDir}
          youtubeProxy={youtubeProxy}
          setYoutubeProxy={setYoutubeProxy}
          handleSaveYoutubeProxy={handleSaveYoutubeProxy}
          bilibiliProxy={bilibiliProxy}
          setBilibiliProxy={setBilibiliProxy}
          handleSaveBilibiliProxy={handleSaveBilibiliProxy}
        />

        {/* Scheduler */}
        <SettingsGroup title="定时">
          <SettingsItem
            icon={<Clock className="w-4 h-4 text-warn" />}
            iconBg="bg-warn/10"
            label="同步关注列表"
            value={schedules.length > 0 ? `${schedules.filter(s => s.enabled).length} 个任务` : '未配置'}
          >
            <ScheduleSettings
              schedules={schedules}
              isLoadingSchedules={isLoadingSchedules}
              newCronExpr={newCronExpr}
              setNewCronExpr={setNewCronExpr}
              isAddingSchedule={isAddingSchedule}
              onAddSchedule={handleAddSchedule}
              onToggleSchedule={handleToggleSchedule}
              onDeleteSchedule={handleDeleteSchedule}
            />
          </SettingsItem>
        </SettingsGroup>

        {/* System */}
        <div className="mb-6">
          <div className="text-[12px] font-semibold text-fg-muted tracking-wide mb-3">
            系统
          </div>
          <div className="bg-surface rounded-xl border border-border-subtle overflow-hidden divide-y divide-border-subtle">
            <SettingsItem
              icon={<Trash2 className="w-4 h-4 text-err" />}
              iconBg="bg-err/10"
              label="清理不存在素材"
              onClick={async () => {
                try {
                  const result = await cleanupMissingAssets();
                  toast.success(`已清理 ${result.deleted} 条无效记录`);
                  useStore.getState().fetchCreators(true);
                  refreshSettings();
                } catch { /* interceptor handles toast */ }
              }}
            />
            <div className="flex items-center justify-between px-5 py-4">
              <div className="flex items-center gap-3">
                <div className="w-8 h-8 rounded-lg bg-accent/10 flex items-center justify-center">
                  <Info className="w-4 h-4 text-accent" />
                </div>
                <span className="text-sm text-fg-primary">关于</span>
              </div>
              <span className="text-xs text-fg-muted font-mono">v2.0.0</span>
            </div>
          </div>
        </div>
      </div>

      <DeleteConfirmDialog
        confirmDelete={confirmDelete}
        onClose={() => setConfirmDelete(null)}
        onDelete={(type, id) => {
          if (type === 'douyin') handleDeleteDouyin(id);
          else if (type === 'bilibili') handleDeleteBilibili(id);
          else if (type === 'youtube') handleDeleteYoutube(id);
          else if (type === 'qwen') handleDeleteQwen(id);
        }}
      />
    </div>
  );
}
