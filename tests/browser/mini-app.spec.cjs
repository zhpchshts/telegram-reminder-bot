const { test: base, expect } = require('@playwright/test');
const { createFixtureServer, reminder, INIT_DATA } = require('./fixture-server.cjs');

const test = base.extend({
  fixture: async ({}, use) => {
    const fixture = await createFixtureServer();
    try { await use(fixture); } finally { await fixture.close(); }
  },
  context: async ({ context, fixture }, use) => {
    const external = [];
    const errors = [];
    // Fail closed: no real Telegram, weather, or other network traffic during tests.
    await context.route('**/*', (route) => {
      const url = route.request().url();
      if (new URL(url).origin === fixture.url) return route.continue();
      external.push(url);
      return route.abort();
    });
    context.on('page', (page) => page.on('pageerror', (error) => errors.push(error.message)));
    await use(context);
    expect(external, 'Unexpected external requests').toEqual([]);
    expect(errors, 'Unhandled browser errors').toEqual([]);
  },
});

const requests = (fixture, method, pathname) => fixture.store.requests.filter(
  (entry) => entry.method === method && entry.pathname === pathname,
);
const card = (page, id = 1) => page.locator(`[data-reminder-id="${id}"]`);
const content = (page, id = 1) => page.locator(`[data-reminder-content-id="${id}"]`);
const menu = (page, id = 1) => page.locator(`[data-reminder-menu-id="${id}"]`);
const appUrl = (fixture) => `${fixture.url}/tma/#tgWebAppData=${encodeURIComponent(INIT_DATA)}`;

async function openApp(page, fixture) {
  await page.goto(appUrl(fixture));
  await expect(page.locator('#list-screen')).toBeVisible();
  await expect(page.locator('#create-reminder-button')).toBeEnabled();
  expect(await page.evaluate(() => typeof window.Telegram)).toBe('undefined');
}

async function createDraft(page, text = 'Купить тестовый чай') {
  await page.locator('#create-reminder-button').click();
  await page.locator('#reminder-text').fill(text);
  await page.locator('#start-date').fill('2035-05-20');
  await page.locator('#start-time').fill('12:00');
}

async function openDelete(page, id = 1) {
  await menu(page, id).click();
  await page.locator(`#reminder-actions-${id}`).getByRole('button', { name: 'Удалить', exact: true }).click();
  await expect(page.getByRole('dialog')).toBeVisible();
}

async function withHeldResponse(page, pathname, action) {
  let release;
  let markReached;
  const released = new Promise((resolve) => { release = resolve; });
  const reached = new Promise((resolve) => { markReached = resolve; });
  await page.route(`**${pathname}`, async (route) => {
    const response = await route.fetch();
    markReached();
    await released;
    await route.fulfill({ response });
  }, { times: 1 });
  try { await action(reached); } finally { release(); }
}

for (const [source, separator] of [['hash', '#'], ['query', '?']]) {
  test(`bootstrap uses unchanged initData from ${source} without SDK`, async ({ page, fixture }) => {
    const initData = new URLSearchParams({
      auth_date: '2000000000', user: JSON.stringify({ id: 123456, first_name: 'Тест + & %' }),
      hash: 'synthetic-browser-test-signature',
    }).toString();
    await page.goto(`${fixture.url}/tma/${separator}tgWebAppData=${encodeURIComponent(initData)}`);
    await expect(page.locator('#list-screen')).toBeVisible();
    await expect(page.locator('#create-reminder-button')).toBeEnabled();
    expect(await page.evaluate(() => typeof window.Telegram)).toBe('undefined');
    expect(requests(fixture, 'GET', '/api/tma/bootstrap')).toHaveLength(1);
    expect(requests(fixture, 'GET', '/api/tma/bootstrap')[0].initData).toBe(initData);
  });
}

test('bootstrap accepts initData from an SDK already provided by the environment', async ({ page, fixture }) => {
  await page.addInitScript((initData) => { window.Telegram = { WebApp: { initData } }; }, INIT_DATA);
  await page.goto(`${fixture.url}/tma/`);
  await expect(page.locator('#list-screen')).toBeVisible();
  await expect(page.locator('#create-reminder-button')).toBeEnabled();
  expect(requests(fixture, 'GET', '/api/tma/bootstrap')).toHaveLength(1);
  expect(requests(fixture, 'GET', '/api/tma/bootstrap')[0].initData).toBe(INIT_DATA);
});

test('missing initData shows a launch error without making API requests', async ({ page, fixture }) => {
  await page.goto(`${fixture.url}/tma/`);
  await expect(page.locator('#fatal-error-screen')).toBeVisible();
  await expect(page.locator('#fatal-error-message')).toContainText('Не удалось подтвердить запуск Mini App');
  await expect(page.locator('#list-screen')).toBeHidden();
  expect(await page.evaluate(() => typeof window.Telegram)).toBe('undefined');
  expect(fixture.store.requests).toEqual([]);
  await page.locator('#retry-bootstrap-button').click();
  await expect(page.locator('#fatal-error-screen')).toBeVisible();
  expect(fixture.store.requests).toEqual([]);
});

