import * as Icons from 'lucide-react';
import { cn } from '../../lib/utils';
import { chromePanel } from '../../core/desktopChrome';
import type { ProcessGroup, ProcessInfo, ServerInfo } from './types';

export function formatBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return '0 B';
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  let value = bytes;
  let idx = 0;
  while (value >= 1024 && idx < units.length - 1) {
    value /= 1024;
    idx += 1;
  }
  const decimals = idx === 0 ? 0 : value >= 100 ? 0 : value >= 10 ? 1 : 1;
  return `${value.toFixed(decimals)} ${units[idx]}`;
}

export function formatRate(bytesPerSec: number): string {
  if (!Number.isFinite(bytesPerSec) || bytesPerSec <= 0) return '0 B/s';
  return `${formatBytes(bytesPerSec)}/s`;
}

export function formatUptime(seconds: number): string {
  if (!Number.isFinite(seconds) || seconds <= 0) return '0m';
  const d = Math.floor(seconds / 86400);
  const h = Math.floor((seconds % 86400) / 3600);
  const m = Math.floor((seconds % 3600) / 60);
  if (d > 0) return `${d}d ${h}h ${m}m`;
  if (h > 0) return `${h}h ${m}m`;
  return `${m}m`;
}

export function groupProcessesClient(processes: ProcessInfo[]): ProcessGroup[] {
  const map = new Map<string, ProcessGroup>();
  for (const p of processes) {
    const label = (p.app_group || p.name || 'unknown').trim() || 'unknown';
    const key = label.toLowerCase();
    let grp = map.get(key);
    if (!grp) {
      grp = {
        group: label,
        count: 0,
        cpu_percent: 0,
        memory_percent: 0,
        rss: 0,
        num_threads: 0,
        users: [],
        pids: [],
        protected: false,
        has_running: false,
        children: [],
      };
      map.set(key, grp);
    }
    grp.count += 1;
    grp.cpu_percent += Number(p.cpu_percent || 0);
    grp.memory_percent += Number(p.memory_percent || 0);
    grp.rss += Number(p.rss || 0);
    grp.num_threads += Number(p.num_threads || 0);
    if (p.username && !grp.users.includes(p.username)) grp.users.push(p.username);
    grp.pids.push(p.pid);
    if (p.protected) grp.protected = true;
    if (p.status === 'running') grp.has_running = true;
    grp.children.push(p);
  }
  const out = Array.from(map.values());
  for (const g of out) {
    g.cpu_percent = Math.round(g.cpu_percent * 100) / 100;
    g.memory_percent = Math.round(g.memory_percent * 100) / 100;
    g.users.sort();
  }
  return out;
}

export function MiniSparkline({
  data,
  color,
  fixedMax,
  className,
}: {
  data: number[];
  color: string;
  fixedMax?: number;
  className?: string;
}) {
  const w = 52;
  const h = 30;
  const pts = data.length >= 2 ? data : [data[0] ?? 0, data[0] ?? 0];
  const maxVal = fixedMax !== undefined ? fixedMax : Math.max(1, ...pts) * 1.15;

  const coords = pts.map((v, i) => {
    const x = (i / Math.max(1, pts.length - 1)) * w;
    const clamped = Math.max(0, Math.min(maxVal, v));
    const y = h - 2 - (clamped / maxVal) * (h - 5);
    return [x, y] as const;
  });

  const linePath = coords
    .map(([x, y], i) => `${i === 0 ? 'M' : 'L'}${x.toFixed(1)},${y.toFixed(1)}`)
    .join(' ');
  const areaPath = `${linePath} L${w},${h} L0,${h} Z`;

  return (
    <svg
      viewBox={`0 0 ${w} ${h}`}
      preserveAspectRatio="none"
      className={cn('h-7 w-[52px] shrink-0 overflow-visible', className)}
      aria-hidden="true"
    >
      <path d={areaPath} fill={color} fillOpacity={0.14} />
      <path
        d={linePath}
        fill="none"
        stroke={color}
        strokeWidth={1.75}
        strokeLinecap="round"
        strokeLinejoin="round"
      />
    </svg>
  );
}

