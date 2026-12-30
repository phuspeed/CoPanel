import { apiErrorMessage, getAuthHeader } from './utils';

export class UnexpectedResponseError extends Error {}

export function unexpectedResponse(status: number): UnexpectedResponseError {
  const vi = typeof localStorage !== 'undefined' && localStorage.getItem('copanel_lang') === 'vi';
  const message = vi
    ? `Máy chủ hoặc proxy trả về phản hồi không hợp lệ (HTTP ${status}). Yêu cầu có thể đã bị tường lửa chặn. Hãy thử tải lại trang.`
    : `The server or a proxy returned an unexpected response (HTTP ${status}). A firewall may have blocked the request. Try reloading the page.`;
  return new UnexpectedResponseError(message);
}

export function parseFileText(text: string, status: number): any {
  try {
    const data = JSON.parse(text);
    if (data !== null && typeof data === 'object' && !Array.isArray(data)) return data;
  } catch {
    /* handled below */
  }
  throw unexpectedResponse(status);
}

export async function readFileJson(res: Response): Promise<any> {
  return parseFileText(await res.text(), res.status);
}

/** Send file paths in the request body so proxy/WAF URL rules do not block them. */
export function fileRequest(
  action: 'list' | 'read' | 'download' | 'search',
  body: Record<string, unknown>,
  signal?: AbortSignal,
): Promise<Response> {
  return fetch('/api/file_manager/' + action, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...getAuthHeader() },
    body: JSON.stringify(body),
    signal,
  });
}

export async function checkDownload(res: Response, fallback?: string): Promise<void> {
  if (!res.ok) {
    const data = await readFileJson(res);
    throw new Error(apiErrorMessage(data, fallback || ('HTTP ' + res.status)));
  }
  const type = (res.headers.get('content-type') || '').toLowerCase();
  if (type.includes('text/html') && !res.headers.get('content-disposition')) {
    throw unexpectedResponse(res.status);
  }
}

export function encodeFileContent(content: string): string {
  const bytes = new TextEncoder().encode(content);
  let binary = '';
  for (let i = 0; i < bytes.length; i += 8192) {
    binary += String.fromCharCode(...Array.from(bytes.subarray(i, i + 8192)));
  }
  return btoa(binary);
}
