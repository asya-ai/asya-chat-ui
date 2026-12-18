import { tokenStore } from "@/lib/storage"
import { isEmbedClientSurface } from "@/lib/embed-auth"
import { refreshAccessToken, tokenHasOidcSession } from "@/lib/token-refresh"

import type {
  Chat,
  ChatMessage,
  ChatModel,
  AttachmentLimits,
  ChatGenerationEvent,
  ChatGenerationTask,
  ChatMessageAttachmentInput,
  Invite,
  ModelSuggestionProvider,
  OpenRouterEndpointsResponse,
  Org,
  OrgMember,
  OrgUpdate,
  OrgWebSettings,
  SourceItem,
  ToolEvent,
  CoworkDocument,
  ProviderConfig,
  ProviderConfigUpdate,
  InstanceProvider,
  InstanceProviderCreate,
  InstanceProviderUpdate,
  TtsSettings,
  TtsSettingsUpdate,
  TtsStatus,
  TtsVoice,
  Branding,
  WhitelabelSettings,
  OrgAuthSettings,
  OrgAuthSettingsUpdate,
  UsageSlice,
  UsageDailyPoint,
  UsageUserOption,
  UsageLimits,
  AnalyticsOverview,
  AnalyticsDailyPoint,
  AnalyticsUserRow,
  AnalyticsFeaturesResponse,
  SystemDiagnosis,
  ApiKey,
  UserMemory,
  Agent,
  AgentRole,
  AgentShare,
  AgentShareSuggestion,
  AgentSource,
  MyTeam,
  Prompt,
  PromptSharedUser,
  PromptVisibility,
  McpSettings,
  McpOrgSettings,
  McpServer,
  McpServerWrite,
  McpBinding,
  McpBindingWrite,
  McpConnection,
  McpOverview,
  McpTestResult,
  McpPrompt,
  McpPromptResolveRequest,
  McpPromptResolveResult,
  CatalogIntegrationStatus,
  IntegrationAdminConfig,
  OAuthProviderConfig,
  IntegrationTestResult,
  Team,
  TeamMember,
  TeamModel,
} from "@/lib/types"

const API_BASE = import.meta.env.VITE_API_URL || "/api"

type RequestOptions = RequestInit & { skipAuth?: boolean; _retriedAuth?: boolean }

export class ApiError extends Error {
  status: number
  detail?: unknown

  constructor(message: string, status: number, detail?: unknown) {
    super(message)
    this.name = "ApiError"
    this.status = status
    this.detail = detail
  }
}

/** Never navigate an embed iframe to /login — that path sends X-Frame-Options: DENY. */
const redirectToLogin = () => {
  tokenStore.clear()
  if (isEmbedClientSurface()) return
  window.location.href = "/login"
}

const tryRefreshAfterUnauthorized = async (
  path: string,
  options: RequestOptions
): Promise<boolean> => {
  if (options.skipAuth || options._retriedAuth) return false
  if (path === "/auth/refresh" || path.startsWith("/auth/refresh?")) return false
  const current = tokenStore.get()
  if (!tokenHasOidcSession(current)) return false
  const next = await refreshAccessToken(current)
  return Boolean(next)
}

type StreamEvent =
  | { delta: string }
  | { user_message_id: string; edited_message_id?: string }
  | { task_id: string; assistant_message_id?: string }
  | { activity: { label: string; state: "start" | "end" } }
  | { tool_event: ToolEvent }
  | { chat_title: string; chat_id?: string }
  | { error: string; status?: number }
  | {
      done: true
      message_id?: string
      content?: string
      model_name?: string
      model_id?: string
      attachments?: ChatMessageAttachmentInput[]
      sources?: SourceItem[]
      usage?: ChatMessage["usage"]
    }

const getWsBase = () => {
  if (API_BASE.startsWith("http")) {
    return API_BASE.replace(/^http/, "ws")
  }
  const protocol = window.location.protocol === "https:" ? "wss" : "ws"
  return `${protocol}://${window.location.host}${API_BASE}`
}

const apiWebSocket = (
  path: string,
  payload: Record<string, unknown>,
  onEvent: (event: StreamEvent) => void,
  messageType: "send" | "edit" | "subscribe" = "send"
) => {
  let ws: WebSocket | null = null
  let cancelled = false
  const promise = new Promise<void>((resolve, reject) => {
    const token = tokenStore.get()
    const wsBase = getWsBase()
    const protocols = token ? ["chatui", `token.${token}`] : ["chatui"]
    const socket = new WebSocket(`${wsBase}${path}`, protocols)
    ws = socket
    let settled = false
    socket.onopen = () => {
      socket.send(JSON.stringify({ type: messageType, payload }))
    }
    socket.onmessage = (event) => {
      try {
        const parsed = JSON.parse(event.data) as StreamEvent
        onEvent(parsed)
        if ("error" in parsed) {
          settled = true
          socket.close()
          reject(new Error(parsed.error))
          return
        }
        if ("done" in parsed && parsed.done) {
          settled = true
          socket.close()
          resolve()
        }
      } catch {
        // ignore invalid chunks
      }
    }
    socket.onerror = () => {
      if (settled) return
      settled = true
      if (cancelled) {
        resolve()
      } else {
        reject(new Error("WebSocket error"))
      }
    }
    socket.onclose = (event) => {
      if (event.code === 4401 || event.code === 4403) {
        if (event.code === 4401 && tokenHasOidcSession(tokenStore.get())) {
          void refreshAccessToken().then((next) => {
            if (next) {
              if (!settled) {
                settled = true
                reject(new Error("WebSocket auth expired"))
              }
              return
            }
            redirectToLogin()
          })
          return
        }
        redirectToLogin()
        return
      }
      if (!settled) {
        settled = true
        if (cancelled) {
          resolve()
        } else {
          reject(new Error("WebSocket closed"))
        }
      }
    }
  })
  const cancel = () => {
    cancelled = true
    try {
      ws?.close(1000, "client_stop")
    } catch {
      // ignore close errors
    }
  }
  return { promise, cancel }
}