export function MetricCard({
  isDark,
  label,
  dotColor,
  sparkColor,
  topRight,
  primary,
  primarySub,
  secondary,
  data,
  fixedMax,
}: {
  isDark: boolean;
  label: string;
  dotColor: string;
  sparkColor: string;
  topRight?: string;
  primary: string;
  primarySub?: string;
  secondary: string;
  data: number[];
  fixedMax?: number;
}) {
  return (
    <div
      className={cn(
        chromePanel(isDark),
        'flex flex-col justify-between gap-1.5 px-2.5 py-2 min-w-0',
      )}
    >
      <div className="flex items-center justify-between gap-1.5">
        <div className="flex items-center gap-1.5 min-w-0">
          <span className={cn('h-2 w-2 shrink-0 rounded-full', dotColor)} />
          <span
            className={cn(
              'truncate text-xs font-medium',
              isDark ? 'text-slate-300' : 'text-slate-600',
            )}
          >
            {label}
          </span>
        </div>
        {topRight ? (
          <span
            className={cn(
              'shrink-0 text-[0.65rem] tabular-nums',
              isDark ? 'text-slate-500' : 'text-slate-400',
            )}
          >
            {topRight}
          </span>
        ) : null}
      </div>

      <div className="flex items-end justify-between gap-2 min-w-0">
        <div className="min-w-0">
          <div className="flex items-baseline gap-1 min-w-0">
            <span
              className={cn(
                'whitespace-nowrap text-[1.0625rem] font-semibold tracking-tight tabular-nums leading-none',
                isDark ? 'text-slate-50' : 'text-slate-900',
              )}
            >
              {primary}
            </span>
            {primarySub ? (
              <span
                className={cn(
                  'shrink-0 text-xs tabular-nums',
                  isDark ? 'text-slate-400' : 'text-slate-500',
                )}
              >
                {primarySub}
              </span>
            ) : null}
          </div>
          <p
            className={cn(
              'mt-1.5 truncate text-[0.6875rem] tabular-nums',
              isDark ? 'text-slate-400' : 'text-slate-500',
            )}
            title={secondary}
          >
            {secondary}
          </p>
        </div>
        <MiniSparkline data={data} color={sparkColor} fixedMax={fixedMax} />
      </div>
    </div>
  );
}

