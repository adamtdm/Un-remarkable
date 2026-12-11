const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const handlers = {};
const readerView = {
  addEventListener: (name, fn) => { handlers[name] = fn; },
  getBoundingClientRect: () => ({ top: 0 }),
};
let toggles = 0;
const readerZoomState = { hasMoved: true };
const source = fs.readFileSync('src/rmcompanion/web/static/app.js', 'utf8');
const start = source.indexOf('// Only this explicit control');
const end = source.indexOf('\nfor (const [zone, direction]', start);
vm.runInNewContext(source.slice(start, end), {
  document: { getElementById: () => readerView }, el: { readerView }, state: { isFullscreen: true },
  showHud: () => { toggles++; }, Date, Math, readerZoomState,
});
const event = (x, y, extra = {}) => ({ clientX: x, clientY: y, isPrimary: true,
  button: 0, pointerId: 1, target: { closest: () => false }, ...extra });
handlers.pointerdown(event(100, 25));
handlers.pointermove(event(180, 25));
handlers.click({ ...event(100, 25), detail: 1, stopPropagation() {} });
assert.equal(toggles, 0);
handlers.pointerdown(event(100, 25));
handlers.pointercancel();
handlers.click({ ...event(100, 25), detail: 1, stopPropagation() {} });
assert.equal(toggles, 0);
handlers.pointerdown(event(100, 25));
handlers.click({ ...event(102, 26), detail: 1, stopPropagation() {} });
assert.equal(toggles, 1);
handlers.click({ detail: 0, stopPropagation() {} });
assert.equal(toggles, 2); // Keyboard activation remains available.
assert.equal(handlers.mousemove, undefined);
assert.equal(handlers.pointerup, undefined);
console.log('Fullscreen menu gesture checks passed');

// Loading either a cached or remote page must dismiss an already-open menu
// synchronously, before resetting zoom or awaiting rendering.
let hidden = false;
let timerCleared = false;
const hudState = { currentDoc: {}, isFullscreen: true, hudTimeout: 42 };
const loadStart = source.indexOf('async function loadCurrentPage()');
const loadEnd = source.indexOf('  resetZoom(false);', loadStart);
const hideStart = source.indexOf('function hideHud()');
const hideEnd = source.indexOf('function showHud()', hideStart);
const context = {
  state: hudState,
  el: { readerView: { classList: { remove(name) { hidden = name === 'show-hud'; } } } },
  clearTimeout(id) { timerCleared = id === 42; },
};
vm.runInNewContext(source.slice(hideStart, hideEnd) + source.slice(loadStart, loadEnd) + '}\nloadCurrentPage();', context);
assert.equal(hidden, true);
assert.equal(timerCleared, true);
assert.equal(hudState.hudTimeout, null);
hidden = false;
hudState.isFullscreen = false;
vm.runInNewContext('loadCurrentPage();', context);
assert.equal(hidden, false);
const css = fs.readFileSync('src/rmcompanion/web/static/style.css', 'utf8');
assert.match(css, /\.reader-container\.is-fullscreen \.reader-header\s*\{\s*visibility: hidden;/);
assert.match(css, /\.reader-container\.is-fullscreen\.show-hud \.reader-header\s*\{\s*visibility: visible;/);
console.log('Page-load menu dismissal checks passed');
