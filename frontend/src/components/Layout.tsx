import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  ChevronDown,
  ChevronUp,
  LogOut,
  Menu,
  Moon,
  PanelLeftClose,
  PanelLeftOpen,
  Rows3,
  Search,
  Settings,
  ShieldCheck,
  Star,
  Sun,
  Unlink,
  X,
} from 'lucide-react'
import { motion, useReducedMotion } from 'motion/react'
import { useEffect, useMemo, useRef, useState, type PointerEvent as ReactPointerEvent } from 'react'
import { NavLink, Outlet, useLocation, useNavigate } from 'react-router-dom'
import { api, clearToken, setToken } from '../lib/api'
import { startOidcLogin, suppressOidcAutoLogin } from '../lib/oidc'
import { flush, track } from '../lib/security'
import { notifyBad, notifyOk } from '../lib/toast'
import { MIN_PASSWORD_LENGTH, cn, errorMessage, formatTime } from '../lib/utils'
import { useMediaQuery } from '../lib/useMediaQuery'
import { AssistantRoot } from './assistant/AssistantRoot'
import { CommandPalette } from './command-palette'
import { PageContainer } from './layout-primitives'
import { PageTransition } from './motion/transitions'
import { ThemePreferencePanel } from './theme-preference'
import {
  NAV_GROUPS,
  PLAZA_APP_LINKS,
  SEARCH_LINKS,
  activeTabPath,
  canonicalTabPath,
  currentPageLabel,
  fallbackTabLinks,
  filterNavGroups,
  filterNavLinks,
  firstAccessiblePath,
  isPathActive,
  linksForPaths,
  type NavLink as NavItem,
} from './nav'
import { useSession } from '../lib/session'
import { useThemePreference } from '../lib/useThemePreference'
import { ForceUpdateButton } from './PwaUpdate'
import { Badge, Button, Dialog, Field, Input } from './ui'

type Density = 'comfortable' | 'compact'

const BRAND_TILE =
  'flex h-9 w-9 shrink-0 items-center justify-center rounded-lg border border-signal/30 bg-signal/10 font-mono text-[11px] tracking-[0.16em] text-signal'

function reorderPaths(paths: string[], from: number, to: number) {
  if (from === to || from < 0 || to < 0 || from >= paths.length || to >= paths.length) return paths
  const next = [...paths]
  const [item] = next.splice(from, 1)
  next.splice(to, 0, item)
  return next
}

