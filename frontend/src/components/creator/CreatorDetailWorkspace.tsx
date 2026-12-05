import { ArrowLeft, RefreshCw, X, Download, Trash2, Eye, Star, ExternalLink, Inbox, FileText, MoreHorizontal, Loader2, AlertTriangle } from 'lucide-react';
import { AnimatePresence } from 'framer-motion';
import { lazy, Suspense, useEffect, useMemo, useRef, useState } from 'react';
import { cn } from '@/lib/utils';
import { Virtuoso } from 'react-virtuoso';
import { AssetListItem } from '@/components/creator/CreatorAssetList';
import { CreatorAvatar } from '@/components/ui/CreatorAvatar';

import { useCreatorDetail } from '@/hooks/useCreatorDetail';
import type { Asset } from '@/types';
import { formatLastSync, openCreatorHomepage, platformLabel, resolveCreatorHomepage } from '@/lib/format';

const TranscriptReader = lazy(() =>
  import('@/components/ui/TranscriptReader').then((module) => ({ default: module.TranscriptReader })),
);
const FolderBrowserModal = lazy(() =>
  import('@/components/creator/FolderBrowserModal').then((module) => ({ default: module.FolderBrowserModal })),
);
const ActionMenuModal = lazy(() =>
  import('@/components/creator/ActionMenuModal').then((module) => ({ default: module.ActionMenuModal })),
);

