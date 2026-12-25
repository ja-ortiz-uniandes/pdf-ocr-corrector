/* PDF OCR Corrector - frontend. Plain JS, no libraries, no network beyond
   this local server. Boxes are kept in normalised (0..1) page coordinates so
   zoom level never affects the saved result. */

'use strict';

const $ = (id) => document.getElementById(id);

const el = {
  file: $('file'), docname: $('docname'), banner: $('banner'),
  dropzone: $('dropzone'), pagewrap: $('pagewrap'), pageimg: $('pageimg'),
  overlay: $('overlay'), viewer: $('viewer'),
  pagenav: $('pagenav'), prev: $('prev'), next: $('next'),
  pageno: $('pageno'), pagecount: $('pagecount'),
  zoomgrp: $('zoomgrp'), zoomin: $('zoomin'), zoomout: $('zoomout'),
  zoomval: $('zoomval'), fitw: $('fitw'),
  wholepage: $('wholepage'), save: $('save'),
  showhidden: $('showhidden'), hiddenlbl: $('hiddenlbl'),
  lang: $('lang'), psm: $('psm'), ocrdpi: $('ocrdpi'),
  binarize: $('binarize'), invert: $('invert'), replace: $('replace'),
  tessinfo: $('tessinfo'), boxlist: $('boxlist'), status: $('status'),
  updatebar: $('updatebar'), updatemsg: $('updatemsg'), updatenow: $('updatenow'),
  updatelater: $('updatelater'), updatenotes: $('updatenotes'),
};

const RENDER_DPI = 150;
const ZOOMS = [0.35, 0.5, 0.65, 0.8, 1, 1.25, 1.5, 2, 2.5, 3];

const state = {
  doc: null,          // {doc_id, filename, pages:[...]}
  page: 0,            // 0-based
  zoom: 1,
  boxes: [],          // {id, page, rect:{x0,y0,x1,y1}, text, busy, preview, existing, err}
  selected: null,     // box id
  nextId: 1,
  tesseract: null,
  saved: true,
  saving: false,
  update: null,       // the newer version on offer, from /api/update
  updating: false,
  boot: null,         // changes when the app restarts
  revision: 0,        // goes up with every edit, so a save can tell if it is outdated
  hidden: [],         // hidden text objects on the current page, from /api/hidden
  hiddenPage: null,   // which page state.hidden belongs to
  hiddenDoc: null,    // which document state.hidden belongs to
  hiddenCache: {},    // page -> spans, so paging back is instant and silent
  untraceable: 0,     // hidden chars that cannot be outlined (clip-mode text)
};

/* ------------------------------------------------------------------ utils */

function status(msg, spinning) {
  el.status.innerHTML = (spinning ? '<span class="spin"></span> ' : '') + escapeHtml(msg);
}

function banner(msg, kind) {
  if (!msg) { el.banner.hidden = true; return; }
  el.banner.hidden = false;
  el.banner.className = 'banner' + (kind ? ' ' + kind : '');
  el.banner.textContent = msg;
}

function trim(s, max) {
  const flat = String(s).replace(/\s+/g, ' ').trim();
  return flat.length > max ? flat.slice(0, max) + '…' : flat;
}

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, (c) => (
    { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]
  ));
}

/* Call after every change to the regions. */
function touch() {
  state.revision++;
  state.saved = false;
}

/* Take the caret out of whatever field has it. Outlines and boxes are not
   focusable, so clicking one would otherwise leave Delete acting on that field. */
function leaveField() {
  const active = document.activeElement;
  if (active && active !== document.body) active.blur();
}

async function api(path, opts) {
  const res = await fetch(path, opts);
  const ctype = res.headers.get('content-type') || '';
  let body = null;
  if (ctype.includes('application/json')) body = await res.json();
  if (!res.ok) {
    const msg = (body && (body.message || body.error)) || res.statusText || ('HTTP ' + res.status);
    throw new Error(msg);
  }
  return body;
}

/* ------------------------------------------------------------------ health */

(async function health() {
  try {
    const h = await api('/api/health');
    state.tesseract = h.tesseract;
    state.boot = h.boot;
    if (h.tesseract.available) {
      el.tessinfo.textContent = `Tesseract ${h.tesseract.version} - ${h.tesseract.langs.length} language(s)`;
      const langs = h.tesseract.langs.length ? h.tesseract.langs : ['eng'];
      el.lang.innerHTML = langs.map((l) => `<option value="${l}">${l}</option>`).join('');
      // Prefer English, then Spanish, else first available.
      el.lang.value = langs.includes('eng') ? 'eng' : (langs.includes('spa') ? 'spa' : langs[0]);
    } else {
      el.tessinfo.textContent = 'Tesseract not found';
      el.lang.innerHTML = '<option value="eng">eng</option>';
      banner('Tesseract, the program that reads text, was not found, so boxes cannot be read. '
        + 'Close the app and open it with its start script, which downloads it.', 'err');
    }
  } catch (err) {
    el.tessinfo.textContent = 'health check failed: ' + err.message;
  }
})();