test('create, preview, edit and delete through visible controls without SDK', async ({ page, fixture }) => {
  await page.addInitScript(() => {
    const fetch = window.fetch.bind(window);
    window.observedRequests = [];
    window.fetch = (input, options) => {
      const request = new Request(input, options);
      window.observedRequests.push({ url: request.url, cache: request.cache });
      return fetch(request);
    };
  });
  await openApp(page, fixture);
  await expect(page.locator('#reminders-list')).toContainText('Пока нет активных напоминаний');
  const heading = page.locator('#reminders-title');
  await expect(heading).toHaveText('Активные · 0');
  const text = '<img src=x onerror=alert(1)> & тест';
  await createDraft(page, text);
  await page.locator('#preview-button').click();
  await expect(page.locator('#preview')).toContainText(text);
  await expect(page.locator('#preview img')).toHaveCount(0);
  expect(fixture.store.reminders).toHaveLength(0);
  await page.locator('#save-button').click();
  await expect(content(page)).toContainText(text);
  await expect(heading).toHaveText('Активные · 1');
  await expect(content(page)).toBeFocused();
  const created = requests(fixture, 'POST', '/api/tma/reminders')[0];
  expect(created.idempotencyKey).toBeTruthy();
  expect(created.body).toMatchObject({ start_at: '2035-05-20T12:00', timezone_name: 'Asia/Yekaterinburg' });
  expect(created.body).not.toHaveProperty('chat_id');
  await content(page).click();
  await page.locator('#reminder-text').fill('Тестовый чай куплен');
  await page.locator('#save-button').click();
  await expect(content(page)).toContainText('Тестовый чай куплен');
  expect(requests(fixture, 'PUT', '/api/tma/reminders/1')[0].body.expected_revision).toBe(1);
  await openDelete(page);
  await page.getByRole('dialog').getByRole('button', { name: 'Удалить', exact: true }).click();
  await expect(card(page)).toHaveCount(0);
  await expect(heading).toHaveText('Активные · 0');
  await expect(page.locator('#create-reminder-button')).toBeFocused();
  expect(requests(fixture, 'DELETE', '/api/tma/reminders/1')[0].query.expected_revision).toBe('2');
  expect(fixture.store.requests.every((entry) => entry.initData === INIT_DATA)).toBe(true);
  const observed = await page.evaluate(() => window.observedRequests);
  expect(observed.length).toBeGreaterThan(0);
  expect(observed.every((request) => request.cache === 'no-store')).toBe(true);
});

for (const kind of ['text', 'weather']) {
  for (const autoDelete of [true, false]) {
    test(`editing only ${kind} content preserves auto-delete ${autoDelete}`, async ({ page, fixture }) => {
      const originalText = kind === 'weather' ? 'Пермь' : 'Полить тестовый цветок';
      const updatedText = kind === 'weather' ? 'Пермь; Омск' : 'Полить цветок вечером';
      fixture.store.reset({ reminders: [reminder({
        reminder_kind: kind, reminder_text: originalText, delete_after_two_days: autoDelete,
      })] });
      await openApp(page, fixture);
      await expect(content(page)).toContainText(originalText);
      await expect(card(page).locator('.reminder-auto-delete')).toHaveCount(autoDelete ? 1 : 0);
      await content(page).click();
      const toggle = page.locator('#delete-after-two-days');
      await expect(toggle).toBeChecked({ checked: autoDelete });
      await page.locator('#reminder-text').fill(updatedText);
      await page.locator('#save-button').click();
      await expect(content(page)).toContainText(updatedText);
      const updates = requests(fixture, 'PUT', '/api/tma/reminders/1');
      expect(updates).toHaveLength(1);
      expect(updates[0].body).toMatchObject({
        reminder_kind: kind, reminder_text: updatedText,
        delete_after_two_days: autoDelete, expected_revision: 1,
      });
      expect(fixture.store.reminders).toHaveLength(1);
      expect(fixture.store.reminders[0]).toMatchObject({
        id: 1, reminder_kind: kind, reminder_text: updatedText,
        delete_after_two_days: autoDelete, revision: 2,
      });
      await expect(card(page).locator('.reminder-auto-delete')).toHaveCount(autoDelete ? 1 : 0);
      await content(page).click();
      await expect(page.locator('#reminder-text')).toHaveValue(updatedText);
      await expect(toggle).toBeChecked({ checked: autoDelete });
    });
  }
}

test('weather and completion options are exclusive and preview matches saved payload', async ({ page, fixture }) => {
  await openApp(page, fixture);
  await createDraft(page);
  await page.locator('#requires-completion').check();
  await page.locator('#completion-repeat-interval').selectOption('30');
  await page.locator('#delete-after-two-days').check();
  await page.locator('#preview-button').click();
  await expect(page.locator('#preview')).toContainText('До выполнения · 30 минут');
  await expect(page.locator('#preview')).toContainText('после выполнения');
  await page.locator('#save-button').click();
  await expect(card(page)).toContainText('До выполнения · 30 минут');
  expect(fixture.store.reminders[0]).toMatchObject({ requires_completion: true, repeat_interval_minutes: 30 });
  await createDraft(page);
  await page.locator('#requires-completion').check();
  await page.locator('#reminder-kind').selectOption('weather');
  await expect(page.locator('#completion-field')).toBeHidden();
  await expect(page.locator('#requires-completion')).not.toBeChecked();
  await page.locator('#reminder-text').fill('Екатеринбург; Пермь');
  await page.locator('#preview-button').click();
  await expect(page.locator('#preview')).toContainText('Погода');
  await expect(page.locator('#preview')).not.toContainText('До выполнения');
  await page.locator('#save-button').click();
  await expect(card(page, 2)).toContainText('Погода');
  expect(fixture.store.reminders[1]).toMatchObject({ reminder_kind: 'weather', requires_completion: false, repeat_interval_minutes: null });
});

test('weather limits stop invalid requests and preserve locations', async ({ page, fixture }) => {
  await openApp(page, fixture);
  await createDraft(page);
  await page.locator('#reminder-kind').selectOption('weather');
  const locations = 'Москва; Пермь; Омск; Томск; Уфа; Казань';
  await page.locator('#reminder-text').fill(locations);
  await page.locator('#preview-button').click();
  await expect(page.locator('#reminder-text-error')).toContainText('не больше 5');
  await expect(page.locator('#reminder-text')).toHaveValue(locations);
  expect(requests(fixture, 'POST', '/api/tma/reminder-preview')).toHaveLength(0);
});

for (const [schedule, field] of [['every_days', 'interval-days'], ['every_week', 'interval-weeks']]) {
  test(`invalid hidden ${schedule} field does not block changing to once`, async ({ page, fixture }) => {
    await openApp(page, fixture);
    await createDraft(page);
    await page.locator('#schedule-type').selectOption(schedule);
    await page.locator(`#${field}`).fill('0');
    await page.locator('#schedule-type').selectOption('once');
    await page.locator('#save-button').click();
    await expect(content(page)).toContainText('Купить тестовый чай');
    expect(requests(fixture, 'POST', '/api/tma/reminders')[0].body).toMatchObject({
      schedule_type: 'once', interval_days: null, interval_weeks: null,
    });
  });
}

