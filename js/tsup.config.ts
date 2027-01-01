// SPDX-FileCopyrightText: 2026 LiveKit, Inc.
//
// SPDX-License-Identifier: Apache-2.0
import { readFileSync } from 'node:fs';
import { defineConfig } from 'tsup';

const pkg = JSON.parse(readFileSync('package.json', 'utf-8'));

// The build of livekit/agents-js, where this folder is plugins/vartaloop.
export default defineConfig({
  entry: ['src/**/*.ts', '!src/**/*.test.ts'],
  format: ['cjs', 'esm'],
  splitting: false,
  sourcemap: true,
  dts: false, // tsc writes the declarations, see the build script
  clean: true,
  target: 'node22',
  bundle: false,
  shims: true,
  define: {
    __PACKAGE_NAME__: JSON.stringify(pkg.name),
    __PACKAGE_VERSION__: JSON.stringify(pkg.version),
  },
  plugins: [
    {
      // a .cjs file has to require the .cjs version of its neighbours
      name: 'fix-cjs-imports',
      renderChunk(code) {
        if (this.format !== 'cjs') return;
        return { code: code.replace(/require\((['"])(\.[^'"]+)\.js\1\)/g, 'require($1$2.cjs$1)') };
      },
    },
  ],
});