function TabEditor({ canManageDefault }: { canManageDefault: boolean }) {
  const queryClient = useQueryClient()
  const { data } = useQuery({ queryKey: ['nav-tabs'], queryFn: api.navTabs })
  const [paths, setPaths] = useState<string[] | null>(null)
  const [error, setError] = useState('')
  const [pending, setPending] = useState(false)
  const [dragIndex, setDragIndex] = useState<number | null>(null)
  const [overIndex, setOverIndex] = useState<number | null>(null)
  const [ghost, setGhost] = useState<{ label: string; x: number; y: number } | null>(null)
  const rowRefs = useRef<Array<HTMLDivElement | null>>([])
  const maxTabs = data?.max_tabs ?? 5
  const catalog = useMemo(() => linksForPaths(data?.catalog.map((item) => item.path) ?? [], SEARCH_LINKS), [data])
  const catalogPaths = useMemo(() => new Set(catalog.map((item) => item.to)), [catalog])
  const baseline = useMemo(() => {
    const pick = (items: string[] | null | undefined) => {
      const cleaned: string[] = []
      for (const raw of items ?? []) {
        const canonical = canonicalTabPath(raw)
        if (catalogPaths.has(canonical) && !cleaned.includes(canonical)) cleaned.push(canonical)
      }
      return cleaned
    }
    const custom = pick(data?.custom_paths)
    return custom.length ? custom : pick(data?.effective_paths)
  }, [catalogPaths, data?.custom_paths, data?.effective_paths])
  const selected = paths ?? baseline

  function indexAt(clientY: number, length = selected.length) {
    const rows = rowRefs.current
    for (let index = 0; index < length; index += 1) {
      const rect = rows[index]?.getBoundingClientRect()
      if (rect && clientY < rect.top + rect.height / 2) return index
    }
    return Math.max(0, length - 1)
  }

  function startDrag(index: number, event: ReactPointerEvent<HTMLButtonElement>) {
    if (event.button !== 0) return
    event.preventDefault()
    event.stopPropagation()
    const handle = event.currentTarget
    try {
      handle.setPointerCapture(event.pointerId)
    } catch {
      /* 部分旧版移动 WebView 不支持 setPointerCapture，继续依赖 window 监听 */
    }
    const from = index
    const snapshot = [...selected]
    const label = SEARCH_LINKS.find((item) => item.to === snapshot[index])?.label ?? ''
    setDragIndex(from)
    setOverIndex(from)
    setGhost({ label, x: event.clientX, y: event.clientY })
    const previousUserSelect = document.body.style.userSelect
    document.body.style.userSelect = 'none'
    const move = (pointer: PointerEvent) => {
      pointer.preventDefault()
      setOverIndex(indexAt(pointer.clientY))
      setGhost({ label, x: pointer.clientX, y: pointer.clientY })
    }
    const stop = (pointer: PointerEvent) => {
      window.removeEventListener('pointermove', move)
      window.removeEventListener('pointerup', stop)
      window.removeEventListener('pointercancel', stop)
      document.body.style.userSelect = previousUserSelect
      setPaths(reorderPaths(snapshot, from, indexAt(pointer.clientY)))
      setDragIndex(null)
      setOverIndex(null)
      setGhost(null)
    }
    window.addEventListener('pointermove', move, { passive: false })
    window.addEventListener('pointerup', stop)
    window.addEventListener('pointercancel', stop)
  }

  async function save(kind: 'mine' | 'default') {
    setPending(true)
    setError('')
    try {
      const result = kind === 'mine' ? await api.saveNavTabs(selected) : await api.saveDefaultNavTabs(selected)
      queryClient.setQueryData(['nav-tabs'], result)
      notifyOk(kind === 'mine' ? '底部 Tab 已保存' : '默认底部 Tab 已保存')
      setPaths(null)
    } catch (caught) {
      setError(errorMessage(caught, '保存失败'))
    } finally {
      setPending(false)
    }
  }

  async function reset() {
    setPending(true)
    setError('')
    try {
      const result = await api.resetNavTabs()
      queryClient.setQueryData(['nav-tabs'], result)
      setPaths(null)
      notifyOk('已恢复默认底部 Tab')
    } catch (caught) {
      setError(errorMessage(caught, '恢复失败'))
    } finally {
      setPending(false)
    }
  }

  return (
    <div className="grid gap-3 border-t border-line pt-3">
      <div className="flex items-center justify-between gap-2">
        <div className="text-sm text-paper">底部 Tab</div>
        <div className="text-xs text-mist">{selected.length}/{maxTabs}</div>
      </div>
      <div className="text-xs text-mist">第一项是登录后默认打开的页面。按住左侧手柄拖动排序。</div>
      <div className="relative grid touch-pan-y gap-1 select-none">
        {selected.map((path, index) => {
          const link = SEARCH_LINKS.find((item) => item.to === path)
          if (!link) return null
          return (
            <div
              key={path}
              ref={(node) => {
                rowRefs.current[index] = node
              }}
              className={cn(
                'flex min-h-11 items-center gap-2 rounded-lg border border-line bg-ink/40 px-1 py-1',
                dragIndex === index && 'opacity-40',
                overIndex === index && dragIndex !== index && 'border-signal',
              )}
            >
              <button
                type="button"
                className="inline-flex h-11 w-11 shrink-0 cursor-grab touch-none items-center justify-center text-mist active:cursor-grabbing"
                aria-label={`拖动${link.label}`}
                style={{ WebkitUserSelect: 'none', userSelect: 'none', touchAction: 'none' }}
                onPointerDown={(event) => startDrag(index, event)}
                onContextMenu={(event) => event.preventDefault()}
              >
                <Rows3 size={16} aria-hidden="true" />
              </button>
              <link.icon size={14} className="shrink-0 text-mist" />
              <span className="min-w-0 flex-1 truncate text-sm">{link.label}</span>
              <button
                type="button"
                disabled={index === 0}
                className="inline-flex h-8 w-8 items-center justify-center text-mist hover:text-paper disabled:opacity-30"
                aria-label={`上移${link.label}`}
                onClick={() => setPaths(reorderPaths(selected, index, index - 1))}
              >
                <ChevronUp size={14} />
              </button>
              <button
                type="button"
                disabled={index === selected.length - 1}
                className="inline-flex h-8 w-8 items-center justify-center text-mist hover:text-paper disabled:opacity-30"
                aria-label={`下移${link.label}`}
                onClick={() => setPaths(reorderPaths(selected, index, index + 1))}
              >
                <ChevronDown size={14} />
              </button>
              <button
                type="button"
                className="inline-flex h-9 w-9 items-center justify-center text-mist hover:text-paper"
                aria-label={`移除${link.label}`}
                onClick={() => setPaths(selected.filter((item) => item !== path))}
              >
                <X size={14} />
              </button>
            </div>
          )
        })}
      </div>
      <div className="flex flex-wrap gap-1.5">
        {catalog.filter((link) => !selected.includes(link.to)).map((link) => (
          <button
            key={link.to}
            type="button"
            disabled={selected.length >= maxTabs}
            className="inline-flex min-h-9 items-center gap-1 rounded-full border border-line px-2.5 py-1 text-xs text-mist disabled:opacity-40"
            onClick={() => setPaths([...selected, link.to])}
          >
            {link.label}
          </button>
        ))}
      </div>
      {ghost ? (
        <div
          className="pointer-events-none fixed z-[80] -translate-x-4 -translate-y-5 rounded-lg border border-signal bg-panel px-3 py-2 text-sm text-paper shadow-lg"
          style={{ left: ghost.x, top: ghost.y }}
        >
          {ghost.label}
        </div>
      ) : null}
      {error ? <div className="text-sm text-danger" role="alert">{error}</div> : null}
      <div className="flex flex-wrap justify-end gap-2">
        <Button type="button" variant="ghost" disabled={pending || data?.custom_paths == null} onClick={() => void reset()}>
          恢复默认
        </Button>
        {canManageDefault ? (
          <Button type="button" variant="ghost" disabled={pending || selected.length === 0} onClick={() => void save('default')}>
            存为全站默认
          </Button>
        ) : null}
        <Button type="button" disabled={pending || selected.length === 0} onClick={() => void save('mine')}>
          保存我的 Tab
        </Button>
      </div>
    </div>
  )
}