test('double click on delayed create sends one request and locks the draft', async ({ page, fixture }) => {
  await openApp(page, fixture);
  await createDraft(page);
  await withHeldResponse(page, '/api/tma/reminders', async (reached) => {
    const bounds = await page.locator('#save-button').boundingBox();
    await page.mouse.click(bounds.x + bounds.width / 2, bounds.y + bounds.height / 2, { clickCount: 2, delay: 30 });
    await reached;
    await expect(page.locator('#reminder-text')).toBeDisabled();
    await expect(page.locator('#form-back-button')).toBeDisabled();
  });
  await expect(content(page)).toBeVisible();
  expect(requests(fixture, 'POST', '/api/tma/reminders')).toHaveLength(1);
  expect(fixture.store.reminders).toHaveLength(1);
});

test('lost create response retries the same idempotency key without a duplicate', async ({ page, fixture }) => {
  await openApp(page, fixture);
  await createDraft(page);
  // Deliver the request to the fixture, then lose its response at the browser boundary.
  // Destroying a reused HTTP socket alone may trigger a transparent Chromium retry.
  await page.route('**/api/tma/reminders', async (route) => {
    const response = await route.fetch();
    expect(response.status()).toBe(201);
    await route.abort('connectionreset');
  }, { times: 1 });
  await page.locator('#save-button').click();
  await expect(page.locator('#form-status')).toContainText('повтор не создаст дубликат');
  await expect(page.locator('#reminder-text')).toHaveValue('Купить тестовый чай');
  expect(fixture.store.reminders).toHaveLength(1);
  await page.locator('#save-button').click();
  await expect(content(page)).toBeVisible();
  const attempts = requests(fixture, 'POST', '/api/tma/reminders');
  expect(attempts).toHaveLength(2);
  expect(attempts[1].idempotencyKey).toBe(attempts[0].idempotencyKey);
  expect(attempts[1].body).toEqual(attempts[0].body);
  expect(fixture.store.reminders).toHaveLength(1);
});

for (const [name, rawBody, contentType] of [
  ['HTML', '<html>Proxy maintenance</html>', 'text/html'],
  ['null', 'null', 'application/json'],
  ['empty object', '{}', 'application/json'],
]) {
  test(`invalid successful create response (${name}) preserves draft and safe retry`, async ({ page, fixture }) => {
    await openApp(page, fixture);
    await createDraft(page);
    fixture.store.queueFault('POST', '/api/tma/reminders', { rawBody, contentType });
    await page.locator('#save-button').click();
    await expect(page.locator('#form-status')).toContainText('некорректный ответ');
    await expect(page.locator('#form-screen')).toBeVisible();
    await expect(page.locator('#reminder-text')).toHaveValue('Купить тестовый чай');
    await expect(page.locator('#save-button')).toBeFocused();
    await page.locator('#save-button').click();
    await expect(content(page)).toBeVisible();
    const attempts = requests(fixture, 'POST', '/api/tma/reminders');
    expect(attempts).toHaveLength(2);
    expect(attempts[1].idempotencyKey).toBe(attempts[0].idempotencyKey);
    await expect(page.locator('.reminder-card')).toHaveCount(1);
  });
}

for (const action of ['save', 'preview']) {
  test(`two windows: stale ${action} preserves draft and requires explicit save after revision refresh`, async ({ page, context, fixture }) => {
    fixture.store.reset({ reminders: [reminder()] });
    await openApp(page, fixture);
    const other = await context.newPage();
    await openApp(other, fixture);
    await content(page).click();
    await content(other).click();
    await page.locator('#reminder-text').fill('Мой несохранённый черновик');
    await other.locator('#reminder-text').fill('Изменено в другом окне');
    await other.locator('#save-button').click();
    await expect(content(other)).toContainText('Изменено в другом окне');
    await page.locator(action === 'save' ? '#save-button' : '#preview-button').click();
    await expect(page.locator('#form-status')).toContainText('Черновик сохранён, версия обновлена');
    await expect(page.locator('#reminder-text')).toHaveValue('Мой несохранённый черновик');
    await expect(page.locator('#preview')).toBeHidden();
    expect(fixture.store.reminders[0]).toMatchObject({ reminder_text: 'Изменено в другом окне', revision: 2 });
    expect(requests(fixture, 'PUT', '/api/tma/reminders/1')).toHaveLength(action === 'save' ? 2 : 1);
    await page.locator('#preview-button').click();
    await expect(page.locator('#preview')).toContainText('Мой несохранённый черновик');
    expect(requests(fixture, 'POST', '/api/tma/reminder-preview').at(-1).body.expected_revision).toBe(2);
    await page.locator('#save-button').click();
    await expect(content(page)).toContainText('Мой несохранённый черновик');
    expect(fixture.store.reminders[0].revision).toBe(3);
    await other.close();
  });
}

test('delete modal cancel, Escape and keyboard focus leave the reminder intact', async ({ page, fixture }) => {
  fixture.store.reset({ reminders: [reminder()] });
  await openApp(page, fixture);
  await openDelete(page);
  const dialog = page.getByRole('dialog');
  const cancel = dialog.getByRole('button', { name: 'Отменить' });
  const confirm = dialog.getByRole('button', { name: 'Удалить', exact: true });
  await expect(cancel).toBeFocused();
  await expect(page.locator('#app')).toHaveAttribute('inert', '');
  await page.keyboard.press('Shift+Tab');
  await expect(confirm).toBeFocused();
  await page.keyboard.press('Tab');
  await expect(cancel).toBeFocused();
  await cancel.click();
  await expect(dialog).toHaveCount(0);
  await expect(menu(page)).toBeFocused();
  await openDelete(page);
  await page.keyboard.press('Escape');
  await expect(dialog).toHaveCount(0);
  await expect(menu(page)).toBeFocused();
  await expect(page.locator('#app')).not.toHaveAttribute('inert', '');
  expect(requests(fixture, 'DELETE', '/api/tma/reminders/1')).toHaveLength(0);
  expect(fixture.store.reminders).toHaveLength(1);
});

