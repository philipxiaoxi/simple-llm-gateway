import { notifyBad } from './toast'

const TOKEN_KEY = 'gateway_token'

export function getToken() {
  return localStorage.getItem(TOKEN_KEY)
}

export function setToken(token: string) {
  localStorage.setItem(TOKEN_KEY, token)
}

export function clearToken() {
  localStorage.removeItem(TOKEN_KEY)
}

export type MeRole = { id: number; name: string; builtin: boolean }

// 当前账号与权限：permissions 为权限码列表，内置管理员返回 ["*"]
export type Me = {
  username: string
  role: MeRole | null
  permissions: string[]
}

export type OidcConfig = {
  enabled: boolean
  auto_login: boolean
  issuer: string
  login_url: string
}

export type OidcLoginResult = {
  token: string
  username: string
  home_path?: string | null
  next_path: string
  oidc_session: boolean
}

export type OidcBindPending = {
  oidc_issuer: string
  oidc_sub: string
  username: string | null
  name: string | null
  email: string | null
  role: string | null
  groups: string[]
  expires_at: string
  next_path: string
}

export type OidcBindingInfo = {
  oidc_issuer: string
  oidc_sub: string
  oidc_username: string | null
  oidc_name: string | null
  oidc_email: string | null
  oidc_role: string | null
  created_at: string
  updated_at: string
}

export type OidcBindingStatus = {
  oidc_enabled: boolean
  bound: boolean
  binding: OidcBindingInfo | null
}

export type NavTabItem = { path: string; label: string; perm: string }

export type NavTabs = {
  catalog: NavTabItem[]
  default_paths: string[]
  custom_paths: string[] | null
  effective_paths: string[]
  source: 'custom' | 'default' | 'builtin'
  max_tabs: number
  home_path: string | null
}

export type ThemeMode = 'system' | 'light' | 'dark'

export type Preferences = { theme: ThemeMode; mcp_favorites: string[]; nav_favorites: string[] }

export type RoleSummary = {
  id: number
  name: string
  builtin: boolean
  permissions: string[]
  admin_count: number
  created_at: string
  updated_at: string
}

export type AdminUser = {
  id: number
  username: string
  role_id: number | null
  role_name: string
  role_builtin: boolean
  is_enabled: boolean
  created_at: string
  last_login_at: string | null
}

export type PermissionCatalogResource = {
  resource: string
  label: string
  permissions: { code: string; action: string; label: string }[]
}

export class ApiError extends Error {
  status: number
  constructor(status: number, message: string) {
    super(message)
    this.status = status
  }
}

// 前端标识：安全中心据此区分「正规前端请求」与直接调试/探测。
// 所有离开 SPA 的 XHR / fetch 都要带上，否则会被判为「缺少前端标识」。
export function webHeaders(): Headers {
  const headers = new Headers()
  headers.set('X-GW-Client', 'web')
  const token = getToken()
  if (token) headers.set('Authorization', `Bearer ${token}`)
  return headers
}

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const headers = new Headers(init.headers)
  if (init.body !== undefined && !(init.body instanceof FormData) && !headers.has('Content-Type')) {
    headers.set('Content-Type', 'application/json')
  }
  // 安全中心以前端标识区分「正规前端请求」与直接调试/探测
  headers.set('X-GW-Client', 'web')
  const token = getToken()
  if (token) headers.set('Authorization', `Bearer ${token}`)
  // 管理接口禁止复用浏览器缓存。/api/admin/skills 曾被缓存成 index.html，导致列表一直为空。
  const response = await fetch(path, { ...init, cache: 'no-store', headers })
  // 401 强制登出只对管理后台接口生效，/api/share 等自助页面无需登录
  if (response.status === 401 && path.startsWith('/api/admin') && !path.endsWith('/login')) {
    clearToken()
    if (!window.location.pathname.startsWith('/login') && !window.location.pathname.startsWith('/auth/oidc/')) {
      const next = `${window.location.pathname}${window.location.search}`
      window.location.href = next && next !== '/' ? `/login?next=${encodeURIComponent(next)}` : '/login'
    }
  }
  if (response.status === 403) {
    // 按钮已按权限隐藏，走到这里说明是绕过界面直接调用；给出可读提示而不是静默失败
    let denied = '无权限执行该操作'
    try {
      const body = await response.json()
      const error = body?.detail?.error
      if (error && typeof error.message === 'string') denied = error.message
      else if (typeof body?.detail === 'string') denied = body.detail
    } catch {
      /* ignore */
    }
    notifyBad(denied)
    throw new ApiError(403, denied)
  }
  if (!response.ok) {
    let message = `请求失败 (${response.status})`
    try {
      const body = await response.json()
      const detail = body.detail
      const nested =
        detail && typeof detail === 'object' && detail.error && typeof detail.error.message === 'string'
          ? detail.error.message
          : ''
      message = nested || (typeof detail === 'string' ? detail : '') || body.message || message
    } catch {
      /* ignore */
    }
    throw new ApiError(response.status, typeof message === 'string' ? message : JSON.stringify(message))
  }
  if (response.status === 204) return undefined as T
  const contentType = response.headers.get('content-type') || ''
  if (!contentType.includes('application/json')) {
    throw new ApiError(response.status, '接口返回了非 JSON 响应，请刷新页面后重试')
  }
  return response.json() as Promise<T>
}

export type Provider = {
  id: string
  label: string
  auth_type: string
  base_url: string
  supports_quota: boolean
  supports_custom_quota?: boolean
  models: string[]
}

export type QuotaItem = {
  label: string
  type: 'text' | 'progress'
  value: string | number
}

export type AccountQuota = {
  ok?: boolean
  message?: string
  items?: QuotaItem[]
}

export type ModelCaps = {
  id: string
  context_window: number | null
  max_output_tokens: number | null
  reasoning: boolean
  reasoning_efforts: string[] | null
  modalities: { input: string[]; output: string[] }
  source: string
  overridden: string[]
  overrides: Record<string, unknown>
  enabled?: boolean
}

export type Account = {
  quota_only?: boolean
  id: number
  name: string
  provider: string
  source: 'upstream' | 'agent'
  agent_route_id: string | null
  auth_type: string
  base_url: string
  website_url: string | null
  status: string
  risk_level: string
  has_credential: boolean
  api_key?: string | null
  last_probe_ok: boolean | null
  last_probe_latency_ms: number | null
  last_probe_message: string | null
  last_probe_at: string | null
  quota: AccountQuota | null
  quota_updated_at: string | null
  supports_quota?: boolean
  quota_mode?: 'none' | 'new_api' | 'right_code'
  has_quota_token?: boolean
  quota_token?: string | null
  quota_user_id?: string | null
  quota_base_url?: string | null
  models: ModelCaps[]
  model_prefix?: string | null
  header_spoof: 'none' | 'grok' | 'opencode' | 'claude_code' | 'codex'
  models_updated_at: string | null
  oauth_expires_at: string | null
  pinned: boolean
  pin_order: number
  created_at: string
}

export type AccountUsageItem = {
  kind: string
  id: string | null
  name: string
  detail: string
  action: string
  severity: 'info' | 'warning'
}

export type AccountUsage = {
  account_id: number
  account_name: string
  has_relations: boolean
  items: AccountUsageItem[]
  risks: string[]
}

export type UsageSource = {
  id: number
  account_id: number
  name: string
  token_prefix: string
  enabled: boolean
  last_seen_at: string | null
  last_ip: string | null
  last_client_version: string | null
  last_batch_rows: number | null
  created_at: string
}

export type UsageSourceCreated = UsageSource & { token: string }

export type UsageSummaryItem = {
  calls: number
  input_tokens: number
  output_tokens: number
  cache_read_tokens: number
}

export type UsageSummary = UsageSummaryItem & {
  account_id: number
  days: number
  daily: (UsageSummaryItem & { day: string })[]
  models: (UsageSummaryItem & { model: string })[]
}

export type SkillClassificationSettings = {
  account_id: number | null
  account_name: string | null
  model: string | null
  enabled: boolean
  report_account_id: number | null
  report_account_name: string | null
  report_model: string | null
  report_enabled: boolean
}

export type DesktopTool = {
  id: number
  tool_id: string
  platform: string
  name: string
  description: string
  icon: string | null
  script_name: string
  status: 'not_downloaded' | 'downloading' | 'downloaded' | 'failed'
  file_name: string | null
  file_size: number | null
  version: string | null
  error_message: string | null
  updated_at: string
}

export type DesktopToolRun = {
  id: number
  tool_id: number
  status: 'running' | 'downloaded' | 'failed' | 'stopped'
  error_message: string | null
  started_at: string
  finished_at: string | null
}

export type DesktopToolRunDetail = DesktopToolRun & { lines: string[] }

export type CcSwitchTarget = {
  app: string
  label: string
  needs_dialog: boolean
  url?: string
}

export type ShareModelEntry = {
  id: string
  raw_id: string
  account_id: number
  account_name: string
  account_source: 'upstream' | 'agent'
  provider: string
  account_index: number
}

export type ShareAlias = {
  alias: string
  model: string
  account_id?: number | null
  account_name?: string | null
  account_source?: 'upstream' | 'agent' | null
  provider?: string | null
  account_index?: number
  available?: boolean
}

export type AliasListResponse = {
  aliases: ShareAlias[]
  models: string[]
  model_entries: ShareModelEntry[]
}

export type ShareLookup = {
  name: string
  account_name: string
  account_source: 'upstream' | 'agent'
  provider: string
  provider_label: string
  risk_level: string
  status: string
  account_status: string
  accounts: Array<{
    id: number
    name: string
    source: 'upstream' | 'agent'
    provider: string
    status: string
    risk_level: string
    model_prefix: string
  }>
  today_tokens: number
  total_tokens: number
  models: string[]
  aliases?: ShareAlias[]
  model_caps?: ModelCaps[]
  model_entries?: ShareModelEntry[]
  gateway: {
    origin: string
    anthropic_base_url: string
    openai_base_url: string
  }
  targets: CcSwitchTarget[]
  vscode: Record<string, unknown>
}

export type ApiKeySort = 'created_at' | 'tokens' | 'last_used'

export type KeyBoundAccount = {
  id: number
  name: string
  provider: string
  source: 'upstream' | 'agent'
  status: string
  risk_level: string
  model_prefix?: string | null
}

export type KeyUsageItem = {
  id: number
  rpm_used: number
  concurrency_used: number
}

export type ApiKeyItem = {
  id: number
  name: string
  key_prefix: string
  key?: string | null
  account_id: number | null
  account_name: string
  provider: string
  account_source: 'upstream' | 'agent'
  risk_level: string
  status: string
  rpm_limit: number
  concurrency_limit: number
  log_content_enabled: boolean
  rpm_used?: number
  concurrency_used?: number
  created_at: string
  last_used_at: string | null
  today_tokens: number
  total_tokens: number
  account_ids?: number[]
  accounts?: KeyBoundAccount[]
}

export type ModelChain = {
  requested?: string | null
  alias?: string | null
  public_id?: string | null
  upstream?: string | null
  resolved: boolean
}

export type ReasoningSummaryItem = {
  length: number
  preview: string
}

export type LogItem = {
  id: number
  account_id: number
  account_name?: string
  account_source: 'upstream' | 'agent'
  api_key_id: number | null
  api_key_name?: string
  protocol: string
  model: string | null
  stream: boolean
  status: string
  http_status: number
  error_message: string | null
  // 上游错误详情（仅详情接口返回）：端点、上游状态码、rpc 状态、原始报文、重试记录等
  error_detail?: Record<string, unknown> | null
  prompt_tokens: number | null
  completion_tokens: number | null
  total_tokens: number | null
  cache_read_tokens?: number | null
  external?: boolean
  latency_ms: number
  last_latency_ms?: number | null
  client_ip?: string | null
  ip_location?: string | null
  user_agent?: string | null
  client_name?: string | null
  request_headers?: Record<string, string> | null
  created_at: string
  updated_at?: string | null
  request_body?: unknown
  response_body?: unknown
  message_count?: number
  turn_count?: number
  reasoning_summary?: Record<string, ReasoningSummaryItem> | null
  model_chain?: ModelChain | null
  storage_truncated?: boolean
}

export type ToolCallSummary = {
  id: string
  name: string
  arguments_preview: string
}

export type LogMessageItem = {
  seq: number
  role: string
  content_preview?: string | null
  content_truncated: boolean
  content_length: number
  tool_calls?: ToolCallSummary[] | null
  content?: unknown
  tool_calls_full?: unknown
}

export type LogMessageDetail = {
  seq: number
  role: string
  content: unknown
  tool_calls?: unknown
}

export type LogReasoningDetail = {
  call_id: string
  text: string
}

export type LogExportPayload = {
  messages: LogMessageDetail[]
  reasoning: Record<string, string>
}

export type LogTurn = {
  index: number | null
  anchor_seq: number
  to_seq: number | null
  message_count: number
}

export type DashboardLeaderboardTop = {
  rank: number | null
  name: string
  provider: string
  score: number | null
  slug: string
  context_window_tokens: number | null
  max_output_tokens: number | null
}

export type DashboardLeaderboardStatus = {
  ok: boolean
  error_message: string | null
  fetched_at: string | null
  total: number
}

export type DashboardBenchmarkTop = {
  model: string
  account_name: string
  provider: string
  output_tokens_per_second: number
  first_token_ms: number | null
  total_ms: number | null
  run_id: number | null
  created_at: string | null
}

export type DashboardQuotaItem = {
  label: string
  type: 'text' | 'progress' | string
  value: string | number
}

export type DashboardQuotaAccount = {
  id: number
  name: string
  provider: string
  provider_label: string
  pinned: boolean
  pin_order: number
  ok: boolean
  message: string | null
  items: DashboardQuotaItem[]
  updated_at: string | null
}

export type Dashboard = {
  account_count: number
  unhealthy_count: number
  today_requests: number
  today_failures: number
  today_tokens: number
  total_requests: number
  total_tokens: number
  benchmark_count: number
  skill_count: number
  key_count: number
  tool_count: number
  agent_count: number
  agent_online_count: number
  leaderboard_top: DashboardLeaderboardTop[]
  leaderboard_status: DashboardLeaderboardStatus
  benchmark_speed_top: DashboardBenchmarkTop[]
  quotas: DashboardQuotaAccount[]
}

export type DashboardStatsDay = {
  date: string
  requests: number
  failures: number
  prompt_tokens: number
  completion_tokens: number
  tokens: number
  model_counts: Record<string, number>
}

export type DashboardStatsModel = {
  model: string
  requests: number
  tokens: number
  request_share: number
}

export type DashboardStatsAccount = {
  account_name: string
  requests: number
  tokens: number
  request_share: number
}

export type DashboardStatsHour = {
  hour: number
  requests: number
}

export type DashboardStatsSummary = {
  requests: number
  failures: number
  success_rate: number
  tokens: number
  prompt_tokens: number
  completion_tokens: number
  avg_latency_ms: number | null
  p95_latency_ms: number | null
  active_days: number
  active_models: number
}

