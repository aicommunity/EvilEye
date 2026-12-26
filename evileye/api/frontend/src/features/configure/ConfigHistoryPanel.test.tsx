import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ConfigHistoryPanel } from './ConfigHistoryPanel';

const toast = vi.hoisted(() => ({ showError: vi.fn(), showSuccess: vi.fn() }));
vi.mock('../../auth/AuthContext', () => ({ useAuth: () => ({ hasPermission: () => true }) }));
vi.mock('../../components/ui/Toast', () => ({ useToast: () => toast }));
vi.mock('../../i18n', () => ({ useI18n: () => ({ t: (key: string) => key, formatDateTime: String }) }));

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  vi.clearAllMocks();
});

function setup(status: number) {
  const revisions = ['a'.repeat(64), 'b'.repeat(64)];
  const posts: URL[] = [];
  const onRestored = vi.fn();
  vi.spyOn(window, 'confirm').mockReturnValue(true);
  vi.stubGlobal('fetch', vi.fn(async (path: string, opts: RequestInit) => {
    const url = new URL(path, 'http://localhost');
    if (url.pathname.endsWith('/revision')) {
      expect(opts.cache).toBe('no-store');
      expect(url.searchParams.get('target_name')).toBe('Зал 1.json');
      return Response.json({ revision: revisions.shift() });
    }
    if (opts.method === 'POST') {
      posts.push(url);
      return Response.json({ success: status === 200, revision: 'c'.repeat(64) }, { status });
    }
    return Response.json({ available: true, items: [{ job_id: 4 }] });
  }));
  render(<ConfigHistoryPanel configName="Зал 1.json" onRestored={onRestored} />);
  return { posts, onRestored };
}

describe('history restore', () => {
  it('uses the preview revision and signals only a confirmed restore', async () => {
    const { posts, onRestored } = setup(200);
    const button = await screen.findByText('configure.history.restore') as HTMLButtonElement;
    await waitFor(() => expect(button.disabled).toBe(false));
    fireEvent.click(button);
    await waitFor(() => expect(onRestored).toHaveBeenCalledOnce());
    expect(posts[0].searchParams.get('expected_revision')).toBe('a'.repeat(64));
    expect(posts[0].searchParams.get('target_name')).toBe('Зал 1.json');
    expect(toast.showSuccess).toHaveBeenCalledOnce();
  });

  it('blocks stale writes until the user refreshes and never retries on its own', async () => {
    const { posts, onRestored } = setup(409);
    const button = await screen.findByText('configure.history.restore') as HTMLButtonElement;
    await waitFor(() => expect(button.disabled).toBe(false));
    fireEvent.click(button);
    await screen.findByText('configure.history.conflict');
    expect(button.disabled).toBe(true);
    expect(posts).toHaveLength(1);
    expect(onRestored).not.toHaveBeenCalled();
    expect(toast.showSuccess).not.toHaveBeenCalled();
    fireEvent.click(screen.getByText('configure.history.refresh'));
    const refreshed = await screen.findByText('configure.history.restore') as HTMLButtonElement;
    await waitFor(() => expect(refreshed.disabled).toBe(false));
    fireEvent.click(refreshed);
    await waitFor(() => expect(posts).toHaveLength(2));
    expect(posts[1].searchParams.get('expected_revision')).toBe('b'.repeat(64));
  });
});