export function CreatorDetailWorkspace() {
  const {
    navigate,
    assets,
    setAssets,
    loading,
    syncing,
    transcribing,
    reconciling,
    viewingAsset,
    setViewingAsset,
    transcriptContent,
    setTranscriptContent,
    transcriptLoading,
    setTranscriptLoading,
    selectedAssets,
    setSelectedAssets,
    actionMenuAsset,
    setActionMenuAsset,
    bulkMode,
    setBulkMode,
    tabFilter,
    setTabFilter,
    folderBrowser,
    setFolderBrowser,
    isLocal,
    creator,
    handleViewTranscript,
    handleSync,
    handleReconcile,
    handleRetranscribeCreator,
    handleRetranscribeAsset,
    handleToggleStar,
    handleToggleRead,
    handleDeleteAsset,
    handleExportTranscript,
    handleViewFile,
    handleBrowseFolder,
    handleBulkExport,
    handleBulkDelete,
    handleBulkMarkRead,
    handleBulkMarkStar,
    toggleAssetSelection,
    filteredAssets,
    completedCount,
    pendingCount,
    starredCount,
    failedCount,
    notDownloadedCount,
    downloadedCount,
    transcribeableCount,
  } = useCreatorDetail();
  const [moreOpen, setMoreOpen] = useState(false);
  const moreRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!moreOpen) return;
    const onDoc = (e: MouseEvent) => {
      if (moreRef.current && !moreRef.current.contains(e.target as Node)) {
        setMoreOpen(false);
      }
    };
    document.addEventListener('mousedown', onDoc);
    return () => document.removeEventListener('mousedown', onDoc);
  }, [moreOpen]);

  const completedAssets = useMemo(() => assets.filter((asset) => asset.transcript_status === 'completed'), [assets]);
  const viewingIndex = viewingAsset
    ? completedAssets.findIndex((asset) => asset.asset_id === viewingAsset.asset_id)
    : -1;

  if (!creator && !isLocal) {
    return (
      <div className="h-full flex items-center justify-center">
        <div className="text-[var(--color-smoke)]">创作者不存在</div>
      </div>
    );
  }

  const homepageUrl = !isLocal && creator ? resolveCreatorHomepage(creator) : null;
  const diskAssetCount = creator?.disk_asset_count;
  const totalAssets = assets.length;
  // 进度按“已下载”计算：未下载的视频本来就不可能被转写，算进分母会永远显示 0%。
  const pct = downloadedCount > 0 ? Math.min(100, Math.round((completedCount / downloadedCount) * 100)) : 0;
  const downloadMissing = () => handleSync(notDownloadedCount > 0 ? 'missing' : 'incremental');

  type DetailTabKey = 'all' | 'downloaded' | 'notDownloaded' | 'completed' | 'pending' | 'failed' | 'starred';
  type DetailTab = { key: DetailTabKey; label: string; count: number; warn?: boolean; danger?: boolean };
  const downloadTabs: DetailTab[] = [
    { key: 'all', label: '全部', count: totalAssets },
    { key: 'downloaded', label: '已下载', count: downloadedCount },
    { key: 'notDownloaded', label: '未下载', count: notDownloadedCount, warn: true },
  ];
  const transcriptTabs: DetailTab[] = [
    { key: 'completed', label: '已转写', count: completedCount },
    { key: 'pending', label: '待转写', count: pendingCount },
    { key: 'failed', label: '失败', count: failedCount, danger: true },
  ];
  const renderTab = (t: DetailTab) => (
    <button
      key={t.key}
      type="button"
      onClick={() => setTabFilter(t.key)}
      data-active={tabFilter === t.key}
      className={cn(
        'ui-seg ui-press h-8 px-2.5 text-[12px] font-medium rounded-md inline-flex items-center gap-1',
        tabFilter === t.key
          ? 'bg-[var(--color-paper)] text-[var(--color-bone)] shadow-sm'
          : 'text-[var(--color-smoke)] hover:text-[var(--color-ash)]',
      )}
    >
      {t.label}
      {t.count > 0 && (
        <span
          className={cn(
            'tabular-nums text-[11px]',
            t.danger
              ? 'text-[var(--color-iron)]'
              : t.warn
                ? 'text-amber-600 dark:text-amber-400'
                : 'text-[var(--color-smoke)]',
          )}
        >
          {t.count}
        </span>
      )}
    </button>
  );

  return (
    <div className="h-full flex flex-col page-enter">
      {/* Masthead — avatar + hero stats */}
      <header className="px-6 md:px-8 pt-4 pb-4 border-b border-[var(--color-hairline)] flex-shrink-0">
        <div className="flex items-start gap-4">
          <button
            type="button"
            onClick={() => navigate('/library')}
            className="ui-press h-9 w-9 mt-0.5 rounded-lg inline-flex items-center justify-center text-[var(--color-ash)] hover:text-[var(--color-bone)] hover:bg-black/[0.04] dark:hover:bg-white/[0.06] shrink-0"
            title="返回内容库"
          >
            <ArrowLeft className="w-4 h-4" strokeWidth={2} />
          </button>

          {isLocal ? (
            <div className="h-11 w-11 rounded-full bg-[var(--accent-grad)] flex items-center justify-center text-white shrink-0">
              <Inbox className="w-5 h-5" strokeWidth={2} />
            </div>
          ) : (
            <CreatorAvatar
              name={creator?.nickname}
              avatar={creator?.avatar}
              platform={creator?.platform}
              seed={creator?.uid}
              size={44}
              className="mt-0.5"
            />
          )}

          <div className="min-w-0 flex-1">
            <div className="flex items-center gap-2 min-w-0">
              <h1 className="text-[19px] font-bold text-[var(--color-bone)] truncate tracking-tight">
                {isLocal ? '本地素材' : (creator?.nickname ?? '创作者')}
              </h1>
              {!isLocal && creator && (
                <span className="shrink-0 text-[11px] text-[var(--color-smoke)]">{platformLabel(creator.platform)}</span>
              )}
              {homepageUrl && creator && (
                <button
                  type="button"
                  onClick={() => openCreatorHomepage(creator)}
                  className="ui-press shrink-0 p-1.5 rounded-md text-[var(--color-smoke)] hover:text-[var(--color-rust)] hover:bg-black/[0.04] dark:hover:bg-white/[0.06]"
                  title="打开博主主页"
                >
                  <ExternalLink className="w-3.5 h-3.5" strokeWidth={2} />
                </button>
              )}
            </div>

            {/* Hero stat row — 下载轨道 | 转写轨道 */}
            <div className="flex items-center gap-x-5 gap-y-1.5 mt-2 flex-wrap">
              <div className="flex items-baseline gap-1.5">
                <span className="numeral text-[22px] leading-none">{totalAssets}</span>
                <span className="text-[11px] text-[var(--color-smoke)]">收录</span>
              </div>
              <div className="flex items-baseline gap-1.5" title="已下载到本地（含已归档）">
                <span className="numeral text-[22px] leading-none">{downloadedCount}</span>
                <span className="text-[11px] text-[var(--color-smoke)]">已下载</span>
              </div>
              {notDownloadedCount > 0 && (
                <div className="flex items-baseline gap-1.5" title="已登记但视频尚未下载；点「继续下载」补齐">
                  <span className="numeral text-[22px] leading-none text-amber-600 dark:text-amber-400">
                    {notDownloadedCount}
                  </span>
                  <span className="text-[11px] text-[var(--color-smoke)]">未下载</span>
                </div>
              )}
              {typeof diskAssetCount === 'number' && diskAssetCount !== downloadedCount && (
                <div
                  className="flex items-baseline gap-1.5"
                  title="磁盘上实际扫描到的文件数；与「已下载」不一致，说明有文件被移动或删除"
                >
                  <span
                    className={cn(
                      'numeral text-[22px] leading-none',
                      diskAssetCount < downloadedCount && 'text-amber-600 dark:text-amber-400',
                    )}
                  >
                    {diskAssetCount}
                  </span>
                  <span className="text-[11px] text-[var(--color-smoke)]">本地文件</span>
                </div>
              )}

              <span className="self-center w-px h-5 bg-[var(--color-hairline-strong)]" aria-hidden />

              <div className="flex items-baseline gap-1.5">
                <span className="numeral text-[22px] leading-none text-[var(--color-rust)]">{completedCount}</span>
                <span className="text-[11px] text-[var(--color-smoke)]">已转写</span>
              </div>
              {pendingCount > 0 && (
                <div className="flex items-baseline gap-1.5">
                  <span className="numeral text-[22px] leading-none text-[var(--color-rust)]">{pendingCount}</span>
                  <span className="text-[11px] text-[var(--color-smoke)]">待转</span>
                </div>
              )}
              {failedCount > 0 && (
                <div className="flex items-baseline gap-1.5">
                  <span className="numeral text-[22px] leading-none text-[var(--color-iron)]">{failedCount}</span>
                  <span className="text-[11px] text-[var(--color-smoke)]">失败</span>
                </div>
              )}
              {starredCount > 0 && (
                <div className="flex items-baseline gap-1.5">
                  <span className="numeral text-[22px] leading-none">{starredCount}</span>
                  <span className="text-[11px] text-[var(--color-smoke)]">收藏</span>
                </div>
              )}
              {!isLocal && creator?.last_fetch_time && (
                <span className="text-[11px] text-[var(--color-smoke)] self-center">
                  {formatLastSync(creator.last_fetch_time)}同步
                </span>
              )}

              {/* Inline progress meter */}
              {totalAssets > 0 && (
                <div className="flex items-center gap-2 min-w-[140px] flex-1 max-w-[240px] self-center">
                  <div className="flex-1 h-2 rounded-full bg-black/[0.06] dark:bg-white/[0.07] overflow-hidden">
                    <div
                      className="ui-progress-bar h-full rounded-full"
                      style={{ width: `${pct}%`, background: 'var(--accent-grad)' }}
                    />
                  </div>
                  <span className="tabular-nums text-[12px] font-semibold text-[var(--color-bone)]">{pct}%</span>
                </div>
              )}
            </div>
          </div>

          {!isLocal && (
            <div className="flex items-center gap-1.5 shrink-0">
              {/* 下载轨道：有缺失就补齐，没有就检查更新 */}
              <button
                type="button"
                onClick={downloadMissing}
                disabled={syncing}
                className={cn(
                  'ui-press h-9 px-3.5 rounded-lg text-[13px] font-medium inline-flex items-center gap-1.5 disabled:opacity-50',
                  notDownloadedCount > 0
                    ? 'bg-[var(--color-rust)] text-white hover:brightness-110 shadow-sm shadow-[var(--color-rust)]/25'
                    : 'border border-[var(--color-hairline-strong)] text-[var(--color-bone)] hover:bg-black/[0.04] dark:hover:bg-white/[0.06]',
                )}
                title={
                  notDownloadedCount > 0
                    ? `补齐 ${notDownloadedCount} 个未下载视频（跳过已下载，不会重下）`
                    : '检查更新（增量，只拉新视频）'
                }
              >
                {notDownloadedCount > 0 ? (
                  <Download className={cn('w-3.5 h-3.5', syncing && 'ui-sync-spin-loop')} strokeWidth={2} />
                ) : (
                  <RefreshCw className={cn('w-3.5 h-3.5', syncing && 'ui-sync-spin-loop')} strokeWidth={2} />
                )}
                {notDownloadedCount > 0 ? `继续下载 ${notDownloadedCount}` : '检查更新'}
              </button>

              {/* 转写轨道：只处理本地已有视频 */}
              <button
                type="button"
                onClick={handleRetranscribeCreator}
                disabled={transcribing || transcribeableCount === 0}
                className="ui-press h-9 px-3 rounded-lg text-[13px] font-medium inline-flex items-center gap-1.5 border border-[var(--color-hairline-strong)] text-[var(--color-bone)] hover:bg-black/[0.04] dark:hover:bg-white/[0.06] disabled:opacity-40"
                title="把所有已下载但未完成的视频转写成文稿（不会重新下载）"
              >
                {transcribing ? (
                  <Loader2 className="w-3.5 h-3.5 animate-spin" />
                ) : (
                  <FileText className="w-3.5 h-3.5" strokeWidth={2} />
                )}
                {transcribeableCount > 0 ? `全部转写 ${transcribeableCount}` : '已全部转写'}
              </button>

              {/* 低频 / 危险操作收进更多 */}
              <div className="relative" ref={moreRef}>
                <button
                  type="button"
                  onClick={() => setMoreOpen((v) => !v)}
                  className="ui-press h-9 w-9 rounded-lg inline-flex items-center justify-center text-[var(--color-smoke)] hover:text-[var(--color-bone)] hover:bg-black/[0.04] dark:hover:bg-white/[0.06]"
                  title="更多操作"
                >
                  <MoreHorizontal className="w-4 h-4" />
                </button>
                {moreOpen && (
                  <div className="absolute right-0 top-full mt-1.5 w-52 rounded-xl border border-[var(--color-hairline)] bg-[var(--color-paper)] shadow-lg py-1 z-30">
                    <button
                      type="button"
                      disabled={reconciling}
                      onClick={() => {
                        setMoreOpen(false);
                        handleReconcile();
                      }}
                      className="w-full px-3.5 py-2.5 text-left text-[13px] text-[var(--color-bone)] hover:bg-black/[0.03] dark:hover:bg-white/[0.04] disabled:opacity-40"
                    >
                      {reconciling ? '正在对账…' : '对账本地文件…'}
                    </button>
                    <div className="my-1 border-t border-[var(--color-hairline)]" />
                    <button
                      type="button"
                      onClick={() => {
                        setMoreOpen(false);
                        handleSync('incremental');
                      }}
                      className="w-full px-3.5 py-2.5 text-left text-[13px] text-[var(--color-bone)] hover:bg-black/[0.03] dark:hover:bg-white/[0.04]"
                    >
                      检查更新（增量）
                    </button>
                    <button
                      type="button"
                      onClick={() => {
                        setMoreOpen(false);
                        handleSync('full');
                      }}
                      className="w-full px-3.5 py-2.5 text-left text-[13px] text-[var(--color-iron)] hover:bg-[rgba(239,68,68,0.08)]"
                    >
                      全量重拉…
                    </button>
                  </div>
                )}
              </div>
            </div>
          )}
        </div>
      </header>

      {/* DB 记录与本地文件的差额说明：让「数量对不上」变成一句人话 */}
      {!isLocal && typeof diskAssetCount === 'number' && diskAssetCount !== downloadedCount && (
        <div className="px-6 md:px-8 py-2 border-b border-[var(--color-hairline)] flex-shrink-0 flex items-start gap-2 bg-amber-500/[0.06] text-[12px] leading-5 text-amber-700 dark:text-amber-400">
          <AlertTriangle className="w-3.5 h-3.5 mt-0.5 shrink-0" strokeWidth={2} />
          <div className="min-w-0">
            {diskAssetCount < downloadedCount ? (
              <>
                数据库记录 <span className="font-semibold tabular-nums">{downloadedCount}</span> 个已下载，本地文件夹只找到{' '}
                <span className="font-semibold tabular-nums">{diskAssetCount}</span> 个。差额通常是已经移出或删除的文件。
                <button
                  type="button"
                  onClick={handleReconcile}
                  disabled={reconciling}
                  className="underline underline-offset-2 hover:text-[var(--color-rust)] disabled:opacity-50"
                >
                  {reconciling ? '正在对账…' : '先对账'}
                </button>
                （只会把状态改成真实情况，不动文件），需要重新下载再
                <button
                  type="button"
                  onClick={() => handleSync('full')}
                  className="underline underline-offset-2 hover:text-[var(--color-rust)]"
                >
                  全量重拉
                </button>
                。
              </>
            ) : (
              <>
                本地有 <span className="font-semibold tabular-nums">{diskAssetCount}</span> 个视频，数据库只登记了{' '}
                <span className="font-semibold tabular-nums">{downloadedCount}</span> 个。点
                <button
                  type="button"
                  onClick={handleReconcile}
                  disabled={reconciling}
                  className="underline underline-offset-2 hover:text-[var(--color-rust)] disabled:opacity-50"
                >
                  {reconciling ? '正在对账…' : '对账本地文件'}
                </button>
                可把多出的文件回填进库并纳入转写。
              </>
            )}
          </div>
        </div>
      )}

      {/* Tabs + bulk — single quiet bar */}
      <section className="px-6 md:px-8 py-2 border-b border-[var(--color-hairline)] flex-shrink-0 flex items-center justify-between gap-4 flex-wrap">
        <div className="flex flex-wrap items-center p-0.5 rounded-lg bg-black/[0.03] dark:bg-white/[0.04] gap-0.5">
          {downloadTabs.map(renderTab)}
          <span className="self-center w-px h-4 bg-[var(--color-hairline-strong)] mx-0.5" aria-hidden />
          {transcriptTabs.map(renderTab)}
          <span className="self-center w-px h-4 bg-[var(--color-hairline-strong)] mx-0.5" aria-hidden />
          {renderTab({ key: 'starred', label: '收藏', count: starredCount })}
        </div>

        <div className="flex items-center gap-1.5">
          {bulkMode ? (
            <>
              <span className="text-[12px] text-[var(--color-ash)] mr-1">
                已选 <span className="font-semibold text-[var(--color-rust)] tabular-nums">{selectedAssets.size}</span>
              </span>
              <button
                type="button"
                onClick={() => {
                  const visibleIds = filteredAssets.map((asset) => asset.asset_id);
                  const allVisibleSelected = visibleIds.every((id) => selectedAssets.has(id));
                  setSelectedAssets(allVisibleSelected ? new Set() : new Set(visibleIds));
                }}
                disabled={filteredAssets.length === 0}
                className="h-8 px-2.5 rounded-lg text-[12px] font-medium text-[var(--color-rust)] hover:bg-[rgba(0,113,227,0.08)] disabled:opacity-40"
              >
                {filteredAssets.every((asset) => selectedAssets.has(asset.asset_id)) ? '取消全选' : '全选当前'}
              </button>
              <button
                type="button"
                onClick={handleBulkExport}
                disabled={selectedAssets.size === 0}
                className="h-8 px-2.5 rounded-lg text-[12px] font-medium inline-flex items-center gap-1 text-[var(--color-ash)] hover:bg-black/[0.04] dark:hover:bg-white/[0.06] disabled:opacity-40"
              >
                <Download className="w-3.5 h-3.5" />
                导出
              </button>
              <button
                type="button"
                onClick={handleBulkMarkRead}
                disabled={selectedAssets.size === 0}
                className="h-8 px-2.5 rounded-lg text-[12px] font-medium inline-flex items-center gap-1 text-[var(--color-ash)] hover:bg-black/[0.04] dark:hover:bg-white/[0.06] disabled:opacity-40"
              >
                <Eye className="w-3.5 h-3.5" />
                已读
              </button>
              <button
                type="button"
                onClick={handleBulkMarkStar}
                disabled={selectedAssets.size === 0}
                className="h-8 px-2.5 rounded-lg text-[12px] font-medium inline-flex items-center gap-1 text-[var(--color-ash)] hover:bg-black/[0.04] dark:hover:bg-white/[0.06] disabled:opacity-40"
              >
                <Star className="w-3.5 h-3.5" />
                收藏
              </button>
              <button
                type="button"
                onClick={handleBulkDelete}
                disabled={selectedAssets.size === 0}
                className="h-8 px-2.5 rounded-lg text-[12px] font-medium inline-flex items-center gap-1 text-[var(--color-iron)] hover:bg-[rgba(239,68,68,0.08)] disabled:opacity-40"
              >
                <Trash2 className="w-3.5 h-3.5" />
                删除
              </button>
              <button
                type="button"
                onClick={() => {
                  setBulkMode(false);
                  setSelectedAssets(new Set());
                }}
                className="h-8 w-8 rounded-lg inline-flex items-center justify-center text-[var(--color-smoke)] hover:text-[var(--color-bone)]"
              >
                <X className="w-4 h-4" />
              </button>
            </>
          ) : (
            assets.length > 0 && (
              <button
                type="button"
                onClick={() => setBulkMode(true)}
                className="h-8 px-2.5 rounded-lg text-[12px] font-medium text-[var(--color-smoke)] hover:text-[var(--color-bone)] hover:bg-black/[0.04] dark:hover:bg-white/[0.06] transition-colors"
              >
                批量
              </button>
            )
          )}
        </div>
      </section>

      {/* ═══ LIST ═══════════════════════════════════════════════ */}
      <div className="flex-1 overflow-hidden">
        {loading ? (
          <div>
            {Array.from({ length: 8 }).map((_, i) => (
              <div key={i} className="h-[68px] border-b border-[var(--color-hairline-faint)] skeleton" />
            ))}
          </div>
        ) : filteredAssets.length === 0 ? (
          <div className="h-full min-h-64 flex items-center justify-center px-6">
            <div className="max-w-sm text-center rounded-2xl border border-[var(--color-hairline)] bg-[var(--color-paper)]/35 px-8 py-8">
              <div className="mx-auto mb-4 w-10 h-10 rounded-xl bg-black/[0.035] dark:bg-white/[0.05] flex items-center justify-center text-[var(--color-smoke)]">
                <Inbox className="w-5 h-5" strokeWidth={1.6} />
              </div>
              <div className="text-[15px] font-semibold text-[var(--color-bone)] mb-1.5">
                {tabFilter === 'all' ? '还没有素材' : '此筛选下暂无内容'}
              </div>
              <div className="text-[12px] leading-5 text-[var(--color-smoke)]">
                {isLocal ? '返回内容库，通过「本地上传」添加文件。' : '同步后，视频和文稿会统一显示在这里。'}
              </div>
              {!isLocal && tabFilter === 'all' && (
                <button
                  type="button"
                  onClick={() => handleSync('incremental')}
                  disabled={syncing}
                  className="ui-press mt-5 h-9 px-4 rounded-lg text-[12px] font-medium inline-flex items-center gap-1.5 bg-[var(--color-rust)] text-white disabled:opacity-50"
                >
                  <RefreshCw className={cn('w-3.5 h-3.5', syncing && 'ui-sync-spin-loop')} />
                  开始同步
                </button>
              )}
            </div>
          </div>
        ) : (
          <Virtuoso
            data={filteredAssets}
            className="h-full"
            itemContent={(_index, asset) => (
              <AssetListItem
                asset={asset}
                bulkMode={bulkMode}
                isSelected={selectedAssets.has(asset.asset_id)}
                onToggleSelect={toggleAssetSelection}
                onViewTranscript={handleViewTranscript}
                onToggleStar={handleToggleStar}
                onOpenMenu={setActionMenuAsset}
              />
            )}
          />
        )}
      </div>

      {actionMenuAsset && (
        <Suspense fallback={null}>
          <ActionMenuModal
            asset={actionMenuAsset}
            onClose={() => setActionMenuAsset(null)}
            onViewTranscript={handleViewTranscript}
            onToggleRead={handleToggleRead}
            onToggleStar={handleToggleStar}
            onExportTranscript={handleExportTranscript}
            onViewFile={handleViewFile}
            onBrowseFolder={handleBrowseFolder}
            onDeleteAsset={handleDeleteAsset}
            onRetranscribe={handleRetranscribeAsset}
          />
        </Suspense>
      )}

      {/* ═══ TRANSCRIPT READER ══════════════════════════════════ */}
      <AnimatePresence>
        {viewingAsset && (
          <Suspense fallback={<div className="fixed inset-0 z-50 bg-[var(--color-ink)] skeleton" />}>
            <TranscriptReader
              asset={viewingAsset}
              content={transcriptContent}
              loading={transcriptLoading}
              onClose={() => setViewingAsset(null)}
              onPrev={() => {
                if (viewingIndex > 0) {
                  setTranscriptContent('');
                  setTranscriptLoading(true);
                  handleViewTranscript(completedAssets[viewingIndex - 1]);
                }
              }}
              onNext={() => {
                if (viewingIndex >= 0 && viewingIndex < completedAssets.length - 1) {
                  setTranscriptContent('');
                  setTranscriptLoading(true);
                  handleViewTranscript(completedAssets[viewingIndex + 1]);
                }
              }}
              hasPrev={viewingIndex > 0}
              hasNext={viewingIndex >= 0 && viewingIndex < completedAssets.length - 1}
              onAssetUpdate={(updated) => {
                setAssets((prev: Asset[]) => prev.map((a: Asset) => (a.asset_id === updated.asset_id ? updated : a)));
              }}
            />
          </Suspense>
        )}
      </AnimatePresence>

      {folderBrowser.open && (
        <Suspense fallback={null}>
          <FolderBrowserModal
            isOpen={folderBrowser.open}
            assetTitle={folderBrowser.assetTitle}
            loading={folderBrowser.loading}
            data={folderBrowser.data}
            onClose={() => setFolderBrowser((prev) => ({ ...prev, open: false }))}
          />
        </Suspense>
      )}
    </div>
  );
}
