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

async function expectIcon(container, name) {
  // A missing symbol leaves the <svg> box in place but its <use> has no painted bounds.
  await expect(container.locator(`svg[aria-hidden="true"] use[href="#icon-${name}"]`)).toBeVisible();
}

async function expectUniformParameters(container) {
  const color = await container.evaluate(el => getComputedStyle(el).color);
  const time = container.locator('.reminder-next-run time');
  const size = await time.evaluate(el => getComputedStyle(el).fontSize);
  await expect(time).toHaveCSS('font-weight', '400');
  await expect(time).toHaveCSS('color', color);
  const rows = container.locator('.reminder-period, .reminder-chip, .reminder-auto-delete');
  for (const row of await rows.all()) {
    await expect(row).toHaveCSS('font-size', size);
    await expect(row).toHaveCSS('font-weight', '400');
    await expect(row).toHaveCSS('color', color);
    await expect(row).toHaveCSS('margin-top', '4px');
  }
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
  await expectIcon(page.locator('#fatal-error-screen'), 'flower');
  await expect(page.locator('#fatal-error-message')).toContainText('Не удалось подтвердить запуск через Telegram.');
  await expect(page.locator('#list-screen')).toBeHidden();
  expect(await page.evaluate(() => typeof window.Telegram)).toBe('undefined');
  expect(fixture.store.requests).toEqual([]);
  await page.locator('#retry-bootstrap-button').click();
  await expect(page.locator('#fatal-error-screen')).toBeVisible();
  expect(fixture.store.requests).toEqual([]);
});

test('the same flower appears during loading, in the header and in the empty list', async ({ page, fixture }) => {
  await withHeldResponse(page, '/api/tma/bootstrap', async (reached) => {
    await page.goto(appUrl(fixture));
    await reached;
    await expectIcon(page.locator('#loading-state'), 'flower');
  });
  await expectIcon(page.locator('.hero'), 'flower');
  await expectIcon(page.locator('.empty-state'), 'flower');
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
  await expect(page.locator('#list-status')).toHaveText('Напоминание удалено.');
  await expect(page.locator('#list-status')).toBeInViewport({ ratio: 1 });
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
      if (autoDelete) await expect(content(page).locator('.reminder-auto-delete')).toHaveText('Автоудаление через 2 дня');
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
      await page.locator('#preview-button').click();
      await expect(page.locator('#preview .preview-title')).toHaveText(updatedText);
      const deletion = page.locator('#preview .reminder-auto-delete');
      if (autoDelete) await expect(deletion).toHaveText('Автоудаление через 2 дня');
      else await expect(deletion).toHaveCount(0);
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
  await expect(page.locator('#preview .reminder-chip, #preview .reminder-auto-delete')).toHaveText([
    'Каждые 30 минут до выполнения', 'Автоудаление через 2 дня после отметки',
  ]);
  await expectIcon(page.locator('#preview .reminder-chip'), 'check-square');
  await expectIcon(page.locator('#preview .reminder-auto-delete'), 'trash');
  await expectUniformParameters(page.locator('#preview'));
  await expect(page.locator('#preview use[href="#icon-repeat"]')).toHaveCount(0);
  await expect(page.locator('#preview')).not.toContainText('Один раз');
  await page.locator('#save-button').click();
  await expect(card(page)).toContainText('Каждые 30 минут до выполнения');
  await expect(card(page)).toContainText('Автоудаление через 2 дня после отметки');
  await expectIcon(content(page).locator('.reminder-chip'), 'check-square');
  await expect(content(page).locator('use[href="#icon-repeat"]')).toHaveCount(0);
  expect(fixture.store.reminders[0]).toMatchObject({ requires_completion: true, repeat_interval_minutes: 30 });
  await createDraft(page);
  await page.locator('#requires-completion').check();
  await page.locator('#reminder-kind').selectOption('weather');
  await expect(page.locator('#completion-field')).toBeHidden();
  await expect(page.locator('#requires-completion')).not.toBeChecked();
  await page.locator('#reminder-text').fill('Екатеринбург; Пермь');
  await page.locator('#preview-button').click();
  await expect(page.locator('#preview .reminder-period, #preview .reminder-chip, #preview .field-hint')).toHaveText([
    'Один раз', 'Прогноз погоды', 'Бот проверит названия при подготовке прогноза.',
  ]);
  await expectIcon(page.locator('#preview'), 'weather');
  await expectUniformParameters(page.locator('#preview'));
  await expect(page.locator('#preview .reminder-period svg')).toHaveCount(0);
  await expect(page.locator('#preview')).not.toContainText('до выполнения');
  await page.locator('#save-button').click();
  await expect(card(page, 2)).toContainText('Прогноз погоды');
  await expectIcon(content(page, 2), 'weather');
  await expect(content(page, 2).locator('.reminder-period svg')).toHaveCount(0);
  expect(fixture.store.reminders[1]).toMatchObject({ reminder_kind: 'weather', requires_completion: false, repeat_interval_minutes: null });
});

test('schedule hints explain the first matching date and only warn about applicable gaps', async ({ page, fixture }) => {
  await openApp(page, fixture);
  await createDraft(page);
  const schedule = page.locator('#schedule-type');
  const hint = page.locator('#schedule-hint');
  await expect(page.locator('#start-at-label')).toHaveText('Когда напомнить');
  await schedule.selectOption('every_week');
  await expect(page.locator('#start-at-label')).toHaveText('Дата начала и время напоминания');
  await expect(hint).toContainText('в первый подходящий день');
  await schedule.selectOption('monthly_day');
  await page.locator('#month-day').selectOption('31');
  await expect(hint).toContainText('Месяцы без 31-го пропускаются');
  await expect(hint).toContainText('выбери «Последний день»');
  await expect(page.locator('#month-day option[value="0"]')).toHaveText('Последний день');
  await page.locator('#month-day').selectOption('0');
  await expect(hint).not.toContainText('пропускаются');
  await schedule.selectOption('monthly_weekday');
  await page.locator('#month-week-number').selectOption('5');
  await expect(hint).toContainText('меньше 5 раз');
  await schedule.selectOption('yearly_date');
  await page.locator('#start-date').fill('2036-02-29');
  await expect(hint).toHaveText('29 февраля бывает только в високосные годы.');
  await schedule.selectOption('once');
  await expect(hint).toBeHidden();
});

test('private chat without a title uses a Russian label and skips group warnings', async ({ page, fixture }) => {
  fixture.store.reset({ reminders: [reminder({ schedule_type: 'every_days', is_repeating: true, interval_days: 1 })] });
  await page.route('**/api/tma/bootstrap', async (route) => {
    const response = await route.fetch();
    const bootstrap = await response.json();
    bootstrap.context.chat = { id: 123456, type: 'private' };
    bootstrap.context.chat_type = 'private';
    bootstrap.context.chat_id = 123456;
    bootstrap.active_reminders[0].chat_id = 123456;
    await route.fulfill({ response, json: bootstrap });
  });
  await openApp(page, fixture);
  await expect(page.locator('#chat-title')).toHaveText('Личный чат');
  await openDelete(page);
  await expect(page.getByRole('dialog')).toContainText('Все повторы прекратятся.');
  await expect(page.getByRole('dialog')).not.toContainText('у всех в чате');
  await page.keyboard.press('Escape');
  await content(page).click();
  await page.locator('[aria-describedby="completion-tooltip"]').focus();
  await expect(page.locator('#completion-tooltip')).toBeVisible();
  await expect(page.locator('#completion-group-hint')).toBeHidden();
});

test('text counter counts emoji once and rejects overlong drafts without cutting them', async ({ page, fixture }) => {
  await openApp(page, fixture);
  const field = page.locator('#reminder-text');
  const counter = page.locator('#reminder-text-counter');
  const error = page.locator('#reminder-text-error');
  await createDraft(page, 'я'.repeat(399));
  await expect(counter).toBeHidden();
  await field.fill('я'.repeat(399) + '🌷');
  await expect(counter).toBeVisible();
  await expect(counter).toHaveText('400 / 500');
  const text = 'я'.repeat(499) + '🌷';
  await field.fill(text + '!');
  await page.locator('#preview-button').click();
  await expect(error).toContainText('500 символов');
  await expect(counter).toHaveText('501 / 500');
  await expect(field).toHaveValue(text + '!');
  expect(requests(fixture, 'POST', '/api/tma/reminder-preview')).toHaveLength(0);
  await page.locator('#requires-completion').check();
  await page.locator('#save-button').click();
  await expect(error).toContainText('500 символов');
  expect(requests(fixture, 'POST', '/api/tma/reminders')).toHaveLength(0);
  await field.fill(text);
  await expect(error).toBeHidden();
  await expect(counter).toHaveText('500 / 500');
  await page.locator('#preview-button').click();
  await expect(page.locator('.preview-title')).toHaveText(text);
  expect(requests(fixture, 'POST', '/api/tma/reminder-preview')[0].body.reminder_text).toBe(text);
  await page.locator('#save-button').click();
  await expect(card(page)).toBeVisible();
  expect(requests(fixture, 'POST', '/api/tma/reminders')[0].body.reminder_text).toBe(text);
  await createDraft(page);
  await expect(counter).toBeHidden();
});

test('weather keeps its own limit when a long draft changes kind', async ({ page, fixture }) => {
  await openApp(page, fixture);
  const locations = ['А', 'Б', 'В', 'Г', 'Д'].map((letter) => letter.repeat(100)).join('; ');
  await createDraft(page, locations);
  await expect(page.locator('#reminder-text-counter')).toBeVisible();
  await page.locator('#reminder-kind').selectOption('weather');
  await expect(page.locator('#reminder-text-counter')).toBeHidden();
  await expect(page.locator('#reminder-text-hint')).toContainText('до 600');
  await page.locator('#preview-button').click();
  await expect(page.locator('.preview-title')).toHaveText(locations);
  expect(requests(fixture, 'POST', '/api/tma/reminder-preview')[0].body.reminder_text).toBe(locations);
});

test('weather limits stop invalid requests and preserve locations', async ({ page, fixture }) => {
  await openApp(page, fixture);
  await createDraft(page);
  await page.locator('#reminder-kind').selectOption('weather');
  const locations = 'Москва; Пермь; Омск; Томск; Уфа; Казань';
  await page.locator('#reminder-text').fill(locations);
  await page.locator('#preview-button').click();
  await expectInlineError(page, 'reminder-text', 'Оставь до 5 населённых пунктов.');
  await expect(page.locator('#reminder-text')).toHaveValue(locations);
  await expect(page.locator('#form-status')).toBeHidden();
  await page.locator('#reminder-text').fill('Пермь');
  await expect(page.locator('#reminder-text-error')).toBeHidden();
  expect(requests(fixture, 'POST', '/api/tma/reminder-preview')).toHaveLength(0);
});

test('two weather errors share one field without a duplicate form summary', async ({ page, fixture }) => {
  await openApp(page, fixture);
  await createDraft(page);
  await page.locator('#reminder-kind').selectOption('weather');
  const field = page.locator('#reminder-text');
  const longName = 'А'.repeat(101);
  const cities = 'Пермь; Омск; Томск; Уфа; Казань';
  await field.fill(longName + '; ' + cities);
  await page.locator('#preview-button').click();
  await expect(field).toBeFocused();
  await expectInlineError(page, 'reminder-text', /Оставь до 5 населённых пунктов\./);
  await expect(page.locator('#reminder-text-error')).toContainText(/Сократи «.+» до 100 символов\./);
  await expect(page.locator('#form-status')).toBeHidden();
  await field.fill('Москва; ' + cities);
  await expectInlineError(page, 'reminder-text', 'Оставь до 5 населённых пунктов.');
  await expect(page.locator('#form-status')).toBeHidden();
  await field.fill(cities);
  await expect(page.locator('#reminder-text-error')).toBeHidden();
  await expect(field).not.toHaveAttribute('aria-invalid', 'true');
  expect(requests(fixture, 'POST', '/api/tma/reminder-preview')).toHaveLength(0);
});

