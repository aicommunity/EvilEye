import { useI18n } from '../../i18n';

type ArchiveSnapshot = {
  enabled: boolean;
  free_percent?: number;
  reserve_percent: number;
  target_days: number;
  checked_at?: number;
  mode: string;
  conflicts?: string[];
  days_to_reserve?: number;
  selected_bytes?: number;
  deleted_bytes?: number;
  cameras?: Record<string, { last_closed?: number }>;
  error?: string;
};

export function ArchiveStatus({ snapshot }: { snapshot: unknown }) {
  const { t, formatDateTime, localeTag } = useI18n();
  if (!snapshot || typeof snapshot !== 'object') return null;
  const data = snapshot as ArchiveSnapshot;
  const number = (value: number) => value.toLocaleString(localeTag, { maximumFractionDigits: 2 });
  const mode = data.mode === 'apply' ? 'runs.storageApply' : 'runs.storagePreview';
  const cameras = Object.entries(data.cameras ?? {});
  return (
    <section>
      <h3>{t('runs.archive')} · {t(data.enabled ? mode : 'runs.archivePaused')}</h3>
      {data.conflicts?.length ? <p role="alert">{t('runs.archiveConflict')} {data.conflicts.join(', ')}</p> : null}
      {data.error && <p role="alert">{data.error}</p>}
      {data.enabled && data.free_percent != null &&
        <p>{t('runs.archiveFree', { free: number(data.free_percent), reserve: data.reserve_percent })}.{' '}
          {data.days_to_reserve != null && t('runs.archiveForecast', { days: number(data.days_to_reserve) })}</p>}
      {data.enabled && !data.checked_at && <p>{t('runs.archivePending')}</p>}
      {data.checked_at && data.selected_bytes != null &&
        <p>{formatDateTime(new Date(data.checked_at * 1000))} · {t('runs.archiveTargets', {
          days: data.target_days, selected: number(data.selected_bytes / 1e9), deleted: number((data.deleted_bytes ?? 0) / 1e9),
        })}</p>}
      {cameras.length > 0 && <table>
        <thead><tr><th>{t('runs.archive')}</th><th>{t('runs.archiveLast')}</th></tr></thead>
        <tbody>{cameras.map(([name, camera]) => (
          <tr key={name}><td>{name}</td><td>{camera.last_closed ? formatDateTime(new Date(camera.last_closed * 1000)) : '—'}</td></tr>
        ))}</tbody>
      </table>}
    </section>
  );
}
