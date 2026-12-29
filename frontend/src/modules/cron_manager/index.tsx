/**
 * Cron Manager — Desktop sidebar shell + Classic full-page (dual UI).
 */
import { useEffect, useRef, useState } from 'react';
import { useAppShellContext } from '../../core/hooks/useAppShellContext';
import * as Icons from 'lucide-react';
import { api } from '../../core/platform';
import ModuleViewport from '../../core/shell/ModuleViewport';
import ModuleSidebarLayout from '../../core/shell/ModuleSidebarLayout';
import WindowModal from '../../core/shell/WindowModal';

interface Job {
  id?: string;
  minute: string;
  hour: string;
  day: string;
  month: string;
  weekday: string;
  command: string;
  managed: boolean;
  is_active?: boolean;
  next_run?: string | null;
  last_run?: Run | null;
}

interface Run {
  id: number;
  trigger: 'schedule' | 'manual';
  status: 'running' | 'success' | 'failed' | 'interrupted';
  started_at: string;
  duration_ms: number | null;
  exit_code: number | null;
  output: string;
  truncated: boolean;
}

const RUN_TONE: Record<Run['status'], string> = {
  success: 'text-emerald-600 dark:text-emerald-400',
  failed: 'text-red-600 dark:text-red-400',
  running: 'text-blue-600 dark:text-blue-400',
  interrupted: 'text-amber-600 dark:text-amber-400',
};

const EMPTY: Job = {
  minute: '*',
  hour: '*',
  day: '*',
  month: '*',
  weekday: '*',
  command: '',
  managed: true,
};

type Tab = 'create' | 'jobs';
type ScheduleMode = 'every_x_minutes' | 'hourly' | 'daily' | 'weekly' | 'weekdays' | 'weekends' | 'monthly' | 'custom';

interface BuilderState {
  mode: ScheduleMode;
  intervalMinutes: number;
  minute: number;
  hour: number;
  weekday: number;
  dayOfMonth: number;
}

const DEFAULT_BUILDER: BuilderState = {
  mode: 'daily',
  intervalMinutes: 5,
  minute: 0,
  hour: 2,
  weekday: 1,
  dayOfMonth: 1,
};

const WEEKDAY_LABELS = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];

