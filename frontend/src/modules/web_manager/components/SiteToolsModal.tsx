/**
 * Website row actions: download a backup, and fix file permissions.
 */
import { useEffect, useRef, useState } from 'react';
import * as Icons from 'lucide-react';
import WindowModal from '../../../core/shell/WindowModal';
import { apiFetch, fetchStreamTicket } from '../../../core/authHeaders';
import { jobsApi } from '../../../core/platform';

const API = '/api/web_manager/sites';

export interface SiteAction {
  kind: 'backup' | 'permissions';
  filename: string;
  engine: 'nginx' | 'apache';
  domain: string;
}

interface Props {
  action: SiteAction | null;
  isDark: boolean;
  language: string;
  onClose: () => void;
}

interface Info {
  folder: string;
  database_allowed?: boolean;
  databases?: string[];
  detected?: { name: string; source: string } | null;
  user?: string;
  group?: string;
  nested_sites?: string[];
}

const TEXT = {
  en: {
    backupTitle: 'Download backup',
    permTitle: 'Fix permissions',
    folder: 'Website folder',
    contains: 'The archive holds the website files, the web server config and the database you pick. It includes the site’s own config files, so keep it private.',
    database: 'Database',
    noDatabase: 'Do not include a database',
    detected: 'Detected in',
    notFound: 'not found on this server',
    noneDetected: 'No database detected. Pick one if the site uses it.',
    noDbAccess: 'Database Manager access is needed to include a database.',
    create: 'Create backup',
    keepOpen: 'Keep this window open until the download starts.',
    ready: 'Backup ready. The download has started.',
    expires: 'The server deletes it after 24 hours.',
    again: 'Download again',
    backupFailed: 'Backup failed',
    owner: 'New owner',
    rules: 'Folders become 755 and files 644. wp-config.php and .env stay at 640 or stricter. Symlinks are skipped.',
    nested: 'This folder also contains other websites, which will change too:',
    fix: 'Fix permissions',
    fixed: (dirs: number, files: number) => `Done. Updated ${dirs} folders and ${files} files.`,
    skipped: (links: number, other: number) => `Skipped ${links} symlinks and ${other} other items.`,
    fixFailed: 'Could not fix permissions',
    loading: 'Loading...',
    cancel: 'Cancel',
    close: 'Close',
    failed: 'Request failed.',
    timeout: 'Still running. Check the Task Center.',
  },
  vi: {
    backupTitle: 'Tải bản sao lưu',
    permTitle: 'Sửa phân quyền',
    folder: 'Thư mục website',
    contains: 'Tệp nén gồm mã nguồn website, cấu hình web server và database bạn chọn. Trong đó có cả file cấu hình của website, hãy giữ kín.',
    database: 'Database',
    noDatabase: 'Không kèm database',
    detected: 'Phát hiện trong',
    notFound: 'không có trên máy chủ',
    noneDetected: 'Không phát hiện database. Hãy chọn nếu website có dùng.',
    noDbAccess: 'Cần quyền Database Manager để kèm database.',
    create: 'Tạo bản sao lưu',
    keepOpen: 'Giữ cửa sổ này mở cho đến khi bắt đầu tải.',
    ready: 'Đã tạo bản sao lưu. Đang tải xuống.',
    expires: 'Máy chủ sẽ xóa tệp sau 24 giờ.',
    again: 'Tải lại',
    backupFailed: 'Sao lưu thất bại',
    owner: 'Chủ sở hữu mới',
    rules: 'Thư mục đặt 755, file đặt 644. wp-config.php và .env giữ ở 640 hoặc chặt hơn. Bỏ qua symlink.',
    nested: 'Thư mục này còn chứa website khác, các website đó cũng bị thay đổi:',
    fix: 'Sửa phân quyền',
    fixed: (dirs: number, files: number) => `Xong. Đã cập nhật ${dirs} thư mục và ${files} file.`,
    skipped: (links: number, other: number) => `Bỏ qua ${links} symlink và ${other} mục khác.`,
    fixFailed: 'Không sửa được phân quyền',
    loading: 'Đang tải...',
    cancel: 'Hủy',
    close: 'Đóng',
    failed: 'Yêu cầu thất bại.',
    timeout: 'Vẫn đang chạy. Xem trong Task Center.',
  },
};

type Phase = 'loading' | 'ready' | 'running' | 'done' | 'error';

async function request(url: string, fallback: string, body?: unknown) {
  const res = await apiFetch(
    url,
    body ? { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) } : {},
  );
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data?.error?.message || data?.detail || fallback);
  return data;
}

