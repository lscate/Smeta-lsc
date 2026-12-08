import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'

// The dev server talks to the API through a proxy so the browser sees one origin and
// no CORS preflight is involved during development.
export default defineConfig({
  plugins: [vue()],
  server: {
    host: '127.0.0.1',
    port: 5173,
    proxy: {
      '/api': { target: 'http://127.0.0.1:8900', changeOrigin: true },
    },
  },
})
