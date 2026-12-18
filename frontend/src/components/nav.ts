import {
  Activity,
  BookOpen,
  Download,
  FileText,
  Film,
  Gauge,
  History,
  Globe,
  Image,
  KeyRound,
  Layers3,
  MessageSquareText,
  Mic,
  Newspaper,
  Package,
  PackageOpen,
  Palette,
  RadioTower,
  ScrollText,
  Search,
  ServerCog,
  Shapes,
  Shield,
  ShieldCheck,
  Shirt,
  Sparkles,
  Store,
  Timer,
  Trophy,
  UserRound,
  Users,
} from 'lucide-react'
import type { LucideIcon } from 'lucide-react'

export type NavLink = {
  to: string
  label: string
  /** 移动端底部 Tab 紧凑文案；缺省回退到 label */
  shortLabel?: string
  icon: LucideIcon
  /** 命令面板 / 抽屉搜索的补充关键词 */
  keywords?: string
  /** 进入该页面所需的权限码；缺省表示任何已登录账号可见 */
  perm?: string
}

export type NavGroup = {
  label: string
  links: NavLink[]
}

/** 侧栏分组：PC 分组折叠、平板图标轨、移动抽屉与 ⌘K 共用同一份配置。 */
export const NAV_GROUPS: NavGroup[] = [
  {
    label: '网关',
    links: [
      { to: '/', label: '概览', shortLabel: '概览', icon: Activity, keywords: 'dashboard 首页 总览', perm: 'dashboard:view' },
      { to: '/accounts', label: '上游账号', shortLabel: '账号', icon: RadioTower, keywords: 'accounts 账号 上游', perm: 'accounts:view' },
      { to: '/agents', label: '网关代理', shortLabel: '代理', icon: ServerCog, keywords: 'agent 代理 网关', perm: 'agents:view' },
      { to: '/keys', label: 'API Key', shortLabel: 'Key', icon: KeyRound, keywords: 'key 密钥 令牌', perm: 'keys:view' },
      { to: '/logs', label: '记录审计', shortLabel: '记录', icon: MessageSquareText, keywords: 'logs 请求 日志 审计', perm: 'logs:view' },
    ],
  },
  {
    label: '模型',
    links: [
      { to: '/benchmark', label: '模型测速', icon: Gauge, keywords: 'benchmark 测速', perm: 'benchmark:view' },
      { to: '/benchmark/history', label: '测速历史', icon: History, keywords: 'benchmark history 历史', perm: 'benchmark_history:view' },
      { to: '/leaderboard', label: '模型榜', icon: Trophy, keywords: 'leaderboard 榜单', perm: 'leaderboard:view' },
    ],
  },
  {
    label: '内容',
    links: [
      { to: '/info', label: '资讯收集', icon: Newspaper, keywords: 'info 资讯 采集', perm: 'info:view' },
      { to: '/image-gen', label: '图片生成', icon: Image, keywords: 'image 图片 生成', perm: 'image_gen:view' },
      { to: '/video-gen', label: '视频生成', icon: Film, keywords: 'video 视频 生成', perm: 'video_gen:view' },
      { to: '/offline', label: '离线下载', icon: PackageOpen, keywords: 'offline 下载', perm: 'offline:view' },
    ],
  },
  {
    label: '平台',
    links: [
      { to: '/skills', label: 'Skills', icon: Sparkles, keywords: 'skill 技能', perm: 'skills:view' },
      { to: '/security', label: '安全中心', icon: Shield, keywords: 'security 安全 审计 登录 异常', perm: 'security:view' },
      { to: '/mcp-plaza', label: 'MCP 广场', icon: Store, keywords: 'mcp 广场 能力 服务目录', perm: 'mcp_catalog:view' },
      { to: '/tools', label: '工具中心', icon: Download, keywords: 'tools 工具', perm: 'tools:view' },
      { to: '/jobs', label: '定时任务', icon: Timer, keywords: 'jobs 任务 定时', perm: 'jobs:view' },
      { to: '/voice', label: '语音房', icon: Mic, keywords: 'voice 语音', perm: 'voice:view' },
    ],
  },
  {
    label: '系统',
    links: [
      { to: '/users', label: '用户管理', icon: Users, keywords: 'user 用户 账号 管理员', perm: 'users:view' },
      { to: '/roles', label: '角色管理', icon: ShieldCheck, keywords: 'role 角色 权限', perm: 'roles:view' },
    ],
  },
]

