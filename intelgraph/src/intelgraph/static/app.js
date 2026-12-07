'use strict';
/* intelgraph map: graph state, drawing, filters, search and highlight modes. Panel rendering is in panel.js. */
const IG = window.IG = window.IG || {};
const $ = (s) => document.querySelector(s);
const nid = (x) => (typeof x === 'object' ? x.id : x);
const store = {
  get(k, d) { try { const v = localStorage.getItem('ig.' + k); return v == null ? d : JSON.parse(v); } catch { return d; } },
  set(k, v) { try { localStorage.setItem('ig.' + k, JSON.stringify(v)); } catch { /* private mode */ } },
};

// Type -> shape + colour. Only code / Jira / Confluence get hues; everything else is neutral.
const KINDS = {
  repo:    { label: 'Repository', shape: 'circle', color: 'neutral', on: true },
  feature: { label: 'Feature', legend: 'Feature (from Jira epic)', shape: 'hex', color: 'neutral', on: true },
  draft:   { label: 'Feature (draft, from code)', shape: 'hex-hollow', color: 'neutral', legendOnly: true },
  file:    { label: 'Code file', shape: 'circle', color: 'code', on: true },
  test:    { label: 'Test file', shape: 'circle-hollow', color: 'code', on: false },
  doc:     { label: 'Doc / config file', shape: 'circle', color: 'dim', on: true },
  symbol:  { label: 'Function / class', shape: 'dot', color: 'code', on: true },
  note:    { label: 'Comment / docstring', shape: 'dot', color: 'dim', on: true },
  jira:    { label: 'Jira issue', shape: 'square', color: 'jira', on: true },
  page:    { label: 'Confluence page', shape: 'diamond', color: 'conf', on: true },
  commit:  { label: 'Commit', shape: 'dot', color: 'dim', on: false },
  library: { label: 'External library', shape: 'triangle', color: 'dim', on: false },
  pr:      { label: 'Pull request', shape: 'triangle', color: 'neutral', on: false },
  change:  { label: 'Gerrit change', shape: 'triangle', color: 'neutral', on: false },
  review:  { label: 'Review comment', shape: 'dot', color: 'neutral', on: false },
  build:   { label: 'CI build', shape: 'square', color: 'dim', on: false },
  message: { label: 'Chat message', shape: 'dot', color: 'neutral', on: false },
  deploy:  { label: 'Databricks job / endpoint / app', shape: 'square', color: 'neutral', on: true },
};
const STRUCTURAL = new Set(['has_feature', 'in_repo', 'implemented_by', 'anchored_to', 'specified_by', 'child_of', 'contains']);

IG.repo = new URLSearchParams(location.search).get('repo') || '';  // set: this window shows one repository's graph
const S = IG.state = {
  all: { nodes: [], links: [] }, byId: new Map(), counts: {}, folded: 0,
  kindOn: Object.assign(Object.fromEntries(Object.entries(KINDS).map(([k, v]) => [k, !!v.on])), store.get('kindOn', {})),
  repoOn: {}, tab: '', tabIds: null, crossOnly: false, expanded: new Map(),
  hover: null, selected: null, local: 0, impact: null, impactSrc: null, path: null, pickPath: null,
  hiNodes: new Set(), hiLinks: new Set(), adj: new Map(), visible: { nodes: [], links: [] },
  labelK: 2, sizeK: 1, C: {},
};

function readColors() {
  const cs = getComputedStyle(document.documentElement);
  for (const k of ['bg', 'text', 'text-2', 'muted', 'code', 'jira', 'conf', 'node-neutral', 'node-dim', 'edge', 'edge-cross',
                   'edge-faint', 'edge-strong', 'impact', 'focus']) S.C[k] = cs.getPropertyValue('--' + k).trim();
}
const colorOf = (n) => ({ code: S.C.code, jira: S.C.jira, conf: S.C.conf, neutral: S.C['node-neutral'], dim: S.C['node-dim'] })[KINDS[n.kind]?.color || 'dim'];

function radius(n) {
  const d = Math.sqrt(n.deg || 1);
  const r = { repo: 10, feature: Math.min(5 + d * 0.6, 12), file: Math.min(2.2 + d * 0.45, 7), test: Math.min(2 + d * 0.4, 6),
    doc: Math.min(1.8 + d * 0.3, 5), jira: 3.4, page: 3.6, symbol: 1.7, note: 1.3, commit: 1.4, library: 2.2, pr: 3, change: 3, review: 1.6, build: 2.6, message: 1.8 }[n.kind] || 2;
  return r * S.sizeK;
}

