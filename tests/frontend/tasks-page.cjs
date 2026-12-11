// Against a local test instance: TASKS_TEST_URL=http://127.0.0.1:18098 CHROMIUM_PATH=/path/to/chrome node tests/frontend/tasks-page.cjs
// Requires playwright-core and a Chromium installation. Task records and mutations stay in this browser fixture.
const assert = require('node:assert/strict');
const { chromium } = require('playwright-core');

const base = new URL(process.env.TASKS_TEST_URL || 'http://127.0.0.1:18098');
assert.ok(['127.0.0.1', 'localhost', '[::1]'].includes(base.hostname), 'Use a local test instance');
const longTitle = 'Check the travel budget and share the updated estimate with the team';
const docName = 'MFA – Which approach? Implementation notes and follow-up questions';

async function mockTasks(page) {
  let engine = true;
  let tasks = [
    { id: 'notebook-task', status: 'open', clean_text: longTitle, marker_type: 'star', doc_id: 'notebook', doc_name: docName, page_idx: 1,
      external_provider: 'todoist', external_id: 'external-id', external_list_name: 'Project-' + 'W'.repeat(64) },
    { id: 'completed-task', status: 'completed', clean_text: 'Already done' },
  ];
  await page.route('**/api/**', async route => {
    const request = route.request();
    const {pathname, searchParams} = new URL(request.url());
    const method = request.method();
    const reply = json => route.fulfill({json});
    if (pathname === '/api/tasks/engine') {
      if (method === 'PUT') engine = request.postDataJSON().enabled;
      return reply({engine});
    }
    if (pathname === '/api/tasks/notebook-sync') return reply({enabled: true});
    if (pathname === '/api/tasks' && method === 'GET') {
      const status = searchParams.get('status');
      return reply(status && status !== 'all' ? tasks.filter(t => t.status === status) : tasks);
    }
    if ((pathname === '/api/tasks/create-item' || pathname === '/api/tasks') && method === 'POST') {
      tasks.push({ id: 'new-task', clean_text: request.postDataJSON().text, status: 'open' });
      return reply({ok: true, result: {task_id: 'new-task'}});
    }
    const task = tasks.find(t => ['/api/tasks/' + t.id, '/api/tasks/' + t.id + '/status'].includes(pathname));
    if (task && method === 'PATCH') task.clean_text = request.postDataJSON().text;
    else if (task && method === 'POST') task.status = request.postDataJSON().status;
    else if (task && method === 'DELETE') tasks = tasks.filter(t => t !== task);
    else if (pathname === '/api/documents/notebook') return reply({id: 'notebook', visible_name: docName, file_type: 'notebook', page_count: 2});
    else if (method === 'GET') return route.continue();
    else return reply({ok: true}); // Keep auxiliary requests, e.g. reader position, inside the fixture.
    return reply({ok: true});
  });
}

async function checkLayout(page) {
  const clipped = await page.locator('#tasks-view').evaluate(root => {
    const withinPage = node => {
      const rect = node.getBoundingClientRect();
      return !rect.width || !rect.height || (rect.left >= -1 && rect.right <= document.documentElement.clientWidth + 1);
    };
    return [root, ...root.querySelectorAll('button, input, summary, .task-text, .task-meta, .task-source-link')]
      .filter(node => !withinPage(node)).map(node => node.id || node.className || node.tagName);
  });
  assert.deepEqual(clipped, [], 'Tasks controls and row content should fit the viewport');
  const title = await page.locator('#tasks-list').getByText(longTitle, {exact: true}).boundingBox();
  assert.ok(title && title.width >= Math.min(page.viewportSize().width * 0.5, 215), 'Leave usable reading width for task titles');
}

