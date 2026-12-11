const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync('src/rmcompanion/web/static/app.js', 'utf8');
let observer, revoked = 0, cleanup;
const makeNode = () => ({dataset: {}, setAttribute() {}, replaceChildren(...children) { this.children = children; },
  scrollIntoView() {}, getBoundingClientRect() { return {bottom: 600}; }});
const wrapper = {children: [], replaceChildren() { this.children = []; }, appendChild(n) { this.children.push(n); }};
const context = {
  state: { currentDoc: { id: 'book' }, currentPageIdx: 0, pageDarkMode: false }, pageRenderToken: 0,
  el: { readerCanvasWrapper: wrapper, readerContent: {getBoundingClientRect: () => ({top: 0}), addEventListener() {}, removeEventListener() { cleanup = true; }}, btnPagePrev: {}, btnPageNext: {} },
  document: {createElement: makeNode}, readerPageCount: () => 100,
  IntersectionObserver: class { constructor(fn) { this.fn = fn; observer = this; } observe() {} disconnect() { this.disconnected = true; } },
  URL: {createObjectURL: () => 'blob:page', revokeObjectURL() { revoked++; }}, Blob,
  fetchPageSvg: async () => '<svg/>', requestAnimationFrame() {}, cancelAnimationFrame() {},
};
vm.createContext(context);
vm.runInContext(source.slice(source.indexOf('let scrollReaderObserver'), source.indexOf('function renderPages(')), context);
vm.runInContext('startScrollReader()', context);
assert.equal(wrapper.children.length, 100);
assert.equal(wrapper.children[0].children, undefined); // Pages are placeholders until near viewport.
observer.fn([{target: wrapper.children[0], isIntersecting: true}]);
setImmediate(() => {
  assert.equal(wrapper.children[0].children[0].src, 'blob:page');
  observer.fn([{target: wrapper.children[0], isIntersecting: false}]);
  assert.equal(revoked, 1);
  assert.equal(wrapper.children[0].children.length, 0);
  vm.runInContext('stopScrollReader()', context);
  assert.equal(observer.disconnected, true);
  assert.equal(cleanup, true);
  console.log('Continuous scrolling lazy-load and cleanup checks passed');
});