function OidcBindingSection() {
  const queryClient = useQueryClient()
  const { data, isPending } = useQuery({
    queryKey: ['me-oidc'],
    queryFn: api.myOidcBinding,
    retry: false,
  })
  const [confirmUnbind, setConfirmUnbind] = useState(false)
  const unbind = useMutation({
    mutationFn: api.unbindMyOidc,
    onSuccess: (result) => {
      setToken(result.token)
      setConfirmUnbind(false)
      void queryClient.invalidateQueries({ queryKey: ['me-oidc'] })
      notifyOk('已解除统一身份绑定')
    },
    onError: (caught) => {
      notifyBad(errorMessage(caught, '解绑失败'))
    },
  })

  if (isPending || !data) return null
  if (!data.oidc_enabled && !data.bound) return null

  return (
    <div className="rounded-xl border border-line bg-well/50 p-3.5">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2 text-sm font-medium text-paper">
          <ShieldCheck size={16} className="text-signal" />
          <span>统一身份绑定（OIDC）</span>
        </div>
        <Badge tone={data.bound ? 'ok' : 'mist'}>{data.bound ? '已绑定' : '未绑定'}</Badge>
      </div>
      {data.bound && data.binding ? (
        <div className="mt-2.5 space-y-2 text-xs text-mist">
          <div className="grid grid-cols-1 gap-1.5 sm:grid-cols-2">
            <div>
              身份账号：<span className="font-mono text-paper">{data.binding.oidc_username || data.binding.oidc_sub}</span>
            </div>
            <div>
              显示名称：<span className="text-paper">{data.binding.oidc_name || '—'}</span>
            </div>
            <div className="sm:col-span-2">
              绑定邮箱：<span className="font-mono text-paper">{data.binding.oidc_email || '—'}</span>
            </div>
            <div className="sm:col-span-2">
              绑定时间：<span className="text-paper">{formatTime(data.binding.created_at)}</span>
            </div>
          </div>
          <div className="flex flex-wrap items-center justify-end gap-2 pt-1">
            {confirmUnbind ? (
              <>
                <span className="text-danger">解绑后下次统一登录需重新验证绑定，确认吗？</span>
                <Button
                  type="button"
                  size="sm"
                  variant="line"
                  disabled={unbind.isPending}
                  onClick={() => setConfirmUnbind(false)}
                >
                  取消
                </Button>
                <Button
                  type="button"
                  size="sm"
                  variant="danger"
                  disabled={unbind.isPending}
                  onClick={() => unbind.mutate()}
                >
                  {unbind.isPending ? '解绑中…' : '确认解绑'}
                </Button>
              </>
            ) : (
              <Button
                type="button"
                size="sm"
                variant="line"
                className="gap-1.5 text-danger"
                onClick={() => setConfirmUnbind(true)}
              >
                <Unlink size={14} />
                <span>解除绑定</span>
              </Button>
            )}
          </div>
        </div>
      ) : (
        <div className="mt-2 flex flex-col gap-2 text-xs text-mist sm:flex-row sm:items-center sm:justify-between">
          <span>当前本地账号尚未绑定办公平台统一身份；通过统一登录验证后即可完成手动绑定。</span>
          {data.oidc_enabled ? (
            <Button
              type="button"
              size="sm"
              variant="line"
              className="shrink-0"
              onClick={() => startOidcLogin('/', { manual: true })}
            >
              前往统一登录绑定
            </Button>
          ) : null}
        </div>
      )}
    </div>
  )
}

function ProfileForm() {
  const queryClient = useQueryClient()
  const { data } = useQuery({ queryKey: ['session', 'me'], queryFn: api.me, staleTime: 30_000 })
  const [username, setUsername] = useState('')
  const [currentPassword, setCurrentPassword] = useState('')
  const [password, setPassword] = useState('')
  const [confirm, setConfirm] = useState('')
  const [error, setError] = useState('')
  const [pending, setPending] = useState(false)
  const currentName = data?.username ?? ''

  async function submit() {
    const nextName = username.trim()
    if (!currentPassword) {
      setError('请填写当前密码')
      return
    }
    if (!nextName && !password) {
      setError('请填写新用户名或新密码')
      return
    }
    if (password && password.length < MIN_PASSWORD_LENGTH) {
      setError('新密码至少 8 位')
      return
    }
    if (password && password !== confirm) {
      setError('两次新密码不一致')
      return
    }
    setPending(true)
    setError('')
    try {
      const result = await api.updateMe({
        current_password: currentPassword,
        username: nextName && nextName !== currentName ? nextName : undefined,
        password: password || undefined,
      })
      setToken(result.token)
      await queryClient.invalidateQueries({ queryKey: ['session', 'me'] })
      notifyOk('账号已更新')
    } catch (caught) {
      setError(errorMessage(caught, '更新失败'))
      notifyBad(errorMessage(caught, '更新失败'))
    } finally {
      setPending(false)
    }
  }

  return (
      <div className="grid gap-4">
        <OidcBindingSection />
        <div className="grid gap-3">
        <Field label="新用户名（不改请留空）">
          <Input
            value={username}
            onChange={(event) => setUsername(event.target.value)}
            placeholder="不改请留空"
            autoComplete="off"
          />
        </Field>
        <Field label="当前密码">
          <Input type="password" value={currentPassword} onChange={(event) => setCurrentPassword(event.target.value)} />
        </Field>
        <Field label="新密码（不改请留空）">
          <Input type="password" value={password} onChange={(event) => setPassword(event.target.value)} />
        </Field>
        <Field label="确认新密码">
          <Input type="password" value={confirm} onChange={(event) => setConfirm(event.target.value)} />
        </Field>
        {error ? <div className="text-sm text-danger" role="alert">{error}</div> : null}
        <div className="flex justify-end">
          <Button type="button" disabled={pending} onClick={() => void submit()}>
            保存密码
          </Button>
        </div>
        </div>
      </div>
  )
}

type SettingsTab = 'account' | 'appearance' | 'tabs'

function SettingsDialog({
  tab,
  onTab,
  onClose,
}: {
  tab: SettingsTab
  onTab: (tab: SettingsTab) => void
  onClose: () => void
}) {
  const { can } = useSession()
  return (
    <Dialog title="设置" onClose={onClose} className="max-w-xl">
      <div className="mb-4 flex gap-1 rounded-lg border border-line p-1">
        {([
          ['account', '账号'],
          ['appearance', '外观'],
          ['tabs', '底部 Tab'],
        ] as const).map(([id, label]) => (
          <button
            key={id}
            type="button"
            className={cn(
              'h-9 flex-1 rounded-md text-sm',
              tab === id ? 'bg-signal/15 text-signal' : 'text-mist hover:text-paper',
            )}
            onClick={() => onTab(id)}
          >
            {label}
          </button>
        ))}
      </div>
      {tab === 'account' ? <ProfileForm /> : null}
      {tab === 'appearance' ? <ThemePreferencePanel /> : null}
      {tab === 'tabs' ? <TabEditor canManageDefault={can('nav_tabs:manage')} /> : null}
    </Dialog>
  )
}