async function test(browser, macUi) {
  const context = await browser.newContext({viewport: {width: 1280, height: 860}, colorScheme: macUi ? 'light' : 'dark', serviceWorkers: 'block'});
  await context.route(url => url.origin !== base.origin, route => route.abort());
  if (macUi) await context.addInitScript(() => localStorage.setItem('rmc_mac_ui', '1'));
  const page = await context.newPage();
  page.setDefaultTimeout(10000);
  try {
    await mockTasks(page);
    await page.goto(base.href, {waitUntil: 'domcontentloaded'});
    const entry = page.locator(macUi ? '[data-mac-tab="tasks"]' : '#btn-tasks-toggle');
    await entry.click();
    await page.waitForURL(url => url.pathname === '/tasks');
    const main = page.locator('#tasks-view');
    await main.waitFor();
    await page.goBack({waitUntil: 'domcontentloaded'});
    await page.waitForURL(url => url.pathname === '/');
    await main.waitFor({state: 'hidden'});
    await page.goForward({waitUntil: 'domcontentloaded'});
    await main.waitFor();
    await page.reload({waitUntil: 'domcontentloaded'});
    const list = main.locator('#tasks-list');
    await list.getByText(longTitle, {exact: true}).waitFor();
    for (const width of [320, 390, 768, 1280]) {
      await page.setViewportSize({width, height: 860});
      await checkLayout(page);
      if (width === 320) {
        const controls = main.locator('.tasks-controls > summary');
        await controls.click();
        await checkLayout(page);
        await controls.click();
        const rowActions = list.locator('.task-actions > summary').first();
        await rowActions.click();
        await checkLayout(page);
        await rowActions.click();
      }
    }
    await page.setViewportSize({width: 390, height: 820});
    await main.locator('[data-task-filter="completed"]').click();
    await list.getByText('Already done', {exact: true}).waitFor();
    await list.getByText(longTitle, {exact: true}).waitFor({state: 'hidden'});
    await main.locator('[data-task-filter="open"]').click();
    await list.getByText(longTitle, {exact: true}).waitFor();
    await list.locator('.task-source-link').first().click();
    await page.locator('#reader-view').waitFor();
    await page.locator('#btn-reader-close').click();
    await main.waitFor();
    assert.equal(new URL(page.url()).pathname, '/tasks');

    const input = main.locator('#task-quick-input');
    await input.fill('Schedule review');
    await input.press('Enter');
    await list.getByText('Schedule review', {exact: true}).waitFor();
    const row = list.locator('.task-item').filter({hasText: 'Schedule review'});
    await row.getByRole('checkbox').check();
    await row.waitFor({state: 'hidden'});
    await main.locator('[data-task-filter="completed"]').click();
    await row.waitFor();
    assert.ok(await row.getByRole('checkbox').isChecked());
    await row.locator('.task-actions > summary').click();
    await row.locator('.btn-task-edit').click();
    const editor = list.getByRole('textbox', {name: 'Task text'});
    await editor.fill('Publish review notes');
    await editor.press('Enter');
    const renamed = list.locator('.task-item').filter({hasText: 'Publish review notes'});
    await renamed.waitFor();
    await renamed.locator('.task-actions > summary').click();
    page.once('dialog', dialog => dialog.accept());
    await renamed.locator('.btn-task-delete').click();
    await renamed.waitFor({state: 'hidden'});
    await main.locator('[data-task-filter="all"]').click();
    await list.getByText(longTitle, {exact: true}).waitFor();
    await list.getByText('Already done', {exact: true}).waitFor();

    await main.locator('.tasks-controls > summary').click();
    await main.locator('#toggle-task-engine').uncheck();
    await main.locator('#task-engine-note').waitFor();
    assert.ok(await input.isDisabled());
    assert.ok(await list.getByRole('checkbox').first().isDisabled());

    await main.locator('#btn-tasks-back').click();
    await page.waitForURL(url => url.pathname === '/');
    await main.waitFor({state:'hidden'});
  } finally {
    await context.close();
  }
}

(async () => {
  const browser = await chromium.launch({executablePath: process.env.CHROMIUM_PATH});
  try {
    await test(browser, false);
    await test(browser, true);
    console.log('Tasks navigation, responsive layout, source reader, CRUD and read-only behavior passed in both shells.');
  } finally {
    await browser.close();
  }
})().catch(err => { console.error(err); process.exitCode = 1; });
