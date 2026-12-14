import { fileURLToPath, URL } from 'node:url'
import tailwindcss from '@tailwindcss/vite'
import react from '@vitejs/plugin-react'
import { defineConfig } from 'vite'
import { VitePWA } from 'vite-plugin-pwa'

// 后端地址可用 VITE_BACKEND_TARGET 覆盖（默认沿用 8000，便于在 8000 被占用时换端口开发）
const backendTarget = process.env.VITE_BACKEND_TARGET || 'http://127.0.0.1:8000'

export default defineConfig({
  resolve: {
    alias: {
      '@': fileURLToPath(new URL('./src', import.meta.url)),
    },
  },
  plugins: [
    react(),
    tailwindcss(),
    VitePWA({
      registerType: 'autoUpdate',
      injectRegister: false,
      // 图标由浏览器按需请求：includeAssets / includeManifestIcons 会以
      // additionalManifestEntries 的形式加入预缓存，globIgnores 拦不住，故一并关闭。
      includeAssets: [],
      includeManifestIcons: false,
      manifest: {
        name: 'AI一体化服务平台',
        short_name: 'AI一体化服务平台',
        description: 'AI一体化服务平台',
        theme_color: '#0b0d11',
        background_color: '#0b0d11',
        display: 'standalone',
        start_url: '/',
        scope: '/',
        icons: [
          {
            src: 'pwa-192x192.png',
            sizes: '192x192',
            type: 'image/png',
          },
          {
            src: 'pwa-512x512.png',
            sizes: '512x512',
            type: 'image/png',
            purpose: 'any maskable',
          },
        ],
      },
      workbox: {
        // index.html 也进预缓存，作为离线导航的兜底外壳
        globPatterns: ['**/*.{js,css,html,svg,png,woff2}'],
        // 图标体积大且浏览器会自行请求，不进预缓存
        globIgnores: [
          '**/pwa-*.png',
          '**/apple-touch-icon.png',
          '**/favicon.png',
          '**/favicon.ico',
          '**/favicon.svg',
        ],
        navigateFallback: '/index.html',
        // NavigationRoute 会接管 scope 内所有文档导航。托管站点是后端静态目录，
        // 不是前端路由；不排除就会被预缓存的管理端 index.html 劫持成黑屏。
        navigateFallbackDenylist: [
          /^\/sites\//,
          /^\/api\//,
          /^\/auth\/oidc\/login(\?|$)/,
          /^\/v1\//,
          /^\/mcp(\/|$)/,
          /^\/anthropic\//,
          /^\/health$/,
        ],
        cleanupOutdatedCaches: true,
        skipWaiting: true,
        clientsClaim: true,
        // 导航由预缓存的 index.html 外壳接管（NavigationRoute 先注册且先匹配），
        // 这里不再配置 NetworkFirst，避免留下一段永远不会执行的规则。
      },
    }),
  ],
  build: {
    rolldownOptions: {
      output: {
        // 业务代码改版不失效的公共依赖 chunk
        codeSplitting: {
          groups: [
            // 播放器只在公开分享/详情页动态加载，单独成块避免混入常驻 vendor
            { name: 'xgplayer', test: /[\\/]node_modules[\\/]xgplayer[\\/]/ },
            // 图表库只被概览页动态导入，独立成块后不随主导航一起加载
            { name: 'echarts', test: /[\\/]node_modules[\\/](echarts|zrender)[\\/]/ },
            // shadcn/ui 依赖与动画库版本稳定，单独成块便于长期缓存
            { name: 'radix', test: /[\\/]node_modules[\\/]@radix-ui[\\/]/ },
            { name: 'motion', test: /[\\/]node_modules[\\/](motion|framer-motion|motion-dom|motion-utils)[\\/]/ },
            { name: 'vendor', test: /[\\/]node_modules[\\/]/ },
          ],
        },
      },
    },
  },
  server: {
    port: 5173,
    host: '0.0.0.0',
    allowedHosts: ['.monkeycode-ai.online'],
    proxy: {
      // 语音房间走 WebSocket，必须显式打开 ws（字符串简写不会代理 upgrade）
      '/api': { target: backendTarget, changeOrigin: true, ws: true },
      '/auth/oidc/login': { target: backendTarget, changeOrigin: true },
      '/v1': backendTarget,
      '/sites': backendTarget,
      '/anthropic': backendTarget,
      '/health': backendTarget,
      '/chat': backendTarget,
      '/responses': backendTarget,
      '/models': backendTarget,
      // MCP 端点挂在 /mcp；用正则避免把前端路由 /mcp-plaza 也代理到后端
      '^/mcp(/|$)': backendTarget,
    },
  },
})