async function expectInlineError(page, fieldId, message, errorId = fieldId + '-error') {
  const field = page.locator('#' + fieldId);
  const error = page.locator('#' + errorId);
  await expect(error).toBeVisible();
  await expect(error).toHaveText(message);
  await expect(field).toHaveAttribute('aria-invalid', 'true');
  await expect(field).toHaveAttribute('aria-describedby', new RegExp(`(?:^| )${errorId}(?: |$)`));
  const control = await field.boundingBox();
  expect((await error.boundingBox()).y).toBeGreaterThanOrEqual(control.y + control.height);
}

test('correcting each field updates only the remaining validation errors without moving focus', async ({ page, fixture }) => {
  await openApp(page, fixture);
  await page.locator('#create-reminder-button').click();
  await page.locator('#schedule-type').selectOption('every_week');
  await page.locator('#preview-button').click();
  const summary = page.locator('#form-status');
  const textField = page.locator('#reminder-text');
  await expect(textField).toBeFocused();
  await expect(textField).toHaveAttribute('aria-invalid', 'true');
  await expect(page.locator('#reminder-text-error')).toBeVisible();
  await expect(summary).toHaveText('Проверь выделенные поля.');
  await textField.fill('Планёрка');
  await expect(textField).toBeFocused();
  await expect(textField).not.toHaveAttribute('aria-invalid', 'true');
  await expect(page.locator('#reminder-text-error')).toBeHidden();
  await expect(summary).toHaveText('Проверь выделенные поля.');
  await expectInlineError(page, 'interval-weeks', 'Введи целое число от 1.');
  await expectInlineError(page, 'day-of-week', 'Выбери день недели.');
  await page.locator('#interval-weeks').fill('2');
  await expect(page.locator('#interval-weeks')).toBeFocused();
  await expect(page.locator('#interval-weeks')).not.toHaveAttribute('aria-invalid', 'true');
  await expect(page.locator('#interval-weeks-error')).toBeHidden();
  await expectInlineError(page, 'day-of-week', 'Выбери день недели.');
  await expect(summary).toBeHidden();
  await page.locator('#schedule-type').selectOption('once');
  await expect(summary).toBeHidden();
  await expect(page.locator('#day-of-week')).not.toHaveAttribute('aria-invalid', 'true');
  await expect(page.locator('#day-of-week-error')).toBeHidden();
  expect(requests(fixture, 'POST', '/api/tma/reminder-preview')).toHaveLength(0);
});

test('monthly schedule puts separate errors under the week number and weekday', async ({ page, fixture }) => {
  await openApp(page, fixture);
  await createDraft(page);
  await page.locator('#schedule-type').selectOption('monthly_weekday');
  await page.locator('#preview-button').click();
  await expect(page.locator('#month-week-number')).toBeFocused();
  await expect(page.locator('#form-status')).toHaveText('Проверь выделенные поля.');
  await expectInlineError(page, 'month-week-number', 'Выбери номер.');
  await expectInlineError(page, 'month-day-of-week', 'Выбери день недели.');
  await page.locator('#month-week-number').selectOption('2');
  await expect(page.locator('#month-week-number-error')).toBeHidden();
  await expect(page.locator('#form-status')).toBeHidden();
  await expectInlineError(page, 'month-day-of-week', 'Выбери день недели.');
  await page.locator('#month-day-of-week').selectOption('FRI');
  await expect(page.locator('#month-day-of-week-error')).toBeHidden();
  await expect(page.locator('#reminder-form [aria-invalid="true"]')).toHaveCount(0);
  expect(requests(fixture, 'POST', '/api/tma/reminder-preview')).toHaveLength(0);
});

for (const [mode, field, message] of [
  ['create', 'start-time', 'Укажи время напоминания.'],
  ['create', 'start-date', 'Выбери дату напоминания.'],
  ['yearly edit', 'start-time', 'Укажи время напоминания.'],
  ['yearly edit', 'yearly-month', 'Укажи месяц ежегодного напоминания.'],
  ['yearly edit', 'yearly-day', 'Укажи день ежегодного напоминания.'],
]) {
  test(`${mode} preview focuses and marks only the missing ${field}`, async ({ page, fixture }) => {
    const yearly = mode === 'yearly edit';
    if (yearly) fixture.store.reset({ reminders: [reminder({ schedule_type: 'yearly_date', is_repeating: true })] });
    await openApp(page, fixture);
    if (yearly) await content(page).click();
    else await createDraft(page);

    const missing = page.locator(`#${field}`);
    const setValue = (value) => field.startsWith('yearly-') ? missing.selectOption(value) : missing.fill(value);
    const original = await missing.inputValue();
    await setValue('');
    await page.locator('#preview-button').click();
    const dateGroup = field.startsWith('yearly-') ? 'yearly-date' : 'start-at';
    const error = page.locator(`#${dateGroup}-field #${dateGroup}-error`);
    const invalid = page.locator('#reminder-form [aria-invalid="true"]');
    await expect(missing).toBeFocused();
    await expect(missing).toHaveAttribute('aria-invalid', 'true');
    await expect(invalid).toHaveCount(1);
    await expect(error).toBeVisible();
    await expect(error).toHaveText(message);
    await expect(missing).toHaveAccessibleDescription(new RegExp(message));
    await expect(page.locator(`[aria-describedby~="${dateGroup}-error"]`)).toHaveCount(1);
    await expect(page.locator('#form-status')).toBeHidden();
    expect(requests(fixture, 'POST', '/api/tma/reminder-preview')).toHaveLength(0);

    await setValue(original);
    await expect(error).toBeHidden();
    await expect(invalid).toHaveCount(0);
  });
}

test('saving an incomplete date and time moves the error to the remaining empty field', async ({ page, fixture }) => {
  await openApp(page, fixture);
  await createDraft(page);
  const date = page.locator('#start-date');
  const time = page.locator('#start-time');
  const error = page.locator('#start-at-error');
  await date.fill('');
  await time.fill('');
  await page.locator('#save-button').click();
  await expect(date).toBeFocused();
  await expect(date).toHaveAttribute('aria-invalid', 'true');
  await expect(time).toHaveAttribute('aria-invalid', 'true');

  await date.fill('2035-05-20');
  await expect(date).not.toHaveAttribute('aria-invalid', 'true');
  await expect(error).toHaveText('Укажи время напоминания.');
  await page.locator('#save-button').click();
  await expect(time).toBeFocused();
  await expect(error).toBeVisible();
  expect(requests(fixture, 'POST', '/api/tma/reminders')).toHaveLength(0);
  await time.fill('12:00');
  await expect(error).toBeHidden();
  await page.locator('#save-button').click();
  await expect(content(page)).toBeVisible();
  expect(requests(fixture, 'POST', '/api/tma/reminders')).toHaveLength(1);
});

for (const theme of ['light', 'dark']) {
  test(`inline date errors are distinct from hints and clear on correction in ${theme}`, async ({ page, fixture }) => {
    await page.emulateMedia({ colorScheme: theme });
    await openApp(page, fixture);
    await createDraft(page);
    fixture.store.queueFault('POST', '/api/tma/reminder-preview', {
      status: 400, body: { detail: 'start_at must be in the future.' },
    });
    await page.locator('#preview-button').click();
    const error = page.locator('#start-at-error');
    await expect(error).toBeVisible();
    await expect(page.locator('#start-date')).toHaveAccessibleDescription(/уже прошло/);
    const hintColor = await page.locator('#start-at-hint').evaluate((el) => getComputedStyle(el).color);
    const labelColor = await page.locator('#start-at-label').evaluate((el) => getComputedStyle(el).color);
    await expect(error).not.toHaveCSS('color', hintColor);
    await expect(error).not.toHaveCSS('color', labelColor);
    await page.locator('#reminder-text').fill('Уточнённый текст');
    await expect(error).toBeVisible();
    await page.locator('#start-time').fill('14:00');
    await expect(error).toBeHidden();
    await expect(page.locator('#start-date')).not.toHaveAttribute('aria-invalid', 'true');
  });
}

for (const [schedule, field] of [
  ['every_hours', 'interval-hours'], ['every_days', 'interval-days'], ['every_week', 'interval-weeks'],
]) {
  test(`invalid hidden ${schedule} field does not block changing to once`, async ({ page, fixture }) => {
    await openApp(page, fixture);
    await createDraft(page);
    await page.locator('#schedule-type').selectOption(schedule);
    await page.locator(`#${field}`).fill('0');
    await page.locator('#schedule-type').selectOption('once');
    await page.locator('#save-button').click();
    await expect(content(page)).toContainText('Купить тестовый чай');
    const payload = requests(fixture, 'POST', '/api/tma/reminders')[0].body;
    expect(payload).toMatchObject({
      schedule_type: 'once', interval_days: null, interval_weeks: null,
    });
    for (const key of ['interval_hours', 'window_start', 'window_end']) {
      expect(payload).not.toHaveProperty(key);
    }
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
    await expect(page.locator('#save-button')).toHaveText('Создаём…');
    await expect(page.locator('#form-back-button')).toBeDisabled();
  });
  await expect(content(page)).toBeVisible();
  expect(requests(fixture, 'POST', '/api/tma/reminders')).toHaveLength(1);
  expect(fixture.store.reminders).toHaveLength(1);
});

test('long list shows create, edit and delete feedback next to the focused reminder', async ({ page, fixture }) => {
  await page.setViewportSize({ width: 360, height: 650 });
  fixture.store.reset({ reminders: Array.from({ length: 15 }, (_, i) => reminder({ id: i + 1 })) });
  await openApp(page, fixture);
  const status = page.locator('#list-status');
  async function expectResult(id, message) {
    await expect(content(page, id)).toBeFocused();
    await expect(status).toHaveText(message);
    await expect(status).toBeInViewport({ ratio: 1 });
    await expect(card(page, id)).toBeInViewport({ ratio: 1 });
    const box = await status.boundingBox();
    expect(box.y + box.height).toBeLessThanOrEqual((await card(page, id).boundingBox()).y);
    expect(await page.evaluate(() => scrollY)).toBeGreaterThan(0);
  }
  await createDraft(page);
  await page.locator('#save-button').click();
  await expectResult(16, 'Напоминание создано.');
  await content(page, 16).click();
  await page.locator('#reminder-text').fill('Новый текст');
  await page.locator('#save-button').click();
  await expectResult(16, 'Напоминание обновлено.');
  await openDelete(page, 16);
  await withHeldResponse(page, '/api/tma/reminders/16?*', async (reached) => {
    await page.getByRole('dialog').getByRole('button', { name: 'Удалить', exact: true }).click();
    await reached;
    await expect(status).toHaveText('Удаляем…');
    await expect(status).toBeInViewport({ ratio: 1 });
    await expect(menu(page, 16)).toBeDisabled();
    await expect(card(page, 16)).toHaveAttribute('aria-busy', 'true');
    await expect(content(page, 16)).not.toHaveCSS('opacity', '1');
    for (const neighbor of [content(page, 15), menu(page, 15)]) {
      await expect(neighbor).toBeDisabled();
      await expect(neighbor).toHaveCSS('opacity', '1');
    }
  });
  await expectResult(15, 'Напоминание удалено.');
  await expect(card(page, 16)).toHaveCount(0);
  expect(requests(fixture, 'DELETE', '/api/tma/reminders/16')).toHaveLength(1);
  await withHeldResponse(page, '/api/tma/bootstrap', async (reached) => {
    await page.locator('#reload-button').click();
    await reached;
    await expect(status).toHaveText('Обновляем список…');
  });
  await expect(status).toHaveText('Список обновлён.');
  await expect(status).toBeInViewport({ ratio: 1 });
});