// ------------------------------------------------------------------ drawing
function drawShape(ctx, shape, x, y, r, color, bg) {
  ctx.beginPath();
  const poly = (k, rot) => { for (let i = 0; i < k; i++) { const a = rot + (i * 2 * Math.PI) / k; ctx[i ? 'lineTo' : 'moveTo'](x + r * Math.cos(a), y + r * Math.sin(a)); } ctx.closePath(); };
  if (shape === 'square') ctx.rect(x - r * 0.85, y - r * 0.85, r * 1.7, r * 1.7);
  else if (shape === 'diamond') poly(4, 0);
  else if (shape.startsWith('hex')) poly(6, Math.PI / 6);
  else if (shape === 'triangle') poly(3, -Math.PI / 2);
  else ctx.arc(x, y, r, 0, 2 * Math.PI);
  if (shape.endsWith('hollow') || shape === 'ring') {
    ctx.fillStyle = bg; ctx.fill();
    ctx.lineWidth = Math.max(r * (shape === 'ring' ? 0.32 : 0.3), 0.5); ctx.strokeStyle = color; ctx.stroke();
  } else { ctx.fillStyle = color; ctx.fill(); }
}
IG.drawShape = drawShape;

function shapeOf(n) {
  if (n.kind === 'feature') return n.draft ? 'hex-hollow' : 'hex';
  if ((n.kind === 'jira' || n.kind === 'page') && n.stub) return n.kind === 'jira' ? 'square' : 'diamond';
  return KINDS[n.kind]?.shape || 'circle';
}

function drawNode(n, ctx, k) {
  const r = radius(n);
  const faded = S.hiNodes.size > 0 && !S.hiNodes.has(n.id);
  ctx.globalAlpha = faded ? 0.1 : (n.stub ? 0.55 : 1);
  drawShape(ctx, shapeOf(n), n.x, n.y, r, colorOf(n), S.C.bg);
  if (S.impact && S.impact.has(n.id)) ring(ctx, n, r + 2.2 / k + 1, S.C.impact, 1.6 / k);
  if (S.selected && n.id === S.selected.id) ring(ctx, n, r + 2 / k + 1.2, S.C.focus, 1.4 / k);
  ctx.globalAlpha = faded ? 0.12 : 1;
  if (wantsLabel(n, k, faded)) {
    const fs = (n.kind === 'repo' ? 13 : n.kind === 'feature' ? 11.5 : 10.5) / k;
    ctx.font = `${n.kind === 'repo' || n.kind === 'feature' ? 600 : 400} ${fs}px ui-sans-serif, -apple-system, system-ui, sans-serif`;
    ctx.textAlign = 'center'; ctx.textBaseline = 'top';
    const text = n.label.length > 48 ? n.label.slice(0, 46) + '…' : n.label;
    ctx.lineWidth = 3 / k; ctx.strokeStyle = S.C.bg; ctx.strokeText(text, n.x, n.y + r + 2 / k);
    ctx.fillStyle = n.kind === 'repo' || n.kind === 'feature' ? S.C.text : S.C['text-2'];
    ctx.fillText(text, n.x, n.y + r + 2 / k);
  }
  ctx.globalAlpha = 1;
}
function ring(ctx, n, r, color, w) { ctx.beginPath(); ctx.arc(n.x, n.y, r, 0, 2 * Math.PI); ctx.lineWidth = w; ctx.strokeStyle = color; ctx.stroke(); }
function wantsLabel(n, k, faded) {
  if (faded) return false;
  if (S.hiNodes.size && S.hiNodes.size < 80) return true;
  if (n.kind === 'repo') return true;
  if (n.kind === 'feature') return k > 1.05;
  return k > S.labelK;
}

const linkColor = (l) => S.hiLinks.has(l) ? S.C['edge-strong'] : S.hiNodes.size ? S.C['edge-faint'] : l.cross ? S.C['edge-cross'] : S.C.edge;
const linkWidth = (l) => S.hiLinks.has(l) ? 1.8 : (l.cross ? 0.9 : 0.45) + Math.min(Math.log10(l.count || 1) * 0.4, 0.8);

// ------------------------------------------------------------------ graph
const G = IG.graph = ForceGraph()(document.getElementById('graph'))
  .backgroundColor('rgba(0,0,0,0)').nodeId('id')
  .nodeCanvasObject(drawNode).nodeCanvasObjectMode(() => 'replace')
  .nodePointerAreaPaint((n, color, ctx) => { ctx.fillStyle = color; ctx.beginPath(); ctx.arc(n.x, n.y, Math.max(radius(n), 2.5) + 1.5, 0, 2 * Math.PI); ctx.fill(); })
  .nodeLabel((n) => IG.esc(`${KINDS[n.kind]?.label || n.kind}: ${n.path || n.label}`))
  .linkColor(linkColor).linkWidth(linkWidth)
  .linkLineDash((l) => (l.prov === 'INFERRED' ? [4, 2] : null))
  .linkDirectionalArrowLength((l) => (S.hiLinks.has(l) ? 3.5 : 0)).linkDirectionalArrowRelPos(1)
  .linkDirectionalArrowColor(() => S.C['edge-strong'])
  .linkLabel((l) => IG.esc(Object.entries(l.detail || {}).map(([r, d]) => `${r.replace(/_/g, ' ')} ×${d.count} (${d.prov === 'INFERRED' ? 'inferred ' + d.conf : 'from source'})`).join(' · ')))
  .onNodeHover((n) => { S.hover = n || null; document.getElementById('graph').style.cursor = n ? 'pointer' : ''; computeHi(); })
  .onNodeClick((n) => pick(n.id))
  .onBackgroundClick(() => { if (!S.pickPath) clearAll(); })
  .onNodeDragEnd((n) => { n.fx = n.x; n.fy = n.y; })  // dropped nodes stay put; Unfreeze releases them
  .d3VelocityDecay(0.32).warmupTicks(60).cooldownTicks(500)
  .onEngineStop(() => { if (S.refit) { S.refit = false; fit(null, 400); } });