const COPY = {
  en: {
    category: 'Automation',
    title: 'Cron Manager',
    subtitle: 'Schedule recurring tasks. Entries created here are tagged — we never touch crontab lines you authored manually.',
    tabCreate: 'Create Job',
    tabJobs: 'Jobs',
    cronNotReady: 'System cron is not ready',
    cronDaemonStopped: 'Cron daemon is not running',
    cronHint:
      'Cron Manager is a UI only — jobs run via the OS cron daemon, not CoPanel. Crontab lines alone are not enough; enable systemctl enable --now cron.',
    installCron: 'Install cron & sync',
    removeConfirm: 'Remove this cron job?',
    cancel: 'Cancel',
    remove: 'Remove',
    pause: 'Pause',
    start: 'Start',
    manual: 'manual',
    noJobs: 'No cron jobs.',
    commandRequired: 'command (required)',
    add: 'Add',
    schedulePreview: 'Schedule preview',
    nextRun: 'Next run',
    unavailable: 'Unavailable for this pattern',
    loadFailed: 'Failed to load cron jobs',
    installFailed: 'Install cron failed',
    addFailed: 'Failed to add cron job',
    removeFailed: 'Failed to remove cron job',
    stateFailed: 'Failed to update cron job state',
    tabEdit: 'Edit Job',
    edit: 'Edit',
    editing: 'Editing',
    save: 'Save',
    editFailed: 'Failed to save cron job',
    runNow: 'Run now',
    runFailed: 'Failed to start the job',
    alreadyRunning: 'This job is already running.',
    history: 'Run history',
    historyFailed: 'Failed to load run history',
    historyEmpty: 'No runs recorded yet.',
    historyNote: 'The last 10 runs are kept.',
    lastRun: 'Last run',
    paused: 'Paused',
    serverTime: 'Server time',
    timezoneNote: 'Times are shown in your time zone. Schedules run on server time',
    exitCode: 'exit',
    noOutput: 'No output.',
    truncated: 'Only the end of the output is kept.',
    status: { success: 'OK', failed: 'Failed', running: 'Running', interrupted: 'Interrupted' },
    trigger: { schedule: 'Scheduled', manual: 'Run now' },
    storePath: 'Managed jobs store: /opt/copanel/config/cron_manager.db',
    modes: {
      every_x_minutes: 'Every X min',
      hourly: 'Hourly',
      daily: 'Daily',
      weekly: 'Weekly',
      weekdays: 'Weekdays',
      weekends: 'Weekends',
      monthly: 'Monthly',
      custom: 'Custom cron',
    },
  },
  vi: {
    category: 'Tự động hóa',
    title: 'Quản lý Cron',
    subtitle: 'Lên lịch tác vụ định kỳ. Job tạo tại đây được gắn tag — không đụng dòng crontab bạn tự viết.',
    tabCreate: 'Tạo Job',
    tabJobs: 'Danh sách',
    cronNotReady: 'Cron hệ thống chưa sẵn sàng',
    cronDaemonStopped: 'Daemon cron chưa chạy',
    cronHint:
      'Cron Manager chỉ là giao diện — job chạy qua daemon cron của OS. Cần systemctl enable --now cron.',
    installCron: 'Cài cron & sync',
    removeConfirm: 'Xóa cron job này?',
    cancel: 'Hủy',
    remove: 'Xóa',
    pause: 'Tạm dừng',
    start: 'Bật',
    manual: 'thủ công',
    noJobs: 'Chưa có cron job.',
    commandRequired: 'lệnh (bắt buộc)',
    add: 'Thêm',
    schedulePreview: 'Xem trước lịch',
    nextRun: 'Chạy tiếp',
    unavailable: 'Không tính được với mẫu này',
    loadFailed: 'Không tải được cron jobs',
    installFailed: 'Cài cron thất bại',
    addFailed: 'Thêm cron job thất bại',
    removeFailed: 'Xóa cron job thất bại',
    stateFailed: 'Cập nhật trạng thái thất bại',
    tabEdit: 'Sửa Job',
    edit: 'Sửa',
    editing: 'Đang sửa',
    save: 'Lưu',
    editFailed: 'Lưu cron job thất bại',
    runNow: 'Chạy ngay',
    runFailed: 'Không chạy được job',
    alreadyRunning: 'Job này đang chạy.',
    history: 'Lịch sử chạy',
    historyFailed: 'Không tải được lịch sử chạy',
    historyEmpty: 'Chưa có lần chạy nào.',
    historyNote: 'Chỉ giữ 10 lần chạy gần nhất.',
    lastRun: 'Lần cuối',
    paused: 'Tạm dừng',
    serverTime: 'Giờ máy chủ',
    timezoneNote: 'Thời gian hiển thị theo múi giờ của bạn. Lịch chạy theo giờ máy chủ',
    exitCode: 'mã thoát',
    noOutput: 'Không có output.',
    truncated: 'Chỉ giữ phần cuối của output.',
    status: { success: 'Thành công', failed: 'Lỗi', running: 'Đang chạy', interrupted: 'Bị ngắt' },
    trigger: { schedule: 'Theo lịch', manual: 'Chạy tay' },
    storePath: 'Lưu job: /opt/copanel/config/cron_manager.db',
    modes: {
      every_x_minutes: 'Mỗi X phút',
      hourly: 'Hàng giờ',
      daily: 'Hàng ngày',
      weekly: 'Hàng tuần',
      weekdays: 'Ngày thường',
      weekends: 'Cuối tuần',
      monthly: 'Hàng tháng',
      custom: 'Cron tùy chỉnh',
    },
  },
};

function clamp(n: number, min: number, max: number): number {
  return Math.max(min, Math.min(max, n));
}

function buildScheduleFromBuilder(builder: BuilderState): Pick<Job, 'minute' | 'hour' | 'day' | 'month' | 'weekday'> {
  const minute = String(clamp(builder.minute, 0, 59));
  const hour = String(clamp(builder.hour, 0, 23));
  switch (builder.mode) {
    case 'every_x_minutes': {
      const interval = clamp(builder.intervalMinutes, 1, 59);
      return { minute: `*/${interval}`, hour: '*', day: '*', month: '*', weekday: '*' };
    }
    case 'hourly':
      return { minute, hour: '*', day: '*', month: '*', weekday: '*' };
    case 'daily':
      return { minute, hour, day: '*', month: '*', weekday: '*' };
    case 'weekly':
      return { minute, hour, day: '*', month: '*', weekday: String(clamp(builder.weekday, 0, 6)) };
    case 'monthly':
      return { minute, hour, day: String(clamp(builder.dayOfMonth, 1, 31)), month: '*', weekday: '*' };
    case 'weekdays':
      return { minute, hour, day: '*', month: '*', weekday: '1-5' };
    case 'weekends':
      return { minute, hour, day: '*', month: '*', weekday: '0,6' };
    case 'custom':
    default:
      return { minute: '*', hour: '*', day: '*', month: '*', weekday: '*' };
  }
}

