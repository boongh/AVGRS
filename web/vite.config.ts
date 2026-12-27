import { defineConfig, loadEnv } from 'vite';
import react from '@vitejs/plugin-react';

export default defineConfig(({ mode }) => ({
  plugins: [
    react(),
    {
      name: 'beta-entrypoint',
      transformIndexHtml: {
        order: 'pre',
        handler(html) {
          return loadEnv(mode, process.cwd()).VITE_BETA === 'true'
            ? html.replace(/\s*<!-- development head -->[\s\S]*?<!-- end development head -->/g, '')
            : html;
        },
      },
    },
  ],
  server: {
    host: '127.0.0.1',
    port: 5173,
    strictPort: false,
  },
  preview: {
    host: '127.0.0.1',
    port: 4173,
  },
}));