function centerForce(k) {
  let nodes = [];
  const f = (alpha) => { for (const n of nodes) { n.vx -= n.x * k * alpha; n.vy -= n.y * k * alpha; } };
  f.initialize = (ns) => { nodes = ns; };
  return f;
}
function applyForces() {
  const repel = +$('#repel').value, dist = +$('#linkdist').value, center = +$('#center').value / 1000;
  G.d3Force('charge').strength((n) => -repel * (n.kind === 'repo' ? 6 : n.kind === 'feature' ? 2.5 : 1)).distanceMax(600);
  G.d3Force('link')
    .distance((l) => dist * ((l.rels[0] === 'has_feature') ? 2.4 : l.rels[0] === 'in_repo' ? 2.2 : STRUCTURAL.has(l.rels[0]) ? 1 : 1.6))
    .strength((l) => (STRUCTURAL.has(l.rels[0]) ? 0.7 : l.cross ? 0.02 : 0.06));
  G.d3Force('center', null);
  G.d3Force('pull', centerForce(center));
  G.d3ReheatSimulation();
}

// ------------------------------------------------------------------ visibility
function rebuild(keepView = true) {
  const kindVisible = (n) => S.kindOn[n.kind] !== false && (S.tabIds ? S.tabIds.has(n.id) : (!n.repo || S.repoOn[n.repo] !== false));
  let nodes = S.all.nodes.filter(kindVisible);
  let ids = new Set(nodes.map((n) => n.id));
  let links = S.all.links.slice();
  for (const [fid, ex] of S.expanded) if (ids.has(fid)) {
    const keep = ex.nodes.filter((n) => S.kindOn[n.kind] !== false);
    nodes = nodes.concat(keep); links = links.concat(ex.links);
  }
  ids = new Set(nodes.map((n) => n.id));
  links = links.filter((l) => ids.has(nid(l.source)) && ids.has(nid(l.target)) && (!S.crossOnly || l.cross || l.rels.includes('contains')));
  if (S.local && S.selected && ids.has(S.selected.id)) {
    const adj = adjacency(links), keep = new Set([S.selected.id]);
    let frontier = [S.selected.id];
    for (let d = 0; d < S.local; d++) { const nx = []; for (const a of frontier) for (const b of adj.get(a) || []) if (!keep.has(b)) { keep.add(b); nx.push(b); } frontier = nx; }
    nodes = nodes.filter((n) => keep.has(n.id));
    links = links.filter((l) => keep.has(nid(l.source)) && keep.has(nid(l.target)));
  }
  S.visible = { nodes, links };
  S.adj = adjacency(links);
  G.graphData(S.visible);
  computeHi();
  updateStats();
  if (!keepView) { S.refit = true; setTimeout(() => fit(null, 600), 900); } // refit again once the layout settles
}
function adjacency(links) {
  const m = new Map();
  for (const l of links) { const a = nid(l.source), b = nid(l.target); (m.get(a) || m.set(a, new Set()).get(a)).add(b); (m.get(b) || m.set(b, new Set()).get(b)).add(a); }
  return m;
}
IG.rebuild = rebuild;

function computeHi() {
  S.hiNodes = new Set(); S.hiLinks = new Set();
  const links = S.visible.links;
  if (S.path) {
    S.path.forEach((id) => S.hiNodes.add(id));
    const pairs = new Set(S.path.slice(1).map((b, i) => [S.path[i], b].sort().join('|')));
    for (const l of links) if (pairs.has([nid(l.source), nid(l.target)].sort().join('|'))) S.hiLinks.add(l);
  } else if (S.impact) {
    S.impact.forEach((id) => S.hiNodes.add(id)); S.hiNodes.add(S.impactSrc);
  } else {
    const f = S.hover || S.selected;
    if (f) {
      S.hiNodes.add(f.id); (S.adj.get(f.id) || []).forEach((b) => S.hiNodes.add(b));
      for (const l of links) if (nid(l.source) === f.id || nid(l.target) === f.id) S.hiLinks.add(l);
    }
  }
  G.nodeColor(G.nodeColor()); // ask force-graph for a repaint
}
IG.computeHi = computeHi;

