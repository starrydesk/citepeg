import { defineConfig, type Plugin } from 'vite'
import react from '@vitejs/plugin-react'

const backendPort = process.env.PAPERPILOT_BACKEND_PORT || '8000'
const sessionToken = process.env.PAPERPILOT_SESSION_TOKEN || ''

/**
 * 开发态内存引导插件：仅在内存中将父进程动态生成的会话上下文注入 HTML 响应，
 * 零磁盘落盘、零控制台打印，严格遵循敏感凭据保护红线。
 */
function paperpilotRuntimeBootstrap(): Plugin {
  return {
    name: 'paperpilot-runtime-bootstrap',
    transformIndexHtml(html) {
      if (!sessionToken) return html
      const payload = JSON.stringify({ sessionToken })
      return html.replace(
        '</head>',
        `<script>window.__PAPERPILOT_RUNTIME__ = ${payload};</script>\n</head>`,
      )
    },
  }
}

export default defineConfig({
  plugins: [react(), paperpilotRuntimeBootstrap()],
  optimizeDeps: {
    include: ['citeproc'],
  },
  server: {
    host: '127.0.0.1',
    port: Number(process.env.PAPERPILOT_FRONTEND_PORT || 5173),
    strictPort: false,
    proxy: {
      '/api': {
        target: `http://127.0.0.1:${backendPort}`,
        changeOrigin: true,
      },
    },
  },
})
