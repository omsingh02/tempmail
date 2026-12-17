(() => {
  const state = {
    addresses: [],
    selectedLocal: null,
    messages: [],
    selectedMsgId: null,
    detail: null,
    view: 'html',
    images: false,
    pendingDelete: null,
  };

  const el = (id) => document.getElementById(id);
  const statusText = el('status-text');
  const addrList = el('addr-list');
  const addrCount = el('addr-count');
  const addrEmpty = el('addr-empty');
  const inboxHeading = el('inbox-heading');
  const msgCount = el('msg-count');
  const msgList = el('msg-list');
  const msgEmpty = el('msg-empty');
  const readerEmpty = el('reader-empty');
  const reader = el('reader');
  const readerSubject = el('reader-subject');
  const readerFrom = el('reader-from');
  const readerTo = el('reader-to');
  const readerDate = el('reader-date');
  const readerSize = el('reader-size');
  const extractBar = el('extract-bar');
  const htmlFrame = el('html-frame');
  const textPre = el('text-pre');
  const tabHtml = el('tab-html');
  const tabText = el('tab-text');
  const tabRaw = el('tab-raw');
  const copyBodyBtn = el('copy-body-btn');
  const imagesBtn = el('images-btn');
  const live = el('live');

  const newDialog = el('new-dialog');
  const newForm = el('new-form');
  const newErr = el('new-err');
  const delDialog = el('del-dialog');
  const delPrompt = el('del-prompt');

  const timeFmt = new Intl.DateTimeFormat(undefined, {
    month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit', second: '2-digit',
  });

  function announce(msg) {
    live.textContent = '';
    requestAnimationFrame(() => { live.textContent = msg; });
  }

  function safeHttpUrl(raw) {
    try {
      const u = new URL(raw);
      return (u.protocol === 'https:' || u.protocol === 'http:') ? u.href : null;
    } catch {
      return null;
    }
  }

  function formatBytes(n) {
    if (!Number.isFinite(n)) return '-';
    if (n < 1024) return `${n} B`;
    return `${(n / 1024).toFixed(1)} KB`;
  }

  function formatTime(ms) {
    if (!ms) return '';
    return timeFmt.format(new Date(ms));
  }

  function minsLeft(expiresMs) {
    if (!expiresMs) return '';
    const m = Math.max(0, Math.round((expiresMs - Date.now()) / 60000));
    return m >= 60 ? `${Math.floor(m / 60)}h ${m % 60}m` : `${m}m`;
  }

  async function apiFetch(url, opts) {
    const res = await fetch(url, opts);
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
    return data;
  }

  async function copyText(str, label) {
    try {
      await navigator.clipboard.writeText(str);
      announce(`Copied ${label}`);
      statusText.textContent = `Copied ${label}`;
    } catch {
      statusText.textContent = 'Clipboard unavailable';
    }
  }

  function renderAddresses() {
    addrCount.textContent = String(state.addresses.length);
    addrEmpty.hidden = state.addresses.length > 0;
    const nodes = state.addresses.map((a) => {
      const li = document.createElement('li');
      li.className = 'addr-item';

      const sel = document.createElement('button');
      sel.type = 'button';
      sel.className = 'addr-select';
      if (a.local === state.selectedLocal) sel.setAttribute('aria-current', 'true');
      sel.addEventListener('click', () => selectAddress(a.local));

      const name = document.createElement('span');
      name.className = 'addr-name';
      name.textContent = a.address;

      const meta = document.createElement('span');
      meta.className = 'addr-meta';
      const parts = [`${a.messages} msg`, `${minsLeft(a.expires)} left`];
      if (a.expect) parts.push(a.expect);
      meta.textContent = parts.join(' · ');

      sel.append(name, meta);

      const acts = document.createElement('div');
      acts.className = 'addr-actions';

      const cp = document.createElement('button');
      cp.type = 'button';
      cp.textContent = 'Copy';
      cp.setAttribute('aria-label', `Copy ${a.address}`);
      cp.addEventListener('click', () => copyText(a.address, a.address));

      const del = document.createElement('button');
      del.type = 'button';
      del.textContent = 'Del';
      del.setAttribute('aria-label', `Delete ${a.address}`);
      del.addEventListener('click', () => {
        state.pendingDelete = a;
        delPrompt.textContent = `Delete ${a.address} and all its messages?`;
        delDialog.showModal();
      });

      acts.append(cp, del);
      li.append(sel, acts);
      return li;
    });
    addrList.replaceChildren(...nodes);

    const active = state.addresses.find((a) => a.local === state.selectedLocal);
    if (active) {
      inboxHeading.textContent = active.address;
      document.title = `${active.address} | tempmail`;
    } else {
      inboxHeading.textContent = 'Inbox';
      document.title = 'tempmail';
    }
  }

  function renderMessages() {
    msgCount.textContent = String(state.messages.length);
    if (!state.selectedLocal) {
      msgList.replaceChildren();
      msgEmpty.hidden = false;
      msgEmpty.textContent = state.addresses.length ? 'Select an address.' : 'No live addresses.';
      return;
    }
    msgEmpty.hidden = state.messages.length > 0;
    if (!state.messages.length) {
      msgEmpty.textContent = `Waiting for mail on ${state.selectedLocal}...`;
    }
    const nodes = state.messages.map((m) => {
      const li = document.createElement('li');
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'msg-btn';
      if (m.id === state.selectedMsgId) btn.setAttribute('aria-current', 'true');
      btn.addEventListener('click', () => selectMessage(m.id));

      const top = document.createElement('div');
      top.className = 'msg-top';

      const from = document.createElement('span');
      from.className = 'msg-from';
      from.textContent = m.from || '(unknown sender)';

      const tm = document.createElement('time');
      tm.className = 'msg-time';
      if (m.ts) tm.dateTime = new Date(m.ts).toISOString();
      tm.textContent = formatTime(m.ts);

      top.append(from, tm);

      const subj = document.createElement('div');
      subj.className = 'msg-subj';
      subj.textContent = m.subject || '(no subject)';

      btn.append(top, subj);

      if ((m.codes && m.codes.length) || (m.attachments && m.attachments.length)) {
        const badges = document.createElement('div');
        badges.className = 'msg-badges';
        for (const c of (m.codes || []).slice(0, 2)) {
          const b = document.createElement('span');
          b.className = 'badge';
          b.textContent = `code: ${c}`;
          badges.append(b);
        }
        if (m.attachments && m.attachments.length) {
          const b = document.createElement('span');
          b.className = 'badge';
          b.textContent = `${m.attachments.length} file${m.attachments.length > 1 ? 's' : ''}`;
          badges.append(b);
        }
        btn.append(badges);
      }

      li.append(btn);
      return li;
    });
    msgList.replaceChildren(...nodes);
  }

  function renderBody() {
    const d = state.detail;
    if (!d) return;
    if (state.view === 'html' && !d.has_html) state.view = 'text';

    tabHtml.disabled = !d.has_html;
    imagesBtn.hidden = state.view !== 'html' || state.images;
    tabHtml.setAttribute('aria-pressed', String(state.view === 'html'));
    tabText.setAttribute('aria-pressed', String(state.view === 'text'));
    tabRaw.setAttribute('aria-pressed', String(state.view === 'raw'));

    if (state.view === 'html') {
      textPre.hidden = true;
      htmlFrame.hidden = false;
      const target = `/api/messages/${encodeURIComponent(d.id)}/html${state.images ? '?images=1' : ''}`;
      if (htmlFrame.getAttribute('src') !== target) htmlFrame.setAttribute('src', target);
    } else {
      htmlFrame.hidden = true;
      textPre.hidden = false;
      textPre.textContent = state.view === 'raw' ? (d.raw_text || '') : (d.text || '(empty body)');
    }
  }

  function renderReader() {
    const d = state.detail;
    if (!d) {
      reader.hidden = true;
      readerEmpty.hidden = false;
      return;
    }
    readerEmpty.hidden = true;
    reader.hidden = false;

    readerSubject.textContent = d.subject || '(no subject)';
    readerFrom.textContent = d.from || '-';
    readerTo.textContent = d.to || '-';
    readerDate.textContent = d.date || formatTime(d.ts) || '-';
    readerSize.textContent = formatBytes(d.size);

    const chips = [];
    for (const c of d.codes || []) {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'chip chip-code';
      btn.textContent = `Copy code ${c}`;
      btn.addEventListener('click', () => copyText(c, `code ${c}`));
      chips.push(btn);
    }
    for (const pair of (d.links || []).slice(0, 3)) {
      const safe = safeHttpUrl(pair[0]);
      if (!safe) continue;
      const a = document.createElement('a');
      a.className = 'chip chip-link';
      a.href = safe;
      a.target = '_blank';
      a.rel = 'noopener noreferrer';
      a.textContent = pair[1] ? `${pair[1]} -> ${safe}` : safe;
      chips.push(a);
    }
    for (const att of d.attachments || []) {
      const span = document.createElement('span');
      span.className = 'chip chip-file';
      span.textContent = `${att.filename} (${formatBytes(att.size)})`;
      chips.push(span);
    }
    extractBar.hidden = chips.length === 0;
    extractBar.replaceChildren(...chips);

    state.view = d.has_html ? 'html' : 'text';
    state.images = false;
    renderBody();
  }

  async function selectMessage(mid) {
    state.selectedMsgId = mid;
    renderMessages();
    try {
      const meta = state.messages.find((m) => m.id === mid);
      const detail = await apiFetch(`/api/messages/${encodeURIComponent(mid)}`);
      if (state.selectedMsgId !== mid) return;
      state.detail = { ...meta, ...detail };
      renderReader();
    } catch (err) {
      statusText.textContent = err.message;
    }
  }

  async function loadMessages(local, keepSelection = true) {
    if (!local) {
      state.messages = [];
      state.selectedMsgId = null;
      state.detail = null;
      renderMessages();
      renderReader();
      return;
    }
    const prevCount = state.messages.length;
    const msgs = await apiFetch(`/api/messages?address=${encodeURIComponent(local)}`);
    if (local !== state.selectedLocal) return;
    state.messages = msgs;
    if (!keepSelection || !msgs.some((m) => m.id === state.selectedMsgId)) {
      state.selectedMsgId = msgs.length ? msgs[0].id : null;
      state.detail = null;
    } else if (msgs.length > prevCount && prevCount > 0) {
      announce(`${msgs.length - prevCount} new message`);
    }
    renderMessages();
    if (state.selectedMsgId && (!state.detail || state.detail.id !== state.selectedMsgId)) {
      await selectMessage(state.selectedMsgId);
    } else if (!state.selectedMsgId) {
      renderReader();
    }
  }

  async function selectAddress(local) {
    if (state.selectedLocal === local) return;
    state.selectedLocal = local;
    state.messages = [];
    state.selectedMsgId = null;
    state.detail = null;
    renderAddresses();
    renderMessages();
    renderReader();
    try {
      await loadMessages(local, false);
    } catch (err) {
      statusText.textContent = err.message;
    }
  }

  let busy = false;
  async function refresh(initial = false) {
    busy = true;
    try {
      const data = await apiFetch('/api/addresses');
      state.addresses = data.addresses || [];
      if (!state.selectedLocal || !state.addresses.some((a) => a.local === state.selectedLocal)) {
        const param = new URLSearchParams(location.search).get('address');
        const preferred = (initial && param && state.addresses.some((a) => a.local === param) && param)
          || (data.default_local && state.addresses.some((a) => a.local === data.default_local) && data.default_local)
          || (state.addresses[0] ? state.addresses[0].local : null);
        state.selectedLocal = preferred;
        state.selectedMsgId = null;
        state.detail = null;
      }
      renderAddresses();
      await loadMessages(state.selectedLocal, !initial);
      statusText.textContent = `Updated ${timeFmt.format(new Date())}`;
    } catch (err) {
      statusText.textContent = err.message;
    } finally {
      busy = false;
    }
  }

  el('refresh-btn').addEventListener('click', () => refresh(false));

  tabHtml.addEventListener('click', () => { state.view = 'html'; renderBody(); });
  tabText.addEventListener('click', () => { state.view = 'text'; renderBody(); });
  tabRaw.addEventListener('click', () => { state.view = 'raw'; renderBody(); });
  imagesBtn.addEventListener('click', () => { state.images = true; renderBody(); });
  copyBodyBtn.addEventListener('click', () => {
    if (state.detail) copyText(state.detail.text || '', 'message text');
  });

  el('new-btn').addEventListener('click', () => {
    newErr.hidden = true;
    newForm.reset();
    newDialog.showModal();
  });
  el('new-cancel').addEventListener('click', () => newDialog.close());
  newForm.addEventListener('submit', async (ev) => {
    ev.preventDefault();
    newErr.hidden = true;
    const fd = new FormData(newForm);
    try {
      const created = await apiFetch('/api/addresses', {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({
          label: (fd.get('label') || '').toString().trim() || null,
          expect: (fd.get('expect') || '').toString().trim().toLowerCase().replace(/^@/, '') || null,
          ttl_s: Number(fd.get('ttl_s') || 3600),
        }),
      });
      newDialog.close();
      state.selectedLocal = created.local;
      state.selectedMsgId = null;
      state.detail = null;
      await refresh(false);
      await copyText(created.address, created.address);
    } catch (err) {
      newErr.textContent = err.message;
      newErr.hidden = false;
    }
  });

  el('del-cancel').addEventListener('click', () => delDialog.close());
  el('del-form').addEventListener('submit', async (ev) => {
    ev.preventDefault();
    const target = state.pendingDelete;
    if (!target) return delDialog.close();
    try {
      await apiFetch(`/api/addresses/${encodeURIComponent(target.local)}`, { method: 'DELETE' });
      delDialog.close();
      if (state.selectedLocal === target.local) {
        state.selectedLocal = null;
        state.selectedMsgId = null;
        state.detail = null;
      }
      announce(`Deleted ${target.address}`);
      await refresh(false);
    } catch (err) {
      statusText.textContent = err.message;
      delDialog.close();
    }
  });

  refresh(true);
  setInterval(() => {
    if (!busy && document.visibilityState === 'visible') refresh(false);
  }, 4000);
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible') refresh(false);
  });
})();
