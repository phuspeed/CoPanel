/**
 * Manual Site Backup Import & Restore modal (Admin only).
 * 3-step flow: Chunked Upload -> Inspect & Configure -> Progress & Show-Once Credentials.
 */
import { useEffect, useRef, useState } from 'react';
import * as Icons from 'lucide-react';
import WindowModal from '../../../core/shell/WindowModal';
import { apiFetch } from '../../../core/authHeaders';
import { jobsApi } from '../../../core/platform';
import { copyText } from '../../../lib/copyText';

const API = '/api/web_manager/sites/restore';

interface PreviewData {
  format_version: number;
  has_manifest: boolean;
  domain: string;
  aliases: string[];
  site_type: 'wordpress' | 'laravel' | 'php' | 'static' | 'proxy';
  docroot_rel: string;
  source_php_version: string | null;
  installed_php_versions: string[];
  default_php_version: string | null;
  php_blocked: boolean;
  has_database: boolean;
  db_dump_member: string | null;
  db_engine: string | null;
  db_name: string | null;
  db_charset: string | null;
  db_engine_available: boolean;
  file_count: number;
  total_files_size: number;
  has_wp_config: boolean;
  has_env: boolean;
  wp_cli_available: boolean;
  existing_domains: string[];
  domain_exists: boolean;
  vhost_hints: {
    docroot: string;
    proxy_port: number | null;
    custom_locations: string[];
  };
  warnings: string[];
}

interface Props {
  open: boolean;
  isDark: boolean;
  language: string;
  onClose: () => void;
  onRestored: () => void;
  onOpenPhpTab?: () => void;
}

function formatBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return '0 B';
  const units = ['B', 'KB', 'MB', 'GB'];
  let v = bytes;
  let i = 0;
  while (v >= 1024 && i < units.length - 1) {
    v /= 1024;
    i += 1;
  }
  return v.toFixed(i === 0 ? 0 : 1) + ' ' + units[i];
}

