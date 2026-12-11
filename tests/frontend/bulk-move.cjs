// Against a local test instance: MOVE_TEST_URL=http://127.0.0.1:18098 CHROMIUM_PATH=/path/to/chrome node tests/frontend/bulk-move.cjs
// Verifies single move, bulk selection, bulk move, inline folder creation, Undo, Reader move, and responsive layout.
const assert = require('node:assert/strict');
const { chromium } = require('playwright-core');

const base = new URL(process.env.MOVE_TEST_URL || 'http://127.0.0.1:18098');
assert.ok(['127.0.0.1', 'localhost', '[::1]'].includes(base.hostname), 'Use a local test instance');

async function mockLibrary(page) {
  let folders = [
    { id: 'folder-work', visible_name: 'Work', name: 'Work', type: 'CollectionType', parent_id: '', path: 'Work', depth: 0, last_modified: '1730000000000' },
    { id: 'folder-archive', visible_name: 'Archive', name: 'Archive', type: 'CollectionType', parent_id: 'folder-work', path: 'Work / Archive', depth: 1, last_modified: '1730000000000' },
  ];
  let docs = [
    { id: 'folder-work', visible_name: 'Work', type: 'CollectionType', parent_id: '', last_modified: '1730000000000', page_count: 0 },
    { id: 'folder-archive', visible_name: 'Archive', type: 'CollectionType', parent_id: 'folder-work', last_modified: '1730000000000', page_count: 0 },
    { id: 'doc-tasks', visible_name: 'Tasks', type: 'DocumentType', file_type: 'notebook', parent_id: '', last_modified: '1730000005000', page_count: 2 },
    { id: 'doc-1', visible_name: 'Quarterly Plan', type: 'DocumentType', file_type: 'notebook', parent_id: '', last_modified: '1730000004000', page_count: 4 },
    { id: 'doc-2', visible_name: 'Design Notes', type: 'DocumentType', file_type: 'notebook', parent_id: '', last_modified: '1730000003000', page_count: 3 },
    { id: 'doc-3', visible_name: 'Travel Checklist', type: 'DocumentType', file_type: 'notebook', parent_id: '', last_modified: '1730000002000', page_count: 1 },
  ];
  const bulkRequests = [];
  let folderSeq = 0;

  await page.route('**/api/**', async (route) => {
    const request = route.request();
    const { pathname, searchParams } = new URL(request.url());
    const method = request.method();
    const reply = (json, status = 200) => route.fulfill({ status, json });

    if (pathname === '/api/sync/status') {
      return reply({ status: 'idle', is_authenticated: true, demo_mode: false, progress: { is_syncing: false, stage: 'idle', recent_activity: [] } });
    }
    if (pathname === '/api/tasks' && method === 'GET') {
      return reply([]);
    }
    if (pathname === '/api/documents/continue-reading') {
      return reply({ documents: [] });
    }
    if (pathname === '/api/folders' && method === 'GET') {
      return reply(folders);
    }
    if (pathname === '/api/folders' && method === 'POST') {
      const body = request.postDataJSON();
      const id = `folder-new-${++folderSeq}`;
      const parent = folders.find((f) => f.id === body.parent_id);
      const path = parent ? `${parent.path} / ${body.name}` : body.name;
      const depth = parent ? parent.depth + 1 : 0;
      const created = { id, visible_name: body.name, name: body.name, type: 'CollectionType', parent_id: body.parent_id || '', path, depth, last_modified: String(Date.now()), page_count: 0 };
      folders.push(created);
      docs.push(created);
      return reply({ status: 'ok', folder: created });
    }
    if (pathname === '/api/documents' && method === 'GET') {
      const parentId = searchParams.get('parent_id') || '';
      return reply(docs.filter((d) => (d.parent_id || '') === parentId));
    }
    if (pathname === '/api/documents/bulk-move' && method === 'POST') {
      const body = request.postDataJSON();
      bulkRequests.push(body);
      const pairs = Array.isArray(body.moves) && body.moves.length
        ? body.moves.map((m) => [m.doc_id, m.parent_id || ''])
        : (body.doc_ids || []).map((id) => [id, body.parent_id || '']);
      const moved = [];
      const errors = [];
      for (const [id, dest] of pairs) {
        const item = docs.find((d) => d.id === id);
        if (!item) continue;
        if (item.visible_name === 'Tasks' && dest !== '') {
          errors.push({ id, visible_name: item.visible_name, error: 'The Tasks notebook must remain on the main page.' });
          continue;
        }
        const prev = item.parent_id || '';
        item.parent_id = dest;
        moved.push({ id: item.id, visible_name: item.visible_name, parent_id: dest, previous_parent_id: prev, type: item.type });
      }
      return reply({ status: 'ok', result: { moved, skipped: [], errors, moved_count: moved.length, skipped_count: 0, error_count: errors.length } });
    }
    if (pathname.startsWith('/api/documents/') && pathname.endsWith('/thumbnail')) {
      return route.fulfill({ status: 200, contentType: 'image/svg+xml', body: '<svg xmlns="http://www.w3.org/2000/svg" width="320" height="426"><rect width="320" height="426" fill="#222"/></svg>' });
    }
    const docMatch = pathname.match(/^\/api\/documents\/([^/]+)$/);
    if (docMatch && method === 'GET') {
      const found = docs.find((d) => d.id === docMatch[1]);
      if (found) return reply({ ...found, pages: [{ page_id: 'p1', deleted: false }] });
    }
    if (method === 'GET') return route.continue();
    return reply({ ok: true });
  });

  return { bulkRequests, getDocs: () => docs };
}

