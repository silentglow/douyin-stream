import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { useSettings } from '@/hooks/useSettings';
import { updateGlobalSettings } from '@/lib/api';
import { PreferenceSettingsSection } from './PreferenceSettingsSection';

vi.mock('@/lib/api', () => ({
  updateGlobalSettings: vi.fn(),
  getSchedules: vi.fn().mockResolvedValue([]),
}));

vi.mock('@/store/useStore', () => {
  const state = {
    settings: { global_settings: { pipeline_max_concurrent_tasks: 6 } },
    fetchSettings: vi.fn(),
  };
  return { useStore: (select: (store: typeof state) => unknown) => select(state) };
});

function Preferences() {
  const settings = useSettings();
  return <PreferenceSettingsSection {...settings} />;
}

describe('流水线并发设置', () => {
  it('读取已存值和默认值，按范围提供选项，保存时只更新选中字段', async () => {
    const save = vi.mocked(updateGlobalSettings).mockResolvedValueOnce({});
    render(<Preferences />);
    const tasks = screen.getByRole('combobox', { name: '同时运行的流水线任务数' });
    const downloads = screen.getByRole('combobox', { name: '每个任务的下载并发数' });
    const transcripts = screen.getByRole('combobox', { name: '每个任务的转写并发数' });
    expect(tasks).toHaveValue('6');
    expect(downloads).toHaveValue('3');
    expect(transcripts).toHaveValue('2');
    expect(tasks.querySelectorAll('option')).toHaveLength(16);
    expect(downloads.querySelectorAll('option')).toHaveLength(8);
    expect(transcripts.querySelectorAll('option')).toHaveLength(8);
    fireEvent.change(downloads, { target: { value: '8' } });
    expect(save).toHaveBeenCalledWith({ pipeline_download_concurrency: 8 });
    expect(tasks).toBeDisabled();
    await waitFor(() => expect(downloads).toHaveValue('8'));
    expect(tasks).toBeEnabled();
    save.mockRejectedValueOnce(new Error('保存失败'));
    fireEvent.change(transcripts, { target: { value: '5' } });
    await waitFor(() => expect(transcripts).toBeEnabled());
    expect(transcripts).toHaveValue('2');
    expect(downloads).toHaveValue('8');
  });
});