const TEXT = {
  en: {
    title: 'Import Site Backup',
    step1: '1. Upload Archive',
    step2: '2. Review & Configure',
    step3: '3. Restore & Summary',
    dropTitle: 'Choose a CoPanel site backup (.tar.gz)',
    dropHint: 'Large archives are uploaded in 16 MB chunks so they work smoothly behind Cloudflare.',
    chooseFile: 'Select .tar.gz file',
    uploading: 'Uploading backup...',
    inspecting: 'Inspecting archive contents...',
    cancelUpload: 'Cancel upload',
    uploadAnother: 'Choose a different file',
    domainLabel: 'Target Domain',
    domainHint: 'Change this if you want to restore the site under a new domain.',
    domainExists: 'This domain already exists on this server. Pick a different domain or remove the existing site first.',
    aliasesLabel: 'Domain Aliases (optional, comma-separated)',
    rootLabel: 'Website Folder',
    siteType: 'Detected Site Type',
    archiveFormat: 'Backup Format',
    filesSummary: 'Files in Archive',
    phpSection: 'PHP Runtime (Target Server)',
    sourcePhp: 'Source backup PHP',
    unknown: 'Unknown',
    targetPhp: 'Target PHP-FPM version',
    phpMismatch: (src: string, dst: string) =>
      'Backup came from PHP ' + src + ', restoring on PHP ' + dst + '. Older plugins or themes may need updates.',
    phpBlockedTitle: 'No PHP-FPM installed on this server',
    phpBlockedDesc:
      'Restore never installs PHP automatically. Install a PHP-FPM version in Web Manager -> PHP Manager first, then retry.',
    goToPhp: 'Open PHP Manager',
    dbSection: 'Database Restore',
    restoreDbToggle: 'Restore database dump',
    dbAutoNote: 'Creates a fresh database and user automatically and updates wp-config.php / .env.',
    noDbInArchive: 'This backup does not contain a database dump.',
    dbEngineUnavailable: (eng: string) => 'Database service (' + eng + ') is not running on this server.',
    wpSearchReplace: 'Run WP-CLI search-replace for the new domain',
    wpCliMissing: 'WP-CLI is not installed on this server; update siteurl/home manually after restore if changing domain.',
    vhostNotes: 'Web Server Config',
    vhostRegenNote: 'A fresh Nginx configuration will be generated from this server template (uploaded vhost config is not copied verbatim).',
    customLocations: 'Custom location blocks detected in backup vhost (review after restore if needed):',
    warningsTitle: 'Notes & Warnings',
    startRestore: 'Start Restore',
    starting: 'Starting...',
    restoring: 'Restoring website...',
    restoreSuccess: 'Website restored successfully!',
    restoreFailed: 'Restore failed',
    rollbackNote: 'Any partially created site folder, Nginx config, or database was rolled back automatically.',
    credsTitle: 'New Database Credentials (Shown Once)',
    credsOnce: 'Save these credentials now. They are shown only once and cannot be retrieved again.',
    credsHidden: 'Credentials were already viewed or are no longer available.',
    dbName: 'Database',
    dbUser: 'Username',
    dbPassword: 'Password',
    dbEngine: 'Engine',
    copy: 'Copy',
    copied: 'Copied',
    copyFailed: 'Copy failed — please select and copy manually.',
    nextStepsTitle: 'Next Steps',
    nextStepDns: 'Point your domain DNS A/AAAA record to this server IP address.',
    nextStepSsl: 'Open SSL Manager to issue a Let\'s Encrypt HTTPS certificate for this domain.',
    nextStepVerify: 'Open the site in your browser to verify everything loads properly.',
    configRewritten: 'Updated config file:',
    close: 'Close',
    cancel: 'Cancel',
    done: 'Done',
    invalidExt: 'Please select a .tar.gz or .tgz backup archive.',
    keepCustomNginx: 'Keep custom Nginx rules from the backup',
    nginxPreview: 'Preview of the Nginx vhost that will be written',
    nginxKept: 'Kept',
    nginxDropped: 'Dropped / replaced',
    nginxChanged: 'Changed',
    nginxNoCustom: 'No custom Nginx rules were found in the backup; the server template will be used.',
    nginxUnavailable: 'Custom Nginx rules cannot be used:',
    nginxFallbackNote: 'If nginx -t rejects the merged config, the clean template is used instead and a warning is shown.',
  },
  vi: {
    title: 'Khôi phục bản sao lưu website',
    step1: '1. Tải tệp lên',
    step2: '2. Kiểm tra & Cấu hình',
    step3: '3. Khôi phục & Kết quả',
    dropTitle: 'Chọn tệp sao lưu website CoPanel (.tar.gz)',
    dropHint: 'Tệp lớn được chia nhỏ từng phần 16 MB để tải ổn định ngay cả khi đi qua Cloudflare.',
    chooseFile: 'Chọn tệp .tar.gz',
    uploading: 'Đang tải bản sao lưu lên...',
    inspecting: 'Đang kiểm tra nội dung bản sao lưu...',
    cancelUpload: 'Hủy tải lên',
    uploadAnother: 'Chọn tệp khác',
    domainLabel: 'Tên miền đích',
    domainHint: 'Đổi tên miền ở đây nếu bạn muốn khôi phục sang tên miền mới.',
    domainExists: 'Tên miền này đã tồn tại trên máy chủ. Hãy đổi tên miền khác hoặc xóa website cũ trước.',
    aliasesLabel: 'Tên miền phụ / Aliases (tùy chọn, cách nhau bằng dấu phẩy)',
    rootLabel: 'Thư mục website',
    siteType: 'Loại website phát hiện',
    archiveFormat: 'Định dạng sao lưu',
    filesSummary: 'Số tệp trong bản sao lưu',
    phpSection: 'Phiên bản PHP (Máy chủ đích)',
    sourcePhp: 'PHP từ bản sao lưu nguồn',
    unknown: 'Không rõ',
    targetPhp: 'Phiên bản PHP-FPM đích',
    phpMismatch: (src: string, dst: string) =>
      'Bản sao lưu từ PHP ' + src + ', đang khôi phục lên PHP ' + dst + '. Một số plugin/theme cũ có thể cần cập nhật.',
    phpBlockedTitle: 'Chưa cài PHP-FPM trên máy chủ này',
    phpBlockedDesc:
      'Quá trình khôi phục không tự cài PHP. Hãy vào Quản lý Web -> Quản lý PHP để cài PHP-FPM trước rồi thử lại.',
    goToPhp: 'Mở Quản lý PHP',
    dbSection: 'Khôi phục Database',
    restoreDbToggle: 'Khôi phục tệp dump database',
    dbAutoNote: 'Tự động tạo database và user mới, đồng thời cập nhật wp-config.php / .env.',
    noDbInArchive: 'Bản sao lưu này không chứa tệp dump database.',
    dbEngineUnavailable: (eng: string) => 'Dịch vụ database (' + eng + ') chưa chạy trên máy chủ này.',
    wpSearchReplace: 'Chạy WP-CLI search-replace cho tên miền mới',
    wpCliMissing: 'Máy chủ chưa cài WP-CLI; nếu đổi tên miền hãy cập nhật siteurl/home thủ công sau khi khôi phục.',
    vhostNotes: 'Cấu hình Web Server',
    vhostRegenNote: 'Cấu hình Nginx mới sẽ được tạo từ mẫu chuẩn của máy chủ này (không sao chép nguyên văn file vhost từ bản sao lưu).',
    customLocations: 'Phát hiện các block location tùy chỉnh trong vhost gốc (kiểm tra lại sau khi khôi phục nếu cần):',
    warningsTitle: 'Lưu ý & Cảnh báo',
    startRestore: 'Bắt đầu khôi phục',
    starting: 'Đang khởi chạy...',
    restoring: 'Đang khôi phục website...',
    restoreSuccess: 'Khôi phục website thành công!',
    restoreFailed: 'Khôi phục thất bại',
    rollbackNote: 'Thư mục website, cấu hình Nginx và database tạo dở đã được hoàn tác tự động.',
    credsTitle: 'Thông tin Database mới (Chỉ hiển thị 1 lần)',
    credsOnce: 'Hãy lưu lại ngay. Mật khẩu chỉ hiển thị một lần duy nhất và không thể xem lại.',
    credsHidden: 'Thông tin đã được xem trước đó hoặc không còn khả dụng.',
    dbName: 'Database',
    dbUser: 'Tài khoản',
    dbPassword: 'Mật khẩu',
    dbEngine: 'Loại DB',
    copy: 'Sao chép',
    copied: 'Đã sao chép',
    copyFailed: 'Không sao chép được — hãy bôi đen và copy thủ công.',
    nextStepsTitle: 'Các bước tiếp theo',
    nextStepDns: 'Trỏ bản ghi DNS A/AAAA của tên miền về địa chỉ IP máy chủ này.',
    nextStepSsl: 'Mở mục Quản lý SSL (SSL Manager) để cấp chứng chỉ HTTPS Let\'s Encrypt.',
    nextStepVerify: 'Mở website trên trình duyệt để kiểm tra hoạt động.',
    configRewritten: 'Đã cập nhật tệp cấu hình:',
    close: 'Đóng',
    cancel: 'Hủy',
    done: 'Hoàn tất',
    invalidExt: 'Vui lòng chọn tệp sao lưu có đuôi .tar.gz hoặc .tgz.',
    keepCustomNginx: 'Giữ luật nginx tùy chỉnh từ bản sao lưu',
    nginxPreview: 'Xem trước vhost Nginx sẽ được ghi',
    nginxKept: 'Giữ lại',
    nginxDropped: 'Bỏ / thay thế',
    nginxChanged: 'Thay đổi',
    nginxNoCustom: 'Không tìm thấy luật Nginx tùy chỉnh trong bản sao lưu; sẽ dùng mẫu của máy chủ.',
    nginxUnavailable: 'Không dùng được luật Nginx tùy chỉnh:',
    nginxFallbackNote: 'Nếu nginx -t từ chối cấu hình đã ghép, hệ thống sẽ dùng mẫu sạch và hiển thị cảnh báo.',
  },
};

