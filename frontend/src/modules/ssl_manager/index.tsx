/**
 * SSL Manager — Desktop sidebar shell, certificates, issue, custom, auto-renew.
 */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { responseText, sanitizeMessage, type Feedback, type Operation, type OrphanCertificate } from './components/feedback';
import { useAppShellContext } from '../../core/hooks/useAppShellContext';
import { useIsWindowedModule } from '../../core/shell/WindowViewportContext';
import ModuleViewport from '../../core/shell/ModuleViewport';
import ModuleSidebarLayout from '../../core/shell/ModuleSidebarLayout';
import WindowModal from '../../core/shell/WindowModal';
import SslManagerSidebar, { type SslTab } from './components/SslManagerSidebar';
import { cn } from '../../lib/utils';
import * as Icons from 'lucide-react';

interface Certificate {
  domain: string;
  active: boolean;
  type: string;
  expiry: string;
  days_left?: number;
  orphan?: boolean;
  lineage?: string;
  usage?: 'in_use' | 'unused' | 'unknown';
  separate_certificate?: boolean;
  orphan_certificates?: OrphanCertificate[];
  can_delete?: boolean;
}

interface AutoRenewStatus {
  enabled: boolean;
  hour: number;
  minute: number;
  cron_installed: boolean;
  cron_expression: string | null;
  certbot_installed: boolean;
  certbot_timer: { active: boolean; source: string | null };
  last_run: string | null;
  last_status: string | null;
  last_message: string | null;
  log_file: string;
}

