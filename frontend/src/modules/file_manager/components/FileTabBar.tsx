import { useEffect, useRef, useState } from 'react';
import * as Icons from 'lucide-react';
import { cn } from '../../../lib/utils';
import type { FileManagerState } from '../hooks/useFileManager';

/** Tab strip above the File Manager address row. */
export default function FileTabBar({ fm }: { fm: FileManagerState }) {
  const { isDark, tr, tabs, activeTabId } = fm;
  const [menu, setMenu] = useState<{ x: number; y: number; id: string } | null>(null);
  const activeRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    activeRef.current?.scrollIntoView({ block: 'nearest', inline: 'nearest' });
  }, [activeTabId, tabs.length]);

  useEffect(() => {
    if (!menu) return;
    const close = () => setMenu(null);
    window.addEventListener('mousedown', close);
    window.addEventListener('resize', close);
    return () => {
      window.removeEventListener('mousedown', close);
      window.removeEventListener('resize', close);
    };
  }, [menu]);

  const canClose = tabs.length > 1;

  return (
    <div
      role="tablist"
      aria-label={tr.tabsLabel}
      data-testid="fm-tabs"
      className={cn(
        'flex shrink-0 items-end gap-0.5 overflow-x-auto border-b px-1.5 pt-1',
        isDark ? 'border-slate-800 bg-slate-950/60' : 'border-slate-200 bg-slate-100/80',
      )}
    >
      {tabs.map((tab) => {
        const active = tab.id === activeTabId;
        return (
          <div
            key={tab.id}
            ref={active ? activeRef : undefined}
            role="tab"
            aria-selected={active}
            tabIndex={active ? 0 : -1}
            data-testid="fm-tab"
            data-active={active ? '1' : '0'}
            title={tab.path || '/'}
            onClick={() => fm.switchTab(tab.id)}
            onKeyDown={(e) => {
              if (e.key === 'Enter' || e.key === ' ') {
                e.preventDefault();
                fm.switchTab(tab.id);
              }
            }}
            onAuxClick={(e) => {
              if (e.button === 1 && canClose) {
                e.preventDefault();
                fm.closeTab(tab.id);
              }
            }}
            onMouseDown={(e) => {
              if (e.button === 1) e.preventDefault();
            }}
            onContextMenu={(e) => {
              e.preventDefault();
              e.stopPropagation();
              setMenu({ x: e.clientX, y: e.clientY, id: tab.id });
            }}
            className={cn(
              'group flex h-8 max-w-[180px] min-w-[88px] shrink-0 cursor-default items-center gap-1.5 rounded-t-lg border border-b-0 px-2.5 text-xs transition-colors',
              active
                ? isDark
                  ? 'border-slate-700 bg-slate-900 font-semibold text-slate-100'
                  : 'border-slate-200 bg-white font-semibold text-slate-900 shadow-[0_-1px_0_rgba(37,99,235,0.35)_inset]'
                : isDark
                  ? 'border-transparent text-slate-400 hover:bg-slate-800/70 hover:text-slate-200'
                  : 'border-transparent text-slate-500 hover:bg-white/70 hover:text-slate-800',
            )}
          >
            <Icons.Folder className={cn('h-3.5 w-3.5 shrink-0', active ? (isDark ? 'text-sky-400' : 'text-blue-500') : 'opacity-60')} />
            <span className="min-w-0 flex-1 truncate">{tab.label}</span>
            {canClose && (
              <button
                type="button"
                aria-label={tr.closeTab}
                title={tr.closeTab}
                data-testid="fm-tab-close"
                onClick={(e) => {
                  e.stopPropagation();
                  fm.closeTab(tab.id);
                }}
                className={cn(
                  'flex h-4 w-4 shrink-0 items-center justify-center rounded opacity-0 transition group-hover:opacity-70 hover:!opacity-100',
                  active && 'opacity-60',
                  isDark ? 'hover:bg-slate-700' : 'hover:bg-slate-200',
                )}
              >
                <Icons.X className="h-3 w-3" />
              </button>
            )}
          </div>
        );
      })}
      <button
        type="button"
        aria-label={tr.newTab}
        title={tr.newTab}
        data-testid="fm-tab-new"
        onClick={() => fm.openTab()}
        className={cn(
          'mb-0.5 ml-0.5 flex h-7 w-7 shrink-0 items-center justify-center rounded-lg transition',
          isDark ? 'text-slate-400 hover:bg-slate-800 hover:text-slate-100' : 'text-slate-500 hover:bg-white hover:text-slate-800',
        )}
      >
        <Icons.Plus className="h-4 w-4" />
      </button>

      {menu && (
        <div
          role="menu"
          data-testid="fm-tab-menu"
          className={cn(
            'fixed z-[61] min-w-[180px] rounded-xl border py-1 shadow-2xl',
            isDark ? 'border-slate-700 bg-slate-900' : 'border-slate-200 bg-white',
          )}
          style={{ left: menu.x, top: menu.y }}
          onMouseDown={(e) => e.stopPropagation()}
        >
          <button
            type="button"
            role="menuitem"
            className={cn('flex w-full items-center gap-2 px-3 py-1.5 text-left text-xs', isDark ? 'text-slate-200 hover:bg-slate-800' : 'text-slate-700 hover:bg-slate-100')}
            onClick={() => {
              const tab = tabs.find((t) => t.id === menu.id);
              setMenu(null);
              fm.openTab(tab?.path);
            }}
          >
            <Icons.CopyPlus className="h-3.5 w-3.5 opacity-80" />
            {tr.duplicateTab}
          </button>
          <button
            type="button"
            role="menuitem"
            disabled={!canClose}
            className={cn(
              'flex w-full items-center gap-2 px-3 py-1.5 text-left text-xs disabled:cursor-not-allowed disabled:opacity-40',
              isDark ? 'text-slate-200 hover:bg-slate-800' : 'text-slate-700 hover:bg-slate-100',
            )}
            onClick={() => {
              const id = menu.id;
              setMenu(null);
              fm.closeTab(id);
            }}
          >
            <Icons.X className="h-3.5 w-3.5 opacity-80" />
            {tr.closeTab}
          </button>
        </div>
      )}
    </div>
  );
}