function updateStats() {
  const c = S.counts, fmt = (x) => (x || 0).toLocaleString();
  const parts = [[c.repo, 'repo', 'repos'], [c.feature, 'feature', 'features'], [(c.file || 0) + (c.test || 0) + (c.doc || 0), 'file', 'files'], [c.jira, 'issue', 'issues'], [c.page, 'page', 'pages'], [c.commit, 'commit', 'commits']]
    .filter(([n]) => n).map(([n, one, many]) => `${fmt(n)} ${n === 1 ? one : many}`).join(' · ');
  const asOf = S.builtAt ? ` · built ${S.builtAt.slice(0, 10)}` : '';
  const line = `${parts}${asOf} · ${fmt(S.visible.nodes.length)} nodes, ${fmt(S.visible.links.length)} links shown`;
  $('#stats').textContent = line;
  $('#stats').title = line + '\n\n' + (IG.repo ? `This window shows only ${IG.repo}: ${fmt(S.folded)} source edges drawn as ${fmt(S.all.links.length)} links. Links into other repositories end at that repository's node; the full graph shows the rest.`
    : `${fmt(S.folded)} source edges are drawn as ${fmt(S.all.links.length)} file-level links; ${fmt(S.within)} more sit inside single files (expand a file to see them)${S.unplaced ? `; ${fmt(S.unplaced)} could not be placed on a file` : ''}. Containment and cluster-membership edges are structure, not drawn.`);
}

// ------------------------------------------------------------------ selection & modes
async function pick(id) {
  if (S.pickPath) return finishPath(id);
  ensureVisible(id);
  S.selected = S.byId.get(id) || S.visible.nodes.find((n) => n.id === id) || null;
  if (S.local) rebuild();
  computeHi();
  if (S.selected) IG.showPanel(S.selected);
}
IG.pick = pick;

function ensureVisible(id) {
  const n = S.byId.get(id);
  if (!n) return;
  let changed = false;
  if (S.kindOn[n.kind] === false) { S.kindOn[n.kind] = true; changed = true; }
  if (n.repo && S.repoOn[n.repo] === false) { S.repoOn[n.repo] = true; changed = true; }
  if (S.tabIds && !S.tabIds.has(id)) { setTab(n.repo || ''); changed = true; }
  if (changed) { renderFilters(); rebuild(); }
}
IG.focusNode = (id) => {
  if (S.pickPath) { pick(id); return; } // choosing a path destination: finishPath fits the whole path
  pick(id);
  const go = () => { const n = S.visible.nodes.find((x) => x.id === id); if (n && n.x != null) { G.centerAt(n.x, n.y, 600); G.zoom(Math.max(G.zoom(), 2.6), 600); } };
  setTimeout(go, 60); setTimeout(go, 700);
};

function clearAll() {
  S.selected = null; S.impact = null; S.impactSrc = null; S.path = null; S.pickPath = null;
  banner(''); $('#panel').hidden = true;
  if (S.local) { S.local = 0; rebuild(); } else computeHi();
}
IG.clearAll = clearAll;

function banner(text) { const b = $('#banner'); b.textContent = text; b.hidden = !text; }
IG.banner = banner;

