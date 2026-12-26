import { useEffect, useState } from 'react';
import { Button } from '../../../components/ui';
import { useI18n } from '../../../i18n';
import { FormActions, FormField, FormGrid } from '../formLayout';

type Settings = Record<string, unknown> & {
  retention_days: Record<string, unknown>;
};

export function storageFormValues(data: unknown): Settings {
  const values = { ...(data as Record<string, unknown> ?? {}) };
  const days = values.retention_days;
  const retention = typeof days === 'number' ? { streaming_video: days } : { ...(days as Record<string, unknown>) };
  const interval = values.check_interval_seconds ?? values.check_interval_sec ?? 300;
  const reserve = values.min_free_space_percent ?? values.min_free_space_pct ?? 10;
  delete values.check_interval_sec;
  delete values.min_free_space_pct;
  delete values.max_size_gb;
  delete values.max_dir_size_gb;
  return {
    ...values, enabled: values.enabled ?? true, mode: values.mode === 'apply' ? 'apply' : 'preview',
    check_interval_seconds: interval, min_free_space_percent: reserve,
    retention_days: { streaming_video: 30, ...retention },
  };
}

export function StorageMonitorForm({ data, readOnly, onSave, onChange }: {
  data: unknown;
  readOnly: boolean;
  onSave: (data: unknown) => Promise<void>;
  onChange?: (data: unknown) => void;
}) {
  const { t } = useI18n();
  const [values, setValues] = useState(() => storageFormValues(data));
  useEffect(() => setValues(storageFormValues(data)), [data]);
  function update(patch: Partial<Settings>) {
    const next = { ...values, ...patch };
    setValues(next);
    onChange?.(next);
  }
  const numbers = [
    ['streaming_video', 'days', 1, 36500, 1],
    ['min_free_space_percent', 'reserve', 0, 99.99, 0.01],
    ['check_interval_seconds', 'interval', 1, undefined, 1],
  ] as const;
  return (
    <form onSubmit={event => { event.preventDefault(); if (!readOnly) void onSave(values); }}>
      <p className="hint">{t('runs.storagePolicy')}</p>
      <FormGrid>
        <FormField label={t('runs.storageMonitor')}>
          <input type="checkbox" checked={Boolean(values.enabled)} disabled={readOnly}
            onChange={event => update({ enabled: event.target.checked })} />
        </FormField>
        <FormField label={t('runs.storageMode')}>
          <select value={String(values.mode)} disabled={readOnly} onChange={event => update({ mode: event.target.value })}>
            <option value="preview">{t('runs.storagePreview')}</option>
            <option value="apply">{t('runs.storageApply')}</option>
          </select>
        </FormField>
        {numbers.map(([key, label, min, max, step]) => (
          <FormField label={t('runs.storage_' + label)} key={key}>
            <input type="number" step={step} min={min} max={max} required disabled={readOnly}
              value={String((key === 'streaming_video' ? values.retention_days[key] : values[key]) ?? '')}
              onChange={event => {
                const value = event.target.value === '' ? null : Number(event.target.value);
                update(key === 'streaming_video'
                  ? { retention_days: { ...values.retention_days, streaming_video: value } }
                  : { [key]: value });
              }} />
          </FormField>
        ))}
        <FormField label={t('runs.storageMount')}>
          <input value={String(values.required_mount ?? '')} disabled={readOnly}
            onChange={event => update({ required_mount: event.target.value })} />
        </FormField>
      </FormGrid>
      {values.mode === 'apply' && <p role="alert">{t('runs.storageWarning')}</p>}
      {!readOnly && <FormActions><Button variant="primary" type="submit">{t('configure.forms.save')}</Button></FormActions>}
    </form>
  );
}
