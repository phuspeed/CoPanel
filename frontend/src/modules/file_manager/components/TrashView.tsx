import { readFileJson } from '../requests';
import { useCallback, useEffect, useRef, useState } from 'react';
import * as Icons from 'lucide-react';
import { cn } from '../../../lib/utils';
import WindowModal from '../../../core/shell/WindowModal';
import { toast } from '../../../core/platform';
import { postJson, type FileManagerState } from '../hooks/useFileManager';
import type { TrashItem } from '../types';
import { apiErrorMessage, formatDate, formatSize, getAuthHeader } from '../utils';

interface Restored {
  path: string;
  renamed: boolean;
  changed_dirs: string[];
}

interface Failed {
  detail: string;
}

/** Recycle bin pane: replaces the file list while open. */
export default function TrashView({ fm }: { fm: FileManagerState }) {
  const { isDark, tr, closeTrash, afterRestore } = fm;
  const [items, setItems] = useState<TrashItem[] | null>(null);
  const [retentionDays, setRetentionDays] = useState(30);
  const [error, setError] = useState<string | null>(null);
  const [selected, setSelected] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);
  /** Pending permanent delete; `ids: null` empties the bin. */
  const [confirm, setConfirm] = useState<{ ids: string[] | null; message: string } | null>(null);
  const loadGen = useRef(0);

  const load = useCallback(async () => {
    const gen = ++loadGen.current;
    try {
      const res = await fetch('/api/file_manager/trash', { headers: getAuthHeader() });
      const data = await readFileJson(res);
      if (!res.ok) throw new Error(apiErrorMessage(data, `Request failed (${res.status})`));
      if (gen !== loadGen.current) return;
      const next: TrashItem[] = data.items || [];
      setItems(next);
      setRetentionDays(data.retention_days || 30);
      setSelected((prev) => prev.filter((id) => next.some((i) => i.id === id)));
      setError(null);
    } catch (err) {
      if (gen !== loadGen.current) return;
      setItems([]);
      setSelected([]);
      setError(err instanceof Error ? err.message : String(err));
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const reportFailures = (failed: Failed[] | undefined) => {
    if (failed?.length) {
      toast(tr.failedCount(failed.length), { level: 'error', body: failed[0].detail, module: 'file_manager' });
    }
  };

  const run = async (action: () => Promise<void>) => {
    if (busy) return;
    setBusy(true);
    try {
      await action();
    } catch (err) {
      toast(tr.actionFailed, { level: 'error', body: err instanceof Error ? err.message : String(err), module: 'file_manager' });
    } finally {
      await load();
      setBusy(false);
    }
  };

  const restore = (ids: string[]) =>
    run(async () => {
      const data = await postJson('/api/file_manager/trash/restore', { ids });
      const done = (data.restored as Restored[] | undefined) ?? [];
      afterRestore(done.flatMap((r) => r.changed_dirs));
      const renamed = done.filter((r) => r.renamed);
      toast(tr.restoredCount(done.length), {
        level: 'success',
        body: renamed.length ? renamed.map((r) => tr.restoredAs(r.path)).join('\n') : done.length === 1 ? done[0].path : undefined,
        module: 'file_manager',
      });
      reportFailures(data.failed as Failed[] | undefined);
    });

  const destroy = (ids: string[] | null) => {
    setConfirm(null);
    void run(async () => {
      const data = ids
        ? await postJson('/api/file_manager/trash/delete', { ids })
        : await postJson('/api/file_manager/trash/empty', {});
      const done = (data.deleted as string[] | undefined) ?? [];
      toast(tr.deletedForeverCount(done.length), { level: 'success', module: 'file_manager' });
      reportFailures(data.failed as Failed[] | undefined);
    });
  };

  const list = items ?? [];
  const allSelected = list.length > 0 && selected.length === list.length;
  const askDelete = (targets: TrashItem[]) =>
    setConfirm({
      ids: targets.map((t) => t.id),
      message: tr.deletePermanentBody(targets.length === 1 ? `"${targets[0].name}"` : tr.itemsCount(targets.length)),
    });

  const btn = cn(
    'flex h-8 shrink-0 items-center gap-1.5 rounded-lg px-2.5 text-xs font-semibold transition disabled:cursor-not-allowed disabled:opacity-35',
    isDark ? 'text-slate-200 hover:bg-slate-800' : 'text-slate-700 hover:bg-slate-100',
  );
  const dangerBtn = cn(btn, isDark ? 'text-red-300 hover:bg-red-950/40' : 'text-red-600 hover:bg-red-50');
  const columns = 'grid grid-cols-[1.25rem_minmax(0,1fr)_4.5rem] items-center gap-3 px-3 lg:grid-cols-[1.25rem_minmax(0,1fr)_minmax(0,1.6fr)_11rem_4.5rem]';
  const muted = 'text-slate-500';

  return (
    <div
      data-testid="fm-trash"
      className={cn('flex min-h-0 flex-1 flex-col overflow-hidden', isDark ? 'bg-slate-950/20' : 'bg-white')}
      onDragOver={(e) => e.preventDefault()}
      onDrop={(e) => e.preventDefault()}
    >
      <div className={cn('flex flex-wrap items-center gap-2 border-b px-3 py-2', isDark ? 'border-slate-800 bg-slate-900/60' : 'border-slate-200 bg-slate-50/80')}>
        <button type="button" className={btn} onClick={closeTrash} data-testid="fm-trash-back">
          <Icons.ArrowLeft className="h-4 w-4" />
          {tr.binBack}
        </button>
        <div className="mr-auto min-w-0">
          <h2 className="truncate text-sm font-bold">{tr.recycleBin}</h2>
          <p className={cn('text-[0.625rem]', muted)}>{tr.binRetention(retentionDays)}</p>
        </div>
        <button type="button" className={btn} disabled={busy || !selected.length} onClick={() => void restore(selected)} data-testid="fm-trash-restore-selected">
          <Icons.RotateCcw className="h-4 w-4" />
          {tr.binRestore}
        </button>
        <button
          type="button"
          className={dangerBtn}
          disabled={busy || !selected.length}
          onClick={() => askDelete(list.filter((i) => selected.includes(i.id)))}
          data-testid="fm-trash-delete-selected"
        >
          <Icons.Trash2 className="h-4 w-4" />
          {tr.deletePermanentOption}
        </button>
        <button
          type="button"
          className={dangerBtn}
          disabled={busy || !list.length}
          onClick={() => setConfirm({ ids: null, message: tr.binEmptyConfirm(list.length) })}
          data-testid="fm-trash-empty"
        >
          <Icons.Eraser className="h-4 w-4" />
          {tr.binEmptyAction}
        </button>
        <button type="button" className={btn} disabled={busy} onClick={() => void load()} title={tr.refresh} aria-label={tr.refresh} data-testid="fm-trash-refresh">
          <Icons.RefreshCw className={cn('h-4 w-4', busy && 'animate-spin')} />
        </button>
      </div>

      {error && (
        <div className="m-3 flex gap-2 rounded-xl border border-red-500/30 bg-red-950/20 p-3 text-xs text-red-400">
          <Icons.AlertCircle className="h-4 w-4 shrink-0" />
          {tr.binLoadFailed}: {error}
        </div>
      )}

      <div className="min-h-0 flex-1 overflow-auto">
        {items === null ? (
          <div className="flex h-full min-h-[200px] items-center justify-center gap-2 text-xs text-slate-500">
            <Icons.Loader className="h-5 w-5 animate-spin text-sky-500" />
            {tr.loading}
          </div>
        ) : list.length === 0 ? (
          !error && (
            <div className={cn('flex h-full min-h-[220px] flex-col items-center justify-center gap-2 text-xs', muted)}>
              <Icons.Trash2 className="h-10 w-10 opacity-40" />
              {tr.binEmpty}
            </div>
          )
        ) : (
          <>
            <div className={cn(columns, 'sticky top-0 z-10 border-b py-1.5 text-[0.625rem] font-bold uppercase tracking-wider', muted, isDark ? 'border-slate-800 bg-slate-900' : 'border-slate-200 bg-white')}>
              <input
                type="checkbox"
                aria-label={tr.selectAllTitle}
                checked={allSelected}
                onChange={() => setSelected(allSelected ? [] : list.map((i) => i.id))}
                data-testid="fm-trash-select-all"
              />
              <span>{tr.name}</span>
              <span className="hidden lg:block">{tr.binOriginalPath}</span>
              <span className="hidden lg:block">{tr.binDeletedAt}</span>
              <span className="text-right">{tr.actions}</span>
            </div>
            {list.map((item) => {
              const checked = selected.includes(item.id);
              const Icon = item.is_symlink ? Icons.Link2 : item.is_dir ? Icons.Folder : Icons.File;
              return (
                <div
                  key={item.id}
                  data-testid="fm-trash-row"
                  className={cn(
                    columns,
                    'border-b py-2 text-xs',
                    isDark ? 'border-slate-800/70 hover:bg-slate-900/60' : 'border-slate-100 hover:bg-slate-50',
                    checked && (isDark ? 'bg-sky-950/30' : 'bg-blue-50/70'),
                  )}
                >
                  <input
                    type="checkbox"
                    aria-label={item.name}
                    checked={checked}
                    onChange={() => setSelected((prev) => (checked ? prev.filter((id) => id !== item.id) : [...prev, item.id]))}
                  />
                  <div className="min-w-0">
                    <div className="flex items-center gap-2">
                      <Icon className={cn('h-4 w-4 shrink-0', item.is_dir ? 'text-sky-400' : 'text-slate-400')} />
                      <span className="truncate font-medium" title={item.name}>{item.name}</span>
                      {item.size !== null && <span className={cn('shrink-0 text-[0.625rem]', muted)}>{formatSize(item.size)}</span>}
                    </div>
                    <div className={cn('mt-0.5 break-all font-mono text-[0.625rem] lg:hidden', muted)}>
                      {item.original_path}
                      <div className="font-sans">{tr.binDeletedAt}: {formatDate(item.deleted_at)}</div>
                    </div>
                  </div>
                  <span className={cn('hidden break-all font-mono text-[0.6875rem] lg:block', muted)} data-testid="fm-trash-path">
                    {item.original_path}
                  </span>
                  <span className={cn('hidden lg:block', muted)}>{formatDate(item.deleted_at)}</span>
                  <span className="flex justify-end gap-1">
                    <button type="button" className={cn(btn, '!px-2')} disabled={busy} onClick={() => void restore([item.id])} title={tr.binRestore} aria-label={`${tr.binRestore} ${item.name}`} data-testid="fm-trash-restore">
                      <Icons.RotateCcw className="h-3.5 w-3.5" />
                    </button>
                    <button type="button" className={cn(dangerBtn, '!px-2')} disabled={busy} onClick={() => askDelete([item])} title={tr.deletePermanentOption} aria-label={`${tr.deletePermanentOption} ${item.name}`} data-testid="fm-trash-delete">
                      <Icons.X className="h-3.5 w-3.5" />
                    </button>
                  </span>
                </div>
              );
            })}
          </>
        )}
      </div>

      <footer className={cn('shrink-0 border-t px-3 py-1 text-[0.625rem]', muted, isDark ? 'border-slate-800 bg-slate-900/80' : 'border-slate-200 bg-slate-50')}>
        {tr.statusItems(list.length)}
      </footer>

      <WindowModal open={!!confirm} onClose={() => setConfirm(null)} title={tr.deleteTitle} maxWidth="sm">
        <div
          className="space-y-3 p-4 text-xs outline-none"
          data-testid="fm-trash-confirm"
          tabIndex={-1}
          onKeyDown={(e) => {
            if (e.key === 'Escape') setConfirm(null);
          }}
        >
          <p className="break-all font-medium">{confirm?.message}</p>
          <div className="flex justify-end gap-2">
            <button type="button" autoFocus onClick={() => setConfirm(null)} className={cn('rounded-xl px-3 py-2 font-bold', isDark ? 'bg-slate-800' : 'bg-slate-100')}>
              {tr.cancel}
            </button>
            <button type="button" onClick={() => confirm && destroy(confirm.ids)} data-testid="fm-trash-confirm-delete" className="rounded-xl bg-red-600 px-3 py-2 font-bold text-white hover:bg-red-500">
              {tr.deletePermanentOption}
            </button>
          </div>
        </div>
      </WindowModal>
    </div>
  );
}