/** 侧栏入口：整行是导航链接，右侧星标用于收藏；移动端常显，桌面端悬停显示。 */
function SidebarNavItem({
  link,
  collapsed,
  favorite,
  suppressActive = false,
  onToggleFavorite,
  onNavigate,
}: {
  link: NavItem
  collapsed: boolean
  favorite: boolean
  /** 同一入口已展示在「我的收藏」时，原分组里的副本不再高亮，避免两处同时点亮 */
  suppressActive?: boolean
  onToggleFavorite: (path: string) => void
  onNavigate: () => void
}) {
  const Icon = link.icon
  return (
    <div className="group/nav relative min-w-0">
      <NavLink
        to={link.to}
        state={link.to === '/' ? { explicitHome: true } : undefined}
        end={link.to === '/' || link.to === '/benchmark'}
        onClick={onNavigate}
        title={link.label}
        aria-label={link.label}
        className={({ isActive }) =>
          cn(
            'relative flex items-center gap-2.5 rounded-lg py-2 pl-2.5 pr-9 text-sm transition-colors md:mx-auto md:h-10 md:w-10 md:justify-center md:p-0',
            collapsed
              ? 'lg:h-10 lg:w-10 lg:justify-center lg:p-0'
              : 'lg:mx-0 lg:h-9 lg:w-auto lg:justify-start lg:py-0 lg:pl-2.5 lg:pr-9',
            isActive && !suppressActive
              ? 'bg-signal/15 text-signal ring-1 ring-inset ring-signal/25'
              : 'text-mist hover:bg-elevate hover:text-paper',
          )
        }
      >
        {({ isActive: routeActive }) => {
          const isActive = routeActive && !suppressActive
          return (
          <>
            {isActive && !collapsed ? (
              <span
                className="absolute left-0 top-1/2 hidden h-4 w-0.5 -translate-y-1/2 rounded-full bg-signal lg:block"
                aria-hidden="true"
              />
            ) : null}
            <Icon
              size={18}
              className={cn('h-[18px] w-[18px] shrink-0 md:h-5 md:w-5', !collapsed && 'lg:h-[18px] lg:w-[18px]')}
              aria-hidden="true"
            />
            <span className={cn('truncate md:hidden', collapsed ? 'lg:hidden' : 'lg:inline')}>{link.label}</span>
          </>
          )
        }}
      </NavLink>
      <button
        type="button"
        aria-pressed={favorite}
        aria-label={favorite ? `取消收藏 ${link.label}` : `收藏 ${link.label}`}
        title={favorite ? '取消收藏' : '收藏到「我的收藏」'}
        onClick={(event) => {
          event.preventDefault()
          event.stopPropagation()
          onToggleFavorite(link.to)
        }}
        className={cn(
          'absolute right-1 top-1/2 z-10 inline-flex h-8 w-8 -translate-y-1/2 cursor-pointer items-center justify-center rounded-md transition md:hidden',
          !collapsed && 'lg:inline-flex',
          favorite
            ? 'text-signal'
            : 'text-mist-soft md:opacity-0 md:group-hover/nav:opacity-100 md:focus-visible:opacity-100',
        )}
      >
        <Star size={16} className={cn(favorite && 'fill-current')} />
      </button>
    </div>
  )
}