export default function SiteRestoreModal({
  open,
  isDark,
  language,
  onClose,
  onRestored,
  onOpenPhpTab,
}: Props) {
  const tr = language === 'vi' ? TEXT.vi : TEXT.en;
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const abortRef = useRef<AbortController | null>(null);

  const [step, setStep] = useState<'upload' | 'configure' | 'progress'>('upload');
  const [error, setError] = useState<string | null>(null);

  const [selectedFile, setSelectedFile] = useState<File | null>(null);
  const [uploading, setUploading] = useState(false);
  const [inspecting, setInspecting] = useState(false);
  const [uploadProgress, setUploadProgress] = useState<{ sent: number; total: number }>({ sent: 0, total: 0 });
  const [uploadId, setUploadId] = useState<string | null>(null);

  const [preview, setPreview] = useState<PreviewData | null>(null);
  const [domain, setDomain] = useState('');
  const [aliases, setAliases] = useState('');
  const [targetRoot, setTargetRoot] = useState('');
  const [phpVersion, setPhpVersion] = useState('');
  const [restoreDb, setRestoreDb] = useState(true);
  const [wpSearchReplace, setWpSearchReplace] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [vhostPlan, setVhostPlan] = useState<any>(null);
  const [keepCustomNginx, setKeepCustomNginx] = useState(false);
  const [keepCustomTouched, setKeepCustomTouched] = useState(false);

  const [jobId, setJobId] = useState<string | null>(null);
  const [job, setJob] = useState<any>(null);
  const [creds, setCreds] = useState<{ loading: boolean; values: Record<string, string> }>({
    loading: false,
    values: {},
  });
  const [copied, setCopied] = useState<string | null>(null);

  useEffect(() => {
    if (step !== 'configure' || !uploadId || domain.trim().length < 3) {
      return;
    }
    let cancelled = false;
    const timer = setTimeout(async () => {
      try {
        const res = await apiFetch(API + '/upload/' + uploadId + '/vhost-preview', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            domain: domain.trim().toLowerCase(),
            aliases: aliases.split(',').map((x) => x.trim().toLowerCase()).filter(Boolean),
            php_version: phpVersion || null,
            target_root: targetRoot.trim() || null,
          }),
        });
        const data = await res.json();
        if (cancelled || !res.ok) return;
        setVhostPlan(data.plan);
        if (!keepCustomTouched) setKeepCustomNginx(Boolean(data.plan?.default_keep_custom));
      } catch {
        /* preview is optional */
      }
    }, 350);
    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [step, uploadId, domain, aliases, phpVersion, targetRoot]);
  const [copyFailed, setCopyFailed] = useState(false);

  useEffect(() => {
    if (!open) {
      abortRef.current?.abort();
      setStep('upload');
      setError(null);
      setSelectedFile(null);
      setUploading(false);
      setInspecting(false);
      setUploadProgress({ sent: 0, total: 0 });
      setUploadId(null);
      setPreview(null);
      setDomain('');
      setAliases('');
      setTargetRoot('');
      setPhpVersion('');
      setRestoreDb(true);
      setWpSearchReplace(false);
      setSubmitting(false);
      setJobId(null);
      setJob(null);
      setCreds({ loading: false, values: {} });
      setCopied(null);
      setCopyFailed(false);
    }
  }, [open]);

  useEffect(() => {
    if (!jobId) return;
    let active = true;
    const poll = async () => {
      try {
        const j = await jobsApi.get(jobId);
        if (!active) return;
        setJob(j);
        if (j.status === 'success') {
          onRestored();
          return;
        }
        if (j.status === 'failed' || j.status === 'cancelled') {
          return;
        }
      } catch {
        /* keep polling */
      }
      if (active) window.setTimeout(poll, 1000);
    };
    poll();
    return () => {
      active = false;
    };
  }, [jobId]);

  const jobSucceeded = job?.status === 'success';
  const hasDbCreds = !!(jobSucceeded && job?.result?.database?.password);
  useEffect(() => {
    if (!jobId || !hasDbCreds) return;
    let active = true;
    setCreds({ loading: true, values: {} });
    const timer = window.setTimeout(async () => {
      try {
        const res = await apiFetch(API + '/jobs/' + encodeURIComponent(jobId) + '/credentials', {
          method: 'POST',
        });
        const data = await res.json();
        if (active) {
          setCreds({
            loading: false,
            values: data?.available ? data.credentials || {} : {},
          });
        }
      } catch {
        if (active) setCreds({ loading: false, values: {} });
      }
    }, 0);
    return () => {
      active = false;
      window.clearTimeout(timer);
    };
  }, [jobId, hasDbCreds]);

  const cleanupServerUpload = async (id: string | null) => {
    if (!id) return;
    try {
      await apiFetch(API + '/upload/' + encodeURIComponent(id), { method: 'DELETE' });
    } catch {
      /* best effort */
    }
  };

  const handleClose = () => {
    if (uploading) {
      abortRef.current?.abort();
    }
    if (uploadId && step !== 'progress') {
      void cleanupServerUpload(uploadId);
    }
    onClose();
  };

  const startChunkedUpload = async (file: File) => {
    const lower = file.name.toLowerCase();
    if (!lower.endsWith('.tar.gz') && !lower.endsWith('.tgz')) {
      setError(tr.invalidExt);
      return;
    }

    setError(null);
    setSelectedFile(file);
    setUploading(true);
    setInspecting(false);
    setUploadProgress({ sent: 0, total: file.size });

    const controller = new AbortController();
    abortRef.current = controller;
    let createdId: string | null = null;

    try {
      const initRes = await apiFetch(API + '/upload/init', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          filename: file.name,
          total_size: file.size,
        }),
        signal: controller.signal,
      });
      const initData = await initRes.json();
      if (!initRes.ok) {
        throw new Error(initData.detail || 'Could not initialize upload.');
      }
      createdId = initData.upload_id as string;
      const chunkSize: number = initData.chunk_size || 16 * 1024 * 1024;
      setUploadId(createdId);

      let offset = 0;
      while (offset < file.size) {
        const end = Math.min(offset + chunkSize, file.size);
        const slice = file.slice(offset, end);

        let attempts = 0;
        while (true) {
          try {
            const chunkRes = await apiFetch(
              API + '/upload/' + encodeURIComponent(createdId) + '/chunk?offset=' + offset,
              {
                method: 'PUT',
                headers: { 'Content-Type': 'application/octet-stream' },
                body: slice,
                signal: controller.signal,
              },
            );
            const chunkData = await chunkRes.json();
            if (!chunkRes.ok) {
              throw new Error(chunkData.detail || 'Chunk upload failed at offset ' + offset);
            }
            break;
          } catch (err: any) {
            if (controller.signal.aborted) throw err;
            attempts += 1;
            if (attempts >= 3) throw err;
            await new Promise((r) => window.setTimeout(r, 600 * attempts));
          }
        }

        offset = end;
        setUploadProgress({ sent: offset, total: file.size });
      }

      setUploading(false);
      setInspecting(true);

      const compRes = await apiFetch(API + '/upload/' + encodeURIComponent(createdId) + '/complete', {
        method: 'POST',
        signal: controller.signal,
      });
      const compData = await compRes.json();
      if (!compRes.ok) {
        throw new Error(compData.detail || 'Archive inspection failed.');
      }

      const prev = compData.preview as PreviewData;
      setPreview(prev);
      setDomain(prev.domain || '');
      setAliases((prev.aliases || []).join(', '));
      setTargetRoot(prev.domain ? '/var/www/' + prev.domain : '/var/www/');
      setPhpVersion(prev.default_php_version || '');
      const dbEngineReady = !!(prev.has_database && prev.db_engine_available);
      setRestoreDb(dbEngineReady);
      setWpSearchReplace(false);
      setStep('configure');
    } catch (err: any) {
      if (controller.signal.aborted) {
        if (createdId) void cleanupServerUpload(createdId);
      } else {
        setError(err?.message || 'Upload failed.');
        if (createdId) void cleanupServerUpload(createdId);
      }
      setUploadId(null);
    } finally {
      setUploading(false);
      setInspecting(false);
    }
  };

  const handleDomainChange = (next: string) => {
    const prevAutoRoot = domain ? '/var/www/' + domain : '/var/www/';
    setDomain(next);
    if (!targetRoot || targetRoot === prevAutoRoot) {
      setTargetRoot(next ? '/var/www/' + next : '/var/www/');
    }
  };

  const cleanDomain = domain.trim().toLowerCase();
  const domainCollides = !!(preview && cleanDomain && preview.existing_domains.includes(cleanDomain));
  const isPhpSite = !!(preview && ['php', 'wordpress', 'laravel'].includes(preview.site_type));
  const phpMismatch = !!(
    isPhpSite &&
    preview?.source_php_version &&
    phpVersion &&
    preview.source_php_version !== phpVersion
  );
  const dbEngineAvailable = !!(preview?.has_database && preview.db_engine_available);
  const domainChanged = !!(preview && cleanDomain && preview.domain && cleanDomain !== preview.domain);

  const canSubmit = !!(
    uploadId &&
    preview &&
    cleanDomain &&
    !domainCollides &&
    !preview.php_blocked &&
    !submitting
  );

  const handleExecuteRestore = async () => {
    if (!canSubmit || !uploadId) return;
    setSubmitting(true);
    setError(null);
    try {
      const aliasList = aliases
        .split(',')
        .map((s) => s.trim().toLowerCase())
        .filter(Boolean);
      const res = await apiFetch(API + '/execute', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          upload_id: uploadId,
          domain: cleanDomain,
          aliases: aliasList,
          php_version: isPhpSite ? phpVersion || null : null,
          target_root: targetRoot.trim() || null,
          restore_database: preview?.has_database ? restoreDb : false,
          keep_custom_nginx: keepCustomNginx,
          wp_search_replace:
            preview?.site_type === 'wordpress' && domainChanged && preview.wp_cli_available
              ? wpSearchReplace
              : false,
        }),
      });
      const data = await res.json();
      if (!res.ok) {
        throw new Error(data.detail || 'Could not start restore.');
      }
      setJobId(data.job_id);
      setStep('progress');
    } catch (err: any) {
      setError(err?.message || 'Could not start restore.');
    } finally {
      setSubmitting(false);
    }
  };

  const handleCopy = async (id: string, value: string) => {
    try {
      if (await copyText(value)) {
        setCopyFailed(false);
        setCopied(id);
        window.setTimeout(() => setCopied((c) => (c === id ? null : c)), 1500);
        return;
      }
    } catch {
      /* fallback error */
    }
    setCopyFailed(true);
  };

  const cardBg = isDark ? 'bg-slate-900/70 border-slate-800' : 'bg-slate-50 border-slate-200';
  const inputCls = isDark
    ? 'bg-slate-950 border-slate-700 text-slate-100 placeholder:text-slate-500'
    : 'bg-white border-slate-300 text-slate-900 placeholder:text-slate-400';

  const uploadPct =
    uploadProgress.total > 0 ? Math.min(100, Math.round((uploadProgress.sent / uploadProgress.total) * 100)) : 0;

  return (
    <WindowModal
      open={open}
      onClose={handleClose}
      title={tr.title}
      maxWidth="2xl"
      className="flex max-h-full max-w-2xl flex-col"
    >
      <div
        className={
          'flex items-center gap-2 px-5 py-3 border-b text-xs font-medium ' +
          (isDark ? 'border-slate-800 bg-slate-900/50 text-slate-400' : 'border-slate-200 bg-slate-50 text-slate-500')
        }
      >
        {(['upload', 'configure', 'progress'] as const).map((s, idx) => {
          const active = step === s;
          const label = s === 'upload' ? tr.step1 : s === 'configure' ? tr.step2 : tr.step3;
          return (
            <div key={s} className="flex items-center gap-2">
              {idx > 0 && <Icons.ChevronRight className="w-3.5 h-3.5 opacity-50" />}
              <span
                className={
                  active
                    ? isDark
                      ? 'text-blue-400 font-semibold'
                      : 'text-blue-600 font-semibold'
                    : ''
                }
              >
                {label}
              </span>
            </div>
          );
        })}
      </div>

      <div className="flex-1 overflow-y-auto p-5 space-y-4">
        {error && (
          <div
            className={
              'p-3.5 rounded-xl border text-xs flex items-start gap-2.5 ' +
              (isDark
                ? 'bg-red-950/30 border-red-800/50 text-red-300'
                : 'bg-red-50 border-red-200 text-red-700')
            }
          >
            <Icons.AlertCircle className="w-4 h-4 shrink-0 mt-0.5" />
            <span className="break-words">{error}</span>
          </div>
        )}

        {step === 'upload' && (
          <div className="space-y-4">
            <input
              ref={fileInputRef}
              type="file"
              accept=".tar.gz,.tgz,application/gzip,application/x-gzip"
              className="hidden"
              onChange={(e) => {
                const f = e.target.files?.[0];
                if (f) void startChunkedUpload(f);
                e.target.value = '';
              }}
            />

            {!uploading && !inspecting ? (
              <div
                onDragOver={(e) => e.preventDefault()}
                onDrop={(e) => {
                  e.preventDefault();
                  const f = e.dataTransfer.files?.[0];
                  if (f) void startChunkedUpload(f);
                }}
                className={
                  'rounded-2xl border-2 border-dashed p-8 text-center transition-colors ' +
                  (isDark
                    ? 'border-slate-700 hover:border-blue-500/60 bg-slate-900/40'
                    : 'border-slate-300 hover:border-blue-400 bg-slate-50/70')
                }
              >
                <div
                  className={
                    'mx-auto mb-3 w-12 h-12 rounded-2xl flex items-center justify-center ' +
                    (isDark ? 'bg-blue-500/15 text-blue-400' : 'bg-blue-50 text-blue-600')
                  }
                >
                  <Icons.UploadCloud className="w-6 h-6" />
                </div>
                <p className={'text-sm font-semibold ' + (isDark ? 'text-slate-100' : 'text-slate-900')}>
                  {tr.dropTitle}
                </p>
                <p className={'mt-1 text-xs max-w-md mx-auto ' + (isDark ? 'text-slate-400' : 'text-slate-500')}>
                  {tr.dropHint}
                </p>
                <button
                  type="button"
                  onClick={() => fileInputRef.current?.click()}
                  className="mt-4 inline-flex items-center gap-2 px-4 py-2 rounded-xl text-xs font-semibold text-white bg-blue-600 hover:bg-blue-500 transition-colors"
                >
                  <Icons.FolderOpen className="w-4 h-4" />
                  {tr.chooseFile}
                </button>
              </div>
            ) : (
              <div className={'rounded-2xl border p-5 space-y-3 ' + cardBg}>
                <div className="flex items-center justify-between gap-3">
                  <div className="flex items-center gap-2.5 min-w-0">
                    <Icons.Loader2 className="w-4 h-4 animate-spin text-blue-500 shrink-0" />
                    <span className={'text-xs font-semibold truncate ' + (isDark ? 'text-slate-100' : 'text-slate-900')}>
                      {inspecting ? tr.inspecting : tr.uploading}
                    </span>
                  </div>
                  {!inspecting && (
                    <span className="text-xs font-mono text-blue-500 shrink-0">{uploadPct}%</span>
                  )}
                </div>
                {selectedFile && (
                  <p className={'text-xs truncate ' + (isDark ? 'text-slate-400' : 'text-slate-500')}>
                    {selectedFile.name} ({formatBytes(uploadProgress.sent)} / {formatBytes(selectedFile.size)})
                  </p>
                )}
                <div className={'h-2 rounded-full overflow-hidden ' + (isDark ? 'bg-slate-800' : 'bg-slate-200')}>
                  <div
                    className={
                      'h-full transition-all duration-200 ' +
                      (inspecting ? 'w-full bg-emerald-500 animate-pulse' : 'bg-blue-500')
                    }
                    style={inspecting ? undefined : { width: uploadPct + '%' }}
                  />
                </div>
                {uploading && (
                  <div className="flex justify-end">
                    <button
                      type="button"
                      onClick={() => abortRef.current?.abort()}
                      className={
                        'px-3 py-1.5 rounded-lg text-xs font-medium ' +
                        (isDark ? 'bg-slate-800 text-slate-300 hover:bg-slate-700' : 'bg-slate-200 text-slate-700 hover:bg-slate-300')
                      }
                    >
                      {tr.cancelUpload}
                    </button>
                  </div>
                )}
              </div>
            )}
          </div>
        )}

        {step === 'configure' && preview && (
          <div className="space-y-4">
            <div className="grid grid-cols-3 gap-2.5">
              <div className={'rounded-xl border p-3 ' + cardBg}>
                <div className={'text-[11px] ' + (isDark ? 'text-slate-400' : 'text-slate-500')}>{tr.siteType}</div>
                <div className={'mt-0.5 text-xs font-bold uppercase ' + (isDark ? 'text-slate-100' : 'text-slate-900')}>
                  {preview.site_type}
                </div>
              </div>
              <div className={'rounded-xl border p-3 ' + cardBg}>
                <div className={'text-[11px] ' + (isDark ? 'text-slate-400' : 'text-slate-500')}>{tr.filesSummary}</div>
                <div className={'mt-0.5 text-xs font-bold ' + (isDark ? 'text-slate-100' : 'text-slate-900')}>
                  {preview.file_count.toLocaleString()} ({formatBytes(preview.total_files_size)})
                </div>
              </div>
              <div className={'rounded-xl border p-3 ' + cardBg}>
                <div className={'text-[11px] ' + (isDark ? 'text-slate-400' : 'text-slate-500')}>{tr.archiveFormat}</div>
                <div className={'mt-0.5 text-xs font-bold ' + (isDark ? 'text-slate-100' : 'text-slate-900')}>
                  {preview.format_version === 2 ? 'CoPanel v2' : preview.format_version === 1 ? 'CoPanel v1' : 'Auto-detected'}
                </div>
              </div>
            </div>

            <div className={'rounded-xl border p-4 space-y-3 ' + cardBg}>
              <div>
                <label className={'block text-xs font-semibold mb-1 ' + (isDark ? 'text-slate-200' : 'text-slate-800')}>
                  {tr.domainLabel}
                </label>
                <input
                  type="text"
                  value={domain}
                  onChange={(e) => handleDomainChange(e.target.value)}
                  placeholder="example.com"
                  className={'w-full px-3 py-2 rounded-lg border text-xs ' + inputCls}
                />
                <p className={'mt-1 text-[11px] ' + (isDark ? 'text-slate-400' : 'text-slate-500')}>{tr.domainHint}</p>
                {domainCollides && (
                  <p className="mt-1.5 text-xs font-medium text-red-500 flex items-center gap-1.5">
                    <Icons.AlertTriangle className="w-3.5 h-3.5 shrink-0" />
                    {tr.domainExists}
                  </p>
                )}
              </div>

              <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                <div>
                  <label className={'block text-xs font-semibold mb-1 ' + (isDark ? 'text-slate-200' : 'text-slate-800')}>
                    {tr.aliasesLabel}
                  </label>
                  <input
                    type="text"
                    value={aliases}
                    onChange={(e) => setAliases(e.target.value)}
                    placeholder="www.example.com"
                    className={'w-full px-3 py-2 rounded-lg border text-xs ' + inputCls}
                  />
                </div>
                <div>
                  <label className={'block text-xs font-semibold mb-1 ' + (isDark ? 'text-slate-200' : 'text-slate-800')}>
                    {tr.rootLabel}
                  </label>
                  <input
                    type="text"
                    value={targetRoot}
                    onChange={(e) => setTargetRoot(e.target.value)}
                    className={'w-full px-3 py-2 rounded-lg border text-xs font-mono ' + inputCls}
                  />
                </div>
              </div>
            </div>

            {isPhpSite && (
              <div className={'rounded-xl border p-4 space-y-2.5 ' + cardBg}>
                <div className="flex items-center justify-between gap-2">
                  <span className={'text-xs font-semibold ' + (isDark ? 'text-slate-200' : 'text-slate-800')}>
                    {tr.phpSection}
                  </span>
                  <span className={'text-[11px] ' + (isDark ? 'text-slate-400' : 'text-slate-500')}>
                    {tr.sourcePhp}:{' '}
                    <strong className={isDark ? 'text-slate-200' : 'text-slate-800'}>
                      {preview.source_php_version || tr.unknown}
                    </strong>
                    
                  </span>
                </div>

                {preview.php_blocked ? (
                  <div
                    className={
                      'p-3 rounded-lg border text-xs space-y-2 ' +
                      (isDark
                        ? 'bg-red-950/30 border-red-800/50 text-red-300'
                        : 'bg-red-50 border-red-200 text-red-700')
                    }
                  >
                    <div className="font-semibold flex items-center gap-1.5">
                      <Icons.ShieldAlert className="w-4 h-4 shrink-0" />
                      {tr.phpBlockedTitle}
                    </div>
                    <p>{tr.phpBlockedDesc}</p>
                    {onOpenPhpTab && (
                      <button
                        type="button"
                        onClick={() => {
                          handleClose();
                          onOpenPhpTab();
                        }}
                        className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-red-600 hover:bg-red-500 text-white font-semibold text-xs"
                      >
                        <Icons.Wrench className="w-3.5 h-3.5" />
                        {tr.goToPhp}
                      </button>
                    )}
                  </div>
                ) : (
                  <>
                    <div>
                      <label className={'block text-[11px] mb-1 ' + (isDark ? 'text-slate-400' : 'text-slate-500')}>
                        {tr.targetPhp}
                      </label>
                      <select
                        value={phpVersion}
                        onChange={(e) => setPhpVersion(e.target.value)}
                        className={'w-full px-3 py-2 rounded-lg border text-xs ' + inputCls}
                      >
                        {preview.installed_php_versions.map((v) => (
                          <option key={v} value={v}>
                            PHP {v}
                            {v === preview.default_php_version ? ' (default)' : ''}
                          </option>
                        ))}
                      </select>
                    </div>
                    {phpMismatch && preview.source_php_version && (
                      <div
                        className={
                          'p-2.5 rounded-lg border text-xs flex items-start gap-2 ' +
                          (isDark
                            ? 'bg-amber-950/30 border-amber-700/40 text-amber-300'
                            : 'bg-amber-50 border-amber-200 text-amber-800')
                        }
                      >
                        <Icons.AlertTriangle className="w-4 h-4 shrink-0 mt-0.5" />
                        <span>{tr.phpMismatch(preview.source_php_version, phpVersion)}</span>
                      </div>
                    )}
                  </>
                )}
              </div>
            )}

            <div className={'rounded-xl border p-4 space-y-2.5 ' + cardBg}>
              <div className="flex items-center justify-between">
                <span className={'text-xs font-semibold ' + (isDark ? 'text-slate-200' : 'text-slate-800')}>
                  {tr.dbSection}
                </span>
                {preview.has_database && preview.db_engine && (
                  <span className="text-[11px] font-mono uppercase px-2 py-0.5 rounded bg-blue-500/15 text-blue-500">
                    {preview.db_engine}
                  </span>
                )}
              </div>

              {!preview.has_database ? (
                <p className={'text-xs ' + (isDark ? 'text-slate-400' : 'text-slate-500')}>{tr.noDbInArchive}</p>
              ) : (
                <>
                  <label className="flex items-center gap-2 text-xs cursor-pointer">
                    <input
                      type="checkbox"
                      checked={restoreDb}
                      disabled={!dbEngineAvailable}
                      onChange={(e) => setRestoreDb(e.target.checked)}
                      className="rounded border-slate-400"
                    />
                    <span className={isDark ? 'text-slate-200' : 'text-slate-800'}>
                      {tr.restoreDbToggle} ({preview.db_dump_member || preview.db_name || 'SQL'})
                    </span>
                  </label>
                  {dbEngineAvailable ? (
                    <p className={'text-[11px] ' + (isDark ? 'text-slate-400' : 'text-slate-500')}>{tr.dbAutoNote}</p>
                  ) : (
                    <p className="text-xs text-amber-500">
                      {tr.dbEngineUnavailable(preview.db_engine || 'mysql')}
                    </p>
                  )}
                </>
              )}

              {preview.site_type === 'wordpress' && domainChanged && restoreDb && (
                <div className="pt-2 border-t border-slate-500/20">
                  <label className="flex items-center gap-2 text-xs cursor-pointer">
                    <input
                      type="checkbox"
                      checked={wpSearchReplace}
                      disabled={!preview.wp_cli_available}
                      onChange={(e) => setWpSearchReplace(e.target.checked)}
                      className="rounded border-slate-400"
                    />
                    <span className={isDark ? 'text-slate-200' : 'text-slate-800'}>
                      {tr.wpSearchReplace} ({preview.domain} → {cleanDomain})
                    </span>
                  </label>
                  {!preview.wp_cli_available && (
                    <p className={'mt-1 text-[11px] ' + (isDark ? 'text-amber-300' : 'text-amber-700')}>
                      {tr.wpCliMissing}
                    </p>
                  )}
                </div>
              )}
            </div>

            {vhostPlan && (
              <div className={'rounded-xl border p-4 space-y-2.5 ' + cardBg}>
                <label className="flex items-center gap-2 text-xs cursor-pointer">
                  <input
                    type="checkbox"
                    checked={keepCustomNginx && Boolean(vhostPlan.merged?.ok)}
                    disabled={!vhostPlan.merged?.ok}
                    onChange={(e) => {
                      setKeepCustomTouched(true);
                      setKeepCustomNginx(e.target.checked);
                    }}
                    className="rounded border-slate-400"
                  />
                  <span className={isDark ? 'text-slate-200' : 'text-slate-800'}>{tr.keepCustomNginx}</span>
                </label>
                {vhostPlan.merged && !vhostPlan.merged.ok && (
                  <p className={'text-[11px] ' + (isDark ? 'text-slate-400' : 'text-slate-500')}>
                    {tr.nginxUnavailable} {vhostPlan.merged.reason}
                  </p>
                )}
                {vhostPlan.merged?.ok && !vhostPlan.merged.custom_detected && (
                  <p className={'text-[11px] ' + (isDark ? 'text-slate-400' : 'text-slate-500')}>{tr.nginxNoCustom}</p>
                )}
                {vhostPlan.merged?.ok && (
                  <div className="grid gap-2 md:grid-cols-3 text-[11px]">
                    {([
                      [tr.nginxKept, vhostPlan.merged.kept, 'text-emerald-500'],
                      [tr.nginxDropped, vhostPlan.merged.dropped, 'text-amber-500'],
                      [tr.nginxChanged, vhostPlan.merged.changed, 'text-blue-500'],
                    ] as Array<[string, string[], string]>).map(([title, items, color]) => (
                      <div key={title}>
                        <div className={'font-semibold ' + color}>{title} ({(items || []).length})</div>
                        <ul className={'mt-1 space-y-0.5 font-mono break-all ' + (isDark ? 'text-slate-300' : 'text-slate-700')}>
                          {(items || []).map((it, i) => (
                            <li key={i}>{it}</li>
                          ))}
                        </ul>
                      </div>
                    ))}
                  </div>
                )}
                {(vhostPlan.merged?.notes || []).map((n: string, i: number) => (
                  <p key={i} className="text-[11px] text-amber-500">{n}</p>
                ))}
                <div className={'text-[11px] font-semibold ' + (isDark ? 'text-slate-300' : 'text-slate-700')}>{tr.nginxPreview}</div>
                <pre className={'max-h-64 overflow-auto rounded-lg p-2 text-[11px] font-mono ' + (isDark ? 'bg-slate-950 text-slate-200' : 'bg-slate-100 text-slate-800')}>
                  {keepCustomNginx && vhostPlan.merged?.ok ? vhostPlan.merged.vhost : vhostPlan.template}
                </pre>
                {keepCustomNginx && vhostPlan.merged?.ok && (
                  <p className={'text-[11px] ' + (isDark ? 'text-slate-400' : 'text-slate-500')}>{tr.nginxFallbackNote}</p>
                )}
              </div>
            )}

            <div className={'rounded-xl border p-4 space-y-2 ' + cardBg}>
              <div className={'text-xs font-semibold ' + (isDark ? 'text-slate-200' : 'text-slate-800')}>
                {tr.vhostNotes}
              </div>
              <p className={'text-[11px] ' + (isDark ? 'text-slate-400' : 'text-slate-500')}>{tr.vhostRegenNote}</p>
              {(preview.vhost_hints?.custom_locations?.length || 0) > 0 && (
                <div className="text-[11px]">
                  <span className={isDark ? 'text-slate-300' : 'text-slate-700'}>{tr.customLocations}</span>
                  <div className="mt-1 flex flex-wrap gap-1.5">
                    {(preview.vhost_hints?.custom_locations || []).map((loc) => (
                      <code
                        key={loc}
                        className={
                          'px-1.5 py-0.5 rounded font-mono ' +
                          (isDark ? 'bg-slate-800 text-slate-300' : 'bg-slate-200 text-slate-700')
                        }
                      >
                        {loc}
                      </code>
                    ))}
                  </div>
                </div>
              )}
            </div>

            {preview.warnings.length > 0 && (
              <div
                className={
                  'rounded-xl border p-3.5 space-y-1.5 text-xs ' +
                  (isDark
                    ? 'bg-amber-950/20 border-amber-700/40 text-amber-200'
                    : 'bg-amber-50 border-amber-200 text-amber-800')
                }
              >
                <div className="font-semibold flex items-center gap-1.5">
                  <Icons.Info className="w-4 h-4 shrink-0" />
                  {tr.warningsTitle}
                </div>
                <ul className="list-disc pl-5 space-y-1 text-[11px]">
                  {preview.warnings.map((w, i) => (
                    <li key={i}>{w}</li>
                  ))}
                </ul>
              </div>
            )}
          </div>
        )}

        {step === 'progress' && (
          <div className="space-y-4">
            <div className={'rounded-xl border p-4 space-y-3 ' + cardBg}>
              <div className="flex items-center justify-between gap-3">
                <div className="flex items-center gap-2.5">
                  {job?.status === 'success' ? (
                    <Icons.CheckCircle2 className="w-5 h-5 text-emerald-500 shrink-0" />
                  ) : job?.status === 'failed' || job?.status === 'cancelled' ? (
                    <Icons.XCircle className="w-5 h-5 text-red-500 shrink-0" />
                  ) : (
                    <Icons.Loader2 className="w-5 h-5 animate-spin text-blue-500 shrink-0" />
                  )}
                  <span className={'text-sm font-semibold ' + (isDark ? 'text-slate-100' : 'text-slate-900')}>
                    {job?.status === 'success'
                      ? tr.restoreSuccess
                      : job?.status === 'failed' || job?.status === 'cancelled'
                        ? tr.restoreFailed
                        : job?.message || tr.restoring}
                  </span>
                </div>
                <span className="text-xs font-mono text-blue-500">{job?.progress ?? 0}%</span>
              </div>

              <div className={'h-2 rounded-full overflow-hidden ' + (isDark ? 'bg-slate-800' : 'bg-slate-200')}>
                <div
                  className={
                    'h-full transition-all duration-300 ' +
                    (job?.status === 'success'
                      ? 'bg-emerald-500'
                      : job?.status === 'failed'
                        ? 'bg-red-500'
                        : 'bg-blue-500')
                  }
                  style={{ width: (job?.progress ?? 5) + '%' }}
                />
              </div>

              {job?.status === 'failed' && (
                <div className="space-y-1 text-xs text-red-500">
                  <p className="font-medium">{job.error || job.message}</p>
                  <p className={isDark ? 'text-slate-400' : 'text-slate-600'}>{tr.rollbackNote}</p>
                </div>
              )}

              {Array.isArray(job?.log) && job.log.length > 0 && (
                <pre
                  className={
                    'max-h-36 overflow-y-auto rounded-lg p-2.5 text-[11px] font-mono whitespace-pre-wrap ' +
                    (isDark ? 'bg-slate-950 text-slate-300' : 'bg-slate-900 text-slate-200')
                  }
                >
                  {job.log.join('\n')}
                </pre>
              )}
            </div>

            {jobSucceeded && job?.result?.database && (
              <div
                className={
                  'rounded-xl border p-4 space-y-3 ' +
                  (isDark
                    ? 'bg-emerald-950/20 border-emerald-700/40'
                    : 'bg-emerald-50/70 border-emerald-200')
                }
              >
                <div className="flex items-center gap-2 text-xs font-semibold text-emerald-600 dark:text-emerald-400">
                  <Icons.KeyRound className="w-4 h-4" />
                  {tr.credsTitle}
                </div>
                <p className={'text-[11px] ' + (isDark ? 'text-slate-300' : 'text-slate-600')}>{tr.credsOnce}</p>

                {creds.loading ? (
                  <div className="flex items-center gap-2 text-xs text-slate-400">
                    <Icons.Loader2 className="w-3.5 h-3.5 animate-spin" /> ...
                  </div>
                ) : (
                  <div className="grid grid-cols-1 sm:grid-cols-2 gap-2 text-xs">
                    {[
                      { id: 'db', label: tr.dbName, val: job.result.database.name, missing: false },
                      { id: 'engine', label: tr.dbEngine, val: job.result.database.engine, missing: false },
                      { id: 'user', label: tr.dbUser, val: job.result.database.user, missing: false },
                      {
                        id: 'pass',
                        label: tr.dbPassword,
                        val: creds.values.database_password || '',
                        missing: !creds.values.database_password,
                      },
                    ].map((row) => (
                      <div
                        key={row.id}
                        className={
                          'flex items-center justify-between gap-2 rounded-lg border px-3 py-2 ' +
                          (isDark ? 'bg-slate-900 border-slate-800' : 'bg-white border-slate-200')
                        }
                      >
                        <div className="min-w-0">
                          <div className={'text-[10px] ' + (isDark ? 'text-slate-400' : 'text-slate-500')}>
                            {row.label}
                          </div>
                          <div className="font-mono text-xs truncate">
                            {row.missing ? tr.credsHidden : String(row.val || '-')}
                          </div>
                        </div>
                        {!row.missing && row.val && (
                          <button
                            type="button"
                            onClick={() => void handleCopy(row.id, String(row.val))}
                            className={
                              'shrink-0 px-2 py-1 rounded text-[11px] font-medium ' +
                              (isDark ? 'bg-slate-800 hover:bg-slate-700 text-slate-200' : 'bg-slate-100 hover:bg-slate-200 text-slate-700')
                            }
                          >
                            {copied === row.id ? tr.copied : tr.copy}
                          </button>
                        )}
                      </div>
                    ))}
                  </div>
                )}
                {copyFailed && <p className="text-[11px] text-amber-500">{tr.copyFailed}</p>}
              </div>
            )}

            {jobSucceeded && (
              <div className={'rounded-xl border p-4 space-y-2 text-xs ' + cardBg}>
                <div className={'font-semibold ' + (isDark ? 'text-slate-100' : 'text-slate-900')}>
                  {tr.nextStepsTitle}
                </div>
                {job?.result?.config_rewritten && (
                  <p className="text-[11px] text-emerald-500">
                    {tr.configRewritten} <code>{job.result.config_rewritten}</code>
                  </p>
                )}
                <ul className={'list-disc pl-5 space-y-1 text-[11px] ' + (isDark ? 'text-slate-300' : 'text-slate-600')}>
                  <li>{tr.nextStepDns}</li>
                  <li>{tr.nextStepSsl}</li>
                  <li>{tr.nextStepVerify}</li>
                </ul>
              </div>
            )}
          </div>
        )}
      </div>

      <div
        className={
          'flex items-center justify-between gap-3 px-5 py-3.5 border-t ' +
          (isDark ? 'border-slate-800 bg-slate-900/50' : 'border-slate-200 bg-slate-50')
        }
      >
        <div>
          {step === 'configure' && (
            <button
              type="button"
              onClick={() => {
                void cleanupServerUpload(uploadId);
                setUploadId(null);
                setPreview(null);
                setStep('upload');
              }}
              className={
                'px-3 py-2 rounded-xl text-xs font-medium ' +
                (isDark ? 'text-slate-300 hover:bg-slate-800' : 'text-slate-600 hover:bg-slate-200')
              }
            >
              {tr.uploadAnother}
            </button>
          )}
        </div>
        <div className="flex items-center gap-2">
          <button
            type="button"
            onClick={handleClose}
            className={
              'px-4 py-2 rounded-xl text-xs font-semibold ' +
              (isDark
                ? 'bg-slate-800 text-slate-200 hover:bg-slate-700'
                : 'bg-slate-200 text-slate-700 hover:bg-slate-300')
            }
          >
            {step === 'progress' && job?.status === 'success' ? tr.done : tr.cancel}
          </button>
          {step === 'configure' && (
            <button
              type="button"
              disabled={!canSubmit}
              onClick={() => void handleExecuteRestore()}
              className="inline-flex items-center gap-1.5 px-4 py-2 rounded-xl text-xs font-semibold text-white bg-blue-600 hover:bg-blue-500 disabled:opacity-50 disabled:cursor-not-allowed transition-colors"
            >
              {submitting ? <Icons.Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Icons.RotateCcw className="w-3.5 h-3.5" />}
              {submitting ? tr.starting : tr.startRestore}
            </button>
          )}
        </div>
      </div>
    </WindowModal>
  );
}
