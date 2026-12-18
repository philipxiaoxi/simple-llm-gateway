import { useEffect, useState } from 'react'

/** 订阅媒体查询：桌面端内联筛选、移动端折叠为底部面板时用它切换渲染。 */
export function useMediaQuery(query: string) {
  const [matches, setMatches] = useState(() => {
    if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return false
    return window.matchMedia(query).matches
  })

  useEffect(() => {
    if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return
    const media = window.matchMedia(query)
    const update = () => setMatches(media.matches)
    update()
    if (typeof media.addEventListener === 'function') {
      media.addEventListener('change', update)
      return () => media.removeEventListener('change', update)
    }
    // 兼容 Safari 13 及旧版移动 WebView
    media.addListener(update)
    return () => media.removeListener(update)
  }, [query])

  return matches
}
