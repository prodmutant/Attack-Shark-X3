/* Lua scripts page: list, editor and console.
   The script runs server-side (attackshark/script.py); this page edits the
   source, says which script the normal settings run, and tails the log. */
'use strict';
(() => {
  // G HUB's own new-script template, so a new script looks the way it does there
  const TEMPLATE = 'function OnEvent(event, arg)\n' +
    '\tOutputLogMessage("Event: "..event.." Arg: "..arg.."\\n")\n' +
    'end\n';
  const SWALLOW = [[2, 'right'], [3, 'middle'], [4, 'back'], [5, 'forward']];

  let editing = null;          // {id?, name, source, consume}
  let saved = '';              // JSON of the editing record as last saved
  let logSeq = 0;
  let errLine = 0;

  /* ------------------------------------------------------------ list --- */
  function usedBy(snap, id) {
    const out = [];
    const sc = snap.scripts;
    if (sc.base === id) out.push('normal settings');
    for (const p of (snap.profiles && snap.profiles.list) || []) {
      if (p.script === id) out.push(p.name);
    }
    return out.join(', ') || 'nothing';
  }

  function renderScripts(snap) {
    const sc = snap.scripts;
    if (!sc) return;
    segment($('scon'), [['off', false], ['on', true]], sc.on,
            async (v) => { try { render(await api('/api/script/toggle', { on: v })); } catch (e) { toast(e.message); } },
            v => v === true);

    const base = $('scbase');
    base.textContent = '';
    base.append(new Option('no script', ''));
    for (const s of sc.list) base.append(new Option(s.name, s.id));
    base.value = sc.base || '';
    base.onchange = async () => {
      try { render(await api('/api/script/assign', { id: base.value })); } catch (e) { toast(e.message); }
    };

    renderStatus(sc.host);

    const body = $('scbody');
    body.textContent = '';
    $('sctable').hidden = !sc.list.length;
    for (const s of sc.list) {
      const tr = el('tr');
      const name = el('td', null, s.name);
      if (sc.host.running && sc.host.script_id === s.id) name.append(' ', el('span', 'tag', 'running'));
      const sw = (s.consume || []).map(b => (SWALLOW.find(x => x[0] === b) || [0, b])[1]);
      tr.append(name, el('td', null, usedBy(snap, s.id)), el('td', null, sw.join(', ') || 'nothing'));
      const act = el('td', 'pfacts');
      const e = el('button', 'mini', 'Edit');
      e.type = 'button';
      e.onclick = () => openEditor(s);
      const d = el('button', 'mini danger', 'Delete');
      d.type = 'button';
      d.onclick = async () => {
        if (!confirm(`Delete the script "${s.name}"?`)) return;
        try {
          render(await api('/api/script/delete', { id: s.id }));
          if (editing && editing.id === s.id) closeEditor(true);
        } catch (err) { toast(err.message); }
      };
      act.append(e, d);
      tr.append(act);
      body.append(tr);
    }

    const ref = $('scapi');
    if (!ref.childElementCount) {
      for (const [sig, what] of sc.api || []) {
        const tr = el('tr');
        tr.append(el('td', null, sig), el('td', null, what));
        ref.append(tr);
      }
    }
  }

  function renderStatus(h) {
    let txt;
    if (!h.available) txt = h.unavailable;
    else if (h.running) {
      txt = `running: ${h.script}` + (h.profile ? ` (profile ${h.profile})` : '');
      if (h.busy_ms > 1500) txt += ` · inside OnEvent for ${(h.busy_ms / 1000).toFixed(1)} s`;
      if (h.queued) txt += ` · ${h.queued} event(s) waiting`;
    } else txt = 'nothing running';
    if (h.error && !h.running) txt += ` · last error: ${h.error}`;
    $('scstatus').textContent = txt;
  }

  /* ---------------------------------------------------------- editor --- */
  function openEditor(s) {
    if (editing && dirty() && !confirm('Discard the unsaved changes?')) return;
    editing = JSON.parse(JSON.stringify(s || { name: 'New script', source: TEMPLATE, consume: [] }));
    saved = s ? snapshot() : '';
    $('sceditor').hidden = false;
    $('scname').value = editing.name;
    $('scsrc').value = editing.source;
    errLine = 0;
    const host = $('scconsume');
    host.textContent = '';
    for (const [b, label] of SWALLOW) {
      const tick = el('input');
      tick.type = 'checkbox';
      tick.dataset.btn = b;
      tick.checked = (editing.consume || []).includes(b);
      tick.onchange = refreshDirty;
      const lab = el('label', 'pfinline');
      lab.append(tick, ' ' + label);
      host.append(lab);
    }
    paint();
    refreshDirty();
    $('sceditor').scrollIntoView({ block: 'start', behavior: 'smooth' });
    $('scsrc').focus();
  }

  function closeEditor(force) {
    if (!force && dirty() && !confirm('Discard the unsaved changes?')) return;
    editing = null;
    $('sceditor').hidden = true;
  }

  function collect() {
    editing.name = $('scname').value.trim() || 'Untitled';
    editing.source = $('scsrc').value;
    editing.consume = [...$('scconsume').querySelectorAll('input:checked')].map(i => +i.dataset.btn);
    return editing;
  }
  const snapshot = () => JSON.stringify([editing.name, editing.source, editing.consume]);
  function dirty() {
    if (!editing) return false;
    const now = JSON.stringify([$('scname').value.trim() || 'Untitled', $('scsrc').value,
      [...$('scconsume').querySelectorAll('input:checked')].map(i => +i.dataset.btn)]);
    return now !== saved;
  }
  function refreshDirty() {
    $('sctitle').textContent = editing ? editing.name || 'Script' : 'Script';
    $('scdirty').textContent = !editing ? '' : !editing.id ? 'not saved yet' : dirty() ? 'unsaved changes' : '';
  }

  async function save(run) {
    if (!editing) return;
    collect();
    try {
      const snap = await api('/api/script/save', { script: editing, run });
      editing.id = snap.saved;
      saved = snapshot();
      errLine = 0;
      render(snap);
      toast(run ? 'saved and running' : 'saved', true);
    } catch (e) {
      // a failed "Save and run" still saved the text; only running was refused
      try {
        const snap = await api('/api/state');
        const mine = snap.scripts.list.find(x => x.name === editing.name && x.source === editing.source);
        if (mine) { editing.id = mine.id; saved = snapshot(); }
        render(snap);
      } catch (_) { /* keep the editor as it is */ }
      markError(e.message);
      toast(e.message);
    }
    refreshDirty();
    paint();
    pollLog();
  }

  function markError(msg) {
    const m = /^script:(\d+):/.exec(msg || '');
    errLine = m ? +m[1] : 0;
  }

  /* ----------------------------------------------------- highlighting --- */
  const KW = new Set(('and break do else elseif end false for function goto if in local nil not ' +
    'or repeat return then true until while').split(' '));
  const esc = (t) => t.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
  let apiNames = null;

  function highlight(src) {
    if (!apiNames) {
      apiNames = new Set(['OnEvent']);
      for (const [sig] of ((window.S && window.S.scripts && window.S.scripts.api) || []))
        for (const m of sig.matchAll(/([A-Z][A-Za-z]+)\(/g)) apiNames.add(m[1]);
      for (const n of ['ReleaseKey', 'PressAndReleaseKey', 'ReleaseMouseButton',
        'PressAndReleaseMouseButton', 'PressMacro', 'ReleaseMacro', 'AbortMacro',
        'SetMouseDPITableIndex', 'GetMouseSpeed', 'IncrementMouseSpeed',
        'DecrementMouseSpeed', 'MoveMouseToVirtual']) apiNames.add(n);
    }
    const re = /(--\[(=*)\[[\s\S]*?\]\2\]|--[^\n]*)|(\[(=*)\[[\s\S]*?\]\4\]|"(?:\\[\s\S]|[^"\\\n])*"?|'(?:\\[\s\S]|[^'\\\n])*'?)|(\b0[xX][0-9a-fA-F]+\b|\b\d+(?:\.\d*)?(?:[eE][+-]?\d+)?\b)|([A-Za-z_][A-Za-z0-9_]*)/g;
    let out = '', last = 0, m;
    while ((m = re.exec(src))) {
      out += esc(src.slice(last, m.index));
      const t = esc(m[0]);
      if (m[1]) out += `<span class="c">${t}</span>`;
      else if (m[3]) out += `<span class="s">${t}</span>`;
      else if (m[5]) out += `<span class="n">${t}</span>`;
      else if (KW.has(m[6])) out += `<span class="k">${t}</span>`;
      else if (apiNames.has(m[6])) out += `<span class="f">${t}</span>`;
      else out += t;
      last = re.lastIndex;
    }
    return out + esc(src.slice(last)) + '\n';
  }

  function paint() {
    const ta = $('scsrc');
    $('schl').innerHTML = highlight(ta.value);
    const n = ta.value.split('\n').length;
    let g = '';
    for (let i = 1; i <= n; i++) g += (i === errLine ? `<b>${i}</b>` : i) + '\n';
    $('scgut').innerHTML = g;
    sync();
  }
  function sync() {
    const ta = $('scsrc');
    $('schl').style.transform = `translate(${-ta.scrollLeft}px, ${-ta.scrollTop}px)`;
    $('scgut').scrollTop = ta.scrollTop;
  }

  const ta = $('scsrc');
  ta.addEventListener('input', () => { paint(); refreshDirty(); });
  ta.addEventListener('scroll', sync);
  ta.addEventListener('keydown', (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 's') {
      e.preventDefault();                       // G HUB: Ctrl+S is save and run
      save(true);
      return;
    }
    if (e.key === 'Tab' && !e.ctrlKey && !e.altKey) {
      e.preventDefault();
      const { selectionStart: a, selectionEnd: b, value: v } = ta;
      if (a === b && !e.shiftKey) {
        ta.setRangeText('\t', a, b, 'end');
      } else {                                  // indent / outdent the lines
        const start = v.lastIndexOf('\n', a - 1) + 1;
        const block = v.slice(start, b);
        const lines = block.split('\n');
        const next = e.shiftKey ? lines.map(l => l.replace(/^(\t| {1,4})/, ''))
          : lines.map(l => '\t' + l);
        ta.setRangeText(next.join('\n'), start, b, 'select');
      }
      paint(); refreshDirty();
    } else if (e.key === 'Enter') {              // keep the indentation
      e.preventDefault();
      const a = ta.selectionStart;
      const line = ta.value.slice(ta.value.lastIndexOf('\n', a - 1) + 1, a);
      let ind = /^[\t ]*/.exec(line)[0];
      if (/\b(then|do|else|function\b.*\)|repeat)\s*$/.test(line)) ind += '\t';
      ta.setRangeText('\n' + ind, a, ta.selectionEnd, 'end');
      paint(); refreshDirty();
    }
  });
  $('scname').addEventListener('input', refreshDirty);

  /* --------------------------------------------------------- console --- */
  function appendLog(lines) {
    const box = $('sclog');
    const atEnd = box.scrollHeight - box.scrollTop - box.clientHeight < 24;
    for (const l of lines) {
      if (l.kind === 'clear') { box.textContent = ''; continue; }
      const row = el('span', l.kind === 'out' ? null : l.kind);
      const lastCh = box.textContent.slice(-1);
      if (!box.textContent || lastCh === '\n') row.append(el('span', 't', l.t + '  '));
      row.append(l.text);
      box.append(row);
      if (l.kind === 'error') markError(l.text.replace(/^\[error\] /, ''));
    }
    while (box.childNodes.length > 1500) box.firstChild.remove();
    if (atEnd) box.scrollTop = box.scrollHeight;
    if (lines.some(l => l.kind === 'error') && editing) paint();
  }

  let polling = false;
  async function pollLog() {
    if (polling) return;
    polling = true;
    try {
      const r = await api('/api/script/log?since=' + logSeq);
      if (r.lines.length) {
        logSeq = r.lines[r.lines.length - 1].n;
        appendLog(r.lines);
      }
      renderStatus(r.host);
      // the running tag in the table follows the host, without a full render
      if (window.S && window.S.scripts &&
          (window.S.scripts.host.running !== r.host.running ||
           window.S.scripts.host.script_id !== r.host.script_id)) {
        window.S.scripts.host = r.host;
        renderScripts(window.S);
      }
    } catch (_) { /* server restarting */ }
    polling = false;
  }
  // Only while this page is in front: every poll is a Python thread competing
  // with the hook for the GIL (see the note in app.js).
  setInterval(() => {
    if (!document.hidden && document.body.dataset.page === 'scripts') pollLog();
  }, 700);
  document.addEventListener('asx:page', (e) => { if (e.detail === 'scripts') pollLog(); });

  /* --------------------------------------------------------- buttons --- */
  $('scnew').onclick = () => openEditor(null);
  $('scrun').onclick = () => save(true);
  $('scsave').onclick = () => save(false);
  $('scclose').onclick = () => closeEditor(false);
  $('scstop').onclick = async () => {
    try { render(await api('/api/script/stop', {})); pollLog(); } catch (e) { toast(e.message); }
  };
  $('scclear').onclick = () => { $('sclog').textContent = ''; };
  $('scexport').onclick = () => {
    if (!editing) return;
    collect();
    const a = el('a');
    a.href = URL.createObjectURL(new Blob([editing.source], { type: 'text/plain' }));
    a.download = (editing.name.replace(/[^\w.-]+/g, '_') || 'script') + '.lua';
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 1000);
  };
  $('scimport').onclick = () => $('scfile').click();
  $('scfile').onchange = async () => {
    const f = $('scfile').files[0];
    $('scfile').value = '';
    if (!f) return;
    const text = await f.text();
    openEditor(null);
    if (!editing) return;
    editing.name = f.name.replace(/\.(lua|txt)$/i, '');
    $('scname').value = editing.name;
    $('scsrc').value = text;
    paint(); refreshDirty();
  };
  window.addEventListener('beforeunload', (e) => {
    if (dirty()) { e.preventDefault(); e.returnValue = ''; }
  });

  /* ------------------------------------------- profile editor's field --- */
  // profiles.js owns the dialog; the script select is filled each time it opens
  const dlg = $('profedit');
  new MutationObserver(() => {
    if (!dlg.open) return;
    const sel = $('pfscript');
    const snap = window.S;
    sel.textContent = '';
    sel.append(new Option('same as normal settings', '__base'));
    sel.append(new Option('no script', ''));
    for (const s of (snap.scripts && snap.scripts.list) || []) sel.append(new Option(s.name, s.id));
    const cur = window.profileEditing ? window.profileEditing.script : null;
    sel.value = cur == null ? '__base' : cur;
  }).observe(dlg, { attributes: true, attributeFilter: ['open'] });

  // ?script=new opens the editor once the first snapshot is in (screenshots)
  let deep = new URLSearchParams(location.search).get('script');
  window.renderScripts = (snap) => {
    renderScripts(snap);
    if (deep) {
      const s = snap.scripts.list.find(x => x.name === deep);
      deep = null;
      openEditor(s || null);
    }
  };
})();
