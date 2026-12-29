import { useEffect, useRef, useState } from 'react';
import * as Icons from 'lucide-react';
import { cn } from '../../../lib/utils';
import WindowModal from '../../../core/shell/WindowModal';
import type { FileManagerState } from '../hooks/useFileManager';
import { baseName } from '../utils';

/** Delete confirmation: recycle bin by default, "delete permanently" as an opt-in. */
export default function DeleteDialog({ fm }: { fm: FileManagerState }) {
  // Mounted per request so the permanent option always starts unchecked.
  return fm.deleteRequest ? <DeleteDialogBody fm={fm} paths={fm.deleteRequest} /> : null;
}

function DeleteDialogBody({ fm, paths }: { fm: FileManagerState; paths: string[] }) {
  const { isDark, tr, deleting, confirmDelete, cancelDelete } = fm;
  const [permanent, setPermanent] = useState(false);
  const [previousFocus] = useState(() => document.activeElement as HTMLElement | null);
  const label = paths.length === 1 ? `"${baseName(paths[0])}"` : tr.itemsCount(paths.length);

  const confirmRef = useRef<HTMLButtonElement>(null);

  useEffect(() => {
    // Not `autoFocus`: StrictMode replays this effect, and its cleanup would steal focus back.
    confirmRef.current?.focus();
    return () => {
      // Give the keyboard back to the file pane so Del / arrows keep working.
      const target = previousFocus?.isConnected && previousFocus !== document.body ? previousFocus : null;
      (target ?? document.querySelector<HTMLElement>('[data-testid="fm-root"]'))?.focus({ preventScroll: true });
    };
  }, [previousFocus]);

  return (
    <WindowModal open onClose={cancelDelete} title={tr.deleteTitle} maxWidth="sm">
      <div
        className="space-y-3 p-4 text-xs outline-none"
        data-testid="fm-delete-dialog"
        tabIndex={-1}
        onKeyDown={(e) => {
          if (e.key === 'Escape') cancelDelete();
        }}
      >
        <p className={cn('break-all font-medium', isDark ? 'text-slate-200' : 'text-slate-800')}>
          {permanent ? tr.deletePermanentBody(label) : tr.deleteToBinBody(label)}
        </p>
        {!permanent && <p className={isDark ? 'text-slate-400' : 'text-slate-500'}>{tr.deleteToBinNote}</p>}
        <label className="flex cursor-pointer items-center gap-2">
          <input
            type="checkbox"
            data-testid="fm-delete-permanent"
            checked={permanent}
            disabled={deleting}
            onChange={(e) => setPermanent(e.target.checked)}
            className="h-3.5 w-3.5 accent-red-600"
          />
          <span className={permanent ? (isDark ? 'text-red-300' : 'text-red-600') : undefined}>{tr.deletePermanentOption}</span>
        </label>
        <div className="flex justify-end gap-2">
          <button
            type="button"
            onClick={cancelDelete}
            disabled={deleting}
            className={cn('rounded-xl px-3 py-2 font-bold disabled:opacity-50', isDark ? 'bg-slate-800' : 'bg-slate-100')}
          >
            {tr.cancel}
          </button>
          <button
            type="button"
            ref={confirmRef}
            disabled={deleting}
            data-testid="fm-delete-confirm"
            onClick={() => void confirmDelete(permanent)}
            className={cn(
              'flex items-center gap-1.5 rounded-xl px-3 py-2 font-bold text-white disabled:opacity-50',
              permanent ? 'bg-red-600 hover:bg-red-500' : 'bg-blue-600 hover:bg-blue-500',
            )}
          >
            {deleting && <Icons.Loader className="h-3.5 w-3.5 animate-spin" />}
            {permanent ? tr.deletePermanentOption : tr.moveToBin}
          </button>
        </div>
      </div>
    </WindowModal>
  );
}
