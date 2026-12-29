/**
 * Quick PHP limits for one PHP version: upload size, memory and execution time.
 */
import { useEffect, useRef, useState } from 'react';
import * as Icons from 'lucide-react';
import { apiFetch } from '../../../core/authHeaders';

interface Props {
  version: string;
  isDark: boolean;
  language: string;
  onSaved: () => void;
}

type Key = 'upload_mb' | 'memory_mb' | 'max_execution_time';
type Warning = Record<string, any> & { code: string };

const KEYS: Key[] = ['upload_mb', 'memory_mb', 'max_execution_time'];

const TEXT = {
  en: {
    title: 'PHP limits',
    labels: { upload_mb: 'Upload size', memory_mb: 'Memory limit', max_execution_time: 'Max execution time' },
    units: { upload_mb: 'MB', memory_mb: 'MB', max_execution_time: 'seconds' },
    hints: {
      upload_mb: 'Also sets post_max_size (+8 MB) and raises the nginx upload limit for sites on this version.',
      memory_mb: 'Memory one PHP request may use.',
      max_execution_time: 'How long one PHP request may run.',
    },
    range: (low: number, high: number) => `Enter a whole number from ${low} to ${high}.`,
    unlimited: 'Unlimited',
    save: 'Save limits',
    saving: 'Saving...',
    saved: 'Saved and PHP reloaded.',
    nginxUpdated: (sites: string) => `nginx upload limit raised for: ${sites}.`,
    loading: 'Loading...',
    failed: 'Request failed.',
    warnings: {
      ini_override: (w: Warning) => `${w.key} is still ${w.value}: a file in conf.d overrides php.ini.`,
      pool_override: (w: Warning) => `PHP-FPM pool "${w.pool}" forces ${w.key} = ${w.value}.`,
      nginx_timeout: (w: Warning) =>
        `nginx stops waiting for PHP after ${w.seconds}s on ${w.sites.join(', ')}. Raise fastcgi_read_timeout to use the full time.`,
      nginx_failed: (w: Warning) => `PHP limits were saved, but nginx could not be updated: ${w.detail}`,
      panel_vhost: (w: Warning) => `${w.site} was left unchanged. Raise client_max_body_size there by hand if needed.`,
    } as Record<string, (w: Warning) => string>,
  },
  vi: {
    title: 'Giới hạn PHP',
    labels: { upload_mb: 'Dung lượng tải lên', memory_mb: 'Giới hạn bộ nhớ', max_execution_time: 'Thời gian chạy tối đa' },
    units: { upload_mb: 'MB', memory_mb: 'MB', max_execution_time: 'giây' },
    hints: {
      upload_mb: 'Đặt luôn post_max_size (+8 MB) và tăng giới hạn tải lên của nginx cho website dùng phiên bản này.',
      memory_mb: 'Bộ nhớ tối đa cho một request PHP.',
      max_execution_time: 'Thời gian tối đa cho một request PHP.',
    },
    range: (low: number, high: number) => `Nhập số nguyên từ ${low} đến ${high}.`,
    unlimited: 'Không giới hạn',
    save: 'Lưu giới hạn',
    saving: 'Đang lưu...',
    saved: 'Đã lưu và reload PHP.',
    nginxUpdated: (sites: string) => `Đã tăng giới hạn tải lên của nginx cho: ${sites}.`,
    loading: 'Đang tải...',
    failed: 'Yêu cầu thất bại.',
    warnings: {
      ini_override: (w: Warning) => `${w.key} vẫn là ${w.value}: một file trong conf.d đang ghi đè php.ini.`,
      pool_override: (w: Warning) => `Pool PHP-FPM "${w.pool}" đang ép ${w.key} = ${w.value}.`,
      nginx_timeout: (w: Warning) =>
        `nginx ngừng chờ PHP sau ${w.seconds} giây ở ${w.sites.join(', ')}. Tăng fastcgi_read_timeout để dùng hết thời gian.`,
      nginx_failed: (w: Warning) => `Đã lưu giới hạn PHP nhưng không cập nhật được nginx: ${w.detail}`,
      panel_vhost: (w: Warning) => `Giữ nguyên ${w.site}. Nếu cần, hãy tự tăng client_max_body_size ở đó.`,
    } as Record<string, (w: Warning) => string>,
  },
};

const errorText = (data: any, fallback: string) => data?.error?.message || data?.detail || fallback;