test('failed delete leaves the error and trigger visible at the end of a long list', async ({ page, fixture }) => {
  fixture.store.reset({ reminders: Array.from({ length: 15 }, (_, i) => reminder({ id: i + 1 })) });
  await openApp(page, fixture);
  fixture.store.queueFault('DELETE', '/api/tma/reminders/15', { status: 503 });
  await openDelete(page, 15);
  await page.getByRole('dialog').getByRole('button', { name: 'Удалить', exact: true }).click();
  await expect(menu(page, 15)).toBeFocused();
  await expect(page.locator('#list-status')).toContainText('временно недоступен');
  await expect(page.locator('#list-status')).toBeInViewport({ ratio: 1 });
  await expect(menu(page, 15)).toBeInViewport({ ratio: 1 });
  await expect(card(page, 15)).not.toHaveAttribute('aria-busy', 'true');
  await expect(content(page, 15)).toBeEnabled();
  await expect(content(page, 15)).toHaveCSS('opacity', '1');
  expect(fixture.store.reminders).toHaveLength(15);
});

async function loseCreateResponse(page) {
  // Deliver the request to the fixture, then lose its response at the browser boundary.
  // Destroying a reused HTTP socket alone may trigger a transparent Chromium retry.
  await page.route('**/api/tma/reminders', async (route) => {
    const response = await route.fetch();
    expect(response.status()).toBe(201);
    await route.abort('connectionreset');
  }, { times: 1 });
  await page.locator('#save-button').click();
  await expect(page.locator('#form-status')).toContainText('Снова нажми «Создать» без правок — дубликата не будет.');
}