test('stale delete refreshes the card and requires another explicit confirmation', async ({ page, context, fixture }) => {
  fixture.store.reset({ reminders: [reminder()] });
  await openApp(page, fixture);
  const other = await context.newPage();
  await openApp(other, fixture);
  await content(other).click();
  await other.locator('#reminder-text').fill('Важное изменение другого окна');
  await other.locator('#save-button').click();
  await expect(content(other)).toContainText('Важное изменение другого окна');
  await openDelete(page);
  await page.getByRole('dialog').getByRole('button', { name: 'Удалить', exact: true }).click();
  await expect(page.locator('#list-status')).toContainText('повтори удаление');
  await expect(content(page)).toContainText('Важное изменение другого окна');
  expect(fixture.store.reminders).toHaveLength(1);
  expect(requests(fixture, 'DELETE', '/api/tma/reminders/1')).toHaveLength(1);
  await openDelete(page);
  await expect(page.getByRole('dialog')).toContainText('Важное изменение другого окна');
  await page.getByRole('dialog').getByRole('button', { name: 'Удалить', exact: true }).click();
  await expect(card(page)).toHaveCount(0);
  expect(requests(fixture, 'DELETE', '/api/tma/reminders/1')[1].query.expected_revision).toBe('2');
  await other.close();
});

test('bootstrap service failure can be retried without leaving loading controls disabled', async ({ page, fixture }) => {
  // An HTTP failure is deliberately distinct from a connection failure in the next case.
  fixture.store.queueFault('GET', '/api/tma/bootstrap', { status: 503 });
  await page.goto(appUrl(fixture));
  await expect(page.locator('#fatal-error-screen')).toBeVisible();
  await expect(page.locator('#retry-bootstrap-button')).toBeEnabled();
  await expect(page.getByRole('button', { name: 'Скопировать /app' })).toBeHidden();
  await page.locator('#retry-bootstrap-button').click();
  await expect(page.locator('#list-screen')).toBeVisible();
  await expect(page.locator('#create-reminder-button')).toBeEnabled();
});

test('bootstrap disconnected network reports error then retries successfully', async ({ page, fixture }) => {
  await page.route('**/api/tma/bootstrap', (route) => route.abort('internetdisconnected'), { times: 1 });
  await page.goto(appUrl(fixture));
  await expect(page.locator('#fatal-error-message')).toContainText('Не удалось связаться с сервером');
  await page.locator('#retry-bootstrap-button').click();
  await expect(page.locator('#list-screen')).toBeVisible();
});

test('expired bootstrap session explains reopening Telegram', async ({ page, fixture }) => {
  fixture.store.queueFault('GET', '/api/tma/bootstrap', { status: 401, body: { detail: 'init_data is expired.' } });
  await page.goto(appUrl(fixture));
  await expect(page.locator('#fatal-error-screen')).toBeVisible();
  await expect(page.locator('#fatal-error-message')).toContainText('Открой Незабудку заново');
  await expect(page.getByRole('button', { name: 'Повторить' })).toBeVisible();
  await expect(page.getByRole('button', { name: 'Скопировать /app' })).toBeHidden();
  await expect(page.locator('#list-screen')).toBeHidden();
  expect(requests(fixture, 'POST', '/api/tma/reminders')).toHaveLength(0);
});

async function openExpiredLaunch(page, fixture) {
  fixture.store.queueFault('GET', '/api/tma/bootstrap', { status: 401, body: { detail: 'TMA launch token is expired.' } });
  await page.goto(appUrl(fixture));
  await expect(page.locator('#expired-link-screen')).toBeVisible();
  await expect(page.locator('#fatal-error-screen')).toBeHidden();
}

test('expired launch link copies the command and explains the next steps', async ({ page, fixture }) => {
  await page.addInitScript(() => {
    window.copiedCommands = [];
    Object.defineProperty(navigator, 'clipboard', {
      value: { writeText: async (text) => { window.copiedCommands.push(text); } },
    });
  });
  await openExpiredLaunch(page, fixture);

  const screen = page.locator('#expired-link-screen');
  await expect(screen.getByRole('heading', { name: 'Срок действия ссылки истёк', exact: true })).toBeVisible();
  const copy = screen.getByRole('button', { name: 'Скопировать /app', exact: true });
  await expect(copy).toBeVisible();
  const hint = screen.getByText('Вернись в нужный чат, вставь команду и отправь. В ответе бота нажми «Открыть Незабудку».', { exact: true });
  await expect(hint).toBeVisible();
  const buttonBounds = await copy.boundingBox();
  expect((await hint.boundingBox()).y).toBeGreaterThanOrEqual(buttonBounds.y + buttonBounds.height);
  await expect(screen.getByRole('button', { name: 'Повторить' })).toBeHidden();
  await expect(screen.locator('#app-command-manual')).toBeHidden();

  const details = screen.locator('details').filter({ hasText: 'Почему ссылка истекла и что будет дальше' });
  const summary = details.locator('summary');
  await expect(summary).toHaveText('Почему ссылка истекла и что будет дальше');
  const expiry = details.getByText('Ссылка действует 7 дней с момента создания.', { exact: false });
  const renewal = details.getByText('Каждые 6 дней Незабудка обновляет ссылку прямо в его кнопке.', { exact: false });
  await expect(details).toHaveJSProperty('open', false);
  await expect(expiry).toBeHidden();
  await expect(renewal).toBeHidden();
  await summary.click();
  await expect(details).toHaveJSProperty('open', true);
  await expect(expiry).toBeVisible();
  await expect(renewal).toBeVisible();
  await expect(renewal).toContainText('В пересланной копии ссылка останется прежней.');
  await summary.click();
  await expect(details).toHaveJSProperty('open', false);

  await copy.click();
  await expect(screen.getByRole('status')).toContainText(/скопирован/i);
  expect(await page.evaluate(() => window.copiedCommands)).toEqual(['/app']);
  await expect(page.locator('#list-screen')).toBeHidden();
  expect(await page.evaluate(() => typeof window.Telegram)).toBe('undefined');
  expect(fixture.store.requests.map(({ method, pathname }) => [method, pathname])).toEqual([['GET', '/api/tma/bootstrap']]);
});

