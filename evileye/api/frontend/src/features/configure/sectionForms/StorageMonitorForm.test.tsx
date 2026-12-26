import { expect, test } from 'vitest';
import { storageFormValues } from './StorageMonitorForm';

test('normalizes legacy storage fields without enabling deletion', () => {
  const values = storageFormValues({ check_interval_sec: 900, min_free_space_pct: 10, retention_days: 30, max_size_gb: 200 });
  expect(values).toEqual({ mode: 'preview', enabled: true, min_free_space_percent: 10, check_interval_seconds: 900,
    retention_days: { streaming_video: 30 } });
});

test('preserves independent retention fields and explicit operator setting', () => {
  const values = storageFormValues({ enabled: false, retention_days: { event_videos: 3, object_images: 180 },
    required_mount: '/media/data', max_files_per_cycle: 100 });
  expect(values.retention_days).toEqual({ event_videos: 3, object_images: 180, streaming_video: 30 });
  expect(values.required_mount).toEqual('/media/data');
  expect(values.enabled).toBe(false);
  expect(values.max_files_per_cycle).toEqual(100);
});
