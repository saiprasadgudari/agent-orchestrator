#!/usr/bin/env node
// Dashboard pure-function tests — contract tests for extractable math.
// Run: node --test static/dashboard.test.mjs
// Zero dependencies (Node 20 built-in test runner).

import { describe, it } from 'node:test';
import assert from 'node:assert/strict';

// ── Copied verbatim from dashboard.js — lint script catches drift ──

function brainHash(s) { let h = 0; for (let i = 0; i < s.length; i++) { h = ((h << 5) - h) + s.charCodeAt(i); h |= 0; } return Math.abs(h); }
function brainRng(seed) { let s = seed; return () => { s = (s * 16807) % 2147483647; return (s - 1) / 2147483646; }; }

function fmtElapsed(sec) {
  const s = Math.floor(sec);
  if (s >= 86400) return Math.floor(s/86400) + 'd ' + Math.floor((s%86400)/3600) + 'h';
  if (s >= 3600) return Math.floor(s/3600) + 'h ' + Math.floor((s%3600)/60) + 'm';
  if (s >= 60) return Math.floor(s/60) + 'm ' + (s%60) + 's';
  return s + 's';
}

function _normalizePositions(pos) {
  let mnX = Infinity, mxX = -Infinity, mnY = Infinity, mxY = -Infinity, mnZ = Infinity, mxZ = -Infinity;
  for (const p of pos) {
    if (p.x < mnX) mnX = p.x; if (p.x > mxX) mxX = p.x;
    if (p.y < mnY) mnY = p.y; if (p.y > mxY) mxY = p.y;
    if (p.z < mnZ) mnZ = p.z; if (p.z > mxZ) mxZ = p.z;
  }
  const cx = (mnX + mxX) / 2, cy = (mnY + mxY) / 2, cz = (mnZ + mxZ) / 2;
  const span = Math.max(mxX - mnX, mxY - mnY, mxZ - mnZ, 0.01);
  const s = 1.8 / span;
  for (const p of pos) { p.x = (p.x - cx) * s; p.y = (p.y - cy) * s; p.z = (p.z - cz) * s; }
}

function _forceSimulate(pos, edges, nameIndex, N, iters, tempScale, tempMul) {
  const k = Math.cbrt(8 / N) * 0.6;
  for (let iter = 0; iter < iters; iter++) {
    const temp = (1 - iter / (iters * tempScale)) * k * tempMul;
    for (let i = 0; i < N; i++) {
      for (let j = i + 1; j < N; j++) {
        const dx = pos[i].x - pos[j].x, dy = pos[i].y - pos[j].y, dz = pos[i].z - pos[j].z;
        const dist = Math.max(Math.sqrt(dx * dx + dy * dy + dz * dz), 0.01);
        const f = (k * k) / dist * 0.1;
        const fx = dx / dist * f, fy = dy / dist * f, fz = dz / dist * f;
        pos[i].vx += fx; pos[i].vy += fy; pos[i].vz += fz;
        pos[j].vx -= fx; pos[j].vy -= fy; pos[j].vz -= fz;
      }
    }
    for (const e of edges) {
      const si = nameIndex[e.source], ti = nameIndex[e.target];
      if (si === undefined || ti === undefined) continue;
      const dx = pos[ti].x - pos[si].x, dy = pos[ti].y - pos[si].y, dz = pos[ti].z - pos[si].z;
      const dist = Math.max(Math.sqrt(dx * dx + dy * dy + dz * dz), 0.01);
      const w = Math.min(e.weight || 1, 8);
      const f = (dist - k) * 0.008 * w;
      const fx = dx / dist * f, fy = dy / dist * f, fz = dz / dist * f;
      pos[si].vx += fx; pos[si].vy += fy; pos[si].vz += fz;
      pos[ti].vx -= fx; pos[ti].vy -= fy; pos[ti].vz -= fz;
    }
    for (const p of pos) {
      p.vx -= p.x * 0.005; p.vy -= p.y * 0.005; p.vz -= p.z * 0.005;
      const speed = Math.sqrt(p.vx * p.vx + p.vy * p.vy + p.vz * p.vz);
      if (speed > temp) { p.vx = p.vx / speed * temp; p.vy = p.vy / speed * temp; p.vz = p.vz / speed * temp; }
      p.x += p.vx; p.y += p.vy; p.z += p.vz;
      p.vx *= 0.5; p.vy *= 0.5; p.vz *= 0.5;
    }
  }
}

const PERSP = 1800, ORIGIN_Z = -150;
function brainProject(cx, cy, bOX, bOY, bVW, bVH, rectW, rectH, curTiltX, curTiltY) {
  const sx = ((cx - bOX) / bVW) * rectW - rectW / 2;
  const sy = ((cy - bOY) / bVH) * rectH - rectH / 2;
  const ax = curTiltX * Math.PI / 180;
  const ay = curTiltY * Math.PI / 180;
  const cosX = Math.cos(ax), sinX = Math.sin(ax);
  const cosY = Math.cos(ay), sinY = Math.sin(ay);
  let z = -ORIGIN_Z;
  let y1 = sy * cosX - z * sinX;
  let z1 = sy * sinX + z * cosX;
  let x2 = sx * cosY + z1 * sinY;
  let z2 = -sx * sinY + z1 * cosY;
  z2 = z2 + ORIGIN_Z;
  const scale = PERSP / (PERSP - z2);
  return { x: x2 * scale + rectW / 2, y: y1 * scale + rectH / 2, scale };
}

// ── Tests ──