/* ------------------------------------------------------------------ update */

const UPDATE_POLL_MS = 1000;
const UPDATE_LIMIT_MS = 20 * 60 * 1000;   // a new Tesseract is a large download

function showUpdate(msg, buttons) {
  el.updatemsg.textContent = msg;
  el.updatenow.hidden = !(buttons && state.update.installable);
  el.updatelater.hidden = !buttons;
  el.updatebar.hidden = false;
}

(async function checkUpdate() {
  if (!el.updatebar) return;
  try {
    const u = await api('/api/update');
    if (!u.available) return;
    state.update = u;
    el.updatenotes.href = u.url;
    showUpdate(u.installable
      ? `Version ${u.latest} is available. You have ${u.current}.`
      : `Version ${u.latest} is available. You have ${u.current}. `
        + 'This copy is managed with git, so update it with git pull.', true);
  } catch (_) { /* no update to offer */ }
})();

/* Nothing on the page may be edited meanwhile: the restart would lose it. */
function setUpdating(on) {
  state.updating = on;
  document.querySelectorAll('header, main').forEach((n) => { n.inert = on; });
}

function reloadPage() { location.reload(); }

async function installUpdate() {
  if (state.updating) return;
  if (state.saving) { showUpdate('Wait for the PDF to be saved, then update.', true); return; }
  if (!state.saved && state.boxes.length
      && !confirm('The regions you have not saved yet will be lost. Update anyway?')) return;
  const { latest } = state.update;
  setUpdating(true);
  showUpdate(`Downloading version ${latest}…`, false);
  try {
    await api('/api/update', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ version: latest }),
    });
  } catch (err) {
    setUpdating(false);
    showUpdate(`The update failed: ${err.message}. Your version still works as before.`, true);
    return;
  }

  showUpdate('Installing and restarting. This usually takes a few seconds, but can take '
    + 'several minutes. This page reloads by itself.', false);
  const giveUp = Date.now() + UPDATE_LIMIT_MS;
  while (Date.now() < giveUp) {
    await new Promise((r) => setTimeout(r, UPDATE_POLL_MS));
    let h;
    try { h = await api('/api/health'); } catch (_) { continue; }   // still restarting
    if (h.boot === state.boot) continue;
    if (h.version === latest) {
      state.saved = true;      // already agreed to above, so do not ask again
      reloadPage();
      return;
    }
    state.boot = h.boot;
    setUpdating(false);
    showUpdate('The update could not be installed, so you still have the version you had.', true);
    return;
  }
  showUpdate('The app has not come back. Close its window, if there is one, and start it again.',
    false);
}

if (el.updatebar) {
  el.updatenow.addEventListener('click', installUpdate);
  el.updatelater.addEventListener('click', () => { el.updatebar.hidden = true; });
}

/* ------------------------------------------------------------------ upload */

el.file.addEventListener('change', () => {
  if (el.file.files.length) loadPdf(el.file.files[0]);
  el.file.value = '';
});

['dragenter', 'dragover'].forEach((evt) => el.viewer.addEventListener(evt, (e) => {
  e.preventDefault();
  el.dropzone.classList.add('hot');
}));
['dragleave', 'drop'].forEach((evt) => el.viewer.addEventListener(evt, () => {
  el.dropzone.classList.remove('hot');
}));
el.viewer.addEventListener('drop', (e) => {
  e.preventDefault();
  const f = e.dataTransfer.files[0];
  if (f) loadPdf(f);
});

