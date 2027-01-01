
export interface OrphanCertificate { name: string; expiry: string; is_primary?: boolean }

export type Operation = 'issue' | 'renew' | 'renewAll' | 'delete' | 'custom' | 'auto';
export interface Feedback {
  status: 'running' | 'success' | 'error';
  operation: Operation;
  location: string;
  text: string;
}

export function sanitizeMessage(value: string): string {
  const text = value
    .replace(/-----BEGIN [^-]*PRIVATE KEY-----[\s\S]*?(?:-----END [^-]*PRIVATE KEY-----|$)/g, '[redacted]')
    .replace(/\bBearer\s+[^\s"',;]+/gi, 'Bearer [redacted]')
    .replace(/\b(password|passwd|secret|token|api[_-]?key|authorization)\b(["']?\s*[:=]\s*["']?)[^\s"',;&]+/gi, '$1$2[redacted]')
    .trim();
  if (text.length > 1200) {
    return text.slice(0, 400) + '\n…\n' + text.slice(-780);
  }
  return text;
}

export function responseText(d: any, fallback: string): string {
  const candidates = [
    d?.error && typeof d.error === 'object' ? d.error.message : d?.error,
    d?.detail,
    d?.message,
  ];
  for (const c of candidates) {
    if (typeof c === 'string' && c.trim()) return sanitizeMessage(c);
    if (Array.isArray(c)) {
      const joined = c.map((item) => typeof item === 'string' ? item : item?.msg).filter(Boolean).join('; ');
      if (joined) return sanitizeMessage(joined);
    }
  }
  return fallback;
}