export const SKILL_BUNDLES_LINK: NavLink = {
  to: '/skills/bundles',
  label: 'Skills 组合包',
  shortLabel: '组合包',
  icon: Package,
  keywords: 'skill bundle 组合包 打包',
  perm: 'skill_bundles:view',
}

/** 二级管理页：默认不在侧栏重复展示，但支持全局搜索、底部 Tab 与独立权限兜底进入。 */
export const SUB_PAGE_LINKS: NavLink[] = [
  { to: '/info/sources', label: '资讯源', shortLabel: '资讯源', icon: Newspaper, keywords: 'info sources 资讯源 采集源', perm: 'info:view' },
  SKILL_BUNDLES_LINK,
]

/** 按权限过滤导航（侧栏、移动 Tab、命令面板共用）。 */
export function filterNavLinks<T extends { perm?: string }>(links: T[], can: (code?: string) => boolean): T[] {
  return links.filter((link) => can(link.perm))
}

export function filterNavGroups(groups: NavGroup[], can: (code?: string) => boolean): NavGroup[] {
  const needStandaloneBundles = !can('skills:view') && can('skill_bundles:view')
  return groups
    .map((group) => {
      const filtered = filterNavLinks(group.links, can)
      if (needStandaloneBundles && group.label === '平台') {
        filtered.unshift(SKILL_BUNDLES_LINK)
      }
      return { ...group, links: filtered }
    })
    .filter((group) => group.links.length > 0)
}

export const NAV_LINKS: NavLink[] = NAV_GROUPS.flatMap((group) => group.links)

/** 广场平台 Tab 顺序（与 McpPlazaLayout 一致）。 */
export const MCP_PLAZA_TABS: NavLink[] = [
  { to: '/mcp-plaza/keys', label: 'MCP Key', shortLabel: 'MCP Key', icon: KeyRound, keywords: 'mcp key 密钥 令牌', perm: 'mcp_keys:view' },
  { to: '/mcp-plaza/catalog', label: '服务目录', shortLabel: '目录', icon: Store, keywords: 'mcp catalog 服务目录 广场', perm: 'mcp_catalog:view' },
  { to: '/mcp-plaza/external', label: '外部 SDK 服务', shortLabel: '外部SDK', icon: Layers3, keywords: 'mcp external 外部 sdk 服务', perm: 'mcp_external:view' },
  { to: '/mcp-plaza/calls', label: 'MCP 调用记录', shortLabel: '调用', icon: ScrollText, keywords: 'mcp calls 调用 日志', perm: 'mcp_calls:view' },
]