for (const clipboardState of ['unavailable', 'denied']) {
  test(`expired launch link offers manual copy when the clipboard is ${clipboardState}`, async ({ page, fixture }) => {
    await page.addInitScript((state) => {
      const clipboard = state === 'unavailable' ? undefined : {
        writeText: async () => { throw new DOMException('Copy denied', 'NotAllowedError'); },
      };
      Object.defineProperty(navigator, 'clipboard', { value: clipboard });
    }, clipboardState);
    await openExpiredLaunch(page, fixture);
    const screen = page.locator('#expired-link-screen');
    await screen.getByRole('button', { name: 'Скопировать /app' }).click();
    const manual = screen.locator('#app-command-manual');
    await expect(manual).toBeVisible();
    await expect(manual).toHaveValue('/app');
    await expect(manual).toHaveJSProperty('readOnly', true);
    await expect(manual).toBeFocused();
    expect(await manual.evaluate((input) => input.value.slice(input.selectionStart, input.selectionEnd))).toBe('/app');
    await expect(screen.getByRole('status')).toContainText(/вручную/i);
    expect(requests(fixture, 'GET', '/api/tma/bootstrap')).toHaveLength(1);
  });
}

test('bootstrap 403 explains the required chat without exposing backend details', async ({ page, fixture }) => {
  const backendDetail = 'Synthetic backend diagnostic: signed chat differs from launch context.';
  fixture.store.queueFault('GET', '/api/tma/bootstrap', { status: 403, body: { detail: backendDetail } });
  await page.goto(appUrl(fixture));
  await expect(page.locator('#fatal-error-screen')).toBeVisible();
  const message = page.locator('#fatal-error-message');
  await expect(message).toContainText('другого чата');
  await expect(message).toContainText('Открой Незабудку заново');
  await expect(message).toContainText('в нужном Telegram-чате');
  expect(await page.locator('body').innerText()).not.toContain(backendDetail);
  await expect(page.locator('#list-screen')).toBeHidden();
  expect(await page.evaluate(() => typeof window.Telegram)).toBe('undefined');
  expect(requests(fixture, 'GET', '/api/tma/bootstrap')).toHaveLength(1);
  expect(fixture.store.requests.filter((entry) => entry.method !== 'GET')).toHaveLength(0);
});

test('create 403 preserves the draft and explains the required chat without an automatic retry', async ({ page, fixture }) => {
  await page.clock.install();
  await openApp(page, fixture);
  const text = 'Черновик для нужного Telegram-чата';
  await createDraft(page, text);
  await page.locator('#schedule-type').selectOption('every_days');
  await page.locator('#interval-days').fill('3');
  await page.locator('#delete-after-two-days').check();
  const backendDetail = 'Synthetic backend diagnostic: signed chat differs from launch context.';
  fixture.store.queueFault('POST', '/api/tma/reminders', { status: 403, body: { detail: backendDetail } });
  await page.locator('#save-button').click();
  const message = page.locator('#form-status');
  await expect(message).toContainText('другого чата');
  await expect(message).toContainText('Открой Незабудку заново');
  await expect(message).toContainText('в нужном Telegram-чате');
  expect(await page.locator('body').innerText()).not.toContain(backendDetail);
  await expect(page.locator('#save-button')).toBeEnabled();
  // Advance any scheduled retry without a real-time sleep or another user action.
  await page.clock.fastForward(60_000);
  await expect(page.locator('#form-screen')).toBeVisible();
  await expect(page.locator('#reminder-text')).toHaveValue(text);
  await expect(page.locator('#start-date')).toHaveValue('2035-05-20');
  await expect(page.locator('#start-time')).toHaveValue('12:00');
  await expect(page.locator('#schedule-type')).toHaveValue('every_days');
  await expect(page.locator('#interval-days')).toHaveValue('3');
  await expect(page.locator('#delete-after-two-days')).toBeChecked();
  expect(requests(fixture, 'POST', '/api/tma/reminders')).toHaveLength(1);
  expect(fixture.store.requests.filter((entry) => entry.method !== 'GET')).toHaveLength(1);
  expect(fixture.store.reminders).toHaveLength(0);
});

test('timezone field locks while pending and error leaves its draft available', async ({ page, fixture }) => {
  await openApp(page, fixture);
  await page.locator('#settings-button').click();
  await page.locator('#chat-timezone-name').fill('Europe/Moscow');
  fixture.store.queueFault('PUT', '/api/tma/timezone', { status: 503 });
  await withHeldResponse(page, '/api/tma/timezone', async (reached) => {
    await page.locator('#timezone-save-button').click();
    await reached;
    await expect(page.locator('#chat-timezone-name')).toBeDisabled();
    await expect(page.locator('#settings-back-button')).toBeDisabled();
  });
  await expect(page.locator('#settings-status')).toContainText('временно недоступен');
  await expect(page.locator('#chat-timezone-name')).toBeEnabled();
  await expect(page.locator('#chat-timezone-name')).toHaveValue('Europe/Moscow');
  expect(fixture.store.timezone).toBe('Asia/Yekaterinburg');
  await page.locator('#timezone-save-button').click();
  await expect(page.locator('#timezone-summary-text')).toContainText('Europe/Moscow');
});

test('invalid timezone preserves previous setting and existing reminder timezone', async ({ page, fixture }) => {
  fixture.store.reset({ reminders: [reminder()] });
  await openApp(page, fixture);
  await page.locator('#settings-button').click();
  await page.locator('#chat-timezone-name').fill('Invalid/Timezone');
  await page.locator('#timezone-save-button').click();
  await expect(page.locator('#settings-status')).toContainText('Такой таймзоны нет');
  await expect(page.locator('#chat-timezone-name')).toHaveValue('Invalid/Timezone');
  expect(fixture.store.timezone).toBe('Asia/Yekaterinburg');
  await page.locator('#chat-timezone-name').fill('Europe/Moscow');
  await page.locator('#timezone-save-button').click();
  await expect(page.locator('#settings-status')).toContainText('обновлена');
  await page.locator('#settings-back-button').click();
  await expect(content(page)).toContainText('Asia/Yekaterinburg');
  await content(page).click();
  await expect(page.locator('#timezone-name')).toHaveValue('Asia/Yekaterinburg');
});

