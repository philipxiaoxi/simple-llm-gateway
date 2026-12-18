import { useMemo, useState, type ReactNode } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  KeyRound,
  Layers3,
  ScrollText,
  Search,
  Star,
  Store,
  X,
} from 'lucide-react'
import { NavLink, Outlet, useLocation } from 'react-router-dom'
import { api } from '../lib/api'
import { ExternalSdkServices } from '../components/ExternalSdkServices'
import { McpCatalogCard } from '../components/McpCatalogCard'
import { cn, errorMessage } from '../lib/utils'
import { notifyBad } from '../lib/toast'
import { useSession } from '../lib/session'
import { PageHeader } from '../components/layout-primitives'
import { Input } from '../components/ui'

const tabs = [
  { to: '/mcp-plaza/keys', label: 'MCP Key', icon: KeyRound, perm: 'mcp_keys:view' },
  { to: '/mcp-plaza/catalog', label: '服务目录', icon: Store, perm: 'mcp_catalog:view' },
  { to: '/mcp-plaza/external', label: '外部 SDK 服务', icon: Layers3, perm: 'mcp_external:view' },
  { to: '/mcp-plaza/calls', label: '调用记录', icon: ScrollText, perm: 'mcp_calls:view' },
]

const APP_PATH_PERMS: { prefix: string; perm: string }[] = [
  { prefix: '/mcp-plaza/pexafy', perm: 'mcp_pexafy:view' },
  { prefix: '/mcp-plaza/deepseek-web', perm: 'mcp_deepseek:view' },
  { prefix: '/mcp-plaza/deepseek-asr', perm: 'mcp_deepseek:view' },
  { prefix: '/mcp-plaza/deepseek-tts', perm: 'mcp_deepseek:view' },
  { prefix: '/mcp-plaza/deepseek-ocr', perm: 'mcp_deepseek:view' },
  { prefix: '/mcp-plaza/external', perm: 'mcp_external:view' },
  { prefix: '/mcp-plaza/calls', perm: 'mcp_calls:view' },
  { prefix: '/mcp-plaza/knowledge', perm: 'mcp_knowledge:view' },
  { prefix: '/mcp-plaza/docparse', perm: 'mcp_docparse:view' },
  { prefix: '/mcp-plaza/sites', perm: 'mcp_sites:view' },
  { prefix: '/mcp-plaza/douyin', perm: 'mcp_douyin:view' },
  { prefix: '/mcp-plaza/portraits', perm: 'mcp_portraits:view' },
  { prefix: '/mcp-plaza/poses', perm: 'mcp_poses:view' },
  { prefix: '/mcp-plaza/costumes', perm: 'mcp_costumes:view' },
  { prefix: '/mcp-plaza/handdraws', perm: 'mcp_handdraws:view' },
  { prefix: '/mcp-plaza/diagrams', perm: 'mcp_diagrams:view' },
  { prefix: '/mcp-plaza/generation', perm: 'generation:settings' },
  { prefix: '/mcp-plaza/keys', perm: 'mcp_keys:view' },
  { prefix: '/mcp-plaza/info-report', perm: 'mcp_info:view' },
  { prefix: '/info', perm: 'info:view' },
]

function permForAppPath(path: string | null | undefined): string {
  if (!path) return 'mcp_catalog:view'
  const match = [...APP_PATH_PERMS].sort((a, b) => b.prefix.length - a.prefix.length).find((item) =>
    path === item.prefix || path.startsWith(`${item.prefix}/`),
  )
  return match?.perm ?? 'mcp_catalog:view'
}

export function McpPlazaLayout() {
  const { can } = useSession()
  const visibleTabs = tabs.filter((tab) => can(tab.perm))
  const location = useLocation()
  const platformPaths = [
    '/mcp-plaza/keys',
    '/mcp-plaza/catalog',
    '/mcp-plaza/calls',
    '/mcp-plaza/docs',
    '/mcp-plaza/external',
  ]
  const inApp =
    location.pathname.startsWith('/mcp-plaza/') &&
    location.pathname !== '/mcp-plaza' &&
    !platformPaths.some((path) => location.pathname === path || location.pathname.startsWith(`${path}/`))

  return (
    <div className="space-y-4 md:space-y-5">
      <PageHeader
        title="MCP 广场"
        description={
          inApp
            ? '应用管理页。平台入口：MCP Key、服务目录、调用记录。'
            : '提供可接入业务系统的能力服务。从卡片进入应用，MCP Key 与调用审计是平台级能力。'
        }
      />
      {inApp ? null : (
        <div className="-mx-4 flex gap-2 overflow-x-auto border-b border-line px-4 pb-2 md:mx-0 md:px-0 [-ms-overflow-style:none] [scrollbar-width:none] [&::-webkit-scrollbar]:hidden">
          {visibleTabs.map((tab) => (
            <NavLink
              key={tab.to}
              to={tab.to}
              className={({ isActive }) =>
                cn(
                  'inline-flex min-h-11 shrink-0 items-center gap-1.5 whitespace-nowrap rounded-md px-3 py-2 text-sm md:min-h-0',
                  isActive ? 'bg-signal/15 text-signal' : 'text-mist hover:text-paper',
                )
              }
            >
              <tab.icon size={15} />
              {tab.label}
            </NavLink>
          ))}
        </div>
      )}
      <Outlet />
    </div>
  )
}

