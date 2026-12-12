const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const source = fs.readFileSync('src/rmcompanion/web/static/app.js', 'utf8');
const start = source.indexOf('// --- Reflowable EPUB Reader ---');
const end = source.indexOf('// --- End Reflowable EPUB Reader ---');
assert.ok(start !== -1 && end > start, 'Reflowable EPUB Reader section missing from app.js');

const storage = new Map();
const localStorage = {
  getItem: (k) => (storage.has(k) ? storage.get(k) : null),
  setItem: (k, v) => storage.set(k, String(v)),
  removeItem: (k) => storage.delete(k),
};

const styleNodes = new Map();
const fakeIframeDoc = {
  head: {
    appendChild(node) {
      if (node.id) styleNodes.set(node.id, node);
    },
  },
  createElement: (tag) => ({ tag, id: '', textContent: '' }),
  getElementById: (id) => styleNodes.get(id) || null,
  addEventListener() {},
};

const makeEl = () => ({
  style: {},
  textContent: '',
  value: '',
  max: '',
  disabled: false,
  classList: {
    _set: new Set(),
    toggle(cls, on) {
      if (on === undefined) this._set.has(cls) ? this._set.delete(cls) : this._set.add(cls);
      else if (on) this._set.add(cls);
      else this._set.delete(cls);
    },
    contains(cls) { return this._set.has(cls); },
  },
  listeners: {},
  addEventListener(type, fn) { this.listeners[type] = fn; },
  closest: () => ({ hidden: false }),
});

const frameEl = {
  ...makeEl(),
  src: '',
  contentDocument: fakeIframeDoc,
};

const savedPositions = [];
let loadedPdfCount = 0;

const chapters = [
  { index: 0, path: 'OEBPS/ch1.xhtml', title: 'Intro', size: 1000, fraction: 0.0 },
  { index: 1, path: 'OEBPS/ch2.xhtml', title: 'Middle', size: 3000, fraction: 0.1 },
  { index: 2, path: 'OEBPS/ch3.xhtml', title: 'Finale', size: 6000, fraction: 0.4 },
];

const doc = {
  id: 'epub-doc-1',
  visible_name: 'Test Book',
  file_type: 'epub',
  page_count: 100,
  pages: Array.from({ length: 100 }, (_, i) => ({ page_idx: i, deleted: false })),
  files: [
    { file_id: 'epub-doc-1.epub', blob_hash: 'aaa' },
    { file_id: 'epub-doc-1.pdf', blob_hash: 'bbb' },
  ],
  last_opened: String(Date.now()),
  last_opened_page: 50,
};

const context = {
  localStorage,
  state: {
    currentDoc: doc,
    currentPageIdx: 0,
    pageDarkMode: true,
    epubMode: false,
    epubManifest: null,
    epubChapterIdx: 0,
    epubFontScale: 1.0,
  },
  el: {
    readerView: makeEl(),
    readerEpubWrapper: makeEl(),
    readerCanvasWrapper: makeEl(),
    readerEpubFrame: frameEl,
    epubFontControls: makeEl(),
    btnEpubFontDown: makeEl(),
    btnEpubFontUp: makeEl(),
    epubFontScaleLabel: makeEl(),
    btnEpubLayoutToggle: makeEl(),
    trayReaderEpubLayout: makeEl(),
    trayReaderEpubLayoutLabel: makeEl(),
    trayReaderEpubFont: makeEl(),
    trayReaderEpubFontLabel: makeEl(),
    readerPageLabel: makeEl(),
    readerPageLabelEdit: makeEl(),
    readerPageCurrent: makeEl(),
    readerPageTotal: makeEl(),
    readerPageTotalEdit: makeEl(),
    readerPageInput: makeEl(),
    readerScrubber: makeEl(),
    btnPagePrev: makeEl(),
    btnPageNext: makeEl(),
  },
  document: { activeElement: null },
  sidePanelTab: 'toc',
  isSidePanelOpen: () => false,
  markCurrentChapter() {},
  stopScrollReader() {},
  spreadStart: (p) => p,
  loadCurrentPage() { loadedPdfCount++; },
  saveDocumentPosition: (docId, pageIdx) => savedPositions.push([docId, pageIdx]),
  showToast() {},
  stepPage() {},
  closeReader() {},
  fetch: async () => ({
    ok: true,
    json: async () => ({ title: 'Test Book', chapters, toc: [], total_size: 10000, has_pdf: true }),
  }),
};