test('back arrow is centered on the settings and reminder screens', async ({ page, fixture }) => {
  await openApp(page, fixture);
  for (const opener of ['#settings-button', '#create-reminder-button']) {
    await page.locator(opener).click();
    const back = page.getByRole('button', { name: 'Вернуться к списку напоминаний' });
    const offset = await back.evaluate((button) => {
      const box = button.getBoundingClientRect();
      const icon = button.firstElementChild.getBoundingClientRect();
      return {
        x: (icon.left + icon.right - box.left - box.right) / 2,
        y: (icon.top + icon.bottom - box.top - box.bottom) / 2,
      };
    });
    expect(Math.abs(offset.x)).toBeLessThanOrEqual(0.5);
    expect(Math.abs(offset.y)).toBeLessThanOrEqual(0.5);
    await back.click();
    await expect(page.locator('#list-screen')).toBeVisible();
  }
});

test('320px screen keeps long text, actions and modal within viewport', async ({ page, fixture }, testInfo) => {
  await page.setViewportSize({ width: 320, height: 640 });
  fixture.store.reset({ reminders: [reminder({ reminder_text: 'ДлинноеСлово'.repeat(100) })] });
  await openApp(page, fixture);
  const noOverflow = () => page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth);
  expect(await noOverflow()).toBe(true);
  const headerLayout = await page.locator('#list-screen-title').evaluate((title) => {
    const range = document.createRange();
    range.selectNodeContents(title);
    const text = range.getBoundingClientRect();
    const heading = title.getBoundingClientRect();
    const buttons = [...document.querySelectorAll('.header-actions button')]
      .map((button) => button.getBoundingClientRect());
    return {
      textFitsHeading: text.left >= heading.left - 1 && text.right <= heading.right + 1,
      textFitsViewport: text.left >= 0 && text.right <= window.innerWidth,
      textOverlapsButtons: buttons.some((button) => text.left < button.right && text.right > button.left
        && text.top < button.bottom && text.bottom > button.top),
    };
  });
  expect(headerLayout).toEqual({ textFitsHeading: true, textFitsViewport: true, textOverlapsButtons: false });
  await openDelete(page);
  expect(await noOverflow()).toBe(true);
  const modal = await page.getByRole('dialog').boundingBox();
  expect(modal.x).toBeGreaterThanOrEqual(0);
  expect(modal.x + modal.width).toBeLessThanOrEqual(321);
  const screenshotPath = testInfo.outputPath('320px-delete-dialog.png');
  await page.screenshot({ path: screenshotPath });
  await testInfo.attach('Диалог удаления при ширине 320px', { path: screenshotPath, contentType: 'image/png' });
  await page.keyboard.press('Escape');
  await content(page).click();
  expect(await noOverflow()).toBe(true);
  await expect(page.locator('#save-button')).toBeVisible();
});

for (const [schedule, controls, expected] of [
  ['yearly_date', [], {}],
  ['every_days', [['#interval-days', '3', 'fill']], { interval_days: 3 }],
  ['every_week', [['#interval-weeks', '2', 'fill'], ['#day-of-week', 'MON']], { interval_weeks: 2, day_of_week: 'MON' }],
  ['monthly_weekday', [['#month-week-number', '2'], ['#month-day-of-week', 'FRI']], { month_week_number: 2, day_of_week: 'FRI' }],
  ['monthly_day', [['#month-day', '0']], { month_day: 0 }],
]) {
  test(`${schedule} serializes only the selected schedule fields`, async ({ page, fixture }) => {
    await openApp(page, fixture);
    await createDraft(page);
    await page.locator('#schedule-type').selectOption(schedule);
    for (const [selector, value, action] of controls) {
      if (action === 'fill') await page.locator(selector).fill(value);
      else await page.locator(selector).selectOption(value);
    }
    await page.locator('#preview-button').click();
    await expect(page.locator('#preview')).toBeVisible();
    const preview = requests(fixture, 'POST', '/api/tma/reminder-preview')[0].body;
    expect(preview).toMatchObject({ schedule_type: schedule, start_at: '2035-05-20T12:00',
      interval_days: null, interval_weeks: null, day_of_week: null, month_week_number: null, month_day: null, ...expected });
    await page.locator('#save-button').click();
    await expect(content(page)).toBeVisible();
    expect(requests(fixture, 'POST', '/api/tma/reminders')[0].body).toEqual(preview);
    await content(page).click();
    await expect(page.locator('#schedule-type')).toBeDisabled();
    await expect(page.locator('#reminder-kind')).toBeDisabled();
    await expect(page.locator('#start-date-field')).toBeHidden();
    await expect(page.locator('#start-time')).toBeVisible();
    for (const [selector, value] of controls) {
      await expect(page.locator(selector)).toHaveValue(value);
    }
    await page.locator('#reminder-text').fill('Изменён только текст');
    await page.locator('#save-button').click();
    await expect(content(page)).toContainText('Изменён только текст');
    expect(requests(fixture, 'PUT', '/api/tma/reminders/1')[0].body).toMatchObject({
      schedule_type: schedule, expected_revision: 1,
      interval_days: null, interval_weeks: null, day_of_week: null,
      month_week_number: null, month_day: null, ...expected,
    });
  });
}