function builderFromSchedule(job: Pick<Job, 'minute' | 'hour' | 'day' | 'month' | 'weekday'>): BuilderState {
  const base: BuilderState = {
    ...DEFAULT_BUILDER,
    intervalMinutes: Number(job.minute.replace('*/', '')) || DEFAULT_BUILDER.intervalMinutes,
    minute: Number(job.minute) || 0,
    hour: Number(job.hour) || 0,
    weekday: Number(job.weekday) || 0,
    dayOfMonth: Number(job.day) || 1,
  };
  const modes: ScheduleMode[] = ['every_x_minutes', 'hourly', 'daily', 'weekdays', 'weekends', 'weekly', 'monthly'];
  const mode = modes.find((candidate) => {
    const built = buildScheduleFromBuilder({ ...base, mode: candidate });
    return (['minute', 'hour', 'day', 'month', 'weekday'] as const).every((field) => built[field] === job[field]);
  });
  return { ...base, mode: mode ?? 'custom' };
}

function formatDuration(ms: number): string {
  if (ms < 1000) return `${ms} ms`;
  if (ms < 60_000) return `${(ms / 1000).toFixed(1)} s`;
  return `${Math.floor(ms / 60_000)}m ${Math.round((ms % 60_000) / 1000)}s`;
}

export default function CronManager() {
  const { theme, language } = useAppShellContext();
  const isDark = theme === 'dark';
  const t = COPY[language === 'vi' ? 'vi' : 'en'];

  const [tab, setTab] = useState<Tab>('create');
  const [jobs, setJobs] = useState<Job[]>([]);
  const [draft, setDraft] = useState<Job>({ ...EMPTY });
  const [builder, setBuilder] = useState<BuilderState>({ ...DEFAULT_BUILDER });
  const [error, setError] = useState<string | null>(null);
  const [system, setSystem] = useState<{
    crontab_available?: boolean;
    cron_service_active?: boolean;
    install_hint?: string;
    cron_daemon?: { service?: string | null; active?: boolean };
  } | null>(null);
  const [busy, setBusy] = useState(false);
  const [removeId, setRemoveId] = useState<string | null>(null);
  const [editingId, setEditingId] = useState<string | null>(null);
  const [historyJob, setHistoryJob] = useState<Job | null>(null);
  const [runs, setRuns] = useState<Run[] | null>(null);
  const [preview, setPreview] = useState<string | null>(null);

  const panel = isDark ? 'bg-slate-900/60 border-slate-700' : 'bg-white border-slate-200';
  const muted = isDark ? 'text-slate-400' : 'text-slate-500';
  const inputCls = isDark
    ? 'bg-slate-950/40 border-slate-700 text-slate-100'
    : 'bg-white border-slate-200 text-slate-900';
  const btnSecondary = isDark
    ? 'bg-slate-800 hover:bg-slate-700 text-slate-200 border-slate-600'
    : 'bg-slate-50 hover:bg-slate-100 text-slate-700 border-slate-200';

  const loadSystem = async () => {
    try {
      const st = await api<{
        crontab_available: boolean;
        cron_service_active?: boolean;
        install_hint?: string;
        cron_daemon?: { service?: string | null; active?: boolean };
      }>('/api/cron_manager/system');
      setSystem(st);
    } catch {
      setSystem(null);
    }
  };

  const jobsSeqRef = useRef(0);

  const refresh = async () => {
    const seq = ++jobsSeqRef.current;
    try {
      const list = await api<Job[]>('/api/cron_manager/jobs');
      if (seq !== jobsSeqRef.current) return;
      setJobs(list || []);
      setError(null);
      await loadSystem();
    } catch (err: unknown) {
      if (seq !== jobsSeqRef.current) return;
      setError(err instanceof Error ? err.message : t.loadFailed);
    }
  };

  const installCron = async () => {
    setBusy(true);
    try {
      await api('/api/cron_manager/system/ensure-cron', { method: 'POST' });
      await refresh();
      setError(null);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : t.installFailed);
    } finally {
      setBusy(false);
    }
  };

  useEffect(() => {
    refresh();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    if (builder.mode === 'custom') return;
    const schedule = buildScheduleFromBuilder(builder);
    setDraft((prev) => ({ ...prev, ...schedule }));
  }, [builder]);

  useEffect(() => {
    const controller = new AbortController();
    const { minute, hour, day, month, weekday } = draft;
    const query = new URLSearchParams({ minute, hour, day, month, weekday });
    const timer = window.setTimeout(() => {
      api<{ next_run: string | null }>(`/api/cron_manager/next-run?${query}`, { signal: controller.signal })
        .then((res) => setPreview(res.next_run))
        .catch(() => {
          if (!controller.signal.aborted) setPreview(null);
        });
    }, 250);
    return () => {
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [draft.minute, draft.hour, draft.day, draft.month, draft.weekday]);

  const anyRunning = jobs.some((j) => j.last_run?.status === 'running');

  useEffect(() => {
    if (tab !== 'jobs') return;
    let activeController: AbortController | null = null;
    const timer = window.setInterval(
      () => {
        activeController?.abort();
        const controller = new AbortController();
        activeController = controller;
        const seq = ++jobsSeqRef.current;
        api<Job[]>('/api/cron_manager/jobs', { signal: controller.signal })
          .then((list) => {
            if (!controller.signal.aborted && seq === jobsSeqRef.current) {
              setJobs(list || []);
            }
          })
          .catch(() => undefined);
      },
      anyRunning ? 2000 : 30000,
    );
    return () => {
      window.clearInterval(timer);
      activeController?.abort();
    };
  }, [tab, anyRunning]);

  const historyId = historyJob?.id;
  const historyRunning = runs?.some((r) => r.status === 'running') ?? false;

  useEffect(() => {
    if (!historyId) return;
    let stale = false;
    const load = () =>
      api<Run[]>(`/api/cron_manager/jobs/${historyId}/runs`)
        .then((list) => {
          if (!stale) setRuns(list);
        })
        .catch((err: unknown) => {
          if (stale) return;
          setError(err instanceof Error ? err.message : t.historyFailed);
          setHistoryJob(null);
        });
    load();
    const timer = window.setInterval(load, historyRunning ? 2000 : 15000);
    return () => {
      stale = true;
      window.clearInterval(timer);
    };
  }, [historyId, historyRunning, t]);

  function resetForm() {
    setEditingId(null);
    setDraft({ ...EMPTY });
    setBuilder({ ...DEFAULT_BUILDER });
  }

  function startEdit(job: Job) {
    if (!job.id) return;
    setEditingId(job.id);
    setDraft({ ...job });
    setBuilder(builderFromSchedule(job));
    setTab('create');
  }

  async function submit() {
    if (!draft.command.trim()) return;
    const { minute, hour, day, month, weekday, command } = draft;
    const body = { minute, hour, day, month, weekday, command };
    try {
      if (editingId) {
        await api(`/api/cron_manager/jobs/${editingId}`, { method: 'PUT', body });
      } else {
        await api('/api/cron_manager/jobs', { method: 'POST', body });
      }
      resetForm();
      setTab('jobs');
      refresh();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : editingId ? t.editFailed : t.addFailed);
    }
  }

  async function runNow(id: string) {
    try {
      await api(`/api/cron_manager/jobs/${id}/run`, { method: 'POST' });
      refresh();
    } catch (err: unknown) {
      if ((err as { code?: string }).code === 'ALREADY_RUNNING') setError(t.alreadyRunning);
      else setError(err instanceof Error ? err.message : t.runFailed);
    }
  }

  function openHistory(job: Job) {
    setRuns(null);
    setHistoryJob(job);
  }

  function formatTime(iso: string): string {
    return new Date(iso).toLocaleString(language === 'vi' ? 'vi-VN' : 'en-GB', {
      weekday: 'short',
      day: '2-digit',
      month: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
    });
  }

  function serverTimeTitle(iso: string): string {
    return `${t.serverTime}: ${iso.slice(0, 16).replace('T', ' ')} (UTC${iso.slice(-6)})`;
  }

  async function remove(id: string) {
    setBusy(true);
    try {
      await api(`/api/cron_manager/jobs/${id}`, { method: 'DELETE' });
      if (id === editingId) resetForm();
      refresh();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : t.removeFailed);
    } finally {
      setBusy(false);
      setRemoveId(null);
    }
  }

  async function setActive(id: string | undefined, active: boolean) {
    if (!id) return;
    try {
      await api(`/api/cron_manager/jobs/${id}/state`, { method: 'POST', body: { active } });
      refresh();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : t.stateFailed);
    }
  }

  function scheduleSummary(job: Pick<Job, 'minute' | 'hour' | 'day' | 'month' | 'weekday'>): string {
    if (job.minute.startsWith('*/') && job.hour === '*' && job.day === '*' && job.month === '*' && job.weekday === '*') {
      return `Every ${job.minute.slice(2)} minutes`;
    }
    if (job.hour === '*' && job.day === '*' && job.month === '*' && job.weekday === '*') {
      return `Hourly at minute ${job.minute}`;
    }
    if (job.day === '*' && job.month === '*' && job.weekday === '*') {
      return `Daily at ${job.hour.padStart(2, '0')}:${job.minute.padStart(2, '0')}`;
    }
    if (job.day === '*' && job.month === '*' && /^\d$/.test(job.weekday)) {
      const wd = Number(job.weekday);
      return `Weekly on ${WEEKDAY_LABELS[wd] || job.weekday} at ${job.hour.padStart(2, '0')}:${job.minute.padStart(2, '0')}`;
    }
    if (job.month === '*' && job.weekday === '*') {
      return `Monthly on day ${job.day} at ${job.hour.padStart(2, '0')}:${job.minute.padStart(2, '0')}`;
    }
    if (job.day === '*' && job.month === '*' && job.weekday === '1-5') {
      return `Every weekday at ${job.hour.padStart(2, '0')}:${job.minute.padStart(2, '0')}`;
    }
    if (job.day === '*' && job.month === '*' && job.weekday === '0,6') {
      return `Weekends only at ${job.hour.padStart(2, '0')}:${job.minute.padStart(2, '0')}`;
    }
    return 'Custom schedule';
  }

  const serverSample = jobs.find((j) => j.next_run)?.next_run;

  function timezoneNote(iso: string | null | undefined) {
    if (!iso) return null;
    const match = /([+-])(\d\d):(\d\d)$/.exec(iso);
    if (!match) return null;
    const serverOffset = (match[1] === '-' ? -1 : 1) * (Number(match[2]) * 60 + Number(match[3]));
    if (serverOffset === -new Date(iso).getTimezoneOffset()) return null;
    return `${t.timezoneNote} (UTC${match[0]}).`;
  }

  const iconBtn = `p-1.5 rounded-lg disabled:opacity-40 ${isDark ? 'hover:bg-slate-800' : 'hover:bg-slate-100'}`;

  const tabs: { id: Tab; label: string; icon: keyof typeof Icons }[] = [
    { id: 'create', label: editingId ? t.tabEdit : t.tabCreate, icon: editingId ? 'Pencil' : 'PlusCircle' },
    { id: 'jobs', label: `${t.tabJobs} (${jobs.length})`, icon: 'List' },
  ];

  return (
    <ModuleViewport constrained>
      <div className={`flex flex-col h-full min-h-0 ${isDark ? 'text-slate-100' : 'text-slate-900'}`}>
        <header
          className={`shrink-0 px-4 py-3 border-b flex items-center justify-between gap-4 ${isDark ? 'border-slate-700' : 'border-slate-200'}`}
        >
          <div className="min-w-0">
            <p className="text-[0.625rem] uppercase tracking-widest text-blue-500 font-bold">{t.category}</p>
            <h1 className="text-lg font-semibold truncate">{t.title}</h1>
            <p className={`text-xs mt-0.5 line-clamp-2 ${muted}`}>{t.subtitle}</p>
          </div>
          <button
            type="button"
            onClick={() => refresh()}
            className={`shrink-0 p-2 rounded-lg border ${btnSecondary}`}
            title="Refresh"
          >
            <Icons.RefreshCw className="w-4 h-4" />
          </button>
        </header>

        {error && (
          <div className="shrink-0 mx-4 mt-2 rounded-xl border border-red-200 bg-red-50 dark:bg-red-500/10 dark:border-red-500/30 px-4 py-3 text-sm text-red-600 dark:text-red-300 flex justify-between gap-2">
            <span>{error}</span>
            <button type="button" onClick={() => setError(null)}>
              <Icons.X className="w-4 h-4" />
            </button>
          </div>
        )}

        {system && (!system.crontab_available || (system.crontab_available && system.cron_service_active === false)) && (
          <div className="shrink-0 mx-4 mt-2 rounded-xl border border-amber-300 bg-amber-50 dark:border-amber-900 dark:bg-amber-950/40 p-4 text-sm text-amber-900 dark:text-amber-200">
            <p className="font-semibold">{!system.crontab_available ? t.cronNotReady : t.cronDaemonStopped}</p>
            <p className="text-xs mt-1 opacity-90">
              {t.cronHint} {system.install_hint}
            </p>
            <button
              type="button"
              onClick={installCron}
              disabled={busy}
              className="mt-3 px-3 py-1.5 rounded-lg bg-amber-600 hover:bg-amber-500 text-white text-xs font-bold disabled:opacity-50"
            >
              {t.installCron}
            </button>
          </div>
        )}

        <ModuleSidebarLayout
          isDark={isDark}
          mobileTitle={t.title}
          sidebar={
          <aside
            className={`h-full w-44 shrink-0 border-r flex flex-col ${isDark ? 'border-slate-700 bg-slate-900/50' : 'border-slate-200 bg-slate-50'}`}
          >
            <nav className="flex-1 overflow-y-auto p-2 space-y-0.5">
              {tabs.map((item) => {
                const Icon = Icons[item.icon] as React.ComponentType<{ className?: string }>;
                return (
                  <button
                    key={item.id}
                    type="button"
                    onClick={() => setTab(item.id)}
                    className={`w-full flex items-center gap-2 px-3 py-2 text-sm rounded-lg transition ${
                      tab === item.id
                        ? isDark
                          ? 'bg-blue-600/25 text-blue-300 font-semibold'
                          : 'bg-blue-50 text-blue-700 font-semibold'
                        : `${muted} ${isDark ? 'hover:bg-slate-800' : 'hover:bg-slate-100'}`
                    }`}
                  >
                    <Icon className="w-4 h-4 shrink-0" />
                    <span className="truncate">{item.label}</span>
                  </button>
                );
              })}
            </nav>
            <p className={`shrink-0 p-2 text-[0.625rem] font-mono ${muted}`}>{t.storePath}</p>
          </aside>
          }
        >
          <main className="flex-1 min-h-0 overflow-y-auto p-4">
            {tab === 'create' && (
              <section className={`rounded-2xl border p-4 space-y-4 ${panel}`}>
                {editingId && (
                  <div className="flex items-center justify-between gap-3 rounded-xl border border-blue-500/40 bg-blue-500/10 px-3 py-2 text-xs">
                    <span className="min-w-0 truncate">
                      <span className="font-bold">{t.editing}:</span>{' '}
                      <span className="font-mono">{jobs.find((j) => j.id === editingId)?.command}</span>
                    </span>
                    <button
                      type="button"
                      onClick={() => {
                        resetForm();
                        setTab('jobs');
                      }}
                      className={`shrink-0 px-3 py-1 rounded-lg border font-bold ${btnSecondary}`}
                    >
                      {t.cancel}
                    </button>
                  </div>
                )}
                <div className="grid grid-cols-2 md:grid-cols-4 gap-2">
                  {(
                    [
                      'every_x_minutes',
                      'hourly',
                      'daily',
                      'weekly',
                      'weekdays',
                      'weekends',
                      'monthly',
                      'custom',
                    ] as ScheduleMode[]
                  ).map((mode) => (
                    <button
                      key={mode}
                      type="button"
                      onClick={() => setBuilder((prev) => ({ ...prev, mode }))}
                      className={`rounded-xl border px-3 py-2 text-xs font-bold ${
                        builder.mode === mode
                          ? 'bg-blue-500/10 border-blue-500 text-blue-600 dark:text-blue-300'
                          : 'border-slate-200 dark:border-slate-700 hover:bg-slate-50 dark:hover:bg-slate-800/50'
                      }`}
                    >
                      {t.modes[mode]}
                    </button>
                  ))}
                </div>

                {builder.mode === 'every_x_minutes' && (
                  <div className="space-y-2">
                    <div className="flex flex-wrap gap-2">
                      {[5, 10, 15, 30].map((n) => (
                        <button
                          key={n}
                          type="button"
                          onClick={() => setBuilder((prev) => ({ ...prev, intervalMinutes: n }))}
                          className={`rounded-lg border px-3 py-1.5 text-xs font-bold ${
                            builder.intervalMinutes === n
                              ? 'bg-blue-500/10 border-blue-500 text-blue-600 dark:text-blue-300'
                              : 'border-slate-200 dark:border-slate-700'
                          }`}
                        >
                          Every {n} min
                        </button>
                      ))}
                    </div>
                    <input
                      type="number"
                      min={1}
                      max={59}
                      value={builder.intervalMinutes}
                      onChange={(e) =>
                        setBuilder((prev) => ({ ...prev, intervalMinutes: clamp(Number(e.target.value) || 1, 1, 59) }))
                      }
                      className={`rounded-xl border px-3 py-2 text-sm font-mono w-full max-w-xs ${inputCls}`}
                    />
                  </div>
                )}

                {builder.mode === 'hourly' && (
                  <input
                    type="number"
                    min={0}
                    max={59}
                    value={builder.minute}
                    onChange={(e) => setBuilder((prev) => ({ ...prev, minute: clamp(Number(e.target.value) || 0, 0, 59) }))}
                    className={`rounded-xl border px-3 py-2 text-sm font-mono w-full max-w-xs ${inputCls}`}
                  />
                )}

                {(builder.mode === 'daily' ||
                  builder.mode === 'weekly' ||
                  builder.mode === 'weekdays' ||
                  builder.mode === 'weekends' ||
                  builder.mode === 'monthly') && (
                  <div className="grid grid-cols-2 gap-2 max-w-md">
                    <input
                      type="number"
                      min={0}
                      max={23}
                      value={builder.hour}
                      onChange={(e) => setBuilder((prev) => ({ ...prev, hour: clamp(Number(e.target.value) || 0, 0, 23) }))}
                      className={`rounded-xl border px-3 py-2 text-sm font-mono ${inputCls}`}
                      placeholder="Hour"
                    />
                    <input
                      type="number"
                      min={0}
                      max={59}
                      value={builder.minute}
                      onChange={(e) => setBuilder((prev) => ({ ...prev, minute: clamp(Number(e.target.value) || 0, 0, 59) }))}
                      className={`rounded-xl border px-3 py-2 text-sm font-mono ${inputCls}`}
                      placeholder="Minute"
                    />
                  </div>
                )}

                {builder.mode === 'weekly' && (
                  <select
                    value={builder.weekday}
                    onChange={(e) => setBuilder((prev) => ({ ...prev, weekday: Number(e.target.value) }))}
                    className={`rounded-xl border px-3 py-2 text-sm max-w-xs ${inputCls}`}
                  >
                    {WEEKDAY_LABELS.map((label, idx) => (
                      <option key={label} value={idx}>
                        {label}
                      </option>
                    ))}
                  </select>
                )}

                {builder.mode === 'monthly' && (
                  <input
                    type="number"
                    min={1}
                    max={31}
                    value={builder.dayOfMonth}
                    onChange={(e) =>
                      setBuilder((prev) => ({ ...prev, dayOfMonth: clamp(Number(e.target.value) || 1, 1, 31) }))
                    }
                    className={`rounded-xl border px-3 py-2 text-sm font-mono max-w-xs ${inputCls}`}
                  />
                )}

                {builder.mode === 'custom' && (
                  <div className="grid grid-cols-2 md:grid-cols-5 gap-2">
                    {(['minute', 'hour', 'day', 'month', 'weekday'] as const).map((field) => (
                      <input
                        key={field}
                        value={draft[field]}
                        onChange={(e) => setDraft({ ...draft, [field]: e.target.value })}
                        placeholder={field}
                        className={`rounded-xl border px-3 py-2 text-sm font-mono ${inputCls}`}
                      />
                    ))}
                  </div>
                )}

                <div className={`rounded-xl border px-3 py-2 ${isDark ? 'border-slate-800 bg-slate-950/40' : 'border-slate-200 bg-slate-50'}`}>
                  <p className={`text-[0.6875rem] ${muted}`}>{t.schedulePreview}</p>
                  <p className="text-xs font-semibold">{scheduleSummary(draft)}</p>
                  <p className={`text-[0.6875rem] font-mono mt-1 ${muted}`}>
                    {draft.minute} {draft.hour} {draft.day} {draft.month} {draft.weekday}
                  </p>
                  <p className={`text-[0.6875rem] mt-1 ${muted}`}>
                    {t.nextRun}:{' '}
                    <span className="font-semibold" title={preview ? serverTimeTitle(preview) : undefined}>
                      {preview ? formatTime(preview) : t.unavailable}
                    </span>
                  </p>
                  {timezoneNote(preview) && <p className={`text-[0.6875rem] mt-1 ${muted}`}>{timezoneNote(preview)}</p>}
                </div>

                <div className="flex gap-2">
                  <input
                    value={draft.command}
                    onChange={(e) => setDraft({ ...draft, command: e.target.value })}
                    placeholder={t.commandRequired}
                    className={`flex-1 rounded-xl border px-3 py-2 text-sm font-mono ${inputCls}`}
                  />
                  <button
                    type="button"
                    onClick={submit}
                    className="shrink-0 rounded-xl bg-emerald-600 hover:bg-emerald-500 text-white text-sm font-bold px-4"
                  >
                    {editingId ? t.save : t.add}
                  </button>
                </div>
              </section>
            )}

            {tab === 'jobs' && (
              <section className={`rounded-2xl border divide-y divide-slate-100 dark:divide-slate-800 ${panel}`}>
                {jobs.length === 0 ? (
                  <p className={`px-4 py-6 text-xs text-center ${muted}`}>{t.noJobs}</p>
                ) : (
                  jobs.map((j, i) => (
                    <div key={j.id || i} className="flex flex-wrap items-center gap-x-3 gap-y-1 px-4 py-3">
                      <div className="flex-1 min-w-[12rem]">
                        <p className="truncate text-sm font-mono" title={j.command}>
                          {j.command}
                        </p>
                        <p className={`flex flex-wrap items-center gap-x-3 text-[0.6875rem] mt-0.5 ${muted}`}>
                          <span className="font-mono">
                            {j.minute} {j.hour} {j.day} {j.month} {j.weekday}
                          </span>
                          {j.is_active === false ? (
                            <span>{t.paused}</span>
                          ) : (
                            j.next_run && (
                              <span title={serverTimeTitle(j.next_run)}>
                                {t.nextRun}: {formatTime(j.next_run)}
                              </span>
                            )
                          )}
                          {j.last_run && (
                            <button type="button" onClick={() => openHistory(j)} className="hover:underline">
                              {t.lastRun}:{' '}
                              <span className={`font-semibold ${RUN_TONE[j.last_run.status]}`}>
                                {t.status[j.last_run.status]}
                              </span>{' '}
                              · {formatTime(j.last_run.started_at)}
                            </button>
                          )}
                        </p>
                      </div>
                      {j.managed && j.id ? (
                        <div className="flex items-center gap-1 shrink-0">
                          <button
                            type="button"
                            onClick={() => runNow(j.id!)}
                            disabled={j.last_run?.status === 'running' && j.last_run.trigger === 'manual'}
                            className={`${iconBtn} text-emerald-600 dark:text-emerald-400`}
                            title={t.runNow}
                            aria-label={t.runNow}
                          >
                            {j.last_run?.status === 'running' ? (
                              <Icons.Loader2 className="w-4 h-4 animate-spin" />
                            ) : (
                              <Icons.Play className="w-4 h-4" />
                            )}
                          </button>
                          <button type="button" onClick={() => startEdit(j)} className={`${iconBtn} ${muted}`} title={t.edit} aria-label={t.edit}>
                            <Icons.Pencil className="w-4 h-4" />
                          </button>
                          <button type="button" onClick={() => openHistory(j)} className={`${iconBtn} ${muted}`} title={t.history} aria-label={t.history}>
                            <Icons.History className="w-4 h-4" />
                          </button>
                          <button
                            type="button"
                            onClick={() => setActive(j.id, !(j.is_active ?? true))}
                            className={`mx-1 px-2 py-1 rounded-lg text-[0.625rem] font-bold ${
                              (j.is_active ?? true)
                                ? 'bg-amber-500/15 text-amber-600 dark:text-amber-300'
                                : 'bg-emerald-500/15 text-emerald-600 dark:text-emerald-300'
                            }`}
                          >
                            {(j.is_active ?? true) ? t.pause : t.start}
                          </button>
                          <button
                            type="button"
                            onClick={() => setRemoveId(j.id!)}
                            className={`${iconBtn} text-slate-400 hover:text-red-500`}
                            title={t.remove}
                            aria-label={t.remove}
                          >
                            <Icons.Trash2 className="w-4 h-4" />
                          </button>
                        </div>
                      ) : (
                        <span className={`text-[0.625rem] uppercase ${muted}`}>{t.manual}</span>
                      )}
                    </div>
                  ))
                )}
                {timezoneNote(serverSample) && (
                  <p className={`px-4 py-2 text-[0.6875rem] ${muted}`}>{timezoneNote(serverSample)}</p>
                )}
              </section>
            )}
          </main>
        </ModuleSidebarLayout>
      </div>

      <WindowModal open={historyJob !== null} onClose={() => setHistoryJob(null)} title={t.history} maxWidth="2xl">
        <div className="p-4 space-y-3">
          <p className="truncate text-xs font-mono" title={historyJob?.command}>
            {historyJob?.command}
          </p>
          <div className="max-h-80 overflow-y-auto space-y-2">
            {runs === null ? (
              <Icons.Loader2 className={`w-4 h-4 mx-auto animate-spin ${muted}`} />
            ) : runs.length === 0 ? (
              <p className={`py-4 text-xs text-center ${muted}`}>{t.historyEmpty}</p>
            ) : (
              runs.map((run, index) => (
                <details key={run.id} open={index === 0} className={`rounded-xl border px-3 py-2 ${isDark ? 'border-slate-800' : 'border-slate-200'}`}>
                  <summary className="cursor-pointer text-xs">
                    <span className={`font-bold ${RUN_TONE[run.status]}`}>{t.status[run.status]}</span>
                    <span className="ml-2">{formatTime(run.started_at)}</span>
                    <span className={`ml-2 ${muted}`}>
                      {t.trigger[run.trigger]}
                      {run.exit_code !== null && ` · ${t.exitCode} ${run.exit_code}`}
                      {run.duration_ms !== null && ` · ${formatDuration(run.duration_ms)}`}
                    </span>
                  </summary>
                  {run.status !== 'running' && (
                    <>
                      {run.truncated && <p className={`mt-2 text-[0.6875rem] ${muted}`}>{t.truncated}</p>}
                      {run.output ? (
                        <pre className={`mt-2 max-h-40 overflow-auto whitespace-pre-wrap break-all rounded-lg p-2 text-[0.6875rem] font-mono ${isDark ? 'bg-slate-950/60' : 'bg-slate-50'}`}>
                          {run.output}
                        </pre>
                      ) : (
                        <p className={`mt-2 text-[0.6875rem] ${muted}`}>{t.noOutput}</p>
                      )}
                    </>
                  )}
                </details>
              ))
            )}
          </div>
          <p className={`text-[0.6875rem] ${muted}`}>{t.historyNote}</p>
        </div>
      </WindowModal>

      <WindowModal open={removeId !== null} onClose={() => setRemoveId(null)} title={t.remove} maxWidth="sm">
        <p className={`text-sm mb-4 ${muted}`}>{t.removeConfirm}</p>
        <div className="flex justify-end gap-2">
          <button type="button" onClick={() => setRemoveId(null)} className={`px-4 py-2 rounded-xl text-xs font-bold border ${btnSecondary}`}>
            {t.cancel}
          </button>
          <button
            type="button"
            disabled={busy}
            onClick={() => removeId && remove(removeId)}
            className="px-4 py-2 rounded-xl text-xs font-bold bg-red-600 hover:bg-red-500 text-white disabled:opacity-50"
          >
            {t.remove}
          </button>
        </div>
      </WindowModal>
    </ModuleViewport>
  );
}