IG.runImpact = async (id) => {
  banner('Working out impact…');
  const r = await IG.api('/api/impact', { id });
  S.path = null;
  S.impact = new Set([...r.files, ...r.features, ...r.repos.map((x) => 'repo:' + x)]);
  S.impactSrc = id;
  [...r.files, ...r.features].forEach((x) => { const n = S.byId.get(x); if (n && S.kindOn[n.kind] === false) S.kindOn[n.kind] = true; });
  renderFilters(); rebuild();
  fitTo(S.hiNodes);
  banner(`Changing this reaches ${r.dependents} symbols in ${r.files.length} files, ${r.features.length} features, ${r.repos.length} repos${r.outside ? `; ${r.outside} more in other repositories: open the full graph` : ''} (Esc to clear)`);
  return r;
};
IG.highlight = (ids) => {
  S.path = null; S.impact = new Set(ids); S.impactSrc = null;
  ids.forEach((x) => { const n = S.byId.get(x); if (n && S.kindOn[n.kind] === false) S.kindOn[n.kind] = true; });
  renderFilters(); rebuild(); fitTo(S.hiNodes);
  banner(`${ids.size} changed nodes highlighted (Esc to clear)`);
};
IG.startPath = (id) => { $('#q').value = ''; $('#results').hidden = true; S.pickPath = id; S.impact = null; S.path = null; computeHi(); banner('Path: click the destination node, or search for it (Esc to cancel)'); };
async function finishPath(b) {
  const a = S.pickPath; S.pickPath = null;
  const r = await IG.api('/api/path', { a, b });
  if (!r.path.length) { banner(IG.repo ? 'No connection inside this repository: open the full graph to look across repositories' : 'No connection between these two'); return; }
  r.path.forEach((x) => { const n = S.byId.get(x); if (n) { if (S.kindOn[n.kind] === false) S.kindOn[n.kind] = true; if (n.repo) S.repoOn[n.repo] = true; } });
  renderFilters(); rebuild();
  S.path = r.path; S.selected = null; computeHi();
  banner(`Path: ${r.path.length - 1} hops (Esc to clear)`);
  IG.showPath(r.path, r.path.slice(1).map((b, i) => linkBetween(r.path[i], b)));
  fitTo(new Set(r.path));
}
function linkBetween(a, b) {
  const l = S.all.links.find((x) => (nid(x.source) === a && nid(x.target) === b) || (nid(x.source) === b && nid(x.target) === a));
  return l ? { detail: l.detail || {}, forward: nid(l.source) === a } : null;
}
// Fit nodes (all when ids is null) into the part of the window the left panels, top bars and open right panel leave free.
function fit(ids, ms = 700) {
  const ns = S.visible.nodes.filter((n) => n.x != null && (!ids || ids.has(n.id)));
  if (!ns.length) return;
  const edge = (sel, side) => { const e = $(sel); if (!e || e.hidden || !e.getClientRects().length) return 0; const r = e.getBoundingClientRect(); return side === 'l' ? r.right : side === 'r' ? innerWidth - r.left : r.bottom; };
  const L = Math.max(edge('#filters', 'l'), edge('#legend', 'l')) + 30, R = edge('#panel', 'r') + 30, T = Math.max(edge('#tabs', 't'), edge('.topbar', 't')) + 40, B = 40;
  const W = G.width(), H = G.height();
  const x0 = Math.min(...ns.map((n) => n.x)), x1 = Math.max(...ns.map((n) => n.x)), y0 = Math.min(...ns.map((n) => n.y)), y1 = Math.max(...ns.map((n) => n.y));
  const k = Math.min(4, Math.max(0.05, Math.min((W - L - R) / Math.max(x1 - x0, 1), (H - T - B) / Math.max(y1 - y0, 1))));
  G.zoom(k); // set at once: centerAt works from the current zoom, so animating both would land off-centre
  G.centerAt((x0 + x1) / 2 + (W / 2 - (L + W - R) / 2) / k, (y0 + y1) / 2 + (H / 2 - (T + H - B) / 2) / k, ms);
}
function fitTo(ids) { setTimeout(() => fit(ids), 250); }
IG.fitTo = fitTo;
IG.toggleLocal = (depth) => { S.local = S.local === depth ? 0 : depth; rebuild(); setTimeout(() => fit(null, 500), 500); };
IG.toggleExpand = async (fid) => {
  if (S.expanded.has(fid)) { S.expanded.delete(fid); rebuild(); return false; }
  const ex = await IG.api('/api/expand', { id: fid });
  const f = S.visible.nodes.find((n) => n.id === fid);
  ex.nodes.forEach((n, i) => { const a = (i / ex.nodes.length) * 2 * Math.PI; n.deg = 1; if (f) { n.x = f.x + 14 * Math.cos(a); n.y = f.y + 14 * Math.sin(a); } });
  ex.links.forEach((l) => { l.cross = false; });
  S.expanded.set(fid, ex); S.kindOn.symbol = true; S.kindOn.note = S.kindOn.note !== false; renderFilters(); rebuild();
  return true;
};

// ------------------------------------------------------------------ project tabs
// A project tab shows one repo's nodes plus the repo-less nodes (tickets, pages, features, deploys) linked to them.
function tabNodes(repo) {
  const ids = new Set(S.all.nodes.filter((n) => n.repo === repo || n.id === 'repo:' + repo).map((n) => n.id));
  for (const l of S.all.links) {
    const a = S.byId.get(nid(l.source)), b = S.byId.get(nid(l.target));
    if (!a || !b) continue;
    if (ids.has(a.id) && !b.repo && b.kind !== 'repo') ids.add(b.id);
    if (ids.has(b.id) && !a.repo && a.kind !== 'repo') ids.add(a.id);
  }
  // Jira issues of those features: the feature's epic, then the issues under it (issue-to-issue links only).
  const seen = new Set([...ids].filter((x) => S.byId.get(x)?.kind === 'feature'));
  for (let grew = true; grew;) {
    grew = false;
    for (const l of S.all.links) for (const [a, b] of [[nid(l.source), nid(l.target)], [nid(l.target), nid(l.source)]]) {
      if (seen.has(a) && b.startsWith('jira:') && !seen.has(b)) { seen.add(b); ids.add(b); grew = true; }
    }
  }
  return ids;
}
function setTab(repo) {
  S.tab = repo; S.tabIds = repo ? tabNodes(repo) : null;
  try { history.replaceState(null, '', repo ? '#project=' + encodeURIComponent(repo) : location.pathname + location.search); } catch { /* sandboxed */ }
  $('#repo-section').hidden = !!repo;
  renderTabs();
}
function renderTabs() {
  const bar = $('#tabs'); bar.replaceChildren();
  const repos = S.all.nodes.filter((n) => n.kind === 'repo').map((n) => n.label).sort((a, b) => a.localeCompare(b));
  for (const r of ['', ...repos]) {
    const b = document.createElement('button'); b.setAttribute('role', 'tab'); b.setAttribute('aria-selected', String(r === S.tab));
    b.textContent = r || 'All projects';
    const n = document.createElement('span'); n.className = 'n';
    n.textContent = (r ? S.all.nodes.filter((x) => x.repo === r && x.kind !== 'repo').length : S.all.nodes.length).toLocaleString();
    b.append(n);
    b.addEventListener('click', () => { if (r === S.tab) return; clearAll(); S.expanded.clear(); setTab(r); rebuild(false); });
    bar.append(b);
  }
  bar.querySelector('[aria-selected="true"]')?.scrollIntoView({ inline: 'nearest', block: 'nearest' });
}

