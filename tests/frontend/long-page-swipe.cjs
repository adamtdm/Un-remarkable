const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const source = fs.readFileSync('src/rmcompanion/web/static/app.js', 'utf8');
const start = source.indexOf('// --- Reader Pinch-to-Zoom & Pan Controller ---');
const end = source.indexOf('// --- Converter Modal ---');
assert.ok(start !== -1 && end > start, 'Touch swipe controller section missing from app.js');

const listeners = {};
const readerContent = {
  scrollTop: 0,
  scrollLeft: 0,
  addEventListener(type, fn) { listeners[type] = fn; },
  getBoundingClientRect: () => ({ left: 0, top: 0, width: 400, height: 800 }),
};

const swipes = [];
const context = {
  state: { currentDoc: { id: 'note' }, pageTurnMode: 'both', epubMode: false, isFullscreen: false },
  el: {
    readerContent,
    readerCanvasWrapper: { style: {}, getBoundingClientRect: () => ({ width: 400, height: 800 }) },
    readerClickZones: null,
  },
  window: { addEventListener() {}, innerWidth: 400, innerHeight: 800 },
  stepScreen: (dir) => swipes.push(dir),
  Date,
};

vm.createContext(context);
vm.runInContext(source.slice(start, end), context);

const target = { closest: () => null };
const makeTouch = (x, y) => ({ clientX: x, clientY: y });

// 1. Vertical scroll with slight initial sideways drift must stay vertical and not turn pages.
let prevented = 0;
readerContent.scrollTop = 0;
listeners.touchstart({ target, touches: [makeTouch(200, 300)] });
listeners.touchmove({ target, touches: [makeTouch(210, 309)], cancelable: true, preventDefault() { prevented++; } });
readerContent.scrollTop = 120;
listeners.touchmove({ target, touches: [makeTouch(260, 340)], cancelable: true, preventDefault() { prevented++; } });
listeners.touchend({ type: 'touchend', target, touches: [], changedTouches: [makeTouch(260, 340)] });
assert.equal(prevented, 0, 'Vertical scroll should not call preventDefault');
assert.deepEqual(swipes, [], 'Vertical scroll must not trigger a page turn');

// 2. Pure horizontal swipe left (without vertical scrolling) turns to next page.
prevented = 0;
readerContent.scrollTop = 120;
listeners.touchstart({ target, touches: [makeTouch(300, 300)] });
listeners.touchmove({ target, touches: [makeTouch(280, 302)], cancelable: true, preventDefault() { prevented++; } });
listeners.touchmove({ target, touches: [makeTouch(210, 305)], cancelable: true, preventDefault() { prevented++; } });
listeners.touchend({ type: 'touchend', target, touches: [], changedTouches: [makeTouch(210, 305)] });
assert.ok(prevented >= 1, 'Horizontal swipe should prevent browser back-swipe');
assert.deepEqual(swipes, [1], 'Horizontal swipe left should advance page');

console.log('Long-page vertical scroll vs horizontal swipe checks passed');