test('lost create response retries the same idempotency key without a duplicate', async ({ page, fixture }) => {
  await openApp(page, fixture);
  await createDraft(page);
  await loseCreateResponse(page);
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
    await expect(page.locator('#form-status')).toContainText('Не удалось получить данные.');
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
    await expect(page.locator('#form-status')).toContainText('Напоминание уже изменили. Твои правки пока в форме. При сохранении они заменят последние изменения.');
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

test('lower right corner of Delete targets the reminder that opened the menu', async ({ page, fixture }) => {
  fixture.store.reset({ reminders: [
    reminder({ id: 1, reminder_text: 'Забрать заказ' }),
    reminder({ id: 2, reminder_text: 'Купить чай' }),
  ] });
  await openApp(page, fixture);
  await menu(page, 1).click();
  const remove = card(page, 1).getByRole('button', { name: 'Удалить', exact: true });
  const box = await remove.boundingBox();
  await page.mouse.click(box.x + box.width - 12, box.y + box.height - 8);
  await expect(page.getByRole('dialog')).toContainText('Забрать заказ');
  await expect(menu(page, 2)).toHaveAttribute('aria-expanded', 'false');
});

test('a reminder exactly at each display limit keeps its last character', async ({ page, fixture }) => {
  const short = 'я'.repeat(79) + '🌷';
  const medium = 'ю'.repeat(149) + '🌼';
  fixture.store.reset({ reminders: [
    reminder({ id: 1, reminder_text: short }),
    reminder({ id: 2, reminder_text: medium }),
  ] });
  await openApp(page, fixture);
  await expect(content(page, 2).locator('.reminder-title')).toHaveText(medium);
  await openDelete(page);
  await expect(page.getByRole('dialog').locator('.modal-excerpt')).toHaveText(short);
});

test('only the card and delete dialog shorten the text to 150 and 80 characters including ellipses', async ({ page, fixture }) => {
  await page.setViewportSize({ width: 320, height: 568 });
  const dialogStart = 'а'.repeat(78) + '🌷';
  const cardStart = dialogStart + 'б'.repeat(69) + '🌼';
  const fullText = cardStart + 'в'.repeat(351);
  fixture.store.reset({ reminders: [reminder({ reminder_text: fullText, requires_completion: true, repeat_interval_minutes: 60 })] });
  await openApp(page, fixture);
  await page.locator('html').evaluate((root) => { root.style.fontSize = '20px'; });
  await expect(content(page).locator('.reminder-title')).toHaveText(cardStart + '…');
  await openDelete(page);
  const dialog = page.getByRole('dialog');
  await expect(dialog).toContainText('Отменить удаление нельзя. ' + dialogStart + '…', { useInnerText: true });
  await expect(dialog.locator('#delete-confirmation-description')).toBeInViewport({ ratio: 1 });
  await expect(dialog.getByRole('button', { name: 'Удалить', exact: true })).toBeInViewport({ ratio: 1 });
  await page.keyboard.press('Escape');
  await content(page).click();
  await expect(page.locator('#reminder-text')).toHaveValue(fullText);
  await expect(page.locator('#reminder-text-counter')).toHaveText('500 / 500');
  await page.locator('#preview-button').click();
  await expect(page.locator('.preview-title')).toHaveText(fullText);
  await page.locator('#save-button').click();
  await expect(card(page)).toBeVisible();
  expect(requests(fixture, 'PUT', '/api/tma/reminders/1')[0].body.reminder_text).toBe(fullText);
});

test('last reminder menu fits above the trigger without scrolling and Escape restores focus', async ({ page, fixture }) => {
  fixture.store.reset({ reminders: Array.from({ length: 12 }, (_, i) =>
    reminder({ id: i + 1, reminder_text: `Запись ${i + 1}` })) });
  await openApp(page, fixture);
  const trigger = menu(page, 12);
  await trigger.scrollIntoViewIfNeeded();
  const scrollY = await page.evaluate(() => window.scrollY);
  await trigger.press('Enter');
  const actions = page.locator('#reminder-actions-12');
  await expect(actions.getByRole('button', { name: 'Изменить' })).toBeFocused();
  await expect(actions).toBeInViewport({ ratio: 1 });
  expect(await page.evaluate(() => window.scrollY)).toBe(scrollY);
  await page.keyboard.press('Escape');
  await expect(actions).toBeHidden();
  await expect(trigger).toBeFocused();
});

test('delete modal cancel, Escape and keyboard focus leave the reminder intact', async ({ page, fixture }) => {
  fixture.store.reset({ reminders: [reminder()] });
  await openApp(page, fixture);
  await openDelete(page);
  const dialog = page.getByRole('dialog');
  const cancel = dialog.getByRole('button', { name: 'Отмена' });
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
  await expect(page.getByRole('button', { name: 'Скопировать команду /app' })).toBeHidden();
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
  await expect(page.locator('#fatal-error-message')).toContainText('Время сеанса истекло.');
  await expect(page.locator('#fatal-error-message')).toContainText('нажми «Открыть Незабудку» в ответе бота');
  await expect(page.getByRole('button', { name: 'Попробовать снова' })).toBeVisible();
  await expect(page.getByRole('button', { name: 'Скопировать команду /app' })).toBeHidden();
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
  await expectIcon(screen, 'flower');
  await expect(screen.getByRole('heading', { name: 'Срок действия ссылки истёк', exact: true })).toBeVisible();
  const copy = screen.getByRole('button', { name: 'Скопировать команду /app', exact: true });
  await expect(copy).toBeVisible();
  const hint = screen.getByText('Вернись в нужный чат, вставь команду и отправь. В ответе бота нажми «Открыть Незабудку».', { exact: true });
  await expect(hint).toBeVisible();
  const buttonBounds = await copy.boundingBox();
  expect((await hint.boundingBox()).y).toBeGreaterThanOrEqual(buttonBounds.y + buttonBounds.height);
  await expect(screen.getByRole('button', { name: 'Попробовать снова' })).toBeHidden();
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
    await screen.getByRole('button', { name: 'Скопировать команду /app' }).click();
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
  await expect(message).toContainText('нажми «Открыть Незабудку» в ответе бота');
  await expect(message).toContainText('Отправь /app в нужном чате Telegram');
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
  await expect(message).toContainText('нажми «Открыть Незабудку» в ответе бота');
  await expect(message).toContainText('Отправь /app в нужном чате Telegram');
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

test('matching device timezone is informational and manual settings remain available', async ({ page, fixture }) => {
  await openApp(page, fixture);
  await page.locator('#settings-button').click();
  const apply = page.locator('#use-device-timezone-button');
  await expect(apply).toHaveText('Часовые пояса совпадают');
  await expect(apply).toBeDisabled();
  await page.locator('#settings-back-button').press('Tab');
  await expect(page.locator('#chat-timezone-name')).toBeFocused();
  expect(requests(fixture, 'PUT', '/api/tma/timezone')).toHaveLength(0);

  await page.locator('#chat-timezone-name').fill('Europe/Moscow');
  await page.locator('#timezone-save-button').click();
  await expect(page.locator('#timezone-summary-text')).toContainText('Europe/Moscow');
  await expect(apply).toHaveText('Использовать для чата');
  await expect(apply).toBeEnabled();
});

test('applying the device timezone locks controls and leaves the saved match inactive', async ({ page, fixture }) => {
  fixture.store.reset({ timezone: 'Europe/Moscow' });
  await openApp(page, fixture);
  await page.locator('#settings-button').click();
  const apply = page.locator('#use-device-timezone-button');
  await expect(page.locator('#device-timezone-name')).toHaveText('Asia/Yekaterinburg');
  await expect(apply).toHaveText('Использовать для чата');
  await withHeldResponse(page, '/api/tma/timezone', async (reached) => {
    await apply.click();
    await reached;
    await expect(apply).toHaveText('Сохраняем…');
    await expect(apply).toBeDisabled();
    await expect(page.locator('#timezone-save-button')).toBeDisabled();
    await expect(page.locator('#timezone-summary-text')).toContainText('Europe/Moscow');
  });
  await expect(page.locator('#settings-status')).toContainText('Для чата выбран часовой пояс устройства (Asia/Yekaterinburg). Изменение касается только новых напоминаний.');
  await expect(page.locator('#timezone-summary-text')).toContainText('Asia/Yekaterinburg');
  await expect(apply).toBeDisabled();
  await expect(page.locator('#settings-screen-title')).toBeFocused();
  await page.locator('#settings-back-button').click();
  await expect(page.locator('#chat-title')).toHaveText('Тестовый чат');
  await page.locator('#settings-button').click();
  await expect(apply).toHaveText('Часовые пояса совпадают');
  await expect(apply).toBeDisabled();
  await expect(page.locator('#chat-timezone-name')).toHaveValue('Asia/Yekaterinburg');
  expect(requests(fixture, 'PUT', '/api/tma/timezone').map((request) => request.body))
    .toEqual([{ timezone_name: 'Asia/Yekaterinburg' }]);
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
    await expect(page.locator('#timezone-save-button')).toHaveText('Сохраняем…');
  });
  await expect(page.locator('#settings-status')).toContainText('временно недоступен');
  await expect(page.locator('#timezone-save-button')).toHaveText('Сохранить часовой пояс');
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
  await expectInlineError(page, 'chat-timezone-name', 'Не удалось распознать часовой пояс.');
  await expect(page.locator('#settings-status')).toBeHidden();
  await expect(page.locator('#chat-timezone-name')).toBeFocused();
  await expect(page.locator('#chat-timezone-name')).toHaveValue('Invalid/Timezone');
  expect(fixture.store.timezone).toBe('Asia/Yekaterinburg');
  await page.locator('#chat-timezone-name').fill('Europe/Moscow');
  await expect(page.locator('#chat-timezone-name-error')).toBeHidden();
  await expect(page.locator('#settings-status')).toBeHidden();
  await expect(page.locator('#chat-timezone-name')).not.toHaveAttribute('aria-invalid', 'true');
  await page.locator('#timezone-save-button').click();
  await expect(page.locator('#settings-status')).toContainText('Часовой пояс чата обновлён (Europe/Moscow). Изменение касается только новых напоминаний.');
  await page.locator('#settings-back-button').click();
  await expect(content(page)).toContainText('Asia/Yekaterinburg');
  await content(page).click();
  await expect(page.locator('#timezone-name')).toHaveValue('Asia/Yekaterinburg');
});

test('native date and time share a row only when the available field width allows it', async ({ page, fixture }) => {
  await openApp(page, fixture);
  await createDraft(page);
  for (const [width, inset, sideBySide] of [
    [320, 0, false], [360, 0, false], [390, 0, true], [390, 24, false], [420, 0, true], [480, 0, true],
  ]) {
    await page.setViewportSize({ width, height: 844 });
    await page.locator('html').evaluate((root, left) => {
      root.style.setProperty('--tg-safe-area-inset-left', left + 'px');
    }, inset);
    const row = await page.locator('#start-at-fields').boundingBox();
    const date = await page.locator('#start-date[type=date]').boundingBox();
    const time = await page.locator('#start-time[type=time]').boundingBox();
    expect(date.x).toBeCloseTo(row.x);
    expect(time.x + time.width).toBeCloseTo(row.x + row.width);
    expect(row.x + row.width).toBeLessThanOrEqual(width);
    if (sideBySide) {
      expect(time.y).toBeCloseTo(date.y);
      expect(time.x).toBeGreaterThan(date.x + date.width);
      expect(date.width).toBeGreaterThanOrEqual(170);
      expect(time.width).toBeGreaterThanOrEqual(136);
    } else {
      expect(time.y).toBeGreaterThan(date.y + date.height);
      expect(date.width).toBeCloseTo(row.width);
      expect(time.width).toBeCloseTo(row.width);
    }
  }
});

test('large text stacks the pickers and keeps action labels intact', async ({ page, fixture }) => {
  fixture.store.reset({ reminders: [reminder({ schedule_type: 'yearly_date', is_repeating: true })] });
  await openApp(page, fixture);
  await page.locator('#create-reminder-button').click();
  await page.locator('html').evaluate((root) => { root.style.fontSize = '20px'; });
  for (const width of [320, 390]) {
    await page.setViewportSize({ width, height: 844 });
    const date = await page.locator('#start-date').boundingBox();
    const time = await page.locator('#start-time').boundingBox();
    expect(time.y).toBeGreaterThan(date.y + date.height);
    const lines = await page.locator('.form-actions button:visible').evaluateAll((buttons) =>
      buttons.map((button) => {
        const range = document.createRange();
        range.selectNodeContents(button);
        return range.getClientRects().length;
      }));
    expect(lines).toEqual([1, 1]);
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(width);
  }
  await page.setViewportSize({ width: 320, height: 844 });
  await page.locator('#schedule-type').selectOption('monthly_day');
  async function expectOptionsToFit(id) {
    const clipped = await page.locator(id).evaluate((select) => {
      const style = getComputedStyle(select);
      const available = select.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight);
      const context = document.createElement('canvas').getContext('2d');
      context.font = style.font;
      return [...select.options].map(option => option.label)
        .filter(label => context.measureText(label).width > available);
    });
    expect(clipped, id).toEqual([]);
  }
  await expectOptionsToFit('#schedule-type');
  await expectOptionsToFit('#month-day');
  await page.locator('#form-back-button').click();
  await content(page).click();
  await expectOptionsToFit('#yearly-month');
  await expectOptionsToFit('#yearly-day');
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(320);
});

test('native date and time indicators open their own pickers in the shared row', async ({ page, fixture }) => {
  await openApp(page, fixture);
  await page.locator('#create-reminder-button').click();
  for (const id of ['#start-date', '#start-time']) {
    const input = page.locator(id);
    const box = await input.boundingBox();
    await input.click({ position: { x: box.width - 22, y: box.height / 2 } });
    await expect(page.locator(id + ':open')).toBeVisible();
    await page.keyboard.press('Escape');
    await expect(page.locator(id + ':open')).toHaveCount(0);
  }
});

test('yearly editor keeps month and day separate, full-width time and compact fixed values', async ({ page, fixture }) => {
  fixture.store.reset({ reminders: [reminder({ schedule_type: 'yearly_date', is_repeating: true })] });
  await openApp(page, fixture);
  await content(page).click();
  await expect(page.locator('#start-date')).toBeHidden();
  await expect(page.locator('#yearly-month')).toBeVisible();
  await expect(page.locator('#yearly-day')).toBeVisible();
  for (const width of [320, 390, 430, 480]) {
    await page.setViewportSize({ width, height: 844 });
    const row = await page.locator('#start-at-fields').boundingBox();
    const time = await page.locator('#start-time').boundingBox();
    expect(time.width).toBeCloseTo(row.width);
    for (const id of ['#reminder-kind-static', '#schedule-type-static']) {
      const fixed = page.locator(id);
      await expect(fixed).toBeVisible();
      expect((await fixed.boundingBox()).height).toBeLessThan(time.height);
    }
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(width);
  }
});

test('pending labels leave creation and editing actions in place', async ({ page, fixture }) => {
  await openApp(page, fixture);
  await createDraft(page);
  await page.locator('#preview-button').click();
  await expect(page.locator('#preview')).toBeVisible();
  const positions = () => page.locator('.form-actions button:visible').evaluateAll((buttons) =>
    buttons.map((button) => ({ x: button.offsetLeft, y: button.offsetTop, width: button.offsetWidth })));
  const create = await positions();
  expect(create[0].y).toBe(create[1].y);
  await withHeldResponse(page, '/api/tma/reminders', async (reached) => {
    await page.locator('#save-button').click();
    await reached;
    expect(await positions()).toEqual(create);
  });
  await content(page).click();
  await page.locator('#preview-button').click();
  await expect(page.locator('#preview')).toBeVisible();
  const edit = await positions();
  expect(edit[0].y).toBeLessThan(edit[1].y);
  expect(edit[1].y).toBe(edit[2].y);
  await withHeldResponse(page, '/api/tma/reminders/1', async (reached) => {
    await page.locator('#save-button').click();
    await reached;
    await expect(page.locator('#save-button')).toHaveText('Сохраняем…');
    expect(await positions()).toEqual(edit);
  });
  await expect(content(page)).toBeVisible();
});

test('back arrow is centered on the settings and reminder screens', async ({ page, fixture }) => {
  await openApp(page, fixture);
  for (const opener of ['#settings-button', '#create-reminder-button']) {
    await page.locator(opener).click();
    const back = page.getByRole('button', { name: 'Вернуться к списку напоминаний' });
    await expectIcon(back, 'back');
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

test('320px cards fit both dates on one line each and keep both years', async ({ page, fixture }) => {
  await page.clock.setFixedTime(new Date('2026-12-21T08:00:00Z'));
  await page.setViewportSize({ width: 320, height: 568 });
  fixture.store.reset({ reminders: [reminder({
    next_run_at: '2027-09-15T10:00:00+05:00', last_sent_at: '2026-09-12T07:00:00Z',
  })] });
  await openApp(page, fixture);
  const next = content(page).locator('.reminder-next-run');
  const last = content(page).locator('.reminder-last-sent');
  await expect(next).toHaveText('10:00 · 15 сентября 2027');
  await expect(last).toHaveText('Отправлено в 12:00 · 12 сентября 2026');
  await expectUniformParameters(content(page));
  const nextSize = await next.locator('time').evaluate(el => getComputedStyle(el).fontSize);
  await expect(last.locator('time')).toHaveCSS('font-size', nextSize);
  for (const row of [next, last]) {
    const fits = await row.evaluate(el => {
      // Check that every visible part of the row shares a line.
      const range = document.createRange();
      range.selectNodeContents(el);
      const boxes = [...range.getClientRects()].filter(rect => rect.width && rect.height);
      return el.scrollWidth <= el.clientWidth && boxes.length > 0
        && Math.max(...boxes.map(box => box.top)) < Math.min(...boxes.map(box => box.bottom));
    });
    expect(fits).toBe(true);
  }
});

test('header icons keep full-size targets in one row on narrow screens', async ({ page, fixture }) => {
  fixture.store.reset({ reminders: [reminder()] });
  await openApp(page, fixture);
  const reload = page.getByRole('button', { name: 'Обновить напоминания' });
  const settings = page.getByRole('button', { name: 'Открыть настройки' });
  await expectIcon(reload, 'reload');
  await expectIcon(settings, 'settings');
  await expectIcon(menu(page), 'menu');
  await expectIcon(content(page), 'clock');
  const firstCardTop = (await card(page).boundingBox()).y;
  for (const [width, inset] of [[390, 0], [360, 0], [360, 24], [351, 0], [320, 0], [320, 24]]) {
    await page.setViewportSize({ width, height: 844 });
    await page.locator('html').evaluate((root, left) => {
      root.style.setProperty('--tg-safe-area-inset-left', left + 'px');
    }, inset);
    const left = await reload.boundingBox();
    const right = await settings.boundingBox();
    expect(left.y).toBe(right.y);
    expect(left.x + left.width).toBeLessThanOrEqual(right.x);
    for (const button of [left, right]) {
      expect(button.width).toBeGreaterThanOrEqual(44);
      expect(button.height).toBeGreaterThanOrEqual(44);
    }
    const titleEnd = await page.locator('#list-screen-title').evaluate((title) => {
      const range = document.createRange();
      range.selectNodeContents(title);
      return range.getBoundingClientRect().right;
    });
    expect(titleEnd).toBeLessThanOrEqual(left.x);
    expect((await card(page).boundingBox()).y).toBeLessThanOrEqual(firstCardTop);
  }
  await expectIcon(content(page), 'clock');
  await expect(content(page).locator('.delivery-time')).toBeVisible();
});

test('desktop keyboard focus, hover, press and disabled states stay distinct', async ({ page, fixture }) => {
  await page.setViewportSize({ width: 1366, height: 900 });
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await openApp(page, fixture);
  const reload = page.locator('#reload-button');
  await page.keyboard.press('Tab');
  await expect(reload).toBeFocused();
  await expect(reload).toHaveCSS('outline-style', 'solid');
  const top = (await reload.boundingBox()).y;
  await reload.hover();
  await expect.poll(async () => (await reload.boundingBox()).y).toBeLessThan(top);
  await page.mouse.down();
  await expect.poll(async () => (await reload.boundingBox()).y).toBeGreaterThan(top);
  await withHeldResponse(page, '/api/tma/bootstrap', async (reached) => {
    await page.mouse.up();
    await reached;
    await expect(reload).toBeDisabled();
    await expect(reload).toHaveCSS('transform', 'none');
    await expect(reload).toHaveCSS('filter', 'none');
  });
  await expect(reload).toBeEnabled();
});

test('the list fills narrow windows and keeps the centered 480px layout as the window grows', async ({ page, fixture }) => {
  fixture.store.reset({ reminders: [reminder({ reminder_text: 'Длинное напоминание '.repeat(12) })] });
  await openApp(page, fixture);
  let compactLayout;
  for (const width of [320, 390, 480, 481, 640, 1366]) {
    await page.setViewportSize({ width, height: 844 });
    const app = await page.locator('#app').boundingBox();
    expect(app.width).toBe(Math.min(width, 480));
    expect(app.x).toBeCloseTo((width - app.width) / 2);
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(width);

    if (width < 480) continue;
    const reminderBox = await card(page).boundingBox();
    const layout = {
      titleSize: await page.locator('#list-screen-title').evaluate((title) => getComputedStyle(title).fontSize),
      cardWidth: reminderBox.width,
      cardTop: reminderBox.y - app.y,
      menuOffset: (await menu(page).boundingBox()).y - reminderBox.y,
    };
    if (width === 480) compactLayout = layout;
    else expect(layout).toEqual(compactLayout);
  }
});

for (const width of [320, 480, 1366]) {
  test(`settings and repeat fields stay in a single column at ${width}px`, async ({ page, fixture }) => {
    await page.setViewportSize({ width, height: 844 });
    await openApp(page, fixture);

    async function expectStacked(first, second) {
      const upper = await page.locator(first).boundingBox();
      const lower = await page.locator(second).boundingBox();
      expect(lower.y).toBeGreaterThanOrEqual(upper.y + upper.height);
      expect(lower.x).toBeCloseTo(upper.x);
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(width);
    }

    await page.locator('#settings-button').click();
    await expectStacked('#device-timezone-name', '#use-device-timezone-button');
    await expectStacked('#theme-title', '#theme-toggle-button');
    await page.locator('#settings-back-button').click();

    await page.locator('#create-reminder-button').click();
    await page.locator('#schedule-type').selectOption('every_week');
    await expectStacked('#interval-weeks', '#day-of-week');
  });
}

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
  await expect(page.getByRole('dialog')).toContainText('Напоминание удалится у всех в чате.');
  await expect(page.getByRole('dialog')).toContainText('Отменить удаление нельзя.');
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
  const splitWords = await page.locator('.form-actions button:visible').evaluateAll((buttons) =>
    buttons.flatMap((button) => {
      const text = button.firstChild;
      const range = document.createRange();
      return [...text.textContent.matchAll(/\S+/g)].filter((match) => {
        range.setStart(text, match.index);
        range.setEnd(text, match.index + match[0].length);
        return range.getClientRects().length > 1;
      }).map(([word]) => word);
    }));
  expect(splitWords).toEqual([]);
});

for (const [schedule, controls, expected] of [
  ['yearly_date', [], {}],
  ['every_hours', [['#interval-hours', '5', 'fill']], { interval_hours: 5, window_end: null }],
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
    await expectIcon(page.locator('#preview .reminder-period'), 'repeat');
    const preview = requests(fixture, 'POST', '/api/tma/reminder-preview')[0].body;
    expect(preview).toMatchObject({ schedule_type: schedule, start_at: '2035-05-20T12:00',
      interval_days: null, interval_weeks: null, day_of_week: null, month_week_number: null, month_day: null, ...expected });
    expect(preview).not.toHaveProperty('window_start');
    await page.locator('#save-button').click();
    await expect(content(page)).toBeVisible();
    await expectIcon(content(page).locator('.reminder-period'), 'repeat');
    expect(requests(fixture, 'POST', '/api/tma/reminders')[0].body).toEqual(preview);
    await content(page).click();
    await expect(page.locator('#schedule-type')).toBeDisabled();
    await expect(page.locator('#reminder-kind')).toBeDisabled();
    if (schedule === 'every_hours') {
      await expect(page.locator('#start-date')).toBeVisible();
      await expect(page.locator('#start-date')).toHaveValue('2035-05-20');
    } else {
      await expect(page.locator('#start-date-field')).toBeHidden();
    }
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

test('hourly window shows daily times and survives preview, creation and editing', async ({ page, fixture }) => {
  await page.clock.setFixedTime(new Date('2035-05-20T12:00:00+05:00'));
  await openApp(page, fixture);
  await createDraft(page);
  const toggle = page.getByRole('switch', { name: 'Напоминать только до указанного времени' });
  const start = page.getByLabel('Во сколько начинать');
  const end = page.locator('#window-end');
  const hint = page.locator('#schedule-hint');
  await expect(page.locator('#hourly-fields')).toBeHidden();
  await page.locator('#schedule-type').selectOption({ label: 'Интервал в часах' });
  await page.locator('#interval-hours').fill('4');
  await expect(toggle).not.toBeChecked();
  await expect(start).toHaveValue('12:00');
  await expect(page.getByLabel('С какого дня')).toBeVisible();
  await expect(page.locator('#reminder-form input[type="time"]:visible')).toHaveCount(1);
  await expect(end).toBeDisabled();
  await expect(hint).toContainText('круглосуточно');
  await toggle.check();
  await expect(page.locator('#start-at-label')).toBeHidden();
  await expect(page.locator('#reminder-form input[type="time"]:visible')).toHaveCount(2);
  await expect(page.getByLabel('До скольки напоминать')).toBeVisible();
  await expect(start).toHaveValue('12:00');
  await expect(end).toHaveValue('22:00');
  await start.fill('08:00');
  await expect(hint).toHaveText('Ежедневно в 08:00, 12:00, 16:00 и 20:00.');
  await start.fill('09:15');
  await end.fill('17:15');
  await expect(hint).toHaveText('Ежедневно в 09:15, 13:15 и 17:15.');
  const fields = { schedule_type: 'every_hours', interval_hours: 4, start_at: '2035-05-20T09:15', window_end: '17:15' };
  const firstRun = '2035-05-20T13:15:00+05:00';
  const cardTime = content(page).locator('.reminder-next-run time');
  const editorTime = page.locator('#next-notification-value .delivery-time');
  fixture.store.queueFault('POST', '/api/tma/reminder-preview', { status: 200, body: reminder({
    schedule_type: 'every_hours', start_at: '2035-05-20T09:15:00+05:00', is_repeating: true,
    period: 'раз в 4 часа с 09:15 до 17:15', next_run_at: firstRun,
  }) });
  await page.locator('#preview-button').click();
  await expect(page.locator('#preview time')).toHaveText('13:15 · 20 мая 2035');
  await expect(start).toHaveValue('09:15');
  const preview = requests(fixture, 'POST', '/api/tma/reminder-preview')[0].body;
  expect(preview).toMatchObject(fields);
  expect(preview).not.toHaveProperty('window_start');
  fixture.store.queueFault('POST', '/api/tma/reminders', { nextRunAt: firstRun });
  await page.locator('#save-button').click();
  await expect(cardTime).toHaveText('13:15 · 20 мая 2035');
  await content(page).click();
  await expect(editorTime).toHaveText('13:15');
  expect(requests(fixture, 'POST', '/api/tma/reminders')[0].body).toEqual(preview);
  await expect(toggle).toBeChecked();
  await expect(start).toHaveValue('09:15');
  await expect(end).toHaveValue('17:15');
  await page.locator('#interval-hours').fill('3');
  await expect(hint).toHaveText('Ежедневно в 09:15, 12:15 и 15:15.');
  await expect(page.locator('#next-notification-value')).toContainText('Расписание изменилось');
  const editedRun = '2035-05-20T12:15:00+05:00';
  fixture.store.queueFault('POST', '/api/tma/reminder-preview', { nextRunAt: editedRun });
  await page.locator('#preview-button').click();
  await expect(page.locator('#preview time')).toHaveText('12:15 · 20 мая 2035');
  await expect(editorTime).toHaveText('12:15');
  await expect(start).toHaveValue('09:15');
  expect(requests(fixture, 'POST', '/api/tma/reminder-preview')[1].body).toMatchObject({
    ...fields, interval_hours: 3, reminder_id: 1, expected_revision: 1,
  });
  fixture.store.queueFault('PUT', '/api/tma/reminders/1', { nextRunAt: editedRun });
  await page.locator('#save-button').click();
  await expect(cardTime).toHaveText('12:15 · 20 мая 2035');
  await content(page).click();
  await expect(editorTime).toHaveText('12:15');
  expect(requests(fixture, 'PUT', '/api/tma/reminders/1')[0].body).toMatchObject({
    ...fields, interval_hours: 3, expected_revision: 1,
  });
  await toggle.uncheck();
  await expect(end).toBeHidden();
  await expect(start).toHaveValue('09:15');
  fixture.store.queueFault('PUT', '/api/tma/reminders/1', { nextRunAt: editedRun });
  await page.locator('#save-button').click();
  await expect(content(page)).toBeVisible();
  await expect(cardTime).toHaveText('12:15 · 20 мая 2035');
  expect(requests(fixture, 'PUT', '/api/tma/reminders/1')[1].body).toMatchObject({
    interval_hours: 3, start_at: '2035-05-20T09:15', window_end: null, expected_revision: 2,
  });
  expect(requests(fixture, 'PUT', '/api/tma/reminders/1')[1].body).not.toHaveProperty('window_start');
  await page.locator('#create-reminder-button').click();
  await page.locator('#schedule-type').selectOption('every_hours');
  await expect(toggle).not.toBeChecked();
  await expect(page.locator('#interval-hours')).toHaveValue('');
  await toggle.check();
  await expect(start).toHaveValue('08:00');
  await expect(end).toHaveValue('22:00');
});

test('hourly defaults use today in the chat even just before midnight and preserve manual edits', async ({ page, fixture }) => {
  // The browser is already on May 21, and the usual five-minute offset rolls over too.
  await page.clock.setFixedTime(new Date('2035-05-20T23:57:00+03:00'));
  fixture.store.reset({ timezone: 'Europe/Moscow' });
  await openApp(page, fixture);
  await page.locator('#create-reminder-button').click();
  await page.locator('#reminder-text').fill('Размяться');
  const schedule = page.locator('#schedule-type');
  const date = page.locator('#start-date');
  const time = page.locator('#start-time');
  await expect(date).toHaveValue('2035-05-21');
  await expect(time).toHaveValue('00:02');
  await schedule.selectOption('every_hours');
  await expect(date).toHaveValue('2035-05-20');
  await expect(time).toHaveValue('08:00');
  await page.locator('#interval-hours').fill('5');
  await schedule.selectOption('once');
  await expect(date).toHaveValue('2035-05-21');
  await expect(time).toHaveValue('00:02');
  await time.fill('07:25');
  await schedule.selectOption('every_hours');
  await expect(date).toHaveValue('2035-05-20');
  await expect(time).toHaveValue('07:25');
  await date.fill('2035-05-19');
  await page.locator('#preview-button').click();
  await expectInlineError(page, 'start-date', 'Выбери сегодня или более позднюю дату.', 'start-at-error');
  await expect(time).not.toHaveAttribute('aria-invalid', 'true');
  expect(requests(fixture, 'POST', '/api/tma/reminder-preview')).toHaveLength(0);
  await date.fill('2035-05-20');
  await schedule.selectOption('every_days');
  await schedule.selectOption('every_hours');
  await expect(date).toHaveValue('2035-05-20');
  await expect(time).toHaveValue('07:25');
  await page.locator('#save-button').click();
  await expect(content(page)).toBeVisible();
  expect(requests(fixture, 'POST', '/api/tma/reminders')[0].body).toMatchObject({
    timezone_name: 'Europe/Moscow', start_at: '2035-05-20T07:25', interval_hours: 5, window_end: null,
  });
});

test('hourly retries across midnight keep the original day and idempotency key', async ({ page, fixture }) => {
  await page.clock.setFixedTime(new Date('2035-05-20T23:59:00+05:00'));
  await openApp(page, fixture);
  await createDraft(page);
  await page.locator('#schedule-type').selectOption('every_hours');
  await page.locator('#interval-hours').fill('2');
  await loseCreateResponse(page);
  await page.clock.setFixedTime(new Date('2035-05-21T00:01:00+05:00'));
  await page.locator('#save-button').click();
  await expect(content(page)).toBeVisible();
  const attempts = requests(fixture, 'POST', '/api/tma/reminders');
  expect(attempts).toHaveLength(2);
  expect(attempts[1].idempotencyKey).toBe(attempts[0].idempotencyKey);
  expect(attempts[1].body).toEqual(attempts[0].body);
  expect(fixture.store.reminders).toHaveLength(1);
});

test('hourly edits preserve an old anchor until the timing changes, using the reminder timezone', async ({ page, fixture }) => {
  await page.clock.setFixedTime(new Date('2035-05-20T23:57:00+03:00'));
  const nextRun = '2035-05-21T04:15:00+03:00';
  fixture.store.reset({ reminders: [reminder({
    schedule_type: 'every_hours', is_repeating: true, interval_hours: 5, window_end: null,
    timezone_name: 'Europe/Moscow', start_at: '2035-05-10T08:15:00+03:00',
    next_run_at: nextRun,
  })] });
  await openApp(page, fixture);
  await content(page).click();
  const date = page.locator('#start-date');
  const time = page.locator('#start-time');
  const hours = page.locator('#interval-hours');
  const toggle = page.locator('#use-hourly-window');
  await expect(date).toHaveValue('2035-05-10');
  await expect(time).toHaveValue('08:15');
  await page.locator('#reminder-text').fill('Только новый текст');
  fixture.store.queueFault('POST', '/api/tma/reminder-preview', { nextRunAt: nextRun });
  await page.locator('#preview-button').click();
  await expect(page.locator('#preview')).toBeVisible();
  await expect(page.locator('#preview time')).toHaveText('04:15 · 21 мая 2035');
  expect(requests(fixture, 'POST', '/api/tma/reminder-preview')[0].body.start_at).toBe('2035-05-10T08:15');
  fixture.store.queueFault('PUT', '/api/tma/reminders/1', { nextRunAt: nextRun });
  await page.locator('#save-button').click();
  await expect(content(page).locator('.reminder-next-run time')).toHaveText('04:15 · 21 мая 2035');
  await content(page).click();
  await expect(page.locator('#next-notification-value time')).toHaveAttribute('datetime', nextRun);
  await expect(date).toHaveValue('2035-05-10');
  await expect(time).toHaveValue('08:15');
  expect(requests(fixture, 'PUT', '/api/tma/reminders/1')[0].body.start_at).toBe('2035-05-10T08:15');
  await hours.fill('3');
  await expect(date).toHaveValue('2035-05-20');
  await hours.fill('5');
  await expect(date).toHaveValue('2035-05-10');
  await toggle.check();
  await expect(date).toHaveValue('2035-05-20');
  await toggle.uncheck();
  await expect(date).toHaveValue('2035-05-10');
  await time.fill('07:45');
  await expect(date).toHaveValue('2035-05-20');
  fixture.store.queueFault('POST', '/api/tma/reminder-preview', { nextRunAt: '2035-05-21T03:45:00+03:00' });
  await page.locator('#preview-button').click();
  await expect(page.locator('#preview')).toBeVisible();
  await expect(page.locator('#preview time')).toHaveText('03:45 · 21 мая 2035');
  expect(requests(fixture, 'POST', '/api/tma/reminder-preview')[1].body.start_at).toBe('2035-05-20T07:45');
  await date.fill('2035-05-25');
  await hours.fill('2');
  await expect(date).toHaveValue('2035-05-25');
  await page.locator('#save-button').click();
  await content(page).click();
  expect(requests(fixture, 'PUT', '/api/tma/reminders/1')[1].body).toMatchObject({
    start_at: '2035-05-25T07:45', interval_hours: 2,
  });
  await time.fill('09:05');
  await expect(date).toHaveValue('2035-05-25');
});

test('hourly completion keeps the repeat interval and distinguishes scheduled notifications', async ({ page, fixture }) => {
  await page.setViewportSize({ width: 320, height: 640 });
  await openApp(page, fixture);
  await createDraft(page);
  await page.locator('#requires-completion').check();
  const repeat = page.locator('#completion-repeat-interval');
  await repeat.selectOption('120');
  await page.locator('#schedule-type').selectOption('every_hours');
  await page.locator('#interval-hours').fill('1');
  await page.locator('#use-hourly-window').check();
  await expect(repeat).toHaveValue('120');
  await expect(page.locator('#hourly-completion-hint')).toBeVisible();
  await expect(page.locator('#hourly-completion-hint')).toContainText('по расписанию, повторы предыдущего прекратятся');
  await page.locator('#preview-button').click();
  await expect(page.locator('#preview .preview-label')).toHaveText('Первое по расписанию');
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  await page.locator('#save-button').click();
  await expect(content(page).locator('.reminder-next-run')).toContainText('По расписанию');
  await expect(content(page)).toHaveAccessibleName(/По расписанию/);
  await content(page).click();
  await expect(page.locator('#next-notification-label')).toHaveText('Следующее по расписанию');
  await expect(repeat).toHaveValue('120');
  await page.locator('#preview-button').click();
  await expect(page.locator('#preview .preview-label')).toHaveText('Следующее по расписанию');
  await page.locator('#requires-completion').uncheck();
  await expect(page.locator('#next-notification-label')).toHaveText('Следующее напоминание');
  await expect(page.locator('#completion-repeat-hint')).toBeHidden();
});

test('hourly intervals and time boundaries are validated before making requests', async ({ page, fixture }) => {
  await openApp(page, fixture);
  await createDraft(page);
  await page.locator('#schedule-type').selectOption('every_hours');
  const hours = page.locator('#interval-hours');
  const end = page.locator('#window-end');
  await hours.fill('1.5');
  await page.locator('#save-button').click();
  await expectInlineError(page, 'interval-hours', 'Введи целое число от 1.');
  await hours.fill('876001');
  await expectInlineError(page, 'interval-hours', 'Введи число не больше 23.');
  await hours.fill('24');
  await expectInlineError(page, 'interval-hours', 'Введи число не больше 23.');
  await hours.fill('23');
  await expect(hours).not.toHaveAttribute('aria-invalid', 'true');
  await page.locator('#start-time').fill('08:00');
  await page.locator('#use-hourly-window').check();
  expect(await page.locator('#schedule-hint').textContent()).toBe('Ежедневно в 08:00.');
  await hours.fill('1');
  await end.fill('08:59');
  await expect(page.locator('#schedule-hint')).toHaveText('Ежедневно в 08:00.');
  await end.fill('09:00');
  await expect(page.locator('#schedule-hint')).toHaveText('Ежедневно в 08:00 и 09:00.');
  await end.fill('08:00');
  await page.locator('#preview-button').click();
  await expectInlineError(page, 'window-end', 'Выбери время позже начала в тот же день.');
  await expect(page.locator('#schedule-hint')).toBeHidden();
  await end.fill('07:00');
  await expectInlineError(page, 'window-end', 'Выбери время позже начала в тот же день.');
  await end.fill('');
  await expectInlineError(page, 'window-end', 'Укажи время окончания.');
  await page.locator('#start-time').fill('');
  await expectInlineError(page, 'start-time', 'Укажи время напоминания.', 'start-at-error');
  await page.locator('#save-button').click();
  expect(requests(fixture, 'POST', '/api/tma/reminder-preview')).toHaveLength(0);
  expect(requests(fixture, 'POST', '/api/tma/reminders')).toHaveLength(0);
  await page.locator('#use-hourly-window').uncheck();
  await expectInlineError(page, 'start-time', 'Укажи время напоминания.', 'start-at-error');
  await page.locator('#start-time').fill('08:00');
  await expect(page.locator('#reminder-form [aria-invalid="true"]')).toHaveCount(0);
  await page.locator('#save-button').click();
  await expect(content(page)).toBeVisible();
  expect(requests(fixture, 'POST', '/api/tma/reminders')[0].body).toMatchObject({
    interval_hours: 1, window_end: null,
  });
});

// Long words keep the six-line clamp exercised within the 150-character excerpt.
const longCardText = 'Зарегистрироваться. '.repeat(24).trim();

async function expectSixLines(title) {
  const lines = await title.evaluate((el) => el.getBoundingClientRect().height / parseFloat(getComputedStyle(el).lineHeight));
  expect(lines).toBeCloseTo(6, 1);
}

test('theme choice and icon survive reload without changing compact card geometry', async ({ page, fixture }) => {
  await page.emulateMedia({ colorScheme: 'light' });
  fixture.store.reset({ reminders: [reminder({ reminder_text: longCardText })] });
  await openApp(page, fixture);
  const title = content(page).locator('.reminder-title');
  const lightCard = await card(page).boundingBox();
  await expectSixLines(title);
  await page.locator('#settings-button').click();
  const toggle = page.locator('#theme-toggle-button');
  await expectIcon(toggle, 'moon');
  await expect(toggle).toHaveAccessibleName('Включить тёмную тему');
  await toggle.click();
  await expectIcon(toggle, 'sun');
  await expect(toggle).toHaveAccessibleName('Включить светлую тему');
  await page.reload();
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'dark');
  await expectSixLines(title);
  expect(await card(page).boundingBox()).toEqual(lightCard);
  await page.locator('#settings-button').click();
  await expectIcon(toggle, 'sun');
  await expect(toggle).toHaveAttribute('aria-pressed', 'true');
  await toggle.click();
  await expectIcon(toggle, 'moon');
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'light');
});

test('compact cards keep six lines and show the fourth delivery on a 390px phone', async ({ page, fixture }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  fixture.store.reset({ timezone: 'UTC', reminders: [
    reminder({ id: 1, timezone_name: 'UTC', reminder_text: 'Забрать заказ' }),
    reminder({ id: 2, timezone_name: 'UTC', reminder_text: 'Полить цветы',
      schedule_type: 'every_days', interval_days: 3, period: 'каждые 3 дн.',
      last_sent_at: '2035-05-17T07:00:00Z', requires_completion: true,
      repeat_interval_minutes: 60, delete_after_two_days: true }),
    reminder({ id: 3, timezone_name: 'Europe/Moscow', reminder_text: 'Созвон с командой',
      schedule_type: 'every_week', period: 'каждую неделю', last_sent_at: '2035-05-13T07:00:00Z' }),
    reminder({ id: 4, timezone_name: 'UTC', reminder_text: longCardText }),
  ] });
  await openApp(page, fixture);
  await expect(page.locator('#chat-title')).toHaveText('Тестовый чат · UTC');
  const first = content(page).locator('.reminder-next-run');
  await expect(first).toHaveText('07:00 · 20 мая 2035');
  await expect(first).not.toContainText('UTC');
  const second = content(page, 2);
  await expectIcon(second.locator('.reminder-period'), 'repeat');
  await expectIcon(second.locator('.reminder-chip'), 'check-square');
  await expectIcon(second.locator('.reminder-auto-delete'), 'trash');
  await expectUniformParameters(second);
  const muted = await second.locator('.reminder-auto-delete .icon').evaluate(el => getComputedStyle(el).color);
  await expect(second.locator('.reminder-last-sent')).toHaveCSS('color', muted);
  await expect(second.locator(':scope > *')).toHaveText([
    'Полить цветы', '07:00 · 20 мая 2035', 'Каждые 3 дн.', 'Каждый час до выполнения',
    'Автоудаление через 2 дня после отметки', 'Отправлено в 07:00 · 17 мая 2035',
  ]);
  for (const date of [second.locator('.reminder-next-run time'), second.locator('.reminder-last-sent time')]) {
    await expect(date).toHaveCSS('font-size', '14px');
    await expect(date).toHaveCSS('font-weight', '400');
  }
  await expect(content(page, 3).locator('.reminder-next-run')).toHaveText(/10:00.*Europe\/Moscow/);
  await expectSixLines(content(page, 4).locator('.reminder-title'));
  await expect(content(page, 4).locator('.reminder-next-run')).toBeInViewport({ ratio: 1 });
  await content(page, 4).click();
  await expect(page.locator('#reminder-text')).toHaveValue(longCardText);
});

test('cards without a scheduled delivery never show the original start as the next run', async ({ page, fixture }) => {
  fixture.store.reset({ reminders: [
    reminder({ id: 1, next_run_at: null }),
    reminder({ id: 2, next_run_at: null, requires_completion: true, awaiting_completion: true }),
  ] });
  await openApp(page, fixture);
  await expect(page.locator('#chat-title')).toHaveText('Тестовый чат');
  await expect(content(page, 1).locator('.reminder-next-run')).toHaveText('Следующее напоминание не запланировано');
  await expect(content(page, 2).locator('.reminder-next-run')).toHaveText('Ожидает выполнения');
  await expectIcon(content(page, 2), 'wait');
  await content(page, 2).click();
  await expect(page.locator('#completion-edit-hint')).toBeVisible();
  await page.locator('#form-back-button').click();
  await content(page, 1).click();
  await expect(page.locator('#completion-edit-hint')).toBeHidden();
});

test('saving without successful rescheduling explains the delivery risk', async ({ page, fixture }) => {
  fixture.store.reset({ reminders: [reminder()] });
  await openApp(page, fixture);
  await content(page).click();
  fixture.store.queueFault('PUT', '/api/tma/reminders/1', {
    status: 503, body: { detail: 'Reminder was updated, but rescheduling failed.' },
  });
  await page.locator('#save-button').click();
  await expect(page.locator('#form-status')).toHaveText('Расписание не обновилось. Правки сохранены, но напоминание может не прийти. Обнови список и проверь время.');
  expect(requests(fixture, 'PUT', '/api/tma/reminders/1')).toHaveLength(1);
});

test('short preview and both actions fit the 390px screen without scrolling', async ({ page, fixture }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await openApp(page, fixture);
  await createDraft(page, 'Забрать заказ из пункта выдачи');
  await expectIcon(page.getByRole('button', { name: 'Подробнее о повторе до выполнения' }), 'help');
  await expectIcon(page.getByRole('button', { name: 'Подробнее об автоматическом удалении' }), 'help');
  await page.locator('#preview-button').click();
  const result = page.locator('#preview');
  await expect(result).toBeInViewport({ ratio: 1 });
  await expectIcon(result.locator('.preview-label'), 'eye');
  await expectIcon(result, 'clock');
  await expect(result.locator('.preview-label, .preview-title, .preview-next, .reminder-period')).toHaveText([
    'Первое напоминание', 'Забрать заказ из пункта выдачи', '12:00 · 20 мая 2035', 'Один раз',
  ]);
  await expect(result.locator('.preview-next time')).toHaveCSS('font-size', '14px');
  await expect(result.locator('.preview-next time')).toHaveCSS('font-weight', '400');
  await expect(result).not.toContainText('Обычное');
  await expect(result.locator('.preview-chip, .reminder-menu-button, .reminder-last-sent')).toHaveCount(0);
  await expect(page.locator('#preview-button')).toBeInViewport({ ratio: 1 });
  await expect(page.locator('#save-button')).toBeInViewport({ ratio: 1 });
  expect(await page.evaluate(() => window.scrollY)).toBe(0);
});

const tallPreviewText = 'Документы\n'.repeat(45).trim();

test('the delivery stays visible even when preview text is taller than the window', async ({ page, fixture }) => {
  await page.setViewportSize({ width: 360, height: 610 });
  await openApp(page, fixture);
  await createDraft(page, tallPreviewText);
  await page.locator('#preview-button').click();
  await expect(page.locator('#preview .preview-next')).toBeInViewport({ ratio: 1 });
  expect((await page.locator('.preview-title').boundingBox()).height).toBeGreaterThan(610);
  await expect(page.locator('#preview-button')).toBeFocused();
  await expect(page.locator('#preview-button')).toBeInViewport({ ratio: 1 });
  await expect(page.locator('#save-button')).toBeInViewport({ ratio: 1 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(360);
});

test('long edit preview keeps delivery and both action rows inside the safe area', async ({ page, fixture }) => {
  await page.setViewportSize({ width: 360, height: 610 });
  fixture.store.reset({ reminders: [reminder({ reminder_text: tallPreviewText })] });
  await openApp(page, fixture);
  await page.locator('html').evaluate((root) => {
    root.style.setProperty('--tg-content-safe-area-inset-bottom', '32px');
  });
  await content(page).click();
  await page.locator('#preview-button').click();
  await expect(page.locator('.preview-title')).toHaveText(tallPreviewText);
  expect((await page.locator('.preview-title').boundingBox()).height).toBeGreaterThan(610);
  await expect(page.locator('.preview-next')).toBeInViewport({ ratio: 1 });
  for (const id of ['#preview-button', '#save-button', '#cancel-edit-button']) {
    const button = page.locator(id);
    await expect(button).toBeInViewport({ ratio: 1 });
    const box = await button.boundingBox();
    expect(box.y + box.height).toBeLessThanOrEqual(610 - 32);
  }
});

test('a rejected save clears the expired preview while keeping the selected time', async ({ page, fixture }) => {
  await openApp(page, fixture);
  await createDraft(page);
  await page.locator('#preview-button').click();
  await expect(page.locator('#preview')).toBeVisible();
  fixture.store.queueFault('POST', '/api/tma/reminders', {
    status: 400, body: { detail: 'start_at must be in the future.' },
  });
  await page.locator('#save-button').click();
  await expect(page.locator('#start-at-error')).toContainText('уже прошло');
  await expect(page.locator('#preview')).toBeHidden();
  await expect(page.locator('#start-time')).toHaveValue('12:00');
});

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
    await expect(content(page, 1)).toHaveAccessibleDescription('Отправлено в 00:02 · 30 марта 2026 · Europe/Berlin');
    await expect(content(page, 2)).toHaveAccessibleDescription('Отправлено в 23:55 · 29 марта 2026 · Europe/Berlin');
    await expect(content(page, 3)).toHaveAccessibleDescription('Отправлено в 23:55 · 28 марта 2026 · Europe/Berlin');
    for (const id of [4, 5]) {
      await expect(content(page, id)).not.toContainText('Отправлено');
    }
    fixture.store.reminders.find((item) => item.id === 4).last_sent_at = '2026-03-29T21:30:00Z';
    await page.locator('#reload-button').click();
    await expect(content(page, 4).locator('.reminder-next-run + .reminder-period')).toBeVisible();
    await expect(content(page, 4).locator('.reminder-period + .reminder-last-sent')).toHaveText('Отправлено в 21:30 · 29 марта 2026');
    await expect(content(page, 4).locator('.reminder-last-sent time')).toHaveAttribute('datetime', '2026-03-29T21:30:00Z');
    await content(page, 4).click();
    await page.locator('#reminder-text').fill('Уточнить текст');
    await page.locator('#save-button').click();
    await expect(content(page, 4)).toHaveAccessibleDescription('Отправлено в 21:30 · 29 марта 2026');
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
  await expect(page.locator('#preview .preview-label')).toHaveText('Первое напоминание');
  await expect(page.locator('#preview .preview-next')).toHaveText('03:00 · 29 марта 2026');
  const noticeBox = await page.locator('#preview').getByText(notice, { exact: true }).boundingBox();
  const delivery = await page.locator('#preview .preview-next').boundingBox();
  expect(noticeBox.y).toBeGreaterThanOrEqual(delivery.y + delivery.height);
  expect(noticeBox.y + noticeBox.height).toBeLessThanOrEqual((await page.locator('#preview .reminder-period').boundingBox()).y);
  await expect(page.locator('#start-time')).toHaveValue('02:30');
  expect(requests(fixture, 'POST', '/api/tma/reminder-preview')[0].body).toMatchObject({
    start_at: '2026-03-29T02:30', timezone_name: 'Europe/Berlin',
  });
});

test('a one-time editor explains clock changes until the chosen time changes', async ({ page, fixture }) => {
  const original = reminder({
    timezone_name: 'Europe/Berlin', start_at: '2035-03-25T02:30:00+01:00',
    next_run_at: '2035-03-25T03:00:00+02:00',
    next_run_notice: 'Из-за перевода часов время 02:30 пропускается.',
  });
  fixture.store.reset({ reminders: [original], timezone: 'UTC' });
  await openApp(page, fixture);
  await content(page).click();
  await expect(page.locator('#start-time')).toHaveValue('02:30');
  await expect(page.locator('#next-notification-value time')).toContainText('03:00');
  await expect(page.locator('#next-notification-value .schedule-notice')).toHaveText(original.next_run_notice);
  fixture.store.queueFault('POST', '/api/tma/reminder-preview', { rawBody: JSON.stringify(original) });
  await page.locator('#preview-button').click();
  await expect(page.locator('#preview .preview-label')).toHaveText('Первое напоминание');
  await expect(page.locator('#preview .preview-next time')).toHaveText('03:00 · 25 марта 2035');
  await expect(page.locator('#preview .preview-next .delivery-timezone')).toHaveText('Europe/Berlin');
  await expect(page.locator('#preview .schedule-notice')).toHaveText(original.next_run_notice);
  await expect(page.locator('#form-screen .schedule-notice:visible')).toHaveCount(1);
  await expect(page.locator('#next-notification-field')).toBeHidden();
  await page.locator('#reminder-text').fill('Обновлённый текст');
  await expect(page.locator('#next-notification-value .schedule-notice')).toBeVisible();
  await page.locator('#start-time').fill('04:00');
  await expect(page.locator('#preview')).toBeHidden();
  await expect(page.locator('#next-notification-field')).toBeHidden();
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
  await expect(page.locator('#next-notification-value time')).toContainText('03:00');
  await expect(page.locator('#next-notification-value')).toContainText(notice);
  await page.locator('#reminder-text').fill('Изменён только текст');
  await expect(page.locator('#next-notification-value .schedule-notice')).toBeVisible();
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

test.describe('switch help on touch screens', () => {
  test.use({ hasTouch: true, isMobile: true });

  test('tapping explanations cannot change a switch or submit the draft', async ({ page, fixture }) => {
    await openApp(page, fixture);
    await createDraft(page);
    const layout = () => page.locator('#requires-completion, #delete-after-two-days, .form-actions button:visible')
      .evaluateAll(controls => controls.map(control => control.getBoundingClientRect().toJSON()));
    const initialLayout = await layout();
    for (const id of ['completion-tooltip', 'auto-delete-tooltip']) {
      const button = page.locator(`[aria-describedby="${id}"]`);
      const explanation = page.locator(`#${id}`);
      await button.tap();
      await expect(explanation).toBeVisible();
      expect(await layout()).toEqual(initialLayout);
      const trigger = await button.boundingBox();
      const box = await explanation.boundingBox();
      expect(trigger.width).toBeGreaterThanOrEqual(44);
      expect(trigger.height).toBeGreaterThanOrEqual(44);
      expect(box.y).toBeGreaterThanOrEqual(0);
      expect(box.y + box.height).toBeLessThanOrEqual(trigger.y);
      expect(box.x).toBeGreaterThanOrEqual(0);
      expect(box.x + box.width).toBeLessThanOrEqual(page.viewportSize().width);

      await page.touchscreen.tap(box.x + box.width - 24, box.y + box.height / 2);
      await expect(explanation).toBeVisible();
      await expect(page.locator('#delete-after-two-days')).not.toBeChecked();
      await expect(page.locator('#requires-completion')).not.toBeChecked();
      await button.tap();
      await expect(explanation).toBeHidden();
      expect(await layout()).toEqual(initialLayout);
    }
    expect(requests(fixture, 'POST', '/api/tma/reminders')).toHaveLength(0);
    await expect(page.locator('#reminder-text')).toHaveValue('Купить тестовый чай');
    await page.locator('[aria-describedby="completion-tooltip"]').tap();
    await page.locator('[aria-describedby="auto-delete-tooltip"]').tap();
    await expect(page.locator('#completion-tooltip')).toBeHidden();
    await expect(page.locator('#auto-delete-tooltip')).toBeVisible();
    await page.locator('[aria-describedby="auto-delete-tooltip"]').tap();
    await expect(page.locator('[role="tooltip"]:visible')).toHaveCount(0);

    await page.locator('[aria-describedby="completion-tooltip"]').tap();
    await page.locator('#delete-after-two-days').tap();
    await expect(page.locator('#delete-after-two-days')).toBeChecked();
    await expect(page.locator('#completion-tooltip')).toBeHidden();
  });

  test('switch help stays in view when the question mark is near the top', async ({ page, fixture }) => {
    await page.setViewportSize({ width: 320, height: 320 });
    await openApp(page, fixture);
    await createDraft(page);
    await page.locator('#requires-completion').check();
    const button = page.locator('[aria-describedby="completion-tooltip"]');
    const explanation = page.locator('#completion-tooltip');
    await button.evaluate(el => el.scrollIntoView({ block: 'start' }));
    const trigger = await button.boundingBox();
    await button.tap();
    await expect(explanation).toBeInViewport({ ratio: 1 });
    expect(await button.boundingBox()).toEqual(trigger);
    expect((await explanation.boundingBox()).y).toBeGreaterThanOrEqual(trigger.y + trigger.height);

    await button.evaluate(el => el.scrollIntoView({ block: 'end' }));
    await expect(explanation).toBeInViewport({ ratio: 1 });
    const box = await explanation.boundingBox();
    expect(box.y + box.height).toBeLessThanOrEqual((await button.boundingBox()).y);
  });
});

test('switch help ignores hover and supports click, keyboard focus and updated descriptions', async ({ page, fixture }) => {
  await openApp(page, fixture);
  await createDraft(page);
  const button = page.locator('[aria-describedby="auto-delete-tooltip"]');
  const explanation = page.locator('#auto-delete-tooltip');
  await button.hover();
  await expect(explanation).toBeHidden();
  await page.mouse.move(0, 0);
  await expect(explanation).toBeHidden();

  await page.locator('[aria-describedby="completion-tooltip"]').click();
  await expect(page.locator('#completion-tooltip')).toBeVisible();
  await button.hover();
  await expect(page.locator('#completion-tooltip')).toBeVisible();
  await expect(explanation).toBeHidden();
  await button.click();
  await expect(explanation).toBeVisible();
  await expect(page.locator('#completion-tooltip')).toBeHidden();
  await page.mouse.move(0, 0);
  await expect(explanation).toBeVisible();
  await button.click();
  await expect(page.locator('[role="tooltip"]:visible')).toHaveCount(0);

  await page.locator('#requires-completion').check();
  await button.focus();
  await expect(explanation).toBeVisible();
  await expect(button).toHaveAccessibleDescription('Напоминание останется в чате до выполнения. Бот удалит сообщение «Выполнено» примерно через 2 дня после его отправки.');
  await page.keyboard.press('Escape');
  await expect(explanation).toBeHidden();
  await expect(button).toBeFocused();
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
  await expect(help).toHaveAccessibleDescription('Бот удалит сообщение из чата примерно через 2 дня после отправки. Расписание сохранится.');
  for (const kind of ['text', 'weather']) {
    await page.locator('#reminder-kind').selectOption(kind);
    await expect(toggle).toBeEnabled();
    await toggle.check();
    await expect(toggle).toBeChecked();
    await toggle.uncheck();
    await expect(toggle).not.toBeChecked();
  }
});

async function expectReadableContrast(locator, { pseudo = null, opaque = false } = {}) {
  await expect(locator).toBeVisible();
  const contrast = await locator.evaluate((element, { pseudo, opaque }) => {
    const style = getComputedStyle(element, pseudo);
    if (opaque) {
      for (const color of [style.color, style.backgroundColor]) {
        if (!/^rgb\(\d+, \d+, \d+\)$/.test(color)) throw new Error(`Expected opaque RGB color, received ${color}`);
      }
    }

    // Composite solid backgrounds from the root down, including transparent color-mix() layers.
    const ctx = document.createElement('canvas').getContext('2d');
    const paint = (color) => {
      ctx.fillStyle = color;
      ctx.fillRect(0, 0, 1, 1);
    };
    const luminance = () => {
      const [r, g, b, alpha] = ctx.getImageData(0, 0, 1, 1).data;
      if (alpha !== 255) throw new Error('Missing opaque backdrop');
      const channels = [r, g, b].map((value) => {
        const channel = value / 255;
        return channel <= 0.04045 ? channel / 12.92 : ((channel + 0.055) / 1.055) ** 2.4;
      });
      return channels[0] * 0.2126 + channels[1] * 0.7152 + channels[2] * 0.0722;
    };
    const layers = [];
    for (let node = element; node; node = node.parentElement) layers.unshift(getComputedStyle(node).backgroundColor);
    layers.forEach(paint);
    const background = luminance();
    ctx.globalAlpha = Number(style.opacity);
    paint(style.color);
    const foreground = luminance();
    return (Math.max(foreground, background) + 0.05) / (Math.min(foreground, background) + 0.05);
  }, { pseudo, opaque });
  expect(contrast, `Contrast of ${locator}${pseudo || ''}`).toBeGreaterThanOrEqual(4.5);
}

for (const theme of ['light', 'dark']) {
  test(`primary action text has readable contrast in ${theme} theme`, async ({ page, fixture }) => {
    await page.emulateMedia({ colorScheme: theme });
    await openApp(page, fixture);
    await expect(page.locator('html')).toHaveAttribute('data-theme', theme);
    await expectReadableContrast(page.locator('#create-reminder-button'), { opaque: true });
  });

  test(`brand, hints, links and delete actions have readable contrast in ${theme} theme`, async ({ page, fixture }) => {
    fixture.store.reset({ reminders: [reminder()] });
    await page.emulateMedia({ colorScheme: theme });
    await openApp(page, fixture);
    await expect(page.locator('html')).toHaveAttribute('data-theme', theme);
    await expectReadableContrast(page.locator('#list-screen .eyebrow'));
    await expectReadableContrast(page.locator('#chat-title'));
    await expectReadableContrast(content(page).locator('.delivery-time'));
    await expectReadableContrast(content(page).locator('.reminder-period'));

    await page.locator('#settings-button').click();
    await expectReadableContrast(page.locator('#chat-timezone-hint'));
    await expectReadableContrast(page.locator('#chat-timezone-hint a'));
    await page.locator('#settings-back-button').click();

    await page.locator('#create-reminder-button').click();
    await expectReadableContrast(page.locator('#reminder-text:placeholder-shown'), { pseudo: '::placeholder' });
    await page.locator('#form-back-button').click();

    await menu(page).click();
    const remove = page.locator('#reminder-actions-1 .danger-action');
    await expectReadableContrast(remove);
    await remove.click();
    await expectReadableContrast(page.getByRole('dialog').locator('.danger-button'));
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
  await expect(page.locator('#preview .preview-label')).toHaveText('Следующее напоминание');
  await expect(page.locator('#preview .preview-next')).toBeVisible();
  await expect(page.locator('#preview .preview-next')).toHaveText('08:15 · 29 февраля 2036');
  await expect(page.locator('#preview .reminder-period')).toHaveText('Каждый год 29 февраля');
  const payload = requests(fixture, 'POST', '/api/tma/reminder-preview')[0].body;
  expect(payload).toMatchObject({ start_at: '2000-02-29T08:15', reminder_id: 1, expected_revision: 1 });
  const saved = reminder({ ...preview, revision: 2 });
  fixture.store.queueFault('PUT', '/api/tma/reminders/1', { rawBody: JSON.stringify(saved) });
  await page.locator('#save-button').click();
  await expect(content(page)).toContainText('2036');
  expect(requests(fixture, 'PUT', '/api/tma/reminders/1')[0].body.start_at).toBe('2000-02-29T08:15');

  // Without a next delivery, neither the saved date nor the historical anchor is a fallback.
  await content(page).click();
  fixture.store.queueFault('POST', '/api/tma/reminder-preview', {
    rawBody: JSON.stringify({ ...preview, next_run_at: null }),
  });
  await page.locator('#preview-button').click();
  await expect(page.locator('#preview .preview-label')).toHaveText('Следующее напоминание');
  await expect(page.locator('#preview .preview-next')).toHaveText('не запланировано');
  await expect(page.locator('#preview time')).toHaveCount(0);
});

for (const action of ['save', 'preview']) {
  test(`${action} HTTP 500 keeps the draft and re-enables form controls`, async ({ page, fixture }) => {
    await openApp(page, fixture);
    await createDraft(page);
    const pathname = action === 'save' ? '/api/tma/reminders' : '/api/tma/reminder-preview';
    fixture.store.queueFault('POST', pathname, { status: 500 });
    await page.locator(action === 'save' ? '#save-button' : '#preview-button').click();
    await expect(page.locator('#form-status')).toContainText('Ошибка сервера.');
    await expect(page.locator('#reminder-text')).toHaveValue('Купить тестовый чай');
    await expect(page.locator('#reminder-text')).toBeEnabled();
    await expect(page.locator('#save-button')).toBeEnabled();
    await expect(page.locator(action === 'save' ? '#save-button' : '#preview-button')).toBeFocused();
    await page.locator('#reminder-text').fill('Другое напоминание');
    await expect(page.locator('#form-status')).toContainText('Ошибка сервера.');
    expect(fixture.store.reminders).toHaveLength(0);
  });
}

test('uncertain save highlights the failure and keeps recovery instructions in regular type', async ({ page, fixture }) => {
  fixture.store.reset({ reminders: [reminder()] });
  await openApp(page, fixture);
  await content(page).click();
  await page.locator('#reminder-text').fill('Забрать заказ');
  fixture.store.queueFault('PUT', '/api/tma/reminders/1', { status: 503 });
  await page.locator('#save-button').click();
  const status = page.locator('#form-status');
  await expect(status).toHaveText('Сервис временно недоступен. Изменения могли сохраниться. Скопируй текст и обнови список перед повтором.');
  await expect(status.locator('strong')).toHaveText('Сервис временно недоступен.');
  await expect(status).toHaveCSS('font-weight', '400');
  await expect(page.locator('#reminder-text')).toHaveValue('Забрать заказ');
});

test('422 validation error names the field without discarding the draft', async ({ page, fixture }) => {
  await openApp(page, fixture);
  await createDraft(page);
  fixture.store.queueFault('POST', '/api/tma/reminders', { status: 422,
    body: { detail: [{ loc: ['body', 'start_at'], msg: 'Input should be a valid datetime' }] } });
  await page.locator('#save-button').click();
  await expectInlineError(page, 'start-date', 'Укажи корректные дату и время.', 'start-at-error');
  await expect(page.locator('#form-status')).toBeHidden();
  await expect(page.locator('#reminder-text')).toHaveValue('Купить тестовый чай');
  await expect(page.locator('#start-date')).toHaveValue('2035-05-20');
  await page.locator('#reminder-text').fill('Уточнение');
  await expectInlineError(page, 'start-date', 'Укажи корректные дату и время.', 'start-at-error');
  await expect(page.locator('#reminder-text')).toBeFocused();
  await page.locator('#start-time').fill('13:30');
  await expect(page.locator('#start-at-error')).toBeHidden();
  await expect(page.locator('#start-date')).not.toHaveAttribute('aria-invalid', 'true');
  await expect(page.locator('#form-status')).toBeHidden();
  expect(fixture.store.reminders).toHaveLength(0);
});

test('422 errors follow the submitted values and clear independently as fields change', async ({ page, fixture }) => {
  await openApp(page, fixture);
  await createDraft(page);
  await page.locator('#schedule-type').selectOption('every_days');
  const days = page.locator('#interval-days');
  const summary = page.locator('#form-status');
  await days.fill('0');
  await page.locator('#preview-button').click();
  await expect(days).toBeFocused();
  await expectInlineError(page, 'interval-days', 'Введи целое число от 1.');
  await expect(summary).toBeHidden();
  expect(requests(fixture, 'POST', '/api/tma/reminder-preview')).toHaveLength(0);

  await days.fill('36501');
  fixture.store.queueFault('POST', '/api/tma/reminder-preview', { status: 422, body: { detail: [
    { loc: ['body', 'interval_days'], type: 'less_than_equal', ctx: { le: 36500 } },
    { loc: ['body', 'start_at'], msg: 'Input should be a valid datetime' },
  ] } });
  await page.locator('#preview-button').click();
  await expect(summary).toHaveText('Проверь выделенные поля.');
  await expectInlineError(page, 'interval-days', 'Введи число не больше 36500.');
  await expectInlineError(page, 'start-time', 'Укажи корректные дату и время.', 'start-at-error');
  await days.fill('3');
  await expect(days).toBeFocused();
  await expect(days).not.toHaveAttribute('aria-invalid', 'true');
  await expect(page.locator('#interval-days-error')).toBeHidden();
  await expect(summary).toBeHidden();
  await expectInlineError(page, 'start-time', 'Укажи корректные дату и время.', 'start-at-error');
  await page.locator('#start-time').fill('13:30');
  await expect(page.locator('#start-at-error')).toBeHidden();
  await expect(page.locator('#reminder-form [aria-invalid="true"]')).toHaveCount(0);
  expect(requests(fixture, 'POST', '/api/tma/reminder-preview')).toHaveLength(1);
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
