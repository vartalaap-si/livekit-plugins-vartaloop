// SPDX-FileCopyrightText: 2026 LiveKit, Inc.
//
// SPDX-License-Identifier: Apache-2.0
// CommonJS users get the same declarations under the name their resolver looks for.
import { copyFileSync, readdirSync } from 'node:fs';

for (const file of readdirSync('dist', { recursive: true })) {
  if (file.endsWith('.d.ts')) {
    copyFileSync(`dist/${file}`, `dist/${file.replace(/\.d\.ts$/, '.d.cts')}`);
  }
}