const apiFetch = async <T>(path: string, options: RequestOptions = {}): Promise<T> => {
  const headers = new Headers(options.headers)
  if (!options.skipAuth) {
    const token = tokenStore.get()
    if (token) {
      headers.set("Authorization", `Bearer ${token}`)
    }
  }
  if (options.body != null && !(options.body instanceof FormData)) {
    headers.set("Content-Type", "application/json")
  }
  const response = await fetch(`${API_BASE}${path}`, {
    ...options,
    headers,
  })
  const refreshedToken = response.headers.get("x-access-token")
  if (refreshedToken) {
    tokenStore.set(refreshedToken)
  }
  if (!response.ok) {
    if (response.status === 401 && !options.skipAuth) {
      if (await tryRefreshAfterUnauthorized(path, options)) {
        return apiFetch<T>(path, { ...options, _retriedAuth: true })
      }
      redirectToLogin()
    }
    const contentType = response.headers.get("content-type") || ""
    let message = "Request failed"
    let detailValue: unknown = undefined
    if (contentType.includes("application/json")) {
      try {
        const data = (await response.json()) as
          | { detail?: unknown; message?: unknown; error?: unknown }
          | unknown
        if (typeof data === "string") {
          message = data
        } else if (data && typeof data === "object") {
          const detail = (data as { detail?: unknown }).detail
          detailValue = detail
          if (typeof detail === "string") {
            message = detail
          } else if (Array.isArray(detail)) {
            message = detail
              .map((item) =>
                typeof item === "string"
                  ? item
                  : typeof item?.msg === "string"
                    ? item.msg
                    : null
              )
              .filter(Boolean)
              .join("\n")
          } else if (typeof (data as { message?: unknown }).message === "string") {
            message = (data as { message?: string }).message as string
          } else if (typeof (data as { error?: unknown }).error === "string") {
            message = (data as { error?: string }).error as string
          }
        }
      } catch {
        // fall back to text
      }
    }
    if (message === "Request failed") {
      try {
        const text = await response.text()
        if (text) {
          try {
            const parsed = JSON.parse(text) as { detail?: unknown; message?: unknown }
            if (typeof parsed?.detail === "string") {
              message = parsed.detail
              detailValue = parsed.detail
            } else if (typeof parsed?.message === "string") {
              message = parsed.message
            } else {
              message = text
            }
          } catch {
            message = text
          }
        }
      } catch {
        // ignore
      }
    }
    throw new ApiError(message, response.status, detailValue)
  }
  if (response.status === 204) {
    return {} as T
  }
  const text = await response.text()
  if (!text) {
    return {} as T
  }
  return JSON.parse(text) as T
}

export const configApi = {
  attachmentLimits: () => apiFetch<AttachmentLimits>("/config/attachment-limits"),
  branding: () =>
    apiFetch<Branding>("/config/branding", { skipAuth: true }),
}

export const brandingLogoUrl = (logoUpdatedAt?: string | null) => {
  const base = `${API_BASE}/config/branding/logo`
  if (!logoUpdatedAt) return base
  return `${base}?v=${encodeURIComponent(logoUpdatedAt)}`
}

export const whitelabelApi = {
  get: () => apiFetch<WhitelabelSettings>("/admin/whitelabel"),
  update: (payload: { app_title?: string | null }) =>
    apiFetch<WhitelabelSettings>("/admin/whitelabel", {
      method: "PUT",
      body: JSON.stringify(payload),
    }),
  uploadLogo: (file: File) => {
    const form = new FormData()
    form.append("file", file, file.name || "logo")
    return apiFetch<WhitelabelSettings>("/admin/whitelabel/logo", {
      method: "POST",
      body: form,
    })
  },
  clearLogo: () =>
    apiFetch<WhitelabelSettings>("/admin/whitelabel/logo", { method: "DELETE" }),
}

export const authApi = {
  register: (email: string, password: string) =>
    apiFetch<{ access_token: string }>("/auth/register", {
      method: "POST",
      skipAuth: true,
      body: JSON.stringify({ email, password }),
    }),
  login: (identifier: string, password: string, org?: string | null, host?: string | null) =>
    apiFetch<{ access_token: string }>("/auth/login", {
      method: "POST",
      skipAuth: true,
      body: JSON.stringify({ identifier, password, org, host }),
    }),
  refresh: () =>
    apiFetch<{ access_token: string }>("/auth/refresh", {
      method: "POST",
    }),
  loginResolve: (identifier: string, org?: string | null, host?: string | null) =>
    apiFetch<{
      action: string
      redirect_url?: string | null
      org?: string | null
      org_selection_required?: boolean
    }>("/auth/login-resolve", {
      method: "POST",
      skipAuth: true,
      body: JSON.stringify({ identifier, org, host }),
    }),
  acceptInvite: (token: string, password?: string) =>
    apiFetch<{ access_token: string }>("/auth/invites/accept", {
      method: "POST",
      skipAuth: true,
      body: JSON.stringify({ token, password }),
    }),
  invitePreview: (token: string) =>
    apiFetch<{ email: string; org_name?: string | null; expires_at: string }>(
      `/auth/invites/preview?token=${encodeURIComponent(token)}`,
      { skipAuth: true }
    ),
  requestPasswordReset: (email: string) =>
    apiFetch("/auth/password-reset", {
      method: "POST",
      skipAuth: true,
      body: JSON.stringify({ email }),
    }),
  confirmPasswordReset: (token: string, newPassword: string) =>
    apiFetch("/auth/password-reset/confirm", {
      method: "POST",
      skipAuth: true,
      body: JSON.stringify({ token, new_password: newPassword }),
    }),
  createInvite: (orgId: string, email: string, role: string = "member") =>
    apiFetch<Invite>("/auth/invites", {
      method: "POST",
      body: JSON.stringify({ org_id: orgId, email, role }),
    }),
  me: () =>
    apiFetch<{
      id: string
      email: string
      username: string | null
      display_name: string | null
      avatar_url: string | null
      is_super_admin: boolean
      is_admin: boolean
      memory_enabled: boolean
      locale: string | null
    }>("/auth/me"),
  toggleMemory: (memoryEnabled: boolean) =>
    apiFetch<{
      id: string
      email: string
      username: string | null
      display_name: string | null
      avatar_url: string | null
      is_super_admin: boolean
      is_admin: boolean
      memory_enabled: boolean
      locale: string | null
    }>("/auth/me/memory", {
      method: "PATCH",
      body: JSON.stringify({ memory_enabled: memoryEnabled }),
    }),
  updateLocale: (locale: string) =>
    apiFetch<{
      id: string
      email: string
      username: string | null
      display_name: string | null
      avatar_url: string | null
      is_super_admin: boolean
      is_admin: boolean
      memory_enabled: boolean
      locale: string | null
    }>("/auth/me/locale", {
      method: "PATCH",
      body: JSON.stringify({ locale }),
    }),
  changePassword: (currentPassword: string, newPassword: string) =>
    apiFetch("/auth/me/password", {
      method: "PATCH",
      body: JSON.stringify({
        current_password: currentPassword,
        new_password: newPassword,
      }),
    }),
  logout: () =>
    apiFetch("/auth/logout", {
      method: "POST",
    }),
  updateSuperAdmin: (userId: string, isSuperAdmin: boolean) =>
    apiFetch<{ id: string; email: string; is_super_admin: boolean; is_admin: boolean }>(
      `/auth/users/${userId}/super-admin`,
      { method: "PATCH", body: JSON.stringify({ is_super_admin: isSuperAdmin }) }
    ),
  registrationEnabled: () => apiFetch<{ enabled: boolean }>("/auth/registration-enabled", { skipAuth: true }),
  invites: (orgId: string) => apiFetch<Invite[]>(`/auth/invites?org_id=${orgId}`),
  resendInvite: (inviteId: string) => apiFetch<Invite>(`/auth/invites/${inviteId}/resend`, { method: "POST" }),
  updateInviteRole: (inviteId: string, role: string) =>
    apiFetch<Invite>(`/auth/invites/${inviteId}`, {
      method: "PATCH",
      body: JSON.stringify({ role }),
    }),
  cancelInvite: (inviteId: string) => apiFetch(`/auth/invites/${inviteId}`, { method: "DELETE" }),
}