// ------------------------------------------------------------------ filters, legend, search
function renderFilters() {
  const kf = $('#kind-filters'); kf.replaceChildren();
  for (const [k, v] of Object.entries(KINDS)) {
    if (v.legendOnly) continue;
    const count = k === 'symbol' || k === 'note' ? [...S.expanded.values()].reduce((a, e) => a + e.nodes.filter((n) => n.kind === k).length, 0) : (S.counts[k] || 0);
    if (!count && k !== 'symbol') continue;
    kf.append(checkRow(v.label, S.kindOn[k], count, (on) => { S.kindOn[k] = on; store.set('kindOn', S.kindOn); rebuild(); }, k));
  }
  const rf = $('#repo-filters'); rf.replaceChildren();
  for (const r of S.all.nodes.filter((n) => n.kind === 'repo').map((n) => n.label).sort()) {
    const n = S.all.nodes.filter((x) => x.repo === r && x.kind !== 'repo').length;
    rf.append(checkRow(r, S.repoOn[r] !== false, n, (on) => { S.repoOn[r] = on; rebuild(); }));
  }
}
function checkRow(label, on, count, onChange, kind) {
  const l = document.createElement('label'); l.className = 'check';
  const i = document.createElement('input'); i.type = 'checkbox'; i.checked = on; i.addEventListener('change', () => onChange(i.checked));
  l.append(i);
  if (kind) l.append(IG.swatch(kind));
  const t = document.createElement('span'); t.textContent = label;
  const c = document.createElement('span'); c.className = 'n'; c.textContent = count.toLocaleString();
  l.append(t, c); return l;
}
IG.swatch = (kind, size = 14) => {
  const cv = document.createElement('canvas'); const dpr = window.devicePixelRatio || 1;
  cv.width = cv.height = size * dpr; cv.style.width = cv.style.height = size + 'px'; cv.className = 'swatch';
  const ctx = cv.getContext('2d'); ctx.scale(dpr, dpr);
  const fake = { kind: kind === 'draft' ? 'feature' : kind, draft: kind === 'draft' };
  drawShape(ctx, kind === 'draft' ? 'hex-hollow' : shapeOf(fake), size / 2, size / 2, size * 0.36, colorOf(fake), S.C.bg);
  return cv;
};
function renderLegend() {
  const lg = $('#legend'); lg.replaceChildren();
  const row = (sw, text) => { const t = document.createElement('span'); t.textContent = text; lg.append(sw, t); };
  const feats = S.all.nodes.filter((n) => n.kind === 'feature');
  const show = { feature: feats.some((n) => !n.draft), draft: feats.some((n) => n.draft), symbol: true, note: true };
  for (const [k, v] of Object.entries(KINDS)) if (k in show ? show[k] : S.counts[k]) row(IG.swatch(k), v.legend || v.label);
  const sep = document.createElement('div'); sep.className = 'sep'; lg.append(sep);
  const lineSw = (dash, color, w) => { const cv = document.createElement('canvas'); cv.width = 36; cv.height = 14; cv.style.width = '18px'; cv.style.height = '7px';
    const c = cv.getContext('2d'); c.setLineDash(dash); c.strokeStyle = color; c.lineWidth = w; c.beginPath(); c.moveTo(0, 7); c.lineTo(36, 7); c.stroke(); return cv; };
  row(lineSw([], S.C['edge-strong'], 2), 'Link read from source');
  row(lineSw([6, 4], S.C['edge-strong'], 2), 'Link inferred (dashed)');
  row(lineSw([], S.C['edge-cross'], 4), 'Cross-repo link (heavier)');
  const ringSw = document.createElement('canvas'); ringSw.width = ringSw.height = 28; ringSw.style.width = ringSw.style.height = '14px';
  const rc = ringSw.getContext('2d'); rc.beginPath(); rc.arc(14, 14, 10, 0, 2 * Math.PI); rc.lineWidth = 3; rc.strokeStyle = S.C.impact; rc.stroke();
  row(ringSw, 'Impacted by a change');
  fitPanels();
}
// The filter panel ends above the legend, whatever the legend's height or the window's.
function fitPanels() { const f = $('#filters'), l = $('#legend'); if (l.getClientRects().length) f.style.maxHeight = Math.max(80, l.getBoundingClientRect().top - f.getBoundingClientRect().top - 12) + 'px'; }