export function ThisServerPanel({
  isDark,
  info,
  tr,
  onClose,
}: {
  isDark: boolean;
  info: ServerInfo | null;
  tr: Record<string, string>;
  onClose?: () => void;
}) {
  const disks = info?.disks || [];
  const ifaces = info?.interfaces || [];
  const phys = info?.physical_cores || 1;
  const log = info?.logical_cores || phys;

  const sectionRow = (
    icon: React.ReactNode,
    iconBg: string,
    title: string,
    children: React.ReactNode,
  ) => (
    <div className="flex items-start gap-2.5">
      <div
        className={cn(
          'mt-0.5 flex h-7 w-7 shrink-0 items-center justify-center rounded-lg',
          iconBg,
        )}
      >
        {icon}
      </div>
      <div className="min-w-0 flex-1">
        <p className={cn('text-[0.6875rem] font-medium', isDark ? 'text-slate-400' : 'text-slate-500')}>
          {title}
        </p>
        <div className="mt-0.5">{children}</div>
      </div>
    </div>
  );

  return (
    <aside
      className={cn(
        chromePanel(isDark),
        'flex h-full min-h-0 flex-col overflow-hidden',
      )}
    >
      <div
        className={cn(
          'flex shrink-0 items-center justify-between gap-2 border-b px-3.5 py-2.5',
          isDark ? 'border-slate-800' : 'border-slate-200/90',
        )}
      >
        <div className="flex items-center gap-2 min-w-0">
          <Icons.Server className={cn('h-4 w-4 shrink-0', isDark ? 'text-sky-400' : 'text-sky-600')} />
          <h3 className={cn('truncate text-sm font-semibold', isDark ? 'text-slate-100' : 'text-slate-900')}>
            {tr.thisServer}
          </h3>
        </div>
        {onClose ? (
          <button
            type="button"
            onClick={onClose}
            className={cn(
              'rounded-md p-1 transition-colors',
              isDark ? 'text-slate-400 hover:bg-slate-800 hover:text-slate-200' : 'text-slate-400 hover:bg-slate-100 hover:text-slate-700',
            )}
            aria-label={tr.close}
          >
            <Icons.X className="h-3.5 w-3.5" />
          </button>
        ) : null}
      </div>

      <div className="flex-1 space-y-4 overflow-y-auto px-3.5 py-3 text-xs">
        {/* OS & Kernel */}
        {sectionRow(
          <Icons.Monitor className="h-3.5 w-3.5 text-sky-500" />,
          isDark ? 'bg-sky-500/15' : 'bg-sky-50',
          tr.osKernel,
          <>
            <p className={cn('font-semibold leading-snug', isDark ? 'text-slate-100' : 'text-slate-900')}>
              {info?.os_pretty || info?.platform || tr.na}
            </p>
            <p className={cn('mt-0.5 text-[0.6875rem]', isDark ? 'text-slate-400' : 'text-slate-500')}>
              {tr.hostname}: <span className="font-mono">{info?.hostname || tr.na}</span>
            </p>
            <p className={cn('text-[0.6875rem]', isDark ? 'text-slate-400' : 'text-slate-500')}>
              {tr.kernel}: <span className="font-mono">{info?.kernel || tr.na}</span>
            </p>
            <div className="mt-1 flex flex-wrap items-center gap-1.5">
              <span
                className={cn(
                  'inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[0.625rem] font-medium tabular-nums',
                  isDark ? 'bg-slate-800 text-slate-300' : 'bg-slate-100 text-slate-700',
                )}
              >
                <Icons.Clock className="h-2.5 w-2.5" />
                {tr.uptime}: {formatUptime(info?.uptime_seconds || 0)}
              </span>
              {info?.virtualization ? (
                <span
                  className={cn(
                    'inline-flex items-center rounded px-1.5 py-0.5 text-[0.625rem] font-medium',
                    isDark ? 'bg-indigo-500/20 text-indigo-300' : 'bg-indigo-50 text-indigo-700',
                  )}
                >
                  {info.virtualization}
                </span>
              ) : null}
            </div>
          </>,
        )}

        {/* Processor */}
        {sectionRow(
          <Icons.Cpu className="h-3.5 w-3.5 text-blue-500" />,
          isDark ? 'bg-blue-500/15' : 'bg-blue-50',
          tr.processor,
          <>
            <p className={cn('font-semibold leading-snug', isDark ? 'text-slate-100' : 'text-slate-900')}>
              {info?.cpu_model || info?.processor || tr.na}
            </p>
            <p className={cn('mt-0.5 text-[0.6875rem] tabular-nums', isDark ? 'text-slate-400' : 'text-slate-500')}>
              {phys} cores · {log} threads{info?.machine ? ` · ${info.machine}` : ''}
            </p>
          </>,
        )}

        {/* Memory */}
        {sectionRow(
          <Icons.MemoryStick className="h-3.5 w-3.5 text-violet-500" />,
          isDark ? 'bg-violet-500/15' : 'bg-violet-50',
          tr.memory,
          <>
            <p className={cn('font-semibold tabular-nums', isDark ? 'text-slate-100' : 'text-slate-900')}>
              {formatBytes(info?.memory_total || 0)} RAM
            </p>
            {(info?.swap_total || 0) > 0 ? (
              <p className={cn('mt-0.5 text-[0.6875rem] tabular-nums', isDark ? 'text-slate-400' : 'text-slate-500')}>
                Swap: {formatBytes(info?.swap_total || 0)}
              </p>
            ) : null}
          </>,
        )}

        {/* Disks */}
        {sectionRow(
          <Icons.HardDrive className="h-3.5 w-3.5 text-amber-500" />,
          isDark ? 'bg-amber-500/15' : 'bg-amber-50',
          tr.disks,
          disks.length === 0 ? (
            <p className={cn('text-[0.6875rem]', isDark ? 'text-slate-500' : 'text-slate-400')}>
              {tr.noDiskData}
            </p>
          ) : (
            <div className="space-y-2">
              {disks.slice(0, 6).map((d) => {
                const pct = Math.max(0, Math.min(100, d.percent || 0));
                const barColor =
                  pct >= 90 ? 'bg-rose-500' : pct >= 75 ? 'bg-amber-500' : 'bg-sky-500';
                return (
                  <div key={`${d.device}-${d.mountpoint}`}>
                    <div className="flex items-center justify-between gap-1 text-[0.6875rem]">
                      <span
                        className={cn('truncate font-mono font-medium', isDark ? 'text-slate-200' : 'text-slate-800')}
                        title={`${d.mountpoint} (${d.device})`}
                      >
                        {d.mountpoint}
                      </span>
                      <span className={cn('shrink-0 tabular-nums', isDark ? 'text-slate-400' : 'text-slate-500')}>
                        {pct.toFixed(0)}%
                      </span>
                    </div>
                    <div className={cn('mt-1 h-1.5 w-full overflow-hidden rounded-full', isDark ? 'bg-slate-800' : 'bg-slate-200')}>
                      <div className={cn('h-full rounded-full transition-all', barColor)} style={{ width: `${pct}%` }} />
                    </div>
                    <p className={cn('mt-0.5 text-[0.625rem] tabular-nums', isDark ? 'text-slate-500' : 'text-slate-400')}>
                      {formatBytes(d.used)} / {formatBytes(d.total)} · {d.fstype}
                    </p>
                  </div>
                );
              })}
            </div>
          ),
        )}

        {/* Network interfaces */}
        {sectionRow(
          <Icons.Network className="h-3.5 w-3.5 text-emerald-500" />,
          isDark ? 'bg-emerald-500/15' : 'bg-emerald-50',
          tr.networkInterfaces,
          ifaces.length === 0 ? (
            <p className={cn('text-[0.6875rem]', isDark ? 'text-slate-500' : 'text-slate-400')}>
              {tr.noInterfaces}
            </p>
          ) : (
            <div className="space-y-2">
              {ifaces.slice(0, 6).map((iface) => (
                <div key={iface.name} className="min-w-0">
                  <div className="flex items-center justify-between gap-1">
                    <span className={cn('truncate font-mono font-semibold', isDark ? 'text-slate-200' : 'text-slate-800')}>
                      {iface.name}
                    </span>
                    <span
                      className={cn(
                        'shrink-0 text-[0.625rem] font-medium',
                        iface.is_up
                          ? isDark
                            ? 'text-emerald-400'
                            : 'text-emerald-600'
                          : isDark
                            ? 'text-slate-500'
                            : 'text-slate-400',
                      )}
                    >
                      {iface.is_up ? tr.up : tr.down}
                      {iface.speed_mbps ? ` · ${iface.speed_mbps >= 1000 ? `${(iface.speed_mbps / 1000).toFixed(0)}G` : `${iface.speed_mbps}M`}` : ''}
                    </span>
                  </div>
                  {iface.ipv4.map((ip) => (
                    <p key={ip} className={cn('truncate font-mono text-[0.6875rem]', isDark ? 'text-slate-400' : 'text-slate-600')}>
                      {ip}
                    </p>
                  ))}
                  {iface.ipv6.slice(0, 1).map((ip6) => (
                    <p key={ip6} className={cn('truncate font-mono text-[0.625rem]', isDark ? 'text-slate-500' : 'text-slate-400')}>
                      {ip6}
                    </p>
                  ))}
                </div>
              ))}
            </div>
          ),
        )}
      </div>
    </aside>
  );
}