const MCP_CATEGORY_LABELS: Record<string, string> = {
  media: '媒体',
  audio: '语音',
  document: '文档',
  web: '网页',
  diagram: '图表',
  content: '内容',
  rag: '知识库',
  hosting: '托管',
  external: '外部 SDK',
  search: '搜索',
  other: '其他',
}

function categoryLabel(id: string) {
  return MCP_CATEGORY_LABELS[id] ?? id
}

const ALL_CATEGORY = '__all__'
const FAVORITES_CATEGORY = '__favorites__'

function CategoryChip({
  active,
  onClick,
  children,
}: {
  active: boolean
  onClick: () => void
  children: ReactNode
}) {
  return (
    <button
      type="button"
      aria-pressed={active}
      onClick={onClick}
      className={cn(
        'inline-flex min-h-9 items-center gap-1.5 whitespace-nowrap rounded-full border px-3 py-1.5 text-xs transition-colors',
        active
          ? 'border-signal/60 bg-signal/15 text-signal'
          : 'border-line bg-panel-2 text-mist hover:border-line-strong hover:text-paper',
      )}
    >
      {children}
    </button>
  )
}

export function McpPlazaCatalogPage() {
  const { can } = useSession()
  const queryClient = useQueryClient()
  const { data, isError, error, isFetching } = useQuery({
    queryKey: ['mcp-catalog', 'plaza'],
    queryFn: () => api.mcpCatalog('plaza'),
    refetchInterval: 15_000,
  })
  const { data: preferences } = useQuery({
    queryKey: ['preferences'],
    queryFn: api.preferences,
    staleTime: 5 * 60_000,
    retry: false,
  })
  const favorites = useMemo(() => preferences?.mcp_favorites ?? [], [preferences])
  const saveFavorites = useMutation({
    mutationFn: (ids: string[]) => api.savePreferences({ mcp_favorites: ids }),
    onSuccess: (saved) => queryClient.setQueryData(['preferences'], saved),
    onError: (failure) => notifyBad(errorMessage(failure, '收藏保存失败')),
  })

  const [keyword, setKeyword] = useState('')
  const [category, setCategory] = useState<string>(ALL_CATEGORY)
  const [externalId, setExternalId] = useState<string | null>(null)

  const permitted = useMemo(
    () =>
      (data?.items || []).filter((item) => {
        if (item.status !== 'enabled' && item.source !== 'external') return false
        if (!item.admin_path) return true
        // 优先用后端下发的各能力权限；旧后端没有该字段时回退到按路径推导
        if (item.permissions?.length) return item.permissions.some((code) => can(code))
        return can(permForAppPath(item.admin_path))
      }),
    [can, data?.items],
  )

  const permittedIds = useMemo(() => new Set(permitted.map((item) => item.capability_id)), [permitted])
  // 目录里已下线的收藏不参与计数，避免「我的收藏 3」却只看到 0 张卡
  const favoriteIds = useMemo(
    () => favorites.filter((id) => permittedIds.has(id)),
    [favorites, permittedIds],
  )

  const categoryCounts = useMemo(() => {
    const counts = new Map<string, number>()
    for (const item of permitted) {
      const id = item.category || 'other'
      counts.set(id, (counts.get(id) ?? 0) + 1)
    }
    return [...counts.entries()].sort((left, right) => right[1] - left[1] || left[0].localeCompare(right[0]))
  }, [permitted])

  // 收藏被清空或分类已不存在时回退到「全部」
  const activeCategory =
    category === FAVORITES_CATEGORY
      ? favoriteIds.length
        ? category
        : ALL_CATEGORY
      : category === ALL_CATEGORY || categoryCounts.some(([id]) => id === category)
        ? category
        : ALL_CATEGORY

  const query = keyword.trim().toLowerCase()
  const items = useMemo(() => {
    let visible = permitted
    if (activeCategory === FAVORITES_CATEGORY) {
      const order = new Map(favorites.map((id, index) => [id, index]))
      visible = visible
        .filter((item) => order.has(item.capability_id))
        .sort((left, right) => (order.get(left.capability_id) ?? 0) - (order.get(right.capability_id) ?? 0))
    } else if (activeCategory !== ALL_CATEGORY) {
      visible = visible.filter((item) => (item.category || 'other') === activeCategory)
    }
    if (!query) return visible
    return visible.filter((item) =>
      [item.name, item.capability_id, item.description, item.category, ...item.tools.map((tool) => tool.name)]
        .filter(Boolean)
        .join(' ')
        .toLowerCase()
        .includes(query),
    )
  }, [activeCategory, favorites, permitted, query])

  const external = data?.items.find((item) => item.capability_id === externalId)

  function toggleFavorite(capabilityId: string) {
    const next = favorites.includes(capabilityId)
      ? favorites.filter((id) => id !== capabilityId)
      : [...favorites, capabilityId]
    saveFavorites.mutate(next)
  }

  const activeLabel =
    activeCategory === ALL_CATEGORY
      ? '全部能力'
      : activeCategory === FAVORITES_CATEGORY
        ? '我的收藏'
        : categoryLabel(activeCategory)

  const emptyHint =
    activeCategory === FAVORITES_CATEGORY
      ? '还没有收藏，点能力卡片右上角的星标即可收藏。'
      : activeCategory !== ALL_CATEGORY
        ? `「${categoryLabel(activeCategory)}」分类下没有匹配的应用`
        : query
          ? `没有匹配「${keyword.trim()}」的应用`
          : '注册表中暂无启用能力。后端在 capabilities 中 register 新 Provider 后会自动出现。'

  return (
    <div className="space-y-4">
      {isError ? <div className="text-sm text-danger">{errorMessage(error, '加载目录失败')}</div> : null}

      <div className="-mx-4 flex gap-1.5 overflow-x-auto px-4 md:mx-0 md:flex-wrap md:px-0 [-ms-overflow-style:none] [scrollbar-width:none] [&::-webkit-scrollbar]:hidden">
        {favoriteIds.length ? (
          <CategoryChip
            active={activeCategory === FAVORITES_CATEGORY}
            onClick={() => setCategory(FAVORITES_CATEGORY)}
          >
            <Star size={13} className="fill-current" />
            我的收藏 {favoriteIds.length}
          </CategoryChip>
        ) : null}
        <CategoryChip active={activeCategory === ALL_CATEGORY} onClick={() => setCategory(ALL_CATEGORY)}>
          全部 {permitted.length}
        </CategoryChip>
        {categoryCounts.map(([id, count]) => (
          <CategoryChip key={id} active={activeCategory === id} onClick={() => setCategory(id)}>
            {categoryLabel(id)} {count}
          </CategoryChip>
        ))}
      </div>

      <div className="relative">
        <Search size={15} className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-mist" />
        <Input
          value={keyword}
          onChange={(event) => setKeyword(event.target.value)}
          placeholder="搜索应用名、id、描述或工具名"
          aria-label="搜索服务目录"
          className="min-h-11 pl-9 pr-10"
        />
        {keyword ? (
          <button
            type="button"
            onClick={() => setKeyword('')}
            aria-label="清空搜索"
            className="absolute right-2 top-1/2 inline-flex h-8 w-8 -translate-y-1/2 items-center justify-center rounded-md text-mist hover:text-paper"
          >
            <X size={14} />
          </button>
        ) : null}
      </div>
      {query && items.length ? <div className="text-xs text-mist">找到 {items.length} 个应用</div> : null}
      {isFetching && !data ? <div className="text-sm text-mist">加载中…</div> : null}
      <div className="flex items-end justify-between gap-3">
        <div className="text-sm text-mist">
          {activeLabel} · {items.length} 个
        </div>
      </div>
      <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 xl:grid-cols-3">
        {items.map((item) => (
          <McpCatalogCard
            key={item.capability_id}
            item={item}
            favorited={favorites.includes(item.capability_id)}
            onToggleFavorite={() => toggleFavorite(item.capability_id)}
            onOpen={item.source === 'external' ? () => setExternalId(item.capability_id) : undefined}
          />
        ))}
      </div>
      {external ? <ExternalSdkServices catalogItem={external} onClose={() => setExternalId(null)} /> : null}
      {!items.length && !isFetching ? (
        <div className="rounded-xl border border-dashed border-line p-10 text-center text-sm text-mist">
          {emptyHint}
        </div>
      ) : null}
    </div>
  )
}

export default McpPlazaLayout