export const memoryApi = {
  list: () => apiFetch<UserMemory[]>("/auth/me/memories"),
  update: (memoryId: string, content: string) =>
    apiFetch<UserMemory>(`/auth/me/memories/${memoryId}`, {
      method: "PATCH",
      body: JSON.stringify({ content }),
    }),
  remove: (memoryId: string) =>
    apiFetch(`/auth/me/memories/${memoryId}`, { method: "DELETE" }),
}

export const apiKeyApi = {
  list: () => apiFetch<ApiKey[]>("/api-keys"),
  create: (name: string, orgId?: string) =>
    apiFetch<ApiKey & { api_key: string }>("/api-keys", {
      method: "POST",
      headers: orgId ? { "X-Org-Id": orgId } : undefined,
      body: JSON.stringify({ name }),
    }),
  revoke: (keyId: string) =>
    apiFetch(`/api-keys/${keyId}`, { method: "DELETE" }),
}

export const orgApi = {
  list: () => apiFetch<Org[]>("/orgs"),
  mine: () => apiFetch<Org[]>("/orgs/mine"),
  create: (name: string) =>
    apiFetch<Org>("/orgs", { method: "POST", body: JSON.stringify({ name }) }),
  members: (orgId: string) => apiFetch<OrgMember[]>(`/orgs/${orgId}/members`),
  updateMemberRole: (orgId: string, userId: string, role: string) =>
    apiFetch<OrgMember>(`/orgs/${orgId}/members/${userId}`, {
      method: "PATCH",
      body: JSON.stringify({ role }),
    }),
  updateMember: (
    orgId: string,
    userId: string,
    payload: { role?: string; cost_ceiling_usd?: number | null }
  ) =>
    apiFetch<OrgMember>(`/orgs/${orgId}/members/${userId}`, {
      method: "PATCH",
      body: JSON.stringify(payload),
    }),
  removeMember: (orgId: string, userId: string) =>
    apiFetch(`/orgs/${orgId}/members/${userId}`, {
      method: "DELETE",
    }),
  providers: (orgId: string) => apiFetch<ProviderConfig[]>(`/orgs/${orgId}/providers`),
  updateProviders: (orgId: string, payload: ProviderConfigUpdate[]) =>
    apiFetch<ProviderConfig[]>(`/orgs/${orgId}/providers`, {
      method: "PUT",
      body: JSON.stringify(payload),
    }),
  update: (orgId: string, payload: OrgUpdate) =>
    apiFetch<Org>(`/orgs/${orgId}`, { method: "PATCH", body: JSON.stringify(payload) }),
  remove: (orgId: string) => apiFetch(`/orgs/${orgId}`, { method: "DELETE" }),
  webSettings: (orgId: string) => apiFetch<OrgWebSettings>(`/orgs/${orgId}/web-settings`),
  updateWebSettings: (orgId: string, payload: Partial<OrgWebSettings>) =>
    apiFetch<OrgWebSettings>(`/orgs/${orgId}/web-settings`, {
      method: "PUT",
      body: JSON.stringify(payload),
    }),
  authSettings: (orgId: string) =>
    apiFetch<OrgAuthSettings>(`/orgs/${orgId}/auth-settings`),
  updateAuthSettings: (orgId: string, payload: OrgAuthSettingsUpdate) =>
    apiFetch<OrgAuthSettings>(`/orgs/${orgId}/auth-settings`, {
      method: "PUT",
      body: JSON.stringify(payload),
    }),
  oidcGroups: (orgId: string) => apiFetch<string[]>(`/orgs/${orgId}/oidc-groups`),
  teams: (orgId: string) => apiFetch<Team[]>(`/orgs/${orgId}/teams`),
  myTeams: (orgId: string) => apiFetch<MyTeam[]>(`/orgs/${orgId}/teams/mine`),
  createTeam: (orgId: string, payload: { name: string; oidc_group?: string | null }) =>
    apiFetch<Team>(`/orgs/${orgId}/teams`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  updateTeam: (
    orgId: string,
    teamId: string,
    payload: { name?: string; oidc_group?: string | null }
  ) =>
    apiFetch<Team>(`/orgs/${orgId}/teams/${teamId}`, {
      method: "PATCH",
      body: JSON.stringify(payload),
    }),
  deleteTeam: (orgId: string, teamId: string) =>
    apiFetch(`/orgs/${orgId}/teams/${teamId}`, { method: "DELETE" }),
  teamModels: (orgId: string, teamId: string) =>
    apiFetch<TeamModel[]>(`/orgs/${orgId}/teams/${teamId}/models`),
  setTeamModels: (
    orgId: string,
    teamId: string,
    payload: { model_id: string; is_enabled: boolean }[]
  ) =>
    apiFetch<TeamModel[]>(`/orgs/${orgId}/teams/${teamId}/models`, {
      method: "PUT",
      body: JSON.stringify(payload),
    }),
  teamMembers: (orgId: string, teamId: string) =>
    apiFetch<TeamMember[]>(`/orgs/${orgId}/teams/${teamId}/members`),
  setTeamMembers: (orgId: string, teamId: string, userIds: string[]) =>
    apiFetch<TeamMember[]>(`/orgs/${orgId}/teams/${teamId}/members`, {
      method: "PUT",
      body: JSON.stringify({ user_ids: userIds }),
    }),
}

export const usageApi = {
  summary: (orgId: string | null, groupBy: string, month?: string, userId?: string) => {
    const params = new URLSearchParams()
    if (orgId) params.set("org_id", orgId)
    if (groupBy) params.set("group_by", groupBy)
    if (month) params.set("month", month)
    if (userId) params.set("user_id", userId)
    const query = params.toString()
    return apiFetch<UsageSlice[]>(`/usage${query ? `?${query}` : ""}`)
  },
  months: (orgId: string | null) => {
    const params = new URLSearchParams()
    if (orgId) params.set("org_id", orgId)
    const query = params.toString()
    return apiFetch<string[]>(`/usage/months${query ? `?${query}` : ""}`)
  },
  users: (orgId: string | null) => {
    const params = new URLSearchParams()
    if (orgId) params.set("org_id", orgId)
    const query = params.toString()
    return apiFetch<UsageUserOption[]>(`/usage/users${query ? `?${query}` : ""}`)
  },
  daily: (
    orgId: string | null,
    month?: string,
    filters?: { userId?: string; modelId?: string }
  ) => {
    const params = new URLSearchParams()
    if (orgId) params.set("org_id", orgId)
    if (month) params.set("month", month)
    if (filters?.userId) params.set("user_id", filters.userId)
    if (filters?.modelId) params.set("model_id", filters.modelId)
    const query = params.toString()
    return apiFetch<UsageDailyPoint[]>(`/usage/daily${query ? `?${query}` : ""}`)
  },
  limits: (orgId: string) => {
    const params = new URLSearchParams({ org_id: orgId })
    return apiFetch<UsageLimits>(`/usage/limits?${params.toString()}`)
  },
}

const analyticsParams = (orgId: string | null, month?: string) => {
  const params = new URLSearchParams()
  if (orgId) params.set("org_id", orgId)
  if (month) params.set("month", month)
  return params.toString()
}

export const analyticsApi = {
  overview: (orgId: string | null, month?: string) => {
    const query = analyticsParams(orgId, month)
    return apiFetch<AnalyticsOverview>(`/analytics/overview${query ? `?${query}` : ""}`)
  },
  daily: (orgId: string | null, month?: string) => {
    const query = analyticsParams(orgId, month)
    return apiFetch<AnalyticsDailyPoint[]>(
      `/analytics/engagement/daily${query ? `?${query}` : ""}`
    )
  },
  users: (orgId: string | null, month?: string) => {
    const query = analyticsParams(orgId, month)
    return apiFetch<AnalyticsUserRow[]>(`/analytics/users${query ? `?${query}` : ""}`)
  },
  features: (orgId: string | null, month?: string) => {
    const query = analyticsParams(orgId, month)
    return apiFetch<AnalyticsFeaturesResponse>(
      `/analytics/features${query ? `?${query}` : ""}`
    )
  },
}

export const systemDiagnosisApi = {
  get: () => apiFetch<SystemDiagnosis>("/admin/system-diagnosis"),
}

export const instanceProviderApi = {
  list: () => apiFetch<InstanceProvider[]>("/admin/instance-providers"),
  create: (payload: InstanceProviderCreate) =>
    apiFetch<InstanceProvider>("/admin/instance-providers", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  update: (provider: string, payload: InstanceProviderUpdate) =>
    apiFetch<InstanceProvider>(`/admin/instance-providers/${encodeURIComponent(provider)}`, {
      method: "PUT",
      body: JSON.stringify(payload),
    }),
  remove: (provider: string) =>
    apiFetch<void>(`/admin/instance-providers/${encodeURIComponent(provider)}`, {
      method: "DELETE",
    }),
}

export const ttsApi = {
  status: () => apiFetch<TtsStatus>("/tts/status"),
  getSettings: () => apiFetch<TtsSettings>("/tts/settings"),
  updateSettings: (payload: TtsSettingsUpdate) =>
    apiFetch<TtsSettings>("/tts/settings", {
      method: "PUT",
      body: JSON.stringify(payload),
    }),
  listVoices: (preview?: {
    provider?: string
    api_key?: string
    base_url?: string | null
    region?: string | null
    model?: string | null
    language?: string | null
    model_id?: string | null
  }) =>
    preview
      ? apiFetch<TtsVoice[]>("/tts/voices", {
          method: "POST",
          body: JSON.stringify(preview),
        })
      : apiFetch<TtsVoice[]>("/tts/voices"),
  synthesize: async (text: string) => {
    const headers = new Headers({ "Content-Type": "application/json" })
    const token = tokenStore.get()
    if (token) headers.set("Authorization", `Bearer ${token}`)
    const response = await fetch(`${API_BASE}/tts/synthesize`, {
      method: "POST",
      headers,
      body: JSON.stringify({ text }),
    })
    if (!response.ok) {
      let detail = "TTS failed"
      try {
        const data = (await response.json()) as { detail?: string }
        if (data.detail) detail = String(data.detail)
      } catch {
        // keep default
      }
      throw new ApiError(detail, response.status)
    }
    const buffer = await response.arrayBuffer()
    if (!buffer.byteLength) {
      throw new ApiError("TTS returned empty audio", response.status)
    }
    const mediaType = (response.headers.get("Content-Type") ?? "audio/mpeg").split(";")[0]
    return new Blob([buffer], { type: mediaType.trim() || "audio/mpeg" })
  },
}

export type WritePreferencesStatus = {
  always_allow: { provider_id: string; always_allow: boolean }[]
  session_chat_ids: string[]
}

export const integrationsApi = {
  getWritePreferences: (orgId: string) =>
    apiFetch<WritePreferencesStatus>(
      `/integrations/orgs/${orgId}/write-preferences`
    ),
  revokeWritePreference: (orgId: string, providerId: string) =>
    apiFetch(`/integrations/orgs/${orgId}/write-preferences/${providerId}`, {
      method: "DELETE",
    }),
  clearWriteSession: (orgId: string, chatId: string) =>
    apiFetch(`/integrations/orgs/${orgId}/write-session/${chatId}`, {
      method: "DELETE",
    }),

  listCatalog: (orgId?: string) => {
    const params = orgId ? `?org_id=${encodeURIComponent(orgId)}` : ""
    return apiFetch<CatalogIntegrationStatus[]>(`/integrations/catalog${params}`)
  },
  getInstanceCatalogConfig: (catalogId: string) =>
    apiFetch<IntegrationAdminConfig>(
      `/admin/integrations/catalog/${encodeURIComponent(catalogId)}/config`
    ),
  upsertInstanceCatalogConfig: (
    catalogId: string,
    payload: { is_enabled?: boolean; values?: Record<string, string> }
  ) =>
    apiFetch<IntegrationAdminConfig>(
      `/admin/integrations/catalog/${encodeURIComponent(catalogId)}/config`,
      { method: "PUT", body: JSON.stringify(payload) }
    ),
  getOrgCatalogConfig: (orgId: string, catalogId: string) =>
    apiFetch<IntegrationAdminConfig>(
      `/orgs/${orgId}/integrations/catalog/${encodeURIComponent(catalogId)}/config`
    ),
  upsertOrgCatalogConfig: (
    orgId: string,
    catalogId: string,
    payload: { is_enabled?: boolean; values?: Record<string, string> }
  ) =>
    apiFetch<IntegrationAdminConfig>(
      `/orgs/${orgId}/integrations/catalog/${encodeURIComponent(catalogId)}/config`,
      { method: "PUT", body: JSON.stringify(payload) }
    ),
  setInstanceEnablement: (catalogId: string, isEnabled: boolean) =>
    apiFetch<{ catalog_id: string; scope: string; is_enabled: boolean }>(
      `/admin/integrations/catalog/${encodeURIComponent(catalogId)}/enablement`,
      { method: "PUT", body: JSON.stringify({ is_enabled: isEnabled, scope: "instance" }) }
    ),
  setOrgEnablement: (orgId: string, catalogId: string, isEnabled: boolean) =>
    apiFetch<{ catalog_id: string; scope: string; is_enabled: boolean }>(
      `/orgs/${orgId}/integrations/catalog/${encodeURIComponent(catalogId)}/enablement`,
      { method: "PUT", body: JSON.stringify({ is_enabled: isEnabled, scope: "org" }) }
    ),
  connect: (catalogId: string, orgId: string, apiKey: string) =>
    apiFetch<{ catalog_id: string; status: string; server_id: string; server_slug: string }>(
      `/integrations/catalog/${encodeURIComponent(catalogId)}/connect`,
      {
        method: "POST",
        body: JSON.stringify({ org_id: orgId, api_key: apiKey }),
      }
    ),
  oauthStart: (catalogId: string, orgId: string) =>
    apiFetch<{ authorize_url: string }>(
      `/integrations/catalog/${encodeURIComponent(catalogId)}/oauth/start?org_id=${encodeURIComponent(orgId)}`
    ),
  oauthStartProvider: (providerId: string, orgId: string) =>
    apiFetch<{ authorize_url: string }>(
      `/integrations/oauth/providers/${encodeURIComponent(providerId)}/start?org_id=${encodeURIComponent(orgId)}`
    ),
  disconnect: (catalogId: string, orgId: string) =>
    apiFetch<void>(
      `/integrations/catalog/${encodeURIComponent(catalogId)}/install?org_id=${encodeURIComponent(orgId)}`,
      { method: "DELETE" }
    ),
  test: (catalogId: string, orgId: string) =>
    apiFetch<IntegrationTestResult>(
      `/integrations/catalog/${encodeURIComponent(catalogId)}/test?org_id=${encodeURIComponent(orgId)}`,
      { method: "POST" }
    ),
  embedSession: (
    catalogId: string,
    payload: { api_key: string; org_id?: string }
  ) =>
    apiFetch<{
      access_token: string
      org_id: string
      user_id: string
      allowed_embed_origins: string[]
    }>(`/integrations/catalog/${encodeURIComponent(catalogId)}/embed/session`, {
      method: "POST",
      body: JSON.stringify(payload),
      skipAuth: true,
    }),
  listInstanceProviders: () =>
    apiFetch<OAuthProviderConfig[]>("/admin/integrations/providers"),
  upsertInstanceProvider: (
    providerId: string,
    payload: { is_enabled?: boolean; values?: Record<string, string> }
  ) =>
    apiFetch<OAuthProviderConfig>(
      `/admin/integrations/providers/${encodeURIComponent(providerId)}`,
      { method: "PUT", body: JSON.stringify(payload) }
    ),
  listOrgProviders: (orgId: string) =>
    apiFetch<OAuthProviderConfig[]>(`/orgs/${orgId}/integrations/providers`),
  upsertOrgProvider: (
    orgId: string,
    providerId: string,
    payload: { is_enabled?: boolean; values?: Record<string, string> }
  ) =>
    apiFetch<OAuthProviderConfig>(
      `/orgs/${orgId}/integrations/providers/${encodeURIComponent(providerId)}`,
      { method: "PUT", body: JSON.stringify(payload) }
    ),
}

export const mcpApi = {
  instanceSettings: () => apiFetch<McpSettings>("/admin/mcp/settings"),
  updateInstanceSettings: (payload: Partial<McpSettings>) =>
    apiFetch<McpSettings>("/admin/mcp/settings", {
      method: "PATCH",
      body: JSON.stringify(payload),
    }),
  listInstanceServers: () => apiFetch<McpServer[]>("/admin/mcp/servers"),
  createInstanceServer: (payload: McpServerWrite) =>
    apiFetch<McpServer>("/admin/mcp/servers", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  updateInstanceServer: (id: string, payload: Partial<McpServerWrite>) =>
    apiFetch<McpServer>(`/admin/mcp/servers/${id}`, {
      method: "PATCH",
      body: JSON.stringify(payload),
    }),
  deleteInstanceServer: (id: string) =>
    apiFetch<void>(`/admin/mcp/servers/${id}`, { method: "DELETE" }),
  testInstanceServer: (id: string) =>
    apiFetch<McpTestResult>(`/admin/mcp/servers/${id}/test`, { method: "POST" }),
  orgSettings: (orgId: string) => apiFetch<McpOrgSettings>(`/orgs/${orgId}/mcp/settings`),
  updateOrgSettings: (orgId: string, payload: Partial<McpOrgSettings>) =>
    apiFetch<McpOrgSettings>(`/orgs/${orgId}/mcp/settings`, {
      method: "PATCH",
      body: JSON.stringify(payload),
    }),
  listOrgServers: (orgId: string) => apiFetch<McpServer[]>(`/orgs/${orgId}/mcp/servers`),
  createOrgServer: (orgId: string, payload: McpServerWrite) =>
    apiFetch<McpServer>(`/orgs/${orgId}/mcp/servers`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  updateOrgServer: (orgId: string, id: string, payload: Partial<McpServerWrite>) =>
    apiFetch<McpServer>(`/orgs/${orgId}/mcp/servers/${id}`, {
      method: "PATCH",
      body: JSON.stringify(payload),
    }),
  deleteOrgServer: (orgId: string, id: string) =>
    apiFetch<void>(`/orgs/${orgId}/mcp/servers/${id}`, { method: "DELETE" }),
  testOrgServer: (orgId: string, id: string) =>
    apiFetch<McpTestResult>(`/orgs/${orgId}/mcp/servers/${id}/test`, { method: "POST" }),
  listBindings: (orgId: string) => apiFetch<McpBinding[]>(`/orgs/${orgId}/mcp/bindings`),
  upsertBinding: (orgId: string, instanceServerId: string, payload: McpBindingWrite) =>
    apiFetch<McpBinding>(`/orgs/${orgId}/mcp/bindings/${instanceServerId}`, {
      method: "PUT",
      body: JSON.stringify(payload),
    }),
  overview: (orgId?: string) => {
    const params = orgId ? `?org_id=${encodeURIComponent(orgId)}` : ""
    return apiFetch<McpOverview>(`/users/me/mcp/overview${params}`)
  },
  listPrompts: (orgId: string) =>
    apiFetch<McpPrompt[]>(
      `/users/me/mcp/prompts?org_id=${encodeURIComponent(orgId)}`
    ),
  getPrompt: (payload: McpPromptResolveRequest) =>
    apiFetch<McpPromptResolveResult>("/users/me/mcp/prompts/get", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  listPersonalServers: () => apiFetch<McpServer[]>("/users/me/mcp/servers"),
  createPersonalServer: (payload: McpServerWrite, orgId?: string) => {
    const params = orgId ? `?org_id=${encodeURIComponent(orgId)}` : ""
    return apiFetch<McpServer>(`/users/me/mcp/servers${params}`, {
      method: "POST",
      body: JSON.stringify(payload),
    })
  },
  updatePersonalServer: (id: string, payload: Partial<McpServerWrite>) =>
    apiFetch<McpServer>(`/users/me/mcp/servers/${id}`, {
      method: "PATCH",
      body: JSON.stringify(payload),
    }),
  deletePersonalServer: (id: string) =>
    apiFetch<void>(`/users/me/mcp/servers/${id}`, { method: "DELETE" }),
  testPersonalServer: (id: string) =>
    apiFetch<McpTestResult>(`/users/me/mcp/servers/${id}/test`, { method: "POST" }),
  upsertConnection: (serverId: string, payload: { token?: string; header_name?: string; header_format?: string }) =>
    apiFetch<McpConnection>(`/users/me/mcp/connections/${serverId}`, {
      method: "PUT",
      body: JSON.stringify(payload),
    }),
  deleteConnection: (serverId: string) =>
    apiFetch<void>(`/users/me/mcp/connections/${serverId}`, { method: "DELETE" }),
  testConnection: (serverId: string, orgId?: string) => {
    const params = orgId ? `?org_id=${encodeURIComponent(orgId)}` : ""
    return apiFetch<McpTestResult>(`/users/me/mcp/connections/${serverId}/test${params}`, {
      method: "POST",
    })
  },
}

export const modelApi = {
  list: (orgId?: string, options?: { scope?: "allowed" | "org" }) => {
    const params = new URLSearchParams()
    if (orgId) params.set("org_id", orgId)
    if (options?.scope) params.set("scope", options.scope)
    const query = params.toString()
    return apiFetch<ChatModel[]>(query ? `/models?${query}` : "/models")
  },
  create: (payload: {
    org_id: string
    provider: string
    model_name: string
    display_name: string
    is_active?: boolean
    context_length?: number | null
    supports_image_input?: boolean | null
    supports_image_output?: boolean | null
    reasoning_effort?: string | null
    openrouter_endpoint?: string | null
  }) => apiFetch<ChatModel>("/models", { method: "POST", body: JSON.stringify(payload) }),
  suggestions: (orgId?: string, invokableOnly = false) => {
    const params = new URLSearchParams()
    if (orgId) params.set("org_id", orgId)
    if (invokableOnly) params.set("invokable_only", "true")
    const query = params.toString()
    return apiFetch<ModelSuggestionProvider[]>(
      query ? `/models/suggestions?${query}` : "/models/suggestions"
    )
  },
  remove: (modelId: string) =>
    apiFetch(`/models/${modelId}`, { method: "DELETE" }),
  rename: (modelId: string, displayName: string) =>
    apiFetch<ChatModel>(`/models/${modelId}`, {
      method: "PATCH",
      body: JSON.stringify({ display_name: displayName }),
    }),
  update: (
    modelId: string,
    payload: {
      reasoning_effort?: string | null
      openrouter_endpoint?: string | null
      cost_tier?: number | null
      supports_image_input?: boolean | null
      supports_image_output?: boolean | null
    }
  ) =>
    apiFetch<ChatModel>(`/models/${modelId}`, {
      method: "PATCH",
      body: JSON.stringify(payload),
    }),
  openRouterEndpoints: (modelName: string) => {
    const params = new URLSearchParams({ model_name: modelName })
    return apiFetch<OpenRouterEndpointsResponse>(
      `/models/openrouter/endpoints?${params.toString()}`
    )
  },
  updateOrder: (payload: { model_id: string; display_order: number }[]) =>
    apiFetch<ChatModel[]>("/models/order", {
      method: "PATCH",
      body: JSON.stringify(payload),
    }),
  setOrgModels: (
    orgId: string,
    payload: { model_id: string; is_enabled: boolean }[]
  ) => apiFetch<ChatModel[]>(`/models/orgs/${orgId}`, { method: "PUT", body: JSON.stringify(payload) }),
}

export const chatApi = {
  resolveShared: (shareToken: string) =>
    apiFetch<{ chat_id: string; title?: string | null }>(
      `/chats/shared/${encodeURIComponent(shareToken)}`,
      { skipAuth: true }
    ),
  sharedMessages: (shareToken: string) =>
    apiFetch<ChatMessage[]>(
      `/chats/shared/${encodeURIComponent(shareToken)}/messages`,
      { skipAuth: true }
    ),
  share: (chatId: string) =>
    apiFetch<{
      chat_id: string
      is_shared: boolean
      share_token?: string | null
      share_url?: string | null
    }>(`/chats/${chatId}/share`, { method: "POST" }),
  unshare: (chatId: string) =>
    apiFetch<{
      chat_id: string
      is_shared: boolean
      share_token?: string | null
      share_url?: string | null
    }>(`/chats/${chatId}/share`, { method: "DELETE" }),
  list: (orgId: string) => apiFetch<Chat[]>(`/chats?org_id=${orgId}`),
  get: (chatId: string) => apiFetch<Chat>(`/chats/${chatId}`),
  listSubagents: (chatId: string) =>
    apiFetch<Chat[]>(`/chats/${chatId}/subagents`),
  search: (query: string, limit = 50) => {
    const params = new URLSearchParams({
      q: query,
      limit: String(limit),
    })
    return apiFetch<Chat[]>(`/chats/search?${params.toString()}`)
  },
  create: (payload: {
    org_id: string
    model_id?: string
    title?: string
    agent_id?: string
    is_incognito?: boolean
  }) =>
    apiFetch<Chat>("/chats", { method: "POST", body: JSON.stringify(payload) }),
  fork: (chatId: string, options?: { messageId?: string; orgId?: string | null }) =>
    apiFetch<Chat>(`/chats/${chatId}/fork`, {
      method: "POST",
      body: JSON.stringify({
        ...(options?.messageId ? { message_id: options.messageId } : {}),
        ...(options?.orgId ? { org_id: options.orgId } : {}),
      }),
    }),
  uploadAttachment: (
    chatId: string,
    file: File,
    options?: {
      onProgress?: (progress: number) => void
      signal?: AbortSignal
    }
  ) => {
    const run = (retried: boolean) =>
      new Promise<{
        id: string
        file_name: string
        content_type: string
        size_bytes: number
        created_at: string
      }>((resolve, reject) => {
        const form = new FormData()
        form.append("file", file, file.name || "attachment")
        const xhr = new XMLHttpRequest()
        xhr.open("POST", `${API_BASE}/chats/${chatId}/uploads`)
        const token = tokenStore.get()
        if (token) {
          xhr.setRequestHeader("Authorization", `Bearer ${token}`)
        }
        xhr.upload.onprogress = (event) => {
          if (!event.lengthComputable || !options?.onProgress) return
          options.onProgress(Math.min(1, event.loaded / Math.max(event.total, 1)))
        }
        const onAbort = () => {
          xhr.abort()
        }
        options?.signal?.addEventListener("abort", onAbort)
        xhr.onload = () => {
          options?.signal?.removeEventListener("abort", onAbort)
          const refreshedToken = xhr.getResponseHeader("x-access-token")
          if (refreshedToken) {
            tokenStore.set(refreshedToken)
          }
          if (xhr.status === 401) {
            if (!retried && tokenHasOidcSession(tokenStore.get())) {
              void refreshAccessToken().then((next) => {
                if (next) {
                  run(true).then(resolve, reject)
                  return
                }
                redirectToLogin()
                reject(new ApiError("Unauthorized", 401))
              })
              return
            }
            redirectToLogin()
            reject(new ApiError("Unauthorized", 401))
            return
          }
          if (xhr.status < 200 || xhr.status >= 300) {
            let message = "Request failed"
            try {
              const data = JSON.parse(xhr.responseText) as { detail?: unknown }
              if (typeof data.detail === "string") message = data.detail
            } catch {
              /* ignore */
            }
            reject(new ApiError(message, xhr.status))
            return
          }
          try {
            resolve(
              JSON.parse(xhr.responseText) as {
                id: string
                file_name: string
                content_type: string
                size_bytes: number
                created_at: string
              }
            )
          } catch (error) {
            reject(error)
          }
        }
        xhr.onerror = () => {
          options?.signal?.removeEventListener("abort", onAbort)
          reject(new ApiError("Network error", 0))
        }
        xhr.onabort = () => {
          options?.signal?.removeEventListener("abort", onAbort)
          reject(new ApiError("Upload aborted", 0))
        }
        xhr.send(form)
      })
    return run(false)
  },
  deleteChat: (chatId: string) =>
    apiFetch(`/chats/${chatId}`, { method: "DELETE" }),
  update: (
    chatId: string,
    payload: { title?: string; is_pinned?: boolean; is_hidden_from_others?: boolean }
  ) =>
    apiFetch<Chat>(`/chats/${chatId}`, {
      method: "PATCH",
      body: JSON.stringify(payload),
    }),
  messages: (chatId: string) => apiFetch<ChatMessage[]>(`/chats/${chatId}/messages`),
  listCoworkDocuments: (chatId: string) =>
    apiFetch<CoworkDocument[]>(`/chats/${chatId}/cowork`),
  getActiveCoworkDocument: (chatId: string) =>
    apiFetch<CoworkDocument | null>(`/chats/${chatId}/cowork/active`),
  getCoworkDocument: (chatId: string, docId: string) =>
    apiFetch<CoworkDocument>(`/chats/${chatId}/cowork/${docId}`),
  activateCoworkDocument: (chatId: string, docId: string) =>
    apiFetch<CoworkDocument>(`/chats/${chatId}/cowork/${docId}/activate`, {
      method: "POST",
    }),
  deleteCoworkDocument: (chatId: string, docId: string) =>
    apiFetch<CoworkDocument | null>(`/chats/${chatId}/cowork/${docId}`, {
      method: "DELETE",
    }),
  patchCoworkDocument: (
    chatId: string,
    docId: string,
    payload: { content: string; base_version: number }
  ) =>
    apiFetch<CoworkDocument>(`/chats/${chatId}/cowork/${docId}`, {
      method: "PATCH",
      body: JSON.stringify(payload),
    }),
  downloadCoworkDocument: async (chatId: string, docId: string) => {
    const headers = new Headers()
    const token = tokenStore.get()
    if (token) headers.set("Authorization", `Bearer ${token}`)
    const response = await fetch(`${API_BASE}/chats/${chatId}/cowork/${docId}/download`, {
      headers,
    })
    if (!response.ok) {
      throw new ApiError("Download failed", response.status)
    }
    const disposition = response.headers.get("content-disposition") || ""
    const match = /filename="([^"]+)"/i.exec(disposition)
    const blob = await response.blob()
    return { blob, fileName: match?.[1] || "document.txt" }
  },
  exportCoworkPresentation: async (
    chatId: string,
    docId: string,
    format: "pdf" | "pptx" = "pdf"
  ) => {
    const headers = new Headers({ "Content-Type": "application/json" })
    const token = tokenStore.get()
    if (token) headers.set("Authorization", `Bearer ${token}`)
    const response = await fetch(`${API_BASE}/chats/${chatId}/cowork/${docId}/export`, {
      method: "POST",
      headers,
      body: JSON.stringify({ format }),
    })
    if (!response.ok) {
      let detail = "Presentation export failed"
      try {
        const data = (await response.json()) as { detail?: string; error?: string }
        detail = data.detail || data.error || detail
      } catch {
        // keep default
      }
      throw new ApiError(detail, response.status)
    }
    const disposition = response.headers.get("content-disposition") || ""
    const match = /filename="([^"]+)"/i.exec(disposition)
    const blob = await response.blob()
    const fallback = format === "pptx" ? "presentation.pptx" : "presentation.pdf"
    return { blob, fileName: match?.[1] || fallback }
  },
  sendMessage: (
    chatId: string,
    content: string,
    model_id?: string,
    attachments?: ChatMessageAttachmentInput[],
    web_search_enabled?: boolean,
    code_execution_enabled?: boolean,
    reasoning_effort?: string,
    locale?: string
  ) =>
    apiFetch<ChatMessage[]>(`/chats/${chatId}/messages`, {
      method: "POST",
      body: JSON.stringify({
        content,
        model_id,
        attachments,
        web_search_enabled,
        code_execution_enabled,
        reasoning_effort,
        locale,
        timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
      }),
    }),
  sendMessageStream: (
    chatId: string,
    content: string,
    model_id: string | undefined,
    attachments: ChatMessageAttachmentInput[] | undefined,
    web_search_enabled: boolean | undefined,
    code_execution_enabled: boolean | undefined,
    reasoning_effort: string | undefined,
    locale: string | undefined,
    onEvent: (event: StreamEvent) => void,
    page_context?: unknown
  ) =>
    apiWebSocket(
      `/chats/${chatId}/ws`,
      {
        content,
        model_id,
        attachments,
        web_search_enabled,
        code_execution_enabled,
        reasoning_effort,
        locale,
        timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
        ...(page_context !== undefined ? { page_context } : {}),
      },
      onEvent
    ),
  editMessageStream: (
    chatId: string,
    messageId: string,
    content: string,
    model_id: string | undefined,
    attachments: ChatMessageAttachmentInput[] | null | undefined,
    web_search_enabled: boolean | undefined,
    code_execution_enabled: boolean | undefined,
    reasoning_effort: string | undefined,
    locale: string | undefined,
    onEvent: (event: StreamEvent) => void
  ) =>
    apiWebSocket(
      `/chats/${chatId}/ws`,
      {
        message_id: messageId,
        content,
        model_id,
        attachments,
        web_search_enabled,
        code_execution_enabled,
        reasoning_effort,
        locale,
        timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
      },
      onEvent,
      "edit"
    ),
  editMessage: (
    chatId: string,
    messageId: string,
    content: string,
    attachments?: ChatMessageAttachmentInput[] | null,
    locale?: string
  ) =>
    apiFetch<{ user_message: ChatMessage; assistant_message: ChatMessage }>(
      `/chats/${chatId}/messages/${messageId}`,
      {
      method: "PATCH",
        body: JSON.stringify({
          content,
          attachments,
          locale,
          timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
        }),
      }
    ),
  listGenerationTasks: (chatId: string, activeOnly = true) =>
    apiFetch<ChatGenerationTask[]>(
      `/chats/${chatId}/generation?active_only=${String(activeOnly)}`
    ),
  listGenerationEvents: (chatId: string, taskId: string, after?: number) => {
    const qs = after !== undefined ? `?after=${after}` : ""
    return apiFetch<ChatGenerationEvent[]>(
      `/chats/${chatId}/generation/${taskId}/events${qs}`
    )
  },
  getGenerationTask: (chatId: string, taskId: string) =>
    apiFetch<ChatGenerationTask>(`/chats/${chatId}/generation/${taskId}`),
  cancelGenerationTask: (chatId: string, taskId: string) =>
    apiFetch(`/chats/${chatId}/generation/${taskId}/cancel`, {
      method: "POST",
    }),
  submitWriteApproval: (
    chatId: string,
    taskId: string,
    decision: "once" | "session" | "always" | "deny"
  ) =>
    apiFetch(`/chats/${chatId}/generation/${taskId}/write-approval`, {
      method: "POST",
      body: JSON.stringify({ decision }),
    }),
  subscribeGenerationTask: (
    chatId: string,
    taskId: string,
    after: number | undefined,
    onEvent: (event: StreamEvent) => void
  ) =>
    apiWebSocket(
      `/chats/${chatId}/ws`,
      { task_id: taskId, after },
      onEvent,
      "subscribe"
    ),
  deleteBranchFromMessage: (chatId: string, messageId: string) =>
    apiFetch(`/chats/${chatId}/messages/${messageId}/branch`, {
      method: "DELETE",
    }),
}

export const agentApi = {
  list: () => apiFetch<Agent[]>("/agents"),
  create: (payload: {
    name: string
    description?: string | null
    preferred_model_id?: string | null
    master_prompt?: string | null
  }) => apiFetch<Agent>("/agents", { method: "POST", body: JSON.stringify(payload) }),
  update: (
    agentId: string,
    payload: Partial<{
      name: string
      description: string | null
      preferred_model_id: string | null
      master_prompt: string | null
      visibility: "private" | "shared"
    }>
  ) => apiFetch<Agent>(`/agents/${agentId}`, { method: "PATCH", body: JSON.stringify(payload) }),
  updateOrder: (payload: { agent_id: string; display_order: number }[]) =>
    apiFetch<Agent[]>("/agents/order", { method: "PUT", body: JSON.stringify(payload) }),
  remove: (agentId: string) => apiFetch(`/agents/${agentId}`, { method: "DELETE" }),
  listSources: (agentId: string) => apiFetch<AgentSource[]>(`/agents/${agentId}/sources`),
  createSource: (
    agentId: string,
    payload: {
      kind: "text" | "file" | "url" | "cloud"
      title?: string | null
      url?: string | null
      file_name?: string | null
      content_type?: string | null
      data_base64?: string | null
      content_text?: string | null
    }
  ) => apiFetch<AgentSource>(`/agents/${agentId}/sources`, {
    method: "POST",
    body: JSON.stringify(payload),
  }),
  updateSource: (
    agentId: string,
    sourceId: string,
    payload: Partial<{
      title: string
      url: string | null
      file_name: string | null
      content_type: string | null
      data_base64: string | null
      content_text: string | null
    }>
  ) => apiFetch<AgentSource>(`/agents/${agentId}/sources/${sourceId}`, {
    method: "PATCH",
    body: JSON.stringify(payload),
  }),
  removeSource: (agentId: string, sourceId: string) =>
    apiFetch(`/agents/${agentId}/sources/${sourceId}`, { method: "DELETE" }),
  reindexSource: (agentId: string, sourceId: string) =>
    apiFetch<AgentSource>(`/agents/${agentId}/sources/${sourceId}/reindex`, {
      method: "POST",
    }),
  syncCloudSource: (agentId: string, sourceId: string) =>
    apiFetch<AgentSource>(`/agents/${agentId}/sources/${sourceId}/sync`, {
      method: "POST",
    }),
  listShares: (agentId: string) => apiFetch<AgentShare[]>(`/agents/${agentId}/shares`),
  shareSuggestions: (agentId: string, query: string, limit = 10) => {
    const params = new URLSearchParams({ limit: String(limit) })
    if (query.trim()) params.set("q", query.trim())
    return apiFetch<AgentShareSuggestion[]>(
      `/agents/${agentId}/share-suggestions?${params.toString()}`
    )
  },
  share: (
    agentId: string,
    payload:
      | { user_id: string; role: AgentRole }
      | { team_id: string; role: AgentRole }
      | { org: true; role: AgentRole }
  ) =>
    apiFetch<AgentShare>(`/agents/${agentId}/shares`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  unshare: (agentId: string, userId: string) =>
    apiFetch(`/agents/${agentId}/shares/${userId}`, { method: "DELETE" }),
  unshareTeam: (agentId: string, teamId: string) =>
    apiFetch(`/agents/${agentId}/shares/teams/${teamId}`, { method: "DELETE" }),
  unshareOrg: (agentId: string) =>
    apiFetch(`/agents/${agentId}/shares/org`, { method: "DELETE" }),
}

export const promptApi = {
  list: (params?: { agent_id?: string | null; context_agent_id?: string | null }) => {
    const search = new URLSearchParams()
    if (params?.agent_id === null) search.set("agent_id", "null")
    else if (params?.agent_id) search.set("agent_id", params.agent_id)
    if (params?.context_agent_id === null) search.set("context_agent_id", "null")
    else if (params?.context_agent_id) search.set("context_agent_id", params.context_agent_id)
    const query = search.toString()
    return apiFetch<Prompt[]>(`/prompts${query ? `?${query}` : ""}`)
  },
  shareSuggestions: (query: string, limit = 10) => {
    const params = new URLSearchParams({ limit: String(limit) })
    if (query.trim()) params.set("q", query.trim())
    return apiFetch<PromptSharedUser[]>(`/prompts/share-suggestions?${params.toString()}`)
  },
  create: (payload: {
    name: string
    description?: string | null
    body: string
    visibility?: PromptVisibility
    team_ids?: string[]
    user_ids?: string[]
    agent_id?: string | null
  }) =>
    apiFetch<Prompt>("/prompts", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  update: (
    promptId: string,
    payload: {
      name?: string
      description?: string | null
      body?: string
      visibility?: PromptVisibility
      team_ids?: string[]
      user_ids?: string[]
      agent_id?: string | null
      clear_agent?: boolean
    }
  ) =>
    apiFetch<Prompt>(`/prompts/${promptId}`, {
      method: "PATCH",
      body: JSON.stringify(payload),
    }),
  remove: (promptId: string) =>
    apiFetch(`/prompts/${promptId}`, { method: "DELETE" }),
}

