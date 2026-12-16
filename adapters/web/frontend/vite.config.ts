// Vite builds the React frontend mounted under /web/.
import react from '@vitejs/plugin-react';
import tailwindcss from '@tailwindcss/vite';
import { defineConfig } from 'vite';

export default defineConfig(({ mode }) => ({
  base: mode === 'standalone' ? '/' : '/web/',
  build: { outDir: mode === 'standalone' ? 'dist-standalone' : 'dist' },
  define: { __STANDALONE__: JSON.stringify(mode === 'standalone') },
  plugins: [react(), tailwindcss()],
}));