describe('brainHash', () => {
  it('is deterministic', () => {
    assert.equal(brainHash('test'), brainHash('test'));
    assert.equal(brainHash('session-abc:5:Read'), brainHash('session-abc:5:Read'));
  });
  it('returns non-negative integers', () => {
    for (const s of ['', 'a', 'hello world', '\u00ff\u0100']) {
      const h = brainHash(s);
      assert.ok(h >= 0, `brainHash('${s}') = ${h}`);
      assert.equal(h, Math.floor(h));
    }
  });
  it('differentiates inputs', () => {
    assert.notEqual(brainHash('a'), brainHash('b'));
    assert.notEqual(brainHash('session-1'), brainHash('session-2'));
  });
});

describe('brainRng', () => {
  it('produces values in (0, 1)', () => {
    const rng = brainRng(12345);
    for (let i = 0; i < 200; i++) {
      const v = rng();
      assert.ok(v > 0 && v < 1, `iteration ${i}: got ${v}`);
    }
  });
  it('same seed = same sequence', () => {
    const a = brainRng(42), b = brainRng(42);
    for (let i = 0; i < 100; i++) assert.equal(a(), b());
  });
  it('different seeds diverge', () => {
    const a = brainRng(1), b = brainRng(2);
    assert.notEqual(a(), b());
  });
});

describe('fmtElapsed', () => {
  it('formats seconds', () => assert.equal(fmtElapsed(0), '0s'));
  it('formats seconds < 60', () => assert.equal(fmtElapsed(59), '59s'));
  it('formats minutes', () => assert.equal(fmtElapsed(61), '1m 1s'));
  it('formats hours', () => assert.equal(fmtElapsed(3661), '1h 1m'));
  it('formats days', () => assert.equal(fmtElapsed(86400), '1d 0h'));
  it('formats multi-day', () => assert.equal(fmtElapsed(172800 + 3600), '2d 1h'));
  it('handles fractional seconds', () => assert.equal(fmtElapsed(90.7), '1m 30s'));
});

describe('brainProject', () => {
  // Zero tilt = identity projection (should map center to center)
  it('maps center point with zero tilt', () => {
    const bOX = 100, bOY = 100, bVW = 800, bVH = 600;
    const cx = bOX + bVW / 2, cy = bOY + bVH / 2;
    const p = brainProject(cx, cy, bOX, bOY, bVW, bVH, 800, 600, 0, 0);
    assert.ok(Math.abs(p.x - 400) < 1, `x=${p.x}, expected ~400`);
    assert.ok(Math.abs(p.y - 300) < 1, `y=${p.y}, expected ~300`);
  });
  it('scale > 0 for all valid inputs', () => {
    const p = brainProject(200, 200, 0, 0, 800, 600, 800, 600, 10, -5);
    assert.ok(p.scale > 0);
  });
  it('tilt shifts output', () => {
    const args = [400, 300, 0, 0, 800, 600, 800, 600];
    const p0 = brainProject(...args, 0, 0);
    const p1 = brainProject(...args, 15, 15);
    // Non-zero tilt should shift the projection
    assert.ok(Math.abs(p0.x - p1.x) > 1 || Math.abs(p0.y - p1.y) > 1);
  });
});

describe('_normalizePositions', () => {
  it('fits all positions within [-0.9, 0.9]', () => {
    const pos = [
      { x: -50, y: 20, z: 100 },
      { x: 50, y: -20, z: -100 },
      { x: 0, y: 0, z: 0 },
    ];
    _normalizePositions(pos);
    for (const p of pos) {
      assert.ok(p.x >= -0.91 && p.x <= 0.91, `x=${p.x}`);
      assert.ok(p.y >= -0.91 && p.y <= 0.91, `y=${p.y}`);
      assert.ok(p.z >= -0.91 && p.z <= 0.91, `z=${p.z}`);
    }
  });
  it('centers at origin', () => {
    const pos = [{ x: 10, y: 10, z: 10 }, { x: 20, y: 20, z: 20 }];
    _normalizePositions(pos);
    const cx = (pos[0].x + pos[1].x) / 2;
    assert.ok(Math.abs(cx) < 0.01, `center x=${cx}`);
  });
});

describe('_forceSimulate', () => {
  it('connected nodes converge', () => {
    const pos = [
      { x: -5, y: 0, z: 0, vx: 0, vy: 0, vz: 0 },
      { x: 5, y: 0, z: 0, vx: 0, vy: 0, vz: 0 },
    ];
    const edges = [{ source: 'a', target: 'b', weight: 1 }];
    const nameIndex = { a: 0, b: 1 };
    const initDist = Math.abs(pos[0].x - pos[1].x);
    _forceSimulate(pos, edges, nameIndex, 2, 50, 1.25, 0.4);
    const finalDist = Math.abs(pos[0].x - pos[1].x);
    assert.ok(finalDist < initDist, `expected convergence: ${initDist} -> ${finalDist}`);
  });
  it('disconnected nodes repel', () => {
    const pos = [
      { x: 0.1, y: 0, z: 0, vx: 0, vy: 0, vz: 0 },
      { x: -0.1, y: 0, z: 0, vx: 0, vy: 0, vz: 0 },
    ];
    const initDist = Math.abs(pos[0].x - pos[1].x);
    _forceSimulate(pos, [], {}, 2, 50, 1.25, 0.4);
    const finalDist = Math.abs(pos[0].x - pos[1].x);
    assert.ok(finalDist > initDist, `expected repulsion: ${initDist} -> ${finalDist}`);
  });
});
