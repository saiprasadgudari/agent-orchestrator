#!/bin/bash
set -e

# Resolve project root (hooks/ is one level down from project root)
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR"

cat | npx tsx skill-activation-prompt.ts
