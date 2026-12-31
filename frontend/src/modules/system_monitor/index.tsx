/**
 * System Monitor Dashboard — Argus-inspired Linux VPS monitor.
 * Live metric cards + sparklines, grouped/flat processes with batch signals,
 * listening ports & connections, systemd services with critical unit protection,
 * PM2 manager, and collapsible "This server" hardware panel.
 */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import * as Icons from 'lucide-react';
import { useAppShellContext } from '../../core/hooks/useAppShellContext';
import ModuleViewport from '../../core/shell/ModuleViewport';
import ModuleSidebarLayout from '../../core/shell/ModuleSidebarLayout';
import WindowModal from '../../core/shell/WindowModal';
import { cn } from '../../lib/utils';
import {
  chromeContentBg,
  chromeNavBadge,
  chromeNavIcon,
  chromeNavItem,
  chromePanel,
  chromeSidebar,
  chromeSidebarNav,
  chromeSidebarSubtitle,
  chromeSidebarTitle,
} from '../../core/desktopChrome';
import { TEXT, type Language } from './i18n';
import {
  MetricCard,
  ThisServerPanel,
  formatBytes,
  formatRate,
  groupProcessesClient,
} from './components';
import type {
  ActiveTab,
  ConnectionsResponse,
  Pm2Process,
  ProcessDetail,
  ProcessInfo,
  ServerInfo,
  ServiceInfo,
  ServicesResponse,
  SortField,
  SparkHistory,
  SystemStats,
} from './types';

const MAX_SPARK_POINTS = 36;