/** 广场能力页：不进侧栏，但全局搜索（⌘K / 抽屉）与底部 Tab 能直接跳转。 */
export const PLAZA_APP_LINKS: NavLink[] = [
  ...MCP_PLAZA_TABS,
  { to: '/mcp-plaza/knowledge', label: '知识库', shortLabel: '知识库', icon: BookOpen, keywords: 'mcp knowledge 知识库 检索', perm: 'mcp_knowledge:view' },
  { to: '/mcp-plaza/docparse', label: '文档转 Markdown', shortLabel: '文档解析', icon: FileText, keywords: 'mcp docparse 文档 解析 markdown', perm: 'mcp_docparse:view' },
  { to: '/mcp-plaza/sites', label: '站点部署', shortLabel: '站点', icon: Globe, keywords: 'mcp site 站点 部署 预览', perm: 'mcp_sites:view' },
  { to: '/mcp-plaza/douyin', label: '抖音视频下载', shortLabel: '抖音', icon: Download, keywords: 'mcp douyin 抖音 下载', perm: 'mcp_douyin:view' },
  { to: '/mcp-plaza/pexafy', label: 'Pexafy 图片搜索', shortLabel: 'Pexafy', icon: Search, keywords: 'mcp pexafy 图片 搜索 素材', perm: 'mcp_pexafy:view' },
  { to: '/mcp-plaza/deepseek-web', label: 'DeepSeek 网页搜索', shortLabel: 'DS搜索', icon: Globe, keywords: 'mcp deepseek web 网页 搜索', perm: 'mcp_deepseek:view' },
  { to: '/mcp-plaza/deepseek-asr', label: 'DeepSeek 语音识别', shortLabel: 'DS语音', icon: Mic, keywords: 'mcp deepseek asr 语音 识别', perm: 'mcp_deepseek:view' },
  { to: '/mcp-plaza/deepseek-tts', label: 'DeepSeek 语音合成', shortLabel: 'DS合成', icon: Mic, keywords: 'mcp deepseek tts 语音 合成', perm: 'mcp_deepseek:view' },
  { to: '/mcp-plaza/deepseek-ocr', label: 'DeepSeek OCR', shortLabel: 'DS OCR', icon: FileText, keywords: 'mcp deepseek ocr 文字 识别', perm: 'mcp_deepseek:view' },
  { to: '/mcp-plaza/portraits', label: '人像参考库', shortLabel: '人像', icon: Image, keywords: 'mcp portrait 人像 参考图 发型', perm: 'mcp_portraits:view' },
  { to: '/mcp-plaza/poses', label: '姿势参考库', shortLabel: '姿势', icon: UserRound, keywords: 'mcp pose 姿势 参考图', perm: 'mcp_poses:view' },
  { to: '/mcp-plaza/costumes', label: '服装参考库', shortLabel: '服装', icon: Shirt, keywords: 'mcp costume 服装 穿搭 参考图', perm: 'mcp_costumes:view' },
  { to: '/mcp-plaza/handdraws', label: '手绘风格库', shortLabel: '手绘', icon: Palette, keywords: 'mcp handdraw 手绘 风格 插画', perm: 'mcp_handdraws:view' },
  { to: '/mcp-plaza/diagrams', label: '图表生成', shortLabel: '图表', icon: Shapes, keywords: 'mcp diagram 图表 archify', perm: 'mcp_diagrams:view' },
  { to: '/mcp-plaza/generation', label: '图片 / 视频生成配置', shortLabel: '生成配置', icon: Sparkles, keywords: 'mcp generation 生成 供应商 模型', perm: 'generation:settings' },
  { to: '/mcp-plaza/info-report', label: '资讯上报', shortLabel: '资讯上报', icon: Newspaper, keywords: 'mcp info 资讯 上报', perm: 'mcp_info:view' },
]

export const SEARCH_LINKS: NavLink[] = [...NAV_LINKS, ...SUB_PAGE_LINKS, ...PLAZA_APP_LINKS]

/** 移动端底部 Tab 的内置默认；用户未保存个人配置且管理员未设默认时使用。 */
export const BUILTIN_TAB_PATHS = ['/', '/accounts', '/keys', '/logs', '/skills']

export const TAB_LINKS: NavLink[] = [
  { to: '/', label: '概览', shortLabel: '概览', icon: Activity, perm: 'dashboard:view' },
  { to: '/accounts', label: '上游账号', shortLabel: '账号', icon: RadioTower, perm: 'accounts:view' },
  { to: '/keys', label: 'API Key', shortLabel: 'Key', icon: KeyRound, perm: 'keys:view' },
  { to: '/logs', label: '记录审计', shortLabel: '记录', icon: MessageSquareText, perm: 'logs:view' },
  { to: '/skills', label: 'Skills', shortLabel: 'Skills', icon: Sparkles, perm: 'skills:view' },
]