let searchTimer, results = [], cursor = -1, other = 0;
$('#q').addEventListener('input', (e) => { clearTimeout(searchTimer); searchTimer = setTimeout(() => doSearch(e.target.value), 140); });
$('#q').addEventListener('keydown', (e) => {
  if (e.key === 'ArrowDown' || e.key === 'ArrowUp') { cursor = Math.max(0, Math.min(results.length - 1, cursor + (e.key === 'ArrowDown' ? 1 : -1))); paintResults(); e.preventDefault(); }
  else if (e.key === 'Enter' && results[cursor >= 0 ? cursor : 0]) choose(results[cursor >= 0 ? cursor : 0].id);
  else if (e.key === 'Escape') { $('#results').hidden = true; e.target.blur(); }
});
async function doSearch(text) {
  if (!text.trim()) { $('#results').hidden = true; return; }
  const r = await IG.api('/api/search', { q: text });
  results = r.results || r; other = r.other || 0; cursor = results.length ? 0 : -1; paintResults();
}
function paintResults() {
  const ul = $('#results'); ul.replaceChildren();
  if (!results.length) { const li = document.createElement('li'); li.textContent = 'No matches' + (other ? ' in this repository' : ''); li.className = 'muted'; ul.append(li); }
  results.forEach((r, i) => {
    const li = document.createElement('li'); li.setAttribute('role', 'option'); li.setAttribute('aria-selected', String(i === cursor));
    const t = document.createElement('span'); t.textContent = r.label;
    li.append(IG.swatch(r.kind), t);
    const meta = [r.repo, r.via ? 'via ' + r.via : ''].filter(Boolean).join(' · ');
    if (meta) { const v = document.createElement('span'); v.className = 'via'; v.textContent = meta; v.title = meta; li.append(v); }
    li.addEventListener('mousedown', (e) => { e.preventDefault(); choose(r.id); });
    ul.append(li);
  });
  if (other) {
    const li = document.createElement('li'); li.className = 'muted'; li.textContent = `${other} more in other repositories: open the full graph`;
    li.addEventListener('mousedown', (e) => { e.preventDefault(); IG.openGraph(''); });
    ul.append(li);
  }
  ul.hidden = false;
}
function choose(id) { $('#results').hidden = true; $('#q').blur(); IG.focusNode(id); }

// ------------------------------------------------------------------ controls
// ------------------------------------------------------------------ one graph per repository, each in its own window
// The window URL keeps the current page path, so it works at / (local) and /map (KB service).
IG.graphUrl = (name) => { const u = new URL(location.pathname, location.origin); if (name) u.searchParams.set('repo', name); return u.href; };
IG.openGraph = (name) => window.open(IG.graphUrl(name), 'graph-' + (name || 'all'), 'popup,width=1400,height=900');
async function graphsMenu() {
  const m = $('#graphs-menu'), b = $('#btn-graphs');
  if (!m.hidden) { m.hidden = true; b.setAttribute('aria-expanded', 'false'); return; }
  m.replaceChildren(); m.hidden = false; b.setAttribute('aria-expanded', 'true');
  let repos;
  try { repos = await IG.api('/api/repos'); } catch { m.hidden = true; return; }
  const row = (name, label, count, note) => {
    const r = document.createElement('button'); r.className = 'row';
    const t = document.createElement('span'); t.textContent = label;
    const c = document.createElement('span'); c.className = 'n'; c.textContent = [note, count == null ? '' : count.toLocaleString()].filter(Boolean).join(' · ');
    r.append(t, c); r.addEventListener('click', () => { IG.openGraph(name); m.hidden = true; b.setAttribute('aria-expanded', 'false'); });
    return r;
  };
  m.append(row('', 'All repositories', null));
  repos.forEach((r) => m.append(row(r.name, r.name, r.nodes, r.pinned ? 'pinned' : '')));
  const each = document.createElement('button'); each.className = 'row each'; each.textContent = 'Open each in its own window';
  const blocked = document.createElement('div'); blocked.className = 'blocked'; blocked.hidden = true;
  each.addEventListener('click', () => {
    const miss = repos.filter((r) => !IG.openGraph(r.name));  // browsers allow few popups per click
    blocked.replaceChildren(); blocked.hidden = !miss.length;
    if (!miss.length) return;
    const p = document.createElement('p'); p.textContent = `Your browser blocked ${miss.length} of ${repos.length} windows. Open them one by one:`; blocked.append(p);
    for (const r of miss) { const a = document.createElement('a'); a.href = IG.graphUrl(r.name); a.target = 'graph-' + r.name; a.textContent = r.name; blocked.append(a); }
  });
  m.append(each, blocked);
}
$('#btn-graphs').addEventListener('click', (e) => { e.stopPropagation(); graphsMenu(); });
document.addEventListener('click', (e) => { if (!e.target.closest('.menu')) { $('#graphs-menu').hidden = true; $('#btn-graphs').setAttribute('aria-expanded', 'false'); } });
if (IG.repo) {
  document.title = `${IG.repo} · intelgraph map`;
  $('#scope').textContent = IG.repo; $('#scope').hidden = false; $('#tabs').hidden = true; document.body.classList.add('scoped');
}