export default function SystemMonitorDashboard() {
  const { theme: outletTheme, language: outletLanguage } = useAppShellContext();
  const language: Language = outletLanguage === 'vi' ? 'vi' : 'en';
  const isDark = outletTheme === 'dark';
  const tr = TEXT[language];
  const trf = useCallback(
    (key: string, vars: Record<string, string | number> = {}) =>
      Object.entries(vars).reduce((acc, [k, v]) => acc.replace(`{${k}}`, String(v)), tr[key] || key),
    [tr],
  );

  const token = localStorage.getItem('copanel_token');
  const authHeaders = useMemo((): Record<string, string> => {
    const h: Record<string, string> = {};
    if (token) h.Authorization = `Bearer ${token}`;
    return h;
  }, [token]);

  // Core state
  const [activeTab, setActiveTab] = useState<ActiveTab>('processes');
  const [stats, setStats] = useState<SystemStats | null>(null);
  const [serverInfo, setServerInfo] = useState<ServerInfo | null>(null);
  const [spark, setSpark] = useState<SparkHistory>({ cpu: [], mem: [], disk: [], net: [], load: [] });
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [isSuperadmin, setIsSuperadmin] = useState(false);

  // Controls & polling
  const [searchQuery, setSearchQuery] = useState('');
  const searchRef = useRef<HTMLInputElement>(null);
  const [refreshMs, setRefreshMs] = useState<number>(2000);
  const [paused, setPaused] = useState(false);
  const [showServerPanel, setShowServerPanel] = useState(() =>
    typeof window !== 'undefined' ? window.innerWidth >= 1120 : true,
  );
  const [isNarrow, setIsNarrow] = useState(() =>
    typeof window !== 'undefined' ? window.innerWidth < 1024 : false,
  );

  // Processes state
  const [groupedMode, setGroupedMode] = useState(true);
  const [expandedGroups, setExpandedGroups] = useState<Record<string, boolean>>({});
  const [sortField, setSortField] = useState<SortField>('cpu_percent');
  const [sortDir, setSortDir] = useState<'asc' | 'desc'>('desc');
  const [selectedPids, setSelectedPids] = useState<Set<number>>(new Set());
  const [highlightPid, setHighlightPid] = useState<number | null>(null);

  // Process detail modal
  const [detailPid, setDetailPid] = useState<number | null>(null);
  const [detailPreview, setDetailPreview] = useState<ProcessInfo | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailData, setDetailData] = useState<ProcessDetail | null>(null);
  const [detailError, setDetailError] = useState<string | null>(null);
  const [copiedPid, setCopiedPid] = useState(false);

  // Signal modal (single or batch)
  const [signalModal, setSignalModal] = useState<{
    pids: number[];
    skippedProtected: number;
    label?: string;
    signal: 'term' | 'kill';
  } | null>(null);

  // Connections state
  const [connData, setConnData] = useState<ConnectionsResponse | null>(null);
  const [connFilter, setConnFilter] = useState<'listening' | 'all' | 'established'>('listening');
  const [connLoading, setConnLoading] = useState(false);

  // Services state
  const [servicesData, setServicesData] = useState<ServicesResponse | null>(null);
  const [servicesFilter, setServicesFilter] = useState<'all' | 'active' | 'failed' | 'enabled'>('all');
  const [servicesLoading, setServicesLoading] = useState(false);
  const [serviceModal, setServiceModal] = useState<{
    unit: string;
    name: string;
    action: 'stop' | 'restart' | 'disable';
  } | null>(null);

  // PM2 state
  const [pm2List, setPm2List] = useState<Pm2Process[]>([]);
  const [pm2Loading, setPm2Loading] = useState(false);

  // Action busy + toast
  const [actionLoading, setActionLoading] = useState<string | null>(null);
  const [toast, setToast] = useState<{ text: string; tone?: 'ok' | 'err' } | null>(null);

  const showToast = useCallback((text: string, tone: 'ok' | 'err' = 'ok') => {
    setToast({ text, tone });
  }, []);

  useEffect(() => {
    if (!toast) return;
    const t = setTimeout(() => setToast(null), 4000);
    return () => clearTimeout(t);
  }, [toast]);

  // Measure the module itself: desktop windows can be much narrower than the screen.
  const rootRef = useRef<HTMLDivElement>(null);
  const [moduleWidth, setModuleWidth] = useState(() =>
    typeof window !== 'undefined' ? window.innerWidth : 1200,
  );
  useEffect(() => {
    const el = rootRef.current;
    if (!el) return;
    const update = () => {
      const width = el.getBoundingClientRect().width;
      if (width > 0) {
        setModuleWidth(width);
        setIsNarrow(width < 900 || window.innerWidth < 1024);
      }
    };
    update();
    const observer = new ResizeObserver(update);
    observer.observe(el);
    window.addEventListener('resize', update);
    return () => {
      observer.disconnect();
      window.removeEventListener('resize', update);
    };
  }, []);
  const isMobile = moduleWidth < 600;
  const serverAsideOpen = showServerPanel && !isNarrow;
  const tableWidth = moduleWidth - (isMobile ? 16 : isNarrow && window.innerWidth < 768 ? 24 : (moduleWidth >= 1400 ? 200 : 184) + 32) - (serverAsideOpen ? 252 : 0);
  const showUserCol = tableWidth >= 800;
  const showThreadsCol = tableWidth >= 900;
  const showStateCol = tableWidth >= 640;
  const showPidCol = !isMobile;
  const userColClass = showUserCol ? 'table-cell' : 'hidden';
  const threadsColClass = showThreadsCol ? 'table-cell' : 'hidden';
  const stateColClass = showStateCol ? 'table-cell' : 'hidden';
  const pidColClass = showPidCol ? 'table-cell' : 'hidden';

  // Ctrl+F shortcut to focus module search
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'f') {
        if (searchRef.current) {
          e.preventDefault();
          searchRef.current.focus();
          searchRef.current.select();
        }
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, []);

  // Check superadmin role
  useEffect(() => {
    if (!token) return;
    fetch('/api/auth/me', { headers: { ...authHeaders } })
      .then((r) => r.json())
      .then((d) => setIsSuperadmin(d?.user?.role === 'superadmin'))
      .catch(() => setIsSuperadmin(false));
  }, [token, authHeaders]);

  // Fetch core stats (lightweight: skips pm2 subprocess on every tick)
  const fetchStats = useCallback(async () => {
    try {
      const response = await fetch('/api/system_monitor/stats?include_pm2=false', {
        headers: { ...authHeaders },
      });
      if (!response.ok) throw new Error(TEXT[language].fetchStatsFailed);
      const body = await response.json();
      const data = body.data as SystemStats;
      setStats(data);

      const cpuVal = Number(data.cpu?.percent || 0);
      const memVal = Number(data.memory?.percent || 0);
      const diskRate =
        Number(data.disk?.io?.read_bytes_per_sec || 0) +
        Number(data.disk?.io?.write_bytes_per_sec || 0);
      const netRate =
        Number(data.network?.rx_bytes_per_sec || 0) +
        Number(data.network?.tx_bytes_per_sec || 0);
      const load1 = Number(data.cpu?.load_avg?.[0] || 0);

      setSpark((prev) => ({
        cpu: [...prev.cpu.slice(-(MAX_SPARK_POINTS - 1)), cpuVal],
        mem: [...prev.mem.slice(-(MAX_SPARK_POINTS - 1)), memVal],
        disk: [...prev.disk.slice(-(MAX_SPARK_POINTS - 1)), diskRate],
        net: [...prev.net.slice(-(MAX_SPARK_POINTS - 1)), netRate],
        load: [...prev.load.slice(-(MAX_SPARK_POINTS - 1)), load1],
      }));
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : TEXT[language].unknownError);
    } finally {
      setLoading(false);
    }
  }, [authHeaders, language]);

  // Fetch cached "This server" info (slower cadence)
  const fetchServerInfo = useCallback(async () => {
    try {
      const r = await fetch('/api/system_monitor/server-info', { headers: { ...authHeaders } });
      if (!r.ok) return;
      const body = await r.json();
      if (body?.data) setServerInfo(body.data as ServerInfo);
    } catch {
      // keep previous snapshot
    }
  }, [authHeaders]);

  const fetchConnections = useCallback(async () => {
    setConnLoading(true);
    try {
      const r = await fetch('/api/system_monitor/connections', { headers: { ...authHeaders } });
      if (!r.ok) return;
      const body = await r.json();
      if (body?.data) setConnData(body.data as ConnectionsResponse);
    } catch {
      // ignore transient error
    } finally {
      setConnLoading(false);
    }
  }, [authHeaders]);

  const fetchServices = useCallback(async () => {
    setServicesLoading(true);
    try {
      const r = await fetch('/api/system_monitor/services', { headers: { ...authHeaders } });
      if (!r.ok) return;
      const body = await r.json();
      if (body?.data) setServicesData(body.data as ServicesResponse);
    } catch {
      // ignore transient error
    } finally {
      setServicesLoading(false);
    }
  }, [authHeaders]);

  const fetchPm2 = useCallback(async () => {
    setPm2Loading(true);
    try {
      const r = await fetch('/api/system_monitor/pm2', { headers: { ...authHeaders } });
      if (!r.ok) return;
      const body = await r.json();
      if (Array.isArray(body?.data)) setPm2List(body.data as Pm2Process[]);
    } catch {
      // ignore
    } finally {
      setPm2Loading(false);
    }
  }, [authHeaders]);

  // Initial loads
  useEffect(() => {
    fetchStats();
    fetchServerInfo();
  }, [fetchStats, fetchServerInfo]);

  // Main polling timer
  useEffect(() => {
    if (paused) return;
    const id = setInterval(() => {
      fetchStats();
      if (activeTab === 'connections') {
        fetchConnections();
      }
    }, refreshMs);
    return () => clearInterval(id);
  }, [paused, refreshMs, activeTab, fetchStats, fetchConnections]);

  // Server info refresh every 15s (only while not paused)
  useEffect(() => {
    if (paused) return;
    const id = setInterval(fetchServerInfo, 15000);
    return () => clearInterval(id);
  }, [paused, fetchServerInfo]);

  // Fetch tab-specific data on tab switch
  useEffect(() => {
    if (activeTab === 'connections') fetchConnections();
    if (activeTab === 'services') fetchServices();
    if (activeTab === 'pm2') fetchPm2();
  }, [activeTab, fetchConnections, fetchServices, fetchPm2]);

  // Process detail fetch
  useEffect(() => {
    if (detailPid === null) {
      setDetailData(null);
      setDetailError(null);
      setDetailPreview(null);
      setCopiedPid(false);
      return;
    }
    const ac = new AbortController();
    setDetailLoading(true);
    setDetailError(null);
    setDetailData(null);

    fetch(`/api/system_monitor/process/${detailPid}`, {
      headers: { ...authHeaders },
      signal: ac.signal,
    })
      .then(async (r) => {
        const body = await r.json().catch(() => null);
        if (!r.ok) {
          const msg = body && typeof body.detail === 'string' ? body.detail : TEXT[language].detailBadResponse;
          throw new Error(msg);
        }
        if (body?.data && typeof body.data === 'object') {
          setDetailData(body.data as ProcessDetail);
        } else {
          throw new Error(TEXT[language].detailBadResponse);
        }
      })
      .catch((e: unknown) => {
        if (e instanceof DOMException && e.name === 'AbortError') return;
        setDetailError(e instanceof Error ? e.message : TEXT[language].unknownError);
      })
      .finally(() => setDetailLoading(false));

    return () => ac.abort();
  }, [detailPid, authHeaders, language]);

  // ── Process filtering, sorting & grouping ─────────────────────────────────

  const allProcesses = useMemo(() => stats?.top_processes || [], [stats]);

  const filteredProcesses = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    const list = q
      ? allProcesses.filter((p) => {
          return (
            String(p.pid).includes(q) ||
            (p.name || '').toLowerCase().includes(q) ||
            (p.app_group || '').toLowerCase().includes(q) ||
            (p.username || '').toLowerCase().includes(q) ||
            (p.cmdline_preview || '').toLowerCase().includes(q)
          );
        })
      : allProcesses;

    const dir = sortDir === 'asc' ? 1 : -1;
    return [...list].sort((a, b) => {
      switch (sortField) {
        case 'name':
          return dir * (a.name || '').localeCompare(b.name || '');
        case 'pid':
          return dir * ((a.pid || 0) - (b.pid || 0));
        case 'username':
          return dir * (a.username || '').localeCompare(b.username || '');
        case 'rss':
          return dir * ((a.rss || 0) - (b.rss || 0));
        case 'num_threads':
          return dir * ((a.num_threads || 0) - (b.num_threads || 0));
        case 'status':
          return dir * (a.status || '').localeCompare(b.status || '');
        case 'cpu_percent':
        default:
          return dir * ((a.cpu_percent || 0) - (b.cpu_percent || 0));
      }
    });
  }, [allProcesses, searchQuery, sortField, sortDir]);

  const processGroups = useMemo(() => {
    const groups = groupProcessesClient(filteredProcesses);
    const dir = sortDir === 'asc' ? 1 : -1;
    return groups.sort((a, b) => {
      switch (sortField) {
        case 'name':
          return dir * a.group.localeCompare(b.group);
        case 'pid':
          return dir * ((a.pids[0] || 0) - (b.pids[0] || 0));
        case 'username':
          return dir * (a.users[0] || '').localeCompare(b.users[0] || '');
        case 'rss':
          return dir * (a.rss - b.rss);
        case 'num_threads':
          return dir * (a.num_threads - b.num_threads);
        case 'status':
          return dir * (Number(a.has_running) - Number(b.has_running));
        case 'cpu_percent':
        default:
          return dir * (a.cpu_percent - b.cpu_percent);
      }
    });
  }, [filteredProcesses, sortField, sortDir]);

  const toggleSort = (field: SortField) => {
    if (sortField === field) {
      setSortDir((d) => (d === 'desc' ? 'asc' : 'desc'));
    } else {
      setSortField(field);
      setSortDir(field === 'name' || field === 'username' || field === 'status' ? 'asc' : 'desc');
    }
  };

  const toggleSelectPid = (pid: number) => {
    setSelectedPids((prev) => {
      const next = new Set(prev);
      if (next.has(pid)) next.delete(pid);
      else next.add(pid);
      return next;
    });
  };

  const toggleSelectGroup = (children: ProcessInfo[]) => {
    const selectable = children.filter((c) => !c.protected).map((c) => c.pid);
    if (selectable.length === 0) return;
    setSelectedPids((prev) => {
      const next = new Set(prev);
      const allSelected = selectable.every((pid) => next.has(pid));
      for (const pid of selectable) {
        if (allSelected) next.delete(pid);
        else next.add(pid);
      }
      return next;
    });
  };

  const openBatchSignal = (sig: 'term' | 'kill') => {
    const byPid = new Map(allProcesses.map((p) => [p.pid, p]));
    const targets: number[] = [];
    let skipped = 0;
    for (const pid of selectedPids) {
      const p = byPid.get(pid);
      if (p?.protected || pid === 1) {
        skipped += 1;
      } else {
        targets.push(pid);
      }
    }
    if (targets.length === 0) {
      showToast(trf('protectedSkippedNote', { n: skipped }), 'err');
      return;
    }
    setSignalModal({ pids: targets, skippedProtected: skipped, signal: sig });
  };

  const executeSignalModal = async () => {
    if (!signalModal) return;
    setActionLoading('signal');
    let okCount = 0;
    let lastErr = '';
    try {
      for (const pid of signalModal.pids) {
        const res = await fetch(`/api/system_monitor/process/${pid}/signal`, {
          method: 'POST',
          headers: { ...authHeaders, 'Content-Type': 'application/json' },
          body: JSON.stringify({ signal: signalModal.signal }),
        });
        const body = await res.json().catch(() => ({}));
        if (res.ok) {
          okCount += 1;
        } else {
          lastErr = typeof body.detail === 'string' ? body.detail : tr.signalFail;
        }
      }
      if (signalModal.pids.length === 1) {
        if (okCount === 1) showToast(tr.signalOk, 'ok');
        else showToast(lastErr || tr.signalFail, 'err');
      } else {
        showToast(
          trf('batchSignalSummary', { ok: okCount, total: signalModal.pids.length }),
          okCount > 0 ? 'ok' : 'err',
        );
      }
      setSelectedPids((prev) => {
        const next = new Set(prev);
        for (const pid of signalModal.pids) next.delete(pid);
        return next;
      });
      setSignalModal(null);
      if (detailPid && signalModal.pids.includes(detailPid) && okCount > 0) {
        setDetailPid(null);
      }
      fetchStats();
    } finally {
      setActionLoading(null);
    }
  };

  // ── Connections filtering & jump-to-process ───────────────────────────────

  const filteredConnections = useMemo(() => {
    const items = connData?.items || [];
    const q = searchQuery.trim().toLowerCase();
    return items.filter((c) => {
      if (connFilter === 'listening' && c.state !== 'LISTEN') return false;
      if (connFilter === 'established' && c.state !== 'ESTABLISHED') return false;
      if (!q) return true;
      return (
        c.protocol.toLowerCase().includes(q) ||
        c.local_address.toLowerCase().includes(q) ||
        String(c.local_port ?? '').includes(q) ||
        c.remote_address.toLowerCase().includes(q) ||
        String(c.remote_port ?? '').includes(q) ||
        c.state.toLowerCase().includes(q) ||
        (c.process_name || '').toLowerCase().includes(q) ||
        String(c.pid ?? '').includes(q)
      );
    });
  }, [connData, connFilter, searchQuery]);

  const jumpToProcess = (pid: number) => {
    setActiveTab('processes');
    setGroupedMode(false);
    setSearchQuery(String(pid));
    setHighlightPid(pid);
    setTimeout(() => setHighlightPid(null), 5000);
  };

  // ── Services filtering & actions ──────────────────────────────────────────

  const filteredServices = useMemo(() => {
    const items = servicesData?.items || [];
    const q = searchQuery.trim().toLowerCase();
    return items.filter((s) => {
      if (servicesFilter === 'active' && s.active_state !== 'active') return false;
      if (servicesFilter === 'failed' && s.active_state !== 'failed') return false;
      if (servicesFilter === 'enabled' && s.enabled_state !== 'enabled') return false;
      if (!q) return true;
      return (
        s.name.toLowerCase().includes(q) ||
        s.unit.toLowerCase().includes(q) ||
        (s.description || '').toLowerCase().includes(q)
      );
    });
  }, [servicesData, servicesFilter, searchQuery]);

  const runServiceAction = async (unit: string, action: 'start' | 'stop' | 'restart' | 'enable' | 'disable') => {
    const key = `svc:${unit}:${action}`;
    setActionLoading(key);
    try {
      const res = await fetch(`/api/system_monitor/services/${encodeURIComponent(unit)}/${action}`, {
        method: 'POST',
        headers: { ...authHeaders },
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) {
        showToast(typeof body.detail === 'string' ? body.detail : tr.serviceActionFail, 'err');
      } else {
        showToast(trf('serviceActionOk', { action, unit }), 'ok');
        await fetchServices();
      }
    } finally {
      setActionLoading(null);
      setServiceModal(null);
    }
  };

  const handleServiceActionClick = (svc: ServiceInfo, action: 'start' | 'stop' | 'restart' | 'enable' | 'disable') => {
    if (!isSuperadmin) return;
    if (svc.protected && (action === 'stop' || action === 'disable')) return;
    if (action === 'stop' || action === 'restart' || action === 'disable') {
      setServiceModal({ unit: svc.unit, name: svc.name, action });
    } else {
      runServiceAction(svc.unit, action);
    }
  };

  // ── PM2 actions ───────────────────────────────────────────────────────────

  const handlePm2Action = async (action: string, target: string) => {
    const key = `pm2:${action}:${target}`;
    setActionLoading(key);
    try {
      const res = await fetch(`/api/system_monitor/pm2/${action}/${encodeURIComponent(target)}`, {
        method: 'POST',
        headers: { ...authHeaders },
      });
      if (!res.ok) {
        showToast(trf('pm2ActionFailed', { action }), 'err');
      } else {
        showToast(trf('pm2ActionOk', { action }), 'ok');
        await fetchPm2();
      }
    } finally {
      setActionLoading(null);
    }
  };

  // ── Derived metric card values ────────────────────────────────────────────

  const cpuPct = stats?.cpu?.percent ?? 0;
  const cpuPhys = stats?.cpu?.physical_cores ?? serverInfo?.physical_cores ?? stats?.cpu?.count ?? 1;
  const cpuLog = stats?.cpu?.logical_cores ?? serverInfo?.logical_cores ?? stats?.cpu?.count ?? cpuPhys;
  const cpuFreq = stats?.cpu?.frequency?.current;
  const cpuSecondary = cpuFreq
    ? `${(cpuFreq / 1000).toFixed(2)} GHz · ${trf('coresThreads', { phys: cpuPhys, log: cpuLog })}`
    : trf('coresThreads', { phys: cpuPhys, log: cpuLog });

  const memUsed = stats?.memory?.used ?? 0;
  const memTotal = stats?.memory?.total ?? 0;
  const memPct = stats?.memory?.percent ?? 0;
  const swapUsed = stats?.memory?.swap?.used ?? 0;
  const swapTotal = stats?.memory?.swap?.total ?? 0;
  const memSecondary =
    swapTotal > 0
      ? `${memPct.toFixed(0)}% · ${trf('swapShort', { used: formatBytes(swapUsed) })}`
      : `${memPct.toFixed(1)}%`;

  const diskReadRate = stats?.disk?.io?.read_bytes_per_sec ?? 0;
  const diskWriteRate = stats?.disk?.io?.write_bytes_per_sec ?? 0;
  const diskTotalRate = diskReadRate + diskWriteRate;

  const netRxRate = stats?.network?.rx_bytes_per_sec ?? 0;
  const netTxRate = stats?.network?.tx_bytes_per_sec ?? 0;
  const netTotalRate = netRxRate + netTxRate;

  const loadAvg = stats?.cpu?.load_avg || [0, 0, 0];

  const totalProcs = stats?.processes?.total ?? allProcesses.length;
  const totalThreads =
    stats?.processes?.threads ??
    allProcesses.reduce((sum, p) => sum + Number(p.num_threads || 0), 0);

  // ── Left Navigation Sidebar ───────────────────────────────────────────────

  const navItems: Array<{
    id: ActiveTab;
    label: string;
    icon: React.ComponentType<{ className?: string }>;
    badge?: string | number;
  }> = [
    { id: 'processes', label: tr.navProcesses, icon: Icons.ListTree, badge: totalProcs || undefined },
    {
      id: 'connections',
      label: tr.navConnections,
      icon: Icons.Globe,
      badge: connData?.listening_count ?? stats?.network?.connections ?? undefined,
    },
    {
      id: 'services',
      label: tr.navServices,
      icon: Icons.Cog,
      badge: servicesData?.available ? servicesData.items.length : undefined,
    },
    {
      id: 'pm2',
      label: tr.navPm2,
      icon: Icons.Layers,
      badge: pm2List.length > 0 ? pm2List.length : undefined,
    },
  ];

  const sidebar = (
    <aside className={chromeSidebar(isDark, 'sm')} style={window.innerWidth >= 768 || !isNarrow ? { width: moduleWidth >= 1400 ? 200 : 184 } : undefined}>
      <div className={cn('border-b px-3 py-3', isDark ? 'border-slate-800' : 'border-slate-200')}>
        <div className="flex flex-col items-start gap-1.5">
          <div className="min-w-0">
            <h2 title={tr.moduleTitle} className={cn(chromeSidebarTitle(isDark), 'whitespace-normal break-words')}>{tr.moduleTitle}</h2>
            <p className={cn(chromeSidebarSubtitle(isDark), 'mt-0.5 line-clamp-none')}>{tr.moduleSubtitle}</p>
          </div>
        </div>
      </div>

      <nav className={chromeSidebarNav()}>
        {navItems.map((item) => {
          const active = activeTab === item.id;
          const IconComp = item.icon;
          return (
            <button
              key={item.id}
              type="button"
              onClick={() => setActiveTab(item.id)}
              title={item.id === 'connections' ? tr.connectionsFull : item.label}
              className={cn(chromeNavItem(isDark, active, 'sky'), 'gap-1.5 px-1.5 text-xs')}
            >
              <IconComp className={chromeNavIcon(isDark, active, 'sky')} />
              <span className="min-w-0 flex-1 whitespace-normal break-words font-medium leading-snug">{item.label}</span>
              {item.badge !== undefined ? (
                <span className={cn(chromeNavBadge(isDark, active, 'sky'), 'shrink-0')}>{item.badge}</span>
              ) : null}
            </button>
          );
        })}
      </nav>
    </aside>
  );

  // Sort header helper
  const SortTh = ({
    field,
    label,
    align = 'left',
    className,
  }: {
    field: SortField;
    label: string;
    align?: 'left' | 'right';
    className?: string;
  }) => {
    const active = sortField === field;
    return (
      <th
        className={cn(
          'select-none overflow-hidden whitespace-nowrap px-1.5 py-2 text-[0.6875rem] font-semibold',
          align === 'right' ? 'text-right' : 'text-left',
          isDark ? 'text-slate-400' : 'text-slate-500',
          className,
        )}
      >
        <button
          type="button"
          onClick={() => toggleSort(field)}
          className={cn(
            'inline-flex items-center gap-1 transition-colors hover:text-sky-500',
            align === 'right' && 'flex-row-reverse',
            active && (isDark ? 'text-sky-400' : 'text-sky-600'),
          )}
        >
          <span>{label}</span>
          {active ? (
            sortDir === 'desc' ? (
              <Icons.ChevronDown className="h-3 w-3" />
            ) : (
              <Icons.ChevronUp className="h-3 w-3" />
            )
          ) : null}
        </button>
      </th>
    );
  };

  const stateBadgeClass = (state: string) => {
    const s = (state || '').toLowerCase();
    if (s === 'running' || s === 'active' || s === 'online' || s === 'listen') {
      return isDark ? 'bg-emerald-500/20 text-emerald-300' : 'bg-emerald-100 text-emerald-700';
    }
    if (s === 'established') {
      return isDark ? 'bg-sky-500/20 text-sky-300' : 'bg-sky-100 text-sky-700';
    }
    if (s === 'failed' || s === 'zombie' || s === 'errored') {
      return isDark ? 'bg-rose-500/20 text-rose-300' : 'bg-rose-100 text-rose-700';
    }
    if (s === 'stopped' || s === 'activating' || s === 'reloading') {
      return isDark ? 'bg-amber-500/20 text-amber-300' : 'bg-amber-100 text-amber-700';
    }
    return isDark ? 'bg-slate-800 text-slate-400' : 'bg-slate-100 text-slate-600';
  };

  const activeTitle =
    navItems.find((n) => n.id === activeTab)?.label || tr.moduleTitle;

  const manualRefresh = () => {
    fetchStats();
    fetchServerInfo();
    if (activeTab === 'connections') fetchConnections();
    if (activeTab === 'services') fetchServices();
    if (activeTab === 'pm2') fetchPm2();
  };

  const pillBtn = (active: boolean) =>
    cn(
      'rounded-md px-2.5 py-1 text-xs font-medium transition-colors',
      active
        ? isDark
          ? 'bg-sky-500/25 text-sky-200 ring-1 ring-sky-500/40'
          : 'bg-sky-50 text-sky-700 ring-1 ring-sky-200'
        : isDark
          ? 'text-slate-400 hover:bg-slate-800 hover:text-slate-200'
          : 'text-slate-600 hover:bg-slate-100 hover:text-slate-900',
    );

  // Merged process detail display
  const mergedDetail: ProcessDetail | null = detailData || (detailPreview ? { ...detailPreview } : null);

  return (
    <ModuleViewport>
      <div ref={rootRef} className={cn('flex w-full min-w-0 flex-1 flex-col overflow-hidden', isMobile ? 'h-[calc(100dvh-115px)] min-h-[480px] flex-none' : 'h-full min-h-0', chromeContentBg(isDark))}>
        <ModuleSidebarLayout isDark={isDark} sidebar={sidebar} mobileTitle={activeTitle}>
          {/* Top Header Bar */}
          <header
            className={cn(
              'flex shrink-0 flex-wrap items-center justify-between gap-2 border-b px-3 py-2 sm:px-4',
              isDark ? 'border-slate-800 bg-slate-950/80' : 'border-slate-200 bg-white',
            )}
          >
            <div className="flex items-center gap-2 min-w-0">
              <h1 className={cn('truncate text-base font-semibold', isMobile && 'hidden', isDark ? 'text-slate-100' : 'text-slate-900')}>
                {activeTitle}
              </h1>
              {!isSuperadmin ? (
                <span
                  className={cn(
                    'hidden sm:inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[0.625rem] font-medium',
                    isDark ? 'bg-slate-800 text-slate-400' : 'bg-slate-100 text-slate-500',
                  )}
                  title={tr.adminOnlyHint}
                >
                  <Icons.Lock className="h-2.5 w-2.5" />
                  Read-only
                </span>
              ) : null}
            </div>

            <div className="flex flex-1 sm:flex-initial items-center justify-end gap-2 min-w-0">
              <div className="relative w-full max-w-xs sm:w-64">
                <Icons.Search
                  className={cn(
                    'pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2',
                    isDark ? 'text-slate-500' : 'text-slate-400',
                  )}
                />
                <input
                  ref={searchRef}
                  type="text"
                  value={searchQuery}
                  onChange={(e) => setSearchQuery(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === 'Escape') {
                      setSearchQuery('');
                      searchRef.current?.blur();
                    }
                  }}
                  title={tr.searchAllPlaceholder}
                  aria-label={tr.searchAllPlaceholder}
                  placeholder={activeTab === 'processes' ? tr.searchProcesses : tr.searchAllPlaceholder}
                  className={cn(
                    'w-full rounded-lg border py-1.5 pl-8 pr-8 text-xs outline-none transition-colors sm:pr-14',
                    isDark
                      ? 'border-slate-700 bg-slate-900 text-slate-100 placeholder:text-slate-500 focus:border-sky-500'
                      : 'border-slate-200 bg-slate-50 text-slate-900 placeholder:text-slate-400 focus:border-sky-500 focus:bg-white',
                  )}
                />
                {searchQuery ? (
                  <button
                    type="button"
                    onClick={() => setSearchQuery('')}
                    className={cn(
                      'absolute right-2 top-1/2 -translate-y-1/2 rounded p-0.5',
                      isDark ? 'text-slate-400 hover:text-slate-200' : 'text-slate-400 hover:text-slate-700',
                    )}
                    aria-label={tr.clearSelection}
                  >
                    <Icons.X className="h-3 w-3" />
                  </button>
                ) : (
                  <kbd
                    className={cn(
                      'pointer-events-none absolute right-2 top-1/2 hidden -translate-y-1/2 rounded border px-1 py-0.5 text-[0.6rem] font-medium sm:inline-block',
                      isDark ? 'border-slate-700 bg-slate-800 text-slate-400' : 'border-slate-200 bg-white text-slate-400',
                    )}
                  >
                    Ctrl+F
                  </kbd>
                )}
              </div>

              <button
                type="button"
                onClick={manualRefresh}
                title={tr.refresh}
                className={cn(
                  'inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-lg border transition-colors',
                  isDark
                    ? 'border-slate-700 bg-slate-900 text-slate-300 hover:bg-slate-800'
                    : 'border-slate-200 bg-white text-slate-600 hover:bg-slate-50',
                )}
              >
                <Icons.RefreshCw className="h-3.5 w-3.5" />
              </button>

              <button
                type="button"
                onClick={() => setShowServerPanel((v) => !v)}
                title={tr.toggleServerPanel}
                className={cn(
                  'inline-flex h-8 items-center gap-1.5 rounded-lg border px-2.5 text-xs font-medium transition-colors',
                  showServerPanel
                    ? isDark
                      ? 'border-sky-500/50 bg-sky-500/15 text-sky-300'
                      : 'border-sky-300 bg-sky-50 text-sky-700'
                    : isDark
                      ? 'border-slate-700 bg-slate-900 text-slate-300 hover:bg-slate-800'
                      : 'border-slate-200 bg-white text-slate-600 hover:bg-slate-50',
                )}
              >
                <Icons.PanelRight className="h-3.5 w-3.5" />
                <span className="hidden md:inline">{tr.thisServer}</span>
              </button>
            </div>
          </header>

          {/* Main scrollable/flex body */}
          <div className={cn('flex min-h-0 flex-1 flex-col gap-2.5 sm:p-4', isMobile ? 'overflow-y-auto p-2 pb-20' : 'overflow-hidden p-3')}>
            {/* Error banner */}
            {error ? (
              <div
                className={cn(
                  'flex shrink-0 items-center gap-2 rounded-lg border px-3 py-2 text-xs',
                  isDark
                    ? 'border-rose-500/40 bg-rose-500/10 text-rose-200'
                    : 'border-rose-200 bg-rose-50 text-rose-700',
                )}
              >
                <Icons.AlertTriangle className="h-4 w-4 shrink-0" />
                <span className="flex-1">{tr.errorLabel}: {error}</span>
              </div>
            ) : null}

            {/* Toast banner */}
            {toast ? (
              <div
                className={cn(
                  'flex shrink-0 items-center justify-between gap-2 rounded-lg border px-3 py-2 text-xs font-medium',
                  toast.tone === 'err'
                    ? isDark
                      ? 'border-rose-500/40 bg-rose-500/15 text-rose-200'
                      : 'border-rose-200 bg-rose-50 text-rose-700'
                    : isDark
                      ? 'border-emerald-500/40 bg-emerald-500/15 text-emerald-200'
                      : 'border-emerald-200 bg-emerald-50 text-emerald-700',
                )}
              >
                <span>{toast.text}</span>
                <button type="button" onClick={() => setToast(null)} aria-label={tr.close}>
                  <Icons.X className="h-3.5 w-3.5" />
                </button>
              </div>
            ) : null}

            {/* 1. Top Band of 5 Metric Cards */}
            <section style={{ gridTemplateColumns: `repeat(${moduleWidth >= 1040 ? 5 : moduleWidth >= 720 ? 3 : 2}, minmax(0, 1fr))` }} className="grid shrink-0 gap-2">
              <MetricCard
                isDark={isDark}
                label={tr.cardCpu}
                dotColor="bg-sky-500"
                sparkColor="#0ea5e9"
                topRight="100%"
                primary={`${cpuPct.toFixed(0)}%`}
                secondary={cpuSecondary}
                data={spark.cpu}
                fixedMax={100}
              />
              <MetricCard
                isDark={isDark}
                label={tr.cardMemory}
                dotColor="bg-violet-500"
                sparkColor="#8b5cf6"
                topRight={formatBytes(memTotal)}
                primary={formatBytes(memUsed)}
                secondary={memSecondary}
                data={spark.mem}
                fixedMax={100}
              />
              <MetricCard
                isDark={isDark}
                label={tr.cardDiskIo}
                dotColor="bg-amber-500"
                sparkColor="#f59e0b"
                primary={formatRate(diskTotalRate)}
                secondary={trf('diskReadWrite', {
                  r: formatRate(diskReadRate),
                  w: formatRate(diskWriteRate),
                })}
                data={spark.disk}
              />
              <MetricCard
                isDark={isDark}
                label={tr.cardNetwork}
                dotColor="bg-emerald-500"
                sparkColor="#10b981"
                primary={formatRate(netTotalRate)}
                secondary={trf('netRxTx', {
                  rx: formatRate(netRxRate),
                  tx: formatRate(netTxRate),
                })}
                data={spark.net}
              />
              <MetricCard
                isDark={isDark}
                label={tr.cardLoad}
                dotColor="bg-rose-500"
                sparkColor="#f43f5e"
                topRight={`${cpuLog}t`}
                primary={(loadAvg[0] ?? 0).toFixed(2)}
                secondary={trf('loadSub', {
                  l5: (loadAvg[1] ?? 0).toFixed(2),
                  l15: (loadAvg[2] ?? 0).toFixed(2),
                })}
                data={spark.load}
              />
            </section>

            {/* 2. Workspace Row: Main Tab Panel + Collapsible Right "This server" Panel */}
            <div className={cn('flex min-h-0 flex-1 gap-3', isMobile ? 'min-h-[440px] shrink-0' : 'overflow-hidden')}>
              {/* Left Main Content Panel */} 
              <div className={cn(chromePanel(isDark), 'flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden')}>
                {loading && !stats ? (
                  <div className="flex flex-1 items-center justify-center gap-2 text-sm opacity-70">
                    <Icons.Loader2 className="h-4 w-4 animate-spin" />
                    <span>{tr.loadingRealtime}</span>
                  </div>
                ) : null}

                {/* ── TAB: PROCESSES ── */}
                {(!loading || stats) && activeTab === 'processes' ? (
                  <>
                    <div
                      className={cn(
                        'flex shrink-0 flex-wrap items-center justify-between gap-2 border-b px-3.5 py-2',
                        isDark ? 'border-slate-800' : 'border-slate-200/90',
                      )}
                    >
                      <div className="flex flex-wrap items-center gap-2 text-xs">
                        <span className={cn('whitespace-nowrap font-semibold tabular-nums', isDark ? 'text-slate-200' : 'text-slate-800')}>
                          {groupedMode
                            ? trf('groupsCount', { n: processGroups.length })
                            : trf('processesCount', { n: filteredProcesses.length })}
                        </span>
                        <div
                          className={cn(
                            'inline-flex rounded-lg border p-0.5',
                            isDark ? 'border-slate-700 bg-slate-900' : 'border-slate-200 bg-slate-100/80',
                          )}
                        >
                          <button
                            type="button"
                            onClick={() => setGroupedMode(true)}
                            className={cn(
                              'inline-flex items-center gap-1 whitespace-nowrap rounded-md px-2 py-0.5 text-[0.6875rem] font-medium transition-colors',
                              groupedMode
                                ? isDark
                                  ? 'bg-slate-700 text-white'
                                  : 'bg-white text-slate-900 shadow-sm'
                                : isDark
                                  ? 'text-slate-400 hover:text-slate-200'
                                  : 'text-slate-600 hover:text-slate-900',
                            )}
                          >
                            <Icons.Layers className="h-3 w-3" />
                            {tr.groupedView}
                          </button>
                          <button
                            type="button"
                            onClick={() => setGroupedMode(false)}
                            className={cn(
                              'inline-flex items-center gap-1 whitespace-nowrap rounded-md px-2 py-0.5 text-[0.6875rem] font-medium transition-colors',
                              !groupedMode
                                ? isDark
                                  ? 'bg-slate-700 text-white'
                                  : 'bg-white text-slate-900 shadow-sm'
                                : isDark
                                  ? 'text-slate-400 hover:text-slate-200'
                                  : 'text-slate-600 hover:text-slate-900',
                            )}
                          >
                            <Icons.List className="h-3 w-3" />
                            {tr.flatView}
                          </button>
                        </div>
                      </div>

                      {selectedPids.size > 0 ? (
                        <div className="flex flex-wrap items-center gap-1.5 text-xs">
                          <span className={cn('font-medium tabular-nums', isDark ? 'text-sky-300' : 'text-sky-700')}>
                            {trf('selectedCount', { n: selectedPids.size })}
                          </span>
                          <button
                            type="button"
                            disabled={!isSuperadmin || actionLoading !== null}
                            onClick={() => openBatchSignal('term')}
                            title={!isSuperadmin ? tr.adminOnlyHint : tr.batchStop}
                            className={cn(
                              'inline-flex items-center gap-1 rounded-md px-2 py-1 text-[0.6875rem] font-medium transition-colors disabled:opacity-45',
                              isDark
                                ? 'bg-amber-500/20 text-amber-200 hover:bg-amber-500/30'
                                : 'bg-amber-100 text-amber-800 hover:bg-amber-200',
                            )}
                          >
                            <Icons.Square className="h-3 w-3" />
                            {tr.batchStop}
                          </button>
                          <button
                            type="button"
                            disabled={!isSuperadmin || actionLoading !== null}
                            onClick={() => openBatchSignal('kill')}
                            title={!isSuperadmin ? tr.adminOnlyHint : tr.batchKill}
                            className={cn(
                              'inline-flex items-center gap-1 rounded-md px-2 py-1 text-[0.6875rem] font-medium transition-colors disabled:opacity-45',
                              isDark
                                ? 'bg-rose-500/20 text-rose-200 hover:bg-rose-500/30'
                                : 'bg-rose-100 text-rose-700 hover:bg-rose-200',
                            )}
                          >
                            <Icons.Skull className="h-3 w-3" />
                            {tr.batchKill}
                          </button>
                          <button
                            type="button"
                            onClick={() => setSelectedPids(new Set())}
                            className={cn(
                              'rounded-md px-2 py-1 text-[0.6875rem]',
                              isDark ? 'text-slate-400 hover:bg-slate-800' : 'text-slate-500 hover:bg-slate-100',
                            )}
                          >
                            {tr.clearSelection}
                          </button>
                        </div>
                      ) : null}
                    </div>

                    <div className="min-h-0 flex-1 overflow-y-auto overflow-x-hidden">
                      <table className="w-full table-fixed border-collapse text-left text-xs">
                        <thead
                          className={cn(
                            'sticky top-0 z-10 border-b',
                            isDark ? 'border-slate-800 bg-slate-900/95' : 'border-slate-200 bg-slate-50/95',
                          )}
                        >
                          <tr>
                            <th className="w-8 px-1.5 py-2" />
                            <SortTh field="name" label={tr.colName} />
                            <SortTh field="pid" label={tr.colPid} align="right" className={cn(pidColClass, 'w-[78px]')} />
                            <SortTh field="username" label={tr.colUser} className={cn(userColClass, 'w-20')} />
                            <SortTh field="cpu_percent" label={tr.colCpu} align="right" className={isMobile ? 'w-[60px]' : 'w-[68px]'} />
                            <SortTh field="rss" label={tr.colMem} align="right" className={isMobile ? 'w-[70px]' : 'w-[78px]'} />
                            <SortTh field="num_threads" label={tr.colThreads} align="right" className={cn(threadsColClass, 'w-14')} />
                            <SortTh field="status" label={tr.colState} className={cn(stateColClass, 'w-[82px]')} />
                            <th aria-label={tr.colActions} title={tr.colActions} className={cn(isMobile ? 'w-[44px]' : 'w-[80px]', 'overflow-hidden px-1 py-2 text-right text-[0.6875rem] font-semibold', isDark ? 'text-slate-400' : 'text-slate-500')}>
                              {isMobile ? '' : tr.colActions}
                            </th>
                          </tr>
                        </thead>
                        <tbody className={cn('divide-y', isDark ? 'divide-slate-800/80' : 'divide-slate-100')}>
                          {groupedMode ? (
                            processGroups.length === 0 ? (
                              <tr>
                                <td colSpan={9} className="py-10 text-center text-xs opacity-60">
                                  {tr.noProcessesMatch}
                                </td>
                              </tr>
                            ) : (
                              processGroups.flatMap((grp) => {
                                const isExpanded = Boolean(expandedGroups[grp.group]);
                                const selectableChildren = grp.children.filter((c) => !c.protected);
                                const allChecked =
                                  selectableChildren.length > 0 &&
                                  selectableChildren.every((c) => selectedPids.has(c.pid));
                                const someChecked =
                                  !allChecked && selectableChildren.some((c) => selectedPids.has(c.pid));
                                const singleChild = grp.count === 1 ? grp.children[0] : null;

                                const groupRow = (
                                  <tr
                                    key={`grp-${grp.group}`}
                                    className={cn(
                                      'transition-colors',
                                      isDark ? 'hover:bg-slate-800/50' : 'hover:bg-slate-50',
                                      singleChild && highlightPid === singleChild.pid
                                        ? isDark
                                          ? 'bg-sky-500/20'
                                          : 'bg-sky-50'
                                        : '',
                                    )}
                                  >
                                    <td className="px-1.5 py-2">
                                      <input
                                        type="checkbox"
                                        disabled={selectableChildren.length === 0}
                                        checked={allChecked}
                                        ref={(el) => {
                                          if (el) el.indeterminate = someChecked;
                                        }}
                                        onChange={() => toggleSelectGroup(grp.children)}
                                        className="h-3.5 w-3.5 rounded border-slate-400 accent-sky-600"
                                      />
                                    </td>
                                    <td className="overflow-hidden px-1.5 py-2">
                                      <div className="flex items-center gap-1.5 min-w-0">
                                        {grp.count > 1 ? (
                                          <button
                                            type="button"
                                            onClick={() =>
                                              setExpandedGroups((prev) => ({
                                                ...prev,
                                                [grp.group]: !prev[grp.group],
                                              }))
                                            }
                                            className={cn(
                                              'rounded p-0.5',
                                              isDark ? 'text-slate-400 hover:bg-slate-700' : 'text-slate-500 hover:bg-slate-200',
                                            )}
                                            aria-label="Toggle group"
                                          >
                                            {isExpanded ? (
                                              <Icons.ChevronDown className="h-3.5 w-3.5" />
                                            ) : (
                                              <Icons.ChevronRight className="h-3.5 w-3.5" />
                                            )}
                                          </button>
                                        ) : (
                                          <span className="w-4 shrink-0" />
                                        )}
                                        <button
                                          type="button"
                                          onClick={() => {
                                            if (singleChild) {
                                              setDetailPreview(singleChild);
                                              setDetailPid(singleChild.pid);
                                            } else {
                                              setExpandedGroups((prev) => ({
                                                ...prev,
                                                [grp.group]: !prev[grp.group],
                                              }));
                                            }
                                          }}
                                          className={cn(
                                            'truncate text-left font-medium hover:underline',
                                            isDark ? 'text-slate-100' : 'text-slate-900',
                                          )}
                                          title={singleChild?.cmdline_preview || grp.group}
                                        >
                                          {grp.group}
                                        </button>
                                        {grp.count > 1 ? (
                                          <span
                                            className={cn(
                                              'shrink-0 rounded-full px-1.5 py-0.5 text-[0.625rem] font-semibold tabular-nums',
                                              isDark ? 'bg-slate-800 text-slate-300' : 'bg-slate-200/80 text-slate-700',
                                            )}
                                          >
                                            {grp.count}
                                          </span>
                                        ) : null}
                                        {grp.protected ? (
                                          <Icons.Shield
                                            className="h-3 w-3 shrink-0 text-amber-500"
                                            aria-label={tr.protectedBadge}
                                          />
                                        ) : null}
                                      </div>
                                    {isMobile && singleChild ? <div className={cn('pl-5 font-mono text-[0.625rem]', isDark ? 'text-slate-400' : 'text-slate-500')}>PID {singleChild.pid}</div> : null}</td>
                                    <td className={cn('px-1.5 py-2 text-right font-mono tabular-nums truncate', pidColClass, isDark ? 'text-slate-400' : 'text-slate-500')}>
                                      {singleChild ? singleChild.pid : '—'}
                                    </td>
                                    <td className={cn(userColClass, 'max-w-[96px] truncate px-1.5 py-2', isDark ? 'text-slate-400' : 'text-slate-600')}>
                                      {grp.users.join(', ') || tr.na}
                                    </td>
                                    <td className={cn('px-1.5 py-2 text-right font-mono tabular-nums font-medium', grp.cpu_percent >= 50 ? 'text-rose-500' : isDark ? 'text-slate-200' : 'text-slate-800')}>
                                      {grp.cpu_percent.toFixed(1)}%
                                    </td>
                                    <td className={cn('whitespace-nowrap px-1.5 py-2 text-right font-mono tabular-nums', isDark ? 'text-slate-300' : 'text-slate-700')}>
                                      {formatBytes(grp.rss)}
                                    </td>
                                    <td className={cn(threadsColClass, 'px-1.5 py-2 text-right font-mono tabular-nums', isDark ? 'text-slate-400' : 'text-slate-500')}>
                                      {grp.num_threads}
                                    </td>
                                    <td className={cn(stateColClass, 'px-1.5 py-2')}>
                                      <span
                                        className={cn(
                                          'inline-flex max-w-full truncate rounded px-1 py-0.5 text-[0.625rem] font-medium',
                                          stateBadgeClass(grp.has_running ? 'running' : singleChild?.status || 'sleeping'),
                                        )}
                                      >
                                        {grp.has_running ? 'running' : singleChild?.status || 'sleeping'}
                                      </span>
                                    </td>
                                    <td className="whitespace-nowrap px-1 py-2 text-right">
                                      {singleChild ? (
                                        <div className="inline-flex items-center gap-0">
                                          <button
                                            type="button"
                                            onClick={() => {
                                              setDetailPreview(singleChild);
                                              setDetailPid(singleChild.pid);
                                            }}
                                            title={tr.details}
                                            className={cn(
                                              'rounded p-1',
                                              isDark ? 'text-slate-400 hover:bg-slate-700 hover:text-slate-100' : 'text-slate-500 hover:bg-slate-200 hover:text-slate-900',
                                            )}
                                          >
                                            <Icons.Info className="h-3.5 w-3.5" />
                                          </button>
                                          <button
                                            type="button"
                                            disabled={!isSuperadmin || Boolean(singleChild.protected)}
                                            onClick={() =>
                                              setSignalModal({
                                                pids: [singleChild.pid],
                                                skippedProtected: 0,
                                                label: singleChild.name,
                                                signal: 'term',
                                              })
                                            }
                                            title={singleChild.protected ? tr.protectedBadge : !isSuperadmin ? tr.adminOnlyHint : tr.gracefulEnd}
                                            style={isMobile ? { display: 'none' } : undefined} className="rounded p-1 text-amber-500 hover:bg-amber-500/15 disabled:opacity-30"
                                          >
                                            <Icons.Square className="h-3.5 w-3.5" />
                                          </button>
                                          <button
                                            type="button"
                                            disabled={!isSuperadmin || Boolean(singleChild.protected)}
                                            onClick={() =>
                                              setSignalModal({
                                                pids: [singleChild.pid],
                                                skippedProtected: 0,
                                                label: singleChild.name,
                                                signal: 'kill',
                                              })
                                            }
                                            title={singleChild.protected ? tr.protectedBadge : !isSuperadmin ? tr.adminOnlyHint : tr.forceKill}
                                            style={isMobile ? { display: 'none' } : undefined} className="rounded p-1 text-rose-500 hover:bg-rose-500/15 disabled:opacity-30"
                                          >
                                            <Icons.Skull className="h-3.5 w-3.5" />
                                          </button>
                                        </div>
                                      ) : (
                                        <button
                                          type="button"
                                          onClick={() =>
                                            setExpandedGroups((prev) => ({
                                              ...prev,
                                              [grp.group]: !prev[grp.group],
                                            }))
                                          }
                                          className={cn(
                                            'rounded px-1.5 py-0.5 text-[0.6875rem]',
                                            isDark ? 'text-slate-400 hover:bg-slate-800' : 'text-slate-500 hover:bg-slate-100',
                                          )}
                                        >
                                          {isExpanded ? '−' : `+${grp.count}`}
                                        </button>
                                      )}
                                    </td>
                                  </tr>
                                );

                                if (!isExpanded || grp.count <= 1) return [groupRow];

                                const childRows = grp.children.map((p) => (
                                  <tr
                                    key={`pid-${p.pid}`}
                                    className={cn(
                                      isDark ? 'bg-slate-900/60 hover:bg-slate-800/60' : 'bg-slate-50/70 hover:bg-slate-100/80',
                                    )}
                                  >
                                    <td className="px-1.5 py-1.5 pl-4">
                                      <input
                                        type="checkbox"
                                        disabled={Boolean(p.protected)}
                                        checked={selectedPids.has(p.pid)}
                                        onChange={() => toggleSelectPid(p.pid)}
                                        className="h-3.5 w-3.5 rounded border-slate-400 accent-sky-600"
                                      />
                                    </td>
                                    <td className="overflow-hidden py-1.5 pl-5 pr-1.5">
                                      <button
                                        type="button"
                                        onClick={() => {
                                          setDetailPreview(p);
                                          setDetailPid(p.pid);
                                        }}
                                        className={cn(
                                          'block max-w-full truncate text-left hover:underline',
                                          isDark ? 'text-slate-300' : 'text-slate-700',
                                        )}
                                        title={p.cmdline_preview || p.name}
                                      >
                                        {p.name}
                                      </button>
                                      {p.cmdline_preview ? (
                                        <p className={cn('truncate font-mono text-[0.625rem]', isDark ? 'text-slate-500' : 'text-slate-400')}>
                                          {p.cmdline_preview}
                                        </p>
                                      ) : null}
                                    {isMobile ? <div className={cn('font-mono text-[0.625rem]', isDark ? 'text-slate-400' : 'text-slate-500')}>PID {p.pid}</div> : null}</td>
                                    <td className={cn('px-1.5 py-1.5 text-right font-mono tabular-nums truncate', pidColClass, isDark ? 'text-slate-400' : 'text-slate-500')}>
                                      {p.pid}
                                    </td>
                                    <td className={cn(userColClass, 'max-w-[96px] truncate px-1.5 py-1.5', isDark ? 'text-slate-400' : 'text-slate-600')}>
                                      {p.username || tr.na}
                                    </td>
                                    <td className={cn('whitespace-nowrap px-1.5 py-1.5 text-right font-mono tabular-nums', isDark ? 'text-slate-300' : 'text-slate-700')}>
                                      {(p.cpu_percent || 0).toFixed(1)}%
                                    </td>
                                    <td className={cn('whitespace-nowrap px-1.5 py-1.5 text-right font-mono tabular-nums', isDark ? 'text-slate-300' : 'text-slate-700')}>
                                      {formatBytes(p.rss || 0)}
                                    </td>
                                    <td className={cn(threadsColClass, 'px-1.5 py-1.5 text-right font-mono tabular-nums', isDark ? 'text-slate-500' : 'text-slate-400')}>
                                      {p.num_threads ?? tr.na}
                                    </td>
                                    <td className={cn(stateColClass, 'px-1.5 py-1.5')}>
                                      <span className={cn('inline-flex max-w-full truncate rounded px-1 py-0.5 text-[0.625rem] font-medium', stateBadgeClass(p.status || ''))}>
                                        {p.status || tr.na}
                                      </span>
                                    </td>
                                    <td className="whitespace-nowrap px-1 py-1.5 text-right">
                                      <div className="inline-flex items-center gap-0">
                                        <button
                                          type="button"
                                          onClick={() => {
                                            setDetailPreview(p);
                                            setDetailPid(p.pid);
                                          }}
                                          title={tr.details}
                                          className={cn('rounded p-1', isDark ? 'text-slate-400 hover:bg-slate-700' : 'text-slate-500 hover:bg-slate-200')}
                                        >
                                          <Icons.Info className="h-3.5 w-3.5" />
                                        </button>
                                        <button
                                          type="button"
                                          disabled={!isSuperadmin || Boolean(p.protected)}
                                          onClick={() =>
                                            setSignalModal({ pids: [p.pid], skippedProtected: 0, label: p.name, signal: 'term' })
                                          }
                                          title={p.protected ? tr.protectedBadge : tr.gracefulEnd}
                                          style={isMobile ? { display: 'none' } : undefined} className="rounded p-1 text-amber-500 hover:bg-amber-500/15 disabled:opacity-30"
                                        >
                                          <Icons.Square className="h-3.5 w-3.5" />
                                        </button>
                                        <button
                                          type="button"
                                          disabled={!isSuperadmin || Boolean(p.protected)}
                                          onClick={() =>
                                            setSignalModal({ pids: [p.pid], skippedProtected: 0, label: p.name, signal: 'kill' })
                                          }
                                          title={p.protected ? tr.protectedBadge : tr.forceKill}
                                          style={isMobile ? { display: 'none' } : undefined} className="rounded p-1 text-rose-500 hover:bg-rose-500/15 disabled:opacity-30"
                                        >
                                          <Icons.Skull className="h-3.5 w-3.5" />
                                        </button>
                                      </div>
                                    </td>
                                  </tr>
                                ));

                                return [groupRow, ...childRows];
                              })
                            )
                          ) : filteredProcesses.length === 0 ? (
                            <tr>
                              <td colSpan={9} className="py-10 text-center text-xs opacity-60">
                                {tr.noProcessesMatch}
                              </td>
                            </tr>
                          ) : (
                            filteredProcesses.map((p) => (
                              <tr
                                key={p.pid}
                                className={cn(
                                  'transition-colors',
                                  highlightPid === p.pid
                                    ? isDark
                                      ? 'bg-sky-500/20'
                                      : 'bg-sky-50'
                                    : isDark
                                      ? 'hover:bg-slate-800/50'
                                      : 'hover:bg-slate-50',
                                )}
                              >
                                <td className="px-1.5 py-2">
                                  <input
                                    type="checkbox"
                                    disabled={Boolean(p.protected)}
                                    checked={selectedPids.has(p.pid)}
                                    onChange={() => toggleSelectPid(p.pid)}
                                    className="h-3.5 w-3.5 rounded border-slate-400 accent-sky-600"
                                  />
                                </td>
                                <td className="overflow-hidden px-1.5 py-2">
                                  <div className="flex items-center gap-1.5 min-w-0">
                                    <button
                                      type="button"
                                      onClick={() => {
                                        setDetailPreview(p);
                                        setDetailPid(p.pid);
                                      }}
                                      className={cn(
                                        'truncate text-left font-medium hover:underline',
                                        isDark ? 'text-slate-100' : 'text-slate-900',
                                      )}
                                      title={p.cmdline_preview || p.name}
                                    >
                                      {p.name}
                                    </button>
                                    {p.protected ? (
                                      <Icons.Shield className="h-3 w-3 shrink-0 text-amber-500" aria-label={tr.protectedBadge} />
                                    ) : null}
                                  </div>
                                  {p.cmdline_preview ? (
                                    <p className={cn('truncate font-mono text-[0.625rem]', isDark ? 'text-slate-500' : 'text-slate-400')}>
                                      {p.cmdline_preview}
                                    </p>
                                  ) : null}
                                {isMobile ? <div className={cn('font-mono text-[0.625rem]', isDark ? 'text-slate-400' : 'text-slate-500')}>PID {p.pid}</div> : null}</td>
                                <td className={cn('px-1.5 py-2 text-right font-mono tabular-nums truncate', pidColClass, isDark ? 'text-slate-400' : 'text-slate-500')}>
                                  {p.pid}
                                </td>
                                <td className={cn(userColClass, 'max-w-[96px] truncate px-1.5 py-2', isDark ? 'text-slate-400' : 'text-slate-600')}>
                                  {p.username || tr.na}
                                </td>
                                <td className={cn('px-1.5 py-2 text-right font-mono tabular-nums font-medium', (p.cpu_percent || 0) >= 50 ? 'text-rose-500' : isDark ? 'text-slate-200' : 'text-slate-800')}>
                                  {(p.cpu_percent || 0).toFixed(1)}%
                                </td>
                                <td className={cn('whitespace-nowrap px-1.5 py-2 text-right font-mono tabular-nums', isDark ? 'text-slate-300' : 'text-slate-700')}>
                                  {formatBytes(p.rss || 0)}
                                </td>
                                <td className={cn(threadsColClass, 'px-1.5 py-2 text-right font-mono tabular-nums', isDark ? 'text-slate-400' : 'text-slate-500')}>
                                  {p.num_threads ?? tr.na}
                                </td>
                                <td className={cn(stateColClass, 'px-1.5 py-2')}>
                                  <span className={cn('inline-flex max-w-full truncate rounded px-1 py-0.5 text-[0.625rem] font-medium', stateBadgeClass(p.status || ''))}>
                                    {p.status || tr.na}
                                  </span>
                                </td>
                                <td className="whitespace-nowrap px-1 py-2 text-right">
                                  <div className="inline-flex items-center gap-0">
                                    <button
                                      type="button"
                                      onClick={() => {
                                        setDetailPreview(p);
                                        setDetailPid(p.pid);
                                      }}
                                      title={tr.details}
                                      className={cn('rounded p-1', isDark ? 'text-slate-400 hover:bg-slate-700' : 'text-slate-500 hover:bg-slate-200')}
                                    >
                                      <Icons.Info className="h-3.5 w-3.5" />
                                    </button>
                                    <button
                                      type="button"
                                      disabled={!isSuperadmin || Boolean(p.protected)}
                                      onClick={() =>
                                        setSignalModal({ pids: [p.pid], skippedProtected: 0, label: p.name, signal: 'term' })
                                      }
                                      title={p.protected ? tr.protectedBadge : !isSuperadmin ? tr.adminOnlyHint : tr.gracefulEnd}
                                      style={isMobile ? { display: 'none' } : undefined} className="rounded p-1 text-amber-500 hover:bg-amber-500/15 disabled:opacity-30"
                                    >
                                      <Icons.Square className="h-3.5 w-3.5" />
                                    </button>
                                    <button
                                      type="button"
                                      disabled={!isSuperadmin || Boolean(p.protected)}
                                      onClick={() =>
                                        setSignalModal({ pids: [p.pid], skippedProtected: 0, label: p.name, signal: 'kill' })
                                      }
                                      title={p.protected ? tr.protectedBadge : !isSuperadmin ? tr.adminOnlyHint : tr.forceKill}
                                      style={isMobile ? { display: 'none' } : undefined} className="rounded p-1 text-rose-500 hover:bg-rose-500/15 disabled:opacity-30"
                                    >
                                      <Icons.Skull className="h-3.5 w-3.5" />
                                    </button>
                                  </div>
                                </td>
                              </tr>
                            ))
                          )}
                        </tbody>
                      </table>
                    </div>
                  </>
                ) : null}

                {/* ── TAB: CONNECTIONS ── */}
                {activeTab === 'connections' ? (
                  <>
                    <div
                      className={cn(
                        'flex shrink-0 flex-wrap items-center justify-between gap-2 border-b px-3.5 py-2',
                        isDark ? 'border-slate-800' : 'border-slate-200/90',
                      )}
                    >
                      <div className="flex flex-wrap items-center gap-1">
                        <button type="button" onClick={() => setConnFilter('listening')} className={pillBtn(connFilter === 'listening')}>
                          {tr.listeningOnly} ({connData?.listening_count ?? 0})
                        </button>
                        <button type="button" onClick={() => setConnFilter('established')} className={pillBtn(connFilter === 'established')}>
                          {tr.establishedOnly} ({connData?.established_count ?? 0})
                        </button>
                        <button type="button" onClick={() => setConnFilter('all')} className={pillBtn(connFilter === 'all')}>
                          {tr.allConnections} ({connData?.total ?? 0})
                        </button>
                      </div>
                      {connLoading ? <Icons.Loader2 className="h-3.5 w-3.5 animate-spin opacity-60" /> : null}
                    </div>

                    <div className="min-h-0 flex-1 overflow-y-auto overflow-x-hidden">
                      <table className="w-full table-fixed border-collapse text-left text-xs">
                        <thead
                          className={cn(
                            'sticky top-0 z-10 border-b',
                            isDark ? 'border-slate-800 bg-slate-900/95' : 'border-slate-200 bg-slate-50/95',
                          )}
                        >
                          <tr className={cn('text-[0.6875rem] font-semibold', isDark ? 'text-slate-400' : 'text-slate-500')}>
                            <th className={cn('w-[78px] px-1.5 py-2', isMobile && 'w-[52px]')}>{tr.colProto}</th>
                            <th className="px-1.5 py-2">{tr.colLocal}</th>
                            <th className={cn(tableWidth >= 560 && connFilter !== 'listening' ? 'table-cell' : 'hidden', 'px-1.5 py-2')}>{tr.colRemote}</th>
                            <th className={cn(isMobile ? 'hidden' : 'table-cell', 'w-24 px-1.5 py-2')}>{tr.colState}</th>
                            <th className="px-1.5 py-2">{tr.colProcess}</th>
                            <th aria-label={tr.colActions} className={cn('px-1.5 py-2 text-right', isMobile ? 'w-[44px]' : 'w-[88px]')}>{isMobile ? '' : tr.colActions}</th>
                          </tr>
                        </thead>
                        <tbody className={cn('divide-y', isDark ? 'divide-slate-800/80' : 'divide-slate-100')}>
                          {filteredConnections.length === 0 ? (
                            <tr>
                              <td colSpan={6} className="py-10 text-center text-xs opacity-60">
                                {tr.noConnections}
                              </td>
                            </tr>
                          ) : (
                            filteredConnections.map((c, idx) => (
                              <tr
                                key={`${c.protocol}-${c.local_address}:${c.local_port}-${c.remote_address}:${c.remote_port}-${idx}`}
                                className={cn(isDark ? 'hover:bg-slate-800/50' : 'hover:bg-slate-50')}
                              >
                                <td className="px-1.5 py-2">
                                  <span
                                    className={cn(
                                      'inline-flex rounded px-1.5 py-0.5 font-mono text-[0.625rem] font-semibold',
                                      c.protocol.startsWith('TCP')
                                        ? isDark
                                          ? 'bg-sky-500/20 text-sky-300'
                                          : 'bg-sky-100 text-sky-700'
                                        : isDark
                                          ? 'bg-violet-500/20 text-violet-300'
                                          : 'bg-violet-100 text-violet-700',
                                    )}
                                  >
                                    {c.protocol}
                                  </span>
                                </td>
                                <td className={cn('break-all px-1.5 py-2 font-mono tabular-nums', isDark ? 'text-slate-100' : 'text-slate-900')}>
                                  {c.local_address}
                                  {c.local_port !== null ? (
                                    <span className={cn('font-semibold', isDark ? 'text-sky-400' : 'text-sky-600')}>
                                      :{c.local_port}
                                    </span>
                                  ) : null}
                                </td>
                                <td className={cn(tableWidth >= 560 && connFilter !== 'listening' ? 'table-cell' : 'hidden', 'break-all px-1.5 py-2 font-mono tabular-nums', isDark ? 'text-slate-400' : 'text-slate-500')}>
                                  {c.remote_address}
                                  {c.remote_port !== null ? `:${c.remote_port}` : ''}
                                </td>
                                <td className={cn(isMobile ? 'hidden' : 'table-cell', 'overflow-hidden px-1.5 py-2')}>
                                  <span title={c.state} className={cn('inline-block max-w-full truncate rounded px-1.5 py-0.5 text-[0.625rem] font-medium', stateBadgeClass(c.state))}>
                                    {c.state}
                                  </span>
                                </td>
                                <td className="px-1.5 py-2">
                                  {c.pid ? (
                                    <div className="flex flex-wrap items-center gap-x-1.5 break-all">
                                      <span className={cn('font-medium', isDark ? 'text-slate-200' : 'text-slate-800')}>
                                        {c.process_name || `pid-${c.pid}`}
                                      </span>
                                      <span className={cn('font-mono text-[0.6875rem]', isDark ? 'text-slate-500' : 'text-slate-400')}>
                                        #{c.pid}
                                      </span>
                                    </div>
                                  ) : (
                                    <span className="opacity-45">{tr.na}</span>
                                  )}
                                </td>
                                <td className="px-1 py-2 text-right">
                                  {c.pid ? (
                                    <button
                                      type="button"
                                      onClick={() => jumpToProcess(c.pid!)}
                                      title={tr.jumpToProcess}
                                      aria-label={tr.jumpToProcess}
                                      className={cn(
                                        'inline-flex whitespace-nowrap items-center gap-1 rounded-md px-2 py-1 text-[0.6875rem] font-medium transition-colors',
                                        isDark
                                          ? 'bg-slate-800 text-sky-300 hover:bg-slate-700'
                                          : 'bg-slate-100 text-sky-700 hover:bg-slate-200',
                                      )}
                                    >
                                      {!isMobile ? <span>{tr.jumpToProcess}</span> : null}
                                      <Icons.ArrowUpRight className="h-3 w-3" />
                                    </button>
                                  ) : null}
                                </td>
                              </tr>
                            ))
                          )}
                        </tbody>
                      </table>
                    </div>
                  </>
                ) : null}

                {/* ── TAB: SERVICES (systemd) ── */}
                {activeTab === 'services' ? (
                  servicesData && !servicesData.available ? (
                    <div className="flex flex-1 flex-col items-center justify-center gap-3 p-8 text-center">
                      <div className={cn('flex h-12 w-12 items-center justify-center rounded-full', isDark ? 'bg-slate-800' : 'bg-slate-100')}>
                        <Icons.ServerOff className={cn('h-6 w-6', isDark ? 'text-slate-400' : 'text-slate-500')} />
                      </div>
                      <h3 className={cn('text-sm font-semibold', isDark ? 'text-slate-100' : 'text-slate-900')}>
                        {tr.systemdUnavailableTitle}
                      </h3>
                      <p className={cn('max-w-md text-xs leading-relaxed', isDark ? 'text-slate-400' : 'text-slate-500')}>
                        {tr.systemdUnavailableBody}
                      </p>
                      {servicesData.reason ? (
                        <p className={cn('rounded-md px-2.5 py-1 font-mono text-[0.6875rem]', isDark ? 'bg-slate-900 text-slate-400' : 'bg-slate-100 text-slate-600')}>
                          {servicesData.reason}
                        </p>
                      ) : null}
                    </div>
                  ) : (
                    <>
                      <div
                        className={cn(
                          'flex shrink-0 flex-wrap items-center justify-between gap-2 border-b px-3.5 py-2',
                          isDark ? 'border-slate-800' : 'border-slate-200/90',
                        )}
                      >
                        <div className="flex flex-wrap items-center gap-1">
                          <button type="button" onClick={() => setServicesFilter('all')} className={pillBtn(servicesFilter === 'all')}>
                            {tr.servicesAll} ({servicesData?.items.length ?? 0})
                          </button>
                          <button type="button" onClick={() => setServicesFilter('active')} className={pillBtn(servicesFilter === 'active')}>
                            {tr.servicesActive}
                          </button>
                          <button type="button" onClick={() => setServicesFilter('failed')} className={pillBtn(servicesFilter === 'failed')}>
                            {tr.servicesFailed}
                          </button>
                          <button type="button" onClick={() => setServicesFilter('enabled')} className={pillBtn(servicesFilter === 'enabled')}>
                            {tr.servicesEnabled}
                          </button>
                        </div>
                        {servicesLoading ? <Icons.Loader2 className="h-3.5 w-3.5 animate-spin opacity-60" /> : null}
                      </div>

                      <div className="min-h-0 flex-1 overflow-auto">
                        <table className="w-full border-collapse text-left text-xs">
                          <thead
                            className={cn(
                              'sticky top-0 z-10 border-b',
                              isDark ? 'border-slate-800 bg-slate-900/95' : 'border-slate-200 bg-slate-50/95',
                            )}
                          >
                            <tr className={cn('text-[0.6875rem] font-semibold uppercase tracking-wide', isDark ? 'text-slate-400' : 'text-slate-500')}>
                              <th className="px-3 py-2">{tr.colService}</th>
                              <th className="px-3 py-2">{tr.colActiveState}</th>
                              <th className="hidden sm:table-cell px-3 py-2">{tr.colBootState}</th>
                              <th className="px-3 py-2 text-right">{tr.colActions}</th>
                            </tr>
                          </thead>
                          <tbody className={cn('divide-y', isDark ? 'divide-slate-800/80' : 'divide-slate-100')}>
                            {filteredServices.length === 0 ? (
                              <tr>
                                <td colSpan={4} className="py-10 text-center text-xs opacity-60">
                                  {tr.noServicesMatch}
                                </td>
                              </tr>
                            ) : (
                              filteredServices.map((svc) => {
                                const isActive = svc.active_state === 'active';
                                const isEnabled = svc.enabled_state === 'enabled';
                                return (
                                  <tr key={svc.unit} className={cn(isDark ? 'hover:bg-slate-800/50' : 'hover:bg-slate-50')}>
                                    <td className="max-w-[280px] px-3 py-2">
                                      <div className="flex items-center gap-1.5 min-w-0">
                                        <span className={cn('truncate font-mono font-semibold', isDark ? 'text-slate-100' : 'text-slate-900')}>
                                          {svc.name}
                                        </span>
                                        {svc.protected ? (
                                          <span
                                            title={tr.protectedServiceTip}
                                            className={cn(
                                              'inline-flex shrink-0 items-center gap-0.5 rounded px-1.5 py-0.5 text-[0.6rem] font-medium',
                                              isDark ? 'bg-amber-500/20 text-amber-300' : 'bg-amber-100 text-amber-700',
                                            )}
                                          >
                                            <Icons.Shield className="h-2.5 w-2.5" />
                                            {tr.protectedBadge}
                                          </span>
                                        ) : null}
                                      </div>
                                      {svc.description ? (
                                        <p className={cn('truncate text-[0.6875rem]', isDark ? 'text-slate-400' : 'text-slate-500')}>
                                          {svc.description}
                                        </p>
                                      ) : null}
                                    </td>
                                    <td className="whitespace-nowrap px-3 py-2">
                                      <span className={cn('inline-flex rounded px-1.5 py-0.5 text-[0.625rem] font-medium', stateBadgeClass(svc.active_state))}>
                                        {svc.active_state}
                                        {svc.sub_state ? ` (${svc.sub_state})` : ''}
                                      </span>
                                    </td>
                                    <td className="hidden sm:table-cell whitespace-nowrap px-3 py-2">
                                      <span
                                        className={cn(
                                          'inline-flex rounded px-1.5 py-0.5 text-[0.625rem] font-medium',
                                          isEnabled
                                            ? isDark
                                              ? 'bg-sky-500/20 text-sky-300'
                                              : 'bg-sky-100 text-sky-700'
                                            : isDark
                                              ? 'bg-slate-800 text-slate-400'
                                              : 'bg-slate-100 text-slate-600',
                                        )}
                                      >
                                        {svc.enabled_state}
                                      </span>
                                    </td>
                                    <td className="px-3 py-2 text-right">
                                      <div className="flex flex-wrap items-center justify-end gap-1">
                                        {!isActive ? (
                                          <button
                                            type="button"
                                            disabled={!isSuperadmin || actionLoading !== null}
                                            onClick={() => handleServiceActionClick(svc, 'start')}
                                            title={!isSuperadmin ? tr.adminOnlyHint : tr.start}
                                            className="rounded px-2 py-1 text-[0.6875rem] font-medium text-emerald-600 hover:bg-emerald-500/15 disabled:opacity-35 dark:text-emerald-400"
                                          >
                                            {tr.start}
                                          </button>
                                        ) : null}
                                        <button
                                          type="button"
                                          disabled={!isSuperadmin || actionLoading !== null}
                                          onClick={() => handleServiceActionClick(svc, 'restart')}
                                          title={!isSuperadmin ? tr.adminOnlyHint : tr.restart}
                                          className="rounded px-2 py-1 text-[0.6875rem] font-medium text-sky-600 hover:bg-sky-500/15 disabled:opacity-35 dark:text-sky-400"
                                        >
                                          {tr.restart}
                                        </button>
                                        {isActive ? (
                                          <button
                                            type="button"
                                            disabled={!isSuperadmin || svc.protected || actionLoading !== null}
                                            onClick={() => handleServiceActionClick(svc, 'stop')}
                                            title={svc.protected ? tr.protectedServiceTip : !isSuperadmin ? tr.adminOnlyHint : tr.stop}
                                            className="rounded px-2 py-1 text-[0.6875rem] font-medium text-rose-600 hover:bg-rose-500/15 disabled:opacity-30 dark:text-rose-400"
                                          >
                                            {tr.stop}
                                          </button>
                                        ) : null}
                                        {isEnabled ? (
                                          <button
                                            type="button"
                                            disabled={!isSuperadmin || svc.protected || actionLoading !== null}
                                            onClick={() => handleServiceActionClick(svc, 'disable')}
                                            title={svc.protected ? tr.protectedServiceTip : !isSuperadmin ? tr.adminOnlyHint : tr.disable}
                                            className={cn(
                                              'inline-block rounded px-2 py-1 text-[0.6875rem] font-medium disabled:opacity-30',
                                              isDark ? 'text-slate-300 hover:bg-slate-800' : 'text-slate-600 hover:bg-slate-100',
                                            )}
                                          >
                                            {tr.disable}
                                          </button>
                                        ) : svc.enabled_state === 'disabled' ? (
                                          <button
                                            type="button"
                                            disabled={!isSuperadmin || actionLoading !== null}
                                            onClick={() => handleServiceActionClick(svc, 'enable')}
                                            title={!isSuperadmin ? tr.adminOnlyHint : tr.enable}
                                            className={cn(
                                              'inline-block rounded px-2 py-1 text-[0.6875rem] font-medium disabled:opacity-30',
                                              isDark ? 'text-slate-300 hover:bg-slate-800' : 'text-slate-600 hover:bg-slate-100',
                                            )}
                                          >
                                            {tr.enable}
                                          </button>
                                        ) : null}
                                      </div>
                                    </td>
                                  </tr>
                                );
                              })
                            )}
                          </tbody>
                        </table>
                      </div>
                    </>
                  )
                ) : null}

                {/* ── TAB: PM2 ── */}
                {activeTab === 'pm2' ? (
                  <>
                    <div
                      className={cn(
                        'flex shrink-0 items-center justify-between gap-2 border-b px-3.5 py-2',
                        isDark ? 'border-slate-800' : 'border-slate-200/90',
                      )}
                    >
                      <div>
                        <p className={cn('text-xs font-semibold', isDark ? 'text-slate-200' : 'text-slate-800')}>
                          {tr.pm2AppProcesses}
                        </p>
                        <p className={cn('text-[0.6875rem]', isDark ? 'text-slate-400' : 'text-slate-500')}>
                          {tr.pm2Subtitle}
                        </p>
                      </div>
                      <button
                        type="button"
                        onClick={fetchPm2}
                        className={cn(
                          'inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1 text-xs font-medium',
                          isDark
                            ? 'border-slate-700 bg-slate-900 text-slate-200 hover:bg-slate-800'
                            : 'border-slate-200 bg-white text-slate-700 hover:bg-slate-50',
                        )}
                      >
                        <Icons.RefreshCw className={cn('h-3 w-3', pm2Loading && 'animate-spin')} />
                        {tr.refreshPm2}
                      </button>
                    </div>

                    <div className="min-h-0 flex-1 overflow-auto">
                      {pm2List.length === 0 ? (
                        <div className="flex h-full flex-col items-center justify-center gap-2 p-8 text-center text-xs opacity-65">
                          <Icons.Layers className="h-8 w-8 opacity-50" />
                          <p>{tr.pm2Empty}</p>
                        </div>
                      ) : (
                        <table className="w-full border-collapse text-left text-xs">
                          <thead
                            className={cn(
                              'sticky top-0 z-10 border-b',
                              isDark ? 'border-slate-800 bg-slate-900/95' : 'border-slate-200 bg-slate-50/95',
                            )}
                          >
                            <tr className={cn('text-[0.6875rem] font-semibold uppercase tracking-wide', isDark ? 'text-slate-400' : 'text-slate-500')}>
                              <th className="px-3 py-2">{tr.appName}</th>
                              <th className="px-3 py-2">{tr.id}</th>
                              <th className="px-3 py-2">{tr.colState}</th>
                              <th className="px-3 py-2 text-right">{tr.colMem}</th>
                              <th className="px-3 py-2 text-right">{tr.colCpu}</th>
                              <th className="hidden sm:table-cell px-3 py-2 text-right">{tr.restarts}</th>
                              <th className="px-3 py-2 text-right">{tr.colActions}</th>
                            </tr>
                          </thead>
                          <tbody className={cn('divide-y', isDark ? 'divide-slate-800/80' : 'divide-slate-100')}>
                            {pm2List.map((app) => {
                              const status = app.pm2_env?.status || 'unknown';
                              return (
                                <tr key={app.pm_id} className={cn(isDark ? 'hover:bg-slate-800/50' : 'hover:bg-slate-50')}>
                                  <td className={cn('px-3 py-2 font-medium', isDark ? 'text-slate-100' : 'text-slate-900')}>
                                    {app.name}
                                  </td>
                                  <td className="px-3 py-2 font-mono">{app.pm_id}</td>
                                  <td className="px-3 py-2">
                                    <span className={cn('inline-flex rounded px-1.5 py-0.5 text-[0.625rem] font-medium', stateBadgeClass(status))}>
                                      {status}
                                    </span>
                                  </td>
                                  <td className="px-3 py-2 text-right font-mono tabular-nums">
                                    {formatBytes(app.monit?.memory || 0)}
                                  </td>
                                  <td className="px-3 py-2 text-right font-mono tabular-nums">
                                    {app.monit?.cpu ?? 0}%
                                  </td>
                                  <td className="hidden sm:table-cell px-3 py-2 text-right font-mono tabular-nums">
                                    {app.pm2_env?.restart_time ?? 0}
                                  </td>
                                  <td className="whitespace-nowrap px-3 py-2 text-right">
                                    <div className="inline-flex items-center gap-1">
                                      {status === 'online' ? (
                                        <button
                                          type="button"
                                          disabled={!isSuperadmin || actionLoading !== null}
                                          onClick={() => handlePm2Action('stop', app.name)}
                                          className="rounded px-2 py-1 text-[0.6875rem] font-medium text-amber-600 hover:bg-amber-500/15 disabled:opacity-35 dark:text-amber-400"
                                        >
                                          {tr.stop}
                                        </button>
                                      ) : (
                                        <button
                                          type="button"
                                          disabled={!isSuperadmin || actionLoading !== null}
                                          onClick={() => handlePm2Action('start', app.name)}
                                          className="rounded px-2 py-1 text-[0.6875rem] font-medium text-emerald-600 hover:bg-emerald-500/15 disabled:opacity-35 dark:text-emerald-400"
                                        >
                                          {tr.start}
                                        </button>
                                      )}
                                      <button
                                        type="button"
                                        disabled={!isSuperadmin || actionLoading !== null}
                                        onClick={() => handlePm2Action('restart', app.name)}
                                        className="rounded px-2 py-1 text-[0.6875rem] font-medium text-sky-600 hover:bg-sky-500/15 disabled:opacity-35 dark:text-sky-400"
                                      >
                                        {tr.restart}
                                      </button>
                                      <button
                                        type="button"
                                        disabled={!isSuperadmin || actionLoading !== null}
                                        onClick={() => handlePm2Action('delete', app.name)}
                                        className="rounded px-2 py-1 text-[0.6875rem] font-medium text-rose-600 hover:bg-rose-500/15 disabled:opacity-35 dark:text-rose-400"
                                      >
                                        {tr.delete}
                                      </button>
                                    </div>
                                  </td>
                                </tr>
                              );
                            })}
                          </tbody>
                        </table>
                      )}
                    </div>
                  </>
                ) : null}
              </div>

              {/* Right Side Panel: "This server" (inline on >= lg, modal on narrow) */}
              {showServerPanel && !isNarrow ? (
                <div className="w-[240px] shrink-0 min-h-0">
                  <ThisServerPanel
                    isDark={isDark}
                    info={serverInfo}
                    tr={tr}
                    onClose={() => setShowServerPanel(false)}
                  />
                </div>
              ) : null}
            </div>
          </div>

          {/* Bottom Status Bar */}
          <footer
            className={cn(
              'flex shrink-0 flex-wrap items-center justify-between gap-x-3 gap-y-1 border-t px-3 py-1.5 text-[0.6875rem] sm:px-4',
              isDark ? 'border-slate-800 bg-slate-950/90 text-slate-400' : 'border-slate-200 bg-white text-slate-500',
            )}
          >
            <div className="flex items-center gap-3 tabular-nums">
              <span className="inline-flex items-center gap-1.5 font-medium">
                <span className={cn('h-2 w-2 rounded-full', paused ? 'bg-amber-500' : 'bg-emerald-500')} />
                {paused ? tr.pausedLabel : tr.liveLabel}
              </span>
              <span>{trf('statusProcsThreads', { procs: totalProcs, threads: totalThreads })}</span>
            </div>

            <div className="flex items-center gap-2">
              <select
                value={refreshMs}
                onChange={(e) => setRefreshMs(Number(e.target.value))}
                aria-label="Refresh interval"
                className={cn(
                  'rounded border px-1.5 py-0.5 text-[0.6875rem] outline-none',
                  isDark
                    ? 'border-slate-700 bg-slate-900 text-slate-200'
                    : 'border-slate-200 bg-slate-50 text-slate-700',
                )}
              >
                <option value={1000}>{trf('everyInterval', { s: 1 })}</option>
                <option value={2000}>{trf('everyInterval', { s: 2 })}</option>
                <option value={4000}>{trf('everyInterval', { s: 4 })}</option>
                <option value={10000}>{trf('everyInterval', { s: 10 })}</option>
              </select>
              <button
                type="button"
                onClick={() => setPaused((p) => !p)}
                className={cn(
                  'inline-flex items-center gap-1 rounded border px-2 py-0.5 font-medium transition-colors',
                  isDark
                    ? 'border-slate-700 bg-slate-900 text-slate-200 hover:bg-slate-800'
                    : 'border-slate-200 bg-slate-50 text-slate-700 hover:bg-slate-100',
                )}
              >
                {paused ? <Icons.Play className="h-3 w-3" /> : <Icons.Pause className="h-3 w-3" />}
                {paused ? tr.resume : tr.pause}
              </button>
            </div>
          </footer>
        </ModuleSidebarLayout>
      </div>

      {/* Narrow-viewport "This server" modal */}
      {showServerPanel && isNarrow ? (
        <WindowModal
          open={true}
          onClose={() => setShowServerPanel(false)}
          className="max-w-md w-full"
        >
          <div className="max-h-[78vh] overflow-hidden">
            <ThisServerPanel
              isDark={isDark}
              info={serverInfo}
              tr={tr}
              onClose={() => setShowServerPanel(false)}
            />
          </div>
        </WindowModal>
      ) : null}

      {/* Process Detail Modal */}
      {detailPid !== null ? (
        <WindowModal
          open={true}
          onClose={() => setDetailPid(null)}
          className="max-w-lg w-full"
        >
          <div
            className={cn(
              'rounded-xl border p-4 text-xs',
              isDark ? 'border-slate-700 bg-slate-900 text-slate-100' : 'border-slate-200 bg-white text-slate-900',
            )}
          >
            <div className="flex items-center justify-between gap-2 border-b pb-3 dark:border-slate-800">
              <div className="min-w-0">
                <h3 className="truncate text-sm font-semibold">
                  {tr.processDetail}: {mergedDetail?.name || `PID ${detailPid}`}
                </h3>
                <p className={cn('font-mono text-[0.6875rem]', isDark ? 'text-slate-400' : 'text-slate-500')}>
                  PID {detailPid} {mergedDetail?.ppid ? `· ${tr.ppid} ${mergedDetail.ppid}` : ''}
                </p>
              </div>
              <button
                type="button"
                onClick={() => setDetailPid(null)}
                className={cn('rounded p-1', isDark ? 'hover:bg-slate-800' : 'hover:bg-slate-100')}
                aria-label={tr.close}
              >
                <Icons.X className="h-4 w-4" />
              </button>
            </div>

            {detailLoading && !mergedDetail ? (
              <div className="flex items-center justify-center py-8 opacity-70">
                <Icons.Loader2 className="h-4 w-4 animate-spin" />
              </div>
            ) : (
              <div className="mt-3 space-y-3">
                {detailError ? (
                  <p className="text-[0.6875rem] text-amber-500">{tr.detailFromList}</p>
                ) : null}

                <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
                  <div className={cn('rounded-lg p-2', isDark ? 'bg-slate-800/70' : 'bg-slate-50')}>
                    <p className="text-[0.625rem] opacity-60">{tr.colCpu}</p>
                    <p className="font-mono text-sm font-semibold">{(mergedDetail?.cpu_percent || 0).toFixed(1)}%</p>
                  </div>
                  <div className={cn('rounded-lg p-2', isDark ? 'bg-slate-800/70' : 'bg-slate-50')}>
                    <p className="text-[0.625rem] opacity-60">{tr.colMem}</p>
                    <p className="font-mono text-sm font-semibold">{formatBytes(mergedDetail?.rss || 0)}</p>
                  </div>
                  <div className={cn('rounded-lg p-2', isDark ? 'bg-slate-800/70' : 'bg-slate-50')}>
                    <p className="text-[0.625rem] opacity-60">{tr.colThreads}</p>
                    <p className="font-mono text-sm font-semibold">{mergedDetail?.num_threads ?? tr.na}</p>
                  </div>
                  <div className={cn('rounded-lg p-2', isDark ? 'bg-slate-800/70' : 'bg-slate-50')}>
                    <p className="text-[0.625rem] opacity-60">{tr.colUser}</p>
                    <p className="truncate font-mono text-sm font-semibold">{mergedDetail?.username || tr.na}</p>
                  </div>
                </div>

                {mergedDetail?.exe ? (
                  <div>
                    <p className="text-[0.6875rem] font-medium opacity-60">{tr.executable}</p>
                    <p className="mt-0.5 break-all font-mono text-[0.6875rem]">{mergedDetail.exe}</p>
                  </div>
                ) : null}

                {mergedDetail?.cwd ? (
                  <div>
                    <p className="text-[0.6875rem] font-medium opacity-60">{tr.cwd}</p>
                    <p className="mt-0.5 break-all font-mono text-[0.6875rem]">{mergedDetail.cwd}</p>
                  </div>
                ) : null}

                <div>
                  <p className="text-[0.6875rem] font-medium opacity-60">{tr.cmdline}</p>
                  <pre
                    className={cn(
                      'mt-1 max-h-28 overflow-auto whitespace-pre-wrap break-all rounded-lg p-2 font-mono text-[0.6875rem]',
                      isDark ? 'bg-slate-950 text-slate-300' : 'bg-slate-100 text-slate-700',
                    )}
                  >
                    {mergedDetail?.cmdline?.length
                      ? mergedDetail.cmdline.join(' ')
                      : mergedDetail?.cmdline_preview || tr.na}
                  </pre>
                </div>

                <div className="flex flex-wrap items-center justify-between gap-2 border-t pt-3 dark:border-slate-800">
                  <button
                    type="button"
                    onClick={() => {
                      navigator.clipboard?.writeText(String(detailPid)).catch(() => {});
                      setCopiedPid(true);
                      setTimeout(() => setCopiedPid(false), 1500);
                    }}
                    className={cn(
                      'inline-flex items-center gap-1 rounded-lg border px-2.5 py-1.5 font-medium',
                      isDark ? 'border-slate-700 hover:bg-slate-800' : 'border-slate-200 hover:bg-slate-50',
                    )}
                  >
                    <Icons.Copy className="h-3.5 w-3.5" />
                    {copiedPid ? tr.copied : tr.copyPid}
                  </button>

                  <div className="flex items-center gap-2">
                    <button
                      type="button"
                      disabled={!isSuperadmin || Boolean(mergedDetail?.protected)}
                      onClick={() =>
                        setSignalModal({
                          pids: [detailPid],
                          skippedProtected: 0,
                          label: mergedDetail?.name || String(detailPid),
                          signal: 'term',
                        })
                      }
                      className="rounded-lg bg-amber-500/20 px-3 py-1.5 font-medium text-amber-600 hover:bg-amber-500/30 disabled:opacity-35 dark:text-amber-300"
                    >
                      {tr.gracefulEnd}
                    </button>
                    <button
                      type="button"
                      disabled={!isSuperadmin || Boolean(mergedDetail?.protected)}
                      onClick={() =>
                        setSignalModal({
                          pids: [detailPid],
                          skippedProtected: 0,
                          label: mergedDetail?.name || String(detailPid),
                          signal: 'kill',
                        })
                      }
                      className="rounded-lg bg-rose-500/20 px-3 py-1.5 font-medium text-rose-600 hover:bg-rose-500/30 disabled:opacity-35 dark:text-rose-300"
                    >
                      {tr.forceKill}
                    </button>
                  </div>
                </div>
              </div>
            )}
          </div>
        </WindowModal>
      ) : null}

      {/* Confirm Process Signal Modal */}
      {signalModal ? (
        <WindowModal
          open={true}
          onClose={() => setSignalModal(null)}
          className="max-w-md w-full"
        >
          <div
            className={cn(
              'rounded-xl border p-4 text-xs',
              isDark ? 'border-slate-700 bg-slate-900 text-slate-100' : 'border-slate-200 bg-white text-slate-900',
            )}
          >
            <h3 className="text-sm font-semibold">{tr.confirmSignalTitle}</h3>
            <p className={cn('mt-2 leading-relaxed', isDark ? 'text-slate-300' : 'text-slate-600')}>
              {signalModal.pids.length === 1
                ? trf(signalModal.signal === 'kill' ? 'confirmKillOne' : 'confirmTermOne', {
                    pid: signalModal.pids[0],
                    name: signalModal.label || signalModal.pids[0],
                  })
                : trf(signalModal.signal === 'kill' ? 'confirmBatchKill' : 'confirmBatchTerm', {
                    n: signalModal.pids.length,
                  })}
            </p>
            {signalModal.skippedProtected > 0 ? (
              <p className="mt-1.5 text-[0.6875rem] text-amber-500">
                {trf('protectedSkippedNote', { n: signalModal.skippedProtected })}
              </p>
            ) : null}
            <div className="mt-4 flex justify-end gap-2">
              <button
                type="button"
                onClick={() => setSignalModal(null)}
                className={cn('rounded-lg border px-3 py-1.5 font-medium', isDark ? 'border-slate-700 hover:bg-slate-800' : 'border-slate-200 hover:bg-slate-50')}
              >
                {tr.cancel}
              </button>
              <button
                type="button"
                disabled={actionLoading !== null}
                onClick={executeSignalModal}
                className={cn(
                  'rounded-lg px-3 py-1.5 font-medium text-white disabled:opacity-50',
                  signalModal.signal === 'kill' ? 'bg-rose-600 hover:bg-rose-500' : 'bg-amber-600 hover:bg-amber-500',
                )}
              >
                {tr.apply}
              </button>
            </div>
          </div>
        </WindowModal>
      ) : null}

      {/* Confirm Service Action Modal */}
      {serviceModal ? (
        <WindowModal
          open={true}
          onClose={() => setServiceModal(null)}
          className="max-w-md w-full"
        >
          <div
            className={cn(
              'rounded-xl border p-4 text-xs',
              isDark ? 'border-slate-700 bg-slate-900 text-slate-100' : 'border-slate-200 bg-white text-slate-900',
            )}
          >
            <h3 className="text-sm font-semibold">{tr.confirmServiceTitle}</h3>
            <p className={cn('mt-2 leading-relaxed', isDark ? 'text-slate-300' : 'text-slate-600')}>
              {trf('confirmServiceBody', {
                action: serviceModal.action,
                unit: serviceModal.unit,
              })}
            </p>
            <div className="mt-4 flex justify-end gap-2">
              <button
                type="button"
                onClick={() => setServiceModal(null)}
                className={cn('rounded-lg border px-3 py-1.5 font-medium', isDark ? 'border-slate-700 hover:bg-slate-800' : 'border-slate-200 hover:bg-slate-50')}
              >
                {tr.cancel}
              </button>
              <button
                type="button"
                disabled={actionLoading !== null}
                onClick={() => runServiceAction(serviceModal.unit, serviceModal.action)}
                className={cn(
                  'rounded-lg px-3 py-1.5 font-medium text-white disabled:opacity-50',
                  serviceModal.action === 'stop' || serviceModal.action === 'disable'
                    ? 'bg-rose-600 hover:bg-rose-500'
                    : 'bg-sky-600 hover:bg-sky-500',
                )}
              >
                {tr.apply}
              </button>
            </div>
          </div>
        </WindowModal>
      ) : null}
    </ModuleViewport>
  );
}