async function loadPdf(file) {
  if (!state.saved && !confirm('Discard the regions you have not saved yet?')) return;
  status('uploading ' + file.name, true);
  banner('');
  try {
    const fd = new FormData();
    fd.append('pdf', file);
    const doc = await api('/api/upload', { method: 'POST', body: fd });
    state.doc = doc;
    state.boxes = [];
    state.selected = null;
    state.nextId = 1;
    touch();              // a save still running belongs to the previous document
    state.saved = true;
    state.page = 0;
    // Belongs to the document that was just replaced. Clearing hiddenPage also
    // matters for showPage(0) below: its same-page guard would otherwise treat
    // the new document's page 0 as the page already on screen.
    state.hidden = [];
    state.hiddenPage = null;
    state.hiddenDoc = null;
    state.hiddenCache = {};
    state.untraceable = 0;

    el.docname.textContent = doc.filename;
    el.pagecount.textContent = doc.pages.length;
    el.pageno.max = doc.pages.length;
    el.dropzone.hidden = true;
    el.pagewrap.hidden = false;
    el.pagenav.hidden = el.zoomgrp.hidden = false;
    el.wholepage.hidden = el.save.hidden = false;
    if (el.hiddenlbl) el.hiddenlbl.hidden = false;

    showPage(0);
    fitWidth();
    renderList();
    status(`${doc.pages.length} page(s) loaded`);
  } catch (err) {
    status('upload failed');
    banner('Upload failed: ' + err.message, 'err');
  }
}

/* ------------------------------------------------------------------ paging */

function showPage(n) {
  if (!state.doc) return;
  n = Math.max(0, Math.min(state.doc.pages.length - 1, n));
  el.pageno.value = n + 1;   // snap a typed out-of-range number back
  // A no-op page change must stay a no-op. The clamp above turns Left on page 1
  // (and any out-of-range page number) into "the page you are already on", and
  // re-running the body from there re-fetched the render, dropped every hidden
  // outline until /api/hidden answered again, and rebuilt the whole card list.
  if (n === state.page && state.hiddenPage === n) return;
  state.page = n;
  el.overlay.querySelectorAll('.ghost').forEach((g) => g.remove());   // backstop
  el.pageimg.src = `/api/page/${state.doc.doc_id}/${n}.png?dpi=${RENDER_DPI}`;
  el.prev.disabled = n === 0;
  el.next.disabled = n === state.doc.pages.length - 1;
  drawBoxes();
  // renderList() is deliberately not called here: nothing in a card depends on
  // which page is being viewed, so rebuilding it only destroyed live textareas
  // and scrolled the list back to the top.
  loadHidden(n);
}

/* ------------------------------------------------- existing hidden text */

async function loadHidden(pageNo) {
  const docId = state.doc.doc_id;
  const outdated = () => state.hiddenDoc !== docId || state.hiddenPage !== pageNo;
  state.hiddenPage = pageNo;
  state.hiddenDoc = docId;

  // Outlines are positioned in the current page's coordinates, so keeping the
  // previous page's on screen while waiting would put them in the wrong place.
  // They are cached per page instead: only the first visit to a page can blink,
  // and /api/hidden is slow enough on a scan (burial probes) for that to matter.
  const cached = state.hiddenCache[pageNo];
  state.hidden = cached ? cached.spans : [];
  state.untraceable = cached ? cached.untraceable : 0;
  drawHidden();
  if (cached) return;

  try {
    const out = await api(`/api/hidden/${docId}/${pageNo}`);
    // Both halves matter: a new upload resets to page 0, so checking the page
    // alone lets a reply about the *previous* document through, and clicking one
    // of its outlines then writes the old file's text at the old file's
    // coordinates into the new file.
    if (outdated()) return;
    state.hidden = out.spans || [];
    state.untraceable = out.untraceable_chars || 0;
    state.hiddenCache[pageNo] = {
      spans: state.hidden, untraceable: state.untraceable,
    };
    drawHidden();
    if (state.hidden.length || state.untraceable) {
      let msg = `${state.hidden.length} hidden text object(s) on this page`;
      if (state.untraceable) {
        msg += `; ~${state.untraceable} character(s) cannot be outlined (clip-mode`
          + ' text) - draw a box over those by hand';
      }
      status(msg);
    }
  } catch (err) {
    if (outdated()) return;
    status('could not read hidden text: ' + err.message);
  }
}

function drawHidden() {
  el.overlay.querySelectorAll('.hx').forEach((n) => n.remove());
  // Guard against a stale cached index.html lacking the toggle: better to lose
  // the outlines than to throw and take the whole script down.
  if (!el.showhidden || !el.showhidden.checked) return;

  state.hidden.forEach((span, i) => {
    const d = document.createElement('div');
    d.className = 'hx';
    d.dataset.hidden = i;
    // Grey out ones already claimed by a region, so it is obvious what is queued.
    if (state.boxes.some((b) => b.page === state.page && b.sourceKey === spanKey(span))) {
      d.classList.add('used');
    }
    Object.assign(d.style, {
      left: span.rect.x0 * 100 + '%', top: span.rect.y0 * 100 + '%',
      width: (span.rect.x1 - span.rect.x0) * 100 + '%',
      height: (span.rect.y1 - span.rect.y0) * 100 + '%',
    });
    const why = {
      invisible: 'invisible text layer',
      transparent: 'fully transparent text',
      white: 'white-on-white text',
      'behind image': 'text painted behind the scan image',
    }[span.kind] || 'hidden text';
    d.title = `Hidden text (${why}): ${trim(span.text, 120)}`
      + '\nClick to load it for correction, or to delete it.';
    el.overlay.appendChild(d);
  });
}

