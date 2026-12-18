// Vite builds the React frontend mounted under /web/.
import react from '@vitejs/plugin-react';
import tailwindcss from '@tailwindcss/vite';
import { defineConfig } from 'vite';

export default defineConfig(({ mode }) => ({
  base: mode === 'standalone' ? '/' : '/web/',
  publicDir: mode === 'chooser' ? false : 'public',
  build: mode === 'chooser' ? {
    // Isolate privileged desktop management from the chat, Android and Pages bundles.
    outDir: 'dist-chooser',
    cssCodeSplit: false,
    rollupOptions: {
      input: 'src/desktopChooser.tsx',
      output: { format: 'iife', inlineDynamicImports: true, entryFileNames: 'chooser.js', assetFileNames: 'chooser[extname]' },
    },
  } : { outDir: mode === 'standalone' ? 'dist-standalone' : 'dist' },
  define: { __STANDALONE__: JSON.stringify(mode === 'standalone') },
  plugins: [react(), tailwindcss()],
}));