const setTheme = (t) => { document.documentElement.dataset.theme = t; $('#btn-theme').textContent = t === 'dark' ? 'Light' : 'Dark'; store.set('theme', t); readColors(); renderLegend(); renderFilters(); computeHi(); };
$('#btn-theme').addEventListener('click', () => setTheme(document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark'));
$('#btn-fit').addEventListener('click', () => fit(null, 600));
$('#btn-accuracy').addEventListener('click', () => IG.showAccuracy());
$('#btn-review').addEventListener('click', () => IG.showReview('boundary'));
$('#btn-changes').addEventListener('click', () => IG.showChanges(7));
$('#btn-drafts').addEventListener('click', () => IG.showDrafts());
$('#panel-close').addEventListener('click', clearAll);
$('#labels').addEventListener('input', (e) => { S.labelK = 0.4 + ((100 - e.target.value) / 100) * 4.5; computeHi(); });
$('#nodesize').addEventListener('input', (e) => { S.sizeK = e.target.value / 100; computeHi(); });
$('#cross-only').addEventListener('change', (e) => { S.crossOnly = e.target.checked; rebuild(); });
for (const id of ['#repel', '#linkdist', '#center']) $(id).addEventListener('input', applyForces);
$('#btn-freeze').addEventListener('click', (e) => {
  const frozen = e.target.classList.toggle('on');
  e.target.textContent = frozen ? 'Unfreeze layout' : 'Freeze layout';
  S.all.nodes.concat(S.visible.nodes).forEach((n) => { n.fx = frozen ? n.x : undefined; n.fy = frozen ? n.y : undefined; });
  if (!frozen) G.d3ReheatSimulation();
});
document.addEventListener('keydown', (e) => {
  if (e.target.matches('input, textarea')) return;
  if (e.key === '/') { e.preventDefault(); $('#q').focus(); }
  else if (e.key === 'Escape') { $('#graphs-menu').hidden = true; clearAll(); fitTo(null); }
  else if (e.key === 'f' || e.key === 'F') fit(null, 600);
});
window.addEventListener('resize', () => { G.width(window.innerWidth).height(window.innerHeight); fitPanels(); });

IG.post = async (path, body) => {
  const r = await fetch(path, { method: 'POST', headers: { 'Content-Type': 'application/json', 'X-Intelgraph': '1' }, body: JSON.stringify(body) });
  if (!r.ok) {
    let msg = String(r.status);
    try { msg = (await r.json()).error || msg; } catch { /* not JSON */ }
    banner(`Could not save: ${msg}`); throw new Error(path + ' ' + r.status);
  }
  return r.json();
};
IG.reloadGraph = async () => {
  const g = await IG.api('/api/graph');
  const pos = new Map(S.all.nodes.map((n) => [n.id, n]));
  g.nodes.forEach((n) => { const o = pos.get(n.id); if (o) { n.x = o.x; n.y = o.y; } });
  S.all = { nodes: g.nodes, links: g.links }; S.byId = new Map(g.nodes.map((n) => [n.id, n]));
  S.counts = g.counts; if (S.tab) S.tabIds = tabNodes(S.tab); renderTabs(); rebuild();
};
IG.api = async (path, params = {}) => {
  const u = new URL(path, location.origin);
  for (const [k, v] of Object.entries(params)) u.searchParams.set(k, v);
  if (IG.repo && path !== '/api/repos') u.searchParams.set('repo', IG.repo);  // a scoped window stays scoped on every call
  const r = await fetch(u);
  if (!r.ok) { banner(`Request failed: ${path} (${r.status})`); throw new Error(path + ' ' + r.status); }
  return r.json();
};

(async function init() {
  setTheme(store.get('theme', 'dark'));
  const g = await IG.api('/api/graph');
  S.notes = g.notes || []; S.builtAt = g.built_at || '';
  if (S.notes.length) { const b = $('#btn-notes'); b.hidden = false; b.textContent = `Notes (${S.notes.length})`; b.addEventListener('click', () => IG.showNotes(S.notes)); }
  if (g.detail) banner(g.detail);
  if (!('commit' in store.get('kindOn', {}))) S.kindOn.commit = (g.counts.commit || 0) <= 200; // few commits: draw them; a long history stays hidden until ticked
  S.counts = g.counts; S.folded = g.edges_underlying; S.within = g.edges_within_file; S.unplaced = g.edges_unplaced;
  S.all = { nodes: g.nodes, links: g.links };
  g.nodes.forEach((n) => S.byId.set(n.id, n));
  const want = decodeURIComponent((location.hash.match(/project=([^&]+)/) || [])[1] || '');
  setTab(S.byId.has('repo:' + want) ? want : '');
  renderFilters(); renderLegend();
  applyForces();
  rebuild(false);
  $('#labels').dispatchEvent(new Event('input'));
})();