export type DashboardStats = {
  days: number
  start_date: string
  end_date: string
  daily: DashboardStatsDay[]
  models: DashboardStatsModel[]
  accounts: DashboardStatsAccount[]
  hourly: DashboardStatsHour[]
  summary: DashboardStatsSummary
  previous: DashboardStatsSummary
  computed_at?: string | null
}

export type LeaderboardComponent = {
  score: number | null
  coverage: number | null
  metric_count: number | null
}

export type JobParam = {
  key: string
  label: string
  value: number
  min: number
  max: number
  hint: string
}

export type ScheduledJob = {
  id: string
  name: string
  description: string
  kind: 'loop' | 'on_demand' | string
  source_url: string | null
  running: boolean
  last_started_at: string | null
  last_finished_at: string | null
  last_ok: boolean | null
  last_message: string | null
  error_message: string | null
  next_run_at: string | null
  cache_fetched_at: string | null
  cache_expires_at: string | null
  cache_ok: boolean | null
  ttl_seconds: number
  params: JobParam[]
  details: Record<string, unknown>
}

export type JobList = {
  items: ScheduledJob[]
}

export type LeaderboardLocalMatch = {
  kind: string
  account_id: number
  account_name: string
  provider: string
  agent_id: string | null
  agent_route_id: string | null
  matched_model: string
}

export type LeaderboardBenchmark = {
  model: string
  account_name: string
  provider: string
  output_tokens_per_second: number
  first_token_ms: number | null
  total_ms: number | null
  created_at: string | null
}

export type LeaderboardEntry = {
  rank: number | null
  previous_rank: number | null
  rank_change: number | null
  slug: string
  name: string
  provider: string
  provider_slug: string | null
  released_at: string | null
  context_window_tokens: number | null
  max_output_tokens: number | null
  pricing_kind: string | null
  pricing_official_model_id: string | null
  input_price_per_million_usd: number | null
  output_price_per_million_usd: number | null
  cache_input_price_per_million_cny: number | null
  input_price_per_million_cny: number | null
  output_price_per_million_cny: number | null
  price_quote: string | null
  pricing_source_name: string | null
  pricing_source_url: string | null
  score: number | null
  uncertainty: number | null
  coverage: number | null
  confidence: string | null
  possible_rank_from: number | null
  possible_rank_to: number | null
  metric_count: number | null
  summary: string | null
  components: Record<string, LeaderboardComponent>
  local_covered?: boolean
  local_matches?: LeaderboardLocalMatch[]
  benchmark?: LeaderboardBenchmark | null
}

export type Leaderboard = {
  source_url: string
  source_page: string
  fetched_at: string | null
  stale: boolean
  ttl_seconds: number
  min_refresh_seconds: number
  source_updated_label: string | null
  error_message: string | null
  unofficial: boolean
  items: LeaderboardEntry[]
  total: number
}

export type SkillItem = {
  id: number
  slug: string
  name: string
  description: string
  category: string
  platforms: string[]
  license: string | null
  version: string | null
  author: string | null
  source_name: string | null
  file_count: number
  size_bytes: number
  created_at: string
  updated_at: string
}

export type SkillBundleItem = {
  id: number
  name: string
  description: string
  member_count: number
  created_at: string
  updated_at: string
}

export type SkillBundleMember = {
  skill_id: number
  added_at: string
  missing: boolean
  skill: SkillItem | null
}

export type SkillBundleDetail = SkillBundleItem & {
  members: SkillBundleMember[]
}

export type SkillFile = {
  path: string
  size: number
  is_text: boolean
}

export type SkillDetail = SkillItem & {
  skill_md: string
  files: SkillFile[]
  analysis: SkillAnalysis | null
  analysis_generated_at: string | null
}

export type SkillAnalysis = {
  summary: string
  use_cases: string[]
  capabilities: string[]
  inputs_outputs: string[]
  trigger_and_workflow: string[]
  dependencies: string[]
  permissions_and_risks: string[]
  limitations: string[]
  setup_suggestions: string[]
  example_tasks: string[]
  recommendation: string
  fit_score: number | null
  generated_by: string
}

export type SkillCategory = {
  name: string
  count: number
}

export type SkillCategoryItem = {
  id: number
  name: string
  sort_order: number
  keywords: string[]
  is_protected: boolean
  count: number
  created_at: string
}

export type SkillList = {
  items: SkillItem[]
  total: number
  categories: SkillCategory[]
}

export type SkillUploadResult = {
  items: SkillItem[]
  created: number
  skipped: { name: string; reason: string }[]
}

export type GatewayAgent = {
  agent_id: string
  status: 'online' | 'offline'
  last_connected_at: string | null
  last_disconnected_at: string | null
  routes: {
    id: string
    name: string
    provider: string
    models: ModelCaps[]
    models_updated_at: string | null
    account_id?: number | null
    model_prefix?: string | null
    status: string
  }[]
}

export type SecurityEvent = {
  id: number
  created_at: string
  event_type: string
  severity: 'info' | 'warn' | 'critical'
  source: string
  actor: string | null
  client_ip: string | null
  ip_location: string | null
  location_trusted: boolean | null
  location_rule: string | null
  user_agent: string | null
  client_name: string | null
  client_version: string | null
  device_type: string | null
  request_headers: Record<string, string> | null
  method: string | null
  path: string | null
  status_code: number | null
  outcome: string | null
  risk_tags: string[]
  detail: Record<string, unknown> | null
}

export type SecurityEventDetail = SecurityEvent & {
  attempted_password?: string | null
  password_unavailable?: boolean
}

export type SecurityEventList = {
  items: SecurityEvent[]
  total: number
  page: number
  page_size: number
}

export type SecurityEventQuery = {
  group?: string
  event_type?: string
  severity?: string
  source?: string
  ip?: string
  q?: string
  tags?: string[]
  page?: number
  page_size?: number
}

export type SecurityTrendPoint = {
  date: string
  login_success: number
  login_failure: number
  suspicious: number
}

export type SecurityOverview = {
  since: string
  until: string
  login_success: number
  login_failure: number
  suspicious: number
  distinct_ips: number
  severity_counts: Record<string, number>
  outcome_counts: Record<string, number>
  client_counts: { name: string; count: number }[]
  top_ips: { ip: string; count: number }[]
  trend: SecurityTrendPoint[]
}

export type SecurityLocationEntry = {
  country: string
  province: string
  city: string
  raw: string
  enabled: boolean
}

export type SecuritySettings = {
  location_check_enabled: boolean
  trusted_locations: SecurityLocationEntry[]
  ip_allowlist: string[]
}

export type AssistantApproval = {
  id: string
  status: 'pending' | 'approved' | 'rejected' | 'executed' | 'failed' | string
  method: string
  path: string
  api_id: string
  summary: string
  reason: string
  high_risk?: boolean
  path_params: Record<string, unknown>
  query: Record<string, unknown>
  body: unknown
  error: string
  created_at: string | null
  decided_at: string | null
  executed_at: string | null
  preview?: {
    method: string
    path: string
    query: Record<string, unknown>
    body: unknown
  }
}

export type AssistantAttachment = {
  id: string
  conversation_id: string | null
  filename: string
  content_type: string
  size_bytes: number
  size_label: string
  source: 'upload' | 'artifact' | 'tool' | string
  is_image: boolean
  sandbox_path?: string
  download_url: string
  force_download_url?: string
  expires_at: string | null
  created_at: string | null
}

export type AssistantWorkspaceFile = {
  path: string
  rel: string
  dir: 'outputs' | 'work' | 'inputs' | 'skills' | string
  name: string
  size_bytes: number
  size_label: string
  mtime_ns: number
}

export type AssistantSandboxLifecycle = {
  running: boolean
  container_id: string
  network_enabled: boolean
  ttl_seconds?: number
  remaining_seconds?: number
  expires_at?: string | null
  created_at?: string | null
}

export type AssistantConversationFiles = {
  conversation_id: string
  staged: AssistantAttachment[]
  workspace: AssistantSandboxLifecycle & {
    files: AssistantWorkspaceFile[]
  }
  sandbox_configured: boolean
  can_use_sandbox: boolean
}

export type AssistantActiveRun = {
  run_id: string
  status: 'running' | 'done' | 'error' | 'cancelled' | string
  stage: string
  last_seq: number
  started_at: number
}

export type AssistantModelPreset = {
  id: string
  label: string
  account_id: number
  account_name?: string
  model: string
  is_default?: boolean
}

export type AssistantToolCall = {
  id: string
  name: string
  arguments: Record<string, unknown>
  result: unknown
  ok: boolean
  summary: string
  error: string
  latency_ms?: number
  approval?: AssistantApproval
}

export type AssistantMessage = {
  id: number
  role: 'user' | 'assistant'
  content: string
  reasoning: string
  tool_calls: AssistantToolCall[]
  attachments?: AssistantAttachment[]
  created_at: string | null
  prompt_tokens: number
  completion_tokens: number
  error?: string
}

export type AssistantConversationSummary = {
  id: string
  title: string
  message_count: number
  running?: boolean
  created_at: string | null
  updated_at: string | null
}

export type AssistantSuggestion = {
  label: string
  prompt: string
}

export type AssistantContextStats = {
  estimated_tokens: number
  context_window: number
  usage_ratio: number
  has_summary: boolean
  summary_until_message_id: number
  compacted?: boolean
}

export type AssistantExecutionMode = 'approval' | 'auto'

export type AssistantConversation = {
  id: string
  title: string
  override_account_id?: number | null
  override_model?: string
  execution_mode?: AssistantExecutionMode
  enabled_skills?: string[]
  context?: AssistantContextStats | null
  attachments?: AssistantAttachment[]
  active_run?: AssistantActiveRun | null
  created_at: string | null
  updated_at: string | null
  messages: AssistantMessage[]
}

export type AssistantSettings = {
  enabled: boolean
  account_id: number | null
  account_name: string | null
  account_status: string | null
  model: string
  configured: boolean
  system_prompt: string
  temperature: number
  max_tokens: number
  max_tool_rounds: number
  history_message_limit: number
  allow_external_mcp?: boolean
  external_mcp_allowlist?: string[]
  allow_deepseek_web?: boolean
  allow_deepseek_media?: boolean
  allow_sandbox?: boolean
  sandbox_allow_network?: boolean
  sandbox_require_approval?: boolean
  default_execution_mode?: AssistantExecutionMode
  sandbox_configured?: boolean
  sandbox_image?: string
  model_presets?: AssistantModelPreset[]
  updated_at: string | null
}

export type AssistantSandboxStatus = {
  configured: boolean
  docker_url: string
  image: string
  reachable: boolean
  docker_version: string
  image_ready: boolean | null
  active_containers: number
  max_containers: number
  memory_mb: number
  cpu_cores: number
  idle_ttl_seconds: number
  error: string
  allow_sandbox: boolean
  sandbox_allow_network: boolean
  sandbox_require_approval: boolean
  has_permission: boolean
  ready: boolean
}

export type AssistantModelOption = {
  id: number
  name: string
  provider: string
  source?: string
  status: string
  has_credential: boolean
  models: string[]
}

