// SPDX-FileCopyrightText: 2026 LiveKit, Inc.
//
// SPDX-License-Identifier: Apache-2.0
import { defineConfig } from 'vitest/config';

export default defineConfig({
  define: {
    __PACKAGE_NAME__: JSON.stringify('@livekit/agents-plugin-vartaloop'),
    __PACKAGE_VERSION__: JSON.stringify('0.0.0-test'),
  },
  test: { include: ['src/**/*.test.ts'], setupFiles: ['./vitest.setup.ts'] },
});