if (el.showhidden) el.showhidden.addEventListener('change', drawHidden);

/* Identity of a hidden span. The backend's seqno when it has one, otherwise the
   text plus its position - never the text alone, or two spans holding the same
   string collapse onto one and the second becomes unreachable. */
function spanKey(span) {
  if (span.id != null) return 's' + span.id;
  return [span.text, span.rect.x0.toFixed(4), span.rect.y0.toFixed(4)].join('|');
}

function addFromHidden(span) {
  // Already queued? Just select it instead of stacking duplicates.
  const existing = state.boxes.find(
    (b) => b.page === state.page && b.sourceKey === spanKey(span));
  if (existing) {
    select(existing.id);
    return;
  }
  const box = {
    id: state.nextId++,
    page: state.page,
    rect: span.rect,
    text: span.text,           // prefilled: usually a typo fix, no OCR needed
    sourceKey: spanKey(span),
    busy: false,
    preview: null,
    existingInvisible: span.text,
    existingVisible: '',
    existingKept: '',
    sticksOut: false,
    replace: true,             // the point is to get rid of this object
    deleteOnly: false,
    fromHidden: true,
    err: null,
  };
  state.boxes.push(box);
  touch();
  state.selected = box.id;
  drawBoxes();
  drawHidden();
  renderList();
  // Deliberately not focusing the text field: with focus outside it, Delete stays
  // free as "drop this text", which is the fast path when clearing a bad layer.
  // Click into the field when you actually want to correct the wording.
  status('picked up hidden text - press Delete to drop it, or click the field to edit');
}

el.prev.addEventListener('click', () => showPage(state.page - 1));
el.next.addEventListener('click', () => showPage(state.page + 1));
el.pageno.addEventListener('change', () => showPage((parseInt(el.pageno.value, 10) || 1) - 1));

/* ------------------------------------------------------------------ zoom */

function applyZoom() {
  const page = state.doc.pages[state.page];
  const basePx = page.width * (RENDER_DPI / 72);
  el.pagewrap.style.width = Math.round(basePx * state.zoom) + 'px';
  el.zoomval.textContent = Math.round(state.zoom * 100) + '%';
}

function stepZoom(dir) {
  let i = ZOOMS.findIndex((z) => z >= state.zoom - 1e-6);
  if (i < 0) i = ZOOMS.length - 1;
  i = Math.max(0, Math.min(ZOOMS.length - 1, i + dir));
  state.zoom = ZOOMS[i];
  applyZoom();
}

function fitWidth() {
  const page = state.doc.pages[state.page];
  const basePx = page.width * (RENDER_DPI / 72);
  const avail = el.viewer.clientWidth - 40;
  state.zoom = Math.max(0.1, Math.min(3, avail / basePx));
  applyZoom();
}

el.zoomin.addEventListener('click', () => stepZoom(1));
el.zoomout.addEventListener('click', () => stepZoom(-1));
el.fitw.addEventListener('click', fitWidth);
el.pageimg.addEventListener('load', () => { if (state.doc) applyZoom(); });

/* ------------------------------------------------------------------ drawing */

let drag = null;
/* Set while renderList() puts the caret back, so the textarea's focus listener
   knows not to move the selection. */
let restoringCaret = false;

/* Drop a gesture: the ghost goes, and so does `drag` itself. A stale non-null
   `drag` is the real damage, because the next plain click on the page would be
   treated as the end of the abandoned drag and create a phantom region, which
   then runs OCR and gets written on save. */
function endDrag() {
  if (!drag) return;
  if (drag.ghost) drag.ghost.remove();
  drag = null;
}

el.overlay.addEventListener('pointercancel', endDrag);
el.overlay.addEventListener('lostpointercapture', endDrag);

