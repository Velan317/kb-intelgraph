'use strict';
/* intelgraph map: the details panel and the list view. All text goes in via textContent. */
(function () {
  const IG = window.IG = window.IG || {};
  const $ = (s) => document.querySelector(s);
  IG.esc = (s) => String(s).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]);

  function el(tag, props = {}, ...kids) {
    const e = document.createElement(tag);
    for (const [k, v] of Object.entries(props)) {
      if (k === 'on') for (const [ev, fn] of Object.entries(v)) e.addEventListener(ev, fn);
      else if (k === 'text') e.textContent = v;
      else e.setAttribute(k, v);
    }
    for (const k of kids.flat()) if (k != null) e.append(k);
    return e;
  }
  const KIND_NAME = { note: 'Comment / docstring', repo: 'Repository', feature: 'Feature', file: 'Code file', test: 'Test file', doc: 'Doc / config file',
    jira: 'Jira issue', page: 'Confluence page', commit: 'Commit', library: 'External library', symbol: 'Function / class' };
  const body = () => $('#panel-body');

  function nodeLink(item, extra) {
    return el('li', { class: 'link', title: item.id, on: { click: () => IG.focusNode(item.id) } },
      IG.swatch(item.kind, 12), el('span', { text: item.label }), extra || null);
  }
  function section(title, ...kids) { return [el('h3', { text: title }), ...kids]; }
  function button(label, fn, on) { return el('button', { class: on ? 'on' : '', on: { click: fn } }, label); }
  const safeUrl = (u) => (/^https:\/\//.test(u || '') ? u : null);

  IG.showPanel = async function (n) {
    const p = $('#panel'); p.hidden = false;
    body().replaceChildren(el('p', { class: 'muted', text: 'Loading…' }));
    let info;
    try { info = n.kind === 'symbol' || n.kind === 'note' ? null : await IG.api('/api/node', { id: n.id }); } catch { return; }
    if (IG.state.selected?.id !== n.id) return; // a newer click won
    const a = info?.attrs || n;  // expanded symbols carry their authors on the node itself
    const kindLabel = n.kind === 'feature' ? (n.draft ? 'Feature · draft, derived from code' : 'Feature · from Jira epic')
      : n.kind === 'jira' ? `Jira ${n.issuetype || 'issue'}${n.status ? ' · ' + n.status : ''}${n.stub ? ' · referenced, not loaded' : ''}`
      : KIND_NAME[n.kind] || n.kind;
    const out = [
      el('div', { class: 'kind' }, IG.swatch(n.kind === 'feature' && n.draft ? 'draft' : n.kind, 14), el('span', { text: kindLabel })),
      el('h2', { text: n.label }),
    ];
    const where = n.path || a.source_file;
    if (where) out.push(el('div', { class: 'meta', text: `${n.repo || a.repo || ''}${n.repo || a.repo ? ' · ' : ''}${where}${a.line ? ':' + a.line : ''}` }));
    if (n.kind === 'repo') out.push(el('div', { class: 'meta', text: n.pinned
      ? 'Pinned dependency snapshot: the exact version another repo installs'
      : `${n.head ? 'Commit ' + n.head : 'No git commit recorded'}${n.built_at ? ' · built ' + n.built_at.replace('T', ' ').slice(0, 16) + ' UTC' : ''}` }));
    if (a.stale) out.push(el('p', { class: 'warn', text: `May be stale: ${a.stale.commits_since_edit} commits to its code since it was edited ${a.stale.edited} (${a.stale.files_changed} of ${a.stale.files} files changed)` }));
    if (a.owners?.length || a.contributors?.length) out.push(el('div', { class: 'meta', text:
      `Owners: ${(a.owners || []).join(', ') || 'no CODEOWNERS rule'}${a.contributors?.length ? ' · most commits: ' + a.contributors.map((c) => c[0]).join(', ') : ''}` }));
    const who = [a.created_by && `Created by ${a.created_by}${a.created_at ? ' on ' + a.created_at.slice(0, 10) : ''}`,
      a.author && `Author ${a.author}`, a.main_author && `Wrote most of it: ${a.main_author}`,
      a.last_changed_by && `Last changed by ${a.last_changed_by}${a.last_changed_at ? ' on ' + a.last_changed_at.slice(0, 10) : ''}`,
      !a.last_changed_by && a.last_changed_at && `Last changed ${a.last_changed_at.slice(0, 10)}`,
      a.assignee && `Assignee ${a.assignee}`].filter(Boolean);
    if (who.length) out.push(el('div', { class: 'meta', text: who.join(' · ') }));
    const url = safeUrl(a.url);
    if (url) out.push(el('div', { class: 'meta' }, el('a', { href: url, target: '_blank', rel: 'noopener noreferrer', text: 'Open ↗' })));

    const acts = [];
    if (n.kind !== 'repo') acts.push(button('Impact', () => IG.runImpact(n.id).then(showImpact)));
    acts.push(button('Path to…', () => IG.startPath(n.id)));
    acts.push(button('Local graph', () => { IG.toggleLocal(1); IG.showPanel(n); }, IG.state.local === 1));
    acts.push(button('Local ×2', () => { IG.toggleLocal(2); IG.showPanel(n); }, IG.state.local === 2));
    if (['file', 'test', 'doc'].includes(n.kind) && (n.symbols || 0) > 0)
      acts.push(button(IG.state.expanded.has(n.id) ? 'Collapse symbols' : `Expand ${n.symbols} symbols`, async () => { await IG.toggleExpand(n.id); IG.showPanel(n); }));
    if (['file', 'test', 'doc', 'symbol', 'note'].includes(n.kind)) acts.push(button('Source', () => showSource(n.id)));
    if (n.kind === 'feature') acts.push(button('Draft tickets & page', () => showDraft(n.id)));
    if (n.kind === 'feature') acts.push(button('Propose drafts', async () => {
      const r = await IG.post('/api/drafts', { feature: n.id });
      IG.banner(`${r.proposed.length} draft(s) waiting for approval`); IG.showDrafts();
    }));
    out.push(el('div', { class: 'actions' }, acts));
    out.push(el('div', { id: 'panel-extra' }));

    if (n.kind === 'symbol' || n.kind === 'note') out.push(...section('Defined in'), el('ul', {}, nodeLink(IG.state.byId.get(n.parent) || { id: n.parent, label: n.parent, kind: 'file' })));
    if (info?.review?.length) {
      out.push(...section(`Links to review (${info.review.length})`));
      out.push(el('ul', {}, info.review.map((r) => el('li', {},
        el('span', { text: `${r.rel.replace(/_/g, ' ')} → ${r.label}` }),
        el('span', { class: 'n' }, r.prov === 'INFERRED'
          ? [el('span', { class: 'tag inferred', text: `inferred ${r.conf}` }), ' ',
             button('✓', () => verdict(n, r, 'confirm')), ' ', button('✗', () => verdict(n, r, 'reject'))]
          : el('span', { class: 'tag', text: 'confirmed' }))))));
      out.push(el('p', { class: 'meta', text: 'Evidence: ' + info.review.map((r) => r.evidence).filter(Boolean).join(' · ') }));
    }
    if (info?.rejected?.length) out.push(el('p', { class: 'meta', text: `Rejected by a person (kept out of every rebuild): ${info.rejected.map((r) => r.dst).join(', ')}` }));
    if (info?.card) out.push(...section('Feature card'), el('pre', { text: info.card }));
    if (info?.text) out.push(...section('Text'), el('pre', { text: info.text }));
    if (info?.neighbours) {
      const groups = Object.entries(info.neighbours);
      const total = groups.reduce((s, [, v]) => s + v.length, 0);
      out.push(...section(`Connections (${total})`));
      if (info.outside) out.push(el('p', { class: 'meta', text: `${info.outside} more in other repositories: open the full graph` }));
      for (const [rel, items] of groups) {
        const d = el('details', items.length <= 12 ? { open: '' } : {}, el('summary', { text: `${rel.replace(/_/g, ' ')} (${items.length})` }));
        d.append(el('ul', {}, items.map((it) => nodeLink(it, el('span', { class: 'n' },
          it.count > 1 ? `${it.count} edges ` : '', it.prov === 'INFERRED' ? el('span', { class: 'tag inferred', text: `inferred ${it.conf}` }) : null)))));
        out.push(d);
      }
    }
    if (info?.symbols?.length) {
      out.push(...section(`Symbols (${info.symbols.length})`));
      out.push(el('ul', {}, info.symbols.map((s) => el('li', { class: 'link', on: { click: () => showSource(s.id) } },
        el('span', { text: s.label }), el('span', { class: 'n', text: `${s.kind} · line ${s.line}` })))));
    }
    body().replaceChildren(...out);
  };

  async function verdict(n, r, v) {
    await IG.post('/api/feedback', { src: r.src, dst: r.dst, rel: r.rel, verdict: v });
    IG.banner(v === 'confirm' ? 'Link confirmed: it is now treated as read from source' : 'Link rejected: it will not come back on rebuild');
    await IG.reloadGraph();
    IG.showPanel(IG.state.byId.get(n.id) || n);
  }

  // ---------------------------------------------------------------- review queue
  IG.showReview = async function (mode = 'boundary') {
    $('#panel').hidden = false;
    let q;
    try { q = await IG.api('/api/review', { mode, limit: 30 }); } catch { return; }
    const intro = mode === 'sample'
      ? 'Random sample: your answers here give an unbiased precision figure for inferred links.'
      : 'Most uncertain first: your answers here tune the matching thresholds fastest.';
    const head = [el('h2', { text: 'Review inferred links' }),
      el('div', { class: 'actions' }, button('Most uncertain', () => IG.showReview('boundary'), mode === 'boundary'),
        button('Random sample', () => IG.showReview('sample'), mode === 'sample')),
      el('p', { class: 'meta', text: intro })];
    if (!q.length) { body().replaceChildren(...head, el('p', { text: 'Nothing left to review.' })); return; }
    const rows = q.map((r) => {
      const li = el('li', {},
        el('div', {}, el('strong', { text: r.src_label }), el('span', { text: ` ${r.rel.replace(/_/g, ' ')} ` }), el('strong', { text: r.dst_label })),
        el('div', { class: 'meta', text: `${r.method} · confidence ${r.conf} · ${r.evidence || 'no evidence text'}` }),
        el('div', { class: 'actions' },
          button('✓ right', () => answer(li, r, 'confirm')), button('✗ wrong', () => answer(li, r, 'reject')),
          button('Source', () => { IG.focusNode(r.dst.startsWith('code:') && r.dst_file ? `file:${r.dst.split(':')[1]}:${r.dst_file}` : r.dst); })));
      return li;
    });
    body().replaceChildren(...head, el('ul', { class: 'review' }, rows));
    async function answer(li, r, v) {
      await IG.post('/api/feedback', { src: r.src, dst: r.dst, rel: r.rel, verdict: v, mode });
      li.replaceChildren(el('span', { class: 'meta', text: `${v === 'confirm' ? '✓ confirmed' : '✗ rejected'}: ${r.src_label} → ${r.dst_label}` }));
    }
  };

  // ---------------------------------------------------------------- changes
  IG.showChanges = async function (days = 7) {
    $('#panel').hidden = false;
    const since = new Date(Date.now() - days * 864e5).toISOString().slice(0, 19);
    let c;
    try { c = await IG.api('/api/changes', { since, limit: 300 }); } catch { return; }
    const out = [el('h2', { text: 'What changed' }),
      el('div', { class: 'actions' }, ...[1, 7, 30, 90].map((d) => button(d === 1 ? 'Day' : `${d} days`, () => IG.showChanges(d), d === days)))];
    const sum = Object.entries(c.summary);
    if (!sum.length && !c.cross_repo.length) out.push(el('p', { text: 'No changes recorded in this window.' }));
    if (c.cross_repo.length) out.push(...section('Cross-repo dependencies'), el('ul', {}, c.cross_repo.map((x) =>
      el('li', { text: x.op === 'add' ? `NEW: ${x.from_repo} started depending on ${x.to_repo} (${x.links} links, ${x.first_at.slice(0, 10)})`
        : x.op === 'remove' ? `GONE: ${x.from_repo} no longer depends on ${x.to_repo}`
        : `${x.from_repo} → ${x.to_repo}: ${x.links_before} → ${x.links} links (+${x.added} −${x.removed})` }))));
    if (c.features.length) out.push(...section('Features'), el('ul', {}, c.features.map((f) => el('li', { text: `${f.op === 'add' ? '+' : '−'} ${f.label} (${f.at.slice(0, 10)})` }))));
    if (c.tickets.length) out.push(...section('Tickets'), el('ul', {}, c.tickets.slice(0, 50).map((t) => el('li', { text: `${t.op === 'add' ? '+' : '−'} ${t.label}` }))));
    if (sum.length) out.push(...section('By repo'), el('ul', {}, sum.map(([k, v]) => el('li', { text: `${k}: ${v}` }))));
    const added = new Set(c.rows.filter((r) => r.op === 'add').flatMap((r) => [r.a, r.b]).filter((id) => IG.state.byId.has(id)));
    if (added.size) out.push(el('div', { class: 'actions' }, button(`Highlight ${added.size} changed on the map`, () => IG.highlight(added))));
    body().replaceChildren(...out);
  };

  // ---------------------------------------------------------------- drafts
  IG.showDrafts = async function () {
    $('#panel').hidden = false;
    let d, me;
    try { [d, me] = await Promise.all([IG.api('/api/drafts', {}), IG.api('/api/me')]); } catch { return; }
    const canApprove = me.roles.includes('approve');
    const out = [el('h2', { text: 'Drafts for Jira and Confluence' }),
      el('p', { class: 'meta', text: me.writeback
        ? 'Approving creates the item in Jira or Confluence.'
        : 'Write-back is off: approving records the decision and shows the request that would be sent.' })];
    if (!d.length) out.push(el('p', { text: 'No drafts yet. Open a feature and use “Propose drafts”.' }));
    out.push(el('ul', { class: 'review' }, d.map((x) => el('li', {},
      el('div', {}, el('span', { class: 'tag', text: `${x.kind} · ${x.status}` }), ' ', el('strong', { text: x.payload.title })),
      el('div', { class: 'meta', text: `proposed by ${x.proposed_by} ${x.proposed_at.slice(0, 16)}${x.decided_by ? ` · ${x.status} by ${x.decided_by}` : ''}${x.result ? ' · ' + x.result : ''}` }),
      el('details', {}, el('summary', { text: 'Body' }), el('pre', { text: x.payload.body })),
      x.status === 'proposed' && canApprove ? el('div', { class: 'actions' },
        button('Approve', () => decide(x.id, 'approve')), button('Reject', () => decide(x.id, 'reject'))) : null))));
    body().replaceChildren(...out);
    async function decide(id, verdict) {
      const r = await IG.post('/api/drafts/decide', { id, verdict });
      IG.banner(r.status === 'published' ? `Created ${r.result}` : r.status === 'failed' ? `Failed: ${r.result}`
        : `Draft ${r.status}${r.note ? ': ' + r.note : ''}`);
      IG.showDrafts();
    }
  };

  IG.showNotes = function (notes) {
    $('#panel').hidden = false;
    body().replaceChildren(el('h2', { text: 'Build notes' }), el('ul', {}, notes.map((t) => el('li', { text: t }))));
  };

  IG.showAccuracy = async function () {
    const a = await IG.api('/api/accuracy');
    const pct = (x) => (x == null ? 'not measured yet' : `${(x * 100).toFixed(1)}%`);
    const im = a.import_links, g = a.gold_set, rv = a.reviewed_inferred_links, l = a.links;
    const rows = [
      ['Import links vs Python\'s parser', im ? `precision ${pct(im.precision)}, recall ${pct(im.recall)} (${im.ast_links.toLocaleString()} imports, every file); ${im.filled_from_ast} misses filled in, so the map has ${pct(im.final_recall)}` : 'run a build'],
      ['Hand-checked facts (gold set)', g ? `${g.passed} of ${g.total} pass; feature links precision ${pct(g.precision)}, recall ${pct(g.recall)}` : 'run intelgraph eval'],
      ['Inferred links you reviewed', rv.confirmed + rv.rejected ? `${rv.confirmed} confirmed, ${rv.rejected} rejected: precision ${pct(rv.precision)}` : 'none reviewed yet: use ✓ / ✗ on dashed links'],
      ['Links not yet verified', `${l.inferred.toLocaleString()} inferred (${pct(l.inferred_unreviewed_share)} of all links), drawn dashed`],
    ];
    $('#panel').hidden = false;
    body().replaceChildren(el('h2', { text: 'How accurate is this map' }),
      el('ul', {}, rows.map(([k, v]) => el('li', {}, [el('strong', { text: k + ': ' }), el('span', { text: v })]))),
      el('p', { class: 'meta', text: `Graph built ${a.built_at || '?'}. Calls and inferred links are only covered by the gold set and your reviews.` }));
  };

  async function showSource(id) {
    const r = await IG.api('/api/source', { id, lines: 80 });
    $('#panel-extra').replaceChildren(...section('Source'), el('pre', { class: 'code', text: r.source || 'No source available for this node.' }));
  }

  function showImpact(r) {
    if (!$('#panel-extra')) return;
    const list = (ids) => el('ul', {}, ids.map((id) => { const n = IG.state.byId.get(id); return n ? nodeLink(n) : null; }));
    $('#panel-extra').replaceChildren(
      ...section(`Impact: ${r.dependents} dependent symbols`),
      el('p', { class: 'meta', text: `Repos: ${r.repos.join(', ') || 'none outside this node'}` }),
      ...(r.features.length ? section(`Features (${r.features.length})`).concat(list(r.features)) : []),
      ...(r.files.length ? section(`Files (${r.files.length})`).concat(list(r.files)) : []));
  }

  async function showDraft(id) {
    const d = await IG.api('/api/draft', { id });
    const out = section('Draft (review before creating anything)');
    if (d.existing_epic) out.push(el('p', { class: 'meta', text: `Existing epic: ${d.existing_epic}` }));
    if (d.epic) out.push(el('p', {}, el('strong', { text: 'Epic: ' }), d.epic.summary));
    if (d.stories.length) out.push(el('p', {}, el('strong', { text: `Stories (${d.stories.length})` })),
      el('ul', {}, d.stories.map((s) => el('li', {}, el('span', { text: `${s.summary} — ${s.scope}${s.entry_points.length ? '; entry points: ' + s.entry_points.join(', ') : ''}` })))));
    if (d.already_tracked.length) out.push(el('p', { class: 'meta', text: 'Already covered by tickets: ' + d.already_tracked.map(([f, k]) => `${f} (${k})`).join(', ') }));
    if (d.page) out.push(el('p', {}, el('strong', { text: 'Confluence page' })), el('pre', { text: d.page.body_markdown }));
    if (d.gaps.length) out.push(el('p', { class: 'gap', text: 'Gaps: ' + d.gaps.join('; ') }));
    out.push(el('button', { on: { click: () => navigator.clipboard?.writeText(JSON.stringify(d, null, 2)) } }, 'Copy draft as JSON'));
    $('#panel-extra').replaceChildren(...out);
  }

  IG.showPath = function (path, hops) {
    $('#panel').hidden = false;
    const S = IG.state, items = [];
    path.forEach((id, i) => {
      const n = S.byId.get(id);
      items.push(n ? nodeLink(n, n.repo ? el('span', { class: 'n', text: n.repo }) : null) : el('li', { text: id }));
      const h = hops[i];
      if (h) items.push(el('li', { class: 'muted' }, el('span', { text: (h.forward ? '↓ ' : '↑ ') + Object.entries(h.detail)
        .map(([r, d]) => `${r.replace(/_/g, ' ')} ×${d.count}${d.prov === 'INFERRED' ? ` (inferred ${d.conf})` : ''}`).join(', ') })));
    });
    body().replaceChildren(el('h2', { text: `Path · ${path.length - 1} hops` }),
      el('p', { class: 'meta', text: '↓ the upper item points at the lower one; ↑ the reverse.' }), el('ul', {}, items));
  };

  // ---------------------------------------------------------------- list view
  let sortKey = 'deg', sortDir = -1;
  function renderTable() {
    const f = $('#table-filter').value.toLowerCase();
    const rows = IG.state.visible.nodes.filter((n) => !f || (n.label + ' ' + (n.path || '') + ' ' + n.kind + ' ' + (n.repo || '')).toLowerCase().includes(f))
      .map((n) => ({ ...n, deg: IG.state.adj.get(n.id)?.size || 0 }))
      .sort((a, b) => { const x = a[sortKey] ?? '', y = b[sortKey] ?? ''; return (x > y ? 1 : x < y ? -1 : 0) * sortDir; });
    $('#table-body').replaceChildren(...rows.slice(0, 2000).map((n) => el('tr', { on: { click: () => { $('#table-view').hidden = true; IG.focusNode(n.id); } } },
      el('td', {}, IG.swatch(n.kind, 11), ' ', n.path || n.label), el('td', { text: n.kind }), el('td', { text: n.repo || '' }), el('td', { text: String(n.deg) }))));
  }
  $('#btn-table').addEventListener('click', () => { const t = $('#table-view'); t.hidden = !t.hidden; if (!t.hidden) renderTable(); });
  $('#table-close').addEventListener('click', () => { $('#table-view').hidden = true; });
  $('#table-filter').addEventListener('input', renderTable);
  document.querySelectorAll('#table-view th').forEach((th) => th.addEventListener('click', () => {
    sortDir = sortKey === th.dataset.k ? -sortDir : (th.dataset.k === 'deg' ? -1 : 1); sortKey = th.dataset.k; renderTable();
  }));
})();
