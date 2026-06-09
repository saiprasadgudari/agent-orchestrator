#!/usr/bin/env node
// Dashboard structural lint — catches footguns that ESLint can't.
// Run: node static/dashboard.lint.mjs
// Zero dependencies. Exits 0 on pass, 1 on fail.

import { readFileSync } from 'node:fs';
import { join, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';

const ROOT = join(dirname(fileURLToPath(import.meta.url)), '..');
const js = readFileSync(join(ROOT, 'static/dashboard.js'), 'utf8');
const css = readFileSync(join(ROOT, 'static/dashboard.css'), 'utf8');

let failures = 0;
function fail(msg) { console.error('\x1b[31m✗\x1b[0m ' + msg); failures++; }
function pass(msg) { console.log('\x1b[32m✓\x1b[0m ' + msg); }

// ─── Check 1: Global swap symmetry ───
// sbDrawFrame saves N vars, then restores N vars. The lists must match exactly.
function checkSwapSymmetry(fnName, savePattern, restorePattern) {
  // Find all "const save = [...]" inside the function
  const fnStart = js.indexOf('function ' + fnName + '(');
  if (fnStart < 0) { fail(`${fnName} not found`); return; }
  const fnBody = js.slice(fnStart, fnStart + 2000);

  const saveMatch = fnBody.match(/const save = \[([^\]]*)\]/);
  const restoreMatch = fnBody.match(/\[([^\]]*)\] = save/);
  if (!saveMatch) { fail(`${fnName}: no "const save = [...]" found`); return; }
  if (!restoreMatch) { fail(`${fnName}: no "[...] = save" found`); return; }

  const saveVars = saveMatch[1].replace(/\s+/g, ' ').trim();
  const restoreVars = restoreMatch[1].replace(/\s+/g, ' ').trim();

  if (saveVars === restoreVars) {
    const count = saveVars.split(',').length;
    pass(`${fnName}: swap symmetry OK (${count} vars)`);
  } else {
    fail(`${fnName}: swap MISMATCH\n  save:    [${saveVars}]\n  restore: [${restoreVars}]`);
  }
}

checkSwapSymmetry('sbDrawFrame');
checkSwapSymmetry('sbRebuildNodes');

// ─── Check 2: No stale getElementById for cached refs ───
const cachedIds = ['brain', 'session-brain', 'brain-tooltip', 'sb-tooltip'];
for (const id of cachedIds) {
  const re = new RegExp(`getElementById\\('${id}'\\)`, 'g');
  const matches = [...js.matchAll(re)];
  if (matches.length === 1) {
    pass(`getElementById('${id}'): exactly 1 (declaration only)`);
  } else if (matches.length === 0) {
    fail(`getElementById('${id}'): 0 occurrences — cached ref declaration missing`);
  } else {
    // Find line numbers for each occurrence
    const lines = matches.map(m => {
      const before = js.slice(0, m.index);
      return before.split('\n').length;
    });
    fail(`getElementById('${id}'): ${matches.length} occurrences (expected 1) — lines: ${lines.join(', ')}`);
  }
}

// ─── Check 3: CSS custom property coverage ───
// Extract :root variable values, then check for hardcoded hex in CSS
const rootBlock = css.match(/:root\s*\{([\s\S]*?)\}/);
if (rootBlock) {
  const varDefs = {};
  const varRe = /--([\w-]+)\s*:\s*(#[0-9a-fA-F]{6})\b/g;
  let m;
  while ((m = varRe.exec(rootBlock[1])) !== null) {
    varDefs[m[2].toLowerCase()] = '--' + m[1];
  }

  // Scan CSS for hardcoded hex values that match a variable
  // Skip :root block itself, skip comments, skip 8-digit hex (alpha variants)
  // Replace :root block with same number of newlines to preserve line numbers
  const rootMatch = css.match(/:root\s*\{[\s\S]*?\}/);
  const rootNewlines = rootMatch ? '\n'.repeat(rootMatch[0].split('\n').length - 1) : '';
  const cssWithoutRoot = css.replace(/:root\s*\{[\s\S]*?\}/, rootNewlines);
  const hexRe = /#([0-9a-fA-F]{6})\b(?![0-9a-fA-F])/g;
  const violations = [];
  while ((m = hexRe.exec(cssWithoutRoot)) !== null) {
    const hex = '#' + m[1].toLowerCase();
    if (varDefs[hex]) {
      // Find line number
      const before = cssWithoutRoot.slice(0, m.index);
      const line = before.split('\n').length;
      // Skip contexts where hardcoded hex is legitimate
      const lineText = cssWithoutRoot.split('\n')[line - 1] || '';
      if (lineText.includes('rgba') || lineText.includes('box-shadow') || lineText.includes('text-shadow')) continue;
      // Dark text on accent buttons (color: #0d0d0d on green bg) is semantically different from --c-bg
      if (hex === '#0d0d0d' && lineText.includes('color:')) continue;
      // Accent color used in backgrounds of active buttons/pills (hardcoded is fine)
      if (hex === '#00ff88' && lineText.includes('background')) continue;
      violations.push({ hex, varName: varDefs[hex], line });
    }
  }
  if (violations.length === 0) {
    pass('CSS: no hardcoded hex values that should use custom properties');
  } else {
    // Group by variable for readability
    const grouped = {};
    for (const v of violations) {
      (grouped[v.varName] = grouped[v.varName] || []).push(v.line);
    }
    for (const [varName, lines] of Object.entries(grouped)) {
      fail(`CSS: hardcoded hex should use var(${varName}) — lines: ${lines.join(', ')}`);
    }
  }
} else {
  fail('CSS: no :root block found');
}

// ─── Check 4: Polling timer hygiene ───
// _pollFastTimer and _pollSlowTimer must appear in both startPolling and stopPolling
const startPolling = js.match(/function startPolling\(\)\s*\{[\s\S]*?\}/);
const stopPolling = js.match(/function stopPolling\(\)\s*\{[\s\S]*?\}/);
if (startPolling && stopPolling) {
  for (const timerName of ['_pollFastTimer', '_pollSlowTimer']) {
    const inStart = startPolling[0].includes(timerName);
    const inStop = stopPolling[0].includes(timerName);
    if (inStart && inStop) {
      pass(`Polling: ${timerName} in both startPolling and stopPolling`);
    } else {
      fail(`Polling: ${timerName} missing from ${!inStart ? 'startPolling' : 'stopPolling'}`);
    }
  }
} else {
  fail('Polling: startPolling or stopPolling function not found');
}

// ─── Summary ───
console.log('');
if (failures === 0) {
  console.log('\x1b[32m✓ All checks passed\x1b[0m');
  process.exit(0);
} else {
  console.log(`\x1b[31m✗ ${failures} check(s) failed\x1b[0m`);
  process.exit(1);
}