export default function SiteToolsModal({ action, isDark, language, onClose }: Props) {
  const tr = TEXT[language === 'vi' ? 'vi' : 'en'];
  const [phase, setPhase] = useState<Phase>('loading');
  const [info, setInfo] = useState<Info | null>(null);
  const [database, setDatabase] = useState('');
  const [progress, setProgress] = useState(0);
  const [result, setResult] = useState<any>(null);
  const [error, setError] = useState('');
  // Bumped whenever the dialog changes, so late responses are ignored.
  const run = useRef(0);

  const query = action ? `?filename=${encodeURIComponent(action.filename)}&engine=${action.engine}` : '';

  useEffect(() => {
    const id = ++run.current;
    if (!action) return;
    setPhase('loading');
    setInfo(null);
    setResult(null);
    setError('');
    setProgress(0);
    setDatabase('');
    const url = action.kind === 'backup' ? `${API}/backup/options${query}` : `${API}/permissions${query}`;
    request(url, tr.failed)
      .then((data: Info) => {
        if (run.current !== id) return;
        setInfo(data);
        setDatabase(data.detected?.name || '');
        setPhase('ready');
      })
      .catch((e: Error) => {
        if (run.current !== id) return;
        setError(e.message);
        setPhase('error');
      });
    return () => {
      run.current += 1;
    };
  }, [action]);

  const download = async (backup: { backup_id: string; download_name: string }) => {
    const ticket = await fetchStreamTicket();
    if (!ticket) {
      setError(tr.failed);
      return;
    }
    const link = document.createElement('a');
    link.href = `${API}/backup/download/${backup.backup_id}?ticket=${encodeURIComponent(ticket)}`;
    link.download = backup.download_name;
    document.body.appendChild(link);
    link.click();
    link.remove();
  };

  const start = async () => {
    if (!action || !info) return;
    const id = run.current;
    setPhase('running');
    setError('');
    setProgress(0);
    try {
      const site = { filename: action.filename, engine: action.engine };
      const { job_id } =
        action.kind === 'backup'
          ? await request(`${API}/backup`, tr.failed, { ...site, database: database || null })
          : await request(`${API}/permissions/fix`, tr.failed, { ...site, expected_folder: info.folder });
      const deadline = Date.now() + 60 * 60 * 1000;
      while (run.current === id) {
        const job = await jobsApi.get(job_id);
        if (run.current !== id) return;
        setProgress(job.progress || 0);
        if (job.status === 'success') {
          setResult(job.result);
          setPhase('done');
          if (action.kind === 'backup') await download(job.result);
          return;
        }
        if (job.status === 'failed' || job.status === 'cancelled') {
          throw new Error((job.error || job.message || tr.failed).replace(/^RuntimeError: /, ''));
        }
        if (Date.now() > deadline) throw new Error(tr.timeout);
        await new Promise((resolve) => setTimeout(resolve, 1000));
      }
    } catch (e: any) {
      if (run.current !== id) return;
      setError(e?.message || tr.failed);
      setPhase('error');
    }
  };

  const isBackup = action?.kind === 'backup';
  const muted = isDark ? 'text-slate-400' : 'text-slate-500';
  const box = `rounded-xl border px-3 py-2.5 text-xs flex items-start gap-2`;
  const warnBox = `${box} ${isDark ? 'border-amber-500/30 bg-amber-950/20 text-amber-200' : 'border-amber-200 bg-amber-50 text-amber-900'}`;
  const missing = Boolean(info?.detected && !info.databases?.includes(info.detected.name));

  return (
    <WindowModal
      open={!!action}
      onClose={onClose}
      closeOnBackdropClick={phase !== 'running'}
      title={action ? `${isBackup ? tr.backupTitle : tr.permTitle}: ${action.domain}` : ''}
      maxWidth="lg"
    >
      <div className="space-y-4 p-4 text-xs" data-testid="site-tools">
        {phase === 'loading' && (
          <div className={`flex items-center gap-2 py-4 ${muted}`}>
            <Icons.Loader className="h-4 w-4 animate-spin text-blue-500" /> {tr.loading}
          </div>
        )}

        {info && (
          <div>
            <div className={`mb-1 font-semibold ${muted}`}>{tr.folder}</div>
            <code className="break-all font-mono">{info.folder}</code>
          </div>
        )}

        {info && isBackup && (
          <>
            <p className={muted}>{tr.contains}</p>
            {info.database_allowed ? (
              <label className="block">
                <span className={`mb-1 block font-semibold ${muted}`}>{tr.database}</span>
                <select
                  value={database}
                  disabled={phase === 'running'}
                  onChange={(e) => setDatabase(e.target.value)}
                  className={`w-full rounded-lg border px-3 py-2 font-mono focus:border-blue-500 focus:outline-none ${
                    isDark ? 'border-slate-700 bg-slate-800 text-slate-200' : 'border-slate-200 bg-white text-slate-800'
                  }`}
                >
                  <option value="">{tr.noDatabase}</option>
                  {missing && (
                    <option value={info.detected!.name}>
                      {info.detected!.name} ({tr.notFound})
                    </option>
                  )}
                  {info.databases?.map((name) => (
                    <option key={name} value={name}>
                      {name}
                    </option>
                  ))}
                </select>
                <span className={`mt-1 block ${muted}`}>
                  {info.detected ? `${tr.detected} ${info.detected.source}: ${info.detected.name}` : tr.noneDetected}
                </span>
              </label>
            ) : (
              <p className={warnBox}>{tr.noDbAccess}</p>
            )}
          </>
        )}

        {info && !isBackup && (
          <>
            <div>
              <div className={`mb-1 font-semibold ${muted}`}>{tr.owner}</div>
              <code className="font-mono">
                {info.user}:{info.group}
              </code>
            </div>
            <p className={muted}>{tr.rules}</p>
            {!!info.nested_sites?.length && (
              <div className={warnBox}>
                <Icons.AlertTriangle className="h-4 w-4 shrink-0" />
                <div>
                  {tr.nested}
                  {info.nested_sites.map((path) => (
                    <div key={path} className="break-all font-mono">{path}</div>
                  ))}
                </div>
              </div>
            )}
          </>
        )}

        {phase === 'running' && (
          <div>
            <div className={`h-1.5 overflow-hidden rounded-full ${isDark ? 'bg-slate-800' : 'bg-slate-200'}`}>
              <div className="h-full bg-blue-600 transition-all" style={{ width: `${Math.max(progress, 5)}%` }} />
            </div>
            {isBackup && <p className={`mt-2 ${muted}`}>{tr.keepOpen}</p>}
          </div>
        )}

        {phase === 'done' && result && (
          <div className={`${box} ${isDark ? 'border-green-600/30 bg-green-950/20 text-green-400' : 'border-green-200 bg-green-50 text-green-700'}`}>
            <Icons.CheckCircle2 className="h-4 w-4 shrink-0" />
            <div>
              {isBackup ? (
                <>
                  <div>{tr.ready}</div>
                  <div className="font-mono">
                    {result.download_name} ({(result.size / 1024 / 1024).toFixed(2)} MB)
                  </div>
                  <div>{tr.expires}</div>
                </>
              ) : (
                <>
                  <div>{tr.fixed(result.directories, result.files)}</div>
                  {(result.skipped_symlinks > 0 || result.skipped_special + result.skipped.length > 0) && (
                    <div>{tr.skipped(result.skipped_symlinks, result.skipped_special + result.skipped.length)}</div>
                  )}
                </>
              )}
            </div>
          </div>
        )}

        {error && (
          <div
            role="alert"
            className={`${box} ${isDark ? 'border-red-600/30 bg-red-950/20 text-red-400' : 'border-red-200 bg-red-50 text-red-600'}`}
          >
            <Icons.AlertCircle className="h-4 w-4 shrink-0" />
            <div className="min-w-0">
              <div className="font-semibold">{isBackup ? tr.backupFailed : tr.fixFailed}</div>
              <div className="break-words">{error}</div>
            </div>
          </div>
        )}

        <div className="flex justify-end gap-2">
          <button
            type="button"
            onClick={onClose}
            className={`rounded-lg border px-3 py-2 font-semibold ${
              isDark ? 'border-slate-700 bg-slate-800 hover:bg-slate-700' : 'border-slate-200 bg-slate-100 hover:bg-slate-200'
            }`}
          >
            {phase === 'done' ? tr.close : tr.cancel}
          </button>
          {phase === 'done' && isBackup && (
            <button
              type="button"
              onClick={() => download(result)}
              className="flex items-center gap-1.5 rounded-lg bg-blue-600 px-4 py-2 font-semibold text-white hover:bg-blue-500"
            >
              <Icons.Download className="h-3.5 w-3.5" /> {tr.again}
            </button>
          )}
          {info && phase !== 'done' && (
            <button
              type="button"
              onClick={start}
              disabled={phase === 'running'}
              className="flex items-center gap-1.5 rounded-lg bg-blue-600 px-4 py-2 font-semibold text-white hover:bg-blue-500 disabled:opacity-60"
            >
              {phase === 'running' && <Icons.Loader className="h-3.5 w-3.5 animate-spin" />}
              {isBackup ? tr.create : tr.fix}
            </button>
          )}
        </div>
      </div>
    </WindowModal>
  );
}
