const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const source = fs.readFileSync('src/rmcompanion/web/static/app.js', 'utf8');
const startIdx = source.indexOf('// --- Accent Colour Management');
const endIdx = source.indexOf('// --- Theme Management ---');
assert.ok(startIdx >= 0 && endIdx > startIdx, 'Accent colour section not found in app.js');

const props = {};
const attrs = {};
const stored = {};
const buttons = ['default', 'rose', 'cobalt', 'custom'].map((id) => ({
  classes: new Set(),
  attrs: { 'data-accent-preset': id, role: id === 'custom' ? null : 'radio' },
  getAttribute(k) { return this.attrs[k] ?? null; },
  setAttribute(k, v) { this.attrs[k] = v; },
  classList: {
    toggle(cls, on) { if (on) this._set.add(cls); else this._set.delete(cls); },
  },
}));
buttons.forEach((b) => { b.classList._set = b.classes; });

const labelEl = { textContent: '' };
const customInput = { value: '#FF4D94' };
const state = { appTheme: 'dark', accentPreset: 'default', customAccentHex: '#FF4D94' };

const context = {
  state,
  localStorage: { setItem(k, v) { stored[k] = v; } },
  document: {
    documentElement: {
      getAttribute(k) { return attrs[k] ?? null; },
      setAttribute(k, v) { attrs[k] = v; },
      style: { setProperty(k, v) { props[k] = v; } },
    },
    getElementById(id) {
      if (id === 'accent-active-label') return labelEl;
      if (id === 'accent-custom-input') return customInput;
      return null;
    },
    querySelectorAll() { return buttons; },
  },
};

vm.createContext(context);
vm.runInContext(source.slice(startIdx, endIdx), context);

// 1. Default in Normal UI (dark) -> monochrome chalk ink
vm.runInContext('applyAccentColor("default", "#FF4D94", true)', context);
assert.equal(props['--accent'], '#F5F4EF');
assert.equal(props['--on-accent'], '#121211');
assert.equal(props['--preview-mac-accent'], '#FF4D94');
assert.equal(labelEl.textContent, 'Default');

// 2. Default in Experimental Mac UI (dark) -> Rose pink
attrs['data-ui'] = 'mac';
vm.runInContext('applyAccentColor("default", "#FF4D94", false)', context);
assert.equal(props['--accent'], '#FF4D94');
assert.equal(props['--cr-on-accent'], '#0B0B0C');

// 3. Cobalt preset in Light mode works identically across Normal and Experimental UI
state.appTheme = 'light';
vm.runInContext('applyAccentColor("cobalt", "#FF4D94", true)', context);
assert.equal(props['--accent'], '#1D5CE6');
assert.equal(props['--on-accent'], '#FFFFFF');
assert.equal(props['--cr-on-accent'], '#FFFFFF');
assert.equal(stored['rmc_accent_preset'], 'cobalt');
assert.equal(labelEl.textContent, 'Cobalt');

// 4. Custom bright yellow hex chooses dark on-accent text for WCAG contrast
vm.runInContext('applyAccentColor("custom", "#ffea00", true)', context);
assert.equal(props['--accent'], '#FFEA00');
assert.equal(props['--on-accent'], '#0B0B0C');
assert.equal(stored['rmc_accent_custom'], '#FFEA00');
assert.equal(labelEl.textContent, '#FFEA00');

// 5. Custom deep navy hex chooses white on-accent text for WCAG contrast
vm.runInContext('applyAccentColor("custom", "#123", true)', context);
assert.equal(props['--accent'], '#112233');
assert.equal(props['--on-accent'], '#FFFFFF');

console.log('Accent colour resolution, contrast, and UI-mode switching checks passed');
