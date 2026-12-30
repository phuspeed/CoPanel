import { useEffect, useState } from 'react';
import * as Icons from 'lucide-react';
import { api } from '../../../core/platform';
import { copyText } from '../../../lib/copyText';
import { cn } from '../../../lib/utils';

interface Props {
  job: any;
  isDark: boolean;
  vi: boolean;
}

export default function WizardCredentials({ job, isDark, vi }: Props) {
  const result = job.result || {};
  const db = result.database;
  const dep = result.deployment;
  const hasSecrets = !!(db?.password || dep?.admin_password);
  const [state, setState] = useState<{ loading: boolean; values: Record<string, string> }>({
    loading: hasSecrets,
    values: {},
  });
  const [copied, setCopied] = useState<string | null>(null);
  const [copyFailed, setCopyFailed] = useState(false);

  useEffect(() => {
    if (!hasSecrets) return;
    let active = true;
    // Defer so React StrictMode's simulated remount does not consume the credentials twice.
    const timer = window.setTimeout(() => {
      api<{ available: boolean; credentials: Record<string, string> }>(
        '/api/site_wizard/jobs/' + encodeURIComponent(job.id) + '/credentials',
        { method: 'POST' },
      )
        .then((res) => {
          if (active) setState({ loading: false, values: res?.available ? res.credentials || {} : {} });
        })
        .catch(() => {
          if (active) setState({ loading: false, values: {} });
        });
    }, 0);
    return () => {
      active = false;
      window.clearTimeout(timer);
      setState({ loading: false, values: {} });
    };
  }, [job.id, hasSecrets]);

  const t = vi
    ? {
        copy: 'Sao chép',
        copied: 'Đã sao chép',
        copyFailed: 'Không sao chép được. Hãy chọn và sao chép thủ công.',
        once: 'Mật khẩu chỉ hiển thị một lần. Hãy lưu lại trước khi rời màn hình này.',
        hidden: 'Mật khẩu đã được hiển thị trước đó hoặc không còn khả dụng.',
        db: 'Database',
        user: 'Tên người dùng',
        password: 'Mật khẩu',
        wpUser: 'Quản trị WordPress',
        wpPassword: 'Mật khẩu WordPress',
      }
    : {
        copy: 'Copy',
        copied: 'Copied',
        copyFailed: 'Could not copy. Select the value and copy it manually.',
        once: 'Passwords are shown only once. Save them before leaving this screen.',
        hidden: 'The passwords were already shown or are no longer available.',
        db: 'Database',
        user: 'User',
        password: 'Password',
        wpUser: 'WP admin',
        wpPassword: 'WP password',
      };

  async function copy(id: string, value: string) {
    try {
      if (await copyText(value)) {
        setCopyFailed(false);
        setCopied(id);
        window.setTimeout(() => setCopied((c) => (c === id ? null : c)), 1500);
        return;
      }
    } catch {
      /* show the error below */
    }
    setCopyFailed(true);
  }

  function item(id: string, label: string, value: unknown, copyable = true, mono = false) {
    const text = String(value ?? '-');
    return (
      <div className="flex justify-between items-center gap-3">
        <span className={cn('text-xs uppercase tracking-wider', isDark ? 'text-slate-400' : 'text-slate-600')}>{label}</span>
        <span className="flex min-w-0 items-center gap-2">
          <span data-credential={id} className={cn('text-sm break-all', isDark ? 'text-slate-100' : 'text-slate-800', mono && 'font-mono')}>
            {text}
          </span>
          {copyable && (
            <button
              type="button"
              onClick={() => void copy(id, text)}
              title={t.copy + ' — ' + label}
              aria-label={t.copy + ' — ' + label}
              className={cn(
                'shrink-0 inline-flex items-center gap-1 rounded-md border px-2 py-1 text-xs',
                isDark ? 'border-slate-700 text-slate-200 hover:bg-slate-800' : 'border-slate-300 text-slate-700 hover:bg-slate-100',
              )}
            >
              {copied === id ? <Icons.Check className="h-3.5 w-3.5" /> : <Icons.Copy className="h-3.5 w-3.5" />}
              {copied === id ? t.copied : t.copy}
            </button>
          )}
        </span>
      </div>
    );
  }

  function secret(id: string, label: string, key: string, masked: unknown) {
    const value = state.values[key];
    return item(id, label, value || masked, !!value, true);
  }

  const revealed = Object.keys(state.values).length > 0;
  return (
    <>
      {db && (
        <>
          {item('db-name', t.db, db.name)}
          {item('db-user', t.user, db.user)}
          {db.password ? secret('db-password', t.password, 'database_password', db.password) : null}
        </>
      )}
      {dep?.admin_url && (
        <a href={dep.admin_url} target="_blank" rel="noreferrer" className={cn('text-sm font-semibold hover:underline block', isDark ? 'text-violet-400' : 'text-violet-700')}>
          WordPress admin →
        </a>
      )}
      {dep?.admin_user && (
        <>
          {item('wp-user', t.wpUser, dep.admin_user)}
          {dep.admin_password ? secret('wp-password', t.wpPassword, 'wordpress_password', dep.admin_password) : null}
        </>
      )}
      {hasSecrets && !state.loading && (
        <p className={cn('text-xs', revealed ? (isDark ? 'text-amber-300' : 'text-amber-800') : (isDark ? 'text-slate-400' : 'text-slate-600'))}>
          {revealed ? t.once : t.hidden}
        </p>
      )}
      {copyFailed && <p role="alert" className={cn('text-xs', isDark ? 'text-red-400' : 'text-red-700')}>{t.copyFailed}</p>}
    </>
  );
}
