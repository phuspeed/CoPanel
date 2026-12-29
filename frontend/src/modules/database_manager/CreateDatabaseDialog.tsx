import { useEffect, useState } from 'react';
import * as Icons from 'lucide-react';
import { api, PlatformError } from '../../core/platform';
import WindowModal from '../../core/shell/WindowModal';

interface Connection {
  host: string;
  database: string;
  user: string;
  password: string;
}

interface Props {
  open: boolean;
  engine: 'mysql' | 'postgres';
  engineLabel: string;
  isDark: boolean;
  language: 'en' | 'vi';
  onClose: () => void;
  /** Called after anything was created; `user` is absent for a database without one. */
  onCreated: (database: string, user?: string) => void;
}

const COPY = {
  en: {
    title: 'Create database',
    dbName: 'Database name',
    withUser: 'Create a dedicated user',
    withUserHint: 'The user gets full access to this database only.',
    username: 'Username',
    password: 'Password',
    autoPassword: 'generated automatically',
    regenerate: 'Generate a new password',
    cancel: 'Cancel',
    create: 'Create',
    creating: 'Creating…',
    done: 'Done',
    successTitle: 'Database and user created',
    saveNow: 'Save the password now. It will not be shown again.',
    host: 'Host',
    database: 'Database',
    copy: (field: string) => `Copy ${field.toLowerCase()}`,
    copied: 'Copied',
    copyFailed: 'Could not copy. Select the text and copy it manually.',
    failed: 'Failed to create database',
    errors: {
      DB_EXISTS: () => 'This database already exists. Nothing was created.',
      USER_EXISTS: () => 'This user already exists. Nothing was created and its password is unchanged.',
      INVALID_NAME: () => 'Invalid or reserved database name. Use letters, digits and underscore (max 64; 63 for PostgreSQL).',
      INVALID_USER: () => 'Username must be 1–32 letters, digits or underscore.',
      INVALID_PASSWORD: () => 'Password must be 1–128 printable ASCII characters (no accented letters).',
      ENGINE_UNAVAILABLE: () => 'This database server is not installed. Nothing was created.',
      CHECK_FAILED: (d: string) => `Could not query the database server. Nothing was created. ${d}`,
      CREATE_FAILED: (d: string) => `Creation failed, so nothing was kept. ${d}`,
      ROLLBACK_FAILED: (d: string) => `Creation failed and cleanup was incomplete. ${d}`,
    },
  },
  vi: {
    title: 'Tạo database',
    dbName: 'Tên database',
    withUser: 'Tạo kèm user riêng',
    withUserHint: 'User này chỉ có toàn quyền trên database vừa tạo.',
    username: 'Tên user',
    password: 'Mật khẩu',
    autoPassword: 'tự động tạo',
    regenerate: 'Tạo mật khẩu mới',
    cancel: 'Hủy',
    create: 'Tạo',
    creating: 'Đang tạo…',
    done: 'Xong',
    successTitle: 'Đã tạo database và user',
    saveNow: 'Hãy lưu mật khẩu ngay, mật khẩu sẽ không được hiển thị lại.',
    host: 'Host',
    database: 'Database',
    copy: (field: string) => `Sao chép ${field.toLowerCase()}`,
    copied: 'Đã sao chép',
    copyFailed: 'Không sao chép được. Hãy bôi đen và sao chép thủ công.',
    failed: 'Tạo database thất bại',
    errors: {
      DB_EXISTS: () => 'Database này đã tồn tại. Chưa tạo gì cả.',
      USER_EXISTS: () => 'User này đã tồn tại. Chưa tạo gì cả và mật khẩu của user được giữ nguyên.',
      INVALID_NAME: () => 'Tên database không hợp lệ hoặc bị hệ thống giữ riêng. Chỉ dùng chữ, số và dấu gạch dưới (tối đa 64; PostgreSQL là 63).',
      INVALID_USER: () => 'Tên user gồm 1–32 chữ, số hoặc dấu gạch dưới.',
      INVALID_PASSWORD: () => 'Mật khẩu gồm 1–128 ký tự ASCII in được (không dấu).',
      ENGINE_UNAVAILABLE: () => 'Máy chủ database này chưa được cài. Chưa tạo gì cả.',
      CHECK_FAILED: (d: string) => `Không truy vấn được máy chủ database. Chưa tạo gì cả. ${d}`,
      CREATE_FAILED: (d: string) => `Tạo thất bại, không giữ lại gì. ${d}`,
      ROLLBACK_FAILED: (d: string) => `Tạo thất bại và chưa dọn dẹp hết. ${d}`,
    },
  },
};