el.overlay.addEventListener('pointerdown', (e) => {
  if (e.button !== 0 || !state.doc) return;
  leaveField();
  if (e.target.closest('.bx')) return;   // clicking an existing box selects it
  endDrag();   // a second pointer must not orphan the first gesture's ghost
  const onHidden = e.target.closest('.hx');
  const r = el.overlay.getBoundingClientRect();
  drag = {
    x0: (e.clientX - r.left) / r.width,
    y0: (e.clientY - r.top) / r.height,
    x1: (e.clientX - r.left) / r.width,
    y1: (e.clientY - r.top) / r.height,
    // Remember the outline under the pointer: a tap picks it up, while an actual
    // drag still means "draw a new box", even when it starts over an outline.
    hiddenIndex: onHidden ? Number(onHidden.dataset.hidden) : null,
    ghost: document.createElement('div'),
  };
  drag.ghost.className = 'ghost';
  el.overlay.appendChild(drag.ghost);
  el.overlay.setPointerCapture(e.pointerId);
  e.preventDefault();
});

el.overlay.addEventListener('pointermove', (e) => {
  if (!drag) return;
  const r = el.overlay.getBoundingClientRect();
  drag.x1 = Math.max(0, Math.min(1, (e.clientX - r.left) / r.width));
  drag.y1 = Math.max(0, Math.min(1, (e.clientY - r.top) / r.height));
  const rect = normRect(drag);
  Object.assign(drag.ghost.style, {
    left: rect.x0 * 100 + '%', top: rect.y0 * 100 + '%',
    width: (rect.x1 - rect.x0) * 100 + '%', height: (rect.y1 - rect.y0) * 100 + '%',
  });
});

el.overlay.addEventListener('pointerup', (e) => {
  if (!drag) return;
  const r = el.overlay.getBoundingClientRect();
  const rect = normRect(drag);
  const hiddenIndex = drag.hiddenIndex;
  endDrag();
  if (el.overlay.hasPointerCapture && el.overlay.hasPointerCapture(e.pointerId)) {
    el.overlay.releasePointerCapture(e.pointerId);
  }
  // Ignore accidental clicks / hairline drags.
  if ((rect.x1 - rect.x0) * r.width < 6 || (rect.y1 - rect.y0) * r.height < 6) {
    if (hiddenIndex != null && state.hidden[hiddenIndex]) {
      addFromHidden(state.hidden[hiddenIndex]);
    } else {
      select(null);
    }
    return;
  }
  addBox(rect);
});

function normRect(d) {
  return {
    x0: Math.min(d.x0, d.x1), y0: Math.min(d.y0, d.y1),
    x1: Math.max(d.x0, d.x1), y1: Math.max(d.y0, d.y1),
  };
}

el.wholepage.addEventListener('click', () => {
  addBox({ x0: 0.02, y0: 0.02, x1: 0.98, y1: 0.98 }, 3);
});

/* ------------------------------------------------------------------ boxes */

function addBox(rect, psmOverride) {
  const box = {
    id: state.nextId++,
    page: state.page,
    rect,
    text: '',
    busy: true,
    preview: null,
    existingInvisible: '',
    existingVisible: '',
    existingKept: '',
    sticksOut: false,
    replace: el.replace.checked,   // per box, seeded from the global setting
    deleteOnly: false,
    fromHidden: false,
    sourceKey: null,
    edited: false,             // typed into since the last OCR run started
    err: null,
  };
  state.boxes.push(box);
  touch();
  select(box.id);
  drawBoxes();
  renderList();
  runOcr(box, psmOverride);
}

async function runOcr(box, psmOverride) {
  box.busy = true;
  box.edited = false;
  box.err = null;
  renderList();
  status(`OCR on region #${indexOf(box)}`, true);
  try {
    const out = await api('/api/ocr', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        doc_id: state.doc.doc_id,
        page: box.page,
        rect: box.rect,
        lang: el.lang.value,
        psm: parseInt(psmOverride || el.psm.value, 10),
        ocr_dpi: parseInt(el.ocrdpi.value, 10),
        binarize: el.binarize.checked,
        invert: el.invert.checked,
      }),
    });
    if (!state.boxes.includes(box)) return;   // discarded, or another file was opened
    // The field stays editable while OCR runs, so typing can beat the reply. What
    // was typed wins; "Re-OCR" is how to ask for the reading again.
    const read = out.text || '';
    if (!box.edited) box.text = read;
    touch();
    box.preview = out.preview;
    box.existingInvisible = out.existing_invisible_text || '';
    box.existingVisible = out.existing_visible_text || '';
    box.existingKept = out.existing_kept_text || '';
    box.sticksOut = !!out.existing_invisible_sticks_out;
    if (box.edited && read && read !== box.text) {
      status(`region #${indexOf(box)} read, your text kept`);
    } else {
      status(box.text ? `region #${indexOf(box)} read`
        : `region #${indexOf(box)}: nothing found`);
    }
  } catch (err) {
    if (!state.boxes.includes(box)) return;
    box.err = err.message;
    status('OCR failed');
  } finally {
    box.busy = false;
    const typingElsewhere = document.activeElement
      && document.activeElement.tagName === 'TEXTAREA';
    drawBoxes();
    renderList();
    // Editing the result is the next step, so put the caret there - unless the
    // user is already typing in another region.
    if (state.selected === box.id && state.boxes.includes(box) && !typingElsewhere) {
      focusBox(box.id);
    }
  }
}