async function checkNoHorizontalOverflow(page, selector) {
  const clipped = await page.locator(selector).evaluate((root) => {
    const vw = document.documentElement.clientWidth;
    const within = (node) => {
      const r = node.getBoundingClientRect();
      return !r.width || !r.height || (r.left >= -1 && r.right <= vw + 1);
    };
    return [root, ...root.querySelectorAll('button, input, label')]
      .filter((node) => !within(node))
      .map((node) => node.id || node.className || node.tagName);
  });
  assert.deepEqual(clipped, [], `Expected ${selector} controls to fit within viewport`);
}

async function runScenario(browser, macUi) {
  const context = await browser.newContext({
    viewport: { width: 1280, height: 860 },
    colorScheme: macUi ? 'light' : 'dark',
    serviceWorkers: 'block',
  });
  await context.route((url) => url.origin !== base.origin, (route) => route.abort());
  if (macUi) await context.addInitScript(() => localStorage.setItem('rmc_mac_ui', '1'));
  const page = await context.newPage();
  page.setDefaultTimeout(10000);

  try {
    const state = await mockLibrary(page);
    await page.goto(base.href, { waitUntil: 'domcontentloaded' });
    await page.locator('#doc-grid').getByText('Quarterly Plan', { exact: true }).waitFor();

    // 1. Enter selection mode and verify Select Notebooks excludes Folders and root Tasks
    await page.locator('#btn-select-mode').click();
    assert.equal(await page.locator('#btn-select-mode').getAttribute('aria-pressed'), 'true');
    await page.locator('#bulk-action-bar').waitFor();
    assert.equal(await page.locator('#btn-bulk-move').getAttribute('aria-disabled'), 'true');

    await page.locator('#btn-bulk-select-notebooks').click();
    assert.equal(await page.locator('#bulk-selected-count').textContent(), '3 selected');
    assert.equal(await page.locator('#btn-bulk-move').getAttribute('aria-disabled'), 'false');
    // Select-all checkbox should be indeterminate (3 of 5 items selected)
    assert.equal(await page.locator('#bulk-select-all').evaluate((cb) => cb.indeterminate), true);

    // 2. Check responsive fit of bulk bar at 320, 390, 768, 1280
    for (const width of [320, 390, 768, 1280]) {
      await page.setViewportSize({ width, height: 820 });
      await checkNoHorizontalOverflow(page, '#bulk-action-bar');
    }

    // 3. Open native <dialog> Move modal, check preview chips & create a new folder inline
    await page.locator('#btn-bulk-move').click();
    const dialog = page.locator('#move-folder-modal');
    assert.equal(await dialog.evaluate((d) => d.open), true);
    assert.equal(await page.locator('#move-modal-title').textContent(), 'Move 3 Items');
    await page.setViewportSize({ width: 320, height: 740 });
    await checkNoHorizontalOverflow(page, '#move-folder-modal');

    await page.locator('#input-quick-new-folder').fill('Q4 Notebooks');
    await page.locator('#btn-quick-create-folder').click();
    await page.locator('#folder-tree-container').getByText('Q4 Notebooks', { exact: true }).waitFor();

    // Submit bulk move into the newly created folder
    await page.locator('#btn-move-folder-submit').click();
    await page.waitForFunction(() => !document.getElementById('move-folder-modal')?.open);
    assert.equal(state.bulkRequests.length, 1);
    assert.deepEqual(new Set(state.bulkRequests[0].doc_ids), new Set(['doc-1', 'doc-2', 'doc-3']));
    assert.equal(state.bulkRequests[0].parent_id, 'folder-new-1');

    // Moved notebooks should disappear from root view
    await page.locator('#doc-grid').getByText('Quarterly Plan', { exact: true }).waitFor({ state: 'hidden' });

    // 4. Click Undo in the toast and confirm all 3 notebooks return to root
    const undoBtn = page.locator('.toast-action-btn', { hasText: 'Undo' });
    await undoBtn.waitFor();
    await undoBtn.click();
    await page.locator('#doc-grid').getByText('Quarterly Plan', { exact: true }).waitFor();
    assert.equal(state.bulkRequests.length, 2);
    assert.equal(state.bulkRequests[1].moves.length, 3);
    assert.ok(state.bulkRequests[1].moves.every((m) => m.parent_id === ''));

    // 5. Test all New Folder & New Subfolder entry points
    await page.setViewportSize({ width: 1280, height: 860 });

    // 5a. Header "+ New Note ▾" -> "New Folder" creates a root folder via native <dialog>
    await page.locator('#btn-new-dropdown-toggle').click();
    await page.locator('#menu-new-folder').click();
    const newFolderDialog = page.locator('#new-folder-modal');
    assert.equal(await newFolderDialog.evaluate((d) => d.open), true);
    assert.equal(await page.locator('#select-new-folder-parent').inputValue(), '');
    await page.setViewportSize({ width: 320, height: 740 });
    await checkNoHorizontalOverflow(page, '#new-folder-modal');
    await page.setViewportSize({ width: 1280, height: 860 });
    await page.locator('#input-new-folder-name').fill('Client Notes');
    await page.locator('#btn-new-folder-submit').click();
    await page.waitForFunction(() => !document.getElementById('new-folder-modal')?.open);
    await page.locator('#doc-grid').getByText('Client Notes', { exact: true }).waitFor();

    // 5b. Folder card "..." menu -> "New Subfolder..." pre-selects that folder as parent
    const workCard = page.locator('#doc-grid .doc-card-folder', { hasText: 'Work' });
    await workCard.locator('.btn-card-menu').click();
    await workCard.locator('.menu-item-new-subfolder').click();
    assert.equal(await newFolderDialog.evaluate((d) => d.open), true);
    assert.equal(await page.locator('#select-new-folder-parent').inputValue(), 'folder-work');
    await page.locator('#input-new-folder-name').fill('Proposals');
    await page.locator('#btn-new-folder-submit').click();
    await page.waitForFunction(() => !document.getElementById('new-folder-modal')?.open);

    // 5c. Navigate into Work -> Folder options "..." -> "New Subfolder..." creates inside current folder
    await workCard.click();
    await page.locator('#doc-grid').getByText('Proposals', { exact: true }).waitFor();
    await page.locator('#btn-folder-options').click();
    await page.locator('#menu-folder-new-subfolder').click();
    assert.equal(await newFolderDialog.evaluate((d) => d.open), true);
    assert.equal(await page.locator('#select-new-folder-parent').inputValue(), 'folder-work');
    await page.locator('#input-new-folder-name').fill('Sprints');
    await page.locator('#btn-new-folder-submit').click();
    await page.waitForFunction(() => !document.getElementById('new-folder-modal')?.open);
    await page.locator('#doc-grid').getByText('Sprints', { exact: true }).waitFor();

    // Return to Home via breadcrumb
    await page.locator('#breadcrumbs a', { hasText: 'Home' }).click();
    await page.locator('#doc-grid').getByText('Quarterly Plan', { exact: true }).waitFor();

    // 5d. Command Palette -> "New Folder" opens the native dialog
    await page.keyboard.press('Control+k');
    await page.locator('#command-palette-input').fill('New Folder');
    await page.locator('#command-palette-results .command-item', { hasText: 'New Folder' }).first().click();
    assert.equal(await newFolderDialog.evaluate((d) => d.open), true);
    await page.locator('#btn-new-folder-cancel').click();
    await page.waitForFunction(() => !document.getElementById('new-folder-modal')?.open);

    // 6. Open a notebook in Reader and verify Move to Folder is available there
    await page.locator('#doc-grid .doc-card', { hasText: 'Quarterly Plan' }).click();
    await page.locator('#reader-view').waitFor();
    await page.locator('#btn-reader-more-desktop').click();
    await page.locator('#btn-reader-move').click();
    assert.equal(await dialog.evaluate((d) => d.open), true);
    assert.equal(await page.locator('#move-modal-doc-title').textContent(), 'Quarterly Plan');
    await page.locator('#folder-tree-container .folder-tree-item', { hasText: 'Work' }).click();
    await Promise.all([
      page.waitForResponse((r) => r.url().includes('/api/documents/bulk-move') && r.request().method() === 'POST'),
      page.locator('#btn-move-folder-submit').click(),
    ]);
    await page.waitForFunction(() => !document.getElementById('move-folder-modal')?.open);
    assert.equal(state.bulkRequests.length, 3);
    assert.deepEqual(state.bulkRequests[2], { doc_ids: ['doc-1'], parent_id: 'folder-work' });
  } finally {
    await context.close();
  }
}

(async () => {
  const browser = await chromium.launch({
    executablePath: process.env.CHROMIUM_PATH,
    args: ['--no-sandbox', '--disable-dev-shm-usage'],
  });
  try {
    await runScenario(browser, false);
    await runScenario(browser, true);
    console.log('Bulk move browser checks passed (Default UI + Mac UI, 320px-1280px)');
  } finally {
    await browser.close();
  }
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