/** `navigator.clipboard` only exists on HTTPS/localhost, and many panels run over plain HTTP. */
async function copyText(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    /* fall through to the legacy path */
  }
  const area = document.createElement('textarea');
  area.value = text;
  area.style.position = 'fixed';
  area.style.opacity = '0';
  document.body.appendChild(area);
  area.select();
  try {
    return document.execCommand('copy');
  } finally {
    area.remove();
  }
}

export default function CreateDatabaseDialog({
  open,
  engine,
  engineLabel,
  isDark,
  language,
  onClose,
  onCreated,
}: Props) {
  const t = COPY[language];
  const [name, setName] = useState('');
  const [withUser, setWithUser] = useState(true);
  const [customUser, setCustomUser] = useState<string | null>(null);
  const [password, setPassword] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [connection, setConnection] = useState<Connection | null>(null);
  const [copied, setCopied] = useState<keyof Connection | null>(null);

  const username = customUser ?? name.trim().slice(0, 32);

  async function fetchPassword(): Promise<string> {
    try {
      const data = await api<{ password: string }>(`/api/database_manager/engines/${engine}/password/generate`, {
        method: 'POST',
      });
      return data.password || '';
    } catch {
      return ''; // the server generates one when the field is left empty
    }
  }

  useEffect(() => {
    setName('');
    setWithUser(true);
    setCustomUser(null);
    setPassword('');
    setError(null);
    setConnection(null);
    setCopied(null);
    if (open) fetchPassword().then((generated) => setPassword((typed) => typed || generated));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);

  async function submit(event: React.FormEvent) {
    event.preventDefault();
    const database = name.trim();
    if (!database || busy) return;
    setBusy(true);
    setError(null);
    try {
      const base = `/api/database_manager/engines/${engine}/databases`;
      if (!withUser) {
        await api(base, { method: 'POST', body: { name: database } });
        onCreated(database);
        onClose();
        return;
      }
      const data = await api<{ connection: Connection }>(`${base}/with-user`, {
        method: 'POST',
        body: { name: database, user: username.trim() || null, password: password || null },
      });
      setConnection(data.connection);
      onCreated(data.connection.database, data.connection.user);
    } catch (err: unknown) {
      const detail = err instanceof Error ? err.message : '';
      const translate = err instanceof PlatformError ? t.errors[err.code as keyof typeof t.errors] : undefined;
      setError(translate ? translate(detail) : detail || t.failed);
    } finally {
      setBusy(false);
    }
  }

  async function copy(field: keyof Connection) {
    if (!connection) return;
    if (await copyText(connection[field])) {
      setError(null);
      setCopied(field);
      window.setTimeout(() => setCopied((current) => (current === field ? null : current)), 1500);
    } else {
      setError(t.copyFailed);
    }
  }

  const muted = isDark ? 'text-slate-400' : 'text-slate-500';
  const inputCls = `w-full rounded-xl border px-3 py-2 text-sm font-mono ${
    isDark ? 'bg-slate-950/40 border-slate-700 text-slate-100' : 'bg-white border-slate-200 text-slate-900'
  }`;
  const secondary = isDark
    ? 'bg-slate-800 hover:bg-slate-700 text-slate-200 border-slate-600'
    : 'bg-slate-50 hover:bg-slate-100 text-slate-700 border-slate-200';
  const errorBox = error && (
    <p
      role="alert"
      className={`rounded-xl border px-3 py-2 text-xs break-words ${
        isDark ? 'border-red-500/30 bg-red-500/10 text-red-300' : 'border-red-300 bg-red-50 text-red-600'
      }`}
    >
      {error}
    </p>
  );

  const rows: { field: keyof Connection; label: string }[] = [
    { field: 'host', label: t.host },
    { field: 'database', label: t.database },
    { field: 'user', label: t.username },
    { field: 'password', label: t.password },
  ];

  return (
    <WindowModal
      open={open}
      onClose={() => {
        if (!busy) onClose();
      }}
      title={`${connection ? t.successTitle : t.title} · ${engineLabel}`}
      maxWidth="md"
      closeOnBackdropClick={false}
    >
      {connection ? (
        <div className="p-4 space-y-3">
          <p className={`text-xs ${isDark ? 'text-amber-300' : 'text-amber-700'}`}>{t.saveNow}</p>
          <dl className={`rounded-xl border divide-y ${isDark ? 'border-slate-700 divide-slate-800' : 'border-slate-200 divide-slate-100'}`}>
            {rows.map(({ field, label }) => (
              <div key={field} className="flex items-center gap-3 px-3 py-2">
                <dt className={`w-20 shrink-0 text-xs ${muted}`}>{label}</dt>
                <dd className="flex-1 min-w-0 break-all font-mono text-sm select-all">{connection[field]}</dd>
                <button
                  type="button"
                  onClick={() => copy(field)}
                  title={copied === field ? t.copied : t.copy(label)}
                  aria-label={t.copy(label)}
                  className={`shrink-0 rounded-lg border p-1.5 ${secondary}`}
                >
                  {copied === field ? <Icons.Check className="w-3.5 h-3.5 text-emerald-500" /> : <Icons.Copy className="w-3.5 h-3.5" />}
                </button>
              </div>
            ))}
          </dl>
          {errorBox}
          <div className="flex justify-end">
            <button type="button" onClick={onClose} className="px-4 py-2 rounded-xl text-xs font-bold bg-blue-600 hover:bg-blue-500 text-white">
              {t.done}
            </button>
          </div>
        </div>
      ) : (
        <form onSubmit={submit} className="p-4 space-y-3">
          <label className="block space-y-1">
            <span className="text-xs font-bold">{t.dbName}</span>
            <input autoFocus value={name} onChange={(e) => setName(e.target.value)} placeholder="new_database" className={inputCls} />
          </label>
          <label className="flex items-start gap-2 cursor-pointer">
            <input type="checkbox" checked={withUser} onChange={(e) => setWithUser(e.target.checked)} className="mt-0.5 h-4 w-4 accent-blue-600" />
            <span>
              <span className="block text-sm font-semibold">{t.withUser}</span>
              <span className={`block text-xs ${muted}`}>{t.withUserHint}</span>
            </span>
          </label>
          {withUser && (
            <div className="space-y-3">
              <label className="block space-y-1">
                <span className="text-xs font-bold">{t.username}</span>
                <input
                  value={username}
                  onChange={(e) => setCustomUser(e.target.value)}
                  maxLength={32}
                  autoComplete="off"
                  spellCheck={false}
                  className={inputCls}
                />
              </label>
              <div className="space-y-1">
                <label htmlFor="db-dialog-password" className="block text-xs font-bold">{t.password}</label>
                <div className="flex gap-2">
                  <input
                    id="db-dialog-password"
                    value={password}
                    onChange={(e) => setPassword(e.target.value)}
                    placeholder={t.autoPassword}
                    maxLength={128}
                    autoComplete="off"
                    spellCheck={false}
                    className={inputCls}
                  />
                  <button
                    type="button"
                    onClick={() => fetchPassword().then((generated) => generated && setPassword(generated))}
                    title={t.regenerate}
                    aria-label={t.regenerate}
                    className={`shrink-0 rounded-xl border px-3 ${secondary}`}
                  >
                    <Icons.RefreshCw className="w-4 h-4" />
                  </button>
                </div>
              </div>
            </div>
          )}
          {errorBox}
          <div className="flex justify-end gap-2">
            <button type="button" onClick={onClose} disabled={busy} className={`px-4 py-2 rounded-xl text-xs font-bold border disabled:opacity-40 ${secondary}`}>
              {t.cancel}
            </button>
            <button type="submit" disabled={busy || !name.trim()} className="px-4 py-2 rounded-xl text-xs font-bold bg-emerald-600 hover:bg-emerald-500 text-white disabled:opacity-40">
              {busy ? t.creating : t.create}
            </button>
          </div>
        </form>
      )}
    </WindowModal>
  );
}