export default function PhpLimitsCard({ version, isDark, language, onSaved }: Props) {
  const tr = TEXT[language === 'vi' ? 'vi' : 'en'];
  const [values, setValues] = useState<Record<Key, string>>({ upload_mb: '', memory_mb: '', max_execution_time: '' });
  const [ranges, setRanges] = useState<Record<Key, [number, number]> | null>(null);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  const [saved, setSaved] = useState<{ sites: string[]; warnings: Warning[] } | null>(null);
  const current = useRef(version);
  current.current = version;

  const show = (data: Record<string, number | null>) =>
    setValues({
      upload_mb: data.upload_mb?.toString() ?? '',
      memory_mb: data.memory_mb?.toString() ?? '',
      max_execution_time: data.max_execution_time?.toString() ?? '',
    });

  useEffect(() => {
    if (!version) return;
    setLoading(true);
    setError('');
    setSaved(null);
    setRanges(null);
    apiFetch(`/api/web_manager/php/limits/${version}`)
      .then(async (res) => {
        const data = await res.json().catch(() => ({}));
        if (current.current !== version) return;
        if (!res.ok) throw new Error(errorText(data, tr.failed));
        show(data.values);
        setRanges(data.ranges);
      })
      .catch((e: Error) => current.current === version && setError(e.message))
      .finally(() => current.current === version && setLoading(false));
  }, [version]);

  const invalid = (key: Key) => {
    if (!ranges) return true;
    const number = Number(values[key]);
    return !/^\d+$/.test(values[key]) || number < ranges[key][0] || number > ranges[key][1];
  };

  const save = async (event: React.FormEvent) => {
    event.preventDefault();
    if (KEYS.some(invalid)) return;
    setSaving(true);
    setError('');
    setSaved(null);
    try {
      const res = await apiFetch(`/api/web_manager/php/limits/${version}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(Object.fromEntries(KEYS.map((key) => [key, Number(values[key])]))),
      });
      const data = await res.json().catch(() => ({}));
      if (current.current !== version) return;
      if (!res.ok) throw new Error(errorText(data, tr.failed));
      show(data.values);
      setSaved({ sites: data.nginx_updated, warnings: data.warnings });
      onSaved();
    } catch (e: any) {
      setError(e?.message || tr.failed);
    } finally {
      setSaving(false);
    }
  };

  const muted = isDark ? 'text-slate-400' : 'text-slate-500';

  if (loading) {
    return (
      <div className={`flex items-center gap-2 py-6 text-xs ${muted}`}>
        <Icons.Loader className="h-4 w-4 animate-spin text-blue-500" /> {tr.loading}
      </div>
    );
  }

  return (
    <form onSubmit={save} className="space-y-4" noValidate>
      <h3 className={`text-xs font-bold uppercase tracking-wider ${isDark ? 'text-slate-300' : 'text-slate-600'}`}>
        {tr.title} — PHP {version}
      </h3>

      {ranges && (
        <div className="grid grid-cols-1 gap-4 lg:grid-cols-3">
          {KEYS.map((key) => (
            <label key={key} className="block text-xs">
              <span className="mb-1 block font-semibold">{tr.labels[key]}</span>
              <span
                className={`flex items-center rounded-lg border px-3 focus-within:border-blue-500 ${
                  isDark ? 'border-slate-700 bg-slate-800' : 'border-slate-200 bg-white'
                } ${values[key] && invalid(key) ? '!border-red-500' : ''}`}
              >
                <input
                  name={key}
                  type="number"
                  inputMode="numeric"
                  min={ranges[key][0]}
                  max={ranges[key][1]}
                  value={values[key]}
                  placeholder={tr.unlimited}
                  onChange={(e) => setValues((v) => ({ ...v, [key]: e.target.value }))}
                  className="w-full bg-transparent py-2 font-mono focus:outline-none"
                />
                <span className={`pl-2 ${muted}`}>{tr.units[key]}</span>
              </span>
              <span className={`mt-1 block ${values[key] && invalid(key) ? 'text-red-500' : muted}`}>
                {values[key] && invalid(key) ? tr.range(...ranges[key]) : tr.hints[key]}
              </span>
            </label>
          ))}
        </div>
      )}

      {error && (
        <div
          role="alert"
          className={`flex items-start gap-2 rounded-xl border px-3 py-2.5 text-xs ${
            isDark ? 'border-red-600/30 bg-red-950/20 text-red-400' : 'border-red-200 bg-red-50 text-red-600'
          }`}
        >
          <Icons.AlertCircle className="h-4 w-4 shrink-0" />
          <span className="break-words">{error}</span>
        </div>
      )}

      {saved && (
        <div className="space-y-2 text-xs">
          <div
            className={`rounded-xl border px-3 py-2.5 ${
              isDark ? 'border-green-600/30 bg-green-950/20 text-green-400' : 'border-green-200 bg-green-50 text-green-700'
            }`}
          >
            {tr.saved} {saved.sites.length > 0 && tr.nginxUpdated(saved.sites.join(', '))}
          </div>
          {saved.warnings.map((warning, index) => (
            <div
              key={index}
              className={`flex items-start gap-2 rounded-xl border px-3 py-2.5 ${
                isDark ? 'border-amber-500/30 bg-amber-950/20 text-amber-200' : 'border-amber-200 bg-amber-50 text-amber-900'
              }`}
            >
              <Icons.AlertTriangle className="h-4 w-4 shrink-0" />
              <span className="break-words">{tr.warnings[warning.code]?.(warning) ?? warning.code}</span>
            </div>
          ))}
        </div>
      )}

      {ranges && (
        <div className="flex justify-end">
          <button
            type="submit"
            disabled={saving || KEYS.some(invalid)}
            className="flex items-center gap-1.5 rounded-lg bg-blue-600 px-4 py-2 text-xs font-semibold text-white shadow transition hover:bg-blue-500 disabled:opacity-60"
          >
            {saving ? <Icons.Loader className="h-3.5 w-3.5 animate-spin" /> : <Icons.Save className="h-3.5 w-3.5" />}
            {saving ? tr.saving : tr.save}
          </button>
        </div>
      )}
    </form>
  );
}
