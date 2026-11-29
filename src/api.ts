let authVersion = 0;
let loginContext: string | undefined;
export function setLoginContext(id?: string) { loginContext = id; }
export function invalidateRequests() { ++authVersion; }

export async function request<T>(url: string, body?: unknown, signal?: AbortSignal): Promise<T> {
  const version = authVersion;
  const response = await fetch(url, {
    method: body === undefined ? 'GET' : 'POST',
    headers: { ...(body === undefined ? {} : { 'Content-Type': 'application/json' }), ...(loginContext ? { 'X-Warehouse-Login': loginContext } : {}) },
    body: body === undefined ? undefined : JSON.stringify(body), signal: signal ?? AbortSignal.timeout(15000),
  });
  const data = await response.json().catch(() => ({ error: 'The local server returned an unreadable response.' }));
  if (response.status === 401 && version === authVersion && !url.includes('/auth/')) window.dispatchEvent(new Event('warehouse-auth-lost'));
  if (!response.ok) throw new Error(data.error || 'The request failed. Please try again.');
  return data as T;
}