function indexOf(box) {
  return state.boxes.indexOf(box) + 1;
}

function select(id) {
  if (state.selected === id) return;   // never rebuild for a no-op selection
  state.selected = id;
  drawBoxes();
  markSelection();
  if (id != null) {
    const card = el.boxlist.querySelector(`.card[data-id="${id}"]`);
    if (card) card.scrollIntoView({ block: 'nearest' });
  }
}

/* Selection changes only toggle classes. Rebuilding the card list here would
   destroy the textarea the user just clicked, taking focus with it. */
function markSelection() {
  el.boxlist.querySelectorAll('.card').forEach((n) => {
    n.classList.toggle('sel', Number(n.dataset.id) === state.selected);
  });
}

function focusBox(id) {
  const ta = el.boxlist.querySelector(`.card[data-id="${id}"] textarea`);
  if (ta) ta.focus();
}

/* Mark a region as "delete the old text, write nothing". The text is kept in the
   field, struck through, so the decision stays reversible via "Keep text". */
function markDeleteOnly(id) {
  const box = state.boxes.find((b) => b.id === id);
  if (!box || box.deleteOnly) return;
  box.deleteOnly = true;
  box.replace = true;
  touch();
  renderList();
  status(`region #${indexOf(box)} will be deleted, nothing written`);
}

function removeBox(id) {
  const i = state.boxes.findIndex((b) => b.id === id);
  if (i < 0) return;
  state.boxes.splice(i, 1);
  if (state.selected === id) state.selected = null;
  const nothingToLose = state.boxes.length === 0;
  touch();
  state.saved = nothingToLose;
  drawBoxes();
  drawHidden();     // an outline may no longer be claimed
  renderList();
}

function drawBoxes() {
  el.overlay.querySelectorAll('.bx').forEach((n) => n.remove());
  state.boxes.forEach((b, i) => {
    if (b.page !== state.page) return;
    const d = document.createElement('div');
    d.className = 'bx' + (b.id === state.selected ? ' sel' : '') + (b.busy ? ' pending' : '');
    d.dataset.id = b.id;
    Object.assign(d.style, {
      left: b.rect.x0 * 100 + '%', top: b.rect.y0 * 100 + '%',
      width: (b.rect.x1 - b.rect.x0) * 100 + '%',
      height: (b.rect.y1 - b.rect.y0) * 100 + '%',
    });
    const tag = document.createElement('span');
    tag.className = 'tag';
    tag.textContent = i + 1;
    d.appendChild(tag);
    d.addEventListener('pointerdown', (e) => {
      e.stopPropagation();
      leaveField();
      select(b.id);
    });
    el.overlay.appendChild(d);
  });
}