export default function SSLManagerDashboard() {
  const { theme, language } = useAppShellContext();
  const isDark = theme === 'dark';
  const windowed = useIsWindowedModule();

  const [tab, setTab] = useState<SslTab>('certificates');
  const [certs, setCerts] = useState<Certificate[]>([]);
  const [autoRenew, setAutoRenew] = useState<AutoRenewStatus | null>(null);
  const [loading, setLoading] = useState(false);
  const [msg, setMsg] = useState<Feedback | null>(null);
  const busyRef = useRef(false);
  const busy = msg?.status === 'running';
  const [deleteCert, setDeleteCert] = useState<string | null>(null);
  const [listWarning, setListWarning] = useState('');
  const l = (vi: string, en: string) => language === 'vi' ? vi : en;

  const [certbotDomain, setCertbotDomain] = useState('');
  const [certbotEmail, setCertbotEmail] = useState('');
  const [customDomain, setCustomDomain] = useState('');
  const [customPrivateKey, setCustomPrivateKey] = useState('');
  const [customCertificate, setCustomCertificate] = useState('');

  const [inlineDomain, setInlineDomain] = useState<string | null>(null);
  const [inlineEmail, setInlineEmail] = useState('');
  const [inlineMode, setInlineMode] = useState<'issue' | 'renew'>('issue');

  const [autoEnabled, setAutoEnabled] = useState(false);
  const [autoHour, setAutoHour] = useState(3);
  const [autoMinute, setAutoMinute] = useState(30);

  const token = localStorage.getItem('copanel_token');
  const authHeaders = useCallback(
    (json = false): HeadersInit => {
      const headers: Record<string, string> = {};
      if (json) headers['Content-Type'] = 'application/json';
      if (token) headers['Authorization'] = `Bearer ${token}`;
      return headers;
    },
    [token],
  );

  const tr = useMemo(
    () =>
      ({
        en: {
          title: 'SSL Manager',
          subtitle: "Let's Encrypt & custom certs",
          certificates: 'Certificates',
          issue: 'Issue LE',
          custom: 'Custom SSL',
          autoRenew: 'Auto Renew',
          certTitle: 'Domain certificates',
          certDesc: 'All domains detected from Nginx and certificate stores.',
          issueTitle: "Let's Encrypt",
          issueDesc: 'Issue a free certificate via Certbot for a new domain.',
          customTitle: 'Custom certificate',
          customDesc: 'Paste fullchain and private key for external SSL.',
          autoTitle: 'Auto renew',
          autoDesc: 'Schedule daily certbot renew via CoPanel cron. Reloads Nginx after renewal.',
          secured: 'Secured',
          noSsl: 'No SSL',
          issueBtn: 'Issue',
          renewBtn: 'Renew',
          renewAll: 'Renew all now',
          renewing: 'Renewing…',
          saveAuto: 'Save schedule',
          saving: 'Saving…',
          autoOn: 'Enable auto-renew',
          schedule: 'Daily at',
          lastRun: 'Last run',
          cronStatus: 'CoPanel cron',
          certbotTimer: 'OS certbot timer',
          active: 'Active',
          inactive: 'Inactive',
          installed: 'Installed',
          notInstalled: 'Not installed',
          loading: 'Loading…',
          noDomains: 'No domains found.',
          domain: 'Domain',
          email: 'Email',
          cancel: 'Cancel',
          confirmIssue: 'Issue certificate',
          confirmRenew: 'Renew certificate',
        },
        vi: {
          title: 'Quản lý SSL',
          subtitle: "Let's Encrypt & chứng chỉ tùy chỉnh",
          certificates: 'Chứng chỉ',
          issue: 'Cấp LE',
          custom: 'SSL tùy chỉnh',
          autoRenew: 'Tự gia hạn',
          certTitle: 'Chứng chỉ tên miền',
          certDesc: 'Tên miền từ Nginx và kho chứng chỉ.',
          issueTitle: "Let's Encrypt",
          issueDesc: 'Cấp chứng chỉ miễn phí qua Certbot.',
          customTitle: 'Chứng chỉ tùy chỉnh',
          customDesc: 'Dán fullchain và private key.',
          autoTitle: 'Tự động gia hạn',
          autoDesc: 'Lên lịch certbot renew hàng ngày qua cron CoPanel.',
          secured: 'Đã bảo mật',
          noSsl: 'Chưa SSL',
          issueBtn: 'Cấp',
          renewBtn: 'Gia hạn',
          renewAll: 'Gia hạn tất cả',
          renewing: 'Đang gia hạn…',
          saveAuto: 'Lưu lịch',
          saving: 'Đang lưu…',
          autoOn: 'Bật tự gia hạn',
          schedule: 'Hàng ngày lúc',
          lastRun: 'Lần chạy cuối',
          cronStatus: 'Cron CoPanel',
          certbotTimer: 'Timer certbot OS',
          active: 'Đang bật',
          inactive: 'Tắt',
          installed: 'Đã cài',
          notInstalled: 'Chưa cài',
          loading: 'Đang tải…',
          noDomains: 'Không có tên miền.',
          domain: 'Tên miền',
          email: 'Email',
          cancel: 'Hủy',
          confirmIssue: 'Xác nhận cấp SSL',
          confirmRenew: 'Xác nhận gia hạn',
        },
      })[language === 'vi' ? 'vi' : 'en'],
    [language],
  );

  const labels: Record<SslTab, string> = {
    certificates: tr.certificates,
    issue: tr.issue,
    custom: tr.custom,
    auto_renew: tr.autoRenew,
  };

  const tabMeta: Record<SslTab, { title: string; desc: string }> = {
    certificates: { title: tr.certTitle, desc: tr.certDesc },
    issue: { title: tr.issueTitle, desc: tr.issueDesc },
    custom: { title: tr.customTitle, desc: tr.customDesc },
    auto_renew: { title: tr.autoTitle, desc: tr.autoDesc },
  };

  const fetchCerts = useCallback(async () => {
    setLoading(true);
    try {
      const res = await fetch('/api/ssl_manager/certificates', { headers: authHeaders() });
      if (res.ok) {
        const d = await res.json();
        if (d.data) setCerts(d.data);
            setListWarning(typeof d.warning === 'string' ? sanitizeMessage(d.warning) : '');
      }
    } catch {
      /* ignore */
    } finally {
      setLoading(false);
    }
  }, [authHeaders]);

  const fetchAutoRenew = useCallback(async () => {
    try {
      const res = await fetch('/api/ssl_manager/auto_renew', { headers: authHeaders() });
      if (res.ok) {
        const d = await res.json();
        const data = d.data as AutoRenewStatus;
        setAutoRenew(data);
        setAutoEnabled(!!data.enabled);
        setAutoHour(data.hour ?? 3);
        setAutoMinute(data.minute ?? 30);
      }
    } catch {
      /* ignore */
    }
  }, [authHeaders]);

  useEffect(() => {
    fetchCerts();
    fetchAutoRenew();
  }, [fetchCerts, fetchAutoRenew]);


  const runOperation = async (
    operation: Operation,
    location: string,
    url: string,
    method: 'POST' | 'DELETE',
    body?: Record<string, unknown>,
    onSuccess?: () => void,
  ) => {
    if (busyRef.current) return;
    busyRef.current = true;
    const progress: Record<Operation, string> = {
      issue: l('Đang cấp chứng chỉ… (có thể mất 30–60 giây)', 'Issuing certificate… (may take 30–60 seconds)'),
      renew: l('Đang gia hạn chứng chỉ… (có thể mất 30–60 giây)', 'Renewing certificate… (may take 30–60 seconds)'),
      renewAll: l('Đang gia hạn tất cả chứng chỉ… (có thể mất 30–60 giây)', 'Renewing all certificates… (may take 30–60 seconds)'),
      delete: l('Đang xóa chứng chỉ…', 'Deleting certificate…'),
      custom: l('Đang lưu chứng chỉ tùy chỉnh…', 'Saving custom certificate…'),
      auto: l('Đang lưu cài đặt tự gia hạn…', 'Saving auto-renew settings…'),
    };
    setMsg({ status: 'running', operation, location, text: progress[operation] });
    try {
      const res = await fetch(url, {
        method,
        headers: authHeaders(body !== undefined),
        ...(body !== undefined ? { body: JSON.stringify(body) } : {}),
      });
      const raw = await res.text();
      let d: any = null;
      try {
        d = raw ? JSON.parse(raw) : null;
      } catch {
        d = null;
      }
      if (res.ok && d && d.status !== 'error') {
        onSuccess?.();
        await fetchCerts();
        if (operation === 'auto' || operation === 'renewAll') await fetchAutoRenew();
        setMsg({
          status: 'success',
          operation,
          location,
          text: typeof d.message === 'string' && d.message.trim()
            ? sanitizeMessage(d.message)
            : l('Thao tác đã hoàn tất.', 'Operation completed.'),
        });
      } else {
        const fallback = l('Thao tác thất bại', 'Operation failed') + ' (HTTP ' + res.status + ').';
        setMsg({ status: 'error', operation, location, text: responseText(d, fallback) });
      }
    } catch {
      setMsg({
        status: 'error',
        operation,
        location,
        text: l(
          'Lỗi kết nối. Không xác định được kết quả; hãy kiểm tra lại danh sách chứng chỉ.',
          'Connection error. The result is unknown; check the certificate list again.',
        ),
      });
    } finally {
      busyRef.current = false;
    }
  };

  const handleRenewAll = () =>
    runOperation('renewAll', tab, '/api/ssl_manager/renew', 'POST');

  const handleRenewDomain = (domain: string) =>
    runOperation('renew', 'modal', '/api/ssl_manager/renew/' + encodeURIComponent(domain), 'POST');

  const handleIssue = (domain: string, email: string, location: 'modal' | 'issue') =>
    runOperation('issue', location, '/api/ssl_manager/issue', 'POST', { domain, email }, () => {
      setCertbotDomain('');
      setCertbotEmail('');
    });

  const handleCustom = (e: React.FormEvent) => {
    e.preventDefault();
    void runOperation(
      'custom', 'custom', '/api/ssl_manager/custom', 'POST',
      { domain: customDomain, private_key: customPrivateKey, certificate: customCertificate },
      () => {
        setCustomDomain('');
        setCustomPrivateKey('');
        setCustomCertificate('');
      },
    );
  };

  const handleSaveAutoRenew = () =>
    runOperation('auto', 'auto_renew', '/api/ssl_manager/auto_renew', 'POST', {
      enabled: autoEnabled,
      hour: autoHour,
      minute: autoMinute,
    });

  const openAction = (cert: Certificate) => {
    if (busyRef.current) return;
    setMsg(null);
    if (cert.active && cert.type === "Let's Encrypt") {
      setInlineMode('renew');
      setInlineDomain(cert.domain);
    } else {
      setInlineMode('issue');
      setInlineDomain(cert.domain);
      setInlineEmail(certbotEmail || 'admin@' + cert.domain);
    }
  };


  const card = cn(
    'rounded-2xl border p-5 shadow-sm',
    isDark ? 'bg-slate-900/60 border-slate-800' : 'bg-white border-slate-200',
  );
  const inputCls = cn(
    'w-full rounded-xl px-3 py-2.5 text-sm border transition focus:outline-none focus:border-teal-500',
    isDark
      ? 'bg-slate-950 border-slate-800 text-slate-100 placeholder-slate-600'
      : 'bg-slate-50 border-slate-200 text-slate-800 placeholder-slate-400',
  );

  const expiringCount = certs.filter((c) => c.active && (c.days_left ?? 99) <= 30).length;

  const renderFeedback = (location: string) => {
    if (!msg || msg.location !== location) return null;
    const running = msg.status === 'running';
    const success = msg.status === 'success';
    return (
      <div
        role={msg.status === 'error' ? 'alert' : 'status'}
        aria-live={msg.status === 'error' ? 'assertive' : 'polite'}
        className={cn(
          'my-4 p-3 border rounded-xl text-xs flex items-start gap-2 max-h-60 overflow-y-auto',
          running
            ? isDark ? 'border-blue-500/30 text-blue-300 bg-blue-950/20' : 'border-blue-200 text-blue-700 bg-blue-50'
            : success
              ? isDark ? 'border-emerald-500/30 text-emerald-300 bg-emerald-950/30' : 'border-emerald-200 text-emerald-700 bg-emerald-50'
              : isDark ? 'border-red-500/30 text-red-300 bg-red-950/30' : 'border-red-200 text-red-700 bg-red-50',
        )}
      >
        {running ? <Icons.Loader className="w-4 h-4 shrink-0 animate-spin" /> :
          success ? <Icons.CheckCircle2 className="w-4 h-4 shrink-0" /> :
          <Icons.AlertCircle className="w-4 h-4 shrink-0" />}
        <div className="min-w-0 flex-1">
          <p className="font-bold">{running ? msg.text : success ? l('Thành công', 'Success') : l('Lỗi', 'Error')}</p>
          {!running && <p className="mt-1 whitespace-pre-wrap break-words">{msg.text}</p>}
        </div>
      </div>
    );
  };

  const spinner = (operation: Operation, location: string) =>
    busy && msg?.operation === operation && msg.location === location
      ? <Icons.Loader className="inline-block w-3.5 h-3.5 mr-1 shrink-0 animate-spin" />
      : null;

  const renderDeleteButton = (name: string) => (
    <button
      type="button"
      disabled={busy}
      title={l('Xóa chứng chỉ', 'Delete certificate') + ' ' + name}
      aria-label={l('Xóa chứng chỉ', 'Delete certificate') + ' ' + name}
      onClick={() => {
        if (busyRef.current) return;
        setMsg(null);
        setDeleteCert(name);
      }}
      className={cn('inline-flex items-center gap-1 px-3 py-1.5 rounded-lg text-[0.6875rem] font-bold border transition disabled:opacity-50 disabled:cursor-not-allowed', isDark ? 'border-red-800 bg-red-950/40 text-red-400 hover:bg-red-900/40' : 'border-red-200 bg-red-50 text-red-700 hover:bg-red-100')}
    >
      <Icons.Trash2 className="w-3.5 h-3.5" />
      {l('Xóa', 'Delete')}
    </button>
  );

  const renderCertificates = () => (
    <div className="space-y-4">
      {renderFeedback('certificates')}
      {listWarning && (
        <div role="alert" className={cn('p-3 border rounded-xl text-xs', isDark ? 'border-amber-500/30 text-amber-300' : 'border-amber-200 text-amber-700')}>
          {listWarning}
        </div>
      )}
      {loading && certs.length === 0 ? (
        <div className="flex items-center gap-2 text-xs text-slate-400">
          <Icons.Loader className="w-4 h-4 animate-spin text-teal-500" /> {tr.loading}
        </div>
      ) : certs.length > 0 ? (
        <div className={cn('overflow-x-auto border rounded-xl', isDark ? 'border-slate-800' : 'border-slate-100')}>
          <table className="w-full text-left border-collapse text-xs">
            <thead>
              <tr className={cn('border-b font-bold uppercase tracking-wider', isDark ? 'bg-slate-950/60 border-slate-800 text-slate-400' : 'bg-slate-50 border-slate-100 text-slate-500')}>
                <th className="p-3">{tr.domain}</th>
                <th className="p-3">Status</th>
                <th className="p-3">Type</th>
                <th className="p-3">Expiry</th>
                <th className="p-3 text-center">Action</th>
              </tr>
            </thead>
            <tbody className={cn('divide-y font-mono', isDark ? 'divide-slate-800 text-slate-200' : 'divide-slate-100 text-slate-700')}>
              {certs.map((cert) => (
                <tr key={cert.domain} className={isDark ? 'hover:bg-slate-800/30' : 'hover:bg-slate-50'}>
                  <td className="p-3 min-w-[240px] font-bold text-teal-500">
                    {cert.lineage || cert.domain}
                    {cert.separate_certificate && (
                      <div className={cn('mt-1 font-sans text-[0.6875rem] font-normal', isDark ? 'text-slate-400' : 'text-slate-500')}>
                        {l('Chứng chỉ riêng', 'Separate certificate')}: {cert.lineage || cert.domain}
                      </div>
                    )}
                    {(cert.orphan_certificates || []).filter((item) => !item.is_primary).map((item) => (
                      <div key={item.name} className={cn('mt-2 flex flex-wrap items-center gap-2 rounded border p-2 font-normal', isDark ? 'border-amber-500/40' : 'border-amber-300')}>
                        <span className="break-all">{l('Chứng chỉ riêng', 'Separate certificate')}: {item.name}</span>
                        <span className="px-2 py-0.5 rounded border border-amber-500/30 text-amber-500 bg-amber-500/10 text-[0.625rem] font-bold whitespace-nowrap">
                          {l('Không dùng', 'Unused')}
                        </span>
                        {cert.can_delete && renderDeleteButton(item.name)}
                      </div>
                    ))}
                  </td>
                  <td className="p-3">
                   <div className="flex flex-wrap items-center gap-1">
                    <span className={cn('inline-block whitespace-nowrap px-2 py-0.5 rounded border text-[0.625rem] font-bold uppercase', cert.active ? 'border-emerald-500/30 text-emerald-500 bg-emerald-500/10' : 'border-red-500/30 text-red-500 bg-red-500/10')}>
                      {cert.active ? tr.secured : tr.noSsl}
                    </span>
                    {cert.usage === 'in_use' && (
                      <span className="inline-block whitespace-nowrap px-2 py-0.5 rounded border border-emerald-500/30 text-emerald-600 bg-emerald-500/10 text-[0.625rem] font-bold">
                        {l('Nginx đang dùng', 'Used by Nginx')}
                      </span>
                    )}
                    {cert.usage === 'unknown' && (
                      <span className="inline-block whitespace-nowrap px-2 py-0.5 rounded border border-slate-500/30 text-slate-500 bg-slate-500/10 text-[0.625rem] font-bold">
                        {l('Chưa xác định', 'Usage unknown')}
                      </span>
                    )}
                    {cert.orphan && (
                      <span className="inline-block px-2 py-0.5 rounded border border-amber-500/30 text-amber-500 bg-amber-500/10 text-[0.625rem] font-bold whitespace-nowrap">
                        {l('Không dùng', 'Unused')}
                      </span>
                    )}
                   </div>
                  </td>
                  <td className="p-3">{cert.type}</td>
                  <td className="p-3">
                    <span className={cn((cert.days_left ?? 99) <= 14 && cert.active ? 'text-amber-500 font-bold' : 'text-slate-400')}>
                      {cert.expiry}
                      {cert.days_left !== undefined && cert.days_left >= 0 && ` (${cert.days_left}d)`}
                    </span>
                  </td>
                  <td className="p-3 text-center">
                    <div className="flex items-center justify-center gap-2">
                    {!(cert.separate_certificate && cert.usage === 'unused') && (
                    <button
                      type="button"
                      onClick={() => openAction(cert)}
                      disabled={busy}
                      className={cn('px-3 py-1.5 rounded-lg text-[0.6875rem] font-bold border transition whitespace-nowrap', isDark ? 'border-teal-800 bg-teal-950/40 text-teal-400 hover:bg-teal-900/40' : 'border-teal-200 bg-teal-50 text-teal-700 hover:bg-teal-100')}
                    >
                      {cert.active && cert.type === "Let's Encrypt" ? tr.renewBtn : tr.issueBtn}
                    </button>
                    )}
                    {cert.can_delete && cert.usage !== 'in_use' && cert.usage !== 'unknown' && (cert.orphan_certificates || []).filter((item) => item.is_primary && (!cert.lineage || item.name === cert.lineage)).map((item) => (
                      <span key={item.name}>{renderDeleteButton(item.name)}</span>
                    ))}
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : (
        <p className={cn('text-xs', isDark ? 'text-slate-400' : 'text-slate-500')}>{tr.noDomains}</p>
      )}
    </div>
  );

  const renderIssue = () => (
    <form
      className="space-y-4"
      onSubmit={(e) => {
        e.preventDefault();
        handleIssue(certbotDomain, certbotEmail, 'issue');
      }}
    >
      <Field label={tr.domain} isDark={isDark}>
        <input value={certbotDomain} onChange={(e) => setCertbotDomain(e.target.value)} className={inputCls} placeholder="example.com" required />
      </Field>
      <Field label={tr.email} isDark={isDark}>
        <input type="email" value={certbotEmail} onChange={(e) => setCertbotEmail(e.target.value)} className={inputCls} placeholder="admin@example.com" required />
      </Field>
      <button type="submit" disabled={busy} className="px-4 py-2.5 rounded-xl bg-teal-600 hover:bg-teal-500 text-white text-sm font-bold flex items-center gap-2 disabled:opacity-50 disabled:cursor-not-allowed">
        {busy && msg?.operation === 'issue' && msg.location === 'issue' ? <Icons.Loader className="w-4 h-4 animate-spin" /> : <Icons.Zap className="w-4 h-4" />} {tr.issueBtn}
        </button>
        {renderFeedback('issue')}
    </form>
  );

  const renderCustom = () => (
    <form className="space-y-4" onSubmit={handleCustom}>
      <Field label={tr.domain} isDark={isDark}>
        <input value={customDomain} onChange={(e) => setCustomDomain(e.target.value)} className={inputCls} required />
      </Field>
      <Field label="Certificate (fullchain.pem)" isDark={isDark}>
        <textarea value={customCertificate} onChange={(e) => setCustomCertificate(e.target.value)} rows={4} className={cn(inputCls, 'font-mono resize-none')} required />
      </Field>
      <Field label="Private key" isDark={isDark}>
        <textarea value={customPrivateKey} onChange={(e) => setCustomPrivateKey(e.target.value)} rows={4} className={cn(inputCls, 'font-mono resize-none')} required />
      </Field>
      <button type="submit" disabled={busy} className="px-4 py-2.5 rounded-xl bg-blue-600 hover:bg-blue-500 text-white text-sm font-bold flex items-center gap-2 disabled:opacity-50 disabled:cursor-not-allowed">
        {busy && msg?.operation === 'custom' ? <Icons.Loader className="w-4 h-4 animate-spin" /> : <Icons.Save className="w-4 h-4" />} Save
        </button>
        {renderFeedback('custom')}
    </form>
  );

  const renderAutoRenew = () => (
    <div className="space-y-5">
      <label className={cn('flex items-center justify-between gap-4 p-4 rounded-xl border', isDark ? 'border-slate-800 bg-slate-950/50' : 'border-slate-200 bg-slate-50')}>
        <div>
          <p className={cn('text-sm font-bold', isDark ? 'text-slate-100' : 'text-slate-900')}>{tr.autoOn}</p>
          <p className={cn('text-xs mt-1', isDark ? 'text-slate-400' : 'text-slate-500')}>
            {tr.schedule} {String(autoHour).padStart(2, '0')}:{String(autoMinute).padStart(2, '0')} UTC
          </p>
        </div>
        <button
          type="button"
          disabled={busy} onClick={() => setAutoEnabled((v) => !v)}
          className={cn('relative w-11 h-6 rounded-full transition', autoEnabled ? 'bg-emerald-600' : isDark ? 'bg-slate-700' : 'bg-slate-300')}
        >
          <span className={cn('absolute top-0.5 h-5 w-5 rounded-full bg-white shadow transition', autoEnabled ? 'left-[22px]' : 'left-0.5')} />
        </button>
      </label>

      <div className="grid grid-cols-2 gap-3 max-w-xs">
        <Field label="Hour (0-23)" isDark={isDark}>
          <input disabled={busy} type="number" min={0} max={23} value={autoHour} onChange={(e) => setAutoHour(Number(e.target.value))} className={inputCls} />
        </Field>
        <Field label="Minute (0-59)" isDark={isDark}>
          <input disabled={busy} type="number" min={0} max={59} value={autoMinute} onChange={(e) => setAutoMinute(Number(e.target.value))} className={inputCls} />
        </Field>
      </div>

      {autoRenew && (
        <div className={cn('grid gap-2 text-xs', isDark ? 'text-slate-400' : 'text-slate-600')}>
          <StatusRow label={tr.cronStatus} value={autoRenew.cron_installed ? tr.installed : tr.notInstalled} ok={autoRenew.cron_installed} isDark={isDark} />
          <StatusRow label={tr.certbotTimer} value={autoRenew.certbot_timer?.active ? tr.active : tr.inactive} ok={autoRenew.certbot_timer?.active} isDark={isDark} />
          <StatusRow label="Certbot" value={autoRenew.certbot_installed ? tr.installed : tr.notInstalled} ok={autoRenew.certbot_installed} isDark={isDark} />
          {autoRenew.last_run && (
            <p>
              {tr.lastRun}: {new Date(autoRenew.last_run).toLocaleString()} — {autoRenew.last_status}
              {autoRenew.last_message ? ` (${autoRenew.last_message})` : ''}
            </p>
          )}
        </div>
      )}

      <div className="flex flex-wrap gap-2">
        <button
          type="button"
          onClick={handleSaveAutoRenew}
          disabled={busy}
          className="px-4 py-2.5 rounded-xl bg-emerald-600 hover:bg-emerald-500 text-white text-sm font-bold disabled:opacity-50"
        >
          {spinner('auto', 'auto_renew')}
          {busy && msg?.operation === 'auto' ? tr.saving : tr.saveAuto}
        </button>
        <button
          type="button"
          onClick={handleRenewAll}
          disabled={busy}
          className={cn('px-4 py-2.5 rounded-xl border text-sm font-bold flex items-center gap-2 disabled:opacity-50', isDark ? 'border-slate-700 text-slate-300' : 'border-slate-200 text-slate-600')}
        >
          {busy && msg?.operation === 'renewAll' ? <Icons.Loader className="w-4 h-4 animate-spin" /> : <Icons.RefreshCw className="w-4 h-4" />}
          {busy && msg?.operation === 'renewAll' ? tr.renewing : tr.renewAll}
        </button>
      </div>
      {renderFeedback('auto_renew')}
    </div>
  );

  return (
    <ModuleViewport className="flex min-h-0 flex-col overflow-hidden">
      <ModuleSidebarLayout
        isDark={isDark}
        mobileTitle={tr.title}
        className={isDark ? 'text-slate-100' : 'text-slate-900'}
        sidebar={
          <SslManagerSidebar
            tab={tab}
            onTab={(next) => {
              if (busyRef.current || next === tab) return;
              setMsg(null);
              setTab(next);
            }}
            isDark={isDark}
            labels={labels}
            title={tr.title}
            subtitle={tr.subtitle}
            autoRenewOn={autoRenew?.enabled}
            counts={{ certificates: certs.length || undefined, auto_renew: expiringCount || undefined }}
          />
        }
      >
        <div className="flex min-w-0 flex-1 flex-col overflow-hidden">
          <main className={cn('min-h-0 flex-1 overflow-y-auto', windowed ? 'p-5' : 'p-5 md:p-8')}>
            <header className="mb-6 flex flex-col gap-4 sm:flex-row sm:items-start sm:justify-between">
              <div className="space-y-1.5">
                <h2 className={cn('text-lg font-bold', isDark ? 'text-slate-100' : 'text-slate-900')}>{tabMeta[tab].title}</h2>
                <p className={cn('text-xs max-w-2xl', isDark ? 'text-slate-400' : 'text-slate-500')}>{tabMeta[tab].desc}</p>
              </div>
              {tab === 'certificates' && (
                <button
                  type="button"
                  onClick={handleRenewAll}
                  disabled={busy}
                  className="shrink-0 flex items-center gap-2 px-4 py-2 rounded-xl bg-emerald-600 hover:bg-emerald-500 text-white text-xs font-bold disabled:opacity-50"
                >
                  {busy && msg?.operation === 'renewAll' ? <Icons.Loader className="w-4 h-4 animate-spin" /> : <Icons.RefreshCw className="w-4 h-4" />}
                  {busy && msg?.operation === 'renewAll' ? tr.renewing : tr.renewAll}
                </button>
              )}
            </header>

            <div className={card}>
              {tab === 'certificates' && renderCertificates()}
              {tab === 'issue' && renderIssue()}
              {tab === 'custom' && renderCustom()}
              {tab === 'auto_renew' && renderAutoRenew()}
            </div>
          </main>
        </div>
      </ModuleSidebarLayout>

      <WindowModal
        open={!!inlineDomain}
        onClose={() => {
          if (busyRef.current) return;
          setInlineDomain(null);
          setMsg(null);
        }}
        title={inlineMode === 'renew' ? tr.confirmRenew : tr.confirmIssue}
        maxWidth="sm"
      >
        <div className="space-y-4 p-4">
          <p className={cn('font-mono text-sm font-bold break-all', isDark ? 'text-teal-400' : 'text-teal-600')}>{inlineDomain}</p>
          {inlineMode === 'issue' && (
            <Field label={tr.email} isDark={isDark}>
              <input type="email" value={inlineEmail} onChange={(e) => setInlineEmail(e.target.value)} className={inputCls} required disabled={busy || (msg?.location === 'modal' && msg.status === 'success')} />
            </Field>
          )}
          {renderFeedback('modal')}
          <div className="flex justify-end gap-2 border-t pt-3">
            <button type="button" disabled={busy} onClick={() => { if (!busyRef.current) { setInlineDomain(null); setMsg(null); } }} className={cn('px-3 py-2 rounded-xl text-xs font-bold border disabled:opacity-50', isDark ? 'border-slate-700' : 'border-slate-200')}>
              {msg?.location === 'modal' && msg.status === 'success' ? l('Đóng', 'Close') : tr.cancel}
            </button>
            {!(msg?.location === 'modal' && msg.status === 'success') && (
              <button
                type="button"
                disabled={busy}
                onClick={() => {
                  if (!inlineDomain || busyRef.current) return;
                  if (inlineMode === 'renew') void handleRenewDomain(inlineDomain);
                  else void handleIssue(inlineDomain, inlineEmail, 'modal');
                }}
                className="inline-flex items-center px-3 py-2 rounded-xl bg-teal-600 text-white text-xs font-bold disabled:opacity-50 disabled:cursor-not-allowed"
              >
                {spinner(inlineMode, 'modal')}
                {inlineMode === 'renew' ? tr.renewBtn : tr.issueBtn}
              </button>
            )}
          </div>
        </div>
      </WindowModal>

      <WindowModal
        open={!!deleteCert}
        onClose={() => {
          if (busyRef.current) return;
          setDeleteCert(null);
          setMsg(null);
        }}
        title={l('Xác nhận xóa chứng chỉ', 'Confirm certificate deletion')}
        maxWidth="sm"
      >
        <div className="space-y-4 p-4">
          <p className={cn('font-mono text-sm font-bold break-all', isDark ? 'text-red-400' : 'text-red-600')}>{deleteCert}</p>
          <p className="font-mono text-xs break-all">/etc/letsencrypt/live/{deleteCert}/</p>
          <p className="text-xs">
            {l(
              'Chỉ chứng chỉ có tên ở trên và khóa riêng của nó sẽ bị xóa. Các chứng chỉ khác cùng tên miền vẫn được giữ lại.',
              'Only the certificate named above and its private key will be deleted. Other certificates for the same domain will be kept.',
            )}
          </p>
          {renderFeedback('delete')}
          <div className="flex justify-end gap-2 border-t pt-3">
            <button
              type="button"
              disabled={busy}
              onClick={() => {
                if (busyRef.current) return;
                setDeleteCert(null);
                setMsg(null);
              }}
              className={cn('px-3 py-2 rounded-xl text-xs font-bold border disabled:opacity-50', isDark ? 'border-slate-700' : 'border-slate-200')}
            >
              {msg?.location === 'delete' && msg.status === 'success' ? l('Đóng', 'Close') : tr.cancel}
            </button>
            {!(msg?.location === 'delete' && msg.status === 'success') && (
              <button
                type="button"
                disabled={busy}
                onClick={() => {
                  if (!deleteCert || busyRef.current) return;
                  void runOperation('delete', 'delete', '/api/ssl_manager/certificates/' + encodeURIComponent(deleteCert), 'DELETE');
                }}
                className="inline-flex items-center px-3 py-2 rounded-xl bg-red-600 hover:bg-red-500 text-white text-xs font-bold disabled:opacity-50 disabled:cursor-not-allowed"
              >
                {spinner('delete', 'delete')}
                {l('Xóa', 'Delete')}
              </button>
            )}
          </div>
        </div>
      </WindowModal>
    </ModuleViewport>
  );
}

function Field({ label, children, isDark }: { label: string; children: React.ReactNode; isDark: boolean }) {
  return (
    <label className="flex flex-col gap-1">
      <span className={cn('text-[0.6875rem] font-bold uppercase tracking-wider', isDark ? 'text-slate-400' : 'text-slate-500')}>{label}</span>
      {children}
    </label>
  );
}

function StatusRow({ label, value, ok, isDark }: { label: string; value: string; ok: boolean; isDark: boolean }) {
  return (
    <div className="flex items-center justify-between gap-2">
      <span>{label}</span>
      <span className={cn('font-semibold', ok ? 'text-emerald-500' : isDark ? 'text-slate-500' : 'text-slate-400')}>{value}</span>
    </div>
  );
}
