import { defineConfig, loadEnv } from 'vite'
import react from '@vitejs/plugin-react'
import path from 'node:path'

// https://vite.dev/config/
export default defineConfig(({ mode }) => {
  // Ports live in the repo-root .env so backend and frontend read the same values.
  const env = loadEnv(mode, path.resolve(import.meta.dirname, '..'), '')

  const frontendPort = Number(env.PORT_FRONTEND) || 5173
  const backendPort = Number(env.PORT_BACKEND) || 8001

  return {
    plugins: [react()],
    server: {
      port: frontendPort,
      strictPort: true,
      // Same-origin API path, used when the UI is opened over HTTPS
      // (e.g. through `tailscale serve`), where calling http://host:8001
      // directly would be blocked as mixed content.
      proxy: {
        '/api': {
          target: `http://127.0.0.1:${backendPort}`,
          changeOrigin: false,
        },
      },
    },
    preview: {
      port: frontendPort,
      strictPort: true,
    },
    define: {
      __BACKEND_PORT__: JSON.stringify(String(backendPort)),
    },
  }
})
