import { realpathSync } from 'node:fs'
import vue from '@vitejs/plugin-vue'
import { defineConfig } from 'vitest/config'
import { fileURLToPath, URL } from 'node:url'

const src = realpathSync.native(fileURLToPath(new URL('./src', import.meta.url)))

export default defineConfig({
  plugins: [vue()],
  resolve: {
    alias: {
      '@': src,
    },
  },
  test: {
    environment: 'node',
    // Vitest matches absolute paths. A leading ** skips hidden worktree directories.
    testTransformMode: {
      web: ['DriveAccountAuthDialog', 'Dl302PolicyV2', 'Dl302Beta18JobsAndTuning', 'LibraryHealthSection', 'NasFrontend', 'NasRoundTwo', 'NasRoundThree', 'NasRoundFour', 'BackupAndImport', 'r7Fixes', 'r8ModalGuards', 'organizeRunDrawerBatch', 'TaskExecutionLogDialog']
        .map(name => `${src.replaceAll('\\', '/')}/**/${name}.spec.ts`),
    },
    include: ['src/**/*.spec.ts', 'src/**/*.test.ts'],
  },
})
