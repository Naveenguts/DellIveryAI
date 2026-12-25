export const API_BASE_URL = (
  import.meta.env.VITE_API_BASE_URL || 'http://127.0.0.1:8000'
).replace(/\/+$/, '');

export class ApiError extends Error {
  constructor(message, status, code = 'API_ERROR', requestId = null) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.code = code;
    this.requestId = requestId;
  }
}

const DEFAULT_TIMEOUT_MS = 15000;

async function requestJson(path, init) {
  const hasBody = init?.body !== undefined && init?.body !== null;
  const controller = new AbortController();
  const timeoutId = window.setTimeout(() => controller.abort(), DEFAULT_TIMEOUT_MS);
  let response;
  try {
    response = await fetch(`${API_BASE_URL}${path}`, {
      ...init,
      signal: init?.signal || controller.signal,
      headers: {
        ...(hasBody ? { 'Content-Type': 'application/json' } : {}),
        ...(init?.headers || {}),
      },
    });
  } catch (err) {
    if (err && err.name === 'AbortError') {
      throw new ApiError(
        'Request timed out while waiting for the backend server. Please retry.',
        408,
        'REQUEST_TIMEOUT',
      );
    }
    throw new ApiError(
      'Unable to reach the backend server. Confirm FastAPI is running and CORS allows this origin.',
      0,
      'NETWORK_ERROR',
    );
  } finally {
    window.clearTimeout(timeoutId);
  }

  if (!response.ok) {
    let payload = null;
    try {
      payload = await response.json();
    } catch {
      payload = null;
    }
    const err = payload?.error;
    throw new ApiError(
      err?.message || `Request failed with HTTP ${response.status}.`,
      response.status,
      err?.code || `HTTP_${response.status}`,
      err?.request_id ?? response.headers.get('X-Request-ID'),
    );
  }

  return await response.json();
}

function buildQuery(params) {
  const sp = new URLSearchParams();
  Object.entries(params).forEach(([key, value]) => {
    if (value !== undefined && value !== null && value !== '') {
      sp.set(key, String(value));
    }
  });
  const qs = sp.toString();
  return qs ? `?${qs}` : '';
}

export const opsApi = {
  getHealth: () => requestJson('/health'),

  getMe: () => requestJson('/api/v1/ops/me'),

  getDemoStatus: () => requestJson('/api/v1/ops/demo-status'),

  getMetrics: (forceRefresh = false) =>
    requestJson(`/api/v1/ops/metrics${forceRefresh ? '?refresh=true' : ''}`),

  listNdrs: (params = {}, forceRefresh = false) =>
    requestJson(
      `/api/v1/ops/ndrs${buildQuery(forceRefresh ? { ...params, refresh: 'true' } : params)}`,
    ),

  getShipmentDetail: (awb) =>
    requestJson(`/api/v1/ops/shipments/${encodeURIComponent(awb)}`),

  listConversations: (params = {}) =>
    requestJson(`/api/v1/ops/conversations${buildQuery(params)}`),

  getConversationTimeline: (conversationId) =>
    requestJson(`/api/v1/ops/conversations/${encodeURIComponent(conversationId)}/timeline`),

  escalateConversation: (conversationId, body) =>
    requestJson(`/api/v1/ops/conversations/${encodeURIComponent(conversationId)}/escalate`, {
      method: 'POST',
      body: JSON.stringify(body),
    }),

  takeoverConversation: (conversationId, body) =>
    requestJson(`/api/v1/ops/conversations/${encodeURIComponent(conversationId)}/takeover`, {
      method: 'POST',
      body: JSON.stringify(body),
    }),

  releaseConversation: (conversationId, body) =>
    requestJson(`/api/v1/ops/conversations/${encodeURIComponent(conversationId)}/release`, {
      method: 'POST',
      body: JSON.stringify(body),
    }),

  replyConversation: (conversationId, body) =>
    requestJson(`/api/v1/ops/conversations/${encodeURIComponent(conversationId)}/reply`, {
      method: 'POST',
      body: JSON.stringify(body),
    }),

  createConversation: (body) =>
    requestJson('/api/v1/conversations', {
      method: 'POST',
      body: JSON.stringify(body),
    }),

  bootstrapCustomerSession: async (body) => {
    const controller = new AbortController();
    const timeoutId = window.setTimeout(() => controller.abort(), DEFAULT_TIMEOUT_MS);
    let response;
    try {
      response = await fetch(`${API_BASE_URL}/api/v1/conversations/customer-sessions`, {
        method: 'POST',
        signal: controller.signal,
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
    } catch (err) {
      if (err && err.name === 'AbortError') {
        throw new ApiError(
          'Request timed out while waiting for the backend server. Please retry.',
          408,
          'REQUEST_TIMEOUT',
        );
      }
      throw new ApiError(
        'Unable to reach the backend server. Confirm FastAPI is running and CORS allows this origin.',
        0,
        'NETWORK_ERROR',
      );
    } finally {
      window.clearTimeout(timeoutId);
    }

    if (!response.ok) {
      let payload = null;
      try {
        payload = await response.json();
      } catch {
        payload = null;
      }
      const err = payload?.error;
      throw new ApiError(
        err?.message || `Request failed with HTTP ${response.status}.`,
        response.status,
        err?.code || `HTTP_${response.status}`,
        err?.request_id ?? response.headers.get('X-Request-ID'),
      );
    }

    const conversation = await response.json();
    const customerToken = response.headers.get('X-Customer-Session-Token') || '';
    return { conversation, customerToken };
  },

  sendCustomerMessage: (conversationId, body, customerToken = '') =>
    requestJson(`/api/v1/conversations/${encodeURIComponent(conversationId)}/messages`, {
      method: 'POST',
      headers: customerToken ? { 'X-Customer-Session-Token': customerToken } : {},
      body: JSON.stringify(body),
    }),
};
