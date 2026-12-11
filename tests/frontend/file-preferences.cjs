const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync('src/rmcompanion/web/static/app.js', 'utf8');
const state = {currentDoc: {id: 'comic'}, pageTurnMode: 'both'};
const saved = [];
let globalWrites = 0, renders = 0;
const select = {};
const context = {state, el: {}, document: {querySelectorAll: () => [select], getElementById: () => null},
  localStorage: {setItem() { globalWrites++; }}, saveViewPrefs: (doc, changes) => saved.push([doc.id, changes.page_turn_mode]),
  loadCurrentPage() { renders++; }};
vm.createContext(context);
vm.runInContext(source.slice(source.indexOf('function applyPageTurnMode('), source.indexOf('if (el.turnModeSwipe) el.turnModeSwipe.addEventListener')), context);
vm.runInContext('applyPageTurnMode("scroll")', context);
assert.deepEqual(saved, [['comic', 'scroll']]);
assert.equal(globalWrites, 0);
assert.equal(renders, 1);
state.currentDoc = {id: 'book'};
vm.runInContext('applyPageTurnMode("tap", false)', context);
assert.equal(state.pageTurnMode, 'tap');
assert.equal(select.value, 'tap');
assert.equal(saved.length, 1); // Opening a book never overwrites preferences.
assert.equal(renders, 1); // Rendering waits until the book's start page is restored.
state.currentDoc = null;
vm.runInContext('applyPageTurnMode("both")', context);
assert.equal(globalWrites, 1);
console.log('Per-file preference scope and restore checks passed');