vm.createContext(context);
vm.runInContext(source.slice(start, end), context);

(async () => {
  // 1. Proportional fraction mapping matches Mac EpubBook weights (1000, 3000, 6000)
  assert.equal(context.epubFractionOfChapter(chapters, 0), 0);
  assert.equal(context.epubFractionOfChapter(chapters, 1), 0.1);
  assert.equal(context.epubFractionOfChapter(chapters, 2), 0.4);
  assert.equal(context.epubChapterAtFraction(chapters, 0.05), 0);
  assert.equal(context.epubChapterAtFraction(chapters, 0.25), 1);
  assert.equal(context.epubChapterAtFraction(chapters, 0.50), 2);

  // 2. Initial chapter: tablet newer than local + 60s wins; local newer wins otherwise
  const nowSec = Date.now() / 1000;
  assert.equal(
    context.epubInitialChapter(
      { ...doc, last_opened: String(Math.round((nowSec + 120) * 1000)), last_opened_page: 50 },
      chapters,
      { chapter: 0, time: nowSec },
    ),
    2,
  );
  assert.equal(
    context.epubInitialChapter(
      { ...doc, last_opened: String(Math.round((nowSec - 300) * 1000)), last_opened_page: 50 },
      chapters,
      { chapter: 1, time: nowSec },
    ),
    1,
  );

  // 3. Start EPUB reader, load chapter, inject styles, and sync position proportionally
  await context.startEpubReader(doc);
  assert.equal(context.state.epubMode, true);
  assert.equal(context.state.epubChapterIdx, 2); // page 50/100 -> chapter 2
  assert.equal(context.el.readerPageLabel.textContent, 'Chapter');
  assert.equal(context.el.readerPageCurrent.textContent, '3');
  assert.equal(context.el.readerPageTotal.textContent, '3');
  assert.equal(context.el.btnEpubLayoutToggle.textContent, 'Original layout');
  assert.match(frameEl.src, /\/api\/documents\/epub-doc-1\/epub\/item\?path=OEBPS%2Fch3\.xhtml$/);

  // Move to chapter 1 -> persists locally & syncs page 10 (0.1 * 100) to tablet
  context.loadEpubChapter(1);
  assert.equal(context.state.epubChapterIdx, 1);
  assert.deepEqual(savedPositions, [['epub-doc-1', 10]]);
  const stored = JSON.parse(localStorage.getItem('rmc_epub_pos_epub-doc-1'));
  assert.equal(stored.chapter, 1);

  // 4. Font scaling and light/dark reading CSS
  frameEl.listeners.load();
  assert.ok(styleNodes.get('unremarkable-style').textContent.includes('#18181b'));
  context.setEpubFontScale(1.5);
  assert.equal(context.state.epubFontScale, 1.5);
  assert.equal(context.el.epubFontScaleLabel.textContent, '150%');
  assert.ok(styleNodes.get('unremarkable-style').textContent.includes('27px'));
  context.state.pageDarkMode = false;
  context.applyEpubStyles();
  assert.ok(styleNodes.get('unremarkable-style').textContent.includes('#fbfaf7'));

  // 5. Switch to Original layout (PDF) at mapped page, and back to Reflowable
  await context.toggleEpubLayout();
  assert.equal(context.state.epubMode, false);
  assert.equal(localStorage.getItem('rmc_epub_layout_epub-doc-1'), 'pdf');
  assert.equal(context.state.currentPageIdx, 10);
  assert.equal(loadedPdfCount, 1);
  assert.equal(context.el.btnEpubLayoutToggle.textContent, 'Reflowable');

  context.state.currentPageIdx = 60;
  await context.toggleEpubLayout();
  assert.equal(context.state.epubMode, true);
  assert.equal(context.state.epubChapterIdx, 2); // 60/100 -> chapter 2

  console.log('Reflowable EPUB reader UI, styling, layout toggle, and proportional sync checks passed');
})();