test.describe('reminder timezone is independent of browser and chat timezone', () => {
  test.use({ timezoneId: 'UTC' });

  test('last send uses the reminder calendar day and only appears for a confirmed send', async ({ page, fixture }) => {
    // Monday just after midnight in Berlin, following a 23-hour Sunday.
    await page.clock.setFixedTime(new Date('2026-03-29T22:05:00Z'));
    fixture.store.reset({ timezone: 'UTC', reminders: [
      reminder({ id: 1, timezone_name: 'Europe/Berlin', last_sent_at: '2026-03-29T22:02:00Z' }),
      reminder({ id: 2, timezone_name: 'Europe/Berlin', last_sent_at: '2026-03-29T21:55:00Z' }),
      reminder({ id: 3, timezone_name: 'Europe/Berlin', last_sent_at: '2026-03-28T22:55:00Z' }),
      reminder({ id: 4, timezone_name: 'UTC', last_sent_at: null }),
      reminder({ id: 5, timezone_name: 'UTC' }),
    ] });
    await openApp(page, fixture);
    await expect(content(page, 1)).toHaveAccessibleDescription('Последняя отправка: сегодня в 00:02 · Europe/Berlin');
    await expect(content(page, 2)).toHaveAccessibleDescription('Последняя отправка: вчера в 23:55 · Europe/Berlin');
    await expect(content(page, 3)).toHaveAccessibleDescription(/Последняя отправка: 28 мар\. 2026 г\., 23:55 · Europe\/Berlin/);
    for (const id of [4, 5]) {
      await expect(content(page, id)).not.toContainText('Последняя отправка');
    }
    fixture.store.reminders.find((item) => item.id === 4).last_sent_at = '2026-03-29T21:30:00Z';
    await page.locator('#reload-button').click();
    await expect(content(page, 4).locator('.reminder-next-run + time')).toHaveText('Последняя отправка: сегодня в 21:30');
    await expect(content(page, 4).locator('time + .reminder-period')).toBeVisible();
    await content(page, 4).click();
    await page.locator('#reminder-text').fill('Уточнить текст');
    await page.locator('#save-button').click();
    await expect(content(page, 4)).toHaveAccessibleDescription('Последняя отправка: сегодня в 21:30');
  });

  for (const [timezone, offset] of [
    ['Asia/Yekaterinburg', '+05:00'], ['Europe/Moscow', '+03:00'], ['UTC', '+00:00'],
  ]) {
    test(`card and editor preserve local date and time in ${timezone}`, async ({ page, fixture }) => {
      const startAt = `2035-05-20T00:30:00${offset}`;
      fixture.store.reset({ timezone: 'UTC', reminders: [reminder({
        timezone_name: timezone, start_at: startAt, next_run_at: startAt,
      })] });
      await openApp(page, fixture);
      await expect(card(page).locator('.reminder-next-run')).toContainText('20 мая 2035');
      await expect(content(page)).toContainText('00:30');
      await content(page).click();
      await expect(page.locator('#start-date')).toHaveValue('2035-05-20');
      await expect(page.locator('#start-time')).toHaveValue('00:30');
      await expect(page.locator('#timezone-name')).toHaveValue(timezone);
      await page.locator('#reminder-text').fill('Сохранить местное время');
      await page.locator('#save-button').click();
      await expect(content(page)).toContainText('Сохранить местное время');
      expect(requests(fixture, 'PUT', '/api/tma/reminders/1')[0].body).toMatchObject({
        start_at: '2035-05-20T00:30', timezone_name: timezone,
      });
    });
  }
});

test('new reminder preview explains a skipped local time and shows the actual first delivery', async ({ page, fixture }) => {
  await page.clock.install({ time: new Date('2026-03-28T12:00:00Z') });
  fixture.store.reset({ timezone: 'Europe/Berlin' });
  await openApp(page, fixture);
  await createDraft(page, 'Проверить часы');
  await page.locator('#start-date').fill('2026-03-29');
  await page.locator('#start-time').fill('02:30');
  const notice = 'Из-за перевода часов 29.03.2026 время 02:30 пропускается. Напоминание запланировано на 03:00 (Europe/Berlin).';
  fixture.store.queueFault('POST', '/api/tma/reminder-preview', { rawBody: JSON.stringify({
    reminder_text: 'Проверить часы', schedule_type: 'once', timezone_name: 'Europe/Berlin',
    start_at: '2026-03-29T02:30:00+01:00', next_run_at: '2026-03-29T03:00:00+02:00',
    next_run_notice: notice, is_repeating: false,
  }) });
  await page.locator('#preview-button').click();
  await expect(page.locator('#preview')).toContainText(notice);
  await expect(page.locator('#preview .preview-next').filter({ hasText: 'Первое срабатывание' })).toContainText('03:00');
  await expect(page.locator('#start-time')).toHaveValue('02:30');
  expect(requests(fixture, 'POST', '/api/tma/reminder-preview')[0].body).toMatchObject({
    start_at: '2026-03-29T02:30', timezone_name: 'Europe/Berlin',
  });
});

test('editing a reminder anchored in a skipped hour preserves the selected local schedule', async ({ page, fixture }) => {
  await page.clock.install({ time: new Date('2026-03-28T12:00:00Z') });
  const notice = 'Из-за перевода часов 29.03.2026 время 02:30 пропускается. Напоминание запланировано на 03:00 (Europe/Berlin).';
  const original = reminder({ schedule_type: 'every_days', interval_days: 2, is_repeating: true,
    timezone_name: 'Europe/Berlin', start_at: '2026-03-29T02:30:00+01:00',
    next_run_at: '2026-03-29T03:00:00+02:00', next_run_notice: notice });
  fixture.store.reset({ reminders: [original], timezone: 'UTC' });
  await openApp(page, fixture);
  await expect(content(page)).toContainText(notice);
  await content(page).click();
  await expect(page.locator('#start-time')).toHaveValue('02:30');
  await page.locator('#reminder-text').fill('Изменён только текст');
  fixture.store.queueFault('PUT', '/api/tma/reminders/1', { rawBody: JSON.stringify({
    ...original, reminder_text: 'Изменён только текст', revision: 2,
  }) });
  await page.locator('#save-button').click();
  await expect(content(page)).toContainText('Изменён только текст');
  await expect(content(page)).toContainText(notice);
  expect(requests(fixture, 'PUT', '/api/tma/reminders/1')[0].body).toMatchObject({
    start_at: '2026-03-29T02:30', timezone_name: 'Europe/Berlin', interval_days: 2,
    expected_revision: 1,
  });
  await content(page).click();
  await expect(page.locator('#start-time')).toHaveValue('02:30');
});

test('auto-delete switch belongs to the form and is available for text and weather', async ({ page, fixture }) => {
  await openApp(page, fixture);
  await createDraft(page);
  const toggle = page.locator('#delete-after-two-days');
  await expect(toggle).toHaveAttribute('type', 'checkbox');
  await expect(toggle).toHaveAttribute('name', 'delete_after_two_days');
  await expect(toggle).toHaveRole('switch');
  await expect(toggle).toHaveAccessibleName('Удалять сообщение через 2 дня');
  expect(await toggle.evaluate((input) => input.form?.id)).toBe('reminder-form');
  const help = page.locator('[aria-describedby="auto-delete-tooltip"]');
  await help.focus();
  await expect(page.locator('#auto-delete-tooltip')).toBeVisible();
  await expect(help).toHaveAccessibleDescription('Сообщение будет удалено примерно через два дня.');
  for (const kind of ['text', 'weather']) {
    await page.locator('#reminder-kind').selectOption(kind);
    await expect(toggle).toBeEnabled();
    await toggle.check();
    await expect(toggle).toBeChecked();
    await toggle.uncheck();
    await expect(toggle).not.toBeChecked();
  }
});