function renderList() {
  // A rebuild throws away the live DOM, so remember where the caret was and
  // put it back afterwards - OCR finishing on one box must not interrupt
  // typing in another.
  let caret = null;
  const active = document.activeElement;
  if (active && active.tagName === 'TEXTAREA') {
    const card = active.closest('.card');
    if (card) {
      caret = {
        id: Number(card.dataset.id),
        start: active.selectionStart,
        end: active.selectionEnd,
      };
    }
  }

  if (!state.boxes.length) {
    el.boxlist.innerHTML = '<p class="muted pad">No regions yet. Drag a box on the page.</p>';
    el.save.disabled = true;
    return;
  }
  el.save.disabled = state.saving;
  el.boxlist.innerHTML = '';

  state.boxes.forEach((b, i) => {
    const card = document.createElement('div');
    card.className = 'card' + (b.id === state.selected ? ' sel' : '')
      + (b.deleteOnly ? ' delonly' : '');
    card.dataset.id = b.id;

    const head = document.createElement('div');
    head.className = 'card-head';
    head.innerHTML = `<span class="num${b.fromHidden ? ' hidden-src' : ''}">${i + 1}</span>`
      + `<span>page ${b.page + 1}${b.fromHidden ? ' · existing text' : ''}</span>`
      + `<span class="grow">${b.busy ? '<span class="spin"></span> reading…' : ''}</span>`;

    const goto = document.createElement('button');
    goto.textContent = 'Go';
    goto.title = 'Jump to this region';
    goto.addEventListener('click', () => {
      if (state.page !== b.page) showPage(b.page);
      select(b.id);
    });

    const redo = document.createElement('button');
    redo.textContent = 'Re-OCR';
    redo.title = 'Run OCR again with the current settings';
    redo.disabled = b.busy;
    redo.addEventListener('click', () => runOcr(b));

    const only = document.createElement('button');
    only.textContent = b.deleteOnly ? 'Keep text' : 'Delete only';
    only.title = b.deleteOnly
      ? 'Go back to writing text here'
      : 'Just remove the old text in this area and write nothing (shortcut: Delete)';
    only.addEventListener('click', () => {
      b.deleteOnly = !b.deleteOnly;
      b.replace = b.replace || b.deleteOnly;
      touch();
      renderList();
    });

    const del = document.createElement('button');
    del.className = 'del';
    del.textContent = 'Discard';
    del.title = 'Forget this region, changes nothing in the PDF (shortcut: Shift+Delete)';
    del.addEventListener('click', () => removeBox(b.id));

    head.append(goto, redo, only, del);
    card.appendChild(head);

    if (b.preview) {
      const img = document.createElement('img');
      img.className = 'crop';
      img.src = b.preview;
      img.alt = 'selected region';
      card.appendChild(img);
    }

    const ta = document.createElement('textarea');
    ta.value = b.text;
    ta.disabled = b.deleteOnly;
    ta.placeholder = b.busy ? 'running OCR…'
      : (b.deleteOnly ? 'old text will be deleted, nothing written'
        : 'text to embed at this box');
    ta.spellcheck = false;
    ta.addEventListener('input', () => {
      b.text = ta.value;
      b.edited = true;   // an OCR reply must not overwrite what was typed here
      touch();
    });
    ta.addEventListener('focus', () => { if (!restoringCaret) select(b.id); });
    card.appendChild(ta);

    if (b.err) {
      const note = document.createElement('div');
      note.className = 'note warn';
      note.textContent = 'OCR error: ' + b.err;
      card.appendChild(note);
    } else {
      if (b.existingInvisible) {
        const wrap = document.createElement('div');
        wrap.className = 'note';

        const chk = document.createElement('label');
        chk.className = 'note-check';
        const cb = document.createElement('input');
        cb.type = 'checkbox';
        cb.checked = b.replace;
        cb.disabled = b.deleteOnly;   // deleting is the entire point of that mode
        cb.addEventListener('change', () => { b.replace = cb.checked; touch(); });
        chk.append(cb, document.createTextNode(' Delete the old OCR text here'));
        wrap.appendChild(chk);

        const detail = document.createElement('div');
        detail.textContent = b.fromHidden
          ? 'Loaded from the PDF: ' + trim(b.existingInvisible, 80)
            + ' - edit it above to correct it, or use "Delete only" to drop it.'
          : 'Wrong OCR text hidden here: ' + trim(b.existingInvisible, 80)
            + ' - invisible, so deleting it changes nothing on the page.';
        wrap.appendChild(detail);
        card.appendChild(wrap);

        if (b.sticksOut) {
          const more = document.createElement('div');
          more.className = 'note warn';
          more.textContent = 'This old text continues outside your box, and all of it will be '
            + 'deleted: "' + trim(b.existingInvisible, 400) + '". To keep the rest searchable, '
            + 'discard this region and click the purple outline instead: that loads the '
            + 'whole line for you to correct.';
          card.appendChild(more);
        }
      }
      if (b.existingKept) {
        const note = document.createElement('div');
        note.className = 'note';
        note.textContent = 'Old hidden text that is mostly outside your box will be kept: '
          + trim(b.existingKept, 120)
          + ' - to replace it, make the box bigger or click its purple outline.';
        card.appendChild(note);
      }
      if (b.existingVisible) {
        const note = document.createElement('div');
        note.className = 'note';
        note.textContent = 'This area also has visible text, which is always kept: '
          + trim(b.existingVisible, 70)
          + ' - if it is already correct, this region may not need a correction.';
        card.appendChild(note);
      }
    }

    card.addEventListener('pointerdown', (e) => {
      if (e.target.tagName !== 'TEXTAREA') select(b.id);
    });
    el.boxlist.appendChild(card);
  });

  if (caret) {
    const ta = el.boxlist.querySelector(`.card[data-id="${caret.id}"] textarea`);
    if (ta) {
      // The focus listener selects the box it belongs to, which is right for a
      // real click and wrong here: putting the caret back where it was must not
      // move the selection. Without this flag, drawing a box while editing an
      // earlier region handed the selection straight back to that region, and
      // the next keystrokes went into its text instead of the new box's.
      restoringCaret = true;
      try {
        ta.focus();
        try { ta.setSelectionRange(caret.start, caret.end); } catch (_) { /* ignore */ }
      } finally {
        restoringCaret = false;
      }
      markSelection();
    }
  }
}