export function Layout() {
  const [open, setOpen] = useState(false)
  const [settingsOpen, setSettingsOpen] = useState(false)
  const [settingsTab, setSettingsTab] = useState<SettingsTab>('account')
  const [paletteOpen, setPaletteOpen] = useState(false)
  const [drawerQuery, setDrawerQuery] = useState('')
  const [collapsed, setCollapsed] = useState(() => localStorage.getItem('pivot:sidebar-collapsed') === '1')
  const [closedGroups, setClosedGroups] = useState<Set<string>>(() => new Set())
  const [density, setDensity] = useState<Density>(() =>
    localStorage.getItem('pivot:density') === 'compact' ? 'compact' : 'comfortable',
  )
  const { theme, choose: chooseTheme } = useThemePreference()
  const isDesktop = useMediaQuery('(min-width: 768px)')
  const reduceMotion = useReducedMotion()
  const [mobileScrolled, setMobileScrolled] = useState(false)
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const location = useLocation()
  const mainRef = useRef<HTMLElement>(null)
  const { can, isLoading: sessionLoading } = useSession()
  const navGroups = useMemo(() => filterNavGroups(NAV_GROUPS, can), [can])
  const plazaLinks = useMemo(() => filterNavLinks(PLAZA_APP_LINKS, can), [can])
  const navTabs = useQuery({ queryKey: ['nav-tabs'], queryFn: api.navTabs, staleTime: 30_000 })
  const preferences = useQuery({
    queryKey: ['preferences'],
    queryFn: api.preferences,
    staleTime: 5 * 60_000,
    retry: false,
  })
  const navFavorites = useMemo(() => preferences.data?.nav_favorites ?? [], [preferences.data])
  const saveNavFavorites = useMutation({
    mutationFn: (paths: string[]) => api.savePreferences({ nav_favorites: paths }),
    onSuccess: (saved) => queryClient.setQueryData(['preferences'], saved),
    onError: (failure) => notifyBad(errorMessage(failure, '收藏保存失败')),
  })
  const navLinks = useMemo(() => navGroups.flatMap((group) => group.links), [navGroups])
  // 只展示当前账号有权限、且仍然存在的收藏入口
  const favoriteLinks = useMemo(() => {
    const byPath = new Map(navLinks.map((link) => [link.to, link]))
    return navFavorites.map((path) => byPath.get(path)).filter((link): link is NavItem => Boolean(link))
  }, [navFavorites, navLinks])
  const favoritePaths = useMemo(() => new Set(favoriteLinks.map((link) => link.to)), [favoriteLinks])
  // 当前页在收藏里时，收藏分组就在侧栏最上方，无需再滚动定位
  const favoritesActive = useMemo(
    () => favoriteLinks.some((link) => isPathActive(link.to, location.pathname)),
    [favoriteLinks, location.pathname],
  )

  function toggleNavFavorite(path: string) {
    const next = navFavorites.includes(path)
      ? navFavorites.filter((item) => item !== path)
      : [...navFavorites, path]
    saveNavFavorites.mutate(next)
  }
  const tabLinks = useMemo(() => {
    if (navTabs.data) {
      return linksForPaths(navTabs.data.effective_paths).slice(0, navTabs.data.max_tabs ?? 5)
    }
    return fallbackTabLinks(can)
  }, [can, navTabs.data])
  const activeBottomTab = useMemo(() => activeTabPath(tabLinks, location.pathname), [location.pathname, tabLinks])

  const previousPathRef = useRef<string | null>(null)
  const homeRedirected = useRef(false)

  useEffect(() => {
    const explicitHome = Boolean((location.state as { explicitHome?: boolean } | null)?.explicitHome)
    if (location.pathname !== '/' || explicitHome) {
      homeRedirected.current = true
      return
    }
    if (homeRedirected.current || sessionLoading) return
    if (!isDesktop && navTabs.isPending) return
    const home = isDesktop ? firstAccessiblePath(can) : navTabs.data?.home_path ?? firstAccessiblePath(can)
    homeRedirected.current = true
    if (home && home !== '/') navigate(home, { replace: true })
  }, [can, isDesktop, location.pathname, location.state, navTabs.data?.home_path, navTabs.isPending, navigate, sessionLoading])

  useEffect(() => {
    localStorage.setItem('pivot:sidebar-collapsed', collapsed ? '1' : '0')
  }, [collapsed])

  useEffect(() => {
    localStorage.setItem('pivot:density', density)
    document.documentElement.dataset.density = density
  }, [density])

  useEffect(() => {
    if (isDesktop) return
    const sync = () => {
      const next = window.scrollY > 28
      setMobileScrolled((previous) => (previous === next ? previous : next))
    }
    const frame = window.requestAnimationFrame(sync)
    window.addEventListener('scroll', sync, { passive: true })
    return () => {
      window.cancelAnimationFrame(frame)
      window.removeEventListener('scroll', sync)
    }
  }, [isDesktop, location.pathname])

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 'k') {
        event.preventDefault()
        setPaletteOpen((value) => !value)
      }
    }
    document.addEventListener('keydown', onKey)
    return () => document.removeEventListener('keydown', onKey)
  }, [])

  useEffect(() => {
    const previousPath = previousPathRef.current
    previousPathRef.current = location.pathname
    // 详情浮层是叠在列表之上的子路由（/info -> /info/:id）：打开或关闭它都不该把
    // 瀑布流滚回顶部，否则用户每次看完一条都要重新找位置。
    const isOverlayTransition =
      (previousPath === '/info' && location.pathname.startsWith('/info/')) ||
      (Boolean(previousPath?.startsWith('/info/')) && location.pathname === '/info')
    // 记录详情会一次性消费 ?seq/?hl 定位到某条消息，随后用 replace 清掉这两个参数；
    // 若把这种同路径的 search 变化也当成导航，会把刚定位好的滚动位置顶回顶部。
    const isLogDetailReselect = previousPath === location.pathname && location.pathname.startsWith('/logs/')
    if (isOverlayTransition || isLogDetailReselect) return

    // Instant reset; also interrupts any leftover smooth scroll from previous pages.
    const main = mainRef.current
    if (main) {
      main.style.scrollBehavior = 'auto'
      main.scrollTo({ top: 0, left: 0, behavior: 'auto' })
    }
    const root = document.documentElement
    const previous = root.style.scrollBehavior
    root.style.scrollBehavior = 'auto'
    window.scrollTo({ top: 0, left: 0, behavior: 'auto' })
    root.style.scrollBehavior = previous
  }, [location.pathname, location.search])

  useEffect(() => {
    if (!open) return
    const previous = document.body.style.overflow
    document.body.style.overflow = 'hidden'
    return () => {
      document.body.style.overflow = previous
    }
  }, [open])

  useEffect(() => {
    setOpen(false)
    setDrawerQuery('')
  }, [location.pathname])

  // 当前页所在分组永远保持展开（避免用户收起后找不到自己）
  const activeGroup = navGroups.find((group) =>
    group.links.some((link) => isPathActive(link.to, location.pathname)),
  )?.label
  useEffect(() => {
    if (!activeGroup) return
    setClosedGroups((previous) => {
      if (!previous.has(activeGroup)) return previous
      const next = new Set(previous)
      next.delete(activeGroup)
      return next
    })
  }, [activeGroup])

  // 路由变化、分组收起/展开后：把「当前分组」滚进可视区（连带组标题，避免只剩半截列表）
  useEffect(() => {
    // 从「我的收藏」进入的页面高亮就在顶部，再滚一次会让侧栏向上跳
    if (favoritesActive) return
    const node = document.querySelector<HTMLElement>('aside nav [data-active-group="true"]')
    node?.scrollIntoView({ block: 'nearest' })
  }, [location.pathname, collapsed, favoritesActive])

  async function logout() {
    track('logout')
    flush()
    suppressOidcAutoLogin()
    let logoutUrl: string | null = null
    try {
      const result = await api.oidcLogout()
      logoutUrl = result.logout_url || null
    } catch {
      logoutUrl = null
    }
    clearToken()
    void queryClient.clear()
    if (logoutUrl) {
      window.location.href = logoutUrl
      return
    }
    navigate('/login?logged_out=1', { replace: true })
  }

  const normalizedQuery = drawerQuery.trim().toLowerCase()
  const matchesQuery = (link: { label: string; to: string; keywords?: string }) =>
    `${link.label} ${link.to} ${link.keywords ?? ''}`.toLowerCase().includes(normalizedQuery)
  const visibleGroups = navGroups.map((group) => ({
    ...group,
    links: normalizedQuery ? group.links.filter(matchesQuery) : group.links,
  })).filter((group) => group.links.length > 0)
  const visiblePlazaLinks = normalizedQuery ? plazaLinks.filter(matchesQuery) : []

  function toggleGroup(label: string) {
    setClosedGroups((previous) => {
      const next = new Set(previous)
      if (next.has(label)) next.delete(label)
      else next.add(label)
      return next
    })
  }

  function scrollToTop() {
    const reduced =
      typeof window.matchMedia === 'function' &&
      window.matchMedia('(prefers-reduced-motion: reduce)').matches
    window.scrollTo({ top: 0, left: 0, behavior: reduced ? 'auto' : 'smooth' })
  }

  return (
    <div
      className={cn(
        'min-h-screen min-h-lvh bg-ink md:grid md:h-svh md:min-h-0 md:overflow-hidden',
        collapsed
          ? 'md:grid-cols-[72px_minmax(0,1fr)] lg:grid-cols-[72px_minmax(0,1fr)]'
          : 'md:grid-cols-[72px_minmax(0,1fr)] lg:grid-cols-[240px_minmax(0,1fr)]',
      )}
    >
      <div className="sr-only" aria-live="polite" aria-atomic="true">
        {currentPageLabel(location.pathname)}
      </div>

      {/* 移动端 iOS 26 风格悬浮胶囊顶栏：底部柔和渐隐遮罩 + 独立玻璃胶囊，滚动后渐显当前页标题 */}
      <header className="pointer-events-none fixed inset-x-0 top-0 z-30 pt-[calc(var(--safe-top)+0.625rem)] md:hidden">
        <div
          aria-hidden="true"
          className={cn(
            'mobile-top-scrim pointer-events-none absolute inset-x-0 top-0 h-[calc(var(--safe-top)+4.75rem)] transition-opacity duration-200 motion-reduce:transition-none',
            mobileScrolled ? 'opacity-100' : 'opacity-85',
          )}
        />
        <div className="relative flex h-11 items-center justify-between gap-2 px-3">
          <button
            type="button"
            onClick={() => setOpen(true)}
            className="liquid-pill pointer-events-auto inline-flex h-10 w-10 shrink-0 items-center justify-center rounded-full text-paper transition active:scale-95 motion-reduce:transition-none"
            aria-label="打开菜单"
          >
            <Menu size={18} />
          </button>
          <button
            type="button"
            onClick={scrollToTop}
            tabIndex={mobileScrolled ? 0 : -1}
            aria-hidden={!mobileScrolled}
            className={cn(
              'liquid-pill min-w-0 max-w-[60vw] truncate rounded-full px-3.5 py-1.5 text-sm font-medium text-paper transition duration-200 motion-reduce:transition-none',
              mobileScrolled
                ? 'pointer-events-auto translate-y-0 opacity-100 active:scale-95'
                : 'pointer-events-none -translate-y-1 opacity-0',
            )}
          >
            {currentPageLabel(location.pathname)}
          </button>
          <button
            type="button"
            onClick={() => setPaletteOpen(true)}
            className="liquid-pill pointer-events-auto inline-flex h-10 w-10 shrink-0 items-center justify-center rounded-full text-paper transition active:scale-95 motion-reduce:transition-none"
            aria-label="搜索页面"
          >
            <Search size={17} />
          </button>
        </div>
      </header>

      <div
        className={cn(
          'fixed inset-0 z-40 bg-black/60 transition-opacity duration-300 md:hidden',
          open ? 'opacity-100' : 'pointer-events-none opacity-0',
        )}
        onClick={() => setOpen(false)}
        aria-hidden="true"
      />

      <aside
        aria-hidden={!isDesktop && !open ? true : undefined}
        inert={!isDesktop && !open ? true : undefined}
        className={cn(
          'safe-area-drawer fixed inset-y-0 left-0 z-50 flex w-72 max-w-[80vw] flex-col border-r border-line bg-panel transition-transform duration-300 ease-out',
          'md:static md:z-auto md:h-svh md:w-auto md:max-w-none md:translate-x-0 md:overflow-hidden md:bg-panel/80',
          open ? 'translate-x-0' : '-translate-x-full',
        )}
      >
        {/* 移动抽屉头部 */}
        <div className="flex items-center gap-2 border-b border-line px-3 py-3 md:hidden">
          <span className={BRAND_TILE} aria-hidden="true">
            PD
          </span>
          <div className="min-w-0 flex-1">
            <div className="truncate text-sm font-semibold">AI一体化服务平台</div>
            <div className="font-mono text-[10px] tracking-[0.22em] text-mist-soft">PIVOT DESK</div>
          </div>
          <button
            type="button"
            onClick={() => setOpen(false)}
            className="inline-flex min-h-11 min-w-11 items-center justify-center text-mist hover:text-paper"
            aria-label="关闭菜单"
          >
            <X size={20} />
          </button>
        </div>

        {/* 桌面/平板品牌区 */}
        <div className={cn('hidden shrink-0 border-b border-line md:block', collapsed ? 'lg:px-3 lg:py-3' : 'px-3 py-3')}>
          <div className={cn('hidden items-center gap-2 lg:flex', collapsed && 'lg:hidden')}>
            <span className={BRAND_TILE} aria-hidden="true">
              PD
            </span>
            <div className="min-w-0 flex-1">
              <div className="truncate text-sm font-semibold">AI一体化服务平台</div>
              <div className="font-mono text-[10px] tracking-[0.22em] text-mist-soft">PIVOT DESK</div>
            </div>
            <button
              type="button"
              onClick={() => setCollapsed(true)}
              className="inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-md text-mist-soft transition hover:bg-elevate hover:text-paper"
              aria-label="折叠侧栏"
              title="折叠侧栏"
            >
              <PanelLeftClose size={16} aria-hidden="true" />
            </button>
          </div>
          <button
            type="button"
            onClick={() => {
              if (collapsed) setCollapsed(false)
            }}
            aria-label={collapsed ? '展开侧栏' : 'PIVOT DESK'}
            title={collapsed ? '展开侧栏' : 'PIVOT DESK'}
            className={cn(
              'mx-auto flex h-10 w-10 items-center justify-center rounded-lg border border-signal/30 bg-signal/10 font-mono text-[11px] tracking-[0.18em] text-signal transition hover:border-signal/60 hover:bg-signal/15',
              collapsed ? 'lg:flex' : 'lg:hidden',
            )}
          >
            PD
          </button>
          <button
            type="button"
            onClick={() => setPaletteOpen(true)}
            className={cn(
              'mt-3 hidden w-full items-center gap-2 rounded-lg border border-line bg-ink/60 px-2.5 py-2 text-left text-xs text-mist-soft transition hover:border-line-strong hover:text-paper lg:flex',
              collapsed && 'lg:hidden',
            )}
            aria-label="搜索页面（⌘K）"
          >
            <Search size={14} aria-hidden="true" />
            <span className="flex-1">搜索页面</span>
            <kbd className="rounded border border-line px-1 py-0.5 font-mono text-[10px]">⌘K</kbd>
          </button>
        </div>

        {/* 移动抽屉搜索 */}
        <div className="px-3 pt-3 md:hidden">
          <div className="relative">
            <Search size={15} className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-mist" aria-hidden="true" />
            <Input
              value={drawerQuery}
              onChange={(event) => setDrawerQuery(event.target.value)}
              placeholder="搜索功能"
              aria-label="搜索功能"
              className="pl-9"
            />
          </div>
        </div>

        <nav
          className="nav-rail flex min-h-0 flex-1 flex-col overflow-y-auto overscroll-contain px-3 py-2"
          aria-label="主导航"
        >
          {!normalizedQuery && favoriteLinks.length ? (
            <div className="flex flex-col" data-active-group={favoritesActive ? 'true' : undefined}>
              <div
                className={cn(
                  'flex items-center gap-1.5 px-2.5 pb-1 pt-3 text-[11px] uppercase tracking-[0.16em] text-signal md:hidden',
                  collapsed ? 'lg:hidden' : 'lg:flex',
                )}
              >
                <Star size={11} className="fill-current" aria-hidden="true" />
                我的收藏
              </div>
              <div className="flex flex-col gap-1">
                {favoriteLinks.map((link) => (
                  <SidebarNavItem
                    key={link.to}
                    link={link}
                    collapsed={collapsed}
                    favorite
                    onToggleFavorite={toggleNavFavorite}
                    onNavigate={() => setOpen(false)}
                  />
                ))}
              </div>
              <div className="mx-3 my-2.5 hidden border-t border-line/70 md:block" aria-hidden="true" />
            </div>
          ) : null}
          {visibleGroups.map((group, index) => {
            // 搜索时强制展开；图标轨（md）没有分组标题，也必须让所有入口可见
            const groupClosed = !normalizedQuery && closedGroups.has(group.label)
            return (
              <div
                key={group.label}
                data-active-group={activeGroup === group.label ? 'true' : undefined}
                className="flex flex-col"
              >
                <button
                  type="button"
                  onClick={() => toggleGroup(group.label)}
                  aria-expanded={!groupClosed}
                  className={cn(
                    'flex items-center justify-between gap-2 rounded-md px-2.5 pb-1 pt-3 text-[11px] uppercase tracking-[0.16em] text-mist-soft transition hover:text-paper md:hidden',
                    collapsed ? 'lg:hidden' : 'lg:flex',
                  )}
                >
                  <span>{group.label}</span>
                  <ChevronDown
                    size={12}
                    className={cn('shrink-0 transition-transform', groupClosed && '-rotate-90')}
                    aria-hidden="true"
                  />
                </button>
                {index > 0 ? (
                  <div
                    className={cn('mx-3 my-2.5 hidden border-t border-line/70 md:block', collapsed ? 'lg:block' : 'lg:hidden')}
                    aria-hidden="true"
                  />
                ) : null}
                <div
                  className={cn(
                    'flex flex-col gap-1',
                    groupClosed
                      ? collapsed
                        ? 'hidden md:flex'
                        : 'hidden md:flex lg:hidden'
                      : 'flex',
                  )}
                >
                  {group.links.map((link) => (
                    <SidebarNavItem
                      key={link.to}
                      link={link}
                      collapsed={collapsed}
                      favorite={navFavorites.includes(link.to)}
                      suppressActive={!normalizedQuery && favoritePaths.has(link.to)}
                      onToggleFavorite={toggleNavFavorite}
                      onNavigate={() => setOpen(false)}
                    />
                  ))}
                </div>
              </div>
            )
          })}
          {visiblePlazaLinks.length ? (
            <div className="mt-2 flex flex-col gap-1 md:hidden">
              <div className="px-2.5 pb-1 pt-3 text-[11px] uppercase tracking-[0.16em] text-mist-soft">MCP 广场</div>
              {visiblePlazaLinks.map((link) => (
                <NavLink
                  key={link.to}
                  to={link.to}
                  onClick={() => setOpen(false)}
                  className="flex items-center gap-2.5 rounded-lg px-2.5 py-2 text-sm text-mist transition-colors hover:bg-elevate hover:text-paper"
                >
                  <link.icon size={18} className="shrink-0" />
                  <span className="truncate">{link.label}</span>
                </NavLink>
              ))}
            </div>
          ) : null}
          {!visibleGroups.length && !visiblePlazaLinks.length ? (
            <div className="px-3 py-6 text-center text-sm text-mist">没有匹配的功能</div>
          ) : null}
        </nav>

        <div
          className={cn(
            'flex shrink-0 items-center justify-between gap-1 border-t border-line bg-ink/40 px-3 pb-[calc(0.5rem+env(safe-area-inset-bottom))] pt-2 md:flex-col md:items-center md:justify-center lg:gap-0 lg:border-t-0 lg:px-2',
            collapsed ? 'lg:flex-col lg:justify-center' : 'lg:flex-row lg:justify-between',
          )}
        >
          <Button
            variant="ghost"
            className="h-10 w-10 shrink-0 justify-center p-0 text-mist lg:h-9 lg:w-9"
            onClick={() => {
              setSettingsTab('account')
              setSettingsOpen(true)
              setOpen(false)
            }}
            title="设置"
            aria-label="设置"
          >
            <Settings size={16} />
          </Button>
          <ForceUpdateButton className="h-10 w-10 shrink-0 justify-center p-0 text-mist lg:h-9 lg:w-9" title="强制更新">
            <span className="sr-only">强制更新</span>
          </ForceUpdateButton>
          <Button
            variant="ghost"
            className="h-10 w-10 shrink-0 justify-center p-0 text-mist lg:h-9 lg:w-9"
            onClick={() => setDensity((value) => (value === 'compact' ? 'comfortable' : 'compact'))}
            title={density === 'compact' ? '密度：紧凑（点击切换舒适）' : '密度：舒适（点击切换紧凑）'}
            aria-label={density === 'compact' ? '切换为舒适密度' : '切换为紧凑密度'}
            aria-pressed={density === 'compact'}
          >
            <Rows3 size={16} />
          </Button>
          <Button
            variant="ghost"
            className="h-10 w-10 shrink-0 justify-center p-0 text-mist lg:h-9 lg:w-9"
            onClick={() => chooseTheme(theme === 'dark' ? 'light' : 'dark')}
            title={theme === 'dark' ? '主题：深色（点击切换浅色）' : '主题：浅色（点击切换深色）'}
            aria-label={theme === 'dark' ? '切换为浅色主题' : '切换为深色主题'}
          >
            {theme === 'dark' ? <Sun size={16} /> : <Moon size={16} />}
          </Button>
          <Button
            variant="ghost"
            className="hidden h-10 w-10 shrink-0 justify-center p-0 text-mist md:inline-flex lg:hidden"
            onClick={() => setPaletteOpen(true)}
            title="搜索页面（⌘K）"
            aria-label="搜索页面"
          >
            <Search size={16} />
          </Button>
          <Button
            variant="ghost"
            className="hidden h-10 w-10 shrink-0 justify-center p-0 text-mist md:inline-flex lg:h-9 lg:w-9"
            onClick={() => setCollapsed((value) => !value)}
            title={collapsed ? '展开侧栏' : '折叠侧栏'}
            aria-label={collapsed ? '展开侧栏' : '折叠侧栏'}
            aria-expanded={!collapsed}
          >
            {collapsed ? <PanelLeftOpen size={16} /> : <PanelLeftClose size={16} />}
          </Button>
          <Button
            variant="ghost"
            className="h-10 w-10 shrink-0 justify-center p-0 text-mist lg:h-9 lg:w-9"
            onClick={() => void logout()}
            title="退出登录"
            aria-label="退出登录"
          >
            <LogOut size={16} />
          </Button>
        </div>
      </aside>
      {settingsOpen ? (
        <SettingsDialog tab={settingsTab} onTab={setSettingsTab} onClose={() => setSettingsOpen(false)} />
      ) : null}

      <main
        ref={mainRef}
        data-app-scroll
        className="min-w-0 overflow-x-clip bg-ink px-4 pb-[calc(var(--app-tab)+env(safe-area-inset-bottom)+1rem)] pt-[calc(var(--app-header)+var(--safe-top)+0.75rem)] md:h-svh md:overflow-y-auto md:px-6 md:pb-6 md:pt-6 lg:px-8"
      >
        <PageContainer>
          {/* 按一级路径分组：/info 与 /info/:id 共用一次过渡，避免打开详情时重挂载瀑布流 */}
          <PageTransition key={location.pathname.split('/')[1] || 'home'}>
            <Outlet />
          </PageTransition>
        </PageContainer>
      </main>

      {/* 移动端 iOS 26 风格悬浮玻璃胶囊底栏：底部柔和渐隐 + 弹簧滑动选中气泡 */}
      {tabLinks.length > 0 ? (
        <nav
          aria-label="底部导航"
          className="pointer-events-none fixed inset-x-0 bottom-0 z-30 px-3 pb-[max(0.625rem,env(safe-area-inset-bottom))] pt-2 md:hidden"
        >
          <div
            aria-hidden="true"
            className="mobile-bottom-scrim pointer-events-none absolute inset-x-0 bottom-0 h-[calc(var(--app-tab)+env(safe-area-inset-bottom)+1rem)]"
          />
          <div className="liquid-dock pointer-events-auto relative mx-auto flex h-[3.625rem] max-w-md items-center gap-0.5 rounded-full p-1">
            {tabLinks.map((link) => {
              const active = activeBottomTab === link.to
              return (
                <NavLink
                  key={link.to}
                  to={link.to}
                  state={link.to === '/' ? { explicitHome: true } : undefined}
                  end={link.to === '/' || link.to === '/benchmark'}
                  onClick={() => setOpen(false)}
                  className={cn(
                    'relative flex h-full min-w-0 flex-1 flex-col items-center justify-center gap-1 rounded-full px-1 text-[11px] font-medium leading-none transition-colors active:scale-95 motion-reduce:transition-none',
                    active ? 'text-signal' : 'text-mist hover:text-paper',
                  )}
                >
                  {active ? (
                    <motion.span
                      layoutId={reduceMotion ? undefined : 'mobile-tab-pill'}
                      transition={{ type: 'spring', stiffness: 460, damping: 34, mass: 0.7 }}
                      className="liquid-tab-active pointer-events-none absolute inset-0 rounded-full"
                      aria-hidden="true"
                    />
                  ) : null}
                  <link.icon size={18} className="relative z-10 shrink-0" aria-hidden="true" />
                  <span className="relative z-10 max-w-full truncate">{link.shortLabel ?? link.label}</span>
                </NavLink>
              )
            })}
          </div>
        </nav>
      ) : null}


      <CommandPalette open={paletteOpen} onClose={() => setPaletteOpen(false)} />
      <AssistantRoot />
    </div>
  )
}