const LEGACY_TAB_ALIASES: Record<string, string> = {
  '/mcp-plaza/docs': '/mcp-plaza/keys',
}

export function canonicalTabPath(path: string): string {
  return LEGACY_TAB_ALIASES[path] ?? path
}

export function linksForPaths(paths: string[], pool: NavLink[] = SEARCH_LINKS): NavLink[] {
  const byPath = new Map(pool.map((link) => [link.to, link]))
  const picked: NavLink[] = []
  for (const raw of paths) {
    const link = byPath.get(canonicalTabPath(raw))
    if (link && !picked.some((item) => item.to === link.to)) picked.push(link)
  }
  return picked
}

export function fallbackTabLinks(can: (code?: string) => boolean, max = 5): NavLink[] {
  const builtin = filterNavLinks(TAB_LINKS, can)
  if (builtin.length) return builtin.slice(0, max)
  const nav = filterNavLinks(NAV_LINKS, can)
  if (nav.length) return nav.slice(0, max)
  return filterNavLinks([...SUB_PAGE_LINKS, ...PLAZA_APP_LINKS], can).slice(0, max)
}

export function isPathActive(to: string, pathname: string) {
  if (to === '/') return pathname === '/'
  if (to === '/benchmark') return pathname === '/benchmark'
  if (to === '/skills') return pathname === '/skills' || (pathname.startsWith('/skills/') && !pathname.startsWith('/skills/bundles'))
  if (to === '/info') return pathname === '/info' || (pathname.startsWith('/info/') && !pathname.startsWith('/info/sources'))
  return pathname === to || pathname.startsWith(`${to}/`)
}

/**
 * 底部 Tab 激活判定：当多个 Tab 存在前缀重叠（例如 `/mcp-plaza` 与 `/mcp-plaza/keys`）时，
 * 只高亮路径最具体（最长）的一项，避免同时渲染多个 `layoutId` 气泡导致动画错乱。
 */
export function activeTabPath(links: Pick<NavLink, 'to'>[], pathname: string): string | null {
  let winner: string | null = null
  for (const link of links) {
    if (!isPathActive(link.to, pathname)) continue
    if (winner === null || link.to.length > winner.length) {
      winner = link.to
    }
  }
  return winner
}

/** MCP 广场内当前账号第一个有权限访问的入口（避免无 mcp_keys:view 时跳 /mcp-plaza/keys 陷入循环）。 */
export function firstMcpPlazaPath(can: (code?: string) => boolean): string | null {
  return MCP_PLAZA_TABS.find((tab) => can(tab.perm))?.to ?? null
}

/**
 * 当前账号有权限访问的第一个页面（优先侧栏主导航，其次二级页与广场能力页）。
 * 当命中 `/mcp-plaza` 时直接解析到广场内首个可访问子 Tab，避免无 `mcp_keys:view` 时来回跳转。
 */
export function firstAccessibleLink(can: (code?: string) => boolean): NavLink | null {
  const primary = NAV_LINKS.find((link) => can(link.perm))
  if (primary) {
    if (primary.to === '/mcp-plaza') {
      const plazaTab = MCP_PLAZA_TABS.find((tab) => can(tab.perm))
      return plazaTab ?? primary
    }
    return primary
  }
  return [...SUB_PAGE_LINKS, ...PLAZA_APP_LINKS].find((link) => can(link.perm)) ?? null
}

export function firstAccessiblePath(can: (code?: string) => boolean): string | null {
  return firstAccessibleLink(can)?.to ?? null
}

export function currentPageLabel(pathname: string) {
  const ranked = [...SEARCH_LINKS].sort((left, right) => right.to.length - left.to.length)
  const match = ranked.find((link) => isPathActive(link.to, pathname))
  return match?.label ?? '控制台'
}