/* ------------------------------------------------------------------ save */

el.save.addEventListener('click', async () => {
  const boxes = state.boxes
    .filter((b) => b.deleteOnly || b.text.trim())
    .map((b) => ({
      page: b.page,
      rect: b.rect,
      text: b.deleteOnly ? '' : b.text,
      replace: b.replace,
      delete_only: !!b.deleteOnly,
    }));

  if (!boxes.length) {
    banner(state.boxes.some((b) => b.busy)
      ? 'Nothing to save yet - wait for the regions to finish being read.'
      : 'Nothing to save - every region is empty.', 'err');
    return;
  }
  const reading = state.boxes.filter((b) => b.busy).length;
  const empty = state.boxes.filter((b) => !b.busy && !b.deleteOnly && !b.text.trim()).length;
  const revision = state.revision;
  state.saving = true;
  el.save.disabled = true;
  status('writing PDF', true);
  try {
    const out = await api('/api/save', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        doc_id: state.doc.doc_id,
        boxes,
        replace_existing: el.replace.checked,
      }),
    });
    // Anything edited while the save was running is not in the file.
    const complete = state.revision === revision && !reading;
    if (complete) state.saved = true;
    let msg = `Saved ${out.boxes_applied} region(s), ${out.lines_written} line(s) of invisible text.`;
    if (out.boxes_deleted_only) {
      msg += ` ${out.boxes_deleted_only} region(s) were delete-only.`;
    }
    if (out.chars_removed) {
      msg += ` Deleted ${out.chars_removed} character(s) of old hidden text`
        + ' (the page still looks the same).';
    }
    if (out.lines_protected) {
      msg += ` ${out.lines_protected} hidden line(s) were kept because visible text`
        + ' overlaps them.';
    }
    if (out.pages_appearance_guarded) {
      msg += ` On ${out.pages_appearance_guarded} page(s) the deletion would have`
        + ' changed how the page looks, so the old text was left in place;'
        + ' your text was still added.';
    }
    if (out.boxes_too_small) {
      msg += ` ${out.boxes_too_small} region(s) were too small to use and were skipped.`;
    }
    if (reading) {
      msg += ` ${reading} region(s) were still being read and may be missing from`
        + ' the file; save again once they finish.';
    } else if (!complete) {
      msg += ' You made changes while saving; save again to include them.';
    }
    if (empty) msg += ` ${empty} empty region(s) skipped.`;
    if (out.unsupported_chars.length) {
      msg += ` Characters not supported by the font were replaced with "?": ${out.unsupported_chars.join(' ')}`;
    }
    msg += ' Downloading ' + out.output_name;
    banner(msg, 'ok');
    status('saved ' + out.output_name);

    const a = document.createElement('a');
    a.href = out.download_url;
    a.download = out.output_name;
    document.body.appendChild(a);
    a.click();
    a.remove();
  } catch (err) {
    banner('Save failed: ' + err.message, 'err');
    status('save failed');
  } finally {
    state.saving = false;
    el.save.disabled = !state.boxes.length;
  }
});

/* ------------------------------------------------------------------ keys */

document.addEventListener('keydown', (e) => {
  // Tick boxes do not take text, so shortcuts keep working after clicking one.
  const typing = document.activeElement.matches(
    'textarea, select, input:not([type="checkbox"])');
  if (typing) return;
  if (!state.doc || state.updating) return;

  if (e.key === 'Delete' || e.key === 'Backspace') {
    if (state.selected == null) return;
    // Delete marks the region's text for deletion - the common case when clearing
    // a bad OCR layer. Shift+Delete throws the region away instead.
    if (e.shiftKey) removeBox(state.selected);
    else markDeleteOnly(state.selected);
    e.preventDefault();
  } else if (e.key === 'Escape') {
    select(null);
  } else if (e.key === 'PageDown' || e.key === 'ArrowRight') {
    showPage(state.page + 1);
  } else if (e.key === 'PageUp' || e.key === 'ArrowLeft') {
    showPage(state.page - 1);
  }
});

window.addEventListener('beforeunload', (e) => {
  if (!state.saved && state.boxes.length) {
    e.preventDefault();
    e.returnValue = '';
  }
});
