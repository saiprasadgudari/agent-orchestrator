(function() {
  // ── State ──
  let selectedKey = null;   // "stream\ntopic" or "hist:id" or "sched:id" or "sched:new"
  let selectedType = null;  // "active" | "history" | "scheduled" | "sched-new"
  let historyDetailLoaded = null;  // selectedKey of loaded history detail
  let sessionsData = null;
  let historyData = null;
  let historyTotal = 0;  // total session count from DB
  let pinnedHistorySession = null;  // deep-linked session fetched outside the top-30 cache
  let scheduledData = null;
  const SCHEDULED_PAGE_SIZE = 10;
  let scheduledShown = SCHEDULED_PAGE_SIZE;  // client-side pagination for the middle section
  let healthData = null;
  let chatSite = '';  // populated from /sessions API
  const POLL_FAST_MS = 1000;   // sessions + health + brain/detail
  const POLL_SLOW_MS = 5000;   // history + scheduled + sidebar

  // ── Kill-button state (survives pane-header re-renders) ──
  let _killConfirm = null;  // { key, timer } — non-null while awaiting confirm click
  let _killSent = {};        // { [killKey]: timestamp } — suppress button after DELETE sent

  // ── Sidebar scroll preservation ──
  let _lastBrainFocusKey = null;  // only scrollIntoView when brain focus actually changes

  // ── Brain visualization state ──
  const FACE_IMG_W = 417, FACE_IMG_H = 603;
  const EYE_LEFT  = { x: 107 / FACE_IMG_W, y: 310 / FACE_IMG_H };
  const EYE_RIGHT = { x: 309 / FACE_IMG_W, y: 311 / FACE_IMG_H };
  const EYE_R_FRAC = 20 / FACE_IMG_H;
  const bFR = 0, bFG = 255, bFB = 136;

  const TOOL_COLORS = {
    'Read': [0,212,255], 'Edit': [0,255,136], 'Write': [0,255,136],
    'Bash': [248,81,73], 'Grep': [0,212,255], 'Glob': [0,212,255],
    'WebFetch': [168,106,194], 'WebSearch': [168,106,194], 'Task': [240,160,48],
    'mcp__chat__reply': [168,106,194], 'mcp__chat__set_context': [168,106,194],
    'mcp__chat__listen': [255,204,0], 'mcp__chat__add_reaction': [168,106,194],
    'mcp__chat__end_session': [168,106,194],
    'mcp__knowledge__chat_search': [0,212,255],
    'mcp__github-search__code': [0,255,136], 'mcp__github-search__file': [0,255,136],
    'mcp__app__list_jobs': [0,212,255], 'mcp__app__get_job_status': [0,212,255],
    'mcp__newrelic__query': [248,81,73], 'mcp__newrelic__logs': [248,81,73],
    'mcp__newrelic__errors': [248,81,73], 'mcp__newrelic__metrics': [248,81,73],
    'memory_search': [240,160,48], 'memory_write': [240,160,48],
    'mcp__knowledge__memory_write': [240,160,48],
  };
  const DEFAULT_TC = [100,100,120];

  function brainToolColor(name) {
    if (TOOL_COLORS[name]) return TOOL_COLORS[name];
    for (const [k, v] of Object.entries(TOOL_COLORS)) if (name.startsWith(k)) return v;
    if (name.includes('chat')) return [168,106,194];
    if (name.includes('app') || name.includes('mission') || name.includes('forecast')) return [0,212,255];
    if (name.includes('newrelic')) return [248,81,73];
    if (name.includes('memory')) return [240,160,48];
    return DEFAULT_TC;
  }

  const NUM_FRAMES = 5;
  const FRAME_Z = [0, -180, -360, -540, -720];
  const FRAME_OPACITY = [1.0, 0.55, 0.3, 0.18, 0.10];
  const brainFrames = [];
  let bW, bH, bVW, bVH, bOX, bOY, bCX, bCY, bFX, bFY, bFW, bFH;
  let faceImg = null, faceReady = false;
  let brainOutline = [];
  let brainGridCanvas, brainScanlinePattern, brainVignetteGrad, brainFaceGlowGrad, brainFaceGlowR;
  let faceBlur4, faceBlur10;
  let brainTiltX = 0, brainTiltY = 0, brainCurTiltX = 0, brainCurTiltY = 0;
  let brainRafId = null;
  let brainSized = false;
  // Track active session for front frame (for eye blink)
  let brainFrameIsActive = new Array(NUM_FRAMES).fill(false);
  // Cache tool_chain fetched for history sessions in brain view
  const brainToolChainCache = {};
  const brainEventsCache = {};  // cacheKey -> array of tool event objects
  const BRAIN_CACHE_MAX = 50;
  let brainFrontToolEvents = [];  // parallel to brainFrames[0].nodeData.nodes
  let brainFrontSessKey = '';     // key identifying current front session

  let brainTooltipPinned = false;
  let brainFrontIdx = 0;
  let brainNewNodeFlashUntil = 0;  // timestamp for new-tool pulse

  function brainBuildToolEventsFromRaw(evts) {
    const toolUseEvts = evts.filter(e => e.kind === 'tool_use');
    const resultById = {};
    for (const e of evts) {
      if (e.kind === 'tool_result' && e.tool_use_id) resultById[e.tool_use_id] = e;
    }
    return toolUseEvts.map(tu => {
      const res = resultById[tu.tool_use_id] || null;
      return {
        name: tu.name || '',
        input: tu.input || '',
        result: res ? (res.content || '') : '',
        isError: res ? !!res.is_error : false,
      };
    });
  }

  function brainShowTooltip(idx) {
    const nd = brainFrames[0].nodeData;
    if (!nd || !nd.nodes || idx < 0) return;
    const tt = _brainTooltipEl;
    const node = nd.nodes[idx];
    const te = brainFrontToolEvents[idx] || {};
    const total = nd.nodes.length;
    let h = '<div class="tt-header"><span class="tt-tool-name">' + esc(te.name || node.label || '?') + '</span><span class="tt-tool-idx">' + (idx + 1) + ' of ' + total + '</span></div>';
    if (te.input) {
      const txt = fmtJson(te.input.slice(0, 800));
      h += '<div class="tt-block tt-in"><span class="tt-tag tt-tag-in">Args</span>' + escNl(txt) + '</div>';
    }
    if (te.result) {
      const txt = fmtJson(te.result.slice(0, 800));
      const cls = te.isError ? 'tt-err' : 'tt-out';
      const tagCls = te.isError ? 'tt-tag-err' : 'tt-tag-out';
      h += '<div class="tt-block ' + cls + '"><span class="tt-tag ' + tagCls + '">' + (te.isError ? 'Error' : 'Result') + '</span>' + escNl(txt) + '</div>';
    }
    if (!te.input && !te.result) {
      if (brainFrontToolEvents.length === 0) {
        h += '<div class="tt-block" style="color:#505050">Loading\u2026</div>';
      } else {
        h += '<div class="tt-block" style="color:#505050">' + esc(node.label) + '</div>';
      }
    }
    tt.innerHTML = h;
    const tc = node.tc;
    tt.style.borderColor = 'rgb(' + tc[0] + ',' + tc[1] + ',' + tc[2] + ')';
    const rect = _brainEl.getBoundingClientRect();
    const proj = brainProject(node.endX, node.endY, rect);
    const nodeCSS_X = proj.x;
    const nodeCSS_Y = proj.y;
    const circR = (node.leafSize / bVW) * rect.width * proj.scale;
    // Measure tooltip
    tt.style.left = '-9999px'; tt.style.top = '0'; tt.style.display = '';
    const ttW = tt.offsetWidth, ttH = tt.offsetHeight;
    const gap = 6;
    // Place above-right or above-left of circle, flip if no room
    let ttLeft, ttTop;
    if (node.dx >= 0) {
      ttLeft = nodeCSS_X + circR + gap;
      if (ttLeft + ttW > rect.width - 8) ttLeft = nodeCSS_X - circR - gap - ttW;
    } else {
      ttLeft = nodeCSS_X - circR - gap - ttW;
      if (ttLeft < 8) ttLeft = nodeCSS_X + circR + gap;
    }
    ttTop = nodeCSS_Y - circR - ttH;
    if (ttTop < 8) ttTop = nodeCSS_Y + circR + gap;
    if (ttLeft < 8) ttLeft = 8;
    if (ttLeft + ttW > rect.width - 8) ttLeft = rect.width - 8 - ttW;
    tt.style.left = ttLeft + 'px';
    tt.style.top = ttTop + 'px';
    tt.style.display = '';
  }

  function brainHideTooltip() {
    const tt = _brainTooltipEl;
    tt.style.display = 'none';
  }

  async function brainEnsureFrontEvents() {
    // For active sessions, fetch detail; for history, use cached events
    if (brainFrontToolEvents.length > 0) return;
    const allSess = brainGetAllSessions();
    const rotStart = Math.min(brainFrontIdx, Math.max(0, allSess.length - 1));
    const frontSess = allSess[rotStart];
    if (!frontSess) return;
    const key = frontSess.alive ? sessionKey(frontSess) : ('hist:' + frontSess.id);
    if (brainEventsCache[key]) { brainFrontToolEvents = brainEventsCache[key]; return; }
    try {
      let evts = [];
      if (frontSess.alive) {
        const resp = await fetch('/sessions/' + encodeURIComponent(frontSess.stream || '') + '/' + encodeURIComponent(frontSess.topic || ''));
        const detail = await resp.json();
        evts = detail.recent_events || [];
      } else if (frontSess.id) {
        const resp = await fetch('/history/' + frontSess.id + '/events');
        const data = await resp.json();
        evts = data.events || [];
      }
      brainFrontToolEvents = brainBuildToolEventsFromRaw(evts);
      const keys = Object.keys(brainEventsCache);
      if (keys.length >= BRAIN_CACHE_MAX) delete brainEventsCache[keys[0]];
      brainEventsCache[key] = brainFrontToolEvents;
      brainFrontSessKey = key;
    } catch(e) { console.warn('brain: failed to fetch events for tooltip', e); }
  }

  // Init brain frame references
  for (let i = 0; i < NUM_FRAMES; i++) {
    const div = document.getElementById('bf' + i);
    const cvs = div.querySelector('canvas');
    brainFrames.push({ div, canvas: cvs, ctx: cvs.getContext('2d'), nodeData: null });
  }
  const brainRig = document.getElementById('brain-rig');

  function brainRebuildStaticLayers() {
    const sp = Math.max(30, Math.min(60, bW / 30));
    brainGridCanvas = document.createElement('canvas');
    brainGridCanvas.width = bW; brainGridCanvas.height = bH;
    const gc = brainGridCanvas.getContext('2d');
    gc.strokeStyle = 'rgba(0,255,136,0.015)';
    gc.lineWidth = 0.5;
    gc.beginPath();
    for (let x = 0; x < bW; x += sp) { gc.moveTo(x, 0); gc.lineTo(x, bH); }
    for (let y = 0; y < bH; y += sp) { gc.moveTo(0, y); gc.lineTo(bW, y); }
    gc.stroke();

    const sc = document.createElement('canvas');
    sc.width = 1; sc.height = 3;
    const sctx = sc.getContext('2d');
    sctx.fillStyle = 'rgba(0,0,0,0.03)';
    sctx.fillRect(0, 0, 1, 1);
    brainScanlinePattern = brainFrames[0].ctx.createPattern(sc, 'repeat');

    brainVignetteGrad = brainFrames[0].ctx.createRadialGradient(bCX, bCY, bH * 0.35, bCX, bCY, bH * 0.9);
    brainVignetteGrad.addColorStop(0, 'rgba(0,0,0,0)');
    brainVignetteGrad.addColorStop(1, 'rgba(0,0,0,0.7)');

    // Cache face glow gradient (only depends on bCX/bCY/bFW/bFH — only changes on resize)
    const glowR = Math.max(bFW, bFH) * 1.2;
    brainFaceGlowGrad = brainFrames[0].ctx.createRadialGradient(bCX, bCY, bFH * 0.25, bCX, bCY, glowR);
    brainFaceGlowGrad.addColorStop(0, 'rgba(' + bFR + ',' + bFG + ',' + bFB + ',0.12)');
    brainFaceGlowGrad.addColorStop(0.3, 'rgba(' + bFR + ',' + bFG + ',' + bFB + ',0.06)');
    brainFaceGlowGrad.addColorStop(0.6, 'rgba(' + bFR + ',' + bFG + ',' + bFB + ',0.02)');
    brainFaceGlowGrad.addColorStop(1, 'rgba(' + bFR + ',' + bFG + ',' + bFB + ',0)');
    brainFaceGlowR = glowR;

    if (faceImg) brainRebuildBlurredFaces();
  }

  function brainRebuildBlurredFaces() {
    faceBlur4 = document.createElement('canvas');
    faceBlur4.width = bW; faceBlur4.height = bH;
    const c4 = faceBlur4.getContext('2d');
    c4.filter = 'blur(4px)';
    c4.drawImage(faceImg, bFX - 2, bFY - 2, bFW + 4, bFH + 4);

    faceBlur10 = document.createElement('canvas');
    faceBlur10.width = bW; faceBlur10.height = bH;
    const c10 = faceBlur10.getContext('2d');
    c10.filter = 'blur(10px)';
    c10.drawImage(faceImg, bFX - 6, bFY - 6, bFW + 12, bFH + 12);
  }

  function brainResize() {
    if (!_brainEl || _brainEl.style.display === 'none') return;
    const rect = _brainEl.getBoundingClientRect();
    if (rect.width === 0 || rect.height === 0) return;
    const dpr = devicePixelRatio || 1;
    bVW = Math.round(rect.width * dpr); bVH = Math.round(rect.height * dpr);
    bW = Math.round(bVW * 1.5); bH = Math.round(bVH * 1.5);
    bOX = (bW - bVW) / 2; bOY = (bH - bVH) / 2;
    bCX = bOX + bVW / 2; bCY = bOY + bVH * 0.45;
    bFH = bVH * 0.55; bFW = bFH * (FACE_IMG_W / FACE_IMG_H);
    bFX = bCX - bFW / 2; bFY = bCY - bFH / 2;
    for (const f of brainFrames) { f.canvas.width = bW; f.canvas.height = bH; }
    brainRebuildStaticLayers();
    brainSized = true;
    rebuildBrainFrames();
  }

  for (let i = 0; i < NUM_FRAMES; i++) brainFrames[i].div.style.transform = 'translateZ(' + FRAME_Z[i] + 'px)';

  // Load face image
  const _brainTmpImg = new Image();
  _brainTmpImg.onload = () => {
    const oc = document.createElement('canvas');
    oc.width = FACE_IMG_W; oc.height = FACE_IMG_H;
    const octx = oc.getContext('2d');
    octx.drawImage(_brainTmpImg, 0, 0);
    const imgData = octx.getImageData(0, 0, FACE_IMG_W, FACE_IMG_H);
    const d = imgData.data;
    for (let i = 0; i < d.length; i += 4) {
      if (d[i + 3] > 0) {
        const t = d[i] / 255;
        d[i] = 0; d[i+1] = Math.round(255 * t); d[i+2] = Math.round(136 * t);
      }
    }
    octx.putImageData(imgData, 0, 0);
    faceImg = oc; faceReady = true;
    brainExtractOutline(imgData);
    if (brainSized) {
      brainRebuildBlurredFaces();
      rebuildBrainFrames();
    }
  };
  _brainTmpImg.src = '/maestro.png';

  function brainExtractOutline(imgData) {
    const d = imgData.data;
    for (let y = 0; y < FACE_IMG_H; y += 3) {
      let l = -1, r = -1;
      for (let x = 0; x < FACE_IMG_W; x++) {
        if (d[(y * FACE_IMG_W + x) * 4 + 3] > 30) { if (l < 0) l = x; r = x; }
      }
      if (l >= 0) brainOutline.push({ y: y / FACE_IMG_H, l: l / FACE_IMG_W, r: r / FACE_IMG_W });
    }
  }

  function brainEdgeXY(frac, side) {
    const e = brainOutline[Math.min(Math.floor(frac * (brainOutline.length - 1)), brainOutline.length - 1)];
    if (!e) return [bCX, bCY];
    return [side === 'left' ? bFX + e.l * bFW : bFX + e.r * bFW, bFY + e.y * bFH];
  }

  function brainHash(s) { let h = 0; for (let i = 0; i < s.length; i++) { h = ((h << 5) - h) + s.charCodeAt(i); h |= 0; } return Math.abs(h); }
  function brainRng(seed) { let s = seed; return () => { s = (s * 16807) % 2147483647; return (s - 1) / 2147483646; }; }

  function brainBuildNodes(sess) {
    if (brainOutline.length === 0 || !sess) return null;
    const tools = sess.tool_chain || [];
    if (tools.length === 0) {
      // No tools yet — still return metadata so face/labels render
      if (!sess.stream) return null;
      const raw = sess.start_time || sess.datetime || sess.started_at || '';
      const d = typeof raw === 'number' ? new Date(raw * 1000) : new Date(raw);
      const fmtDate = raw ? d.toLocaleString('en-US', {
        month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit', hour12: true
      }) : '';
      return { nodes: [], stream: sess.stream || '', topic: sess.topic || '', fmtDate, isListening: false, fontSize: 22, lastThinking: sess.last_thinking || '' };
    }

    const sessKey = sess.session_id || sess.stream + sess.topic + '0';
    const seed = brainHash(sessKey);
    const n = tools.length;
    const scaleFactor = Math.min(1.0, 50 / n);
    const fontSize = n > 80 ? 16 : n > 50 ? 18 : 22;
    const adaptiveLabelH = n > 80 ? 22 : n > 50 ? 26 : 32;
    // Adaptive direction split: more down-nodes when chain is long
    const dirL = n > 60 ? 0.25 : 0.30;
    const dirR = n > 60 ? 0.50 : 0.60;
    const nodes = [];

    for (let i = 0; i < n; i++) {
      // Per-node RNG seeded by session + index + tool name (stable when n grows)
      const nodeSeed = brainHash(sessKey + ':' + i + ':' + tools[i]);
      const rand = brainRng(nodeSeed);
      const tc = brainToolColor(tools[i]);
      const label = tools[i].startsWith('mcp__') ? tools[i].split('__').pop() : tools[i];

      // Three directions: left, right, down — boost down for better real estate usage
      const dirRoll = rand();
      const dir = dirRoll < dirL ? 'left' : dirRoll < dirR ? 'right' : 'down';

      let pts, endX, endY, dx;

      if (dir === 'down') {
        // Exit from lower face, extend downward — spread from mid-face to chin
        const chinFrac = 0.55 + rand() * 0.44;  // mid-face to chin
        const chinSide = rand() < 0.5 ? 'left' : 'right';
        const [ex, ey] = brainEdgeXY(chinFrac, chinSide);
        dx = rand() < 0.5 ? -1 : 1;  // label placement side

        const availDown = Math.max(bOY + bVH - ey - 40, 120);
        const totalLen = availDown * (0.55 + rand() * 0.40);
        const hDrift = (rand() - 0.5) * bVW * Math.min(0.45, 15 / Math.sqrt(n));

        // Circuit-board path going mostly down with horizontal jogs
        const nBends = 2 + Math.floor(rand() * 2);
        pts = [[ex, ey]];
        let cx = ex, cy = ey, vert = true;
        for (let b = 0; b < nBends; b++) {
          const seg = totalLen * (0.12 + rand() * 0.22);
          if (vert) {
            cy += seg;
            pts.push([cx, cy]);
            vert = false;
          } else {
            const jog = hDrift * (0.2 + rand() * 0.4) * (rand() < 0.5 ? -1 : 1);
            cx += jog;
            pts.push([cx, cy]);
            vert = true;
          }
        }
        endX = ex + hDrift;
        endY = ey + totalLen;
        if (vert) { pts.push([cx, endY]); pts.push([endX, endY]); }
        else { pts.push([endX, cy]); pts.push([endX, endY]); }
      } else {
        // Left / right
        const frac = 0.05 + rand() * 0.90;
        dx = dir === 'left' ? -1 : 1;

        const [ex, ey] = brainEdgeXY(frac, dir);
        const avail = dir === 'left' ? Math.max(ex - bOX - 120, 100) : Math.max(bOX + bVW - ex - 120, 100);

        const reach = 0.30 + rand() * 0.55;
        const totalLen = avail * reach;
        const vf = (frac - 0.5) * 2;
        const randOffset = rand() * 0.3 - 0.15;
        const fan = vf * 0.5 + randOffset;
        // Lower-face nodes fan more aggressively downward
        const fanMult = frac > 0.65 ? 0.35 + (frac - 0.65) * 0.9 : 0.18;

        const nBends = 2 + Math.floor(rand() * 2);
        pts = [[ex, ey]];
        let cx = ex, cy = ey, horiz = true;
        for (let b = 0; b < nBends; b++) {
          const seg = totalLen * (0.12 + rand() * 0.22);
          if (horiz) {
            cx += dx * seg;
            pts.push([cx, cy]);
            horiz = false;
          } else {
            const d = (fan > 0 ? 1 : -1) * (rand() > 0.3 ? 1 : -1);
            cy += d * seg * (0.25 + rand() * 0.45);
            pts.push([cx, cy]);
            horiz = true;
          }
        }
        endX = ex + dx * totalLen;
        endY = cy + fan * totalLen * fanMult;
        if (horiz) { pts.push([endX, cy]); pts.push([endX, endY]); }
        else { pts.push([cx, endY]); pts.push([endX, endY]); }
      }

      brainFrames[0].ctx.font = 'bold ' + fontSize + 'px "JetBrains Mono", monospace';
      const labelW = brainFrames[0].ctx.measureText(label).width;

      nodes.push({
        pts, endX, endY, tc, label, labelW,
        thick: Math.max(4, (10 + rand() * 12) * scaleFactor),
        leafSize: Math.max(6, (12 + rand() * 5) * scaleFactor),
        dx, dir,
      });
    }

    // ── Collision resolution: prevent leaf/label overlap ──
    const LABEL_H = adaptiveLabelH;
    const MIN_GAP = 10;
    // Left/right: distribute evenly along Y, then resolve overlaps
    for (const sideVal of [-1, 1]) {
      const sideNodes = nodes.filter(nd => nd.dir !== 'down' && nd.dx === sideVal);
      if (sideNodes.length === 0) continue;
      sideNodes.sort((a, b) => a.endY - b.endY);
      const sMinY = bOY + 60;
      const sMaxY = bOY + bVH - 40;
      const sRange = sMaxY - sMinY;
      const slotH = sRange / Math.max(1, sideNodes.length);
      const nodeH = LABEL_H + MIN_GAP;
      // If nodes would overflow, redistribute evenly
      if (sideNodes.length * nodeH > sRange * 0.8) {
        for (let i = 0; i < sideNodes.length; i++) {
          const nd = sideNodes[i];
          const slotCenter = sMinY + slotH * (i + 0.5);
          nd.endY = slotCenter * 0.8 + nd.endY * 0.2;
          nd.endY = Math.max(sMinY, Math.min(sMaxY, nd.endY));
          nd.pts[nd.pts.length - 1][1] = nd.endY;
        }
      }
      // Collision pass
      for (let i = 1; i < sideNodes.length; i++) {
        const prev = sideNodes[i - 1];
        const cur = sideNodes[i];
        const needed = prev.endY + prev.leafSize + LABEL_H + MIN_GAP;
        if (cur.endY - cur.leafSize < needed) {
          const push = needed - (cur.endY - cur.leafSize);
          cur.endY += push;
          cur.pts[cur.pts.length - 1][1] = cur.endY;
        }
      }
    }
    // Down: distribute evenly across available width, then resolve overlaps
    const downNodes = nodes.filter(nd => nd.dir === 'down');
    if (downNodes.length > 0) {
      const dMargin = 60;
      const dMinX = bOX + dMargin;
      const dMaxX = bOX + bVW - dMargin;
      const dRange = dMaxX - dMinX;
      // Sort by original endX to keep spatial coherence with exit points
      downNodes.sort((a, b) => a.endX - b.endX);
      const slotW = dRange / Math.max(1, downNodes.length);
      for (let i = 0; i < downNodes.length; i++) {
        const nd = downNodes[i];
        // Place in slot center with small jitter from original position
        const slotCenter = dMinX + slotW * (i + 0.5);
        // Blend: mostly slot-based, slight pull toward original endX
        nd.endX = slotCenter * 0.85 + nd.endX * 0.15;
        nd.endX = Math.max(dMinX, Math.min(dMaxX, nd.endX));
        nd.pts[nd.pts.length - 1][0] = nd.endX;
      }
      // Light collision pass — nudge overlapping neighbors
      for (let i = 1; i < downNodes.length; i++) {
        const prev = downNodes[i - 1];
        const cur = downNodes[i];
        const needed = prev.endX + Math.min(prev.labelW + 30, slotW * 0.9);
        if (cur.endX < needed) {
          cur.endX = needed;
          cur.pts[cur.pts.length - 1][0] = cur.endX;
        }
      }
    }

    // ── Viewport clamping: prevent nodes/labels from being pushed off-screen ──
    const CLAMP_PAD = 30;
    for (const nd of nodes) {
      const labelSpace = nd.labelW + 60;
      const minX = bOX + CLAMP_PAD + (nd.dx < 0 ? labelSpace : 0);
      const maxX = bOX + bVW - CLAMP_PAD - (nd.dx > 0 ? labelSpace : 0);
      if (nd.endX < minX) nd.endX = minX;
      if (nd.endX > maxX) nd.endX = maxX;
      nd.pts[nd.pts.length - 1][0] = nd.endX;

      const minY = bOY + CLAMP_PAD + 40;
      const maxY = bOY + bVH - CLAMP_PAD;
      if (nd.endY < minY) nd.endY = minY;
      if (nd.endY > maxY) nd.endY = maxY;
      nd.pts[nd.pts.length - 1][1] = nd.endY;
    }

    const raw = sess.start_time || sess.datetime || sess.started_at || '';
    const d = typeof raw === 'number' ? new Date(raw * 1000) : new Date(raw);
    let fmtDate = raw ? d.toLocaleString('en-US', {
      month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit', hour12: true
    }) : '';
    const durSec = sess.elapsed_seconds != null ? sess.elapsed_seconds : sess.duration_s;
    if (fmtDate && durSec != null && durSec > 0) {
      const ds = Math.floor(durSec);
      const durStr = ds >= 3600 ? Math.floor(ds/3600) + 'h ' + Math.floor((ds%3600)/60) + 'm'
                   : ds >= 60 ? Math.floor(ds/60) + 'm'
                   : ds + 's';
      fmtDate += '  (' + durStr + ')';
    }

    return { nodes, stream: sess.stream || '', topic: sess.topic || '', fmtDate, isListening: !!sess.is_listening, fontSize, lastThinking: sess.last_thinking || '' };
  }

  function brainDrawFrame(ctx, nodeData, opacity, isActive, hoveredNode) {
    ctx.clearRect(0, 0, bW, bH);

    ctx.globalAlpha = opacity;
    ctx.drawImage(brainGridCanvas, 0, 0);
    ctx.globalAlpha = 1;

    if (nodeData) {
      ctx.lineCap = 'round'; ctx.lineJoin = 'round';
      // Draw all traces first
      for (const nd of nodeData.nodes) {
        ctx.strokeStyle = 'rgba(' + bFR + ',' + bFG + ',' + bFB + ',' + opacity + ')';
        ctx.lineWidth = nd.thick;
        ctx.beginPath();
        ctx.moveTo(nd.pts[0][0], nd.pts[0][1]);
        for (let j = 1; j < nd.pts.length; j++) ctx.lineTo(nd.pts[j][0], nd.pts[j][1]);
        ctx.stroke();
      }
      // Draw leaves + labels on top of all traces so they're never hidden
      const hIdx = (hoveredNode != null) ? hoveredNode : -1;

      // Hover: draw directional edges — red ← previous, green → next
      if (hIdx >= 0 && nodeData.nodes.length > 1) {
        const cur = nodeData.nodes[hIdx];
        ctx.save();
        ctx.setLineDash([10, 6]);
        ctx.lineCap = 'round';

        const drawArrow = (fx, fy, tx, ty, size) => {
          const a = Math.atan2(ty - fy, tx - fx);
          ctx.beginPath();
          ctx.moveTo(tx, ty);
          ctx.lineTo(tx - size * Math.cos(a - 0.4), ty - size * Math.sin(a - 0.4));
          ctx.lineTo(tx - size * Math.cos(a + 0.4), ty - size * Math.sin(a + 0.4));
          ctx.closePath(); ctx.fill();
        };

        // RED ← previous (where we came from) — no shadowBlur
        if (hIdx > 0) {
          const prev = nodeData.nodes[hIdx - 1];
          // Faint wide stroke for glow effect
          ctx.strokeStyle = 'rgba(255,60,60,0.15)'; ctx.lineWidth = 16;
          ctx.beginPath(); ctx.moveTo(prev.endX, prev.endY); ctx.lineTo(cur.endX, cur.endY); ctx.stroke();
          ctx.strokeStyle = 'rgba(255,60,60,0.7)'; ctx.lineWidth = 7;
          ctx.beginPath(); ctx.moveTo(prev.endX, prev.endY); ctx.lineTo(cur.endX, cur.endY); ctx.stroke();
          ctx.fillStyle = 'rgba(255,60,60,0.8)';
          drawArrow(prev.endX, prev.endY, cur.endX, cur.endY, 16);
        }
        // GREEN → next (where we're going) — no shadowBlur
        if (hIdx < nodeData.nodes.length - 1) {
          const next = nodeData.nodes[hIdx + 1];
          ctx.strokeStyle = 'rgba(60,255,60,0.15)'; ctx.lineWidth = 16;
          ctx.beginPath(); ctx.moveTo(cur.endX, cur.endY); ctx.lineTo(next.endX, next.endY); ctx.stroke();
          ctx.strokeStyle = 'rgba(60,255,60,0.7)'; ctx.lineWidth = 7;
          ctx.beginPath(); ctx.moveTo(cur.endX, cur.endY); ctx.lineTo(next.endX, next.endY); ctx.stroke();
          ctx.fillStyle = 'rgba(60,255,60,0.8)';
          drawArrow(cur.endX, cur.endY, next.endX, next.endY, 16);
        }
        ctx.restore();
      }

      for (let ni = 0; ni < nodeData.nodes.length; ni++) {
        const nd = nodeData.nodes[ni];
        const isHov = ni === hIdx;

        // Hover glow: stacked semi-transparent circles (replaces expensive shadowBlur)
        const isNeighbor = hIdx >= 0 && (ni === hIdx - 1 || ni === hIdx + 1);
        if (isHov) {
          ctx.fillStyle = 'rgba(' + nd.tc[0] + ',' + nd.tc[1] + ',' + nd.tc[2] + ',0.08)';
          ctx.beginPath(); ctx.arc(nd.endX, nd.endY, nd.leafSize + 24, 0, Math.PI * 2); ctx.fill();
          ctx.fillStyle = 'rgba(' + nd.tc[0] + ',' + nd.tc[1] + ',' + nd.tc[2] + ',0.15)';
          ctx.beginPath(); ctx.arc(nd.endX, nd.endY, nd.leafSize + 14, 0, Math.PI * 2); ctx.fill();
          ctx.fillStyle = 'rgba(' + nd.tc[0] + ',' + nd.tc[1] + ',' + nd.tc[2] + ',0.3)';
          ctx.beginPath(); ctx.arc(nd.endX, nd.endY, nd.leafSize + 6, 0, Math.PI * 2); ctx.fill();
        } else if (isNeighbor) {
          ctx.fillStyle = 'rgba(' + nd.tc[0] + ',' + nd.tc[1] + ',' + nd.tc[2] + ',0.05)';
          ctx.beginPath(); ctx.arc(nd.endX, nd.endY, nd.leafSize + 18, 0, Math.PI * 2); ctx.fill();
          ctx.fillStyle = 'rgba(' + nd.tc[0] + ',' + nd.tc[1] + ',' + nd.tc[2] + ',0.10)';
          ctx.beginPath(); ctx.arc(nd.endX, nd.endY, nd.leafSize + 10, 0, Math.PI * 2); ctx.fill();
          ctx.fillStyle = 'rgba(' + nd.tc[0] + ',' + nd.tc[1] + ',' + nd.tc[2] + ',0.18)';
          ctx.beginPath(); ctx.arc(nd.endX, nd.endY, nd.leafSize + 4, 0, Math.PI * 2); ctx.fill();
        }

        ctx.fillStyle = 'rgba(' + nd.tc[0] + ',' + nd.tc[1] + ',' + nd.tc[2] + ',' + ((isHov ? 1.0 : 0.9) * opacity) + ')';
        ctx.beginPath(); ctx.arc(nd.endX, nd.endY, nd.leafSize, 0, Math.PI * 2); ctx.fill();
        ctx.fillStyle = 'rgba(255,255,255,' + ((isHov ? 0.55 : 0.35) * opacity) + ')';
        ctx.beginPath(); ctx.arc(nd.endX, nd.endY, nd.leafSize * 0.35, 0, Math.PI * 2); ctx.fill();

        // Error glow: pulsing red ring on error nodes — stacked circles instead of shadowBlur
        const _evtErr = (opacity >= 1.0 && brainFrontToolEvents[ni] && brainFrontToolEvents[ni].isError);
        if (_evtErr) {
          const errPulse = (Math.sin(Date.now() / 300) + 1) / 2;
          ctx.fillStyle = 'rgba(255,60,60,' + (0.05 + errPulse * 0.08) + ')';
          ctx.beginPath(); ctx.arc(nd.endX, nd.endY, nd.leafSize + 16, 0, Math.PI * 2); ctx.fill();
          ctx.strokeStyle = 'rgba(255,60,60,' + (0.4 + errPulse * 0.5) + ')';
          ctx.lineWidth = 3;
          ctx.beginPath(); ctx.arc(nd.endX, nd.endY, nd.leafSize + 5, 0, Math.PI * 2); ctx.stroke();
        }

        // New-tool pulse: expanding ring on newest node — no shadowBlur
        if (opacity >= 1.0 && ni === nodeData.nodes.length - 1 && Date.now() < brainNewNodeFlashUntil) {
          const elapsed = 600 - (brainNewNodeFlashUntil - Date.now());
          const progress = elapsed / 600;
          const ringR = nd.leafSize + 4 + progress * 30;
          const ringAlpha = (1 - progress) * 0.8;
          // Outer glow via wider semi-transparent stroke
          ctx.strokeStyle = 'rgba(' + nd.tc[0] + ',' + nd.tc[1] + ',' + nd.tc[2] + ',' + ringAlpha * 0.2 + ')';
          ctx.lineWidth = 12;
          ctx.beginPath(); ctx.arc(nd.endX, nd.endY, ringR, 0, Math.PI * 2); ctx.stroke();
          ctx.strokeStyle = 'rgba(' + nd.tc[0] + ',' + nd.tc[1] + ',' + nd.tc[2] + ',' + ringAlpha + ')';
          ctx.lineWidth = 3;
          ctx.beginPath(); ctx.arc(nd.endX, nd.endY, ringR, 0, Math.PI * 2); ctx.stroke();
          brainDirty = true;
          brainScheduleFrame();
        }

        const _fs = (nodeData.fontSize || 22);
        ctx.font = 'bold ' + _fs + 'px "JetBrains Mono", monospace';
        const idxStr = (ni + 1) + '\u203a';
        const idxW = ctx.measureText(idxStr).width;
        const fullLabelW = idxW + nd.labelW;
        const lx = nd.dx < 0 ? nd.endX - fullLabelW - 30 : nd.endX + 22;
        const ly = nd.endY + 7;
        ctx.fillStyle = 'rgba(0,0,0,' + (0.85 * opacity) + ')';
        ctx.strokeStyle = 'rgba(' + nd.tc[0] + ',' + nd.tc[1] + ',' + nd.tc[2] + ',' + ((isHov ? 0.9 : 0.5) * opacity) + ')';
        ctx.lineWidth = isHov ? 3 : 2;
        ctx.beginPath(); ctx.roundRect(lx - 9, ly - 20, fullLabelW + 18, 28, 4); ctx.fill(); ctx.stroke();
        ctx.fillStyle = 'rgba(255,255,255,' + (0.3 * opacity) + ')';
        ctx.fillText(idxStr, lx, ly);
        ctx.fillStyle = 'rgba(' + nd.tc[0] + ',' + nd.tc[1] + ',' + nd.tc[2] + ',' + ((isHov ? 1.0 : 0.9) * opacity) + ')';
        ctx.fillText(nd.label, lx + idxW, ly);
      }
    }

    if (faceReady) {
      ctx.globalAlpha = opacity;
      ctx.drawImage(faceImg, bFX, bFY, bFW, bFH);
      ctx.globalAlpha = 0.5 * opacity;
      ctx.drawImage(faceBlur4, 0, 0);
      ctx.globalAlpha = 0.3 * opacity;
      ctx.drawImage(faceBlur10, 0, 0);

      // Use cached face glow gradient (rebuilt on resize)
      const glowR = brainFaceGlowR;
      ctx.globalAlpha = opacity;
      ctx.fillStyle = brainFaceGlowGrad;
      ctx.fillRect(bCX - glowR, bCY - glowR, glowR * 2, glowR * 2);
      ctx.globalAlpha = 1;

      // Eyes — different modes depending on session state
      const isListening = isActive && nodeData && nodeData.isListening;
      const isLive = isActive && !isListening;

      if (isListening) {
        // Listening: gold eyes with smooth sine fade in/out
        const breath = (Math.sin(Date.now() / 800) + 1) / 2; // 0..1 sine wave ~0.8s period
        const eyeAlpha = 0.15 + breath * 0.85;
        for (const eye of [EYE_LEFT, EYE_RIGHT]) {
          const px = bFX + eye.x * bFW, py = bFY + eye.y * bFH, er = EYE_R_FRAC * bFH;
          ctx.fillStyle = 'rgba(255,204,0,' + (eyeAlpha * opacity) + ')';
          ctx.beginPath(); ctx.arc(px, py, er, 0, Math.PI * 2); ctx.fill();
          const gr = er * 3;
          const gd = ctx.createRadialGradient(px, py, er * 0.5, px, py, gr);
          gd.addColorStop(0, 'rgba(255,204,0,' + (0.3 * eyeAlpha * opacity) + ')');
          gd.addColorStop(1, 'rgba(255,204,0,0)');
          ctx.fillStyle = gd;
          ctx.beginPath(); ctx.arc(px, py, gr, 0, Math.PI * 2); ctx.fill();
        }
      } else if (isLive) {
        // Active (not listening): blink 500ms on / 500ms off
        const blinkOn = (Date.now() % 1000) < 500;
        if (blinkOn) {
          for (const eye of [EYE_LEFT, EYE_RIGHT]) {
            const px = bFX + eye.x * bFW, py = bFY + eye.y * bFH, er = EYE_R_FRAC * bFH;
            ctx.fillStyle = 'rgba(255,255,255,' + opacity + ')';
            ctx.beginPath(); ctx.arc(px, py, er, 0, Math.PI * 2); ctx.fill();
            const gr = er * 3;
            const gd = ctx.createRadialGradient(px, py, er * 0.5, px, py, gr);
            gd.addColorStop(0, 'rgba(' + bFR + ',' + bFG + ',' + bFB + ',' + (0.3 * opacity) + ')');
            gd.addColorStop(1, 'rgba(' + bFR + ',' + bFG + ',' + bFB + ',0)');
            ctx.fillStyle = gd;
            ctx.beginPath(); ctx.arc(px, py, gr, 0, Math.PI * 2); ctx.fill();
          }
        }
      } else {
        // Historic / non-front: static eyes, no animation
        for (const eye of [EYE_LEFT, EYE_RIGHT]) {
          const px = bFX + eye.x * bFW, py = bFY + eye.y * bFH, er = EYE_R_FRAC * bFH;
          ctx.fillStyle = 'rgba(255,255,255,' + opacity + ')';
          ctx.beginPath(); ctx.arc(px, py, er, 0, Math.PI * 2); ctx.fill();
          const gr = er * 3;
          const gd = ctx.createRadialGradient(px, py, er * 0.5, px, py, gr);
          gd.addColorStop(0, 'rgba(' + bFR + ',' + bFG + ',' + bFB + ',' + (0.3 * opacity) + ')');
          gd.addColorStop(1, 'rgba(' + bFR + ',' + bFG + ',' + bFB + ',0)');
          ctx.fillStyle = gd;
          ctx.beginPath(); ctx.arc(px, py, gr, 0, Math.PI * 2); ctx.fill();
        }
      }
    }

    // Text labels drawn after face+glow so they composite in front
    if (nodeData && nodeData.stream) {
      const txtListening = isActive && nodeData.isListening;
      const txtColor = txtListening ? '255,204,0' : '255,255,255';
      ctx.font = 'bold 40px "JetBrains Mono", monospace';
      ctx.textAlign = 'center';
      if (nodeData.fmtDate) {
        ctx.fillStyle = 'rgba(' + txtColor + ',' + (0.9 * opacity) + ')';
        ctx.fillText(nodeData.fmtDate, bCX, bFY - 30);
      }
      ctx.fillStyle = 'rgba(' + txtColor + ',' + (0.9 * opacity) + ')';
      ctx.fillText(nodeData.stream + ' > ' + nodeData.topic, bCX, bFY + bFH + 55);
      // Last thinking text — over face, word-wrapped with dark backdrop
      if (isActive && nodeData.lastThinking && !nodeData.isListening) {
        ctx.font = '24px "JetBrains Mono", monospace';
        ctx.textAlign = 'center';
        // Wrap wider than face — +20% each side
        const wrapW = bFW * 1.5;
        const words = nodeData.lastThinking.split(/\s+/);
        const lines = [];
        let cur = '';
        for (const w of words) {
          const test = cur ? cur + ' ' + w : w;
          if (ctx.measureText(test).width > wrapW && cur) {
            lines.push(cur);
            cur = w;
          } else {
            cur = test;
          }
        }
        if (cur) lines.push(cur);
        // Cap lines so text doesn't flood past the face
        if (lines.length > 20) lines.length = 20;
        const lineH = 32;
        const tyStart = bFY + bFH * 0.08;  // over forehead
        // Subtle dark backdrop for readability
        const padX = 20, padY = 12;
        const blockH = lines.length * lineH;
        const blockW = wrapW + padX * 2;
        ctx.fillStyle = 'rgba(0,0,0,0.25)';
        ctx.fillRect(bCX - blockW / 2, tyStart - 30 - padY, blockW, blockH + padY * 2);
        // Draw text
        ctx.fillStyle = 'rgba(' + txtColor + ',' + (0.9 * opacity) + ')';
        let ty = tyStart;
        for (const ln of lines) {
          ctx.fillText(ln, bCX, ty);
          ty += lineH;
        }
      }
      ctx.textAlign = 'left';
    }

    ctx.globalAlpha = opacity;
    ctx.fillStyle = brainScanlinePattern;
    ctx.fillRect(0, 0, bW, bH);
    ctx.globalAlpha = 1;

    if (opacity >= 1.0) {
      ctx.fillStyle = brainVignetteGrad;
      ctx.fillRect(0, 0, bW, bH);
    }
  }

  async function rebuildBrainFrames() {
    if (!brainSized) return;
    const active = (sessionsData && sessionsData.active_sessions) || [];
    const hist = historyData || [];
    const aliveActive = active.filter(s => s.alive)
      .sort((a, b) => (b.started_at || 0) - (a.started_at || 0));
    const allSess = [...aliveActive, ...hist];
    // Clamp index within bounds (sessions can disappear between polls)
    const rotStart = Math.min(brainFrontIdx, Math.max(0, allSess.length - 1));
    brainFrontIdx = rotStart;
    const all = allSess.slice(rotStart, rotStart + NUM_FRAMES);

    // Check if front session changed — if so, clear cached events
    const newFront = all[0];
    const newKey = newFront ? (newFront.alive ? sessionKey(newFront) : ('hist:' + newFront.id)) : '';
    if (newKey !== brainFrontSessKey) {
      brainFrontToolEvents = [];
      brainFrontSessKey = newKey;
      brainTooltipPinned = false;
      brainHideTooltip();
    }
    // Invalidate cached events if tool count changed (active session got new tools)
    const prevNodeCount = brainFrames[0].nodeData ? brainFrames[0].nodeData.nodes.length : 0;
    const newToolCount = newFront ? (newFront.tool_count != null ? newFront.tool_count : (newFront.tool_chain || []).length) : 0;
    if (brainFrontToolEvents.length > 0 && newToolCount !== prevNodeCount) {
      brainFrontToolEvents = [];
      delete brainEventsCache[newKey];
    }
    // Trigger new-tool pulse when a live session adds tools
    if (newToolCount > prevNodeCount && prevNodeCount > 0) {
      brainNewNodeFlashUntil = Date.now() + 600;
    }

    brainFrameIsActive = new Array(NUM_FRAMES).fill(false);

    for (let i = 0; i < NUM_FRAMES; i++) {
      if (i >= all.length) {
        brainFrames[i].nodeData = null;
        continue;
      }
      const sess = all[i];
      brainFrameIsActive[i] = !!(sess.alive);

      // Fetch tool_chain on demand (list API only sends tool_count for efficiency)
      let toolChain = sess.tool_chain;
      // Skip fetch only when tool_count is explicitly known to be zero (active sessions starting up)
      if (!toolChain && sess.tool_count != null && sess.tool_count === 0) toolChain = [];
      if (!toolChain) {
        let cacheKey = sess.id ? ('' + sess.id) : (sess.stream + '\n' + sess.topic);
        if (brainToolChainCache[cacheKey]) {
          toolChain = brainToolChainCache[cacheKey];
          // Invalidate cache for active sessions if tool count changed
          if (sess.alive && toolChain.length !== (sess.tool_count || 0)) {
            toolChain = null;
            delete brainToolChainCache[cacheKey];
          }
        }
        if (!toolChain) {
          try {
            let evRes;
            if (sess.alive && sess.stream) {
              evRes = await fetch('/sessions/' + encodeURIComponent(sess.stream) + '/' + encodeURIComponent(sess.topic)).then(r => r.json());
              toolChain = evRes.tool_chain || [];
            } else if (sess.id) {
              evRes = await fetch('/history/' + sess.id + '/events').then(r => r.json());
              toolChain = (evRes.events || []).filter(e => e.kind === 'tool_use' && e.name).map(e => e.name);
            }
            if (toolChain) {
              const keys = Object.keys(brainToolChainCache);
              if (keys.length >= BRAIN_CACHE_MAX) delete brainToolChainCache[keys[0]];
              brainToolChainCache[cacheKey] = toolChain;
            }
          } catch(e) { console.warn('brain: failed to fetch tool chain for session', sess.id || sess.topic, e); }
        }
      }

      brainFrames[i].nodeData = brainBuildNodes(Object.assign({}, sess, toolChain ? { tool_chain: toolChain } : {}));
    }

    brainDirty = true;
    brainScheduleFrame();
  }

  let brainDirty = true;
  function brainScheduleFrame() {
    if (!brainRafId && _brainEl.style.display !== 'none') {
      brainRafId = requestAnimationFrame(brainRender);
    }
  }
  function brainRender() {
    brainRafId = null;
    if (!brainSized) { brainScheduleFrame(); return; }
    // Process deferred hit-test from mousemove (once per frame, not per event)
    if (_brainPendingMouseEvent) {
      const e = _brainPendingMouseEvent;
      _brainPendingMouseEvent = null;
      const bestIdx = brainHitTest(e);
      if (bestIdx !== brainHoveredNode) {
        brainHoveredNode = bestIdx;
        _brainEl.style.cursor = bestIdx >= 0 ? 'pointer' : '';
        if (bestIdx >= 0 && !brainTooltipPinned) {
          brainEnsureFrontEvents().then(() => { if (brainHoveredNode === bestIdx) brainShowTooltip(bestIdx); });
        } else if (bestIdx < 0 && !brainTooltipPinned) {
          brainHideTooltip();
        }
      }
    }
    for (let i = NUM_FRAMES - 1; i >= 0; i--) brainDrawFrame(brainFrames[i].ctx, brainFrames[i].nodeData, FRAME_OPACITY[i], brainFrameIsActive[i], i === 0 ? brainHoveredNode : -1);
    brainCurTiltX += (brainTiltX - brainCurTiltX) * 0.08;
    brainCurTiltY += (brainTiltY - brainCurTiltY) * 0.08;
    brainRig.style.transform = 'rotateX(' + brainCurTiltX + 'deg) rotateY(' + brainCurTiltY + 'deg)';
    // Keep animating only while tilt is converging or dirty
    const tiltDelta = Math.abs(brainTiltX - brainCurTiltX) + Math.abs(brainTiltY - brainCurTiltY);
    if (tiltDelta > 0.01 || brainDirty) {
      brainDirty = false;
      brainScheduleFrame();
    }
  }

  // Hit-test front frame nodes (shared between hover and click)
  // Project a canvas-space point to screen-space CSS px within #brain container,
  // accounting for perspective + rig rotation + transform-origin offset.
  const PERSP = 1800, ORIGIN_Z = -150;
  function brainProject(cx, cy, rect) {
    // Canvas coords → CSS coords relative to container center
    const sx = ((cx - bOX) / bVW) * rect.width - rect.width / 2;
    const sy = ((cy - bOY) / bVH) * rect.height - rect.height / 2;
    // Apply rig rotation (rotateX then rotateY) around origin offset
    const ax = brainCurTiltX * Math.PI / 180;
    const ay = brainCurTiltY * Math.PI / 180;
    const cosX = Math.cos(ax), sinX = Math.sin(ax);
    const cosY = Math.cos(ay), sinY = Math.sin(ay);
    // Point in 3D (z=0 on canvas plane, shifted by origin Z)
    let z = -ORIGIN_Z; // relative to transform-origin
    let y1 = sy * cosX - z * sinX;
    let z1 = sy * sinX + z * cosX;
    let x2 = sx * cosY + z1 * sinY;
    let z2 = -sx * sinY + z1 * cosY;
    // Shift back by origin
    z2 = z2 + ORIGIN_Z;
    // Perspective projection
    const scale = PERSP / (PERSP - z2);
    return { x: x2 * scale + rect.width / 2, y: y1 * scale + rect.height / 2, scale };
  }

  function brainHitTest(e) {
    const nd = brainFrames[0].nodeData;
    if (!nd || !nd.nodes) return -1;
    const rect = _brainEl.getBoundingClientRect();
    const mouseX = e.clientX - rect.left;
    const mouseY = e.clientY - rect.top;
    let bestIdx = -1, bestDist = Infinity;
    for (let i = 0; i < nd.nodes.length; i++) {
      const n = nd.nodes[i];
      const p = brainProject(n.endX, n.endY, rect);
      const dx = mouseX - p.x, dy = mouseY - p.y;
      const dist = Math.sqrt(dx * dx + dy * dy);
      const hitR = Math.max(12, (n.leafSize / bVW) * rect.width * p.scale + 8);
      if (dist < hitR && dist < bestDist) { bestDist = dist; bestIdx = i; }
      // Label box
      const digits = String(i + 1).length;
      const idxPad = digits * 14 + 10;
      const fullW = (n.labelW + idxPad) / bVW * rect.width * p.scale;
      const lx = n.dx < 0 ? p.x - fullW - 10 : p.x + 10;
      const ly = p.y;
      if (mouseX >= lx - 4 && mouseX <= lx + fullW + 8 && mouseY >= ly - 10 && mouseY <= ly + 14) { bestDist = 0; bestIdx = i; }
    }
    return bestIdx;
  }

  // Cached DOM refs (must be declared before ResizeObserver and mousemove handler)
  const _brainEl = document.getElementById('brain');
  const _sbEl = document.getElementById('session-brain');
  const _sbTooltipEl = document.getElementById('sb-tooltip');
  const _brainTooltipEl = document.getElementById('brain-tooltip');

  // Mouse tilt for brain view — hit-test deferred to RAF to avoid O(N) trig per mousemove
  let brainHoveredNode = -1;
  let _brainPendingMouseEvent = null;
  addEventListener('mousemove', (e) => {
    if (_brainEl.style.display === 'none') return;
    if (e.target.closest('#brain-tooltip')) return;
    brainTiltY = (e.clientX / innerWidth - 0.5) * 45;
    brainTiltX = -(e.clientY / innerHeight - 0.5) * 45;
    _brainPendingMouseEvent = e;
    brainDirty = true;
    brainScheduleFrame();
  });

  // Click on home brain — pin/unpin tooltip
  _brainEl.addEventListener('click', (e) => {
    if (e.target.closest('#brain-tooltip')) return;
    const bestIdx = brainHitTest(e);
    if (bestIdx >= 0) {
      brainTooltipPinned = true;
      brainHoveredNode = bestIdx;
      brainEnsureFrontEvents().then(() => { if (brainHoveredNode === bestIdx) brainShowTooltip(bestIdx); });
    } else {
      brainTooltipPinned = false;
      brainHideTooltip();
    }
  });

  // ResizeObserver handles panel show/hide, not just window resize
  new ResizeObserver(() => {
    if (_brainEl.style.display !== 'none') {
      brainResize();
      brainDirty = true;
      brainScheduleFrame();
    }
  }).observe(_brainEl);
  new ResizeObserver(() => {
    if (_sbEl.style.display !== 'none') {
      sbResize();
      sbRebuildNodes();
      sbDirty = true;
      sbScheduleFrame();
    }
  }).observe(_sbEl);

  // Periodic redraw for eye animations, error glow, and new-tool pulse
  setInterval(() => {
    if (_brainEl.style.display !== 'none') {
      const needsAnim = brainFrameIsActive.some(Boolean)
        || Date.now() < brainNewNodeFlashUntil
        || brainFrontToolEvents.some(e => e && e.isError);
      if (needsAnim) {
        brainDirty = true;
        brainScheduleFrame();
      }
    }
  }, 100);

  // ── Session brain (single-session 3D view below trace) ──
  let sbCanvas, sbCtx, sbRig;
  let sbW, sbH, sbVW, sbVH, sbOX, sbOY, sbCX, sbCY, sbFX, sbFY, sbFW, sbFH;
  let sbGrid, sbScanline, sbVignette, sbFaceGlowGrad, sbFaceGlowR, sbBlur4, sbBlur10;
  let sbSized = false, sbDirty = false, sbRafId = null;
  let sbNodeData = null, sbIsActive = false, sbSessData = null;
  let sbTiltX = 0, sbTiltY = 0, sbCurTiltX = 0, sbCurTiltY = 0;

  // Init session brain refs
  (function() {
    const div = document.getElementById('sbf0');
    sbCanvas = div.querySelector('canvas');
    sbCtx = sbCanvas.getContext('2d');
    sbRig = document.getElementById('session-brain-rig');
    sbRig.style.transform = 'rotateX(0deg) rotateY(0deg)'; // Session brain is always forward-facing
  })();

  function sbResize() {
    if (!_sbEl || _sbEl.style.display === 'none') return;
    const rect = _sbEl.getBoundingClientRect();
    if (rect.width === 0 || rect.height === 0) return;
    const dpr = devicePixelRatio || 1;
    sbVW = Math.round(rect.width * dpr); sbVH = Math.round(rect.height * dpr);
    sbW = Math.round(sbVW * 1.5); sbH = Math.round(sbVH * 1.5);
    sbOX = (sbW - sbVW) / 2; sbOY = (sbH - sbVH) / 2;
    sbCX = sbOX + sbVW / 2; sbCY = sbOY + sbVH * 0.45;
    sbFH = sbVH * 0.55; sbFW = sbFH * (FACE_IMG_W / FACE_IMG_H);
    sbFX = sbCX - sbFW / 2; sbFY = sbCY - sbFH / 2;
    sbCanvas.width = sbW; sbCanvas.height = sbH;
    sbRebuildStatic();
    sbSized = true;
  }

  function sbRebuildNodes() {
    if (!sbSessData || !sbSized) return;
    const save = [bW, bH, bVW, bVH, bOX, bOY, bCX, bCY, bFX, bFY, bFW, bFH];
    bW = sbW; bH = sbH; bVW = sbVW; bVH = sbVH;
    bOX = sbOX; bOY = sbOY; bCX = sbCX; bCY = sbCY;
    bFX = sbFX; bFY = sbFY; bFW = sbFW; bFH = sbFH;
    sbNodeData = brainBuildNodes(sbSessData);
    [bW, bH, bVW, bVH, bOX, bOY, bCX, bCY, bFX, bFY, bFW, bFH] = save;
  }

  function sbRebuildStatic() {
    const sp = Math.max(30, Math.min(60, sbW / 30));
    sbGrid = document.createElement('canvas');
    sbGrid.width = sbW; sbGrid.height = sbH;
    const gc = sbGrid.getContext('2d');
    gc.strokeStyle = 'rgba(0,255,136,0.015)';
    gc.lineWidth = 0.5;
    gc.beginPath();
    for (let x = 0; x < sbW; x += sp) { gc.moveTo(x, 0); gc.lineTo(x, sbH); }
    for (let y = 0; y < sbH; y += sp) { gc.moveTo(0, y); gc.lineTo(sbW, y); }
    gc.stroke();

    const sc = document.createElement('canvas');
    sc.width = 1; sc.height = 3;
    const sctx = sc.getContext('2d');
    sctx.fillStyle = 'rgba(0,0,0,0.03)';
    sctx.fillRect(0, 0, 1, 1);
    sbScanline = sbCtx.createPattern(sc, 'repeat');

    sbVignette = sbCtx.createRadialGradient(sbCX, sbCY, sbH * 0.35, sbCX, sbCY, sbH * 0.9);
    sbVignette.addColorStop(0, 'rgba(0,0,0,0)');
    sbVignette.addColorStop(1, 'rgba(0,0,0,0.7)');

    const glowR = Math.max(sbFW, sbFH) * 1.2;
    sbFaceGlowGrad = sbCtx.createRadialGradient(sbCX, sbCY, sbFH * 0.25, sbCX, sbCY, glowR);
    sbFaceGlowGrad.addColorStop(0, 'rgba(' + bFR + ',' + bFG + ',' + bFB + ',0.12)');
    sbFaceGlowGrad.addColorStop(0.3, 'rgba(' + bFR + ',' + bFG + ',' + bFB + ',0.06)');
    sbFaceGlowGrad.addColorStop(0.6, 'rgba(' + bFR + ',' + bFG + ',' + bFB + ',0.02)');
    sbFaceGlowGrad.addColorStop(1, 'rgba(' + bFR + ',' + bFG + ',' + bFB + ',0)');
    sbFaceGlowR = glowR;

    if (faceImg) {
      sbBlur4 = document.createElement('canvas');
      sbBlur4.width = sbW; sbBlur4.height = sbH;
      const c4 = sbBlur4.getContext('2d');
      c4.filter = 'blur(4px)';
      c4.drawImage(faceImg, sbFX - 2, sbFY - 2, sbFW + 4, sbFH + 4);

      sbBlur10 = document.createElement('canvas');
      sbBlur10.width = sbW; sbBlur10.height = sbH;
      const c10 = sbBlur10.getContext('2d');
      c10.filter = 'blur(10px)';
      c10.drawImage(faceImg, sbFX - 6, sbFY - 6, sbFW + 12, sbFH + 12);
    }
  }

  function sbDrawFrame() {
    // Reuse brainDrawFrame but swap global sizing vars temporarily
    const save = [bW, bH, bVW, bVH, bOX, bOY, bCX, bCY, bFX, bFY, bFW, bFH,
                  brainGridCanvas, brainScanlinePattern, brainVignetteGrad, brainFaceGlowGrad, brainFaceGlowR, faceBlur4, faceBlur10];
    bW = sbW; bH = sbH; bVW = sbVW; bVH = sbVH;
    bOX = sbOX; bOY = sbOY; bCX = sbCX; bCY = sbCY;
    bFX = sbFX; bFY = sbFY; bFW = sbFW; bFH = sbFH;
    brainGridCanvas = sbGrid; brainScanlinePattern = sbScanline;
    brainVignetteGrad = sbVignette; brainFaceGlowGrad = sbFaceGlowGrad; brainFaceGlowR = sbFaceGlowR;
    faceBlur4 = sbBlur4; faceBlur10 = sbBlur10;

    brainDrawFrame(sbCtx, sbNodeData, 1.0, sbIsActive, sbHoveredNode);

    [bW, bH, bVW, bVH, bOX, bOY, bCX, bCY, bFX, bFY, bFW, bFH,
     brainGridCanvas, brainScanlinePattern, brainVignetteGrad, brainFaceGlowGrad, brainFaceGlowR, faceBlur4, faceBlur10] = save;
  }

  function sbScheduleFrame() {
    if (!sbRafId && _sbEl.style.display !== 'none') {
      sbRafId = requestAnimationFrame(sbRender);
    }
  }

  function sbRender() {
    sbRafId = null;
    if (!sbSized) { sbScheduleFrame(); return; }
    sbDrawFrame();
    if (sbDirty) {
      sbDirty = false;
      sbScheduleFrame();
    }
  }

  // Eye animation for session brain
  setInterval(() => {
    if (_sbEl.style.display !== 'none' && sbIsActive) {
      sbDirty = true;
      sbScheduleFrame();
    }
  }, 100);

  // ── Session brain hover glow + click tooltip ──
  // Per-node event data for tooltip (populated alongside brainBuildNodes)
  let sbToolEvents = [];  // array of tool event objects, parallel to tool_chain
  let sbHoveredNode = -1;

  // Hit-test using the container rect (reliable — not affected by 3D transforms)
  // The container is the visible area; canvas is 150% with -25% CSS offset.
  // Mouse in container coords maps to canvas pixel coords via:
  //   canvasX = (mouseX / containerW) * sbVW + sbOX
  function sbHitTest(e) {
    if (!sbNodeData || !sbNodeData.nodes) return -1;
    const rect = _sbEl.getBoundingClientRect();
    const mx = ((e.clientX - rect.left) / rect.width) * sbVW + sbOX;
    const my = ((e.clientY - rect.top) / rect.height) * sbVH + sbOY;
    let bestDist = Infinity, bestIdx = -1;
    for (let i = 0; i < sbNodeData.nodes.length; i++) {
      const nd = sbNodeData.nodes[i];
      // Check circle hit
      const dx = mx - nd.endX, dy = my - nd.endY;
      const dist = Math.sqrt(dx * dx + dy * dy);
      const hitR = nd.leafSize + 8;
      if (dist < hitR && dist < bestDist) {
        bestDist = dist;
        bestIdx = i;
      }
      // Check label bounding box hit
      const digits = String(i + 1).length;
      const idxPad = digits * 14 + 10;
      const fullW = nd.labelW + idxPad;
      const lx = nd.dx < 0 ? nd.endX - fullW - 30 : nd.endX + 22;
      const ly = nd.endY + 7;
      if (mx >= lx - 9 && mx <= lx - 9 + fullW + 18 && my >= ly - 20 && my <= ly + 8) {
        bestDist = 0;
        bestIdx = i;
      }
    }
    return bestIdx;
  }

  // Attach hover/click to the session-brain container
  let sbTooltipPinned = false;
  let sbTooltipIdx = -1;

  function sbShowTooltip(idx) {
    if (!sbNodeData || !sbNodeData.nodes || idx < 0) return;
    const tt = _sbTooltipEl;
    const nd = sbNodeData.nodes[idx];
    const te = sbToolEvents[idx] || {};
    const total = sbNodeData.nodes.length;
    let h = '<div class="tt-header"><span class="tt-tool-name">' + esc(te.name || nd.label || '?') + '</span><span class="tt-tool-idx">' + (idx + 1) + ' of ' + total + '</span></div>';
    if (te.input) {
      const txt = fmtJson(te.input.slice(0, 800));
      h += '<div class="tt-block tt-in"><span class="tt-tag tt-tag-in">Args</span>' + escNl(txt) + '</div>';
    }
    if (te.result) {
      const txt = fmtJson(te.result.slice(0, 800));
      const cls = te.isError ? 'tt-err' : 'tt-out';
      const tagCls = te.isError ? 'tt-tag-err' : 'tt-tag-out';
      h += '<div class="tt-block ' + cls + '"><span class="tt-tag ' + tagCls + '">' + (te.isError ? 'Error' : 'Result') + '</span>' + escNl(txt) + '</div>';
    }
    if (!te.input && !te.result) {
      if (sbToolEvents.length === 0) {
        h += '<div class="tt-block" style="color:#505050">Loading\u2026</div>';
      } else {
        h += '<div class="tt-block" style="color:#505050">' + esc(nd.label) + '</div>';
      }
    }
    tt.innerHTML = h;
    const tc = nd.tc;
    tt.style.borderColor = 'rgb(' + tc[0] + ',' + tc[1] + ',' + tc[2] + ')';
    const containerRect = _sbEl.getBoundingClientRect();
    const nodeCSS_X = ((nd.endX - sbOX) / sbVW) * containerRect.width;
    const nodeCSS_Y = ((nd.endY - sbOY) / sbVH) * containerRect.height;
    const circR = (nd.leafSize / sbVW) * containerRect.width;
    // Measure tooltip
    tt.style.left = '-9999px'; tt.style.top = '0'; tt.style.display = '';
    const ttW = tt.offsetWidth, ttH = tt.offsetHeight;
    const gap = 6;
    // Place above-right or above-left of circle, flip if no room
    let ttLeft, ttTop;
    if (nd.dx >= 0) {
      ttLeft = nodeCSS_X + circR + gap;
      if (ttLeft + ttW > containerRect.width - 8) ttLeft = nodeCSS_X - circR - gap - ttW;
    } else {
      ttLeft = nodeCSS_X - circR - gap - ttW;
      if (ttLeft < 8) ttLeft = nodeCSS_X + circR + gap;
    }
    ttTop = nodeCSS_Y - circR - ttH;
    if (ttTop < 8) ttTop = nodeCSS_Y + circR + gap;
    if (ttLeft < 8) ttLeft = 8;
    if (ttLeft + ttW > containerRect.width - 8) ttLeft = containerRect.width - 8 - ttW;
    tt.style.left = ttLeft + 'px';
    tt.style.top = ttTop + 'px';
    tt.style.display = '';
    sbTooltipIdx = idx;
  }

  function sbHideTooltip() {
    _sbTooltipEl.style.display = 'none';
    sbTooltipPinned = false;
    sbTooltipIdx = -1;
  }

  // Hover: glow + show tooltip (unless pinned on a different node)
  _sbEl.addEventListener('mousemove', (e) => {
    if (e.target.closest('#sb-tooltip')) return;
    const idx = sbHitTest(e);
    if (idx !== sbHoveredNode) {
      sbHoveredNode = idx;
      sbDirty = true;
      sbScheduleFrame();
      _sbEl.style.cursor = idx >= 0 ? 'pointer' : '';
    }
    if (!sbTooltipPinned) {
      if (idx >= 0) sbShowTooltip(idx);
      else { _sbTooltipEl.style.display = 'none'; sbTooltipIdx = -1; }
    }
  });
  _sbEl.addEventListener('mouseleave', () => {
    if (sbHoveredNode >= 0) {
      sbHoveredNode = -1;
      sbDirty = true;
      sbScheduleFrame();
    }
    _sbEl.style.cursor = '';
    if (!sbTooltipPinned) {
      _sbTooltipEl.style.display = 'none';
      sbTooltipIdx = -1;
    }
  });

  // Click: pin/unpin tooltip
  _sbEl.addEventListener('click', (e) => {
    if (e.target.closest('#sb-tooltip')) return;
    const idx = sbHitTest(e);
    if (idx < 0) { sbHideTooltip(); return; }
    if (sbTooltipPinned && sbTooltipIdx === idx) { sbHideTooltip(); return; }
    sbShowTooltip(idx);
    sbTooltipPinned = true;
  });

  function brainGetAllSessions() {
    const active = (sessionsData && sessionsData.active_sessions) || [];
    const hist = historyData || [];
    return [...active.filter(s => s.alive).sort((a, b) => (b.started_at || 0) - (a.started_at || 0)), ...hist];
  }

  function brainSessKey(s) {
    return s.alive ? sessionKey(s) : ('hist:' + s.id);
  }

  // Navigate to adjacent session from current detail view
  function navigateAdjacentSession(delta) {
    const all = brainGetAllSessions();
    if (all.length <= 1) return;
    let curIdx = all.findIndex(s => brainSessKey(s) === selectedKey);
    if (curIdx < 0) curIdx = 0;
    const newIdx = Math.max(0, Math.min(curIdx + delta, all.length - 1));
    if (newIdx === curIdx) {
      // At the wall — auto-load more history if going forward
      if (delta > 0 && historyTotal > (historyData || []).length) loadMoreHistory();
      return;
    }
    const s = all[newIdx];
    if (s.alive) {
      selectedKey = sessionKey(s);
      selectedType = 'active';
      const sid = sessionIdOf(s);
      if (sid) window.history.replaceState(null, '', '?session=' + sid);
      renderSidebar();
      fetchDetail();
    } else if (s.id) {
      selectedKey = 'hist:' + s.id;
      selectedType = 'history';
      window.history.replaceState(null, '', '?session=' + (s.session_id || s.id));
      renderSidebar();
      renderHistoryDetail(s.id);
    }
  }

  function brainNavigateToFrontSession() {
    const allSess = brainGetAllSessions();
    const rotStart = Math.min(brainFrontIdx, Math.max(0, allSess.length - 1));
    const frontSess = allSess[rotStart];
    if (!frontSess) return;
    if (frontSess.alive) {
      selectedKey = sessionKey(frontSess);
      selectedType = 'active';
      const sid = sessionIdOf(frontSess);
      if (sid) window.history.replaceState(null, '', '?session=' + sid);
      showTimelineView();
      renderSidebar();
      fetchDetail();
    } else if (frontSess.id) {
      selectedKey = 'hist:' + frontSess.id;
      selectedType = 'history';
      window.history.replaceState(null, '', '?session=' + (frontSess.session_id || frontSess.id));
      showTimelineView();
      renderSidebar();
      renderHistoryDetail(frontSess.id);
    }
    brainHoveredNode = -1;
    brainTooltipPinned = false;
    brainHideTooltip();
  }

  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
      sbHideTooltip();
      brainTooltipPinned = false;
      brainHideTooltip();
      brainHoveredNode = -1;
      brainDirty = true;
      brainScheduleFrame();
      // If viewing a session, go home to brain overview
      if (selectedKey) {
        selectedKey = null;
        selectedType = null;
        historyDetailLoaded = null;
        _lastBrainFocusKey = null;
        window.history.replaceState(null, '', location.pathname);
        renderSidebar();
        showBrainView();
        if (brainRafId) { cancelAnimationFrame(brainRafId); brainRafId = null; }
        rebuildBrainFrames();
      }
      return;
    }

    // ── Session detail page: ↑↓ = sessions, ←→ = tools ──
    if (_sbEl.style.display !== 'none' && selectedKey) {
      if (e.key === 'ArrowUp') {
        e.preventDefault();
        sbHideTooltip();
        navigateAdjacentSession(-1);
        return;
      } else if (e.key === 'ArrowDown') {
        e.preventDefault();
        sbHideTooltip();
        navigateAdjacentSession(1);
        return;
      } else if (e.key === 'ArrowRight') {
        e.preventDefault();
        if (!sbNodeData || !sbNodeData.nodes || sbNodeData.nodes.length === 0) return;
        const next = sbHoveredNode < 0 ? 0 : Math.min(sbHoveredNode + 1, sbNodeData.nodes.length - 1);
        sbHoveredNode = next;
        sbTooltipPinned = true;
        sbDirty = true;
        sbScheduleFrame();
        sbShowTooltip(next);
        return;
      } else if (e.key === 'ArrowLeft') {
        e.preventDefault();
        if (!sbNodeData || !sbNodeData.nodes || sbNodeData.nodes.length === 0) return;
        const prev = sbHoveredNode <= 0 ? 0 : sbHoveredNode - 1;
        sbHoveredNode = prev;
        sbTooltipPinned = true;
        sbDirty = true;
        sbScheduleFrame();
        sbShowTooltip(prev);
        return;
      }
    }

    // ── Home brain view: ↑↓ = sessions, ←→ = tools ──
    if (_brainEl.style.display === 'none') return;
    const nd = brainFrames[0].nodeData;
    if (e.key === 'ArrowRight') {
      e.preventDefault();
      if (!nd || !nd.nodes || nd.nodes.length === 0) return;
      const next = brainHoveredNode < 0 ? 0 : Math.min(brainHoveredNode + 1, nd.nodes.length - 1);
      brainHoveredNode = next;
      brainTooltipPinned = true;
      brainDirty = true;
      brainScheduleFrame();
      brainEnsureFrontEvents().then(() => { if (brainHoveredNode === next) brainShowTooltip(next); });
    } else if (e.key === 'ArrowLeft') {
      e.preventDefault();
      if (!nd || !nd.nodes || nd.nodes.length === 0) return;
      const prev = brainHoveredNode <= 0 ? 0 : brainHoveredNode - 1;
      brainHoveredNode = prev;
      brainTooltipPinned = true;
      brainDirty = true;
      brainScheduleFrame();
      brainEnsureFrontEvents().then(() => { if (brainHoveredNode === prev) brainShowTooltip(prev); });
    } else if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
      e.preventDefault();
      const allSessCount = brainGetAllSessions().length;
      if (allSessCount <= 1) return;
      const forward = e.key === 'ArrowDown';
      // Clamp: don't wrap around — stop at first/last session
      if (forward) {
        if (brainFrontIdx >= allSessCount - 1) return;  // at the wall
        brainFrontIdx++;
        // Auto-load more history when within 2 of the end
        if (brainFrontIdx >= allSessCount - 2 && historyTotal > (historyData || []).length) {
          loadMoreHistory();
        }
      } else {
        if (brainFrontIdx <= 0) return;
        brainFrontIdx--;
      }
      brainHoveredNode = -1;
      brainTooltipPinned = false;
      brainHideTooltip();
      // Animate: front drops out, others shift forward (or reverse)
      for (let i = 0; i < NUM_FRAMES; i++) brainFrames[i].div.classList.add('animating');
      if (forward) {
        // Front drops down + fades; rest move forward one Z slot
        brainFrames[0].div.style.transform = 'translateZ(' + FRAME_Z[0] + 'px) translateY(120%)';
        brainFrames[0].div.style.opacity = '0';
        for (let i = 1; i < NUM_FRAMES; i++) {
          brainFrames[i].div.style.transform = 'translateZ(' + FRAME_Z[i - 1] + 'px)';
          brainFrames[i].div.style.opacity = '' + FRAME_OPACITY[i - 1];
        }
      } else {
        // Front pushes back; new one rises from below
        for (let i = 0; i < NUM_FRAMES - 1; i++) {
          brainFrames[i].div.style.transform = 'translateZ(' + FRAME_Z[i + 1] + 'px)';
          brainFrames[i].div.style.opacity = '' + FRAME_OPACITY[i + 1];
        }
        brainFrames[NUM_FRAMES - 1].div.style.opacity = '0';
      }
      setTimeout(async () => {
        for (let i = 0; i < NUM_FRAMES; i++) {
          brainFrames[i].div.classList.remove('animating');
          brainFrames[i].div.style.transform = 'translateZ(' + FRAME_Z[i] + 'px)';
          brainFrames[i].div.style.opacity = '';
        }
        await rebuildBrainFrames();
        renderSidebar();
      }, 280);
    } else if (e.key === 'Enter') {
      // Navigate to the front session's detail/trace view
      brainNavigateToFrontSession();
    }
  });

  // Build and show session brain for a given session object (with tool_chain)
  async function showSessionBrain(sess, isActive, events) {
    if (!sess) { _sbEl.style.display = 'none'; return; }

    let toolChain = sess.tool_chain;
    let evts = events || [];
    if (!toolChain && sess.id && !sess.alive) {
      const cacheKey = '' + sess.id;
      if (brainToolChainCache[cacheKey]) {
        toolChain = brainToolChainCache[cacheKey];
      } else {
        try {
          const evRes = await fetch('/history/' + sess.id + '/events').then(r => r.json());
          evts = evRes.events || [];
          toolChain = evts.filter(e => e.kind === 'tool_use' && e.name).map(e => e.name);
          const keys = Object.keys(brainToolChainCache);
          if (keys.length >= BRAIN_CACHE_MAX) delete brainToolChainCache[keys[0]];
          brainToolChainCache[cacheKey] = toolChain;
        } catch(e) { console.warn('session-brain: failed to fetch tool chain', e); }
      }
    }

    const merged = Object.assign({}, sess, toolChain ? { tool_chain: toolChain } : {});

    // Build tool event data for tooltips (correlate tool_use with tool_result)
    sbToolEvents = brainBuildToolEventsFromRaw(evts);

    _sbEl.style.display = '';
    sbIsActive = !!isActive;
    sbSessData = merged;

    // Need sizing before building nodes (brainBuildNodes uses global bW etc.)
    if (!sbSized) sbResize();
    if (!sbSized) return;

    sbRebuildNodes();
    sbDirty = true;
    sbScheduleFrame();

    // Re-show pinned tooltip after rebuild (node positions may shift)
    const tc = (merged.tool_chain || []).length;
    if (sbTooltipPinned && sbHoveredNode >= 0 && sbHoveredNode < tc) {
      sbShowTooltip(sbHoveredNode);
    }
  }

  // ── View switching ──
  function _teardownMemoryViz() {
    document.getElementById('memory-panel').style.display = 'none';
    if (memoryVisible && memoryPollTimer) { clearInterval(memoryPollTimer); memoryPollTimer = null; }
    memoryVisible = false;
    _kgAutoSpin = false; cancelAnimationFrame(_kgSpinFrame);
    _coocAutoSpin = false; cancelAnimationFrame(_coocSpinFrame);
  }

  function showBrainView() {
    _brainEl.style.display = '';
    document.getElementById('pane-scroll').style.display = 'none';
    document.getElementById('pane-header').style.display = 'none';
    _sbEl.style.display = 'none';
    _sbTooltipEl.style.display = 'none';
    document.getElementById('brain-legend').style.display = '';
    _teardownMemoryViz();
    sbHoveredNode = -1;
    if (sbRafId) { cancelAnimationFrame(sbRafId); sbRafId = null; }
    if (!brainSized) brainResize();
    brainDirty = true;
    brainScheduleFrame();
  }

  function showTimelineView() {
    _brainEl.style.display = 'none';
    _brainTooltipEl.style.display = 'none';
    brainTooltipPinned = false;
    document.getElementById('pane-scroll').style.display = '';
    document.getElementById('pane-header').style.display = '';
    _teardownMemoryViz();
    brainHoveredNode = -1;
    _brainEl.style.cursor = '';
    if (brainRafId) { cancelAnimationFrame(brainRafId); brainRafId = null; }
  }

  // Click Maestro header to return to brain view
  document.querySelector('.header h1').style.cursor = 'pointer';
  document.querySelector('.header h1').addEventListener('click', async () => {
    selectedKey = null;
    selectedType = null;
    historyDetailLoaded = null;
    _lastBrainFocusKey = null;
    window.history.replaceState(null, '', location.pathname);
    renderSidebar();
    showBrainView();
    // Cancel the frame showBrainView scheduled — rebuild will schedule its own after async fetch
    if (brainRafId) { cancelAnimationFrame(brainRafId); brainRafId = null; }
    await rebuildBrainFrames();
  });

  // ── Helpers ──
  const STREAM_COLORS = JSON.parse(document.getElementById('stream-colors').textContent);

  function streamColor(name) {
    let h = 0;
    for (let i = 0; i < name.length; i++) h = name.charCodeAt(i) + ((h << 5) - h);
    return STREAM_COLORS[Math.abs(h) % STREAM_COLORS.length];
  }

  function fmtElapsed(sec) {
    const s = Math.floor(sec);
    if (s >= 86400) return Math.floor(s/86400) + 'd ' + Math.floor((s%86400)/3600) + 'h';
    if (s >= 3600) return Math.floor(s/3600) + 'h ' + Math.floor((s%3600)/60) + 'm';
    if (s >= 60) return Math.floor(s/60) + 'm ' + (s%60) + 's';
    return s + 's';
  }


  function fmtTimeAgo(ts) {
    const sec = Math.floor(Date.now()/1000 - ts);
    if (sec < 60) return 'just now';
    if (sec < 3600) return Math.floor(sec/60) + 'm ago';
    if (sec < 86400) return Math.floor(sec/3600) + 'h ago';
    return Math.floor(sec/86400) + 'd ago';
  }

  function shortTool(name) {
    if (name.startsWith('mcp__')) {
      const rest = name.slice(5);
      const idx = rest.indexOf('__');
      if (idx !== -1) return rest.slice(0, idx) + '.' + rest.slice(idx+2);
      return rest;
    }
    return name;
  }

  function shortModel(m) {
    if (!m) return '';
    // Extract version like "4.6" from "claude-opus-4-6" or "claude-sonnet-4-6-20260301"
    let family = '';
    if (m.includes('opus')) family = 'opus';
    else if (m.includes('sonnet')) family = 'sonnet';
    else if (m.includes('haiku')) family = 'haiku';
    else return m;
    // Match family name followed by major-minor version digits
    const vm = m.match(new RegExp(family + '[.-](\\d+)[.-](\\d+)'));
    if (vm) return family + vm[1] + '.' + vm[2];
    return family;
  }

  const _escEl = document.createElement('div');
  function esc(s) {
    _escEl.textContent = s;
    return _escEl.innerHTML;
  }

  function escNl(s) {
    return esc(s).replace(/\\n/g, '\n').replace(/\\t/g, '\t');
  }

  function fmtJson(s) {
    try {
      const obj = JSON.parse(s);
      return JSON.stringify(obj, null, 2);
    } catch(e) {
      return s;
    }
  }

  // ── Tool classification ──
  function classifyTool(name) {
    const server = shortTool(name).split('.')[0];
    if (['github-search', 'knowledge', 'app-read-replica', 'newrelic'].includes(server)) return 'search';
    return 'other';
  }

  // Hide these tool_result confirmations entirely
  const HIDE_RESULTS = new Set([
    'mcp__chat__reply', 'mcp__chat__send_message', 'mcp__chat__send_direct_message',
    'mcp__chat__add_reaction', 'mcp__chat__typing', 'mcp__chat__stop_typing',
    'mcp__chat__end_session', 'mcp__chat__sign_off', 'mcp__chat__edit_message',
  ]);

  // (set_context and get_messages now handled in chat-parsing branch)

  function extractSearchSummary(name, inputStr) {
    try {
      const args = JSON.parse(inputStr);
      const sn = shortTool(name);
      if (sn.startsWith('github-search.code')) return 'code: "' + (args.query || '').slice(0, 60) + '"' + (args.repo ? ' in ' + args.repo : '');
      if (sn.startsWith('github-search.file')) return (args.repo || '') + '/' + (args.path || '');
      if (sn === 'github-search.pr') return (args.repo || '') + ' PR #' + (args.pr_number || '');
      if (sn.startsWith('github-search.prs')) return (args.repo || '') + ' PRs (' + (args.state || 'open') + ')';
      if (sn.startsWith('github-search.repos')) return 'repos: "' + (args.query || '').slice(0, 60) + '"';
      if (sn.startsWith('github-search.branches')) return (args.repo || '') + ' branches';
      if (sn.startsWith('knowledge.chat_search')) return 'chat: "' + (args.query || '').slice(0, 60) + '"';
      if (sn.startsWith('app-read-replica.query')) return 'sql: ' + (args.sql || '').slice(0, 80);
      if (sn.startsWith('app-read-replica.get_table_schema')) return 'schema: ' + (args.table_name || '');
      if (sn.startsWith('app-read-replica.list_tables')) return 'list tables';
      if (sn.startsWith('newrelic.query')) return 'nrql: ' + (args.nrql || '').slice(0, 80);
      if (sn.startsWith('newrelic.logs')) return 'logs: "' + (args.pattern || '%') + '" since ' + (args.since || '1 hour ago');
      if (sn.startsWith('newrelic.errors')) return 'errors since ' + (args.since || '1 hour ago');
      if (sn.startsWith('newrelic.metrics')) return 'metric: ' + (args.metric_name || '') + (args.facet ? ' by ' + args.facet : '');
      return sn;
    } catch(e) { return shortTool(name); }
  }

  function parseUserMessages(content) {
    // Parse <msg user="Name" ...>content</msg> blocks from the chat MCP server.
    // Also handles legacy <<<EXTERNAL_UNTRUSTED_CONTENT>>> format for
    // sessions that started before the migration.
    const blocks = [];
    const norm = content.replace(/\\"/g, '"');

    // New format: <msg user="Name" ...>content</msg>
    const msgRe = /<msg\s+user="([^"]*)"[^>]*>([\s\S]*?)<\/msg>/g;
    let m;
    while ((m = msgRe.exec(norm)) !== null) {
      blocks.push({ sender: m[1], text: m[2].trim() });
    }
    if (blocks.length > 0) return blocks;

    // Legacy format: <<<EXTERNAL_UNTRUSTED_CONTENT source="zulip_message:Name">>>
    const legacyRe = /<<<EXTERNAL_UNTRUSTED_CONTENT source="zulip_message:([^"]*)">>>[\s\S]*?<<<END_EXTERNAL_UNTRUSTED_CONTENT>>>/g;
    while ((m = legacyRe.exec(norm)) !== null) {
      const full = m[0];
      const hEnd = full.indexOf('>>>') + 3;
      const fStart = full.lastIndexOf('<<<END_EXTERNAL_UNTRUSTED_CONTENT>>>');
      const body = full.slice(hEnd, fStart).trim();
      const nl = body.indexOf('\n');
      const msgText = nl >= 0 ? body.slice(nl + 1).trim() : body;
      blocks.push({ sender: m[1], text: msgText });
    }
    return blocks;
  }

  function extractBotMessage(inputStr) {
    try {
      const args = JSON.parse(inputStr);
      return args.content || args.comment || '';
    } catch(e) { return ''; }
  }

  function extractReactEmoji(inputStr) {
    try {
      const args = JSON.parse(inputStr);
      return args.emoji_name || args.emoji || '';
    } catch(e) { return ''; }
  }

  function extractContext(inputStr) {
    try {
      const args = JSON.parse(inputStr);
      const stream = args.stream || '';
      const topic = args.topic || '';
      if (stream && topic) return '#' + stream + ' > ' + topic;
      if (stream) return '#' + stream;
      return '';
    } catch(e) { return ''; }
  }

  function sessionKey(s) { return s.stream + '\n' + s.topic; }
  function sessionIdOf(s) { return s.session_id || ''; }
  function zulipNarrowUrl(stream, topic, messageId) {
    if (!chatSite || !stream || stream.startsWith('__')) return '';
    const topicEnc = encodeURIComponent(topic).replace(/%/g, '.');
    const streamSlug = stream.replace(/ /g, '-');
    let url = chatSite + '/#narrow/channel/' + streamSlug + '/topic/' + topicEnc;
    if (messageId) url += '/near/' + messageId;
    return url;
  }

  function isDmSession(s) { return s.stream === '__scheduled__' && (s.topic || '').startsWith('dm-'); }
  function dmEmail(s) { return (s.topic || '').replace(/^dm-/, ''); }
  function dmDisplayName(email) {
    if (!email) return '';
    if (_zulipUsers) {
      const u = _zulipUsers.find(u => u.email === email);
      if (u) return u.full_name;
    }
    const local = email.split('@')[0];
    return local.replace(/[._-]/g, ' ');
  }

  function firstName(email) {
    if (!email) return '';
    const local = email.split('@')[0];
    // 'admin.jones' → 'admin', 'admin' → 'admin'
    return local.split(/[._-]/)[0];
  }

  // ── Cron timezone helpers ──
  // Cron fields are stored in the job's timezone (not UTC). No conversion needed
  // at API boundaries — the backend handles timezone via APScheduler.
  const _browserTz = Intl.DateTimeFormat().resolvedOptions().timeZone;

  // Build grouped timezone options HTML (cached, reused by all tz selects)
  const _tzOptionsHtml = (function() {
    const allZones = Intl.supportedValuesOf('timeZone');
    // Group by region (America, Europe, Asia, etc.)
    const groups = {};
    allZones.forEach(z => {
      const slash = z.indexOf('/');
      const region = slash > 0 ? z.slice(0, slash) : 'Other';
      (groups[region] = groups[region] || []).push(z);
    });
    // Build <option>/<optgroup> HTML. Browser tz at top, then UTC, then grouped.
    const browserLabel = _browserTz.slice(_browserTz.indexOf('/') + 1).replace(/_/g, ' ');
    let html = '<option value="' + esc(_browserTz) + '">' + browserLabel + ' (local)</option>';
    if (_browserTz !== 'UTC') html += '<option value="UTC">UTC</option>';
    const order = ['America', 'Europe', 'Asia', 'Pacific', 'Australia', 'Africa', 'Atlantic', 'Indian', 'Arctic', 'Antarctica'];
    const sorted = order.filter(r => groups[r]).concat(Object.keys(groups).filter(r => !order.includes(r)).sort());
    sorted.forEach(region => {
      html += '<optgroup label="' + region + '">';
      groups[region].forEach(z => {
        const label = z.slice(z.indexOf('/') + 1).replace(/_/g, ' ');
        html += '<option value="' + z + '">' + label + '</option>';
      });
      html += '</optgroup>';
    });
    return html;
  })();

  function _tzShortName(ianaZone) {
    // Return a short timezone abbreviation for display (e.g. "PDT", "EST")
    try {
      return new Date().toLocaleTimeString('en-US', {timeZone: ianaZone, timeZoneName:'short'}).split(' ').pop();
    } catch(e) {
      return ianaZone;
    }
  }

  const _posixDayNames = {0:'Sun',1:'Mon',2:'Tue',3:'Wed',4:'Thu',5:'Fri',6:'Sat',7:'Sun'};

  function cronLocalHint(cronStr, tz) {
    // Show a human-readable hint for a cron expression in its stored timezone.
    if (!cronStr) return '';
    const parts = cronStr.split(/\s+/);
    if (parts.length !== 5) return '';
    const [minute, hour, day, month, dow] = parts;
    if (!/^\d{1,2}$/.test(hour)) return '';
    const hh = hour.padStart(2, '0');
    const minStr = minute === '0' ? ':00' : ':' + minute.padStart(2, '0');
    let dayHint = '';
    if (dow === '*') dayHint = '';
    else if (dow === '1-5') dayHint = ' weekdays';
    else {
      // Expand ranges and map to names: "1,4,5" → "Mon, Thu, Fri"
      const nums = [];
      for (const part of dow.split(',')) {
        const rm = part.match(/^(\d)-(\d)$/);
        if (rm) { for (let i = +rm[1]; i <= +rm[2]; i++) nums.push(i); }
        else if (/^\d$/.test(part)) nums.push(+part);
        else { dayHint = ' ' + dow; nums.length = 0; break; }
      }
      if (nums.length) dayHint = ' ' + nums.map(n => _posixDayNames[n] || n).join(', ');
    }
    return hh + minStr + ' ' + _tzShortName(tz || 'UTC') + dayHint;
  }

  // ── Visual schedule builder helpers ──
  const _dayNames = ['Mon','Tue','Wed','Thu','Fri','Sat','Sun'];
  // cron uses 0=Sun,1=Mon,...,6=Sat; our pills are 0=Mon,...,6=Sun
  const _pillToCron = [1,2,3,4,5,6,0];
  const _cronToPill = {0:6,1:0,2:1,3:2,4:3,5:4,6:5};

  function _schedEl(prefix, id) { return document.getElementById(prefix + '-' + id); }

  function buildCronFromVisual(prefix) {
    const freq = _schedEl(prefix, 'freq').value;
    if (freq === 'minutes') {
      const iv = _schedEl(prefix, 'interval').value || '30';
      return '*/' + iv + ' * * * *';
    }
    if (freq === 'hourly') {
      const mm = _schedEl(prefix, 'min').value || '0';
      return mm + ' * * * *';
    }
    // daily, weekly, monthly all need time
    const h24 = parseInt(_schedEl(prefix, 'hour').value || '9', 10);
    const mm = _schedEl(prefix, 'min').value || '0';
    if (freq === 'daily') return mm + ' ' + h24 + ' * * *';
    if (freq === 'weekly') {
      const pills = _schedEl(prefix, 'days-row').querySelectorAll('.sched-day-pill.active');
      if (pills.length === 0) return '';
      const cronDays = Array.from(pills).map(p => _pillToCron[parseInt(p.dataset.idx,10)]);
      cronDays.sort((a,b) => a - b);
      return mm + ' ' + h24 + ' * * ' + cronDays.join(',');
    }
    if (freq === 'monthly') {
      const dom = _schedEl(prefix, 'dom').value || '1';
      return mm + ' ' + h24 + ' ' + dom + ' * *';
    }
    return '* * * * *';
  }

  // Guard: when true, syncBuilderToCron is suppressed (used during parseCronToVisual)
  let _suppressSync = false;

  function parseCronToVisual(cronStr, prefix) {
    // Returns true if successfully mapped to builder, false if complex.
    // Sets builder dropdowns/pills to match cronStr. Does NOT write back to
    // the raw input — caller decides whether to sync after.
    if (!cronStr) return false;
    const p = cronStr.trim().split(/\s+/);
    if (p.length !== 5) return false;
    const [minute, hour, day, month, dow] = p;
    const freqEl = _schedEl(prefix, 'freq');

    // Suppress syncBuilderToCron during parsing (change events fire synchronously)
    _suppressSync = true;

    let ok = false;
    // Every X minutes: */N * * * *
    if (/^\*\/\d+$/.test(minute) && hour === '*' && day === '*' && month === '*' && dow === '*') {
      freqEl.value = 'minutes';
      freqEl.dispatchEvent(new Event('change'));
      _schedEl(prefix, 'interval').value = minute.slice(2);
      ok = true;
    }
    // Hourly: N * * * *
    else if (/^\d{1,2}$/.test(minute) && hour === '*' && day === '*' && month === '*' && dow === '*') {
      freqEl.value = 'hourly';
      _schedEl(prefix, 'min-only').value = String(parseInt(minute, 10));
      freqEl.dispatchEvent(new Event('change'));
      ok = true;
    }
    // Need fixed hour + minute for daily/weekly/monthly
    else if (/^\d{1,2}$/.test(hour) && /^\d{1,2}$/.test(minute) && month === '*') {
      const h = parseInt(hour, 10);
      const m = parseInt(minute, 10);
      function setTime() {
        _schedEl(prefix, 'hour').value = String(h);
        _schedEl(prefix, 'min').value = String(m);
      }
      // Daily: M H * * *
      if (day === '*' && dow === '*') {
        freqEl.value = 'daily';
        freqEl.dispatchEvent(new Event('change'));
        setTime();
        ok = true;
      }
      // Weekly/specific days: M H * * dow
      else if (day === '*' && dow !== '*') {
        let cronDays = [];
        for (const part of dow.split(',')) {
          const rm = part.match(/^(\d)-(\d)$/);
          if (rm) {
            for (let i = parseInt(rm[1],10); i <= parseInt(rm[2],10); i++) cronDays.push(i);
          } else if (/^\d$/.test(part)) {
            cronDays.push(parseInt(part, 10));
          } else { _suppressSync = false; return false; }
        }
        freqEl.value = 'weekly';
        freqEl.dispatchEvent(new Event('change'));
        setTime();
        const daysRow = _schedEl(prefix, 'days-row');
        daysRow.querySelectorAll('.sched-day-pill').forEach(pill => {
          const pillIdx = parseInt(pill.dataset.idx, 10);
          const cronVal = _pillToCron[pillIdx];
          pill.classList.toggle('active', cronDays.includes(cronVal));
        });
        ok = true;
      }
      // Monthly: M H dom * *
      else if (/^\d{1,2}$/.test(day) && dow === '*') {
        freqEl.value = 'monthly';
        freqEl.dispatchEvent(new Event('change'));
        setTime();
        _schedEl(prefix, 'dom').value = day;
        ok = true;
      }
    }

    _suppressSync = false;
    return ok;
  }

  function buildPreviewText(prefix) {
    const freq = _schedEl(prefix, 'freq').value;
    const tzInput = document.getElementById(prefix + '-timezone');
    const tz = ' ' + _tzShortName(tzInput ? tzInput.value : _browserTz);
    if (freq === 'minutes') {
      const iv = _schedEl(prefix, 'interval').value || '30';
      return 'Every ' + iv + ' minutes';
    }
    if (freq === 'hourly') {
      const mm = _schedEl(prefix, 'min').value || '0';
      return 'Every hour at :' + mm.padStart(2, '0');
    }
    const rawH = _schedEl(prefix, 'hour').value || '9';
    const mm = _schedEl(prefix, 'min').value || '0';
    const timeStr = String(rawH).padStart(2, '0') + ':' + mm.padStart(2, '0');
    if (freq === 'daily') return 'Daily at ' + timeStr + tz;
    if (freq === 'weekly') {
      const pills = _schedEl(prefix, 'days-row').querySelectorAll('.sched-day-pill.active');
      if (pills.length === 0) return 'Select days...';
      if (pills.length === 7) return 'Every day at ' + timeStr + tz;
      const names = Array.from(pills).map(p => _dayNames[parseInt(p.dataset.idx,10)]);
      // Check for weekdays
      if (pills.length === 5) {
        const idxs = Array.from(pills).map(p => parseInt(p.dataset.idx,10)).sort();
        if (idxs.join(',') === '0,1,2,3,4') return 'Weekdays at ' + timeStr + tz;
      }
      return names.join(', ') + ' at ' + timeStr + tz;
    }
    if (freq === 'monthly') {
      const dom = _schedEl(prefix, 'dom').value || '1';
      const suffix = dom === '1' ? 'st' : dom === '2' ? 'nd' : dom === '3' ? 'rd' : 'th';
      return 'Monthly on the ' + dom + suffix + ' at ' + timeStr + tz;
    }
    return '';
  }

  function _schedBuilderHtml(prefix) {
    let h = '<div class="sched-builder" id="' + prefix + '-builder">';
    // Frequency row
    h += '<div class="sched-builder-row">';
    h += '<label>Frequency</label>';
    h += '<select class="sched-freq-select" id="' + prefix + '-freq">';
    h += '<option value="minutes">Every X minutes</option>';
    h += '<option value="hourly">Hourly</option>';
    h += '<option value="daily" selected>Daily</option>';
    h += '<option value="weekly">Specific days</option>';
    h += '<option value="monthly">Monthly</option>';
    h += '</select>';
    h += '<span class="sched-cron-preset sched-quick-preset" data-cron="*/30 * * * *">Every 30m</span>';
    h += '<span class="sched-cron-preset sched-quick-preset" data-cron="0 9 * * *">Daily 9AM</span>';
    h += '<span class="sched-cron-preset sched-quick-preset" data-cron="0 9 * * 1-5">Weekdays 9AM</span>';
    h += '</div>';
    // Interval row (for minutes)
    h += '<div class="sched-builder-row" id="' + prefix + '-interval-row" style="display:none">';
    h += '<label>Every</label>';
    h += '<select class="sched-interval-input" id="' + prefix + '-interval">';
    h += '<option value="5">5</option><option value="10">10</option>';
    h += '<option value="15">15</option><option value="20">20</option>';
    h += '<option value="30" selected>30</option>';
    h += '</select>';
    h += '<span style="font-size:11px;color:#707070">minutes</span>';
    h += '</div>';
    // Time picker row (for hourly: minute only; for daily/weekly/monthly: full time)
    h += '<div class="sched-builder-row" id="' + prefix + '-time-row">';
    h += '<label>At</label>';
    h += '<div class="sched-time-row">';
    h += '<select class="sched-time-select" id="' + prefix + '-hour">';
    for (let i = 0; i < 24; i++) h += '<option value="' + i + '"' + (i === 9 ? ' selected' : '') + '>' + String(i).padStart(2,'0') + '</option>';
    h += '</select>';
    h += '<span class="sched-time-colon">:</span>';
    h += '<select class="sched-time-select" id="' + prefix + '-min">';
    for (let i = 0; i < 60; i++) h += '<option value="' + i + '">' + String(i).padStart(2,'0') + '</option>';
    h += '</select>';
    h += '<select class="sched-tz-select" id="' + prefix + '-timezone">' + _tzOptionsHtml + '</select>';
    h += '</div>';
    h += '</div>';
    // Minute-of-hour row (for hourly)
    h += '<div class="sched-builder-row" id="' + prefix + '-min-only-row" style="display:none">';
    h += '<label>At minute</label>';
    h += '<select class="sched-time-select" id="' + prefix + '-min-only">';
    for (let i = 0; i < 60; i++) h += '<option value="' + i + '">' + String(i).padStart(2,'0') + '</option>';
    h += '</select>';
    h += '<span style="font-size:10px;color:#3a3a3a">past the hour</span>';
    h += '</div>';
    // Days row (for weekly)
    h += '<div class="sched-builder-row" id="' + prefix + '-days-wrap" style="display:none">';
    h += '<label>Days</label>';
    h += '<div style="display:flex;flex-direction:column;gap:6px">';
    h += '<div class="sched-days-row" id="' + prefix + '-days-row">';
    for (let i = 0; i < 7; i++) h += '<span class="sched-day-pill" data-idx="' + i + '">' + _dayNames[i] + '</span>';
    h += '</div>';
    h += '</div>';
    h += '</div>';
    // Day-of-month row (for monthly)
    h += '<div class="sched-builder-row" id="' + prefix + '-dom-row" style="display:none">';
    h += '<label>Day</label>';
    h += '<input type="number" class="sched-dom-input" id="' + prefix + '-dom" min="1" max="28" value="1">';
    h += '<span class="sched-dom-note">(1\u201328)</span>';
    h += '</div>';
    // Raw cron input
    h += '<div class="sched-builder-row">';
    h += '<label>Cron</label>';
    h += '<input type="text" class="sched-form-input" id="' + prefix + '-cron-raw" placeholder="*/30 * * * *" style="width:160px">';
    h += '<span class="sched-cron-fields-label" style="margin:0;white-space:nowrap">minute &middot; hour &middot; day &middot; month &middot; weekday</span>';
    h += '</div>';
    h += '</div>';
    return h;
  }

  function initScheduleBuilder(prefix) {
    const freqSel = _schedEl(prefix, 'freq');
    const intervalRow = _schedEl(prefix, 'interval-row');
    const timeRow = _schedEl(prefix, 'time-row');
    const minOnlyRow = _schedEl(prefix, 'min-only-row');
    const daysWrap = _schedEl(prefix, 'days-wrap');
    const domRow = _schedEl(prefix, 'dom-row');
    const preview = _schedEl(prefix, 'preview');
    const cronRaw = document.getElementById(prefix + '-cron-raw');

    function showForFreq(f) {
      intervalRow.style.display = f === 'minutes' ? '' : 'none';
      timeRow.style.display = (f === 'daily' || f === 'weekly' || f === 'monthly') ? '' : 'none';
      minOnlyRow.style.display = f === 'hourly' ? '' : 'none';
      daysWrap.style.display = f === 'weekly' ? '' : 'none';
      domRow.style.display = f === 'monthly' ? '' : 'none';
    }

    // Builder → raw cron (skip if user is typing in raw input or during parseCronToVisual)
    function syncBuilderToCron() {
      if (_suppressSync || document.activeElement === cronRaw) return;
      if (freqSel.value === 'hourly') {
        const minOnly = _schedEl(prefix, 'min-only');
        const minMain = _schedEl(prefix, 'min');
        if (minOnly && minMain) minMain.value = minOnly.value;
      }
      const cron = buildCronFromVisual(prefix);
      if (cronRaw) cronRaw.value = cron;
      if (preview) preview.textContent = buildPreviewText(prefix);
    }

    freqSel.addEventListener('change', () => {
      showForFreq(freqSel.value);
      syncBuilderToCron();
    });

    for (const id of ['interval', 'hour', 'min', 'dom', 'min-only']) {
      const el = _schedEl(prefix, id);
      if (el) el.addEventListener('change', () => {
        if (id === 'min-only') {
          const minMain = _schedEl(prefix, 'min');
          if (minMain) minMain.value = el.value;
        }
        syncBuilderToCron();
      });
    }

    const tzInput = document.getElementById(prefix + '-timezone');
    if (tzInput) tzInput.addEventListener('change', () => {
      if (preview) preview.textContent = buildPreviewText(prefix);
    });

    const daysRow = _schedEl(prefix, 'days-row');
    if (daysRow) {
      daysRow.querySelectorAll('.sched-day-pill').forEach(pill => {
        pill.addEventListener('click', () => {
          pill.classList.toggle('active');
          syncBuilderToCron();
        });
      });
    }

    const builder = _schedEl(prefix, 'builder');
    if (builder) {
      builder.querySelectorAll('.sched-quick-preset').forEach(qp => {
        qp.addEventListener('click', () => {
          parseCronToVisual(qp.dataset.cron, prefix);
          syncBuilderToCron();
        });
      });
    }

    // Raw cron input → builder sync (live typing updates builder best-effort)
    if (cronRaw) {
      cronRaw.addEventListener('input', () => {
        parseCronToVisual(cronRaw.value.trim(), prefix);
        if (preview) preview.textContent = buildPreviewText(prefix);
      });
      // On blur, ensure builder and preview are synced to final value
      cronRaw.addEventListener('blur', () => {
        parseCronToVisual(cronRaw.value.trim(), prefix);
        if (preview) preview.textContent = buildPreviewText(prefix);
      });
    }

    // Initial state
    showForFreq(freqSel.value);
    syncBuilderToCron();
  }

  function fmtNextRun(nrStr) {
    if (!nrStr || nrStr === 'paused') return 'paused';
    try {
      const d = new Date(nrStr);
      if (isNaN(d)) return nrStr;
      const diff = (d - Date.now()) / 1000;
      if (diff < 0) return 'overdue';
      if (diff < 3600) return 'in ' + Math.ceil(diff/60) + 'm';
      if (diff < 86400) return 'in ' + Math.floor(diff/3600) + 'h ' + Math.floor((diff%3600)/60) + 'm';
      return 'in ' + Math.floor(diff/86400) + 'd ' + Math.floor((diff%86400)/3600) + 'h';
    } catch(e) { return nrStr; }
  }


  // ── Header health summary ──
  function renderHealthSummary() {
    const el = document.getElementById('hdr-summary');
    if (!healthData) return;
    const s = healthData.sessions || {};
    const parts = [];
    if (s.active) parts.push('<span class="hdr-val">' + s.active + '</span> active');
    if (s.scheduled) parts.push('<span class="hdr-val">' + s.scheduled + '</span> scheduled');
    parts.push('uptime <span class="hdr-val">' + fmtElapsed(healthData.uptime || 0) + '</span>');
    el.innerHTML = '\u25CF ' + parts.join(' \u00B7 ');
  }

  // ── Stats popup ──
  const STATS_RANGES = [
    { id: '30d', label: '30D' },
    { id: '90d', label: '90D' },
    { id: '1y',  label: '1Y'  },
    { id: 'all', label: 'ALL' },
  ];
  let activeStatsRange = '30d';
  let statsRequestGen = 0;  // race guard for rapid chip clicks

  function renderRangeChips() {
    return STATS_RANGES.map(r => {
      const cls = r.id === activeStatsRange ? 'stats-chip active' : 'stats-chip';
      return `<button data-range="${r.id}" class="${cls}">${r.label}</button>`;
    }).join('');
  }

  function loadStats(range) {
    activeStatsRange = range;
    const gen = ++statsRequestGen;
    const chart = document.getElementById('stats-chart-area');
    const total = document.getElementById('stats-total-label');
    const chips = document.getElementById('stats-range-chips');
    if (chips) chips.innerHTML = renderRangeChips();
    if (chart) chart.style.opacity = '0.4';

    const rangeLabel = STATS_RANGES.find(r => r.id === range)?.label || range;

    fetch(`/stats/daily?range=${encodeURIComponent(range)}`).then(r => r.json()).then(data => {
      if (gen !== statsRequestGen) return;
      if (chart) chart.style.opacity = '1';
      const days = (data.daily || []).slice().reverse();  // oldest-first for chart
      drawStatsChart(days);
      const n = data.range_total ?? 0;
      if (total) total.textContent = n.toLocaleString() + ' sessions (' + rangeLabel + ')';
    }).catch(() => {
      if (gen !== statsRequestGen) return;
      if (chart) chart.style.opacity = '1';
    });
  }

  function openStatsPopup() {
    // Toggle: if already open, close via stored cleanup (avoids leaking ESC handler)
    const existing = document.querySelector('.stats-overlay');
    if (existing) { if (existing._close) existing._close(); else existing.remove(); return; }

    const overlay = document.createElement('div');
    overlay.className = 'stats-overlay';
    overlay.innerHTML = `
      <div class="stats-popup">
        <div class="stats-header">
          <div class="stats-title">
            <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="#00d4ff" stroke-width="2"><rect x="3" y="12" width="4" height="9" rx="1"/><rect x="10" y="7" width="4" height="14" rx="1"/><rect x="17" y="3" width="4" height="18" rx="1"/></svg>
            Usage Statistics
          </div>
          <div style="display:flex;align-items:center;gap:6px;">
            <span id="stats-total-label" style="font-size:11px;color:#707070;"></span>
            <span style="color:#505050;margin:0 6px;">&rsaquo;</span>
            <div class="stats-legend">
              <span><span class="stats-legend-dot" style="background:#00ff88;"></span>Completed</span>
              <span><span class="stats-legend-dot" style="background:#f85149;"></span>Interrupted</span>
            </div>
            <button class="stats-close" id="stats-close">&times;</button>
          </div>
        </div>
        <div class="stats-range-bar">
          <div id="stats-range-chips" class="stats-chips"></div>
        </div>
        <div class="stats-chart" id="stats-chart-area"><canvas id="stats-canvas"></canvas><div class="stats-tooltip" id="stats-tooltip"></div></div>
      </div>
    `;
    document.body.appendChild(overlay);

    // Close handlers — unified cleanup for all close paths
    function closeOverlay() { overlay.remove(); document.removeEventListener('keydown', escHandler, true); }
    overlay._close = closeOverlay;
    document.getElementById('stats-close').addEventListener('click', closeOverlay);
    overlay.addEventListener('click', (e) => { if (e.target === overlay) closeOverlay(); });
    const escHandler = (e) => { if (e.key === 'Escape') { e.stopPropagation(); closeOverlay(); } };
    document.addEventListener('keydown', escHandler, true);

    // Chip click delegation
    document.getElementById('stats-range-chips').addEventListener('click', (e) => {
      const btn = e.target.closest('button[data-range]');
      if (!btn) return;
      const r = btn.dataset.range;
      if (r && r !== activeStatsRange) loadStats(r);
    });

    // Initial load
    loadStats(activeStatsRange);
  }

  let _statsHoverAC = null;  // AbortController for hover listeners — prevents leak on redraw
  function drawStatsChart(days) {
    if (_statsHoverAC) _statsHoverAC.abort();
    _statsHoverAC = new AbortController();
    const canvas = document.getElementById('stats-canvas');
    if (!canvas) return;
    const dpr = window.devicePixelRatio || 1;
    const rect = canvas.getBoundingClientRect();
    canvas.width = rect.width * dpr;
    canvas.height = rect.height * dpr;
    const ctx = canvas.getContext('2d');
    ctx.scale(dpr, dpr);
    const W = rect.width, H = rect.height;

    if (!days.length) return;

    // Find max value for scaling
    const maxVal = Math.max(1, ...days.map(d => d.clean + d.failed));
    // Round up to nice number for axis labels
    const niceMax = Math.ceil(maxVal / 5) * 5 || 5;

    const padL = 36, padR = 8, padT = 8, padB = 4;
    const chartW = W - padL - padR;
    const chartH = H - padT - padB;
    const barW = Math.max(2, (chartW / days.length) * 0.7);
    const gap = chartW / days.length;

    // Store bar geometry for hover hit-testing
    const barRects = [];

    // Y-axis labels
    ctx.font = '9px JetBrains Mono, monospace';
    ctx.fillStyle = '#505050';
    ctx.textAlign = 'right';
    ctx.textBaseline = 'middle';
    for (let i = 0; i <= 2; i++) {
      const val = Math.round((niceMax / 2) * i);
      const y = padT + chartH - (chartH * val / niceMax);
      ctx.fillText(val.toString(), padL - 6, y);
      // Grid line
      ctx.strokeStyle = '#1a1a1a';
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(padL, y);
      ctx.lineTo(W - padR, y);
      ctx.stroke();
    }

    // Bars — stacked: failed on bottom, clean on top
    for (let i = 0; i < days.length; i++) {
      const d = days[i];
      const x = padL + gap * i + (gap - barW) / 2;
      const bottom = padT + chartH;  // baseline

      // Failed (bottom segment)
      const failH = (d.failed / niceMax) * chartH;
      if (failH > 0) {
        ctx.fillStyle = '#f85149';
        ctx.beginPath();
        ctx.roundRect(x, bottom - failH, barW, failH, d.clean > 0 ? [0,0,0,0] : [2,2,0,0]);
        ctx.fill();
      }

      // Clean (top segment, stacked above failed)
      const cleanH = (d.clean / niceMax) * chartH;
      if (cleanH > 0) {
        ctx.fillStyle = '#00ff88';
        ctx.beginPath();
        ctx.roundRect(x, bottom - failH - cleanH, barW, cleanH, [2, 2, 0, 0]);
        ctx.fill();
      }

      // Save hit zone — full gap width for easier targeting
      barRects.push({ x: padL + gap * i, w: gap, idx: i });
    }

    // ── Hover tooltip ──
    const tooltip = document.getElementById('stats-tooltip');
    let activeBar = -1;
    // Offset from .stats-chart padding to canvas origin
    const chartStyle = getComputedStyle(canvas.parentElement);
    const padOffX = parseFloat(chartStyle.paddingLeft) || 0;
    const padOffY = parseFloat(chartStyle.paddingTop) || 0;

    const sig = { signal: _statsHoverAC.signal };
    canvas.addEventListener('mousemove', (e) => {
      const cr = canvas.getBoundingClientRect();
      const mx = e.clientX - cr.left;
      let hit = -1;
      for (const b of barRects) {
        if (mx >= b.x && mx < b.x + b.w) { hit = b.idx; break; }
      }
      if (hit === activeBar) return;
      activeBar = hit;
      if (hit < 0) {
        tooltip.classList.remove('visible');
        return;
      }
      const d = days[hit];
      tooltip.innerHTML =
        '<div class="stt-date">' + d.date + '</div>' +
        '<div class="stt-row"><span class="stt-dot" style="background:#00ff88"></span> Completed: ' + d.clean + '</div>' +
        '<div class="stt-row"><span class="stt-dot" style="background:#f85149"></span> Interrupted: ' + d.failed + '</div>';
      tooltip.classList.add('visible');
      // Position: centered above the bar, offset by container padding
      const barCenterX = barRects[hit].x + barRects[hit].w / 2;
      const ttW = tooltip.offsetWidth;
      const ttH = tooltip.offsetHeight;
      let left = padOffX + barCenterX - ttW / 2;
      if (left < 4) left = 4;
      if (left + ttW > W + padOffX * 2 - 4) left = W + padOffX * 2 - 4 - ttW;
      // Place above the bar top, offset by container padding
      const barTop = padT + chartH - ((d.clean + d.failed) / niceMax) * chartH;
      let top = padOffY + barTop - ttH - 8;
      if (top < 0) top = padOffY + padT + chartH + 8;  // flip below if no room
      tooltip.style.left = left + 'px';
      tooltip.style.top = top + 'px';
    }, sig);

    canvas.addEventListener('mouseleave', () => {
      activeBar = -1;
      tooltip.classList.remove('visible');
    }, sig);
  }

  document.getElementById('stats-btn').addEventListener('click', openStatsPopup);

  // ── Sidebar render ──
  function renderSidebar() {
    const sb = document.getElementById('sidebar');
    if (!sessionsData) return;
    const active = sessionsData.active_sessions || [];
    const queued = sessionsData.queued_requests || [];
    const scheduled = scheduledData || [];
    const history = historyData || [];

    let html = '';

    function scBg(hexColor, alpha) {
      const r = parseInt(hexColor.slice(1,3), 16);
      const g = parseInt(hexColor.slice(3,5), 16);
      const b = parseInt(hexColor.slice(5,7), 16);
      return 'rgba(' + r + ',' + g + ',' + b + ',' + alpha + ')';
    }

    // Active section
    html += '<div class="sb-section">';
    html += '<div class="sb-label">Active <span class="sb-count">' + active.length + '</span></div>';
    if (active.length === 0) {
      html += '<div class="sb-empty">No active sessions</div>';
    }
    const activeSorted = [...active].sort((a, b) => (b.started_at || 0) - (a.started_at || 0));
    for (const s of activeSorted) {
      const key = sessionKey(s);
      const isSel = key === selectedKey && selectedType === 'active';
      const sel = isSel ? ' selected' : '';
      let dotClass = 'red';
      if (s.alive) dotClass = s.is_listening ? 'yellow' : 'green';
      const isDm = isDmSession(s);
      const sc = isDm ? '#a86ac2' : streamColor(s.stream);
      const name = firstName(s.user_email);
      const sid = sessionIdOf(s);
      html += '<div class="sb-item' + sel + '" data-key="' + esc(key) + '" data-type="active" data-sid="' + esc(sid) + '" style="background:' + scBg(sc, 0.15) + '">';
      html += '<div class="sb-row sb-row1">';
      if (isDm) {
        html += '<div class="sb-stream"><span class="sb-hash" style="color:' + sc + '">\u2709</span> DM</div>';
      } else {
        html += '<div class="sb-stream"><span class="sb-hash" style="color:' + sc + '">#</span> ' + esc(s.stream) + '</div>';
      }
      html += '<div class="sb-meta">' + fmtElapsed(s.elapsed_seconds) + ' <span class="sb-dot ' + dotClass + '" style="display:inline-block;vertical-align:middle;margin-left:4px"></span></div>';
      html += '</div>';
      html += '<div class="sb-row sb-row2">';
      if (isDm) {
        html += '<div class="sb-topic">' + esc(dmDisplayName(dmEmail(s))) + '</div>';
      } else {
        html += '<div class="sb-topic">' + esc(s.topic) + '</div>';
      }
      if (name) html += '<div class="sb-meta sb-user">' + esc(name) + '</div>';
      html += '</div>';
      html += '</div>';
    }
    html += '</div>';

    // Queue section
    if (queued.length > 0) {
      html += '<div class="sb-divider"></div>';
      html += '<div class="sb-section">';
      html += '<div class="sb-label">Queued <span class="sb-count">' + queued.length + '</span></div>';
      for (const q of queued) {
        const sc = streamColor(q.stream);
        const name = firstName(q.user_email);
        html += '<div class="sb-item sb-queued" style="background:' + scBg(sc, 0.08) + '">';
        html += '<div class="sb-row sb-row1">';
        html += '<div class="sb-stream"><span class="sb-hash" style="color:' + sc + '">#</span> ' + esc(q.stream) + '</div>';
        html += '<div class="sb-meta">' + fmtElapsed(q.waiting_seconds) + ' <span class="sb-dot" style="display:inline-block;vertical-align:middle;margin-left:4px"></span></div>';
        html += '</div>';
        html += '<div class="sb-row sb-row2">';
        html += '<div class="sb-topic">' + esc(q.topic) + '</div>';
        if (name) html += '<div class="sb-meta sb-user">' + esc(name) + '</div>';
        html += '</div>';
        html += '</div>';
      }
      html += '</div>';
    }

    // Scheduled section
    html += '<div class="sb-divider"></div>';
    html += '<div class="sb-section">';
    html += '<div class="sb-label">Scheduled <span class="sb-count">' + scheduled.length + '</span>';
    html += '<button class="sb-add-btn" id="sb-add-sched">Create</button>';
    html += '</div>';
    if (scheduled.length === 0) {
      html += '<div class="sb-empty">No scheduled jobs</div>';
    }
    // Clamp scheduledShown down if jobs were cancelled (avoid getting stuck past the end
    // and never re-showing the load-more button when the list grows back).
    if (scheduledShown > scheduled.length) {
      scheduledShown = Math.max(SCHEDULED_PAGE_SIZE, scheduled.length);
    }
    // Ensure selected scheduled item is always visible even if outside the paged window
    let schedWindow = Math.min(scheduledShown, scheduled.length);
    if (selectedType === 'scheduled' && selectedKey) {
      const selIdx = scheduled.findIndex(j => ('sched:' + j.id) === selectedKey);
      if (selIdx >= 0) schedWindow = Math.max(schedWindow, selIdx + 1);
    }
    for (let i = 0; i < schedWindow; i++) {
      const j = scheduled[i];
      const jkey = 'sched:' + j.id;
      const isSel = jkey === selectedKey && selectedType === 'scheduled';
      const sel = isSel ? ' selected' : '';
      const iconCls = j.type === 'oneshot' ? 'oneshot' : 'cron';
      const icon = j.type === 'oneshot' ? '\u25C7' : '\u25C6';
      const shortName = (j.name || j.prompt || '').slice(0, 40);
      const target = j.target_type === 'dm'
        ? 'DM ' + dmDisplayName(j.target_email || '')
        : '#' + (j.target_stream || '') + '/' + (j.target_topic || '');
      html += '<div class="sb-item' + sel + '" data-key="' + esc(jkey) + '" data-type="scheduled" data-jid="' + esc(j.id) + '">';
      html += '<div class="sb-row sb-row1">';
      html += '<span class="sb-sched-icon ' + iconCls + '">' + icon + '</span>';
      html += '<div class="sb-sched-name">' + esc(shortName) + '</div>';
      html += '</div>';
      html += '<div class="sb-row sb-row2">';
      html += '<div class="sb-sched-detail">' + esc(target) + ' \u00B7 ' + fmtNextRun(j.next_run) + '</div>';
      html += '</div>';
      html += '</div>';
    }
    if (scheduled.length > schedWindow) {
      html += '<div class="sb-load-more" id="sb-load-more-sched">load more (' + (scheduled.length - schedWindow) + ')</div>';
    }
    html += '</div>';

    // History section
    if (history.length > 0 || historyTotal > 0) {
      html += '<div class="sb-divider"></div>';
      html += '<div class="sb-section">';
      html += '<div class="sb-label">History <span class="sb-count">' + (historyTotal || history.length) + '</span></div>';
      for (let i = 0; i < history.length; i++) {
        const h = history[i];
        const hkey = 'hist:' + h.id;
        const isSel = hkey === selectedKey && selectedType === 'history';
        const sel = isSel ? ' selected' : '';
        const exitDot = h.exit_reason === 'clean' ? 'done' : 'red';
        const hIsDm = isDmSession(h);
        const sc = hIsDm ? '#a86ac2' : streamColor(h.stream);
        const name = firstName(h.user_email);
        const hSid = h.session_id || '';
        html += '<div class="sb-item' + sel + '" data-key="' + hkey + '" data-type="history" data-hid="' + h.id + '" data-sid="' + esc(hSid) + '" style="background:' + scBg(sc, 0.1) + '">';
        html += '<div class="sb-row sb-row1">';
        if (hIsDm) {
          html += '<div class="sb-stream"><span class="sb-hash" style="color:' + sc + '">\u2709</span> DM</div>';
        } else {
          html += '<div class="sb-stream"><span class="sb-hash" style="color:' + sc + '">#</span> ' + esc(h.stream) + '</div>';
        }
        html += '<div class="sb-meta">' + fmtTimeAgo(h.ended_at) + ' <span class="sb-dot ' + exitDot + '" style="display:inline-block;vertical-align:middle;margin-left:4px"></span></div>';
        html += '</div>';
        html += '<div class="sb-row sb-row2">';
        if (hIsDm) {
          html += '<div class="sb-topic">' + esc(dmDisplayName(dmEmail(h))) + '</div>';
        } else {
          html += '<div class="sb-topic">' + esc(h.topic) + '</div>';
        }
        if (name) html += '<div class="sb-meta sb-user">' + esc(name) + '</div>';
        html += '</div>';
        html += '</div>';
      }
      if (historyTotal > history.length) {
        html += '<div class="sb-load-more" id="sb-load-more">load more</div>';
      }
      html += '</div>';
    }

    const savedScroll = sb.scrollTop;
    sb.innerHTML = html;
    sb.scrollTop = savedScroll;

    // Mark brain-focused sidebar item when on home view
    if (!selectedKey) {
      const allBrain = brainGetAllSessions();
      const focusIdx = Math.min(brainFrontIdx, Math.max(0, allBrain.length - 1));
      const focusSess = allBrain[focusIdx];
      if (focusSess) {
        const focusKey = brainSessKey(focusSess);
        for (const el of sb.querySelectorAll('.sb-item[data-key]')) {
          if (el.dataset.key === focusKey) {
            el.classList.add('brain-focused');
            if (focusKey !== _lastBrainFocusKey) {
              el.scrollIntoView({block: 'nearest'});
              _lastBrainFocusKey = focusKey;
            }
            break;
          }
        }
      }
    }

    // Load more button
    const loadMoreBtn = document.getElementById('sb-load-more');
    if (loadMoreBtn) loadMoreBtn.addEventListener('click', loadMoreHistory);

    const loadMoreSchedBtn = document.getElementById('sb-load-more-sched');
    if (loadMoreSchedBtn) {
      loadMoreSchedBtn.addEventListener('click', () => {
        scheduledShown += SCHEDULED_PAGE_SIZE;
        renderSidebar();
      });
    }

    // Attach click handlers
    for (const el of sb.querySelectorAll('.sb-item[data-key]')) {
      el.addEventListener('click', () => {
        selectedKey = el.dataset.key;
        selectedType = el.dataset.type;
        historyDetailLoaded = null;
        // Update URL with session_id
        const sid = el.dataset.sid || '';
        if (sid) {
          window.history.replaceState(null, '', '?session=' + sid);
        } else {
          window.history.replaceState(null, '', location.pathname);
        }
        showTimelineView();
        renderSidebar();
        if (selectedType === 'history') {
          renderHistoryDetail(parseInt(el.dataset.hid));
        } else if (selectedType === 'scheduled') {
          renderScheduledDetail(el.dataset.jid);
        } else {
          fetchDetail();
        }
      });
    }

    // [+] button handler
    const addBtn = document.getElementById('sb-add-sched');
    if (addBtn) {
      addBtn.addEventListener('click', (e) => {
        e.stopPropagation();
        selectedKey = 'sched:new';
        selectedType = 'sched-new';
        historyDetailLoaded = null;
        showTimelineView();
        renderSidebar();
        renderScheduledForm();
      });
    }
  }

  // ── Scheduled detail render ──
  function renderScheduledDetail(jobId) {
    _sbEl.style.display = 'none';
    const job = (scheduledData || []).find(j => j.id === jobId);
    if (!job) {
      renderPaneHeader(null);
      document.getElementById('timeline').innerHTML = '<div class="tl-empty">Job not found</div>';
      return;
    }

    const hdr = document.getElementById('pane-header');
    hdr.style.background = '#141414';
    const phIcon = job.type === 'oneshot' ? '\u25C7' : '\u25C6';
    const phColor = job.type === 'oneshot' ? '#707070' : '#00d4ff';
    const phLabel = job.type === 'oneshot' ? 'One-shot Job' : 'Scheduled Job';
    hdr.innerHTML = '<div class="ph-title"><span style="color:' + phColor + '">' + phIcon + '</span> <span>' + phLabel + '</span></div>';

    const tl = document.getElementById('timeline');
    const nr = fmtNextRun(job.next_run);
    const createdDate = job.created_at ? new Date(job.created_at).toLocaleDateString('en-US', { month: 'short', day: 'numeric', year: 'numeric' }) : '';

    let html = '<div class="sched-detail">';
    html += '<div class="sched-detail-header">';
    html += '<div class="sched-detail-title">' + esc(job.name || job.prompt || 'Untitled') + '</div>';
    html += '<div style="display:flex;gap:8px;flex-shrink:0;margin-left:16px">';
    html += '<button class="sched-edit-btn" data-jid="' + esc(job.id) + '">Edit</button>';
    html += '<button class="sched-cancel-btn" data-jid="' + esc(job.id) + '">Remove</button>';
    html += '</div>';
    html += '</div>';
    html += '<div class="sched-divider"></div>';
    html += '<div class="sched-fields">';
    html += '<div class="sched-field-label">Type</div>';
    html += '<div class="sched-field-value">' + (job.type === 'oneshot' ? 'One-shot' : 'Recurring (cron)') + '</div>';
    if (job.cron) {
      const jobTz = job.timezone || 'UTC';
      const hint = cronLocalHint(job.cron, jobTz);
      html += '<div class="sched-field-label">Schedule</div>';
      html += '<div class="sched-field-value"><span style="font-family:monospace">' + esc(job.cron) + '</span>';
      if (hint) html += '<span class="sched-field-hint">' + esc(hint) + '</span>';
      html += ' <span style="color:#888;font-size:0.85em">(' + esc(jobTz) + ')</span>';
      html += '</div>';
    }
    html += '<div class="sched-field-label">Target</div>';
    if (job.target_type === 'dm') {
      html += '<div class="sched-field-value">DM to ' + esc(dmDisplayName(job.target_email || '') || job.target_email || '') + '</div>';
    } else {
      html += '<div class="sched-field-value">#' + esc(job.target_stream) + ' / ' + esc(job.target_topic) + '</div>';
    }
    html += '<div class="sched-field-label">Created by</div>';
    html += '<div class="sched-field-value">' + esc(job.created_by || 'unknown') + (createdDate ? '<span class="sched-field-hint">' + createdDate + '</span>' : '') + '</div>';
    html += '<div class="sched-field-label">Next run</div>';
    html += '<div class="sched-field-value">' + esc(nr) + '</div>';
    html += '</div>';
    html += '<div class="sched-divider"></div>';
    html += '<div class="sched-field-label" style="margin-bottom:8px">Prompt</div>';
    html += '<div class="sched-prompt-box">' + esc(job.prompt || '') + '</div>';
    html += '</div>';
    tl.innerHTML = html;

    // Edit button handler
    const editBtn = tl.querySelector('.sched-edit-btn');
    if (editBtn) {
      editBtn.addEventListener('click', () => renderScheduledEditMode(job));
    }

    // Remove button handler — inline confirm (no browser popup)
    const cancelBtn = tl.querySelector('.sched-cancel-btn');
    if (cancelBtn) {
      let confirmPending = false;
      let confirmTimer = null;
      cancelBtn.addEventListener('click', async () => {
        if (!confirmPending) {
          confirmPending = true;
          cancelBtn.textContent = 'Confirm?';
          cancelBtn.style.background = '#ff4444';
          cancelBtn.style.borderColor = '#ff4444';
          cancelBtn.style.color = '#fff';
          confirmTimer = setTimeout(() => {
            confirmPending = false;
            cancelBtn.textContent = 'Remove';
            cancelBtn.style.background = '';
            cancelBtn.style.borderColor = '';
            cancelBtn.style.color = '';
          }, 3000);
          return;
        }
        clearTimeout(confirmTimer);
        try {
          const resp = await fetch('/scheduled/' + encodeURIComponent(job.id), { method: 'DELETE' });
          if (resp.ok) {
            selectedKey = null;
            selectedType = null;
            await fetchScheduled();
            renderSidebar();
            renderPaneHeader(null);
            document.getElementById('timeline').innerHTML = '<div class="tl-empty">Job removed</div>';
          } else {
            cancelBtn.textContent = 'Failed';
            setTimeout(() => { cancelBtn.textContent = 'Remove'; confirmPending = false; cancelBtn.style.background = ''; cancelBtn.style.borderColor = ''; cancelBtn.style.color = ''; }, 2000);
          }
        } catch(e) {
          cancelBtn.textContent = 'Error';
          setTimeout(() => { cancelBtn.textContent = 'Remove'; confirmPending = false; cancelBtn.style.background = ''; cancelBtn.style.borderColor = ''; cancelBtn.style.color = ''; }, 2000);
        }
      });
    }
  }

  // ── Scheduled edit mode ──
  function renderScheduledEditMode(job) {
    _sbEl.style.display = 'none';
    const tl = document.getElementById('timeline');
    const isDm = job.target_type === 'dm';

    let html = '<div class="sched-detail">';
    html += '<div class="sched-detail-header">';
    html += '<div class="sched-detail-title" style="color:#00d4ff">Editing Job</div>';
    html += '</div>';
    html += '<div class="sched-divider"></div>';

    // Name field — always prefill with stored display_name
    const customName = job.display_name || '';
    html += '<div class="sched-form-group">';
    html += '<label class="sched-form-label">Name</label>';
    html += '<input type="text" class="sched-edit-input" id="se-name" value="' + esc(customName) + '">';
    html += '</div>';

    // Schedule builder (only for cron jobs)
    if (job.type !== 'oneshot') {
      html += '<div class="sched-form-group">';
      html += '<label class="sched-form-label">Schedule <span class="sched-preview" id="se-preview"></span></label>';
      html += _schedBuilderHtml('se');
      html += '</div>';
    }

    // Target type radios
    html += '<div class="sched-form-group">';
    html += '<label class="sched-form-label">Target</label>';
    html += '<div class="sched-target-radios">';
    html += '<label class="sched-radio-label' + (!isDm ? ' active' : '') + '" id="se-radio-stream"><input type="radio" name="se-target-type" value="stream"' + (!isDm ? ' checked' : '') + '> Stream / Topic</label>';
    html += '<label class="sched-radio-label' + (isDm ? ' active' : '') + '" id="se-radio-dm"><input type="radio" name="se-target-type" value="dm"' + (isDm ? ' checked' : '') + '> Direct Message</label>';
    html += '</div>';
    html += '</div>';

    // Stream/topic fields
    html += '<div id="se-stream-fields" style="' + (isDm ? 'display:none' : '') + '">';
    html += '<div class="sched-form-group">';
    html += '<label class="sched-form-label">Stream</label>';
    html += '<div class="sched-ac-wrap">';
    html += '<input type="text" class="sched-edit-input" id="se-stream" value="' + esc(job.target_stream || '') + '" autocomplete="off">';
    html += '<div class="sched-ac-dropdown" id="se-stream-dd"></div>';
    html += '</div>';
    html += '</div>';
    html += '<div class="sched-form-group">';
    html += '<label class="sched-form-label">Topic</label>';
    html += '<div class="sched-ac-wrap">';
    html += '<input type="text" class="sched-edit-input" id="se-topic" value="' + esc(job.target_topic || '') + '" autocomplete="off">';
    html += '<div class="sched-ac-dropdown" id="se-topic-dd"></div>';
    html += '</div>';
    html += '</div>';
    html += '</div>';

    // DM field
    html += '<div id="se-dm-fields" style="' + (!isDm ? 'display:none' : '') + '">';
    html += '<div class="sched-form-group">';
    html += '<label class="sched-form-label">Recipient</label>';
    html += '<div class="sched-ac-wrap">';
    html += '<input type="text" class="sched-edit-input" id="se-recipient" value="' + esc(isDm ? (job.target_email || '') : '') + '" autocomplete="off">';
    html += '<div class="sched-ac-dropdown" id="se-recipient-dd"></div>';
    html += '</div>';
    html += '<input type="hidden" id="se-recipient-email" value="' + esc(isDm ? (job.target_email || '') : '') + '">';
    html += '</div>';
    html += '</div>';

    // Prompt
    html += '<div class="sched-form-group">';
    html += '<label class="sched-form-label">Prompt</label>';
    html += '<textarea class="sched-edit-input" id="se-prompt">' + esc(job.prompt || '') + '</textarea>';
    html += '</div>';

    html += '<div class="sched-edit-error" id="se-error"></div>';
    html += '<div class="sched-form-actions">';
    html += '<button class="sched-discard-btn" id="se-discard">Discard</button>';
    html += '<button class="sched-save-btn" id="se-save">Save</button>';
    html += '</div>';
    html += '</div>';
    tl.innerHTML = html;

    // Target type toggle
    const streamFields = document.getElementById('se-stream-fields');
    const dmFields = document.getElementById('se-dm-fields');
    const radioStream = document.getElementById('se-radio-stream');
    const radioDm = document.getElementById('se-radio-dm');

    for (const radio of document.querySelectorAll('input[name="se-target-type"]')) {
      radio.addEventListener('change', () => {
        const dm = radio.value === 'dm';
        streamFields.style.display = dm ? 'none' : '';
        dmFields.style.display = dm ? '' : 'none';
        radioStream.classList.toggle('active', !dm);
        radioDm.classList.toggle('active', dm);
      });
    }

    // Schedule builder init (edit form)
    const seCronRaw = document.getElementById('se-cron-raw');
    if (seCronRaw) {
      // Init builder first (wires event listeners), then populate from job
      initScheduleBuilder('se');
      seCronRaw.value = job.cron || '';
      parseCronToVisual(job.cron || '', 'se');
      // Set timezone
      const seTzInput = document.getElementById('se-timezone');
      if (seTzInput) seTzInput.value = job.timezone || _browserTz;
      // Update preview from builder state
      const preview = document.getElementById('se-preview');
      if (preview) preview.textContent = buildPreviewText('se');
    }
    // Baseline for detecting actual changes on save
    const seBaselineCron = seCronRaw ? seCronRaw.value : '';

    // Autocompletes
    function initEditAutocompletes() {
      const streamItems = (_zulipStreams || []).map(s => ({ label: s.name, value: s.name, topics: s.topics || [] }));
      setupAutocomplete('se-stream', 'se-stream-dd', streamItems, (item) => {
        const topicItems = (item.topics || []).map(t => ({ label: t, value: t }));
        setupAutocomplete('se-topic', 'se-topic-dd', topicItems, null);
      });

      // Pre-populate topic autocomplete for the currently selected stream
      const curStream = streamItems.find(s => s.label === (job.target_stream || ''));
      const topicItems = curStream ? curStream.topics.map(t => ({ label: t, value: t })) : [];
      setupAutocomplete('se-topic', 'se-topic-dd', topicItems, null);

      const userItems = (_zulipUsers || []).map(u => ({ label: u.full_name, value: u.email }));
      setupAutocomplete('se-recipient', 'se-recipient-dd', userItems, (item) => {
        document.getElementById('se-recipient-email').value = item.value;
      });
    }

    if (_zulipStreams !== null) {
      initEditAutocompletes();
    } else {
      fetchChatData().then(initEditAutocompletes);
    }

    // Discard → return to read-only view
    document.getElementById('se-discard').addEventListener('click', () => {
      renderScheduledDetail(job.id);
    });

    // Save
    document.getElementById('se-save').addEventListener('click', async () => {
      const errEl = document.getElementById('se-error');
      const saveBtn = document.getElementById('se-save');
      const targetType = document.querySelector('input[name="se-target-type"]:checked').value;
      const cronEl = document.getElementById('se-cron-raw');
      const newCron = cronEl ? cronEl.value.trim() : '';
      const newPrompt = document.getElementById('se-prompt').value.trim();
      const newName = document.getElementById('se-name').value.trim();

      if (cronEl && !newCron) {
        errEl.textContent = 'Schedule is required.';
        errEl.style.display = 'block';
        return;
      }
      if (!newName) {
        errEl.textContent = 'Name is required.';
        errEl.style.display = 'block';
        return;
      }
      if (!newPrompt) {
        errEl.textContent = 'Prompt is required.';
        errEl.style.display = 'block';
        return;
      }

      let payload = {};

      const oldName = job.display_name || '';
      if (newName !== oldName) payload.display_name = newName;
      if (newCron && newCron !== seBaselineCron) payload.cron = newCron;
      const newTz = (document.getElementById('se-timezone') || {}).value || '';
      if (newTz && newTz !== (job.timezone || '')) payload.timezone = newTz;
      // Always send timezone with cron changes so backend knows which tz
      if (payload.cron && newTz && !payload.timezone) payload.timezone = newTz;
      if (newPrompt !== (job.prompt || '')) payload.prompt = newPrompt;
      if (targetType !== (job.target_type || 'stream')) payload.target_type = targetType;

      if (targetType === 'dm') {
        const email = document.getElementById('se-recipient-email').value.trim();
        if (!email) {
          errEl.textContent = 'Select a recipient for the DM.';
          errEl.style.display = 'block';
          return;
        }
        if (email !== (job.target_email || '')) payload.target_email = email;
        // When switching to DM, always send target_type
        if (targetType !== (job.target_type || 'stream')) {
          payload.target_type = 'dm';
          payload.target_email = email;
        }
      } else {
        const newStream = document.getElementById('se-stream').value.trim();
        const newTopic = document.getElementById('se-topic').value.trim();
        if (!newStream || !newTopic) {
          errEl.textContent = 'Stream and topic are required.';
          errEl.style.display = 'block';
          return;
        }
        if (newStream !== (job.target_stream || '')) payload.target_stream = newStream;
        if (newTopic !== (job.target_topic || '')) payload.target_topic = newTopic;
        // When switching to stream, always send target_type
        if (targetType !== (job.target_type || 'stream')) {
          payload.target_type = 'stream';
          payload.target_stream = newStream;
          payload.target_topic = newTopic;
        }
      }

      if (Object.keys(payload).length === 0) {
        // No changes — just go back to read-only
        renderScheduledDetail(job.id);
        return;
      }

      saveBtn.disabled = true;
      saveBtn.textContent = 'Saving...';
      errEl.style.display = 'none';

      try {
        const resp = await fetch('/scheduled/' + encodeURIComponent(job.id), {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload)
        });
        const data = await resp.json();
        if (resp.ok) {
          await fetchScheduled();
          renderSidebar();
          renderScheduledDetail(job.id);
        } else {
          errEl.textContent = data.error || 'Failed to update job';
          errEl.style.display = 'block';
          saveBtn.disabled = false;
          saveBtn.textContent = 'Save';
        }
      } catch(e) {
        errEl.textContent = 'Network error: ' + e.message;
        errEl.style.display = 'block';
        saveBtn.disabled = false;
        saveBtn.textContent = 'Save';
      }
    });
  }

  // ── Autocomplete helper ──
  function setupAutocomplete(inputId, dropdownId, items, onSelect) {
    // items: [{ label, value, hint? }]
    const input = document.getElementById(inputId);
    const dd = document.getElementById(dropdownId);
    if (!input || !dd) return;
    let highlighted = -1;
    let filtered = [];

    function render(list) {
      filtered = list;
      highlighted = -1;
      if (list.length === 0) {
        dd.innerHTML = '<div class="sched-ac-empty">No matches</div>';
        dd.classList.add('open');
        return;
      }
      dd.innerHTML = list.map((it, i) =>
        '<div class="sched-ac-option" data-idx="' + i + '">' + esc(it.label) +
        (it.hint ? '<span class="ac-hint">' + esc(it.hint) + '</span>' : '') + '</div>'
      ).join('');
      dd.classList.add('open');
      // Click handlers
      for (const opt of dd.querySelectorAll('.sched-ac-option')) {
        opt.addEventListener('mousedown', (e) => {
          e.preventDefault();
          const idx = parseInt(opt.dataset.idx);
          const item = filtered[idx];
          if (item) {
            input.value = item.label;
            dd.classList.remove('open');
            if (onSelect) onSelect(item);
          }
        });
      }
    }

    function doFilter() {
      const q = input.value.toLowerCase();
      const list = q ? items.filter(it => it.label.toLowerCase().includes(q) || (it.hint && it.hint.toLowerCase().includes(q))) : items;
      render(list.slice(0, 50));
    }

    input.addEventListener('focus', doFilter);
    input.addEventListener('input', doFilter);
    input.addEventListener('blur', () => {
      setTimeout(() => dd.classList.remove('open'), 150);
    });
    input.addEventListener('keydown', (e) => {
      if (!dd.classList.contains('open') || filtered.length === 0) return;
      if (e.key === 'ArrowDown') {
        e.preventDefault();
        highlighted = Math.min(highlighted + 1, filtered.length - 1);
      } else if (e.key === 'ArrowUp') {
        e.preventDefault();
        highlighted = Math.max(highlighted - 1, 0);
      } else if (e.key === 'Enter' && highlighted >= 0) {
        e.preventDefault();
        const item = filtered[highlighted];
        input.value = item.label;
        dd.classList.remove('open');
        if (onSelect) onSelect(item);
        return;
      } else if (e.key === 'Escape') {
        dd.classList.remove('open');
        return;
      } else {
        return;
      }
      // Update highlight
      for (const opt of dd.querySelectorAll('.sched-ac-option')) {
        opt.classList.toggle('highlighted', parseInt(opt.dataset.idx) === highlighted);
      }
      const hlEl = dd.querySelector('.highlighted');
      if (hlEl) hlEl.scrollIntoView({ block: 'nearest' });
    });
  }

  // ── Scheduled create form ──
  let _zulipStreams = null;
  let _zulipUsers = null;
  let _zulipFetchPromise = null;

  function fetchChatData() {
    if (_zulipFetchPromise) return _zulipFetchPromise;
    _zulipFetchPromise = Promise.all([
      fetch('/chat/channels').then(r => r.ok ? r.json() : []).catch(() => []),
      fetch('/chat/users').then(r => r.ok ? r.json() : []).catch(() => []),
    ]).then(([streamsResp, usersResp]) => {
      _zulipStreams = streamsResp;
      _zulipUsers = usersResp;
      _zulipFetchPromise = null;  // allow refresh on next call
    });
    return _zulipFetchPromise;
  }

  function renderScheduledForm() {
    _sbEl.style.display = 'none';
    const hdr = document.getElementById('pane-header');
    hdr.style.background = '#141414';
    hdr.innerHTML = '<div class="ph-title"><span style="color:#00ff88">+</span> <span>New Scheduled Job</span></div>';

    const tl = document.getElementById('timeline');
    let html = '<div class="sched-form">';

    // Name (required)
    html += '<div class="sched-form-group">';
    html += '<label class="sched-form-label">Name</label>';
    html += '<input type="text" class="sched-form-input" id="sf-name" placeholder="e.g. Daily briefing">';
    html += '</div>';


    // Schedule builder
    html += '<div class="sched-form-group">';
    html += '<label class="sched-form-label">Schedule <span class="sched-preview" id="sf-preview"></span></label>';
    html += _schedBuilderHtml('sf');
    html += '</div>';

    // Target type radios
    html += '<div class="sched-form-group">';
    html += '<label class="sched-form-label">Target</label>';
    html += '<div class="sched-target-radios">';
    html += '<label class="sched-radio-label active" id="sf-radio-stream"><input type="radio" name="sf-target-type" value="stream" checked> Stream / Topic</label>';
    html += '<label class="sched-radio-label" id="sf-radio-dm"><input type="radio" name="sf-target-type" value="dm"> Direct Message</label>';
    html += '</div>';
    html += '</div>';

    // Stream/topic fields (visible by default)
    html += '<div id="sf-stream-fields">';
    html += '<div class="sched-form-group">';
    html += '<label class="sched-form-label">Stream</label>';
    html += '<div class="sched-ac-wrap">';
    html += '<input type="text" class="sched-form-input" id="sf-stream" placeholder="ops" autocomplete="off">';
    html += '<div class="sched-ac-dropdown" id="sf-stream-dd"></div>';
    html += '</div>';
    html += '</div>';
    html += '<div id="sf-topic-group" style="display:none">';
    html += '<div class="sched-form-group">';
    html += '<label class="sched-form-label">Topic</label>';
    html += '<div class="sched-ac-wrap">';
    html += '<input type="text" class="sched-form-input" id="sf-topic" placeholder="daily briefing" autocomplete="off">';
    html += '<div class="sched-ac-dropdown" id="sf-topic-dd"></div>';
    html += '</div>';
    html += '</div>';
    html += '</div>';
    html += '</div>';

    // DM field (hidden by default)
    html += '<div id="sf-dm-fields" style="display:none">';
    html += '<div class="sched-form-group">';
    html += '<label class="sched-form-label">Recipient</label>';
    html += '<div class="sched-ac-wrap">';
    html += '<input type="text" class="sched-form-input" id="sf-recipient" placeholder="Search users..." autocomplete="off">';
    html += '<div class="sched-ac-dropdown" id="sf-recipient-dd"></div>';
    html += '</div>';
    html += '<input type="hidden" id="sf-recipient-email">';
    html += '</div>';
    html += '</div>';

    // Prompt
    html += '<div class="sched-form-group">';
    html += '<label class="sched-form-label">Prompt</label>';
    html += '<textarea class="sched-form-input" id="sf-prompt" placeholder="What should Shell do when this job fires?"></textarea>';
    html += '</div>';

    html += '<div class="sched-form-error" id="sf-error"></div>';
    html += '<div class="sched-form-actions">';
    html += '<button class="sched-btn sched-btn-cancel" id="sf-cancel">Cancel</button>';
    html += '<button class="sched-btn sched-btn-create" id="sf-create">Create Job</button>';
    html += '</div>';
    html += '</div>';
    tl.innerHTML = html;

    // ── Schedule builder init ──
    initScheduleBuilder('sf');

    // ── Target type toggle ──
    const streamFields = document.getElementById('sf-stream-fields');
    const dmFields = document.getElementById('sf-dm-fields');
    const radioStream = document.getElementById('sf-radio-stream');
    const radioDm = document.getElementById('sf-radio-dm');

    for (const radio of document.querySelectorAll('input[name="sf-target-type"]')) {
      radio.addEventListener('change', () => {
        const isDm = radio.value === 'dm';
        streamFields.style.display = isDm ? 'none' : '';
        dmFields.style.display = isDm ? '' : 'none';
        radioStream.classList.toggle('active', !isDm);
        radioDm.classList.toggle('active', isDm);
      });
    }

    // ── Setup autocompletes (data pre-fetched on page load) ──
    function initAutocompletes() {
      const streamItems = (_zulipStreams || []).map(s => ({ label: s.name, value: s.name, topics: s.topics || [] }));

      setupAutocomplete('sf-stream', 'sf-stream-dd', streamItems, (item) => {
        const topicItems = (item.topics || []).map(t => ({ label: t, value: t }));
        const topicGroup = document.getElementById('sf-topic-group');
        topicGroup.style.display = '';
        setupAutocomplete('sf-topic', 'sf-topic-dd', topicItems, null);
        document.getElementById('sf-topic').value = '';
        document.getElementById('sf-topic').focus();
      });
      // Also show topic field on manual stream input (not just autocomplete selection)
      document.getElementById('sf-stream').addEventListener('input', () => {
        const topicGroup = document.getElementById('sf-topic-group');
        topicGroup.style.display = document.getElementById('sf-stream').value.trim() ? '' : 'none';
      });

      setupAutocomplete('sf-topic', 'sf-topic-dd', [], null);

      const userItems = (_zulipUsers || []).map(u => ({ label: u.full_name, value: u.email }));
      setupAutocomplete('sf-recipient', 'sf-recipient-dd', userItems, (item) => {
        document.getElementById('sf-recipient-email').value = item.value;
      });
    }

    if (_zulipStreams !== null) {
      initAutocompletes();
    } else {
      // Data still loading — wait for it then init
      fetchChatData().then(initAutocompletes);
    }

    // ── Cancel ──
    document.getElementById('sf-cancel').addEventListener('click', () => {
      selectedKey = null;
      selectedType = null;
      renderSidebar();
      renderPaneHeader(null);
      tl.innerHTML = '<div class="tl-empty">No session selected</div>';
    });

    // ── Create ──
    document.getElementById('sf-create').addEventListener('click', async () => {
      const prompt = document.getElementById('sf-prompt').value.trim();
      const displayName = document.getElementById('sf-name').value.trim();
      const errEl = document.getElementById('sf-error');
      const targetType = document.querySelector('input[name="sf-target-type"]:checked').value;

      const cron = (document.getElementById('sf-cron-raw') || {}).value.trim();
      if (!cron) {
        errEl.textContent = 'Cron schedule is required.';
        errEl.style.display = 'block';
        return;
      }

      if (!displayName) {
        errEl.textContent = 'Name is required.';
        errEl.style.display = 'block';
        return;
      }

      const sfTz = (document.getElementById('sf-timezone') || {}).value || _browserTz;
      let payload = { type: 'cron', prompt, target_type: targetType, cron: cron, display_name: displayName, timezone: sfTz };

      if (targetType === 'dm') {
        const email = document.getElementById('sf-recipient-email').value.trim();
        if (!email) {
          errEl.textContent = 'Select a recipient for the DM.';
          errEl.style.display = 'block';
          return;
        }
        payload.target_email = email;
      } else {
        const stream = document.getElementById('sf-stream').value.trim();
        const topic = document.getElementById('sf-topic').value.trim();
        if (!stream || !topic) {
          errEl.textContent = 'Stream and topic are required.';
          errEl.style.display = 'block';
          return;
        }
        payload.target_stream = stream;
        payload.target_topic = topic;
      }

      if (!prompt) {
        errEl.textContent = 'Prompt is required.';
        errEl.style.display = 'block';
        return;
      }

      const btn = document.getElementById('sf-create');
      btn.disabled = true;
      btn.textContent = 'Creating...';
      errEl.style.display = 'none';

      try {
        const resp = await fetch('/scheduled', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload)
        });
        const data = await resp.json();
        if (resp.ok) {
          await fetchScheduled();
          selectedKey = 'sched:' + data.id;
          selectedType = 'scheduled';
          renderSidebar();
          renderScheduledDetail(data.id);
        } else {
          errEl.textContent = data.error || 'Failed to create job';
          errEl.style.display = 'block';
          btn.disabled = false;
          btn.textContent = 'Create Job';
        }
      } catch(e) {
        errEl.textContent = 'Network error: ' + e.message;
        errEl.style.display = 'block';
        btn.disabled = false;
        btn.textContent = 'Create Job';
      }
    });
  }

  // ── Pane header render ──
  function renderPaneHeader(s) {
    const hdr = document.getElementById('pane-header');
    // Suppress re-renders while kill-confirm is pending for this session —
    // innerHTML rebuild would destroy the event listener mid-confirm flow.
    if (s && _killConfirm) {
      const killKey = s.session_id || (s.stream + '\n' + s.topic);
      if (_killConfirm.key === killKey) return;
    }
    if (!s) {
      hdr.style.background = '#141414';
      hdr.innerHTML = '<div class="ph-title" style="color:#505050">Select a session</div>';
      return;
    }
    const isDm = isDmSession(s);
    const sc = isDm ? '#a86ac2' : streamColor(s.stream);
    hdr.style.background = `linear-gradient(rgba(0,0,0,0.35), rgba(0,0,0,0.35)), ${sc}`;

    const allIn = (s.input_tokens || 0) + (s.cache_read_tokens || 0) + (s.cache_creation_tokens || 0);
    const cachePct = allIn > 0 ? Math.round((s.cache_read_tokens || 0) / allIn * 100) : 0;
    const model = shortModel(s.model || '');
    const errs = s.tool_errors || 0;

    let html = '<div class="ph-title">';
    if (isDm) {
      html += '<span class="ph-hash">\u2709</span>';
      html += '<span>DM</span>';
      html += '<span class="ph-sep">&rsaquo;</span>';
      html += '<span class="ph-topic">' + esc(dmDisplayName(dmEmail(s))) + '</span>';
    } else {
      const narrow = zulipNarrowUrl(s.stream, s.topic, s.trigger_message_id);
      if (narrow) {
        html += '<a class="ph-chat-link" href="' + esc(narrow) + '" target="_blank" rel="noopener" title="Open in chat">';
      }
      html += '<span class="ph-hash">#</span>';
      html += '<span>' + esc(s.stream) + '</span>';
      html += '<span class="ph-sep">&rsaquo;</span>';
      html += '<span class="ph-topic">' + esc(s.topic) + '</span>';
      if (narrow) {
        html += '<svg class="ph-chat-icon" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M10 6H6a2 2 0 00-2 2v10a2 2 0 002 2h10a2 2 0 002-2v-4M14 4h6m0 0v6m0-6L10 14"/></svg>';
        html += '</a>';
      }
    }
    html += '</div>';
    html += '<div class="ph-stats">';
    if (s.turns != null) html += '<div class="ph-stat">turns <b>' + s.turns + '</b></div>';
    const toolCount = s.tool_count != null ? s.tool_count : (s.tool_chain || []).length;
    if (toolCount > 0) html += '<div class="ph-stat">tools <b>' + toolCount.toLocaleString() + '</b></div>';
    if (errs) html += '<div class="ph-stat"><b class="err">' + errs + ' err</b></div>';
    if (s.exit_reason && s.exit_reason !== 'clean') html += '<div class="ph-stat"><b class="err">' + esc(s.exit_reason) + '</b></div>';
    if (s.trigger_type) { const tt = s.trigger_type.replace('scheduled_', ''); html += '<div class="ph-stat"' + (s.trigger_ref ? ' title="ref: ' + esc(s.trigger_ref) + '"' : '') + '>via <b>' + esc(tt) + '</b></div>'; }
    // Token display — context gauge for live sessions, token totals for completed
    if (s.last_turn_context > 0 && s.context_limit > 0) {
      // Live session — show current context vs limit (server only sends these for live sessions)
      const ctxPct = Math.round(s.last_turn_context / s.context_limit * 100);
      const ctxK = (s.last_turn_context / 1000).toFixed(1) + 'k';
      const limK = s.context_limit >= 1e6 ? (s.context_limit / 1e6) + 'M' : (s.context_limit / 1000) + 'k';
      const ctxColor = ctxPct >= 80 ? '#ff4444' : ctxPct >= 50 ? '#ffaa00' : '#00ff88';
      html += '<div class="ph-stat">ctx <b style="color:' + ctxColor + '">' + ctxK + '/' + limK + ' (' + ctxPct + '%)</b></div>';
      if (cachePct > 0) html += '<div class="ph-stat">cache <b>' + cachePct + '%</b></div>';
    } else if (allIn > 0) {
      // Completed session — show accumulated tokens
      const totalK = allIn >= 1e6 ? (allIn / 1e6).toFixed(1) + 'M' : (allIn / 1000).toFixed(1) + 'k';
      html += '<div class="ph-stat">tokens <b>' + totalK + '</b></div>';
      if (cachePct > 0) html += '<div class="ph-stat">cache <b>' + cachePct + '%</b></div>';
    }
    if (model) html += '<div class="ph-stat"><b class="model">' + esc(model) + '</b></div>';
    // Cost — unified field from server
    if (s.cost_usd != null) {
      html += '<div class="ph-stat">' + (s.cost_is_estimate ? '~' : '') + '<b>$' + s.cost_usd.toFixed(2) + '</b></div>';
    }
    // Duration + gap counter (right side of stats bar)
    if (s.elapsed_seconds != null) {
      html += '<div class="ph-clock">' + fmtElapsed(s.elapsed_seconds);
      if (s.last_activity && !s.is_listening) {
        const gap = Math.max(0, Math.round(Date.now() / 1000 - s.last_activity));
        const gapColor = gap > 120 ? '#f85149'
          : gap > 30 ? '#ffaa00'
          : 'rgba(255,255,255,0.4)';
        html += '<span class="ph-gap" title="Time since last output" style="color:' + gapColor + '">+' + fmtElapsed(gap) + '</span>';
      }
      html += '</div>';
    } else if (s.duration_s != null) {
      html += '<div class="ph-clock">' + fmtElapsed(s.duration_s) + '</div>';
    }
    // Terminate button — active sessions only, far right within stats bar
    const killKey = s.session_id || (s.stream + '\n' + s.topic);
    if (s.alive === true && selectedType === 'active' && s.session_id) {
      const sent = _killSent[killKey];
      if (sent && Date.now() - sent < 15000) {
        html += '<button class="ph-terminate-btn" disabled title="Termination sent">Terminating\u2026</button>';
      } else {
        if (sent) delete _killSent[killKey];  // expired
        const isConfirming = _killConfirm && _killConfirm.key === killKey;
        if (isConfirming) {
          html += '<button class="ph-terminate-btn confirm" title="Click again to confirm">Confirm?</button>';
        } else {
          html += '<button class="ph-terminate-btn" title="Terminate session">Kill</button>';
        }
      }
    }
    html += '</div>';
    hdr.innerHTML = html;

    // Wire up terminate with double-confirm (state hoisted to module scope)
    const killBtn = hdr.querySelector('.ph-terminate-btn');
    if (killBtn) {
      killBtn.addEventListener('click', async (e) => {
        e.stopPropagation();
        if (!_killConfirm || _killConfirm.key !== killKey) {
          // First click — enter confirm state
          if (_killConfirm) clearTimeout(_killConfirm.timer);
          _killConfirm = {
            key: killKey,
            timer: setTimeout(() => { _killConfirm = null; }, 5000),
          };
          killBtn.textContent = 'Confirm?';
          killBtn.classList.add('confirm');
          return;
        }
        // Second click — send the kill
        clearTimeout(_killConfirm.timer);
        _killConfirm = null;
        killBtn.textContent = 'Killing...';
        killBtn.disabled = true;
        try {
          const resp = await fetch('/sessions/' + encodeURIComponent(s.session_id), { method: 'DELETE' });
          if (resp.ok) {
            _killSent[killKey] = Date.now();
            killBtn.textContent = 'Terminating\u2026';
          } else {
            killBtn.textContent = 'Failed';
            killBtn.classList.remove('confirm');
          }
        } catch(err) {
          killBtn.textContent = 'Error';
          killBtn.classList.remove('confirm');
        }
        if (killBtn.textContent === 'Failed' || killBtn.textContent === 'Error') {
          setTimeout(() => { _killConfirm = null; renderPaneHeader(s); }, 3000);
        }
      });
    }
  }

  // ── History detail — fetch log events on demand ──
  async function renderHistoryDetail(hid) {
    const h = (historyData || []).find(x => x.id === hid);
    if (!h) {
      renderPaneHeader(null);
      document.getElementById('timeline').innerHTML = '<div class="tl-empty">No data</div>';
      return;
    }
    renderPaneHeader(h);
    const tl = document.getElementById('timeline');
    tl.innerHTML = '<div class="tl-empty" style="animation:pulse 1.5s ease-in-out infinite">Loading timeline...</div>';

    try {
      const resp = await fetch('/history/' + hid + '/events');
      if (!resp.ok) throw new Error('bad response');
      const data = await resp.json();
      // Events endpoint returns full session_stats + tool_chain — spread onto history row
      const tc = data.tool_chain || (data.events || []).filter(e => e.kind === 'tool_use' && e.name).map(e => e.name);
      const merged = Object.assign({}, h, data, { tool_chain: tc });
      renderPaneHeader(merged);
      if (data.events && data.events.length > 0) {
        renderTimeline(data.events, 'top', data.result_data || null);
        showSessionBrain(merged, false, data.events);
      } else {
        const allIn = (h.input_tokens || 0) + (h.output_tokens || 0);
        tl.innerHTML = '<div class="tl-empty">Completed session — ' + allIn.toLocaleString() + ' tokens total<br><span style="font-size:11px;color:#505050">No log file available</span></div>';
        _sbEl.style.display = 'none';
      }
      historyDetailLoaded = selectedKey;
    } catch(e) {
      const allIn = (h.input_tokens || 0) + (h.output_tokens || 0);
      tl.innerHTML = '<div class="tl-empty">Completed session — ' + allIn.toLocaleString() + ' tokens total</div>';
      historyDetailLoaded = selectedKey;
    }
  }

  // ── Timeline render ──
  // scrollMode: 'follow' (default, live sessions) = auto-scroll if at bottom
  //             'top' = scroll to top after render (historic sessions)
  // resultData: optional session result_data for summary footer
  let _tlLastRenderedCount = 0;  // track event count for incremental append
  let _tlLastKey = null;         // track which session we last rendered

  function renderTimeline(events, scrollMode, resultData) {
    const tl = document.getElementById('timeline');
    const sc = document.getElementById('pane-scroll');
    if (!events || events.length === 0) {
      tl.innerHTML = '<div class="tl-empty">No events yet</div>';
      _tlLastRenderedCount = 0;
      return;
    }

    const mode = scrollMode || 'follow';
    const wasAtBottom = mode === 'follow' && (sc.scrollHeight - sc.scrollTop - sc.clientHeight < 40);

    // Skip full rebuild if nothing changed for active sessions
    const currentKey = selectedKey;
    if (mode === 'follow' && currentKey === _tlLastKey
        && events.length === _tlLastRenderedCount && !resultData) {
      return;  // no new events — skip DOM thrashing
    }
    _tlLastKey = currentKey;

    let html = '';
    let lastTurn = 0;
    for (const ev of events) {
      // Session init banner (rendered before turn dividers)
      if (ev.kind === 'session_init') {
        const mcps = ev.mcp_servers || [];
        const hasFail = mcps.some(s => s.status !== 'connected');
        const warnIco = hasFail ? '<span class="init-warn">\u26a0 </span>' : '';
        const mcpLabel = mcps.length + ' MCP';
        const toolLabel = (ev.tool_count || 0) + ' tools';
        const skillLabel = (ev.skill_count || 0) + ' skills';
        html += '<details class="tl-init-banner"><summary>' + warnIco + esc(ev.model || '?') + ' &middot; ' + esc(ev.version || '?') + ' &middot; ' + mcpLabel + ' &middot; ' + toolLabel + ' &middot; ' + skillLabel + '</summary>';
        html += '<div class="init-body">';
        if (mcps.length > 0) {
          html += '<div class="mcp-grid">';
          for (const s of mcps) {
            const ok = s.status === 'connected';
            html += '<div class="mcp-row"><span class="mcp-dot ' + (ok ? 'ok' : 'fail') + '"></span>' + esc(s.name || '?') + (ok ? '' : ' <span class="init-warn">(' + esc(s.status || 'failed') + ')</span>') + '</div>';
          }
          html += '</div>';
        } else {
          html += '<div style="color:#505050">No MCP servers</div>';
        }
        const skillNames = ev.skill_names || [];
        if (skillNames.length > 0) {
          html += '<div style="margin-top:8px"><div class="init-col-title">Skills (' + skillNames.length + ')</div><div class="init-col-list">';
          for (const s of skillNames) html += '<span>' + esc(s) + '</span>';
          html += '</div></div>';
        }
        html += '</div></details>';
        continue;
      }

      // Compaction separator — red line with token count
      if (ev.kind === 'compaction') {
        const tokK = ev.pre_tokens ? Math.round(ev.pre_tokens / 1000) + 'k tokens' : '';
        const label = 'compaction' + (tokK ? ' \u00b7 ' + tokK : '');
        html += '<div class="tl-compact"><div class="tl-compact-line"></div><span class="tl-compact-label">' + esc(label) + '</span><div class="tl-compact-line"></div></div>';
        continue;
      }

      // Insert turn divider when turn number changes
      const evTurn = ev.turn || 0;
      if (evTurn > lastTurn) {
        lastTurn = evTurn;
        if (evTurn > 1 || html.length > 0) {
          html += '<div class="tl-turn"><div class="tl-turn-line"></div></div>';
        }
      }

      if (ev.kind === 'text') {
        const cls = ev.subkind === 'reasoning' ? 'tl-text-reasoning' : 'tl-text';
        html += '<div class="tl-event tl-left"><div class="' + cls + '">' + escNl(ev.text || ev.preview || '') + '</div></div>';

      } else if (ev.kind === 'tool_use') {
        const sn = shortTool(ev.name || '');
        const cls = classifyTool(ev.name || '');
        const isListen = (ev.name || '').endsWith('listen');

        if (isListen) {
          // Listen — keep existing yellow pulse
          html += '<div class="tl-event tl-left"><div class="tl-listen">' + esc(sn);
          try {
            const args = JSON.parse(ev.input || '{}');
            if (args.timeout_hours) html += ' &middot; timeout: ' + args.timeout_hours + 'h';
            else if (args.timeout_seconds) html += ' &middot; timeout: ' + args.timeout_seconds + 's';
          } catch(e) {}
          html += '</div></div>';

        } else if (sn === 'chat.reply' || sn === 'chat.send_message' || sn === 'chat.send_direct_message') {
          // Bot chat bubble
          const msg = extractBotMessage(ev.input || '');
          html += '<div class="tl-event"><div class="tl-chat-bot">';
          html += '<div class="tl-chat-bot-label">' + (sn === 'chat.send_direct_message' ? 'DM sent' : 'sent') + '</div>';
          html += msg ? escNl(msg) : '<span style="color:#505050">(empty)</span>';
          html += '</div></div>';

        } else if (sn === 'chat.add_reaction') {
          // Emoji pill
          const emoji = extractReactEmoji(ev.input || '');
          html += '<div class="tl-event"><div class="tl-react-pill">:' + esc(emoji) + ':</div></div>';

        } else if (sn === 'chat.typing' || sn === 'chat.stop_typing') {
          // Dimmed typing indicator
          html += '<div class="tl-event"><div class="tl-typing">' + esc(sn) + '</div></div>';

        } else if (sn === 'chat.set_context') {
          // Context banner
          const ctx = extractContext(ev.input || '');
          html += '<div class="tl-event"><div class="tl-context-banner">Joined ' + esc(ctx) + '</div></div>';

        } else if (cls === 'search') {
          // Search tool — summary + collapsible raw
          const summary = extractSearchSummary(ev.name || '', ev.input || '{}');
          html += '<div class="tl-event tl-left"><div class="tl-tool-search">';
          html += '<div class="tl-tool-search-summary">' + esc(summary) + '</div>';
          if (ev.input && ev.input !== '{}') {
            html += '<details class="tl-details"><summary>raw</summary>';
            html += '<div class="tl-details-content">' + escNl(fmtJson(ev.input)) + '</div></details>';
          }
          html += '</div></div>';

        } else {
          // Default tool rendering (app, telemetry, forecast, etc.)
          html += '<div class="tl-event tl-left"><div class="tl-tool">';
          html += '<div class="tl-tool-name">' + esc(sn) + '</div>';
          if (ev.input && ev.input !== '{}') {
            html += '<div class="tl-tool-args">' + escNl(fmtJson(ev.input)) + '</div>';
          }
          html += '</div></div>';
        }

      } else if (ev.kind === 'tool_result') {
        const isErr = ev.is_error;
        const toolName = ev.tool_name || '';
        const cls = classifyTool(toolName);

        if (isErr) {
          // Errors always shown prominently
          html += '<div class="tl-event tl-right"><div class="tl-result error">';
          html += '<div class="tl-result-status err">\u2717 error</div>';
          if (ev.content) html += '<div class="tl-result-content">' + escNl(fmtJson(ev.content)) + '</div>';
          html += '</div></div>';

        } else if (toolName && HIDE_RESULTS.has(toolName)) {
          // Hide confirmations entirely

        } else if (toolName.endsWith('listen') || toolName.endsWith('get_messages') || toolName.endsWith('set_context')) {
          // Parse user messages from tool results (new <msg> or legacy EXTERNAL_UNTRUSTED_CONTENT)
          const msgs = parseUserMessages(ev.content || '');
          if (msgs.length > 0) {
            // For set_context, show a collapsed header for the non-message preamble
            if (toolName.endsWith('set_context')) {
              // Split before first <msg or legacy <<<EXTERNAL_UNTRUSTED_CONTENT
              const c = ev.content || '';
              const msgIdx = c.indexOf('<msg ');
              const legacyIdx = c.indexOf('<<<EXTERNAL_UNTRUSTED_CONTENT');
              const splitIdx = msgIdx >= 0 ? msgIdx : legacyIdx;
              const preamble = splitIdx >= 0 ? c.slice(0, splitIdx).trim() : '';
              if (preamble) {
                html += '<div class="tl-event tl-right"><details class="tl-details">';
                html += '<summary>context preamble</summary>';
                html += '<div class="tl-details-content">' + escNl(preamble) + '</div></details></div>';
              }
            }
            for (const m of msgs) {
              html += '<div class="tl-event"><div class="tl-chat-user">';
              html += '<div class="tl-chat-user-name">' + esc(m.sender) + '</div>';
              html += escNl(m.text);
              html += '</div></div>';
            }
          } else if (ev.content) {
            // Fallback if parsing fails — show as collapsible
            const label = toolName.endsWith('set_context') ? 'context loaded' : 'listen result';
            html += '<div class="tl-event tl-right"><details class="tl-details"><summary>' + label + '</summary>';
            html += '<div class="tl-details-content">' + escNl(ev.content) + '</div></details></div>';
          }

        } else if (toolName === 'mcp__maestro__memory_write') {
          // Dim memory confirmation
          html += '<div class="tl-event"><div class="tl-memory-confirm">Memory saved</div></div>';

        } else if (cls === 'search') {
          // Search results — collapsible
          html += '<div class="tl-event tl-right"><details class="tl-details">';
          html += '<summary>result</summary>';
          html += '<div class="tl-details-content">' + escNl(fmtJson(ev.content || '')) + '</div></details></div>';

        } else {
          // Default result rendering
          html += '<div class="tl-event tl-right"><div class="tl-result">';
          if (ev.content) html += '<div class="tl-result-content">' + escNl(fmtJson(ev.content)) + '</div>';
          html += '</div></div>';
        }
      }
    }

    // Session summary footer (for completed sessions with result_data)
    if (resultData && Object.keys(resultData).length > 0) {
      html += renderSessionSummary(resultData, events);
    }

    // Preserve open/closed state of <details> elements across re-renders
    const openDetails = new Set();
    tl.querySelectorAll('details').forEach((d, i) => {
      if (d.open) openDetails.add(i);
    });

    tl.innerHTML = html;
    _tlLastRenderedCount = events.length;

    // Restore open state
    if (openDetails.size > 0) {
      tl.querySelectorAll('details').forEach((d, i) => {
        if (openDetails.has(i)) d.open = true;
      });
    }

    if (mode === 'top') sc.scrollTop = 0;
    else if (wasAtBottom) sc.scrollTop = sc.scrollHeight;
  }

  function renderSessionSummary(rd, events) {
    let html = '<div class="tl-summary">';
    html += '<div class="tl-summary-title">Session Summary</div>';
    html += '<div class="tl-summary-stats">';
    if (rd.duration_ms) {
      const sec = rd.duration_ms / 1000;
      html += '<div class="tl-summary-stat">Duration: <b>' + fmtElapsed(sec) + '</b></div>';
    }
    if (rd.num_turns) html += '<div class="tl-summary-stat">Turns: <b>' + rd.num_turns + '</b></div>';
    if (rd.total_cost_usd != null) html += '<div class="tl-summary-stat">Cost: <b>$' + rd.total_cost_usd.toFixed(4) + '</b></div>';
    if (rd.cost_usd != null && rd.total_cost_usd == null) html += '<div class="tl-summary-stat">Cost: <b>$' + rd.cost_usd.toFixed(4) + '</b></div>';
    if (rd.usage) {
      const u = rd.usage;
      const totalIn = (u.input_tokens || 0) + (u.cache_read_input_tokens || 0) + (u.cache_creation_input_tokens || 0);
      html += '<div class="tl-summary-stat">Tokens: <b>' + totalIn.toLocaleString() + '</b> in, <b>' + (u.output_tokens || 0).toLocaleString() + '</b> out</div>';
    }
    // API vs wall-clock time
    if (rd.duration_api_ms && rd.duration_ms) {
      const apiSec = rd.duration_api_ms / 1000;
      const wallSec = rd.duration_ms / 1000;
      const pct = Math.round(rd.duration_api_ms / rd.duration_ms * 100);
      html += '<div class="tl-summary-stat">Thinking: <b>' + fmtElapsed(apiSec) + '</b> of ' + fmtElapsed(wallSec) + ' (' + pct + '%)</div>';
    }
    // Chat message count (reply/send_message/send_direct_message tool calls)
    const zulipMsgTools = ['mcp__chat__reply', 'mcp__chat__send_message', 'mcp__chat__send_direct_message'];
    const chatCount = events.filter(e => e.kind === 'tool_use' && zulipMsgTools.includes(e.name)).length;
    if (chatCount > 0) {
      html += '<div class="tl-summary-stat">Chat messages: <b>' + chatCount + '</b></div>';
    }
    html += '</div>';

    // Tool usage breakdown
    const toolCounts = {};
    for (const ev of events) {
      if (ev.kind === 'tool_use' && ev.name) {
        const sn = shortTool(ev.name);
        toolCounts[sn] = (toolCounts[sn] || 0) + 1;
      }
    }
    const sorted = Object.entries(toolCounts).sort((a, b) => b[1] - a[1]);
    if (sorted.length > 0) {
      html += '<div class="tl-summary-tools">';
      for (const [name, count] of sorted) {
        html += '<div class="tl-summary-tool">' + esc(name) + ' <b>' + count + '</b></div>';
      }
      html += '</div>';
    }
    html += '</div>';
    return html;
  }

  // ── Data fetching ──
  async function fetchSessions() {
    try {
      const resp = await fetch('/sessions');
      if (!resp.ok) return;
      sessionsData = await resp.json();
      if (sessionsData.chat_site) chatSite = sessionsData.chat_site;
    } catch(e) {}
  }

  let historyPageSize = 10;  // items loaded per page

  async function fetchHistory() {
    try {
      const resp = await fetch('/history');
      if (!resp.ok) return;
      const data = await resp.json();
      const fresh = data.sessions || data;
      historyTotal = data.total || fresh.length;
      // On poll, refresh the first page but keep extra items loaded via "Load more"
      if (historyData && historyData.length > historyPageSize) {
        // Merge: replace first page, keep the tail
        const extraIds = new Set(fresh.map(h => h.id));
        const tail = historyData.slice(historyPageSize).filter(h => !extraIds.has(h.id));
        historyData = fresh.concat(tail);
      } else {
        historyData = fresh;
      }
      // Re-inject pinned deep-linked session if it fell outside the loaded window
      if (pinnedHistorySession && !historyData.find(h => h.id === pinnedHistorySession.id)) {
        historyData.push(pinnedHistorySession);
      }
    } catch(e) {}
  }

  let loadingMoreHistory = false;
  async function loadMoreHistory() {
    if (loadingMoreHistory) return;
    loadingMoreHistory = true;
    try {
      const offset = (historyData || []).length;
      const resp = await fetch('/history?offset=' + offset);
      if (!resp.ok) return;
      const data = await resp.json();
      const more = data.sessions || data;
      if (more.length === 0) return;
      historyData = (historyData || []).concat(more);
      historyTotal = data.total || historyData.length;
      renderSidebar();
      // Only rebuild brain frames if brain view is visible
      if (_brainEl.style.display !== 'none') rebuildBrainFrames();
    } catch(e) {} finally {
      loadingMoreHistory = false;
    }
  }

  async function fetchScheduled() {
    try {
      const resp = await fetch('/scheduled');
      if (!resp.ok) return;
      scheduledData = await resp.json();
    } catch(e) {}
  }

  async function fetchHealth() {
    try {
      const resp = await fetch('/health');
      if (!resp.ok) return;
      healthData = await resp.json();
    } catch(e) {}
  }

  async function autoSelect() {
    if (selectedKey) return;

    // Check URL for ?session=XXXX — only auto-select if URL param present
    const urlParams = new URLSearchParams(location.search);
    const urlSid = urlParams.get('session');
    const urlKill = urlParams.has('kill');
    if (urlSid) {
      // Search active sessions
      const active = (sessionsData && sessionsData.active_sessions) || [];
      const activeMatch = active.find(s => s.session_id === urlSid);
      if (activeMatch) {
        selectedKey = sessionKey(activeMatch);
        selectedType = 'active';
        // ?session=XXX&kill — auto-terminate from URL bar
        if (urlKill && activeMatch.session_id) {
          window.history.replaceState(null, '', '?session=' + activeMatch.session_id);
          fetch('/sessions/' + encodeURIComponent(activeMatch.session_id), { method: 'DELETE' })
            .then(r => { if (r.ok) _killSent[activeMatch.session_id] = Date.now(); })
            .catch(() => {});
        }
        return;
      }
      // Search history (local cache — may only have last 30)
      const history = historyData || [];
      const histMatch = history.find(h => h.session_id === urlSid);
      if (histMatch) {
        selectedKey = 'hist:' + histMatch.id;
        selectedType = 'history';
        return;
      }
      // Not in cache — fetch directly from DB by session_id
      try {
        const resp = await fetch('/history/by-session-id/' + encodeURIComponent(urlSid));
        if (resp.ok) {
          const session = await resp.json();
          // Pin so fetchHistory() re-injects it after each poll cycle
          pinnedHistorySession = session;
          if (!historyData) historyData = [];
          if (!historyData.find(h => h.id === session.id)) {
            historyData.push(session);
          }
          selectedKey = 'hist:' + session.id;
          selectedType = 'history';
          return;
        }
      } catch(e) { console.warn('deep-link fetch failed', e); }
      // Truly invalid session ID — clear URL param so user sees clean home
      window.history.replaceState(null, '', '/');
    }
    // No URL param or invalid → leave selectedKey null → brain view shows
  }

  async function fetchDetail() {
    if (!selectedKey || selectedType !== 'active') return;
    const [stream, topic] = selectedKey.split('\n');
    try {
      const resp = await fetch('/sessions/' + encodeURIComponent(stream) + '/' + encodeURIComponent(topic));
      if (!resp.ok) return;
      const detail = await resp.json();
      renderPaneHeader(detail);
      renderTimeline(detail.recent_events || []);
      showSessionBrain(detail, true, detail.recent_events || []);
    } catch(e) {}
  }

  // Fast poll: sessions + health + active view updates (1s)
  async function pollFast() {
    await Promise.all([fetchSessions(), fetchHealth()]);
    renderHealthSummary();
    if (memoryVisible) return;  // memory panel owns the view
    if (selectedType === 'active' && selectedKey) {
      showTimelineView();
      await fetchDetail();
    } else if (!selectedKey) {
      showBrainView();
      rebuildBrainFrames();
    }
  }

  // Slow poll: history + scheduled + sidebar (5s)
  async function pollSlow() {
    await Promise.all([fetchHistory(), fetchScheduled()]);
    if (memoryVisible) { renderSidebar(); return; }  // sidebar only, no view swap
    await autoSelect();
    renderSidebar();
    if (selectedType === 'history') {
      showTimelineView();
      if (historyDetailLoaded !== selectedKey) {
        const hid = parseInt((selectedKey || '').split(':')[1]);
        if (!isNaN(hid)) renderHistoryDetail(hid);
      }
    } else if (selectedType === 'scheduled' || selectedType === 'sched-new') {
      showTimelineView();
    }
  }

  // ── Memory panel ──
  let memoryData = null;
  let memoryTotal = 0;
  let memorySearchResults = null;
  let memoryActiveTab = 'viz'; // 'entries' | 'viz'
  let memoryDetailEntry = null;
  let memoryVisible = false;
  let memoryPollTimer = null;
  let memorySearchDebounce = null;
  let memoryUsers = [];  // unique user_emails from entries
  let memoryOffset = 0;
  let memoryLoadingMore = false;
  let memoryHasMore = true;
  let _memScrollObserver = null;
  let _preSearchTab = null;  // saved tab before search auto-switch
  let _memSearchAbort = null;  // AbortController for in-flight search

  function showMemoryView() {
    _brainEl.style.display = 'none';
    _brainTooltipEl.style.display = 'none';
    document.getElementById('pane-scroll').style.display = 'none';
    document.getElementById('pane-header').style.display = 'none';
    _sbEl.style.display = 'none';
    document.getElementById('brain-legend').style.display = 'none';
    const mp = document.getElementById('memory-panel');
    mp.style.display = 'flex';
    memoryVisible = true;
    if (brainRafId) { cancelAnimationFrame(brainRafId); brainRafId = null; }
  }

  function hideMemoryView() {
    document.getElementById('memory-panel').style.display = 'none';
    memoryVisible = false;
    if (_memScrollObserver) { _memScrollObserver.disconnect(); _memScrollObserver = null; }
  }

  async function pollMemory() {
    if (!memoryVisible) return;
    const userFilter = document.getElementById('mem-user-filter').value;
    try {
      let url = '/memory?limit=50';
      if (userFilter) url += '&user=' + encodeURIComponent(userFilter);
      const resp = await fetch(url);
      if (!resp.ok) return;
      const data = await resp.json();
      const newEntries = data.entries || [];
      memoryTotal = data.total || 0;
      // Extract unique users from fresh data
      const emails = new Set();
      for (const e of newEntries) { if (e.user_email) emails.add(e.user_email); }
      memoryUsers = [...emails].sort();
      // Only replace memoryData if user hasn't scrolled past initial page
      if (memoryOffset <= 50) {
        memoryData = newEntries;
        if (memoryActiveTab === 'entries' && !memoryDetailEntry && !memorySearchResults) {
          renderMemoryList();
        }
      }
    } catch(e) { console.warn('memory poll failed', e); }
  }

  async function searchMemory(query) {
    if (!query.trim()) {
      memorySearchResults = null;
      // Restore previous tab if we auto-switched
      if (_preSearchTab === 'viz') {
        setMemTab('viz'); // setMemTab resets _preSearchTab
        fetchMemoryStats();
      } else {
        renderMemoryList();
      }
      return;
    }
    // Auto-switch from Viz to show results
    if (memoryActiveTab === 'viz') {
      _preSearchTab = 'viz';
      document.getElementById('mem-list').style.display = '';
      document.getElementById('mem-viz').style.display = 'none';
      // Deactivate tab buttons during search
      for (const t of ['entries','viz']) {
        const el = document.getElementById('mem-tab-' + t);
        if (el) el.classList.remove('active');
      }
    }
    if (_memSearchAbort) _memSearchAbort.abort();
    _memSearchAbort = new AbortController();
    try {
      const resp = await fetch('/memory/search?q=' + encodeURIComponent(query) + '&limit=20',
                               { signal: _memSearchAbort.signal });
      if (!resp.ok) return;
      const data = await resp.json();
      memorySearchResults = data.results || [];
      renderMemorySearchResults();
    } catch(e) {
      if (e.name === 'AbortError') return;  // superseded by newer search
      console.warn('memory search failed', e);
    }
  }

  function _renderEntryHTML(e) {
    const date = e.created_at ? new Date(e.created_at).toLocaleDateString('en-US', { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' }) : '';
    const preview = (e.block_text || '').slice(0, 200);
    const staleCls = e.stale ? ' stale' : '';
    let html = '<div class="mem-entry' + staleCls + '" data-id="' + e.id + '">';
    html += '<div class="mem-entry-header">';
    html += '<span class="mem-date">' + esc(date) + '</span>';
    html += '<span class="mem-source">' + esc(e.source || '') + '</span>';
    html += '</div>';
    html += '<div class="mem-text">' + esc(preview) + '</div>';
    html += '<div class="mem-meta-row">';
    if (e.tags) html += '<span class="mem-tags">' + esc(e.tags) + '</span>';
    if (e.user_email) html += '<span class="mem-user">' + esc(e.user_email) + '</span>';
    html += '</div>';
    html += '</div>';
    return html;
  }

  function _bindEntryClicks(container) {
    for (const el of container.querySelectorAll('.mem-entry[data-id]')) {
      if (el._memBound) continue;
      el._memBound = true;
      el.addEventListener('click', () => {
        const id = parseInt(el.dataset.id);
        fetchMemoryEntry(id);
      });
    }
  }

  function _setupScrollObserver() {
    if (_memScrollObserver) _memScrollObserver.disconnect();
    const sentinel = document.querySelector('.mem-load-sentinel');
    if (!sentinel) return;
    _memScrollObserver = new IntersectionObserver((entries) => {
      if (entries[0].isIntersecting && memoryHasMore && !memoryLoadingMore) {
        _loadMoreEntries();
      }
    }, { root: document.getElementById('mem-list'), threshold: 0 });
    _memScrollObserver.observe(sentinel);
  }

  async function _loadMoreEntries() {
    if (memoryLoadingMore || !memoryHasMore) return;
    memoryLoadingMore = true;
    const sentinel = document.querySelector('.mem-load-sentinel');
    if (sentinel) sentinel.textContent = 'Loading...';
    try {
      const userFilter = document.getElementById('mem-user-filter').value;
      let url = '/memory?limit=50&offset=' + memoryOffset;
      if (userFilter) url += '&user=' + encodeURIComponent(userFilter);
      const resp = await fetch(url);
      if (!resp.ok) return;
      const data = await resp.json();
      const newEntries = data.entries || [];
      memoryTotal = data.total || memoryTotal;
      if (newEntries.length === 0) {
        memoryHasMore = false;
        if (sentinel) sentinel.textContent = 'End of memory';
        if (_memScrollObserver) _memScrollObserver.disconnect();
        return;
      }
      memoryData = memoryData.concat(newEntries);
      memoryOffset += newEntries.length;
      if (memoryData.length >= memoryTotal) {
        memoryHasMore = false;
      }
      // Insert new entries before sentinel
      const list = document.getElementById('mem-list');
      const frag = document.createElement('div');
      frag.innerHTML = newEntries.map(e => _renderEntryHTML(e)).join('');
      const sentinelEl = list.querySelector('.mem-load-sentinel');
      while (frag.firstChild) {
        list.insertBefore(frag.firstChild, sentinelEl);
      }
      _bindEntryClicks(list);
      if (!memoryHasMore) {
        if (sentinel) sentinel.textContent = 'End of memory';
        if (_memScrollObserver) _memScrollObserver.disconnect();
      } else {
        if (sentinel) sentinel.textContent = '';
      }
    } catch(e) { console.warn('load more failed', e); }
    finally { memoryLoadingMore = false; }
  }

  function renderMemoryList() {
    const list = document.getElementById('mem-list');
    const detail = document.getElementById('mem-detail');
    detail.style.display = 'none';
    list.style.display = '';
    // Reset scroll state
    memoryOffset = memoryData ? memoryData.length : 0;
    memoryLoadingMore = false;
    memoryHasMore = memoryData && memoryData.length < memoryTotal;

    if (!memoryData || memoryData.length === 0) {
      list.innerHTML = '<div class="mem-empty">No memory entries</div>';
      return;
    }

    let html = memoryData.map(e => _renderEntryHTML(e)).join('');
    if (memoryHasMore) {
      html += '<div class="mem-load-sentinel"></div>';
    } else {
      html += '<div class="mem-load-sentinel">End of memory</div>';
    }
    list.innerHTML = html;
    _bindEntryClicks(list);
    if (memoryHasMore) _setupScrollObserver();
  }

  function renderMemorySearchResults() {
    const list = document.getElementById('mem-list');
    const detail = document.getElementById('mem-detail');
    detail.style.display = 'none';
    list.style.display = '';

    if (!memorySearchResults || memorySearchResults.length === 0) {
      list.innerHTML = '<div class="mem-empty">No search results</div>';
      return;
    }

    let html = '<div class="mem-search-results-label">' + memorySearchResults.length + ' result(s)</div>';
    for (const r of memorySearchResults) {
      const preview = (r.block_text || '').slice(0, 200);
      const idAttr = r.id ? ' data-id="' + r.id + '"' : '';
      html += '<div class="mem-entry"' + idAttr + '>';
      html += '<div class="mem-entry-header">';
      html += '<span class="mem-source">' + esc(r.source || '') + '</span>';
      html += '<span class="mem-score">score: ' + r.score + '</span>';
      html += '</div>';
      html += '<div class="mem-text">' + esc(preview) + '</div>';
      html += '</div>';
    }
    list.innerHTML = html;
    _bindEntryClicks(list);
  }

  async function fetchMemoryEntry(id) {
    try {
      const resp = await fetch('/memory/entry/' + id);
      if (!resp.ok) return;
      memoryDetailEntry = await resp.json();
      renderMemoryDetail();
    } catch(e) { console.warn('memory entry fetch failed', e); }
  }

  function renderMemoryDetail() {
    const list = document.getElementById('mem-list');
    const detail = document.getElementById('mem-detail');
    list.style.display = 'none';
    detail.style.display = '';

    const e = memoryDetailEntry;
    if (!e) { detail.innerHTML = ''; return; }

    const createdDate = e.created_at ? new Date(e.created_at).toLocaleString('en-US', { month: 'short', day: 'numeric', year: 'numeric', hour: '2-digit', minute: '2-digit' }) : 'N/A';
    const lastUsedDate = e.last_used ? new Date(e.last_used).toLocaleString('en-US', { month: 'short', day: 'numeric', year: 'numeric', hour: '2-digit', minute: '2-digit' }) : 'Never';

    let factsHtml = '';
    const facts = e.facts || [];
    if (facts.length > 0) {
      factsHtml = '<dt>Facts</dt><dd>';
      for (const f of facts) {
        factsHtml += esc(f.s) + ' <span style="color:#00d4ff">' + esc(f.p) + '</span> ' + esc(f.o) + '<br>';
      }
      factsHtml += '</dd>';
    }

    let html = '<div class="mem-detail-back" id="mem-back">&larr; Back to list</div>';
    html += '<div class="mem-detail-title">' + esc(e.source || 'Entry #' + e.id) + '</div>';
    html += '<div class="mem-detail-body">' + esc(e.block_text || '') + '</div>';
    html += '<dl class="mem-detail-meta">';
    html += '<dt>Created</dt><dd>' + esc(createdDate) + '</dd>';
    html += '<dt>Last used</dt><dd>' + esc(lastUsedDate) + '</dd>';
    html += '<dt>Use count</dt><dd>' + (e.use_count || 0) + '</dd>';
    html += '<dt>Source</dt><dd>' + esc(e.source || '') + '</dd>';
    if (e.stream) html += '<dt>Stream</dt><dd>#' + esc(e.stream) + (e.topic ? ' > ' + esc(e.topic) : '') + '</dd>';
    if (e.user_email) html += '<dt>User</dt><dd>' + esc(e.user_email) + '</dd>';
    if (e.tags) html += '<dt>Tags</dt><dd>' + esc(e.tags) + '</dd>';
    html += '<dt>Stale</dt><dd>' + (e.stale ? 'Yes' : 'No') + '</dd>';
    html += factsHtml;
    html += '</dl>';

    detail.innerHTML = html;

    document.getElementById('mem-back').addEventListener('click', () => {
      memoryDetailEntry = null;
      if (memorySearchResults) {
        renderMemorySearchResults();
      } else {
        renderMemoryList();
      }
    });
  }

  function updateMemoryUserFilter() {
    const sel = document.getElementById('mem-user-filter');
    const current = sel.value;
    // Keep existing options if users haven't changed
    const existing = [];
    for (const opt of sel.options) { if (opt.value) existing.push(opt.value); }
    if (JSON.stringify(existing) === JSON.stringify(memoryUsers)) return;
    sel.innerHTML = '<option value="">All users</option>';
    for (const email of memoryUsers) {
      const opt = document.createElement('option');
      opt.value = email;
      opt.textContent = email;
      sel.appendChild(opt);
    }
    sel.value = current;
  }

  // Memory button handler
  document.getElementById('memory-btn').addEventListener('click', () => {
    if (memoryVisible) {
      // Toggle off — return to previous view
      hideMemoryView();
      if (selectedKey) {
        showTimelineView();
        if (selectedType === 'active') fetchDetail();
        else if (selectedType === 'history') {
          const hid = parseInt((selectedKey || '').split(':')[1]);
          if (!isNaN(hid)) renderHistoryDetail(hid);
        }
      } else {
        showBrainView();
        rebuildBrainFrames();
      }
      if (location.hash === '#memory') history.replaceState(null, '', location.pathname + location.search);
      if (memoryPollTimer) { clearInterval(memoryPollTimer); memoryPollTimer = null; }
      return;
    }
    // Show memory
    selectedKey = null;
    selectedType = null;
    history.replaceState(null, '', location.pathname + location.search + '#memory');
    showMemoryView();
    renderSidebar();
    // Initial fetch — stats eagerly for toolbar
    fetchMemoryStats();
    pollMemory().then(() => {
      updateMemoryUserFilter();
      if (memoryActiveTab === 'entries') renderMemoryList();
    });
    // Start polling
    memoryPollTimer = setInterval(() => {
      pollMemory().then(updateMemoryUserFilter);
    }, 30000);
  });

  // Tab switching
  function setMemTab(tab) {
    memoryActiveTab = tab;
    _preSearchTab = null;
    for (const t of ['entries','viz']) {
      const el = document.getElementById('mem-tab-' + t);
      if (el) el.classList.toggle('active', t === tab);
    }
    document.getElementById('mem-list').style.display = tab === 'entries' ? '' : 'none';
    document.getElementById('mem-detail').style.display = 'none';
    document.getElementById('mem-viz').style.display = tab === 'viz' ? '' : 'none';
    // Stop 3D spin loops when leaving Viz tab (prevents hidden canvas RAF churn)
    if (tab !== 'viz') {
      _kgAutoSpin = false; cancelAnimationFrame(_kgSpinFrame);
      _coocAutoSpin = false; cancelAnimationFrame(_coocSpinFrame);
    }
    memoryDetailEntry = null;
    memorySearchResults = null;
    // Reset infinite scroll state on tab switch
    memoryOffset = 0;
    memoryLoadingMore = false;
    memoryHasMore = true;
    if (_memScrollObserver) { _memScrollObserver.disconnect(); _memScrollObserver = null; }
  }
  document.getElementById('mem-tab-entries').addEventListener('click', () => {
    setMemTab('entries');
    document.getElementById('mem-search').value = '';
    _preSearchTab = null;
    pollMemory().then(renderMemoryList);
  });
  document.getElementById('mem-tab-viz').addEventListener('click', () => {
    setMemTab('viz');
    fetchMemoryStats();
  });

  // Search input
  document.getElementById('mem-search').addEventListener('input', (e) => {
    const q = e.target.value;
    if (memorySearchDebounce) clearTimeout(memorySearchDebounce);
    memorySearchDebounce = setTimeout(() => {
      searchMemory(q);
    }, 300);
  });

  // User filter
  document.getElementById('mem-user-filter').addEventListener('change', () => {
    memoryDetailEntry = null;
    memorySearchResults = null;
    memoryOffset = 0;
    memoryHasMore = true;
    document.getElementById('mem-search').value = '';
    pollMemory().then(renderMemoryList);
  });

  // ── Memory Visualizations ──
  let memStatsData = null;

  async function fetchMemoryStats() {
    try {
      const resp = await fetch('/memory/stats');
      if (!resp.ok) return;
      memStatsData = await resp.json();
      renderAllViz();
    } catch(e) { console.warn('memory stats fetch failed', e); }
  }

  function renderAllViz() {
    if (!memStatsData) return;
    renderVizSummary();
    renderVizFactGraph();
    renderVizCooc3D();
    renderVizDimensions();
  }

  // DPR-aware canvas setup
  function setupCanvas(id, w, h) {
    const c = document.getElementById(id);
    const dpr = window.devicePixelRatio || 1;
    c.width = w * dpr; c.height = h * dpr;
    c.style.width = w + 'px'; c.style.height = h + 'px';
    const ctx = c.getContext('2d');
    ctx.scale(dpr, dpr);
    return ctx;
  }

  function renderEmpty(canvasId, msg) {
    const card = document.getElementById(canvasId).parentElement;
    const W = card.clientWidth - 20, H = Math.max(80, Math.round(W * 0.7));
    const ctx = setupCanvas(canvasId, W, H);
    ctx.fillStyle = '#0d0d0d'; ctx.fillRect(0, 0, W, H);
    ctx.fillStyle = '#353535'; ctx.font = '10px JetBrains Mono';
    ctx.textAlign = 'center'; ctx.fillText(msg || 'no data', W / 2, H / 2 + 3);
  }

  // ═══════════════════════════════════════════════════════════════
  // Shared 3D layout kernels — used by both KG and Topology
  // ═══════════════════════════════════════════════════════════════

  // Force-directed simulation kernel (O(N²) repulsion + edge attraction)
  // pos: array of {x,y,z,vx,vy,vz}, edges: [{source,target,weight}], nameIndex: {name->idx}
  // tempScale: temperature decay denominator, tempMul: base temperature multiplier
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

  // Normalize positions to [-0.9, 0.9] centered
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

  // Spectral layout: 3 eigenvectors via power iteration + Gram-Schmidt
  function _spectralLayout(adj, N) {
    const deg = new Float64Array(N);
    for (let i = 0; i < N; i++) deg[i] = adj[i].length || 1;
    const v1 = new Float64Array(N), v2 = new Float64Array(N), v3 = new Float64Array(N);
    for (let i = 0; i < N; i++) { v1[i] = Math.random() - 0.5; v2[i] = Math.random() - 0.5; v3[i] = Math.random() - 0.5; }
    for (let iter = 0; iter < 120; iter++) {
      const nv1 = new Float64Array(N), nv2 = new Float64Array(N), nv3 = new Float64Array(N);
      for (let i = 0; i < N; i++) {
        let s1 = 0, s2 = 0, s3 = 0;
        for (const j of adj[i]) { s1 += v1[j]; s2 += v2[j]; s3 += v3[j]; }
        nv1[i] = s1 / deg[i]; nv2[i] = s2 / deg[i]; nv3[i] = s3 / deg[i];
      }
      let m1 = 0, m2 = 0, m3 = 0;
      for (let i = 0; i < N; i++) { m1 += nv1[i]; m2 += nv2[i]; m3 += nv3[i]; }
      m1 /= N; m2 /= N; m3 /= N;
      for (let i = 0; i < N; i++) { nv1[i] -= m1; nv2[i] -= m2; nv3[i] -= m3; }
      let n1 = 0; for (let i = 0; i < N; i++) n1 += nv1[i] * nv1[i]; n1 = Math.sqrt(n1) || 1;
      for (let i = 0; i < N; i++) v1[i] = nv1[i] / n1;
      let d12 = 0; for (let i = 0; i < N; i++) d12 += nv2[i] * v1[i];
      for (let i = 0; i < N; i++) nv2[i] -= d12 * v1[i];
      let n2 = 0; for (let i = 0; i < N; i++) n2 += nv2[i] * nv2[i]; n2 = Math.sqrt(n2) || 1;
      for (let i = 0; i < N; i++) v2[i] = nv2[i] / n2;
      let d13 = 0, d23 = 0;
      for (let i = 0; i < N; i++) { d13 += nv3[i] * v1[i]; d23 += nv3[i] * v2[i]; }
      for (let i = 0; i < N; i++) nv3[i] -= d13 * v1[i] + d23 * v2[i];
      let n3 = 0; for (let i = 0; i < N; i++) n3 += nv3[i] * nv3[i]; n3 = Math.sqrt(n3) || 1;
      for (let i = 0; i < N; i++) v3[i] = nv3[i] / n3;
    }
    // Normalize to [-1, 1]
    let mnX = Infinity, mxX = -Infinity, mnY = Infinity, mxY = -Infinity, mnZ = Infinity, mxZ = -Infinity;
    for (let i = 0; i < N; i++) {
      if (v1[i] < mnX) mnX = v1[i]; if (v1[i] > mxX) mxX = v1[i];
      if (v2[i] < mnY) mnY = v2[i]; if (v2[i] > mxY) mxY = v2[i];
      if (v3[i] < mnZ) mnZ = v3[i]; if (v3[i] > mxZ) mxZ = v3[i];
    }
    const rX = mxX - mnX || 1, rY = mxY - mnY || 1, rZ = mxZ - mnZ || 1;
    return Array.from({ length: N }, (_, i) => ({
      x: ((v1[i] - mnX) / rX) * 2 - 1,
      y: ((v2[i] - mnY) / rY) * 2 - 1,
      z: ((v3[i] - mnZ) / rZ) * 2 - 1,
    }));
  }

  // ═══════════════════════════════════════════════════════════════
  // Shared viz utilities — geodesic coloring, palettes, vignette
  // ═══════════════════════════════════════════════════════════════

  // Multi-stop color palettes (5 stops each, dark → light)
  const _VIZ_PALETTES = {
    green:  [[5,20,10],[10,80,40],[20,160,80],[60,220,110],[0,255,136]],       // tags — theme green
    gold:   [[20,15,5],[80,60,10],[160,120,20],[220,180,40],[255,204,50]],      // entities — yellow/gold (matches KG)
    teal:   [[5,15,18],[15,60,75],[30,110,130],[60,180,190],[100,220,220]],     // streams
    rose:   [[20,5,15],[80,20,50],[160,50,90],[220,100,140],[255,160,200]],     // both — pink
  };

  function _vizLerpColor(palette, t) {
    t = Math.max(0, Math.min(1, t));
    const n = palette.length - 1;
    const i = Math.floor(t * n), f = t * n - i;
    const a = palette[Math.min(i, n)], b = palette[Math.min(i + 1, n)];
    return 'rgb(' + Math.round(a[0]+(b[0]-a[0])*f) + ',' + Math.round(a[1]+(b[1]-a[1])*f) + ',' + Math.round(a[2]+(b[2]-a[2])*f) + ')';
  }

  function _vizLerpRGBA(palette, t, alpha) {
    t = Math.max(0, Math.min(1, t));
    const n = palette.length - 1;
    const i = Math.floor(t * n), f = t * n - i;
    const a = palette[Math.min(i, n)], b = palette[Math.min(i + 1, n)];
    return 'rgba(' + Math.round(a[0]+(b[0]-a[0])*f) + ',' + Math.round(a[1]+(b[1]-a[1])*f) + ',' + Math.round(a[2]+(b[2]-a[2])*f) + ',' + alpha + ')';
  }

  // ── Graph filtering utilities ──

  // Stable content hash for scene cache (djb2-style)
  function _sceneHash(nodes, edges, nameKey) {
    let h = edges.length * 31;
    for (const n of nodes) {
      const nm = n[nameKey] || '';
      for (let i = 0; i < nm.length; i++) h = (h * 31 + nm.charCodeAt(i)) | 0;
    }
    for (const e of edges) {
      const s = e.source || e[Object.keys(e)[0]] || '';
      const t = e.target || e[Object.keys(e)[1]] || '';
      h = (h * 31 + s.length + t.length * 17 + (e.weight || 0)) | 0;
    }
    return h;
  }

  // Adaptive iteration count based on node count
  function _adaptiveIters(N, base) {
    if (N < 60) return base;
    if (N < 150) return Math.round(base * 0.6);
    if (N < 300) return Math.round(base * 0.4);
    return Math.round(base * 0.25);
  }

  // K-core decomposition: returns { coreness: {id: k}, maxK }
  function _kCoreDecompose(nodeIds, edges, srcKey, tgtKey) {
    const degree = {};
    const adj = {};
    for (const id of nodeIds) { degree[id] = 0; adj[id] = []; }
    for (const e of edges) {
      const s = e[srcKey], t = e[tgtKey];
      if (degree[s] === undefined || degree[t] === undefined) continue;
      degree[s]++; degree[t]++;
      adj[s].push(t); adj[t].push(s);
    }
    const coreness = {};
    const removed = new Set();
    let k = 1;
    while (removed.size < nodeIds.length) {
      let changed = true;
      while (changed) {
        changed = false;
        for (const id of nodeIds) {
          if (removed.has(id) || degree[id] >= k) continue;
          removed.add(id);
          coreness[id] = k - 1;
          for (const nb of adj[id]) { if (!removed.has(nb)) degree[nb]--; }
          changed = true;
        }
      }
      k++;
    }
    const maxK = Math.max(...Object.values(coreness), 0);
    return { coreness, maxK };
  }

  // Find elbow k: highest k that keeps between minN and maxN nodes
  function _kCoreElbow(coreness, minN, maxN) {
    const vals = Object.values(coreness);
    const maxK = Math.max(...vals, 0);
    // First pass: find exact fit in [minN, maxN]
    for (let k = maxK; k >= 1; k--) {
      const surviving = vals.filter(v => v >= k).length;
      if (surviving >= minN && surviving <= maxN) return k;
    }
    // No exact fit — find k that gets closest to maxN without going under minN
    let bestK = 0, bestCount = vals.length;
    for (let k = 1; k <= maxK; k++) {
      const surviving = vals.filter(v => v >= k).length;
      if (surviving >= minN && surviving < bestCount) { bestK = k; bestCount = surviving; }
    }
    return bestK;
  }

  // Apply k-core filter to nodes and edges
  function _kCoreApply(nodes, edges, nameKey, srcKey, tgtKey, minN, maxN) {
    if (nodes.length <= maxN) return { nodes, edges }; // no filtering needed
    const nodeIds = nodes.map(n => n[nameKey]);
    const { coreness } = _kCoreDecompose(nodeIds, edges, srcKey, tgtKey);
    const k = _kCoreElbow(coreness, minN, maxN);
    if (k <= 0) return { nodes, edges };
    const keepSet = new Set(nodeIds.filter(id => (coreness[id] || 0) >= k));
    const filteredNodes = nodes.filter(n => keepSet.has(n[nameKey]));
    const filteredEdges = edges.filter(e => keepSet.has(e[srcKey]) && keepSet.has(e[tgtKey]));
    return { nodes: filteredNodes, edges: filteredEdges };
  }

  // NPMI filter for co-occurrence edges (removes frequency-biased noise)
  function _npmiFilter(edges, nodeCounts, totalEntries, srcKey, tgtKey, threshold) {
    if (totalEntries <= 0) return edges;
    return edges.filter(e => {
      const countA = nodeCounts[e[srcKey]] || 0;
      const countB = nodeCounts[e[tgtKey]] || 0;
      const countAB = e.weight;
      if (!countAB || countA <= 0 || countB <= 0) return false;
      const pA = countA / totalEntries;
      const pB = countB / totalEntries;
      const pAB = countAB / totalEntries;
      const pmi = Math.log2(pAB / (pA * pB));
      const npmi = pmi / (-Math.log2(pAB));
      return npmi > threshold;
    });
  }

  // Draw vignette overlay (darkens canvas edges)
  function _vizVignette(ctx, W, H) {
    const cx = W / 2, cy = H / 2;
    const vg = ctx.createRadialGradient(cx, cy, Math.min(W, H) * 0.25, cx, cy, Math.max(W, H) * 0.6);
    vg.addColorStop(0, 'rgba(0,0,0,0)');
    vg.addColorStop(1, 'rgba(0,0,0,0.45)');
    ctx.fillStyle = vg; ctx.fillRect(0, 0, W, H);
  }

  function renderVizSummary() {
    const t = memStatsData.totals;
    const el = document.getElementById('mem-toolbar-stats');
    if (!el) return;
    const dbSizeMB = t.db_size_bytes ? (t.db_size_bytes / 1048576).toFixed(1) + ' MB' : '—';
    el.innerHTML = '<span class="mem-toolbar-stat"><b>' + t.total + '</b> entries</span>' +
      '<span class="mem-toolbar-stat"><b>' + t.with_facts + '</b> w/ facts</span>' +
      '<span class="mem-toolbar-stat"><b>' + dbSizeMB + '</b> disk</span>';
  }


  // ── Knowledge Graph (Facts) ──
  let _kgLayout = 'spectral-force';
  // Persistent 3D rotation state — survives re-render
  let _kgRotX = -0.35, _kgRotY = 0.45;
  let _kgZoom = 1.0;
  let _kgDragging = false, _kgLastMX = 0, _kgLastMY = 0;
  let _kgAnimFrame = 0;
  // Cached 3D scene data (rebuilt on layout change, reused on rotation)
  let _kgScene = null;
  // Auto-spin
  let _kgAutoSpin = true, _kgSpinFrame = 0;

  window.switchKGLayout = function(layout) {
    _kgLayout = layout;
    _kgScene = null; // force rebuild
    renderVizFactGraph();
  };

  function renderVizFactGraph() {
    const rawNodes = memStatsData.fact_nodes;
    const rawEdges = memStatsData.fact_edges;
    if (!rawNodes || !rawNodes.length || !rawEdges || !rawEdges.length) { renderEmpty('viz-factgraph', 'no fact triples extracted yet'); return; }

    // K-core filter: keep densely connected core (target 30-200 nodes)
    const kc = _kCoreApply(rawNodes, rawEdges, 'name', 'source', 'target', 30, 200);
    const nodes = kc.nodes;
    const edges = kc.edges;
    if (!nodes.length || !edges.length) { renderEmpty('viz-factgraph', 'no connected core found'); return; }

    // Update info popup
    const kgInfo = document.getElementById('kg-info-popup');
    if (kgInfo) {
      const filtered = rawNodes.length !== nodes.length;
      kgInfo.innerHTML = filtered
        ? '· K-core: <span class="viz-info-live">' + rawNodes.length + ' → ' + nodes.length + '</span> nodes<br>' +
          '· Edges: <span class="viz-info-live">' + rawEdges.length + ' → ' + edges.length + '</span>'
        : '· No filtering (' + nodes.length + ' nodes, ' + edges.length + ' edges)';
    }

    const card = document.getElementById('viz-factgraph').parentElement;
    const W = card.clientWidth - 20, H = Math.max(500, Math.round(W * 0.56));
    const canvas = document.getElementById('viz-factgraph');

    const predColors = {
      'is_a': '#cc66ff', 'uses': '#00ff88', 'depends_on': '#00ff88',
      'deployed_to': '#ff6644', 'configured_with': '#00ccff',
      'located_at': '#ffaa00', 'requested': '#66ccff', 'contains': '#88cc44',
      'works_on': '#66ffcc', 'created': '#ff88cc', 'blocked_by': '#ff4444',
      'caused_by': '#ff6666', 'owns': '#ccaa00', 'modifies': '#44aaff',
      'covers': '#88aaff', 'status': '#888888', 'prefers': '#ffcc44',
      'fixes': '#44ff88', 'scheduled': '#aa88ff', 'posted_to': '#ff8844',
      'sourced_from': '#88ddff', 'last_checked': '#aaaaaa', 'metric': '#ffdd44',
    };

    const maxDeg = Math.max(...nodes.map(n => n.degree), 1);

    // Build adjacency (always needed)
    const nameIndex = {};
    nodes.forEach((n, i) => { nameIndex[n.name] = i; });
    const adj = nodes.map(() => []);
    for (const e of edges) {
      const si = nameIndex[e.source], ti = nameIndex[e.target];
      if (si !== undefined && ti !== undefined) {
        adj[si].push(ti); adj[ti].push(si);
      }
    }

    // ── 3D layout functions ──
    // All layouts produce node3d[]: {name, x, y, z, degree, hub}
    // Coordinates are centered at origin, range roughly [-1, 1]

    function layoutForce3D() {
      const N = nodes.length;
      const pos = nodes.map((n, i) => {
        const phi = Math.acos(1 - 2 * (i + 0.5) / N);
        const theta = Math.PI * (1 + Math.sqrt(5)) * i;
        const r = n.hub ? 0.3 + (1 - n.degree / maxDeg) * 0.2 : 0.5 + Math.random() * 0.3;
        return { x: r * Math.sin(phi) * Math.cos(theta), y: r * Math.sin(phi) * Math.sin(theta), z: r * Math.cos(phi), vx: 0, vy: 0, vz: 0 };
      });
      _forceSimulate(pos, edges, nameIndex, N, _adaptiveIters(N, 200), 1.25, 0.4);
      _normalizePositions(pos);
      return nodes.map((n, i) => ({ name: n.name, x: pos[i].x, y: pos[i].y, z: pos[i].z, degree: n.degree, hub: n.hub }));
    }

    function layoutSpectralForce3D() {
      const N = nodes.length;
      const spectral = layoutSpectral3D();
      const pos = spectral.map(n => ({ x: n.x, y: n.y, z: n.z, vx: 0, vy: 0, vz: 0 }));
      _forceSimulate(pos, edges, nameIndex, N, _adaptiveIters(N, 120), 1.25, 0.3);
      _normalizePositions(pos);
      return nodes.map((n, i) => ({ name: n.name, x: pos[i].x, y: pos[i].y, z: pos[i].z, degree: n.degree, hub: n.hub }));
    }

    function layoutHierarchical3D() {
      // 3D cone tree: root at top, BFS layers as rings descending in Y
      const root = nodes.reduce((best, n) => n.degree > best.degree ? n : best, nodes[0]);
      const visited = new Set([root.name]);
      const layers = [[root]];
      let frontier = [root];
      while (frontier.length > 0 && layers.length < 12) {
        const next = [];
        for (const fn of frontier) {
          const fi = nameIndex[fn.name];
          if (fi === undefined) continue;
          for (const ni of adj[fi]) {
            if (!visited.has(nodes[ni].name)) { visited.add(nodes[ni].name); next.push(nodes[ni]); }
          }
        }
        if (next.length > 0) layers.push(next);
        frontier = next;
      }
      const unvisited = nodes.filter(n => !visited.has(n.name));
      if (unvisited.length) layers.push(unvisited);

      const result = [];
      // Root at top
      result.push({ name: root.name, x: 0, y: 0.85, z: 0, degree: root.degree, hub: root.hub });
      for (let li = 1; li < layers.length; li++) {
        const t = li / (layers.length - 1 || 1);
        const y = 0.85 - t * 1.7; // top to bottom
        const r = t * 0.8; // cone radius grows
        layers[li].forEach((n, i) => {
          const angle = (i / layers[li].length) * Math.PI * 2;
          result.push({ name: n.name, x: r * Math.cos(angle), y: y, z: r * Math.sin(angle), degree: n.degree, hub: n.hub });
        });
      }
      return result;
    }

    function layoutSpectral3D() {
      const N = nodes.length;
      if (N < 4) return layoutForce3D();
      const coords = _spectralLayout(adj, N);
      return nodes.map((n, i) => ({ name: n.name, x: coords[i].x, y: coords[i].y, z: coords[i].z, degree: n.degree, hub: n.hub }));
    }

    // ── Build or reuse 3D scene ──
    const _kgHash = _sceneHash(nodes, edges, 'name');
    if (!_kgScene || _kgScene._layout !== _kgLayout || _kgScene._hash !== _kgHash) {
      let node3d;
      if (_kgLayout === 'hierarchical') node3d = layoutHierarchical3D();
      else if (_kgLayout === 'spectral') node3d = layoutSpectral3D();
      else if (_kgLayout === 'spectral-force') node3d = layoutSpectralForce3D();
      else node3d = layoutForce3D();

      const maxEdgeW = Math.max(...edges.map(e => e.weight || 1), 1);
      _kgScene = { node3d, edges, predColors, maxDeg, maxEdgeW, W, H, _layout: _kgLayout, _hash: _kgHash };
      _kgAutoSpin = true;
    }
    // Update canvas size in case of resize
    _kgScene.W = W; _kgScene.H = H;

    // ── Setup canvas + mouse/touch handlers (only once per canvas element) ──
    const ctx = setupCanvas('viz-factgraph', W, H);
    canvas.style.touchAction = 'none'; // prevent scroll/zoom on touch drag
    canvas.style.userSelect = 'none';  // prevent text selection
    if (!canvas._kg3dBound) {
      canvas._kg3dBound = true;
      canvas.addEventListener('mousedown', function(ev) {
        ev.preventDefault(); // prevent native drag of canvas bitmap
        _kgDragging = true; _kgAutoSpin = false;
        cancelAnimationFrame(_kgSpinFrame);
        _kgLastMX = ev.clientX; _kgLastMY = ev.clientY;
        canvas.style.cursor = 'grabbing';
      });
      // Bind move/up on window so drag continues outside canvas boundary
      window.addEventListener('mousemove', function(ev) {
        if (!_kgDragging) return;
        _kgRotY += (ev.clientX - _kgLastMX) * 0.008;
        _kgRotX += (ev.clientY - _kgLastMY) * 0.008;
        _kgRotX = Math.max(-Math.PI / 2, Math.min(Math.PI / 2, _kgRotX));
        _kgLastMX = ev.clientX; _kgLastMY = ev.clientY;
        cancelAnimationFrame(_kgAnimFrame);
        _kgAnimFrame = requestAnimationFrame(() => kgDraw3D());
      });
      window.addEventListener('mouseup', function() {
        if (!_kgDragging) return;
        _kgDragging = false; canvas.style.cursor = 'grab';
      });
      // Touch support for mobile / trackpad
      canvas.addEventListener('touchstart', function(ev) {
        if (ev.touches.length !== 1) return;
        ev.preventDefault();
        _kgDragging = true; _kgAutoSpin = false;
        cancelAnimationFrame(_kgSpinFrame);
        _kgLastMX = ev.touches[0].clientX; _kgLastMY = ev.touches[0].clientY;
      }, { passive: false });
      window.addEventListener('touchmove', function(ev) {
        if (!_kgDragging || ev.touches.length !== 1) return;
        _kgRotY += (ev.touches[0].clientX - _kgLastMX) * 0.008;
        _kgRotX += (ev.touches[0].clientY - _kgLastMY) * 0.008;
        _kgRotX = Math.max(-Math.PI / 2, Math.min(Math.PI / 2, _kgRotX));
        _kgLastMX = ev.touches[0].clientX; _kgLastMY = ev.touches[0].clientY;
        cancelAnimationFrame(_kgAnimFrame);
        _kgAnimFrame = requestAnimationFrame(() => kgDraw3D());
      }, { passive: true });
      window.addEventListener('touchend', function() { _kgDragging = false; });
      canvas.addEventListener('wheel', function(ev) {
        ev.preventDefault();
        _kgZoom *= ev.deltaY > 0 ? 0.92 : 1.08;
        _kgZoom = Math.max(0.3, Math.min(3, _kgZoom));
        cancelAnimationFrame(_kgAnimFrame);
        _kgAnimFrame = requestAnimationFrame(() => kgDraw3D());
      }, { passive: false });
      canvas.style.cursor = 'grab';
    }

    // ── Start auto-spin + initial draw ──
    cancelAnimationFrame(_kgSpinFrame);
    kgDraw3D();
    if (_kgAutoSpin) kgStartSpin();
  }

  function kgStartSpin() {
    let lastT = 0;
    function spinStep(ts) {
      if (!_kgAutoSpin || _kgDragging) return;
      if (ts - lastT < 33) { _kgSpinFrame = requestAnimationFrame(spinStep); return; }
      lastT = ts;
      _kgRotY += 0.003;
      kgDraw3D();
      _kgSpinFrame = requestAnimationFrame(spinStep);
    }
    _kgSpinFrame = requestAnimationFrame(spinStep);
  }

  function kgDraw3D() {
    if (!_kgScene) return;
    const { node3d, edges, predColors, maxDeg, maxEdgeW, W, H } = _kgScene;
    const canvas = document.getElementById('viz-factgraph');
    const dpr = window.devicePixelRatio || 1;
    const ctx = canvas.getContext('2d');
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0); // reset after setupCanvas scale
    const cx = W / 2, cy = H / 2;
    const PERSP = Math.min(W, H) * 1.8; // perspective focal length
    const SCALE = Math.min(W, H) * 0.7 * _kgZoom; // world-to-screen scale

    // Rotation matrix (Y then X)
    const cosY = Math.cos(_kgRotY), sinY = Math.sin(_kgRotY);
    const cosX = Math.cos(_kgRotX), sinX = Math.sin(_kgRotX);

    function rotate(x, y, z) {
      // Y rotation
      const x1 = x * cosY - z * sinY, z1 = x * sinY + z * cosY;
      // X rotation
      const y1 = y * cosX - z1 * sinX, z2 = y * sinX + z1 * cosX;
      return { x: x1, y: y1, z: z2 };
    }

    function project(x, y, z) {
      const r = rotate(x, y, z);
      const depth = PERSP / (PERSP + r.z * SCALE);
      return { sx: cx + r.x * SCALE * depth, sy: cy + r.y * SCALE * depth, depth, z: r.z };
    }

    // Clear
    ctx.fillStyle = '#0d0d0d'; ctx.fillRect(0, 0, W, H);

    // Project all nodes
    const projected = node3d.map(n => {
      const p = project(n.x, n.y, n.z);
      return { ...n, sx: p.sx, sy: p.sy, depth: p.depth, rz: p.z };
    });

    // Sort back-to-front for painter's algorithm
    projected.sort((a, b) => b.rz - a.rz);
    const projMap = {};
    for (const p of projected) projMap[p.name] = p;

    // ── Draw edges ──
    for (const e of edges) {
      const a = projMap[e.source], b = projMap[e.target];
      if (!a || !b) continue;
      const pred = (e.predicate || '').split(',')[0].trim();
      ctx.strokeStyle = predColors[pred] || '#666666';
      const w = e.weight || 1;
      const wRatio = w / maxEdgeW;
      const avgDepth = (a.depth + b.depth) / 2;
      ctx.globalAlpha = Math.min(0.95, 0.3 + wRatio * 0.65) * Math.min(avgDepth, 1.4);
      ctx.lineWidth = Math.min(6, 1.5 + wRatio * 4.5) * avgDepth;
      ctx.beginPath(); ctx.moveTo(a.sx, a.sy); ctx.lineTo(b.sx, b.sy); ctx.stroke();
      // Predicate label on all edges with a predicate
      if (pred) {
        ctx.globalAlpha = Math.min(0.9, 0.5 + wRatio * 0.4) * Math.min(avgDepth, 1.3);
        ctx.font = 'bold ' + Math.round(Math.max(10, 11 + wRatio * 4) * Math.min(avgDepth, 1.15)) + 'px JetBrains Mono'; ctx.textAlign = 'center';
        ctx.fillStyle = predColors[pred] || '#909090';
        ctx.fillText(pred, (a.sx + b.sx) / 2, (a.sy + b.sy) / 2 - 6);
      }
    }
    ctx.globalAlpha = 1;

    // ── Draw nodes (front-to-back order for labels on top) ──
    projected.sort((a, b) => a.rz - b.rz);
    for (const n of projected) {
      const degRatio = n.degree / maxDeg;
      const baseR = n.hub ? (10 + degRatio * 16) : (5 + degRatio * 8);
      const radius = baseR * n.depth;
      // Glow
      if (n.hub && degRatio > 0.15) {
        ctx.beginPath(); ctx.arc(n.sx, n.sy, radius + 8 * n.depth, 0, Math.PI * 2);
        ctx.fillStyle = '#00ff88'; ctx.globalAlpha = 0.15 * n.depth; ctx.fill();
      }
      ctx.beginPath(); ctx.arc(n.sx, n.sy, Math.max(2.5, radius), 0, Math.PI * 2);
      ctx.fillStyle = n.hub ? '#00ff88' : '#00cc6a';
      ctx.globalAlpha = (n.hub ? 0.95 : 0.7) * Math.min(n.depth, 1.4); ctx.fill();
      ctx.globalAlpha = 1;
      // Labels — all nodes get labels
      {
        const fontSize = Math.round((n.hub ? Math.max(13, Math.min(22, 13 + degRatio * 12)) : Math.max(8, 9 + degRatio * 6)) * Math.min(n.depth, 1.25));
        if (fontSize >= 7) {
          ctx.font = (n.hub ? 'bold ' : '') + fontSize + 'px JetBrains Mono';
          ctx.fillStyle = n.hub ? '#ffffff' : '#c0c0c0';
          ctx.globalAlpha = Math.min(1, (0.6 + degRatio * 0.4) * n.depth);
          ctx.textAlign = 'center';
          ctx.fillText(n.name.slice(0, 22), n.sx, n.sy - radius - 5);
          ctx.globalAlpha = 1;
        }
      }
    }

    // Vignette (drawn before legend so text stays readable)
    _vizVignette(ctx, W, H);

    // ── Legend (left side, stacked vertically) ──
    ctx.font = '12px JetBrains Mono'; ctx.textAlign = 'left';
    const usedPreds = new Set();
    for (const e of edges) { const p = (e.predicate || '').split(',')[0].trim(); if (p) usedPreds.add(p); }
    const legendPreds = [...usedPreds].filter(p => predColors[p]);
    // Background panel
    const lPad = 12, lTop = 10, lLineH = 20;
    const lH = legendPreds.length * lLineH + lLineH + 8;
    ctx.fillStyle = 'rgba(0,0,0,0.55)';
    ctx.fillRect(0, 0, 170, lH + lTop);
    let ly = lTop + 14;
    for (const pred of legendPreds) {
      ctx.fillStyle = predColors[pred] || '#555';
      ctx.fillRect(lPad, ly - 5, 10, 10);
      ctx.fillStyle = '#909090';
      ctx.fillText(pred, lPad + 16, ly + 4);
      ly += lLineH;
    }
    ctx.fillStyle = '#505050'; ctx.font = '11px JetBrains Mono';
    ctx.fillText(node3d.length + ' nodes · ' + edges.length + ' edges', lPad, ly + 4);
  }

  // ── Memory Topology 3D (tags + entities + streams) ──
  let _coocLayout = 'spectral-force';
  let _coocRotX = -0.3, _coocRotY = 0.4;
  let _coocDragging = false, _coocLastMX = 0, _coocLastMY = 0;
  let _coocAnimFrame = 0;
  let _coocScene = null;
  let _coocAutoSpin = true, _coocSpinFrame = 0;
  let _coocZoom = 1.0;

  window.switchCoocLayout = function(layout) {
    _coocLayout = layout;
    _coocScene = null;
    renderVizCooc3D();
  };

  function renderVizCooc3D() {
    const tagNodes = memStatsData.tag_freq || [];
    const tagEdges = memStatsData.tag_edges || [];
    const entNodes = memStatsData.entity_freq || [];
    const entEdges = memStatsData.entity_edges || [];
    if (!tagNodes.length && !entNodes.length) { renderEmpty('viz-cooc3d', 'no co-occurrence data yet'); return; }

    const card = document.getElementById('viz-cooc3d').parentElement;
    const W = card.clientWidth - 20, H = Math.max(500, Math.round(W * 0.56));
    const canvas = document.getElementById('viz-cooc3d');

    // Detect names appearing as both tag and entity — merge into "both" nodes
    const tagSet = new Set(tagNodes.map(n => n.tag));
    const entSet = new Set(entNodes.map(n => n.entity));
    const bothSet = new Set();
    for (const name of tagSet) { if (entSet.has(name)) bothSet.add(name); }

    // Canonical key for a name: merged if in bothSet, otherwise prefixed
    const ckey = (prefix, name) => bothSet.has(name) ? 'b:' + name : prefix + name;

    const nodes = [];
    const nameIndex = {};
    const tagCountMap = {}; for (const n of tagNodes) tagCountMap[n.tag] = n.count;
    const entCountMap = {}; for (const n of entNodes) entCountMap[n.entity] = n.count;

    // Minimum frequency: low-count nodes are noise
    const MIN_FREQ = 3;

    // Add "both" nodes first (merged count)
    for (const name of bothSet) {
      const merged = (tagCountMap[name] || 0) + (entCountMap[name] || 0);
      if (merged < MIN_FREQ) continue;
      const key = 'b:' + name;
      nameIndex[key] = nodes.length;
      nodes.push({ key, name, type: 'both', count: merged });
    }
    // Tag-only nodes
    for (const n of tagNodes) {
      if (bothSet.has(n.tag) || n.count < MIN_FREQ) continue;
      const key = 't:' + n.tag;
      nameIndex[key] = nodes.length;
      nodes.push({ key, name: n.tag, type: 'tag', count: n.count });
    }
    // Entity-only nodes
    for (const n of entNodes) {
      if (bothSet.has(n.entity) || n.count < MIN_FREQ) continue;
      const key = 'e:' + n.entity;
      nameIndex[key] = nodes.length;
      nodes.push({ key, name: n.entity, type: 'entity', count: n.count });
    }

    // Stream nodes — extract bipartite stream→entity from stream_entity_edges
    const seRawEdges = memStatsData.stream_entity_edges || [];
    const streamEntFreq = {};  // { entity: { stream: weight } }
    for (const e of seRawEdges) {
      if (!e.entity) continue;
      if (!streamEntFreq[e.entity]) streamEntFreq[e.entity] = {};
      streamEntFreq[e.entity][e.source] = (streamEntFreq[e.entity][e.source] || 0) + e.weight;
      streamEntFreq[e.entity][e.target] = (streamEntFreq[e.entity][e.target] || 0) + e.weight;
    }
    // Only add streams that connect to entities already in the graph
    const entKeysInGraph = new Set(nodes.filter(n => n.type === 'entity' || n.type === 'both').map(n => n.name));
    const streamWeights = {};
    for (const [ent, smap] of Object.entries(streamEntFreq)) {
      if (!entKeysInGraph.has(ent)) continue;
      for (const [stream, w] of Object.entries(smap)) {
        streamWeights[stream] = (streamWeights[stream] || 0) + w;
      }
    }
    // All streams by total weight
    const topStreams = Object.entries(streamWeights)
      .sort((a, b) => b[1] - a[1]);
    const streamSet = new Set(topStreams.map(s => s[0]));
    for (const [stream, w] of topStreams) {
      const key = 's:' + stream;
      nameIndex[key] = nodes.length;
      nodes.push({ key, name: stream, type: 'stream', count: w });
    }

    // Unified edges — remap through ckey so merged nodes connect properly
    const crossEdges = memStatsData.tag_entity_edges || [];
    const edges = [];
    for (const e of tagEdges) {
      if (!tagSet.has(e.source) || !tagSet.has(e.target)) continue;
      const sk = ckey('t:', e.source), tk = ckey('t:', e.target);
      if (sk === tk) continue; // self-loop from merge
      edges.push({ source: sk, target: tk, weight: e.weight, etype: 'tt' });
    }
    for (const e of entEdges) {
      if (!entSet.has(e.source) || !entSet.has(e.target)) continue;
      const sk = ckey('e:', e.source), tk = ckey('e:', e.target);
      if (sk === tk) continue;
      edges.push({ source: sk, target: tk, weight: e.weight, etype: 'ee' });
    }
    for (const e of crossEdges) {
      // API keys are "t:name" / "e:name" — remap through ckey
      const sName = e.source.slice(2), tName = e.target.slice(2);
      const sk = ckey(e.source.slice(0, 2), sName), tk = ckey(e.target.slice(0, 2), tName);
      if (sk === tk) continue; // both sides merged to same node
      if (nameIndex[sk] === undefined || nameIndex[tk] === undefined) continue;
      edges.push({ source: sk, target: tk, weight: e.weight, etype: 'te' });
    }
    // Stream → entity bipartite edges
    for (const [ent, smap] of Object.entries(streamEntFreq)) {
      const entKey = entKeysInGraph.has(ent) ? (bothSet.has(ent) ? 'b:' + ent : 'e:' + ent) : null;
      if (!entKey || nameIndex[entKey] === undefined) continue;
      for (const [stream, w] of Object.entries(smap)) {
        if (!streamSet.has(stream)) continue;
        const sKey = 's:' + stream;
        if (nameIndex[sKey] === undefined) continue;
        edges.push({ source: sKey, target: entKey, weight: w, etype: 'se' });
      }
    }
    // Deduplicate edges between same pair (can happen after merge)
    const edgeMap = {};
    for (const e of edges) {
      const pair = e.source < e.target ? e.source + '|' + e.target : e.target + '|' + e.source;
      if (!edgeMap[pair]) { edgeMap[pair] = { ...e }; }
      else { edgeMap[pair].weight += e.weight; if (e.etype === 'te' || e.etype === 'se') edgeMap[pair].etype = e.etype; }
    }
    edges.length = 0;
    for (const e of Object.values(edgeMap)) edges.push(e);

    // ── Topology filtering pipeline ──
    const _rawNodeCount = nodes.length, _rawEdgeCount = edges.length;

    // 1. NPMI: remove frequency-biased co-occurrence edges
    const totalEntries = (memStatsData.totals && memStatsData.totals.total) || 1;
    const nodeCounts = {};
    for (const n of nodes) nodeCounts[n.key] = n.count;
    const npmiEdges = _npmiFilter(edges, nodeCounts, totalEntries, 'source', 'target', 0.1);
    edges.length = 0;
    for (const e of npmiEdges) edges.push(e);
    const _postNpmiEdges = edges.length;

    // 2. BFS neighborhood: start from highest-degree hub, keep only nodes within 2 hops
    let _bfsHub = '?';
    {
      const BFS_DEPTH = 2;
      // Build adjacency from surviving edges
      const bfsAdj = {};
      for (const n of nodes) bfsAdj[n.key] = [];
      for (const e of edges) {
        if (bfsAdj[e.source]) bfsAdj[e.source].push(e.target);
        if (bfsAdj[e.target]) bfsAdj[e.target].push(e.source);
      }
      // Find hub: node with most edges
      const degMap = {};
      for (const e of edges) {
        degMap[e.source] = (degMap[e.source] || 0) + 1;
        degMap[e.target] = (degMap[e.target] || 0) + 1;
      }
      let hub = nodes[0] ? nodes[0].key : null;
      let hubDeg = 0;
      for (const [k, d] of Object.entries(degMap)) { if (d > hubDeg) { hubDeg = d; hub = k; } }
      if (!hub) { renderEmpty('viz-cooc3d', 'No connected nodes'); return; }
      _bfsHub = hub.replace(/^[a-z]:/, '');

      // BFS from hub
      const dist = {}; dist[hub] = 0;
      let frontier = [hub];
      for (let depth = 0; depth < BFS_DEPTH; depth++) {
        const next = [];
        for (const nk of frontier) {
          for (const nb of (bfsAdj[nk] || [])) {
            if (dist[nb] === undefined) { dist[nb] = depth + 1; next.push(nb); }
          }
        }
        frontier = next;
      }
      const keepSet = new Set(Object.keys(dist));
      const kept = nodes.filter(n => keepSet.has(n.key));
      nodes.length = 0;
      for (const n of kept) nodes.push(n);
      const keptEdges = edges.filter(e => keepSet.has(e.source) && keepSet.has(e.target));
      edges.length = 0;
      for (const e of keptEdges) edges.push(e);
      for (const key of Object.keys(nameIndex)) delete nameIndex[key];
      nodes.forEach((n, i) => { nameIndex[n.key] = i; });
    }

    // Update info popup
    const coocInfo = document.getElementById('cooc-info-popup');
    if (coocInfo) {
      coocInfo.innerHTML =
        '· Frequency &ge; <span class="viz-info-live">3</span><br>' +
        '· Co-occurrence &ge; <span class="viz-info-live">2–3</span><br>' +
        '· NPMI &gt; <span class="viz-info-live">0.1</span>: ' + _rawEdgeCount + ' → <span class="viz-info-live">' + _postNpmiEdges + '</span> edges<br>' +
        '· BFS 2-hop from "<b>' + esc(_bfsHub) + '</b>": ' + _rawNodeCount + ' → <span class="viz-info-live">' + nodes.length + '</span> nodes';
    }

    const N = nodes.length;
    if (N < 2) { renderEmpty('viz-cooc3d', 'too few nodes'); return; }

    // Build adjacency
    const adj = nodes.map(() => []);
    const degrees = {};
    for (const e of edges) {
      const si = nameIndex[e.source], ti = nameIndex[e.target];
      if (si !== undefined && ti !== undefined) {
        adj[si].push(ti); adj[ti].push(si);
      }
      degrees[e.source] = (degrees[e.source] || 0) + e.weight;
      degrees[e.target] = (degrees[e.target] || 0) + e.weight;
    }
    const maxDeg = Math.max(...nodes.map(n => degrees[n.key] || 0), 1);
    const maxCount = Math.max(...nodes.map(n => n.count), 1);

    function layoutForce3D() {
      const pos = nodes.map((n, i) => {
        const phi = Math.acos(1 - 2 * (i + 0.5) / N);
        const theta = Math.PI * (1 + Math.sqrt(5)) * i;
        const r = 0.4 + Math.random() * 0.3;
        return { x: r * Math.sin(phi) * Math.cos(theta), y: r * Math.sin(phi) * Math.sin(theta), z: r * Math.cos(phi), vx: 0, vy: 0, vz: 0 };
      });
      _forceSimulate(pos, edges, nameIndex, N, _adaptiveIters(N, 180), 1.22, 0.4);
      _normalizePositions(pos);
      return nodes.map((n, i) => ({ ...n, x: pos[i].x, y: pos[i].y, z: pos[i].z, deg: degrees[n.key] || 0 }));
    }

    function layoutSpectral3D() {
      if (N < 4) return layoutForce3D();
      const coords = _spectralLayout(adj, N);
      return nodes.map((n, i) => ({ ...n, x: coords[i].x, y: coords[i].y, z: coords[i].z, deg: degrees[n.key] || 0 }));
    }

    function layoutSpectralForce3D() {
      const spectral = layoutSpectral3D();
      const pos = spectral.map(n => ({ x: n.x, y: n.y, z: n.z, vx: 0, vy: 0, vz: 0 }));
      _forceSimulate(pos, edges, nameIndex, N, _adaptiveIters(N, 100), 1.3, 0.3);
      _normalizePositions(pos);
      return nodes.map((n, i) => ({ ...n, x: pos[i].x, y: pos[i].y, z: pos[i].z, deg: degrees[n.key] || 0 }));
    }

    function layoutHierarchical3D() {
      // Cone tree: highest-degree node at top, BFS layers as rings
      const sorted = [...nodes].sort((a, b) => (degrees[b.key] || 0) - (degrees[a.key] || 0));
      const root = sorted[0];
      const visited = new Set([root.key]);
      const layers = [[root]];
      let frontier = [root];
      while (frontier.length > 0 && layers.length < 12) {
        const next = [];
        for (const fn of frontier) {
          const fi = nameIndex[fn.key];
          if (fi === undefined) continue;
          for (const ni of adj[fi]) {
            if (!visited.has(nodes[ni].key)) { visited.add(nodes[ni].key); next.push(nodes[ni]); }
          }
        }
        if (next.length > 0) layers.push(next);
        frontier = next;
      }
      const unvisited = nodes.filter(n => !visited.has(n.key));
      if (unvisited.length) layers.push(unvisited);
      const result = [];
      result.push({ ...root, x: 0, y: 0.85, z: 0, deg: degrees[root.key] || 0 });
      for (let li = 1; li < layers.length; li++) {
        const t = li / (layers.length - 1 || 1);
        const y = 0.85 - t * 1.7;
        const r = t * 0.8;
        layers[li].forEach((n, i) => {
          const angle = (i / layers[li].length) * Math.PI * 2;
          result.push({ ...n, x: r * Math.cos(angle), y: y, z: r * Math.sin(angle), deg: degrees[n.key] || 0 });
        });
      }
      return result;
    }

    // Build or reuse scene
    const _coocHash = _sceneHash(nodes, edges, 'key');
    if (!_coocScene || _coocScene._layout !== _coocLayout || _coocScene._hash !== _coocHash) {
      let node3d;
      if (_coocLayout === 'spectral') node3d = layoutSpectral3D();
      else if (_coocLayout === 'spectral-force') node3d = layoutSpectralForce3D();
      else if (_coocLayout === 'hierarchical') node3d = layoutHierarchical3D();
      else node3d = layoutForce3D();
      const maxEdgeW = Math.max(...edges.map(e => e.weight || 1), 1);
      _coocScene = { node3d, edges, maxDeg, maxCount, maxEdgeW, W, H, _layout: _coocLayout, _hash: _coocHash };
      _coocAutoSpin = true;
    }
    _coocScene.W = W; _coocScene.H = H;

    const ctx = setupCanvas('viz-cooc3d', W, H);
    canvas.style.touchAction = 'none';
    canvas.style.userSelect = 'none';
    if (!canvas._cooc3dBound) {
      canvas._cooc3dBound = true;
      canvas.addEventListener('mousedown', function(ev) {
        ev.preventDefault();
        _coocDragging = true; _coocAutoSpin = false;
        cancelAnimationFrame(_coocSpinFrame);
        _coocLastMX = ev.clientX; _coocLastMY = ev.clientY;
        canvas.style.cursor = 'grabbing';
      });
      window.addEventListener('mousemove', function(ev) {
        if (!_coocDragging) return;
        _coocRotY += (ev.clientX - _coocLastMX) * 0.008;
        _coocRotX += (ev.clientY - _coocLastMY) * 0.008;
        _coocRotX = Math.max(-Math.PI / 2, Math.min(Math.PI / 2, _coocRotX));
        _coocLastMX = ev.clientX; _coocLastMY = ev.clientY;
        cancelAnimationFrame(_coocAnimFrame);
        _coocAnimFrame = requestAnimationFrame(() => coocDraw3D());
      });
      window.addEventListener('mouseup', function() {
        if (!_coocDragging) return;
        _coocDragging = false; canvas.style.cursor = 'grab';
      });
      canvas.addEventListener('touchstart', function(ev) {
        if (ev.touches.length !== 1) return;
        ev.preventDefault();
        _coocDragging = true; _coocAutoSpin = false;
        cancelAnimationFrame(_coocSpinFrame);
        _coocLastMX = ev.touches[0].clientX; _coocLastMY = ev.touches[0].clientY;
      }, { passive: false });
      window.addEventListener('touchmove', function(ev) {
        if (!_coocDragging || ev.touches.length !== 1) return;
        _coocRotY += (ev.touches[0].clientX - _coocLastMX) * 0.008;
        _coocRotX += (ev.touches[0].clientY - _coocLastMY) * 0.008;
        _coocRotX = Math.max(-Math.PI / 2, Math.min(Math.PI / 2, _coocRotX));
        _coocLastMX = ev.touches[0].clientX; _coocLastMY = ev.touches[0].clientY;
        cancelAnimationFrame(_coocAnimFrame);
        _coocAnimFrame = requestAnimationFrame(() => coocDraw3D());
      }, { passive: true });
      window.addEventListener('touchend', function() { _coocDragging = false; });
      canvas.addEventListener('wheel', function(ev) {
        ev.preventDefault();
        _coocZoom *= ev.deltaY > 0 ? 0.92 : 1.08;
        _coocZoom = Math.max(0.3, Math.min(3, _coocZoom));
        cancelAnimationFrame(_coocAnimFrame);
        _coocAnimFrame = requestAnimationFrame(() => coocDraw3D());
      }, { passive: false });
      canvas.style.cursor = 'grab';
    }

    cancelAnimationFrame(_coocSpinFrame);
    coocDraw3D();
    if (_coocAutoSpin) coocStartSpin();
  }

  function coocStartSpin() {
    let lastT = 0;
    function spinStep(ts) {
      if (!_coocAutoSpin || _coocDragging) return;
      if (ts - lastT < 33) { _coocSpinFrame = requestAnimationFrame(spinStep); return; }
      lastT = ts;
      _coocRotY += 0.003;
      coocDraw3D();
      _coocSpinFrame = requestAnimationFrame(spinStep);
    }
    _coocSpinFrame = requestAnimationFrame(spinStep);
  }

  function coocDraw3D() {
    if (!_coocScene) return;
    const { node3d, edges, maxDeg, maxCount, maxEdgeW, W, H } = _coocScene;
    const canvas = document.getElementById('viz-cooc3d');
    const dpr = window.devicePixelRatio || 1;
    const ctx = canvas.getContext('2d');
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    const cx = W / 2, cy = H / 2;
    const PERSP = Math.min(W, H) * 1.8;
    const SCALE = Math.min(W, H) * 0.7 * _coocZoom;

    const cosY = Math.cos(_coocRotY), sinY = Math.sin(_coocRotY);
    const cosX = Math.cos(_coocRotX), sinX = Math.sin(_coocRotX);

    function project(x, y, z) {
      const x1 = x * cosY - z * sinY, z1 = x * sinY + z * cosY;
      const y1 = y * cosX - z1 * sinX, z2 = y * sinX + z1 * cosX;
      const depth = PERSP / (PERSP + z2 * SCALE);
      return { sx: cx + x1 * SCALE * depth, sy: cy + y1 * SCALE * depth, depth, z: z2 };
    }

    ctx.fillStyle = '#0d0d0d'; ctx.fillRect(0, 0, W, H);

    const tPal = _VIZ_PALETTES.green, ePal = _VIZ_PALETTES.gold, xPal = _VIZ_PALETTES.rose, sPal = _VIZ_PALETTES.teal;

    const projected = node3d.map(n => {
      const p = project(n.x, n.y, n.z);
      return { ...n, sx: p.sx, sy: p.sy, depth: p.depth, rz: p.z };
    });

    // Sort back-to-front
    projected.sort((a, b) => b.rz - a.rz);
    const projMap = {};
    for (const p of projected) projMap[p.key] = p;

    // Edges — colored by relationship type
    for (const e of edges) {
      const a = projMap[e.source], b = projMap[e.target];
      if (!a || !b) continue;
      const wRatio = (e.weight || 1) / maxEdgeW;
      const avgDepth = (a.depth + b.depth) / 2;
      const pal = e.etype === 'tt' ? tPal : e.etype === 'ee' ? ePal : e.etype === 'se' ? sPal : xPal;
      const t = ((a.deg || 0) + (b.deg || 0)) / 2 / maxDeg;
      ctx.strokeStyle = _vizLerpRGBA(pal, 0.3 + t * 0.5, Math.min(0.8, 0.15 + wRatio * 0.6) * Math.min(avgDepth, 1.3));
      ctx.lineWidth = Math.min(5, 0.8 + wRatio * 4) * avgDepth;
      ctx.beginPath(); ctx.moveTo(a.sx, a.sy); ctx.lineTo(b.sx, b.sy); ctx.stroke();
    }
    ctx.globalAlpha = 1;

    // Nodes front-to-back
    projected.sort((a, b) => a.rz - b.rz);
    for (const n of projected) {
      const degRatio = (n.deg || 0) / maxDeg;
      const countRatio = n.count / maxCount;
      const baseR = (n.type === 'stream' ? 7 : 5) + countRatio * 10 + degRatio * 4;
      const radius = baseR * n.depth;
      const pal = n.type === 'tag' ? tPal : n.type === 'entity' ? ePal : n.type === 'stream' ? sPal : xPal;
      const t = 0.3 + degRatio * 0.6;

      // Bloom for high-degree
      if (degRatio > 0.25) {
        ctx.beginPath(); ctx.arc(n.sx, n.sy, radius + 7 * n.depth, 0, Math.PI * 2);
        ctx.fillStyle = _vizLerpRGBA(pal, t, 0.12 * n.depth); ctx.fill();
        ctx.beginPath(); ctx.arc(n.sx, n.sy, radius + 12 * n.depth, 0, Math.PI * 2);
        ctx.fillStyle = _vizLerpRGBA(pal, t, 0.04 * n.depth); ctx.fill();
      }
      ctx.beginPath(); ctx.arc(n.sx, n.sy, Math.max(2.5, radius), 0, Math.PI * 2);
      ctx.fillStyle = _vizLerpColor(pal, t);
      ctx.globalAlpha = (0.7 + degRatio * 0.25) * Math.min(n.depth, 1.4); ctx.fill();
      ctx.globalAlpha = 1;

      // Labels — show on ALL nodes (same approach as knowledge graph)
      {
        const fontSize = Math.round(Math.max(8, 9 + degRatio * 8 + countRatio * 3) * Math.min(n.depth, 1.2));
        if (fontSize >= 7) {
          ctx.font = (degRatio > 0.3 || n.type === 'both' || n.type === 'stream' ? 'bold ' : '') + fontSize + 'px JetBrains Mono';
          ctx.fillStyle = n.type === 'tag' ? '#a0ffb8' : n.type === 'entity' ? '#ffe0a0' : n.type === 'stream' ? '#a0e0e0' : '#ffc0d8';
          ctx.globalAlpha = Math.min(1, (0.6 + degRatio * 0.4) * n.depth);
          ctx.textAlign = 'center';
          ctx.fillText(n.name.slice(0, 20), n.sx, n.sy - radius - 4);
          ctx.globalAlpha = 1;
        }
      }
    }

    _vizVignette(ctx, W, H);

    // Legend (left side, stacked vertically)
    const cLegend = [
      [tPal, 'tags'], [ePal, 'entities'], [xPal, 'both'], [sPal, 'streams']
    ];
    const cPad = 12, cTop = 10, cLineH = 22;
    const cH = cLegend.length * cLineH + cLineH + 8;
    ctx.fillStyle = 'rgba(0,0,0,0.55)';
    ctx.fillRect(0, 0, 140, cH + cTop);
    let cly = cTop + 14;
    ctx.font = '12px JetBrains Mono'; ctx.textAlign = 'left';
    for (const [pal, label] of cLegend) {
      ctx.fillStyle = _vizLerpColor(pal, 0.6);
      ctx.beginPath(); ctx.arc(cPad + 5, cly, 6, 0, Math.PI * 2); ctx.fill();
      ctx.fillStyle = '#909090';
      ctx.fillText(label, cPad + 17, cly + 4);
      cly += cLineH;
    }
    ctx.fillStyle = '#505050'; ctx.font = '11px JetBrains Mono';
    ctx.fillText(node3d.length + ' nodes · ' + edges.length + ' edges', cPad, cly + 4);
  }

  // ── Extracted Dimensions Reference ──
  function _dimPillClick(name) {
    // Click-to-filter: populate search, switch to entries, trigger search
    const searchInput = document.getElementById('mem-search');
    searchInput.value = name;
    searchMemory(name);
  }

  function renderVizDimensions() {
    const el = document.getElementById('viz-dimensions');
    if (!el || !memStatsData) return;

    const CANONICAL_PREDS = [
      'is_a','uses','configured_with','located_at','deployed_to','contains',
      'created','owns','works_on','requested','status','blocked_by','caused_by',
      'modifies','covers','prefers','scheduled','posted_to','sourced_from',
      'last_checked','metric','fixes','depends_on',
    ];
    const canonSet = new Set(CANONICAL_PREDS);

    // Categories (explicit enum)
    const cats = ['fact','episode','preference','procedure','reference'];
    const catCounts = (memStatsData.totals && memStatsData.totals.categories) || {};

    // Predicates — all canonical, with counts from KG edges
    const kgEdges = memStatsData.fact_edges || [];
    const predCounts = {};
    for (const e of kgEdges) {
      const p = (e.predicate || '').split(',')[0].trim();
      if (p) predCounts[p] = (predCounts[p] || 0) + 1;
    }
    const canonPreds = CANONICAL_PREDS.map(p => ({ predicate: p, count: predCounts[p] || 0 }))
      .sort((a, b) => b.count - a.count);

    const entities = memStatsData.entity_freq || [];
    const tags = memStatsData.tag_freq || [];
    const streams = memStatsData.stream_dist || [];

    const MAX_ROWS = 2; // collapse after 2 rows of pills

    function dimPills(items) {
      return items.map(item => {
        const name = typeof item === 'string' ? item : item.name;
        const count = typeof item === 'string' ? null : item.count;
        return '<span class="dim-pill" data-dim-name="' + esc(name) + '">' + esc(name) + (count != null ? '<span class="dim-cnt">' + count + '</span>' : '') + '</span>';
      }).join('');
    }

    function dimSection(title, items, collapsible) {
      const sectionId = 'dim-' + title.replace(/[^a-zA-Z0-9]/g, '').toLowerCase();
      // Render all pills; dynamic row-based collapse happens after DOM insertion
      return '<div class="dim-section" data-dim-collapsible="' + (collapsible ? '1' : '') + '">' +
             '<div class="dim-header">' + title +
             ' <span class="dim-total">' + items.length + '</span>' +
             '</div><div class="dim-pills" id="' + sectionId + '-pills">' + dimPills(items) + '</div></div>';
    }

    // Categories + Importance on one combined row
    const catItems = cats.map(c => ({ name: c, count: catCounts[c] || 0 }));
    const impItems = [1,2,3,4,5].map(i => ({ name: String(i), count: null }));
    let html = '<div class="dim-section"><div class="dim-header">Categories <span class="dim-total">' + catItems.length + '</span></div>' +
               '<div class="dim-pills">' + dimPills(catItems) + '</div>' +
               '<div class="dim-header" style="margin-top:10px">Importance <span class="dim-total">' + impItems.length + '</span></div>' +
               '<div class="dim-pills">' + dimPills(impItems) + '</div></div>';

    const predItems = canonPreds.map(p => ({ name: p.predicate, count: p.count }));
    if (predItems.length) html += dimSection('Predicates', predItems, true);
    html += dimSection('Entities', entities.map(e => ({ name: e.entity, count: e.count })), true);
    html += dimSection('Tags', tags.map(t => ({ name: t.tag, count: t.count })), true);
    html += dimSection('Streams', streams.map(s => ({ name: s.stream, count: s.count })), true);
    el.innerHTML = html;

    // Bind click-to-filter on all pills
    for (const pill of el.querySelectorAll('.dim-pill[data-dim-name]')) {
      pill.addEventListener('click', () => _dimPillClick(pill.dataset.dimName));
    }

    // Dynamic row-based collapse: measure pill positions, hide after MAX_ROWS rows
    for (const section of el.querySelectorAll('.dim-section[data-dim-collapsible="1"]')) {
      const pillsContainer = section.querySelector('.dim-pills');
      const pills = [...pillsContainer.querySelectorAll('.dim-pill')];
      if (pills.length < 2) continue;

      // Find row breaks by comparing offsetTop
      let rowCount = 1, prevTop = pills[0].offsetTop, cutIdx = -1;
      for (let i = 1; i < pills.length; i++) {
        if (pills[i].offsetTop > prevTop) {
          rowCount++;
          prevTop = pills[i].offsetTop;
          if (rowCount > MAX_ROWS) { cutIdx = i; break; }
        }
      }
      if (cutIdx < 0) continue; // fits in MAX_ROWS, no collapse needed

      // Wrap overflow pills in a hidden span
      const hidden = document.createElement('span');
      hidden.className = 'dim-pills-hidden';
      hidden.style.display = 'none';
      while (cutIdx < pills.length) {
        hidden.appendChild(pills[cutIdx]);
        cutIdx++;
      }
      pillsContainer.appendChild(hidden);

      // Add toggle to header
      const header = section.querySelector('.dim-header');
      const toggle = document.createElement('span');
      toggle.className = 'dim-show-toggle';
      toggle.textContent = 'show all ▸';
      // Insert before the count
      const total = header.querySelector('.dim-total');
      header.insertBefore(toggle, total);

      toggle.addEventListener('click', () => {
        const showing = hidden.style.display === 'contents';
        hidden.style.display = showing ? 'none' : 'contents';
        toggle.textContent = showing ? 'show all ▸' : 'show less ◂';
      });
    }
  }

  // ── Init ──
  const _initMemory = location.hash === '#memory';
  showBrainView();
  // Fetch everything on first load
  Promise.all([fetchSessions(), fetchHistory(), fetchScheduled(), fetchHealth()]).then(async () => {
    await autoSelect();
    renderSidebar();
    renderHealthSummary();
    if (_initMemory) {
      // Restore memory view from URL hash (default tab is viz)
      showMemoryView();
      fetchMemoryStats();
      pollMemory().then(() => { updateMemoryUserFilter(); });
      memoryPollTimer = setInterval(() => { pollMemory().then(updateMemoryUserFilter); }, 30000);
    } else if (selectedType === 'history') {
      showTimelineView();
      const hid = parseInt((selectedKey || '').split(':')[1]);
      if (!isNaN(hid)) renderHistoryDetail(hid);
    } else if (selectedType === 'scheduled' || selectedType === 'sched-new') {
      showTimelineView();
    } else if (selectedKey) {
      showTimelineView();
      fetchDetail();
    } else {
      showBrainView();
      rebuildBrainFrames();
    }
  });
  fetchChatData();

  // ── Visibility-aware polling with setTimeout chains (no overlap) ──
  let _pollFastTimer = null, _pollSlowTimer = null;

  async function pollFastLoop() {
    if (document.hidden) return;
    try { await pollFast(); } catch(e) { console.warn('pollFast error', e); }
    if (!document.hidden) _pollFastTimer = setTimeout(pollFastLoop, POLL_FAST_MS);
  }
  async function pollSlowLoop() {
    if (document.hidden) return;
    try { await pollSlow(); } catch(e) { console.warn('pollSlow error', e); }
    if (!document.hidden) _pollSlowTimer = setTimeout(pollSlowLoop, POLL_SLOW_MS);
  }

  function startPolling() {
    if (!_pollFastTimer) _pollFastTimer = setTimeout(pollFastLoop, POLL_FAST_MS);
    if (!_pollSlowTimer) _pollSlowTimer = setTimeout(pollSlowLoop, POLL_SLOW_MS);
  }
  function stopPolling() {
    clearTimeout(_pollFastTimer); _pollFastTimer = null;
    clearTimeout(_pollSlowTimer); _pollSlowTimer = null;
  }

  document.addEventListener('visibilitychange', () => {
    if (document.hidden) {
      stopPolling();
    } else {
      // Immediate refresh on tab focus, then resume loops after settling
      Promise.all([fetchSessions(), fetchHealth(), fetchHistory(), fetchScheduled()])
        .then(() => { renderSidebar(); renderHealthSummary(); if (!document.hidden) startPolling(); });
    }
  });

  startPolling();
})();
