import { useEffect, useState } from 'react';
import { ApiError, journalsApi } from '../../api';
import { Button } from '../../components/ui';
import { useToast } from '../../components/ui/Toast';
import { useAuth } from '../../auth/AuthContext';
import { useI18n } from '../../i18n';

type HistoryProps = { configName?: string; readOnly?: boolean; onRestored?: () => void };

export function ConfigHistoryPanel({ configName, readOnly, onRestored }: HistoryProps) {
  const { hasPermission } = useAuth();
  const { showError, showSuccess } = useToast();
  const { t, formatDateTime } = useI18n();
  const [items, setItems] = useState<Record<string, unknown>[]>([]);
  const [msg, setMsg] = useState<string | null>(null);
  const [selected, setSelected] = useState<number[]>([]);
  const [compare, setCompare] = useState<{
    left: string;
    right: string;
    differences: unknown;
    jobA: number;
    jobB: number;
  } | null>(null);
  const canRestore = !readOnly && hasPermission('history:edit');
  const [revision, setRevision] = useState<string | null>(null);
  const [refresh, setRefresh] = useState(0);
  const [restoring, setRestoring] = useState(false);

  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    setRevision(null);
    setItems([]);
    setSelected([]);
    setCompare(null);
    setMsg(null);
    void journalsApi.configHistory(30, { signal }).then((h) => {
      if (signal.aborted) return;
      if (!h.available) {
        setMsg(h.message ?? '');
        return;
      }
      setItems(h.items);
    }).catch((e) => {
      if (!signal.aborted) setMsg(e.message);
    });
    if (configName && canRestore) {
      void journalsApi.historyRevision(configName, { signal }).then((r) => {
        if (!signal.aborted) setRevision(r.revision || null);
      }).catch((e) => {
        if (!signal.aborted) setMsg(e.message);
      });
    }
    return () => controller.abort();
  }, [configName, canRestore, refresh]);

  const restore = async (jobId: number) => {
    if (!canRestore || !configName || !revision || restoring) return;
    if (!window.confirm(t('configure.history.confirmRestore', { name: configName, job: String(jobId) }))) return;
    setRestoring(true);
    try {
      const result = await journalsApi.restoreHistory(jobId, configName, revision);
      if (!result.success || !result.revision) throw new Error(t('configure.history.unconfirmed'));
      setRevision(result.revision);
      showSuccess(t('configure.history.restored', { name: configName }));
      onRestored?.();
    } catch (e) {
      // The write may have succeeded even if its response was lost. Require
      // an explicit refresh before another attempt. Never silently retry.
      setRevision(null);
      const message = e instanceof ApiError && e.status === 409
        ? t('configure.history.conflict')
        : e instanceof Error ? e.message : t('configure.history.unconfirmed');
      setMsg(message);
      showError(message);
    } finally {
      setRestoring(false);
    }
  };

  const toggle = (jobId: number) => {
    setSelected((prev) => {
      if (prev.includes(jobId)) return prev.filter((x) => x !== jobId);
      if (prev.length >= 2) return [prev[1], jobId];
      return [...prev, jobId];
    });
  };

  return (
    <div>
      {msg !== null ? <p className="empty">{msg || t('configure.history.unavailable')}</p> : null}
      <div className="toolbar">
        <Button
          size="sm"
          variant="outline"
          disabled={selected.length !== 2}
          onClick={() =>
            void journalsApi
              .compareHistory(selected[0], selected[1])
              .then((r) => {
                if (r.error) {
                  showError(String(r.error));
                  return;
                }
                setCompare({
                  jobA: selected[0],
                  jobB: selected[1],
                  left: JSON.stringify(r.left ?? {}, null, 2),
                  right: JSON.stringify(r.right ?? {}, null, 2),
                  differences: r.differences ?? [],
                });
              })
              .catch((e) => showError(e.message))
          }
        >
          {t('configure.history.compare')}
        </Button>
        <Button size="sm" variant="outline" disabled={restoring} onClick={() => setRefresh((n) => n + 1)}>
          {t('configure.history.refresh')}
        </Button>
        {compare ? (
          <Button size="sm" variant="outline" onClick={() => setCompare(null)}>
            {t('configure.history.hideDiff')}
          </Button>
        ) : null}
      </div>
      {compare ? (
        <div>
          <p className="hint">
            Job #{compare.jobA} vs #{compare.jobB} · differences:{' '}
            {Array.isArray(compare.differences) ? compare.differences.length : '—'}
          </p>
          <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 12 }}>
            <pre className="log-view-pre" style={{ maxHeight: 320, overflow: 'auto' }}>
              {compare.left}
            </pre>
            <pre className="log-view-pre" style={{ maxHeight: 320, overflow: 'auto' }}>
              {compare.right}
            </pre>
          </div>
          <details style={{ marginTop: 8 }}>
            <summary>{t('configure.history.diffList')}</summary>
            <pre className="log-view-pre" style={{ maxHeight: 160, overflow: 'auto' }}>
              {JSON.stringify(compare.differences, null, 2)}
            </pre>
          </details>
        </div>
      ) : null}
      <table className="journal-table">
        <thead>
          <tr>
            <th />
            <th>{t('configure.history.colJob')}</th>
            <th>{t('configure.history.colConfig')}</th>
            <th>{t('configure.history.colStatus')}</th>
            <th>{t('configure.history.colCreated')}</th>
            <th />
          </tr>
        </thead>
        <tbody>
          {items.map((item, i) => {
            const jobId = Number(item.job_id);
            return (
              <tr key={i}>
                <td>
                  <input
                    type="checkbox"
                    checked={selected.includes(jobId)}
                    onChange={() => toggle(jobId)}
                    disabled={!Number.isFinite(jobId)}
                  />
                </td>
                <td>{String(item.job_id ?? '—')}</td>
                <td>{String(item.configuration_id ?? '—')}</td>
                <td>{String(item.status ?? '—')}</td>
                <td>{formatDateTime(item.creation_time as string | number | null | undefined)}</td>
                <td>
                  {canRestore && configName && Number.isFinite(jobId) ? (
                    <Button
                      size="sm"
                      variant="outline"
                      disabled={!revision || restoring}
                      onClick={() => void restore(jobId)}
                    >
                      {t('configure.history.restore')}
                    </Button>
                  ) : null}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}