export const api = {
  assistantSettings: () => request<AssistantSettings>('/api/admin/assistant/settings'),
  saveAssistantSettings: (payload: Partial<AssistantSettings>) =>
    request<AssistantSettings>('/api/admin/assistant/settings', {
      method: 'PUT',
      body: JSON.stringify(payload),
    }),
  assistantModels: () => request<{ items: AssistantModelOption[] }>('/api/admin/assistant/models'),
  assistantPresets: () => request<{ items: AssistantModelPreset[] }>('/api/admin/assistant/presets'),
  assistantSandboxStatus: () => request<AssistantSandboxStatus>('/api/admin/assistant/sandbox/status'),
  resetAssistantSandbox: (id: string) =>
    request<{ conversation_id: string; reset: boolean; was_running: boolean }>(
      `/api/admin/assistant/conversations/${id}/sandbox/reset`,
      { method: 'POST' },
    ),
  updateAssistantSandboxLifecycle: (
    id: string,
    payload: { extend_seconds?: number; ttl_seconds?: number },
  ) =>
    request<{ conversation_id: string } & AssistantSandboxLifecycle>(
      `/api/admin/assistant/conversations/${id}/sandbox`,
      {
        method: 'PATCH',
        body: JSON.stringify(payload),
      },
    ),
  stopAssistantSandbox: (id: string) =>
    request<{ conversation_id: string; stopped: boolean; was_running: boolean }>(
      `/api/admin/assistant/conversations/${id}/sandbox`,
      { method: 'DELETE' },
    ),
  assistantConversationFiles: (id: string) =>
    request<AssistantConversationFiles>(`/api/admin/assistant/conversations/${id}/files`),
  exportAssistantSandboxFile: (id: string, payload: { path: string; filename?: string }) =>
    request<{
      attachment_id: string
      filename: string
      content_type: string
      size_bytes: number
      size_label: string
      download_url: string
      force_download_url: string
      sandbox_path: string
    }>(`/api/admin/assistant/conversations/${id}/sandbox/export`, {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  assistantConversations: () =>
    request<{ items: AssistantConversationSummary[] }>('/api/admin/assistant/conversations'),
  assistantSuggestions: () =>
    request<{ items: AssistantSuggestion[]; source: string }>('/api/admin/assistant/suggestions'),
  assistantConversation: (id: string) =>
    request<AssistantConversation>(`/api/admin/assistant/conversations/${id}`),
  createAssistantConversation: (payload: { title?: string; execution_mode?: AssistantExecutionMode } = {}) =>
    request<AssistantConversationSummary & { execution_mode?: AssistantExecutionMode }>('/api/admin/assistant/conversations', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  updateAssistantConversation: (
    id: string,
    payload: {
      title?: string
      preset_id?: string
      override_account_id?: number | null
      override_model?: string
      execution_mode?: AssistantExecutionMode
      enabled_skills?: string[]
    },
  ) =>
    request<{
      id: string
      title: string
      override_account_id: number | null
      override_model: string
      execution_mode?: AssistantExecutionMode
      enabled_skills?: string[]
    }>(
      `/api/admin/assistant/conversations/${id}`,
      {
        method: 'PATCH',
        body: JSON.stringify(payload),
      },
    ),
  compactAssistantConversation: (id: string) =>
    request<{
      compacted: boolean
      reason: string
      compacted_messages: number
      context: AssistantContextStats
    }>(`/api/admin/assistant/conversations/${id}/compact`, { method: 'POST' }),
  deleteAssistantConversation: (id: string) =>
    request<void>(`/api/admin/assistant/conversations/${id}`, { method: 'DELETE' }),
  cancelAssistantRun: (id: string) =>
    request<{ conversation_id: string; cancelled: boolean }>(
      `/api/admin/assistant/conversations/${id}/cancel`,
      { method: 'POST' },
    ),
  uploadAssistantAttachment: async (file: File, conversationId?: string | null) => {
    const form = new FormData()
    form.append('file', file)
    if (conversationId) form.append('conversation_id', conversationId)
    return request<AssistantAttachment>('/api/admin/assistant/attachments', {
      method: 'POST',
      body: form,
    })
  },
  deleteAssistantAttachment: (id: string) =>
    request<void>(`/api/admin/assistant/attachments/${id}`, { method: 'DELETE' }),
  login: (username: string, password: string) =>
    request<{ token: string; username: string; home_path?: string | null }>('/api/admin/login', {
      method: 'POST',
      body: JSON.stringify({ username, password }),
    }),
  me: () => request<Me>('/api/admin/me'),
  navTabs: () => request<NavTabs>('/api/admin/me/nav-tabs'),
  saveNavTabs: (paths: string[]) =>
    request<NavTabs>('/api/admin/me/nav-tabs', { method: 'PUT', body: JSON.stringify({ paths }) }),
  resetNavTabs: () => request<NavTabs>('/api/admin/me/nav-tabs', { method: 'DELETE' }),
  preferences: () => request<Preferences>('/api/admin/me/preferences'),
  savePreferences: (payload: Partial<Preferences>) =>
    request<Preferences>('/api/admin/me/preferences', { method: 'PUT', body: JSON.stringify(payload) }),
  saveDefaultNavTabs: (paths: string[]) =>
    request<NavTabs>('/api/admin/settings/nav-tabs', { method: 'PUT', body: JSON.stringify({ paths }) }),
  updateMe: (payload: { current_password: string; username?: string; password?: string }) =>
    request<{ token: string; username: string }>('/api/admin/me', {
      method: 'PATCH',
      body: JSON.stringify(payload),
    }),
  oidcConfig: () => request<OidcConfig>('/api/auth/oidc/config'),
  oidcExchange: () => request<OidcLoginResult>('/api/auth/oidc/exchange', { method: 'POST' }),
  oidcBindPending: () => request<OidcBindPending>('/api/auth/oidc/bind/pending'),
  oidcBind: (username: string, password: string) =>
    request<OidcLoginResult>('/api/auth/oidc/bind', {
      method: 'POST',
      body: JSON.stringify({ username, password }),
    }),
  oidcBindCancel: () => request<{ ok: boolean }>('/api/auth/oidc/bind/cancel', { method: 'POST' }),
  oidcLogout: () => request<{ ok: boolean; logout_url: string | null }>('/api/auth/oidc/logout', { method: 'POST' }),
  myOidcBinding: () => request<OidcBindingStatus>('/api/admin/me/oidc'),
  unbindMyOidc: () =>
    request<{ token: string; username: string; home_path?: string | null }>('/api/admin/me/oidc', {
      method: 'DELETE',
    }),
  roles: () => request<RoleSummary[]>('/api/admin/roles'),
  createRole: (payload: { name: string; permissions: string[] }) =>
    request<RoleSummary>('/api/admin/roles', { method: 'POST', body: JSON.stringify(payload) }),
  updateRole: (roleId: number, payload: { name?: string; permissions?: string[] }) =>
    request<RoleSummary>(`/api/admin/roles/${roleId}`, { method: 'PATCH', body: JSON.stringify(payload) }),
  deleteRole: (roleId: number) => request<void>(`/api/admin/roles/${roleId}`, { method: 'DELETE' }),
  permissionCatalog: () => request<PermissionCatalogResource[]>('/api/admin/permission-catalog'),
  users: () => request<AdminUser[]>('/api/admin/users'),
  createUser: (payload: { username: string; password: string; role_id: number; is_enabled?: boolean }) =>
    request<AdminUser>('/api/admin/users', { method: 'POST', body: JSON.stringify(payload) }),
  updateUser: (userId: number, payload: { username?: string; role_id?: number; is_enabled?: boolean }) =>
    request<AdminUser>(`/api/admin/users/${userId}`, { method: 'PATCH', body: JSON.stringify(payload) }),
  resetUserPassword: (userId: number, password: string) =>
    request<AdminUser>(`/api/admin/users/${userId}/password`, {
      method: 'POST',
      body: JSON.stringify({ password }),
    }),
  setUserStatus: (userId: number, enabled: boolean) =>
    request<AdminUser>(`/api/admin/users/${userId}/status`, {
      method: 'POST',
      body: JSON.stringify({ enabled }),
    }),
  deleteUser: (userId: number) => request<void>(`/api/admin/users/${userId}`, { method: 'DELETE' }),
  securityOverview: (days: number) => request<SecurityOverview>(`/api/admin/security/overview?days=${days}`),
  securityEvents: (params: SecurityEventQuery) => {
    const search = new URLSearchParams()
    if (params.group) search.set('group', params.group)
    if (params.event_type) search.set('event_type', params.event_type)
    if (params.severity) search.set('severity', params.severity)
    if (params.source) search.set('source', params.source)
    if (params.ip) search.set('ip', params.ip)
    if (params.q) search.set('q', params.q)
    if (params.tags?.length) {
      for (const tag of params.tags) search.append('tags', tag)
    }
    search.set('page', String(params.page ?? 1))
    search.set('page_size', String(params.page_size ?? 20))
    return request<SecurityEventList>(`/api/admin/security/events?${search.toString()}`)
  },
  securityEvent: (id: number) => request<SecurityEventDetail>(`/api/admin/security/events/${id}`),
  securitySettings: () => request<SecuritySettings>('/api/admin/security/settings'),
  updateSecuritySettings: (payload: SecuritySettings) =>
    request<SecuritySettings>('/api/admin/security/settings', {
      method: 'PUT',
      body: JSON.stringify(payload),
    }),
  dashboard: () => request<Dashboard>('/api/admin/dashboard'),
  dashboardStats: (days: number, refresh = false) =>
    request<DashboardStats>(`/api/admin/dashboard/stats?days=${days}${refresh ? '&refresh=1' : ''}`),
  agents: () => request<{ items: GatewayAgent[]; total: number }>('/api/admin/agents'),
  agent: (agentId: string) => request<GatewayAgent>(`/api/admin/agents/${encodeURIComponent(agentId)}`),
  refreshAgentRouteModels: (agentId: string, routeId: string) =>
    request<{ ok: boolean; models: ModelCaps[]; message?: string; source?: string }>(
      `/api/admin/agents/${encodeURIComponent(agentId)}/routes/${encodeURIComponent(routeId)}/models`,
      { method: 'POST' },
    ),
  providers: () => request<Provider[]>('/api/admin/providers'),
  accounts: () => request<Account[]>('/api/admin/accounts'),
  keyAccounts: () => request<Account[]>('/api/admin/accounts?include_agent=true'),
  account: (id: number, reveal = false) =>
    request<Account>(`/api/admin/accounts/${id}${reveal ? '?reveal=1' : ''}`),
  createAccount: (payload: Record<string, unknown>) =>
    request<Account>('/api/admin/accounts', { method: 'POST', body: JSON.stringify(payload) }),
  updateAccount: (id: number, payload: Record<string, unknown>) =>
    request<Account>(`/api/admin/accounts/${id}`, { method: 'PATCH', body: JSON.stringify(payload) }),
  deleteAccount: (id: number) => request<{ ok: boolean }>(`/api/admin/accounts/${id}`, { method: 'DELETE' }),
  accountUsage: (id: number) => request<AccountUsage>(`/api/admin/accounts/${id}/usage`),
  usageSources: (accountId: number) =>
    request<UsageSource[]>(`/api/admin/accounts/${accountId}/usage-sources`),
  createUsageSource: (accountId: number, name: string) =>
    request<UsageSourceCreated>(`/api/admin/accounts/${accountId}/usage-sources`, {
      method: 'POST',
      body: JSON.stringify({ name }),
    }),
  updateUsageSource: (accountId: number, sourceId: number, payload: { name?: string; enabled?: boolean }) =>
    request<UsageSource>(`/api/admin/accounts/${accountId}/usage-sources/${sourceId}`, {
      method: 'PATCH',
      body: JSON.stringify(payload),
    }),
  deleteUsageSource: (accountId: number, sourceId: number) =>
    request<{ ok: boolean }>(`/api/admin/accounts/${accountId}/usage-sources/${sourceId}`, {
      method: 'DELETE',
    }),
  usageSummary: (accountId: number, days = 30) =>
    request<UsageSummary>(`/api/admin/accounts/${accountId}/usage-summary?days=${days}`),
  exportAccounts: (password: string) =>
    request<Record<string, unknown>>('/api/admin/accounts/export', {
      method: 'POST',
      body: JSON.stringify({ password }),
    }),
  importAccounts: (password: string, payload: Record<string, unknown>) =>
    request<{ created: number; skipped: number }>('/api/admin/accounts/import', {
      method: 'POST',
      body: JSON.stringify({ password, payload }),
    }),
  probe: (id: number) => request<{ ok: boolean; latency_ms: number; message: string }>(`/api/admin/accounts/${id}/probe`, { method: 'POST' }),
  quota: (id: number) => request<AccountQuota>(`/api/admin/accounts/${id}/quota`, { method: 'POST' }),
  reorderPinnedAccounts: (accountIds: number[]) =>
    request<{ ok: boolean }>('/api/admin/accounts/pinned-order', {
      method: 'PUT',
      body: JSON.stringify({ account_ids: accountIds }),
    }),
  models: (id: number) =>
    request<{ ok: boolean; models: ModelCaps[]; message?: string; source?: string }>(`/api/admin/accounts/${id}/models`, {
      method: 'POST',
    }),
  addAccountModel: (id: number, modelId: string) =>
    request<{ created: boolean; model: ModelCaps }>(`/api/admin/accounts/${id}/models/custom`, {
      method: 'POST',
      body: JSON.stringify({ id: modelId }),
    }),
  removeAccountModel: (id: number, modelId: string) =>
    request<{ removed: boolean; id: string }>(`/api/admin/accounts/${id}/models/custom/${encodeURIComponent(modelId)}`, {
      method: 'DELETE',
    }),
  updateAccountModel: (id: number, modelId: string, payload: Record<string, unknown>) =>
    request<ModelCaps>(`/api/admin/accounts/${id}/models/${encodeURIComponent(modelId)}`, {
      method: 'PATCH',
      body: JSON.stringify(payload),
    }),
  oauthStart: (id: number) =>
    request<{
      authorize_url: string
      needs_paste: boolean
      flow: 'xai' | 'google'
      provider: string
      provider_label: string
    }>(`/api/admin/accounts/${id}/oauth/start`),
  completeOauth: (payload: { account_id?: number; callback_url?: string; code?: string; state?: string }) =>
    request<{ ok: boolean }>('/api/admin/oauth/callback', { method: 'POST', body: JSON.stringify(payload) }),
  keys: (sort: ApiKeySort = 'last_used') => request<ApiKeyItem[]>(`/api/admin/keys?sort=${sort}`),
  keyUsage: () => request<{ items: KeyUsageItem[] }>('/api/admin/keys/usage'),
  createKey: (payload: {
    name: string
    account_ids: number[]
    rpm_limit?: number
    concurrency_limit?: number
    log_content_enabled?: boolean
  }) =>
    request<ApiKeyItem>('/api/admin/keys', { method: 'POST', body: JSON.stringify(payload) }),
  key: (id: number) => request<ApiKeyItem>(`/api/admin/keys/${id}`),
  benchmark: (payload: { account_id: number; model: string; prompt: string; max_tokens: number }) =>
    request<BenchmarkResult>('/api/admin/benchmark', { method: 'POST', body: JSON.stringify(payload) }),
  saveBenchmarkRun: (payload: {
    prompt: string
    max_tokens: number
    group_id?: number
    results: BenchmarkResult[]
  }) => request<BenchmarkRun>('/api/admin/benchmark/history', { method: 'POST', body: JSON.stringify(payload) }),
  benchmarkHistory: (page = 1, pageSize = 20, groupId?: number, includeResults = false) => {
    const params = new URLSearchParams({ page: String(page), page_size: String(pageSize) })
    if (groupId) params.set('group_id', String(groupId))
    if (includeResults) params.set('include_results', 'true')
    return request<BenchmarkHistory>(`/api/admin/benchmark/history?${params.toString()}`)
  },
  benchmarkRun: (id: number) => request<BenchmarkRun>(`/api/admin/benchmark/history/${id}`),
  benchmarkLeaderboard: () =>
    request<{ items: BenchmarkLeaderboardItem[] }>('/api/admin/benchmark/leaderboard'),
  benchmarkGroups: () => request<{ items: BenchmarkGroup[] }>('/api/admin/benchmark/groups'),
  createBenchmarkGroup: (payload: { name: string; targets: BenchmarkGroupTarget[] }) =>
    request<BenchmarkGroup>('/api/admin/benchmark/groups', { method: 'POST', body: JSON.stringify(payload) }),
  updateBenchmarkGroup: (id: number, payload: { name?: string; targets?: BenchmarkGroupTarget[] }) =>
    request<BenchmarkGroup>(`/api/admin/benchmark/groups/${id}`, { method: 'PATCH', body: JSON.stringify(payload) }),
  deleteBenchmarkGroup: (id: number) =>
    request<{ removed: boolean }>(`/api/admin/benchmark/groups/${id}`, { method: 'DELETE' }),
  exportBenchmarkHistory: async () => {
    const headers = webHeaders()
    const response = await fetch('/api/admin/benchmark/history/export', { headers })
    if (!response.ok) throw new ApiError(response.status, '导出测速结果失败')
    return response.blob()
  },
  exportBenchmarkLeaderboard: async () => {
    const headers = webHeaders()
    const response = await fetch('/api/admin/benchmark/leaderboard/export', { headers })
    if (!response.ok) throw new ApiError(response.status, '导出排行榜失败')
    return response.blob()
  },
  ccSwitch: (id: number) =>
    request<{
      display_name: string
      models: string[]
      model_caps?: ModelCaps[]
      targets: CcSwitchTarget[]
      vscode: Record<string, unknown>
    }>(`/api/admin/keys/${id}/cc-switch`),
  ccSwitchBuild: (
    id: number,
    payload: { app: string; model?: string; haiku_model?: string; sonnet_model?: string; opus_model?: string },
  ) => request<{ url: string }>(`/api/admin/keys/${id}/cc-switch`, { method: 'POST', body: JSON.stringify(payload) }),
  updateKey: (id: number, payload: Record<string, unknown>) =>
    request<ApiKeyItem>(`/api/admin/keys/${id}`, { method: 'PATCH', body: JSON.stringify(payload) }),
  deleteKey: (id: number) => request<{ ok: boolean }>(`/api/admin/keys/${id}`, { method: 'DELETE' }),
  keyAliases: (id: number) =>
    request<AliasListResponse>(`/api/admin/keys/${id}/aliases`),
  keyAliasSave: (id: number, payload: { alias: string; model: string }) =>
    request<AliasListResponse>(`/api/admin/keys/${id}/aliases`, {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  keyAliasRename: (id: number, payload: { old_alias: string; new_alias: string }) =>
    request<AliasListResponse>(`/api/admin/keys/${id}/aliases/rename`, {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  keyAliasDelete: (id: number, alias: string) =>
    request<AliasListResponse>(
      `/api/admin/keys/${id}/aliases/${encodeURIComponent(alias)}`,
      { method: 'DELETE' },
    ),
  logs: (query: Record<string, string | number | undefined> = {}) => {
    const params = new URLSearchParams()
    Object.entries(query).forEach(([key, value]) => {
      if (value !== undefined && value !== '') params.set(key, String(value))
    })
    const suffix = params.toString() ? `?${params}` : ''
    return request<{ items: LogItem[]; total: number; page: number; page_size: number }>(`/api/admin/logs${suffix}`)
  },
  log: (id: number, includeBodies = false) =>
    request<LogItem>(`/api/admin/logs/${id}?include_bodies=${includeBodies ? 'true' : 'false'}`),
  logMessages: (
    id: number,
    page: number,
    pageSize = 50,
    range?: { fromSeq?: number; toSeq?: number; detail?: boolean },
  ) => {
    const params = new URLSearchParams({ page: String(page), page_size: String(pageSize) })
    if (range?.fromSeq != null && Number.isFinite(range.fromSeq)) params.set('from_seq', String(range.fromSeq))
    if (range?.toSeq != null && Number.isFinite(range.toSeq)) params.set('to_seq', String(range.toSeq))
    if (range?.detail) params.set('detail', 'true')
    return request<{
      items: LogMessageItem[]
      total: number
      page: number
      page_size: number
    }>(`/api/admin/logs/${id}/messages?${params}`)
  },
  logMessage: (id: number, seq: number) => request<LogMessageDetail>(`/api/admin/logs/${id}/messages/${seq}`),
  logReasoning: (id: number, callId: string) =>
    request<LogReasoningDetail>(`/api/admin/logs/${id}/reasoning/${encodeURIComponent(callId)}`),
  logExport: (id: number) => request<LogExportPayload>(`/api/admin/logs/${id}/export`),
  logTurns: (id: number) => request<{ items: LogTurn[] }>(`/api/admin/logs/${id}/turns`),
  shareLookup: (apiKey: string) =>
    request<ShareLookup>('/api/share/lookup', { method: 'POST', body: JSON.stringify({ api_key: apiKey }) }),
  shareCcSwitch: (payload: {
    api_key: string
    app: string
    model?: string
    haiku_model?: string
    sonnet_model?: string
    opus_model?: string
  }) => request<{ url: string }>('/api/share/cc-switch', { method: 'POST', body: JSON.stringify(payload) }),
  shareAliasSave: (payload: { api_key: string; alias: string; model: string }) =>
    request<{ aliases: ShareAlias[] }>('/api/share/aliases/save', { method: 'POST', body: JSON.stringify(payload) }),
  shareAliasRename: (payload: { api_key: string; old_alias: string; new_alias: string }) =>
    request<{ aliases: ShareAlias[] }>('/api/share/aliases/rename', { method: 'POST', body: JSON.stringify(payload) }),
  shareAliasDelete: (payload: { api_key: string; alias: string }) =>
    request<{ aliases: ShareAlias[] }>('/api/share/aliases/delete', { method: 'POST', body: JSON.stringify(payload) }),
  skills: (query: { q?: string; category?: string } = {}) => {
    const params = new URLSearchParams()
    if (query.q) params.set('q', query.q)
    if (query.category) params.set('category', query.category)
    const suffix = params.toString() ? `?${params}` : ''
    // 走 /list，避开浏览器把 GET /api/admin/skills 缓存成 HTML 的问题。
    return request<SkillList>(`/api/admin/skills/list${suffix}`)
  },
  desktopTools: () => request<DesktopTool[]>('/api/admin/tools'),
  createDesktopTool: (payload: { tool_id: string; platform: string; name: string; description?: string; icon?: string; script: string }) =>
    request<DesktopTool>('/api/admin/tools', { method: 'POST', body: JSON.stringify(payload) }),
  updateDesktopTool: (id: number, payload: { name?: string; description?: string; icon?: string; platform?: string }) =>
    request<DesktopTool>(`/api/admin/tools/${id}`, { method: 'PATCH', body: JSON.stringify(payload) }),
  deleteDesktopTool: (id: number) => request<void>(`/api/admin/tools/${id}`, { method: 'DELETE' }),
  desktopToolScript: (id: number) => request<{ script: string }>(`/api/admin/tools/${id}/script`),
  saveDesktopToolScript: (id: number, content: string) => {
    const body = new FormData()
    body.set('content', content)
    return request<{ ok: boolean; script: string }>(`/api/admin/tools/${id}/script`, { method: 'POST', body })
  },
  preDownloadTool: (id: number) => request<DesktopTool>(`/api/admin/tools/${id}/pre-download`, { method: 'POST' }),
  stopDownloadTool: (id: number) => request<DesktopTool>(`/api/admin/tools/${id}/stop`, { method: 'POST' }),
  desktopToolRuns: (id: number) => request<DesktopToolRun[]>(`/api/admin/tools/${id}/runs`),
  desktopToolRun: (toolId: number, runId: number) => request<DesktopToolRunDetail>(`/api/admin/tools/${toolId}/runs/${runId}`),
  downloadDesktopTool: (id: number) =>
    request<{ url: string }>(`/api/admin/tools/${id}/download-url`, { method: 'POST' }),
  skill: (id: number) => request<SkillDetail>(`/api/admin/skills/${id}`),
  analyzeSkill: (id: number) => request<SkillAnalysis>(`/api/admin/skills/${id}/analysis`, { method: 'POST' }),
  updateSkill: (id: number, payload: { name?: string; description?: string; category?: string }) =>
    request<SkillItem>(`/api/admin/skills/${id}`, { method: 'PATCH', body: JSON.stringify(payload) }),
  deleteSkill: (id: number) => request<{ ok: boolean }>(`/api/admin/skills/${id}`, { method: 'DELETE' }),
  skillCategories: () => request<{ items: SkillCategoryItem[] }>('/api/admin/skills/categories'),
  createSkillCategory: (payload: { name: string; keywords?: string[] }) =>
    request<SkillCategoryItem>('/api/admin/skills/categories', { method: 'POST', body: JSON.stringify(payload) }),
  updateSkillCategory: (id: number, payload: { name?: string; keywords?: string[]; sort_order?: number }) =>
    request<SkillCategoryItem>(`/api/admin/skills/categories/${id}`, { method: 'PATCH', body: JSON.stringify(payload) }),
  deleteSkillCategory: (id: number) => request<{ ok: boolean }>(`/api/admin/skills/categories/${id}`, { method: 'DELETE' }),
  skillClassificationSettings: () => request<SkillClassificationSettings>('/api/admin/skills/classification-settings'),
  updateSkillClassificationSettings: (payload: {
    account_id: number | null
    model: string | null
    enabled: boolean
    report_account_id: number | null
    report_model: string | null
    report_enabled: boolean
  }) => request<SkillClassificationSettings>('/api/admin/skills/classification-settings', {
    method: 'PUT',
    body: JSON.stringify(payload),
  }),
  uploadSkills: async (files: File[], category = '自动识别') => {
    const body = new FormData()
    body.append('category', category)
    files.forEach((file) => {
      const relative = (file as File & { webkitRelativePath?: string }).webkitRelativePath
      body.append('files', file, relative || file.name)
    })
    const headers = webHeaders()
    const response = await fetch('/api/admin/skills/upload', { method: 'POST', headers, body })
    if (response.status === 401) {
      clearToken()
      if (!window.location.pathname.startsWith('/login')) window.location.href = '/login'
    }
    if (!response.ok) {
      let message = `请求失败 (${response.status})`
      try {
        const payload = await response.json()
        message = payload.detail || payload.message || message
      } catch {
        /* ignore */
      }
      throw new ApiError(response.status, typeof message === 'string' ? message : JSON.stringify(message))
    }
    return response.json() as Promise<SkillUploadResult>
  },
  replaceSkill: async (id: number, files: File[], category = '自动识别') => {
    const body = new FormData()
    body.append('category', category)
    files.forEach((file) => {
      const relative = (file as File & { webkitRelativePath?: string }).webkitRelativePath
      body.append('files', file, relative || file.name)
    })
    const headers = webHeaders()
    const response = await fetch(`/api/admin/skills/${id}/replace`, { method: 'POST', headers, body })
    if (!response.ok) {
      let message = `请求失败 (${response.status})`
      try {
        const payload = await response.json()
        message = payload.detail || payload.message || message
      } catch { /* ignore */ }
      throw new ApiError(response.status, typeof message === 'string' ? message : JSON.stringify(message))
    }
    return response.json() as Promise<SkillItem>
  },
  bulkUpdateSkills: async (files: File[], category = '自动识别') => {
    const body = new FormData()
    body.append('category', category)
    files.forEach((file) => {
      const relative = (file as File & { webkitRelativePath?: string }).webkitRelativePath
      body.append('files', file, relative || file.name)
    })
    const headers = webHeaders()
    const response = await fetch('/api/admin/skills/bulk-update', { method: 'POST', headers, body })
    if (!response.ok) {
      let message = `请求失败 (${response.status})`
      try {
        const payload = await response.json()
        message = payload.detail || payload.message || message
      } catch { /* ignore */ }
      throw new ApiError(response.status, typeof message === 'string' ? message : JSON.stringify(message))
    }
    return response.json() as Promise<SkillUploadResult>
  },
  downloadSkill: async (id: number) => {
    const headers = webHeaders()
    const response = await fetch(`/api/admin/skills/${id}/download`, { headers })
    if (!response.ok) throw new ApiError(response.status, '下载 Skill 失败')
    return response.blob()
  },
  skillDownloadUrl: (id: number) =>
    request<{ url: string; expiresInSeconds: number }>(`/api/admin/skills/${id}/download-url`, { method: 'POST' }),
  skillUploadUrl: () =>
    request<{ url: string; expiresInSeconds: number }>('/api/admin/skills/upload-url', { method: 'POST' }),
  listSkillBundles: (q = '') => {
    const query = q.trim() ? `?q=${encodeURIComponent(q.trim())}` : ''
    return request<{ items: SkillBundleItem[]; total: number }>(`/api/admin/skill-bundles${query}`)
  },
  createSkillBundle: (payload: { name: string; description?: string }) =>
    request<SkillBundleItem>('/api/admin/skill-bundles', { method: 'POST', body: JSON.stringify(payload) }),
  getSkillBundle: (id: number) => request<SkillBundleDetail>(`/api/admin/skill-bundles/${id}`),
  updateSkillBundle: (id: number, payload: { name?: string; description?: string }) =>
    request<SkillBundleItem>(`/api/admin/skill-bundles/${id}`, { method: 'PATCH', body: JSON.stringify(payload) }),
  deleteSkillBundle: (id: number) => request<{ ok: boolean }>(`/api/admin/skill-bundles/${id}`, { method: 'DELETE' }),
  addSkillBundleMembers: (id: number, skillIds: number[]) =>
    request<{
      added: number
      skipped: { skill_id: number; reason: string }[]
      members: SkillBundleMember[]
    }>(`/api/admin/skill-bundles/${id}/members`, {
      method: 'POST',
      body: JSON.stringify({ skill_ids: skillIds }),
    }),
  removeSkillBundleMember: (id: number, skillId: number) =>
    request<{ ok: boolean }>(`/api/admin/skill-bundles/${id}/members/${skillId}`, { method: 'DELETE' }),
  downloadSkillBundle: async (id: number) => {
    const headers = webHeaders()
    const response = await fetch(`/api/admin/skill-bundles/${id}/download`, { headers })
    if (!response.ok) {
      let message = '下载组合包失败'
      try {
        const payload = await response.json()
        message = payload.detail || payload.message || message
      } catch {
        /* ignore */
      }
      throw new ApiError(response.status, typeof message === 'string' ? message : JSON.stringify(message))
    }
    return response.blob()
  },
  skillBundleDownloadUrl: (id: number) =>
    request<{ url: string; expiresInSeconds: number }>(`/api/admin/skill-bundles/${id}/download-url`, {
      method: 'POST',
    }),
  downloadSkillFile: async (id: number, path: string) => {
    const headers = webHeaders()
    const response = await fetch(`/api/admin/skills/${id}/files/${path.split('/').map(encodeURIComponent).join('/')}`, {
      headers,
    })
    if (!response.ok) throw new ApiError(response.status, '下载文件失败')
    return response.blob()
  },
  leaderboard: () => request<Leaderboard>('/api/admin/leaderboard'),
  publicLeaderboard: () => request<Leaderboard>('/api/share/leaderboard'),
  jobs: (refresh = false) => request<JobList>(`/api/admin/jobs${refresh ? '?refresh=1' : ''}`),
  runJob: (id: string) => request<JobList>(`/api/admin/jobs/${id}/run`, { method: 'POST' }),
  updateJob: (id: string, payload: Record<string, number>) =>
    request<JobList>(`/api/admin/jobs/${id}`, { method: 'PATCH', body: JSON.stringify(payload) }),

  // ---- 语音输入（手机 → 电脑）----
  voiceRooms: () => request<{ items: VoiceRoomSummary[]; total: number }>('/api/admin/voice/rooms'),
  voiceRoom: (roomId: string) => request<VoiceRoom>(`/api/admin/voice/rooms/${encodeURIComponent(roomId)}`),
  createVoiceRoom: (payload: VoiceRoomInput) =>
    request<VoiceRoom>('/api/admin/voice/rooms', { method: 'POST', body: JSON.stringify(payload) }),
  updateVoiceRoom: (roomId: string, payload: Partial<VoiceRoomInput> & { clearPin?: boolean; status?: string }) =>
    request<VoiceRoom>(`/api/admin/voice/rooms/${encodeURIComponent(roomId)}`, {
      method: 'PATCH',
      body: JSON.stringify(payload),
    }),
  deleteVoiceRoom: (roomId: string) =>
    request<{ ok: boolean }>(`/api/admin/voice/rooms/${encodeURIComponent(roomId)}`, { method: 'DELETE' }),
  rotateVoiceCode: (roomId: string) =>
    request<VoiceRoom>(`/api/admin/voice/rooms/${encodeURIComponent(roomId)}/rotate-code`, { method: 'POST' }),
  issueVoiceToken: (roomId: string, role = 'desktop', days = 30) =>
    request<VoiceTokenResponse>(
      `/api/admin/voice/rooms/${encodeURIComponent(roomId)}/token?role=${role}&days=${days}`,
      { method: 'POST' },
    ),
  voiceLive: (roomId: string) =>
    request<VoiceLive>(`/api/admin/voice/rooms/${encodeURIComponent(roomId)}/live`),
  voiceSessions: (roomId: string, query: Record<string, string | number | undefined> = {}) => {
    const params = new URLSearchParams()
    Object.entries(query).forEach(([key, value]) => {
      if (value !== undefined && value !== '') params.set(key, String(value))
    })
    const suffix = params.toString() ? `?${params}` : ''
    return request<VoiceSessionList>(`/api/admin/voice/rooms/${encodeURIComponent(roomId)}/sessions${suffix}`)
  },
  voiceSegments: (roomId: string, query: Record<string, string | number | undefined> = {}) => {
    const params = new URLSearchParams()
    Object.entries(query).forEach(([key, value]) => {
      if (value !== undefined && value !== '') params.set(key, String(value))
    })
    const suffix = params.toString() ? `?${params}` : ''
    return request<VoiceSegmentList>(`/api/admin/voice/rooms/${encodeURIComponent(roomId)}/segments${suffix}`)
  },
  voiceEvents: (roomId: string, query: Record<string, string | number | undefined> = {}) => {
    const params = new URLSearchParams()
    Object.entries(query).forEach(([key, value]) => {
      if (value !== undefined && value !== '') params.set(key, String(value))
    })
    const suffix = params.toString() ? `?${params}` : ''
    return request<VoiceEventList>(`/api/admin/voice/rooms/${encodeURIComponent(roomId)}/events${suffix}`)
  },
  voicePolishAccounts: () => request<{ items: VoicePolishAccount[]; total: number }>('/api/admin/voice/polish-accounts'),
  testVoicePolish: (payload: { text: string; accountId?: number | null; model?: string | null; mode?: string; roomId?: string }) =>
    request<VoicePolishTestResult>('/api/admin/voice/test-polish', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  // ---- 手机端公开接口（不带管理员令牌）----
  voiceLookup: (code: string) =>
    request<{ roomId: string; name: string; requirePin: boolean }>(
      `/api/voice/rooms/lookup?code=${encodeURIComponent(code)}`,
    ),
  voiceJoin: (roomId: string, payload: { code?: string; pin?: string; clientUid: string; name: string }) =>
    request<VoiceJoinResponse>(`/api/voice/rooms/${encodeURIComponent(roomId)}/join`, {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  // ---- MCP 广场 ----
  mcpCatalog: (scope: 'plaza' | 'all' = 'all') =>
    request<{ items: McpCatalogItem[] }>(`/api/admin/mcp/catalog?scope=${scope}`),
  pexafySettings: () => request<{ configured: boolean }>('/api/admin/mcp/pexafy/settings'),
  savePexafySettings: (api_key: string | null) => request<{ configured: boolean }>('/api/admin/mcp/pexafy/settings', { method: 'PUT', body: JSON.stringify({ api_key }) }),
  pexafyUsage: () => request<{ data: { period: string; requests: { used: number; limit: number; remaining: number } } }>('/api/admin/mcp/pexafy/usage'),
  deepseekWebSettings: () => request<{ account_id: number | null; accounts: { id: number; name: string; available: boolean }[] }>('/api/admin/mcp/deepseek-web/settings'),
  saveDeepseekWebSettings: (account_id: number | null) => request<{ account_id: number | null }>(
    '/api/admin/mcp/deepseek-web/settings', { method: 'PUT', body: JSON.stringify({ account_id }) },
  ),
  externalMcpServices: () => request<{ items: ExternalMcpService[] }>('/api/admin/mcp/external-services'),
  externalMcpHeartbeats: (id: string, period: '1h' | '24h') => request<ExternalMcpHeartbeatHistory>(`/api/admin/mcp/external-services/${id}/heartbeats?period=${period}`),
  externalMcpCreate: (name: string) => request<{ id: string; name: string }>('/api/admin/mcp/external-services', { method: 'POST', body: JSON.stringify({ name }) }),
  externalMcpRename: (id: string, name: string) => request(`/api/admin/mcp/external-services/${id}`, { method: 'PATCH', body: JSON.stringify({ name }) }),
  externalMcpSetAssistant: (id: string, allow_assistant: boolean) =>
    request<{ id: string; name: string; allow_assistant: boolean }>(`/api/admin/mcp/external-services/${id}`, {
      method: 'PATCH',
      body: JSON.stringify({ allow_assistant }),
    }),
  externalMcpDelete: (id: string) => request(`/api/admin/mcp/external-services/${id}`, { method: 'DELETE' }),
  externalMcpRemove: (id: string) => request(`/api/admin/mcp/external-services/${id}/registration`, { method: 'DELETE' }),
  externalMcpApprove: (id: string, revision: string) => request(`/api/admin/mcp/external-services/${id}/manifest/approve`, { method: 'POST', body: JSON.stringify({ revision }) }),
  externalMcpCredentials: (id: string) => request<{ items: ExternalMcpCredential[] }>(`/api/admin/mcp/external-services/${id}/credentials`),
  externalMcpIssue: (id: string, name: string, days: number | null, replaces_id?: string) => request<ExternalMcpCredential & { token: string }>(
    `/api/admin/mcp/external-services/${id}/credentials`, { method: 'POST', body: JSON.stringify({ name, days, replaces_id }) },
  ),
  externalMcpRenew: (id: string, credential: string, days: number | null) => request(
    `/api/admin/mcp/external-services/${id}/credentials/${credential}/renew`, { method: 'POST', body: JSON.stringify({ days }) },
  ),
  externalMcpRevoke: (id: string, credential: string) => request(
    `/api/admin/mcp/external-services/${id}/credentials/${credential}`, { method: 'DELETE' },
  ),
  referenceList: (kind: ReferenceKind, query: ReferenceQuery = {}) => {
    const params = new URLSearchParams()
    Object.entries(query).forEach(([key, value]) => {
      if (value === undefined || value === '') return
      if (typeof value === 'boolean' && !value) return
      params.set(key, String(value))
    })
    const suffix = params.toString() ? `?${params}` : ''
    return request<ReferenceList>(`/api/admin/mcp/${kind}s${suffix}`)
  },
  referenceMeta: (kind: ReferenceKind, query: { include_adult?: boolean } = {}) => {
    const params = new URLSearchParams()
    if (query.include_adult) params.set('include_adult', 'true')
    const suffix = params.toString() ? `?${params}` : ''
    return request<ReferenceMeta>(`/api/admin/mcp/${kind}s/meta${suffix}`)
  },
  referenceCreate: (
    kind: ReferenceKind,
    payload: { file: File; title: string; group?: string; category?: string; detail?: string; tags?: string; prompt?: string; adult?: boolean },
  ) => {
    const form = new FormData()
    form.set('file', payload.file)
    form.set('title', payload.title)
    form.set('group', payload.group ?? '')
    form.set('category', payload.category ?? '')
    form.set('detail', payload.detail ?? '')
    form.set('tags', payload.tags ?? '')
    form.set('prompt', payload.prompt ?? '')
    form.set('adult', payload.adult ? 'true' : 'false')
    return request<{ item: ReferenceItem }>(`/api/admin/mcp/${kind}s`, { method: 'POST', body: form })
  },
  referenceDelete: (kind: ReferenceKind, id: string) =>
    request<void>(`/api/admin/mcp/${kind}s/${encodeURIComponent(id)}`, { method: 'DELETE' }),
  referenceRefresh: (kind: ReferenceKind, query: { include_adult?: boolean } = {}) => {
    const params = new URLSearchParams()
    if (query.include_adult) params.set('include_adult', 'true')
    const suffix = params.toString() ? `?${params}` : ''
    return request<ReferenceMeta>(`/api/admin/mcp/${kind}s/refresh${suffix}`, { method: 'POST' })
  },
  docparseJobs: (query: { status?: string; q?: string } = {}) => {
    const params = new URLSearchParams()
    if (query.status) params.set('status', query.status)
    if (query.q) params.set('q', query.q)
    const suffix = params.toString() ? `?${params}` : ''
    return request<DocParseJobList>(`/api/admin/mcp/docparse/jobs${suffix}`)
  },
  createDocParseJob: (file: File, onProgress?: (percent: number) => void) =>
    uploadDocParse(file, onProgress),
  docparseJob: (id: string) => request<DocParseJob>(`/api/admin/mcp/docparse/jobs/${encodeURIComponent(id)}`),
  retryDocParseJob: (id: string) =>
    request<DocParseJob>(`/api/admin/mcp/docparse/jobs/${encodeURIComponent(id)}/retry`, { method: 'POST' }),
  cancelDocParseJob: (id: string) =>
    request<DocParseJob>(`/api/admin/mcp/docparse/jobs/${encodeURIComponent(id)}/cancel`, { method: 'POST' }),
  deleteDocParseJob: (id: string) =>
    request<void>(`/api/admin/mcp/docparse/jobs/${encodeURIComponent(id)}`, { method: 'DELETE' }),
  ingestDocParseJob: (id: string, kbId: string) => {
    const form = new FormData()
    form.set('kb_id', kbId)
    return request<DocParseJob>(`/api/admin/mcp/docparse/jobs/${encodeURIComponent(id)}/ingest`, {
      method: 'POST',
      body: form,
    })
  },
  mcpSites: (query: { q?: string; status?: string } = {}) => {
    const params = new URLSearchParams()
    if (query.q) params.set('q', query.q)
    if (query.status) params.set('status', query.status)
    const suffix = params.toString() ? `?${params}` : ''
    return request<McpSiteList>(`/api/admin/mcp/sites${suffix}`)
  },
  mcpSite: (siteId: string) => request<McpSite>(`/api/admin/mcp/sites/${encodeURIComponent(siteId)}`),
  mcpSiteVersion: (siteId: string, versionId: string) =>
    request<McpSiteVersion>(
      `/api/admin/mcp/sites/${encodeURIComponent(siteId)}/versions/${encodeURIComponent(versionId)}`,
    ),
  createMcpSite: (
    file: File,
    fields: { slug?: string; name?: string; entry?: string; activate?: boolean } = {},
    onProgress?: (percent: number) => void,
  ) => uploadSite('/api/admin/mcp/sites', file, fields, onProgress),
  createMcpSiteVersion: (
    siteId: string,
    file: File,
    fields: { entry?: string; activate?: boolean } = {},
    onProgress?: (percent: number) => void,
  ) =>
    uploadSite(`/api/admin/mcp/sites/${encodeURIComponent(siteId)}/versions`, file, fields, onProgress),
  updateMcpSite: (
    siteId: string,
    payload: {
      name?: string
      description?: string
      slug?: string
      access_mode?: string
      entry_file?: string
      spa_fallback?: boolean
      status?: string
    },
  ) => request<McpSite>(`/api/admin/mcp/sites/${encodeURIComponent(siteId)}`, { method: 'PATCH', body: JSON.stringify(payload) }),
  deleteMcpSite: (siteId: string) =>
    request<void>(`/api/admin/mcp/sites/${encodeURIComponent(siteId)}`, { method: 'DELETE' }),
  activateMcpSiteVersion: (siteId: string, versionId: string) =>
    request<McpSite>(
      `/api/admin/mcp/sites/${encodeURIComponent(siteId)}/versions/${encodeURIComponent(versionId)}/activate`,
      { method: 'POST' },
    ),
  retryMcpSiteVersion: (siteId: string, versionId: string) =>
    request<McpSiteVersion>(
      `/api/admin/mcp/sites/${encodeURIComponent(siteId)}/versions/${encodeURIComponent(versionId)}/retry`,
      { method: 'POST' },
    ),
  deleteMcpSiteVersion: (siteId: string, versionId: string) =>
    request<void>(
      `/api/admin/mcp/sites/${encodeURIComponent(siteId)}/versions/${encodeURIComponent(versionId)}`,
      { method: 'DELETE' },
    ),
  generateMcpSiteToken: (siteId: string) =>
    request<{ token: string; url: string; site: McpSite }>(
      `/api/admin/mcp/sites/${encodeURIComponent(siteId)}/token`,
      { method: 'POST' },
    ),
  revealMcpSiteToken: (siteId: string) =>
    request<{ token: string | null; url: string; site: McpSite }>(
      `/api/admin/mcp/sites/${encodeURIComponent(siteId)}/token`,
    ),
  mcpDouyinJobs: (query: { q?: string; status?: string } = {}) => {
    const params = new URLSearchParams()
    if (query.q) params.set('q', query.q)
    if (query.status) params.set('status', query.status)
    const suffix = params.toString() ? `?${params}` : ''
    return request<DouyinJobList>(`/api/admin/mcp/douyin/jobs${suffix}`)
  },
  createMcpDouyinJob: (payload: { url?: string; share_text?: string; rehost?: boolean }) =>
    request<DouyinJob>('/api/admin/mcp/douyin/jobs', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  mcpDouyinJob: (id: string) =>
    request<DouyinJob>(`/api/admin/mcp/douyin/jobs/${encodeURIComponent(id)}`),
  retryMcpDouyinJob: (id: string) =>
    request<DouyinJob>(`/api/admin/mcp/douyin/jobs/${encodeURIComponent(id)}/retry`, {
      method: 'POST',
    }),
  deleteMcpDouyinJob: (id: string) =>
    request<void>(`/api/admin/mcp/douyin/jobs/${encodeURIComponent(id)}`, { method: 'DELETE' }),
  shareMcpDouyinMedia: (jobId: string, mediaId: string, expiresInSeconds?: number) =>
    request<DouyinShareToken>(
      `/api/admin/mcp/douyin/jobs/${encodeURIComponent(jobId)}/media/${encodeURIComponent(mediaId)}/share`,
      {
        method: 'POST',
        body: JSON.stringify(
          expiresInSeconds === undefined ? {} : { expires_in_seconds: expiresInSeconds },
        ),
      },
    ),
  mcpDouyinProvider: () => request<DouyinProviderStatus>('/api/admin/mcp/douyin/provider'),
  saveMcpDouyinProvider: (payload: { base_url?: string; api_key?: string }) =>
    request<DouyinProviderStatus>('/api/admin/mcp/douyin/provider', {
      method: 'PUT',
      body: JSON.stringify(payload),
    }),
  clearMcpDouyinProvider: () =>
    request<DouyinProviderStatus>('/api/admin/mcp/douyin/provider', { method: 'DELETE' }),
  tikhubStatus: () => request<TikHubStatus>('/api/admin/integrations/tikhub'),
  saveTikhub: (payload: { base_url?: string; api_key?: string }) =>
    request<TikHubStatus>('/api/admin/integrations/tikhub', {
      method: 'PUT',
      body: JSON.stringify(payload),
    }),
  clearTikhub: () =>
    request<TikHubStatus>('/api/admin/integrations/tikhub', { method: 'DELETE' }),
  douyinShareMeta: (token: string) =>
    request<DouyinShareMeta>(`/v1/douyin/share?token=${encodeURIComponent(token)}`),
  mcpDiagrams: (query: { q?: string; status?: string } = {}) => {
    const params = new URLSearchParams()
    if (query.q) params.set('q', query.q)
    if (query.status) params.set('status', query.status)
    const suffix = params.toString() ? `?${params}` : ''
    return request<McpSiteList>(`/api/admin/mcp/diagrams${suffix}`)
  },
  mcpDiagram: (siteId: string) =>
    request<McpSite>(`/api/admin/mcp/diagrams/${encodeURIComponent(siteId)}`),
  mcpDiagramSource: (siteId: string, versionNo?: number) => {
    const suffix = versionNo ? `?version_no=${versionNo}` : ''
    return request<McpDiagramSource>(
      `/api/admin/mcp/diagrams/${encodeURIComponent(siteId)}/source${suffix}`,
    )
  },
  createMcpDiagram: (payload: {
    type: string
    source: unknown
    slug?: string
    name?: string
    quality?: string
    activate?: boolean
  }) =>
    request<McpSiteDeployResult>('/api/admin/mcp/diagrams', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  updateMcpDiagram: (
    siteId: string,
    payload: {
      name?: string
      description?: string
      slug?: string
      access_mode?: string
      entry_file?: string
      status?: string
    },
  ) =>
    request<McpSite>(`/api/admin/mcp/diagrams/${encodeURIComponent(siteId)}`, {
      method: 'PATCH',
      body: JSON.stringify(payload),
    }),
  deleteMcpDiagram: (siteId: string) =>
    request<void>(`/api/admin/mcp/diagrams/${encodeURIComponent(siteId)}`, { method: 'DELETE' }),
  rollbackMcpDiagram: (siteId: string, versionNo: number) =>
    request<McpSite>(`/api/admin/mcp/diagrams/${encodeURIComponent(siteId)}/rollback`, {
      method: 'POST',
      body: JSON.stringify({ version_no: versionNo }),
    }),
  activateMcpDiagramVersion: (siteId: string, versionId: string) =>
    request<McpSite>(`/api/admin/mcp/diagrams/${encodeURIComponent(siteId)}/rollback`, {
      method: 'POST',
      body: JSON.stringify({ version_id: versionId }),
    }),
  generateMcpDiagramToken: (siteId: string) =>
    request<{ token: string; url: string; site: McpSite }>(
      `/api/admin/mcp/diagrams/${encodeURIComponent(siteId)}/token`,
      { method: 'POST' },
    ),
  revealMcpDiagramToken: (siteId: string) =>
    request<{ token: string | null; url: string; site: McpSite }>(
      `/api/admin/mcp/diagrams/${encodeURIComponent(siteId)}/token`,
    ),
  mcpKeys: () => request<McpKeyItem[]>('/api/admin/mcp/keys'),
  mcpKeyUsage: () =>
    request<{ items: KeyUsageItem[] }>('/api/admin/mcp/keys/usage'),
  revealMcpKey: (id: number) =>
    request<{ id: number; name: string; key: string }>(`/api/admin/mcp/keys/${id}/reveal`),
  mcpKeyIntegration: (id: number) =>
    request<McpKeyIntegration>(`/api/admin/mcp/keys/${id}/integration`),
  createMcpKey: (payload: { name: string; capability_ids: string[]; rpm_limit?: number; concurrency_limit?: number }) =>
    request<McpKeyItem>('/api/admin/mcp/keys', { method: 'POST', body: JSON.stringify(payload) }),
  updateMcpKey: (id: number, payload: { name?: string; status?: string; rpm_limit?: number; concurrency_limit?: number }) =>
    request<McpKeyItem>(`/api/admin/mcp/keys/${id}`, { method: 'PATCH', body: JSON.stringify(payload) }),
  updateMcpKeyCapabilities: (id: number, capability_ids: string[]) =>
    request<McpKeyItem>(`/api/admin/mcp/keys/${id}/capabilities`, {
      method: 'PUT',
      body: JSON.stringify({ capability_ids }),
    }),
  updateMcpKeyCapabilityConfig: (id: number, capabilityId: string, config: Record<string, unknown>) =>
    request<McpKeyItem>(`/api/admin/mcp/keys/${id}/capabilities/${encodeURIComponent(capabilityId)}/config`, {
      method: 'PUT',
      body: JSON.stringify({ config }),
    }),
  deleteMcpKey: (id: number) => request<void>(`/api/admin/mcp/keys/${id}`, { method: 'DELETE' }),
  mcpKnowledgeBases: () => request<McpKnowledgeBase[]>('/api/admin/mcp/knowledge/bases'),
  mcpKnowledgeEmbeddingAccounts: () =>
    request<McpKnowledgeEmbeddingAccount[]>('/api/admin/mcp/knowledge/embedding-accounts'),
  createMcpKnowledgeBase: (payload: {
    name: string
    description?: string
    scope?: string
    embedding_account_id?: number | null
    embedding_model?: string | null
    embedding_dimensions?: number | null
    allowed_mcp_key_ids?: number[]
  }) => request<McpKnowledgeBase>('/api/admin/mcp/knowledge/bases', { method: 'POST', body: JSON.stringify(payload) }),
  updateMcpKnowledgeBase: (
    kbId: string,
    payload: {
      name?: string
      description?: string
      scope?: string
      embedding_account_id?: number | null
      embedding_model?: string | null
      embedding_dimensions?: number | null
      allowed_mcp_key_ids?: number[]
    },
  ) =>
    request<McpKnowledgeBase>(`/api/admin/mcp/knowledge/bases/${encodeURIComponent(kbId)}`, {
      method: 'PATCH',
      body: JSON.stringify(payload),
    }),
  reindexMcpKnowledgeBase: (kbId: string, onlyStale: boolean) =>
    request<{ created: number }>(`/api/admin/mcp/knowledge/bases/${encodeURIComponent(kbId)}/reindex`, {
      method: 'POST',
      body: JSON.stringify({ only_stale: onlyStale }),
    }),
  deleteMcpKnowledgeBase: (kbId: string) =>
    request<void>(`/api/admin/mcp/knowledge/bases/${encodeURIComponent(kbId)}`, { method: 'DELETE' }),
  mcpKnowledgeDocuments: (kbId: string) =>
    request<McpKnowledgeDocument[]>(`/api/admin/mcp/knowledge/bases/${encodeURIComponent(kbId)}/documents`),
  createMcpKnowledgeDocument: (kbId: string, payload: { text: string; source_name?: string }) =>
    request<McpKnowledgeDocument>(`/api/admin/mcp/knowledge/bases/${encodeURIComponent(kbId)}/documents`, {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  deleteMcpKnowledgeDocument: (kbId: string, docId: string) =>
    request<void>(
      `/api/admin/mcp/knowledge/bases/${encodeURIComponent(kbId)}/documents/${encodeURIComponent(docId)}`,
      { method: 'DELETE' },
    ),
  reembedMcpKnowledgeDocument: (kbId: string, docId: string) =>
    request<McpKnowledgeDocument>(
      `/api/admin/mcp/knowledge/bases/${encodeURIComponent(kbId)}/documents/${encodeURIComponent(docId)}/reembed`,
      { method: 'POST' },
    ),

  // ---- 知识库采集任务 ----
  mcpKnowledgeJobs: (query: {
    status?: string
    kb_id?: string
    kind?: string
    q?: string
    limit?: number
    offset?: number
  } = {}) => {
    const params = new URLSearchParams()
    Object.entries(query).forEach(([key, value]) => {
      if (value !== undefined && value !== '') params.set(key, String(value))
    })
    const suffix = params.toString() ? `?${params}` : ''
    return request<McpKnowledgeJobList>(`/api/admin/mcp/knowledge/jobs${suffix}`)
  },
  mcpKnowledgeJob: (id: number) => request<McpKnowledgeJob>(`/api/admin/mcp/knowledge/jobs/${id}`),
  createMcpKnowledgeJobText: (payload: { kb_id: string; text: string; source_name?: string }) =>
    request<McpKnowledgeJob>('/api/admin/mcp/knowledge/jobs', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  createMcpKnowledgeJobFile: (kbId: string, file: File) => {
    const form = new FormData()
    form.set('kb_id', kbId)
    form.set('file', file)
    return request<McpKnowledgeJob>('/api/admin/mcp/knowledge/jobs/upload', { method: 'POST', body: form })
  },
  createMcpKnowledgeJobFiles: (kbId: string, files: File[]) => {
    const form = new FormData()
    form.set('kb_id', kbId)
    form.set(
      'relative_paths',
      JSON.stringify(
        files.map((file) => (file as File & { webkitRelativePath?: string }).webkitRelativePath || file.name),
      ),
    )
    files.forEach((file) => form.append('files', file, file.name))
    return request<McpKnowledgeBatchUpload>('/api/admin/mcp/knowledge/jobs/upload-batch', {
      method: 'POST',
      body: form,
    })
  },
  createMcpKnowledgeReembedJob: (payload: { kb_id: string; document_id: string }) =>
    request<McpKnowledgeJob>('/api/admin/mcp/knowledge/jobs/reembed', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  retryMcpKnowledgeJob: (id: number) =>
    request<McpKnowledgeJob>(`/api/admin/mcp/knowledge/jobs/${id}/retry`, { method: 'POST' }),
  cancelMcpKnowledgeJob: (id: number) =>
    request<McpKnowledgeJob>(`/api/admin/mcp/knowledge/jobs/${id}/cancel`, { method: 'POST' }),
  deleteMcpKnowledgeJob: (id: number) =>
    request<void>(`/api/admin/mcp/knowledge/jobs/${id}`, { method: 'DELETE' }),
  searchMcpKnowledge: (kbId: string, payload: { query: string; mode?: string; top_k?: number }) =>
    request<McpKnowledgeSearchResult>(`/api/admin/mcp/knowledge/bases/${encodeURIComponent(kbId)}/search`, {
      method: 'POST',
      body: JSON.stringify({ kb_id: kbId, ...payload }),
    }),
  mcpKeysForScope: () => request<McpKeyItem[]>('/api/admin/mcp/keys'),
  mcpCalls: (
    query: {
      limit?: number
      offset?: number
      capability_id?: string
      mcp_key_id?: number
      success?: boolean
      q?: string
    } = {},
  ) => {
    const params = new URLSearchParams()
    Object.entries(query).forEach(([key, value]) => {
      if (value !== undefined && value !== '') params.set(key, String(value))
    })
    const suffix = params.toString() ? `?${params}` : ''
    return request<McpCallLogList>(`/api/admin/mcp/calls${suffix}`)
  },
  mcpCall: (id: number) => request<McpCallLogDetail>(`/api/admin/mcp/calls/${id}`),
  mcpCallStats: (query: { days?: number; refresh?: boolean } = {}) => {
    const params = new URLSearchParams()
    if (query.days !== undefined) params.set('days', String(query.days))
    if (query.refresh) params.set('refresh', '1')
    const suffix = params.toString() ? `?${params}` : ''
    return request<McpCallStats>(`/api/admin/mcp/calls/summary${suffix}`)
  },

  // ---- 资讯上报历史 ----
  infoReports: (query: { limit?: number; offset?: number; q?: string } = {}) => {
    const params = new URLSearchParams()
    Object.entries(query).forEach(([key, value]) => {
      if (value !== undefined && value !== '') params.set(key, String(value))
    })
    const suffix = params.toString() ? `?${params}` : ''
    return request<InfoReportList>(`/api/admin/mcp/info-reports${suffix}`)
  },

  // ---- 资讯收集（独立功能，非 MCP 能力）----
  infoSources: () => request<InfoSourceList>('/api/admin/info/sources'),
  infoSourcePreview: (raw: string, kind = 'telegram') =>
    request<InfoSourcePreview>('/api/admin/info/sources/preview', {
      method: 'POST',
      body: JSON.stringify({ raw, kind }),
    }),
  infoSourceCreate: (payload: {
    raw: string
    kind?: string
    title?: string
    poll_interval_seconds?: number
    enabled?: boolean
  }) =>
    request<InfoSource>('/api/admin/info/sources', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  infoSourceUpdate: (
    id: string,
    payload: { title?: string; poll_interval_seconds?: number; enabled?: boolean },
  ) =>
    request<InfoSource>(`/api/admin/info/sources/${encodeURIComponent(id)}`, {
      method: 'PATCH',
      body: JSON.stringify(payload),
    }),
  infoSourceDelete: (id: string, purgeItems = false) =>
    request<void>(
      `/api/admin/info/sources/${encodeURIComponent(id)}${purgeItems ? '?purge_items=true' : ''}`,
      { method: 'DELETE' },
    ),
  infoSourceCollect: (id: string) =>
    request<InfoCollectResult>(`/api/admin/info/sources/${encodeURIComponent(id)}/collect`, {
      method: 'POST',
    }),
  infoSourcesBatchInterval: (payload: { ids?: string[]; poll_interval_seconds: number }) =>
    request<{ updated: number }>('/api/admin/info/sources/batch-interval', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  infoSourcesCollectBatch: (payload: { ids?: string[]; kinds?: string[] }) =>
    request<InfoCollectBatchResult>('/api/admin/info/sources/collect-batch', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  infoSaveArticle: (url: string) =>
    request<{ id: string; source_id: string }>('/api/admin/info/articles', {
      method: 'POST',
      body: JSON.stringify({ url }),
    }),
  infoItems: (query: InfoItemQuery = {}) => {
    const params = new URLSearchParams()
    Object.entries(query).forEach(([key, value]) => {
      if (value !== undefined && value !== null && value !== '') params.set(key, String(value))
    })
    const suffix = params.toString() ? `?${params}` : ''
    return request<InfoItemList>(`/api/admin/info/items${suffix}`)
  },
  infoItem: (id: string) => request<InfoItemDetail>(`/api/admin/info/items/${encodeURIComponent(id)}`),
  publicInfoItems: (query: InfoItemQuery = {}) => {
    const params = new URLSearchParams()
    Object.entries(query).forEach(([key, value]) => {
      if (value !== undefined && value !== null && value !== '') params.set(key, String(value))
    })
    const suffix = params.toString() ? `?${params}` : ''
    return request<InfoItemList>(`/api/public/info/items${suffix}`)
  },
  publicInfoItem: (id: string) =>
    request<InfoItemDetail>(`/api/public/info/items/${encodeURIComponent(id)}`),
  publicInfoStats: () =>
    request<{ item_count: number; featured_count: number }>('/api/public/info/stats'),
  publicGate: (scope: PublicGateScope) =>
    request<InfoPublicGateStatus>(`/api/public/access/${scope}/gate`),
  publicGateUnlock: (scope: PublicGateScope, password: string) =>
    request<{ ok: boolean; required: boolean; expires_in?: number; watermark?: { code: string } }>(
      `/api/public/access/${scope}/unlock`,
      {
        method: 'POST',
        body: JSON.stringify({ password }),
      },
    ),
  publicGateLock: (scope: PublicGateScope) =>
    request<{ ok: boolean }>(`/api/public/access/${scope}/lock`, { method: 'POST' }),
  adminPublicGate: (scope: PublicGateScope) =>
    request<InfoPublicGate>(`/api/admin/public-gate?scope=${scope}`),
  adminPublicGateUpdate: (
    scope: PublicGateScope,
    payload: { enabled?: boolean; password?: string; clear_password?: boolean },
  ) =>
    request<InfoPublicGate>(`/api/admin/public-gate?scope=${scope}`, {
      method: 'PUT',
      body: JSON.stringify(payload),
    }),
  adminPublicSessions: (scope: PublicGateScope, query: { code?: string; limit?: number } = {}) => {
    const params = new URLSearchParams({ scope })
    Object.entries(query).forEach(([key, value]) => {
      if (value !== undefined && value !== null && value !== '') params.set(key, String(value))
    })
    return request<{ sessions: InfoPublicSession[] }>(`/api/admin/public-gate/sessions?${params}`)
  },
  infoItemFavorite: (id: string, favorite: boolean) =>
    request<InfoItem>(`/api/admin/info/items/${encodeURIComponent(id)}/favorite`, {
      method: 'POST',
      body: JSON.stringify({ favorite }),
    }),
  infoItemHidden: (id: string, hidden: boolean) =>
    request<InfoItem>(`/api/admin/info/items/${encodeURIComponent(id)}/hidden`, {
      method: 'POST',
      body: JSON.stringify({ hidden }),
    }),
  infoItemFeatured: (id: string, featured: boolean) =>
    request<InfoItem>(`/api/admin/info/items/${encodeURIComponent(id)}/featured`, {
      method: 'POST',
      body: JSON.stringify({ featured }),
    }),
  infoItemAiSkip: (id: string) =>
    request<InfoItem>(`/api/admin/info/items/${encodeURIComponent(id)}/ai-skip`, {
      method: 'POST',
    }),
  infoItemsAiSkip: (ids: string[]) =>
    request<{ count: number }>('/api/admin/info/ai/skip', {
      method: 'POST',
      body: JSON.stringify({ ids }),
    }),
  infoItemDelete: (id: string) =>
    request<void>(`/api/admin/info/items/${encodeURIComponent(id)}`, { method: 'DELETE' }),
  infoItemsDelete: (ids: string[]) =>
    request<{ deleted: number }>('/api/admin/info/items/delete', {
      method: 'POST',
      body: JSON.stringify({ ids }),
    }),
  infoAiSettings: () => request<InfoAiSettings>('/api/admin/info/ai/settings'),
  infoAiSettingsUpdate: (payload: Partial<InfoAiSettings>) =>
    request<InfoAiSettings>('/api/admin/info/ai/settings', {
      method: 'PUT',
      body: JSON.stringify(payload),
    }),
  infoAiRescore: (payload: { scope?: string; ids?: string[] } = {}) =>
    request<{ count: number }>('/api/admin/info/ai/rescore', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  infoStats: () => request<InfoStats>('/api/admin/info/stats'),
  generationSettings: () => request<GenerationSettings>('/api/admin/generation/settings'),
  generationSettingsUpdate: (payload: {
    providers?: Array<{
      provider: string
      base_url?: string
      api_key?: string
      extra_models?: string
      enabled?: boolean
    }>
    default_image_model?: string
    default_video_model?: string
    prompt_optimize_enabled?: boolean
    prompt_optimize_account_id?: number | null
    prompt_optimize_model?: string
  }) =>
    request<GenerationSettings>('/api/admin/generation/settings', {
      method: 'PUT',
      body: JSON.stringify(payload),
    }),
  generationOptimizePrompt: (payload: {
    prompt: string
    duration_seconds?: number | string
    image_count: number
    mode?: string
  }) =>
    request<{ prompt: string; mode: string; model: string }>('/api/admin/generation/prompt-optimize', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  generationClearKey: (provider: string) =>
    request<GenerationSettings>(`/api/admin/generation/providers/${encodeURIComponent(provider)}/key`, {
      method: 'POST',
    }),
  generationTasks: (query: { kind?: string; status?: string; page?: number; page_size?: number } = {}) => {
    const params = new URLSearchParams()
    if (query.kind) params.set('kind', query.kind)
    if (query.status) params.set('status', query.status)
    params.set('page', String(query.page ?? 1))
    params.set('page_size', String(query.page_size ?? 24))
    return request<GenerationTaskList>(`/api/admin/generation/tasks?${params.toString()}`)
  },
  generationTask: (id: string) =>
    request<GenerationTask>(`/api/admin/generation/tasks/${encodeURIComponent(id)}`),
  generationCreate: (payload: {
    kind: string
    model: string
    // 供应商：模型名可能重名，交给后端时带上归属
    provider?: string
    prompt: string
    params: Record<string, unknown>
    input_asset_ids: string[]
  }) =>
    request<GenerationTask>('/api/admin/generation/tasks', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  generationDelete: (id: string) =>
    request<void>(`/api/admin/generation/tasks/${encodeURIComponent(id)}`, { method: 'DELETE' }),
  generationRetry: (id: string) =>
    request<GenerationTask>(`/api/admin/generation/tasks/${encodeURIComponent(id)}/retry`, { method: 'POST' }),
  generationUpload: (file: File) => {
    const form = new FormData()
    form.set('file', file)
    return request<GenerationAsset>('/api/admin/generation/uploads', { method: 'POST', body: form })
  },
  generationCloneUploads: (assetIds: string[]) =>
    request<{ items: GenerationAsset[] }>('/api/admin/generation/uploads/clone', {
      method: 'POST',
      body: JSON.stringify({ asset_ids: assetIds }),
    }),
  generationDeleteUpload: (assetId: string) =>
    request<void>(`/api/admin/generation/uploads/${encodeURIComponent(assetId)}`, { method: 'DELETE' }),
}

export type DocParseJob = {
  job_id: string
  source_name: string
  source_ext: string
  source_size: number
  status: string
  stage: string
  percent: number
  message: string
  warnings: string[]
  error_message: string | null
  markdown_bytes: number
  page_count: number
  ingest_job_id: number | null
  download_ready: boolean
  markdown?: string
  truncated?: boolean
  created_at: string | null
  finished_at: string | null
}

export type DocParseJobList = {
  items: DocParseJob[]
  total: number
  counts?: Record<string, number>
}

function uploadDocParse(file: File, onProgress?: (percent: number) => void): Promise<DocParseJob> {
  const form = new FormData()
  form.set('file', file)
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest()
    xhr.open('POST', '/api/admin/mcp/docparse/jobs')
    const token = getToken()
    if (token) xhr.setRequestHeader('Authorization', `Bearer ${token}`)
    xhr.setRequestHeader('X-GW-Client', 'web')
    xhr.upload.onprogress = (event) => {
      if (!onProgress || !event.lengthComputable) return
      onProgress(Math.min(99, Math.round((event.loaded / event.total) * 100)))
    }
    xhr.onload = () => {
      if (xhr.status === 401) {
        clearToken()
        if (!window.location.pathname.startsWith('/login')) window.location.href = '/login'
      }
      if (xhr.status < 200 || xhr.status >= 300) {
        let message = `请求失败 (${xhr.status})`
        try {
          const body = JSON.parse(xhr.responseText)
          const detail = body.detail
          message =
            (detail && detail.error && detail.error.message) ||
            (typeof detail === 'string' ? detail : '') ||
            body.message ||
            message
        } catch {
          /* ignore */
        }
        reject(new ApiError(xhr.status, message))
        return
      }
      onProgress?.(100)
      resolve(JSON.parse(xhr.responseText) as DocParseJob)
    }
    xhr.onerror = () => reject(new ApiError(0, '上传失败'))
    xhr.send(form)
  })
}

export type McpSiteVersion = {
  id: string
  site_id: string
  version_no: number
  status: string
  stage: string
  percent: number
  message: string
  content_hash: string | null
  reused_version_id: string | null
  entry_file: string
  file_count: number
  total_bytes: number
  source_name: string
  diagram_type: string | null
  quality: string | null
  error_message: string | null
  created_by: string
  is_current: boolean
  purged: boolean
  created_at: string | null
  started_at: string | null
  finished_at: string | null
}

export type McpSite = {
  id: string
  slug: string
  name: string
  description: string
  access_mode: string
  has_token: boolean
  status: string
  entry_file: string
  spa_fallback: boolean
  origin: string
  current_version_id: string | null
  current_version_no: number | null
  preview_url: string
  total_bytes: number
  created_by: string
  mcp_key_id: number | null
  created_at: string | null
  updated_at: string | null
  versions?: McpSiteVersion[]
}

export type McpSiteList = { items: McpSite[]; total: number }

export type McpSiteDeployResult = { site: McpSite; version: McpSiteVersion; preview_url: string }

export type DouyinMedia = {
  id: string
  index_no: number
  kind: string
  status: string
  content_type: string
  size_bytes: number
  width: number | null
  height: number | null
  duration_ms: number
  original_url: string
  filename: string
  download_url: string | null
  absolute_download_url: string | null
  token: string | null
  error_message: string | null
  purged: boolean
}

export type DouyinJob = {
  id: string
  status: string
  stage: string
  percent: number
  message: string
  extractor: string
  kind: string
  aweme_id: string | null
  title: string
  author_name: string
  author_id: string
  cover_url: string
  duration_ms: number
  rehost: boolean
  media_count: number
  success_count: number
  total_bytes: number
  downloaded_bytes: number
  expected_bytes: number
  source_url: string
  error_message: string | null
  created_by: string
  mcp_key_id: number | null
  created_at: string | null
  started_at: string | null
  finished_at: string | null
  media?: DouyinMedia[]
}

export type DouyinJobList = { items: DouyinJob[]; total: number }

export type DouyinShareMeta = {
  id: string
  kind: string
  title: string
  cover_url: string
  filename: string
  content_type: string
  size_bytes: number
  download_url: string
}

export type DouyinShareToken = {
  id: string
  token: string
  expires_in_seconds: number
  expires_at: number
  download_url: string
  absolute_download_url: string
}

export type DouyinProviderStatus = {
  base_url: string
  configured: boolean
  has_key: boolean
  source: string
  updated_at: string | null
}

export type TikHubStatus = {
  base_url: string
  configured: boolean
  has_key: boolean
  source: string
  shared_with_douyin: boolean
  updated_at: string | null
}

export type McpDiagramSource = {
  slug: string
  version_no: number
  type: string
  quality: string
  source: unknown
}

function uploadSite(
  path: string,
  file: File,
  fields: { slug?: string; name?: string; entry?: string; activate?: boolean },
  onProgress?: (percent: number) => void,
): Promise<McpSiteDeployResult> {
  const form = new FormData()
  form.set('file', file)
  if (fields.slug) form.set('slug', fields.slug)
  if (fields.name) form.set('name', fields.name)
  if (fields.entry) form.set('entry', fields.entry)
  if (fields.activate === false) form.set('activate', 'false')
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest()
    xhr.open('POST', path)
    const token = getToken()
    if (token) xhr.setRequestHeader('Authorization', `Bearer ${token}`)
    xhr.setRequestHeader('X-GW-Client', 'web')
    xhr.upload.onprogress = (event) => {
      if (!onProgress || !event.lengthComputable) return
      onProgress(Math.min(99, Math.round((event.loaded / event.total) * 100)))
    }
    xhr.onload = () => {
      if (xhr.status === 401) {
        clearToken()
        if (!window.location.pathname.startsWith('/login')) window.location.href = '/login'
      }
      if (xhr.status < 200 || xhr.status >= 300) {
        let message = `请求失败 (${xhr.status})`
        try {
          const body = JSON.parse(xhr.responseText)
          const detail = body.detail
          message =
            (detail && detail.error && detail.error.message) ||
            (typeof detail === 'string' ? detail : '') ||
            body.message ||
            message
        } catch {
          /* ignore */
        }
        reject(new ApiError(xhr.status, message))
        return
      }
      onProgress?.(100)
      resolve(JSON.parse(xhr.responseText) as McpSiteDeployResult)
    }
    xhr.onerror = () => reject(new ApiError(0, '上传失败'))
    xhr.send(form)
  })
}

export type McpKeyItem = {
  id: number
  name: string
  key_prefix: string
  status: string
  capability_ids: string[]
  capability_configs?: Record<string, Record<string, unknown>>
  rpm_limit: number
  concurrency_limit: number
  rpm_used?: number
  concurrency_used?: number
  created_at: string
  last_used_at: string | null
  key?: string | null
}

export type ExternalMcpHeartbeatHistory = {
  period: '1h' | '24h'
  start: number
  bucket_seconds: number
  observed_until: number
  counts: (number | null)[]
}

export type ExternalMcpService = {
  id: string
  name: string
  online: boolean
  online_instances: number
  allow_assistant?: boolean
  last_seen_at: string | null
  version: string | null
  pending_revision: string | null
  pending_manifest: Record<string, unknown> | null
}

export type ExternalMcpCredential = {
  id: string
  name: string
  prefix: string
  status: 'active' | 'expired' | 'revoked'
  expires_at: string | null
  created_at: string
  created_by: number
  last_used_at: string | null
}

export type McpCatalogItem = {
  source?: 'external'
  capability_id: string
  name: string
  description: string
  version: string
  category: string
  status: string
  admin_path: string
  permissions?: string[]
  icon: string
  input_schema: Record<string, unknown>
  tools: { name: string; description: string; operation: string; input_schema: Record<string, unknown>; returns?: string }[]
}

export type McpCapabilityIntegration = {
  rest_endpoints?: { method: string; path: string; summary?: string; content_type?: string; example_body?: Record<string, unknown> | null }[]
  notes?: string[]
}

export type ReferenceKind = 'portrait' | 'pose' | 'costume' | 'handdraw'

export type ReferenceItem = {
  id: string
  kind: ReferenceKind
  title: string
  group: string
  category: string
  detail: string
  tags: string[]
  keywords: string
  width: number
  height: number
  thumb_url: string
  image_url: string
  curated: boolean
  hot: boolean
  adult: boolean
  prompt: string
  source?: 'local' | 'upstream'
}

export type ReferenceQuery = {
  q?: string
  group?: string
  category?: string
  tag?: string
  detail?: string
  scope?: 'all' | 'featured' | 'curated' | 'hot'
  include_adult?: boolean
  limit?: number
  offset?: number
}

export type ReferenceLabels = { group: string; category: string; detail: string; tag: string }

export type ReferenceFacets = {
  groups: string[]
  categories: string[]
  details: string[]
  tags: string[]
}

export type ReferenceList = {
  kind: ReferenceKind
  name: string
  labels: ReferenceLabels
  items: ReferenceItem[]
  total: number
  hidden_adult: number
  limit: number
  offset: number
  facets: ReferenceFacets
  attribution: string
  source: string
  synced_at: string
  stale: boolean
}

export type ReferenceMeta = {
  kind: ReferenceKind
  name: string
  labels: ReferenceLabels
  total: number
  hidden_adult: number
  facets: ReferenceFacets
  attribution: string
  source: string
  synced_at: string
  stale: boolean
}

export type McpIntegrationCapability = {
  source?: 'external'
  capability_id: string
  name: string
  description: string
  version: string
  category: string
  status: string
  admin_path: string
  icon: string
  input_schema: Record<string, unknown>
  integration: McpCapabilityIntegration
  authorized: boolean
  tools: { name: string; description: string; operation: string; input_schema: Record<string, unknown>; returns?: string }[]
}

export type McpKeyIntegration = {
  origin: string
  mcp_url: string
  rest_base_url: string
  key: {
    id: number
    name: string
    key_prefix: string
    status: string
    capability_ids: string[]
  }
  capabilities: McpIntegrationCapability[]
}

export type McpKnowledgeBase = {
  id: string
  name: string
  description: string
  scope: string
  document_count: number
  chunk_count: number
  stale_document_count: number
  signature_mismatch: boolean
  embedding_account_id: number | null
  embedding_account_name: string | null
  embedding_model: string | null
  embedding_dimensions: number | null
  allowed_mcp_key_ids: number[]
  active_job_count: number
  last_job_status: string | null
  created_at: string
  updated_at: string
}

export type McpKnowledgeJob = {
  id: number
  kb_id: string
  kb_name: string | null
  kind: string
  source_name: string
  content_size: number
  chunk_count: number
  status: string
  stage: string
  percent: number
  message: string
  processed_chunks: number
  total_chunks: number
  attempts: number
  max_attempts: number
  document_id: string | null
  error_message: string | null
  created_at: string
  started_at: string | null
  finished_at: string | null
}

export type McpKnowledgeBatchUpload = {
  created: number
  job_ids: number[]
  skipped: { name: string; reason: string }[]
}

export type McpKnowledgeJobList = {
  items: McpKnowledgeJob[]
  total: number
  counts: Record<string, number>
}

export type McpKnowledgeEmbeddingAccount = {
  id: number
  name: string
  provider: string
  source: string
  available: boolean
  default_model: string | null
  models: string[]
}

export type McpKnowledgeDocument = {
  id: string
  kb_id: string
  source_name: string
  content_size: number
  chunk_count: number
  vector_status: string
  vector_error: string | null
  created_at: string
}

export type McpKnowledgeSearchResult = {
  kb_id: string | null
  kb_ids: string[]
  mode: string
  degraded: boolean
  degraded_reason: string | null
  hits: {
    chunk_id: string
    document_id: string
    kb_id: string
    text: string
    score: number
    source_name: string
  }[]
}

export type McpCallLogItem = {
  id: number
  created_at: string
  mcp_key_id: number | null
  mcp_key_name: string | null
  mcp_key_prefix: string | null
  capability_id: string
  operation: string
  success: boolean
  latency_ms: number
  error_message: string | null
  error_type: string | null
  transport: string | null
  http_status: number | null
  client_ip: string | null
  client_name: string | null
}

export type McpCallLogDetail = McpCallLogItem & {
  user_agent: string | null
  request_headers: string | null
  request_body: string | null
  response_body: string | null
}

export type McpCallLogList = {
  items: McpCallLogItem[]
  total: number
  limit: number
  offset: number
}

export type McpCallStatsBucket = {
  key: string
  label: string
  total: number
  success: number
  failed: number
  avg_latency_ms: number
  p95_latency_ms: number
  request_share: number
}

export type McpLatencyBucket = {
  key: string
  label: string
  total: number
  success: number
  failed: number
}

export type McpCallStats = {
  days: number
  total: number
  success: number
  failed: number
  success_rate: number
  avg_latency_ms: number
  p95_latency_ms: number
  latency_buckets: McpLatencyBucket[]
  slow_operations: McpCallStatsBucket[]
  failure_operations: McpCallStatsBucket[]
  daily: McpCallStatsBucket[]
  hourly: McpCallStatsBucket[]
}

export type InfoReportItem = {
  id: string
  title: string
  excerpt: string
  author_name: string
  kind: string
  status: string
  media_count: number
  is_featured: boolean
  is_hidden: boolean
  ai_status: string
  ai_label: string
  permalink: string
  created_at: string | null
}

export type InfoReportList = {
  items: InfoReportItem[]
  total: number
  limit: number
  offset: number
}

/** 语音 WebSocket 地址：dev 走 vite 代理，prod 同源。 */
export function voiceSocketUrl(path: string, token: string): string {
  const scheme = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
  return `${scheme}//${window.location.host}${path}?token=${encodeURIComponent(token)}`
}

export const VOICE_DESKTOP_WS_PATH = '/api/voice/desktop/connect'


export type BenchmarkResult = {
  ok: boolean
  account_id: number
  account_name: string
  provider: string
  model: string
  timeout?: boolean
  first_token_ms?: number
  total_ms?: number
  output_chars?: number
  estimated_output_tokens?: number
  output_tokens_per_second?: number
  preview?: string
  error?: string
}

export type BenchmarkRun = {
  id: number
  prompt: string
  max_tokens: number
  group_id?: number | null
  group_name?: string | null
  created_at: string
  result_count: number
  success_count: number
  results?: BenchmarkResult[]
}

export type BenchmarkGroupTarget = {
  account_id: number
  model: string
}

export type BenchmarkGroupMember = BenchmarkGroupTarget & {
  account_name: string
  provider: string
  available: boolean
  enabled: boolean
  reason: string
}

export type BenchmarkGroup = {
  id: number
  name: string
  created_at: string
  updated_at: string
  member_count: number
  available_count: number
  members: BenchmarkGroupMember[]
}

export type BenchmarkHistory = {
  items: BenchmarkRun[]
  total: number
  page: number
  page_size: number
}

export type BenchmarkLeaderboardItem = {
  rank: number
  account_id: number
  account_name: string
  provider: string
  model: string
  avg_speed: number | null
  best_speed: number | null
  samples: number
  avg_first_token_ms: number | null
  avg_total_ms: number | null
  last_tested_at: string | null
}

// ---------------- 语音输入 ----------------

export type VoicePolishMode = 'off' | 'error_fix' | 'rewrite'

export type VoiceRoom = {
  id: number
  roomId: string
  name: string
  status: string
  joinCode: string
  requirePin: boolean
  note: string | null
  asrProvider: string
  asrModel: string
  disfluencyRemoval: boolean
  maxRecordingSeconds: number
  polishMode: VoicePolishMode
  polishAccountId: number | null
  polishModel: string | null
  polishSystemPrompt: string | null
  polishTemperature: number
  logPartials: boolean
  phoneTokenTtlSeconds?: number
  createdAt: string | null
  updatedAt: string | null
}

export type VoiceRoomInput = {
  name?: string
  pin?: string | null
  note?: string | null
  asrModel?: string
  disfluencyRemoval?: boolean
  maxRecordingSeconds?: number
  polishMode?: VoicePolishMode
  polishAccountId?: number | null
  polishModel?: string | null
  polishSystemPrompt?: string | null
  polishTemperature?: number
  logPartials?: boolean
}

export type VoiceRoomUpdateInput = VoiceRoomInput & { status?: string }

export type VoiceRoomSummary = VoiceRoom & {
  online: { busy: boolean; phones: number; desktops: number }
  counts: { clients: number; online: number; phones: number; desktops: number }
  todaySegments: number
}

export type VoiceSegment = {
  id: number
  segId: string
  sessionId: number | null
  seq: number
  rev: number
  state: string
  rawText: string
  polishedText: string | null
  polishStatus: string | null
  polishModel: string | null
  polishAccountId: number | null
  polishAccountName: string | null
  polishMs: number | null
  polishError: string | null
  asrBeginMs: number | null
  asrEndMs: number | null
  deliverCount: number
  ackCount: number
  endToEndMs: number | null
  createdAt: string | null
}

export type VoiceEvent = {
  id: number
  kind: string
  level: string
  message: string | null
  payload: Record<string, unknown> | null
  sessionId: number | null
  segmentId: number | null
  clientId: number | null
  createdAt: string | null
}

export type VoiceSession = {
  id: number
  sessionUid: string
  clientName: string | null
  status: string
  asrModel: string
  audioMs: number
  frameCount: number
  sentenceCount: number
  asrUsageSeconds: number | null
  firstPartialMs: number | null
  errorMessage: string | null
  startedAt: string | null
  endedAt: string | null
}

export type VoiceLive = {
  room: VoiceRoom
  state: { busy: boolean; phones: number; desktops: number }
  onlineClients: { clientUid: string; role: string; name: string }[]
  counts: { clients: number; online: number; phones: number; desktops: number }
  recentSegments: {
    segId: string
    seq: number
    rev: number
    state: string
    rawText: string
    polishedText: string | null
    polishStatus: string | null
    polishModel: string | null
    polishMs: number | null
    deliverCount: number
    ackCount: number
    createdAt: string | null
  }[]
  asrConfigured: boolean
  sessions: VoiceSession[]
}

export type VoicePolishAccount = {
  id: number
  name: string
  provider: string
  source: string
  available: boolean
  defaultModel: string
  models: string[]
}

export type VoicePolishTestResult = {
  status: string
  input: string
  output: string
  changed: boolean
  model: string | null
  accountId: number | null
  ms: number
  error: string | null
  reason: string | null
}

export type VoiceTokenResponse = {
  token: string
  roomId: string
  wsUrl: string
  expiresInSeconds: number
  desktopConfig: { serverUrl: string; roomId: string; token: string }
}

export type VoiceSessionList = {
  items: VoiceSession[]
  total: number
  page: number
  page_size: number
}

export type VoiceSegmentList = {
  items: VoiceSegment[]
  total: number
  page: number
  page_size: number
}

export type VoiceEventList = {
  items: VoiceEvent[]
  total: number
  page: number
  page_size: number
  kinds: string[]
}

export type VoiceJoinResponse = {
  token: string
  expiresInSeconds: number
  wsPath: string
  wsUrl: string
  room: { roomId: string; name: string; asrModel: string; maxRecordingSeconds: number; polishMode: VoicePolishMode }
}

// ---- 资讯收集（/api/admin/info/*，契约见 design.md）----

export type InfoSource = {
  id: string
  kind: string
  identifier: string
  title: string
  username: string
  description: string
  avatar_url: string
  subscriber_count_text: string | null
  enabled: boolean
  poll_interval_seconds: number
  cursor_after: number | null
  last_polled_at: string | null
  last_success_at: string | null
  last_error: string | null
  consecutive_failures: number
  item_count: number
  created_at: string
}

export type InfoProviderStatus = {
  configured: boolean
  has_key: boolean
  source: string
  base_url: string
}

export type InfoSourceList = {
  sources: InfoSource[]
  provider: InfoProviderStatus
}

export type InfoSourcePreview = {
  identifier: string
  title: string
  username: string
  description: string
  avatar_url: string
  subscriber_count_text: string | null
  already_added: boolean
}

export type InfoCollectResult = {
  source_id: string
  fetched: number
  created: number
  skipped: number
  error: string | null
}

export type InfoCollectBatchResult = {
  total: number
  succeeded: number
  failed: number
  created: number
  fetched: number
  skipped: number
  results: {
    source_id: string
    title: string
    error: { type: string; message: string } | null
  }[]
}

export type InfoSourceRef = {
  id: string
  title: string
  username: string
  kind: string
  avatar_url: string
}

export type InfoReaction = {
  emoji: string
  count: string
  paid?: boolean
}

export type InfoLinkPreview = {
  url?: string
  site_name?: string
  title?: string
  description?: string
}

export type InfoCover = {
  media_id: string
  kind: string
  url: string
  width: number | null
  height: number | null
  duration_ms: number | null
  // 视频条目的封面通常是 poster，后端额外给出可播放地址供桌面端 hover 预览
  video_url?: string | null
}

export type InfoItem = {
  id: string
  // 渠道被删除但内容保留时后端返回 null
  source: InfoSourceRef | null
  kind: string
  text: string
  excerpt: string
  permalink: string
  author_name: string
  published_at: string | null
  views: number | null
  views_text: string | null
  reactions_total: number | null
  reactions: InfoReaction[]
  media_count: number
  cover_seed: number
  cover: InfoCover | null
  // ready / media_pending / media_partial / failed
  status: string
  is_favorite: boolean
  is_hidden: boolean
  is_forwarded: boolean
  link_preview: InfoLinkPreview | null
  // pending / processing / done / failed / skipped
  ai_status: string
  ai_label: string
  ai_score: number | null
  ai_reason: string
  ai_tags: string[]
  ai_model: string
  ai_error: string
  ai_scored_at: string | null
  is_featured: boolean
  collected_at: string | null
  // 公众号详情接口下发的正文 HTML（已清洗、图片改写成本地地址）；列表接口为 undefined
  content_html?: string | null
}

export type InfoMedia = {
  id: string
  kind: string
  index_no: number
  // 尚未转存或已清理时为 null
  url: string | null
  width: number | null
  height: number | null
  duration_ms: number | null
  status: string
  error_message: string | null
  poster_url?: string | null
}

export type InfoItemDetail = InfoItem & { media: InfoMedia[] }

export type InfoItemList = {
  items: InfoItem[]
  next_cursor: string | null
  total: number
}

export type InfoItemQuery = {
  cursor?: string
  limit?: number
  source_id?: string
  kind?: string
  q?: string
  favorite?: string | number
  featured?: string | number
  include_hidden?: string | number
  label?: string
  min_score?: string | number
  ai_status?: string
  /** 排序：desc = 最新优先（契约默认），asc = 最早优先 */
  order?: 'desc' | 'asc'
  /** 排序口径：imported = 导入时间（默认），timeline = 资讯/发布时间，scored = 判定时间（最近完成优先） */
  sort?: 'imported' | 'timeline' | 'scored'
}

export type InfoAiSettings = {
  enabled: boolean
  account_id: number | null
  account_name: string | null
  model: string
  vision_max_images: number
  max_image_bytes: number
  feature_threshold: number
  hide_ads: boolean
  max_attempts: number
  prompt_template: string
  updated_at: string | null
}

export type PublicGateScope = 'info' | 'offline'

export type InfoPublicGate = {
  enabled: boolean
  has_password: boolean
  required: boolean
  ttl_days: number
  password_fingerprint: string
  updated_at: string | null
}

export type InfoGateWatermark = {
  code: string
  issued_at: string | null
}

export type InfoPublicGateStatus = {
  required: boolean
  unlocked: boolean
  watermark: InfoGateWatermark | null
}

export type InfoPublicSession = {
  code: string
  ip: string
  user_agent: string
  gate_version: number
  password_fingerprint: string
  created_at: string | null
  expires_at: string | null
}

export type InfoStats = {
  source_count: number
  item_count: number
  media_bytes: number
  last_collect_at: string | null
  provider_configured: boolean
  // ai_pending = 待判定 + 判定中；ai_queued 仅待判定
  ai_pending: number
  ai_queued: number
  ai_processing: number
  ai_done: number
  ai_failed: number
  ai_skipped: number
  featured_count: number
}

export type GenerationOption = { value: string; label: string }

export type GenerationParam = {
  key: string
  label: string
  // select | combo | number
  type: string
  options: GenerationOption[]
  default: string | number | null
  min: number | null
  max: number | null
  required: boolean
  help: string
}

export type GenerationModel = {
  id: string
  label: string
  kind: string
  params: GenerationParam[]
  supports_images: boolean
  max_images: number
  supports_audios: boolean
  max_audios: number
  // 归属供应商：同名模型可能出现在多家，必须带上才不串台
  provider: string
  provider_label: string
}

export type GenerationProviderSetting = {
  provider: string
  label: string
  default_base_url: string
  base_url: string
  // 该供应商支持的任务类型（RightAPI 只有 image）
  kinds: string[]
  // 管理员手填的额外模型名（供应商模型列表未公开时用）
  extra_models: string
  has_key: boolean
  enabled: boolean
  configured: boolean
  updated_at: string | null
}

export type GenerationSettings = {
  providers: GenerationProviderSetting[]
  default_image_model: string
  default_video_model: string
  prompt_optimize_enabled: boolean
  prompt_optimize_account_id: number | null
  prompt_optimize_model: string
  catalog: { image: GenerationModel[]; video: GenerationModel[] }
}

export type GenerationAsset = {
  id: string
  role: 'input' | 'result'
  // image | video | audio
  kind: string
  content_type: string
  size_bytes: number
  width: number | null
  height: number | null
  // pending / ready / failed
  status: string
  error_message: string | null
  url?: string
  remote_url?: string
  // 图片缩略图（列表页用）；无缩略图时前端回退到 url
  thumb_url?: string
}

export type GenerationTask = {
  id: string
  kind: string
  provider: string
  model: string
  prompt: string
  params: Record<string, unknown>
  // queued / submitting / running / succeeded / failed / violation
  status: string
  progress: number
  error: string
  attempts: number
  inputs: GenerationAsset[]
  results: GenerationAsset[]
  created_at: string | null
  updated_at: string | null
  finished_at: string | null
}

export type GenerationTaskList = {
  items: GenerationTask[]
  total: number
  page: number
  page_size: number
  counts: Record<string, number>
}