for (const theme of ['light', 'dark']) {
  test(`primary action text has readable contrast in ${theme} theme`, async ({ page, fixture }) => {
    await page.emulateMedia({ colorScheme: theme });
    await openApp(page, fixture);
    await expect(page.locator('html')).toHaveAttribute('data-theme', theme);
    const contrast = await page.locator('#create-reminder-button').evaluate((button) => {
      const style = getComputedStyle(button);
      const luminance = (color) => {
        const rgb = color.match(/^rgb\((\d+), (\d+), (\d+)\)$/);
        if (!rgb) throw new Error(`Expected opaque RGB color, received ${color}`);
        const channels = rgb.slice(1).map((value) => {
          const channel = Number(value) / 255;
          return channel <= 0.04045 ? channel / 12.92 : ((channel + 0.055) / 1.055) ** 2.4;
        });
        return channels[0] * 0.2126 + channels[1] * 0.7152 + channels[2] * 0.0722;
      };
      const foreground = luminance(style.color);
      const background = luminance(style.backgroundColor);
      return (Math.max(foreground, background) + 0.05) / (Math.min(foreground, background) + 0.05);
    });
    expect(contrast).toBeGreaterThanOrEqual(4.5);
  });
}

test('yearly edit sends February 29 without exposing a fake year and displays backend next date', async ({ page, fixture }) => {
  fixture.store.reset({ reminders: [reminder({ schedule_type: 'yearly_date', is_repeating: true,
    start_at: '2023-06-01T12:00:00+05:00', next_run_at: '2035-06-01T12:00:00+05:00' })] });
  await openApp(page, fixture);
  await content(page).click();
  await expect(page.locator('#yearly-date-field')).toBeVisible();
  await page.locator('#yearly-month').selectOption('2');
  await page.locator('#yearly-day').selectOption('29');
  await page.locator('#start-time').fill('08:15');
  // Dates are canned backend results; no scheduling algorithm is reimplemented here.
  const preview = {
    reminder_text: 'Полить тестовый цветок', reminder_kind: 'text', schedule_type: 'yearly_date',
    start_at: '2024-02-29T08:15:00+05:00', next_run_at: '2036-02-29T08:15:00+05:00',
    timezone_name: 'Asia/Yekaterinburg', is_repeating: true, period: 'каждый год 29 февраля',
    delete_after_two_days: false, requires_completion: false, repeat_interval_minutes: null,
  };
  fixture.store.queueFault('POST', '/api/tma/reminder-preview', { rawBody: JSON.stringify(preview) });
  await page.locator('#preview-button').click();
  await expect(page.locator('#next-notification-value')).toContainText('2036');
  await expect(page.locator('#preview')).toContainText('29 февраля');
  const payload = requests(fixture, 'POST', '/api/tma/reminder-preview')[0].body;
  expect(payload).toMatchObject({ start_at: '2000-02-29T08:15', reminder_id: 1, expected_revision: 1 });
  const saved = reminder({ ...preview, revision: 2 });
  fixture.store.queueFault('PUT', '/api/tma/reminders/1', { rawBody: JSON.stringify(saved) });
  await page.locator('#save-button').click();
  await expect(content(page)).toContainText('2036');
  expect(requests(fixture, 'PUT', '/api/tma/reminders/1')[0].body.start_at).toBe('2000-02-29T08:15');
});

for (const action of ['save', 'preview']) {
  test(`${action} HTTP 500 keeps the draft and re-enables form controls`, async ({ page, fixture }) => {
    await openApp(page, fixture);
    await createDraft(page);
    const pathname = action === 'save' ? '/api/tma/reminders' : '/api/tma/reminder-preview';
    fixture.store.queueFault('POST', pathname, { status: 500 });
    await page.locator(action === 'save' ? '#save-button' : '#preview-button').click();
    await expect(page.locator('#form-status')).toContainText('ошибки сервера');
    await expect(page.locator('#reminder-text')).toHaveValue('Купить тестовый чай');
    await expect(page.locator('#reminder-text')).toBeEnabled();
    await expect(page.locator('#save-button')).toBeEnabled();
    await expect(page.locator(action === 'save' ? '#save-button' : '#preview-button')).toBeFocused();
    expect(fixture.store.reminders).toHaveLength(0);
  });
}

test('422 validation error names the field without discarding the draft', async ({ page, fixture }) => {
  await openApp(page, fixture);
  await createDraft(page);
  fixture.store.queueFault('POST', '/api/tma/reminders', { status: 422,
    body: { detail: [{ loc: ['body', 'start_at'], msg: 'Input should be a valid datetime' }] } });
  await page.locator('#save-button').click();
  await expect(page.locator('#form-status')).toContainText('Время срабатывания: укажи корректные дату и время');
  await expect(page.locator('#reminder-text')).toHaveValue('Купить тестовый чай');
  await expect(page.locator('#start-date')).toHaveValue('2035-05-20');
  expect(fixture.store.reminders).toHaveLength(0);
});

test('preview timeout aborts after 20 seconds and restores the form', async ({ page, fixture }) => {
  await page.clock.install();
  await openApp(page, fixture);
  await createDraft(page);
  await withHeldResponse(page, '/api/tma/reminder-preview', async (reached) => {
    await page.locator('#preview-button').click();
    await reached;
    await expect(page.locator('#reminder-text')).toBeDisabled();
    await page.clock.fastForward(20_001);
    await expect(page.locator('#form-status')).toContainText('отвечает слишком долго');
    await expect(page.locator('#reminder-text')).toBeEnabled();
    await expect(page.locator('#reminder-text')).toHaveValue('Купить тестовый чай');
    await expect(page.locator('#preview-button')).toBeFocused();
  });
  await page.locator('#preview-button').click();
  await expect(page.locator('#preview')).toBeVisible();
  expect(fixture.store.reminders).toHaveLength(0);
});
