const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../apps/site/static/site.js'), 'utf8');
const tick = () => new Promise((resolve) => setImmediate(resolve));

function page(pathname, responses) {
  const elements = new Map();
  function element(id) {
    if (!elements.has(id)) elements.set(id, {
      hidden: true, disabled: true, textContent: '', handlers: {},
      addEventListener(name, callback) { this.handlers[name] = callback; },
    });
    return elements.get(id);
  }
  const requests = [], redirects = [], timers = [];
  const popup = {opener: {}, location: {replace(url) { popup.url = url; }}, close() { popup.closed = true; }};
  const window = {
    location: {pathname, search: '', replace(url) { redirects.push(url); }, assign(url) { redirects.push(url); }},
    history: {replaceState() {}}, open() { return popup; },
    setTimeout(callback) { timers.push(callback); },
  };
  const context = vm.createContext({
    window, document: {getElementById: element}, Intl, URLSearchParams, BigInt,
    async fetch(url, options) {
      requests.push({url, options});
      const result = responses(url, requests);
      if (result instanceof Error) throw result;
      const status = typeof result.status === 'number' ? result.status : 200;
      return {ok: status < 400, status, async json() { return result.body ?? result; }};
    },
  });
  vm.runInContext(source, context);
  return {element, requests, redirects, timers, popup};
}

test('Telegram flow locks both providers and completes in the original tab', async () => {
  let approved = false;
  const ui = page('/login', (url) => {
    if (url.endsWith('/auth/options')) return {telegram: true, google: true};
    if (url.endsWith('/telegram/start')) return {code: 'ABCD2345ABCD2345', bot_url: 'https://t.me/testbot?start=login_token', challenge_id: 'challenge'};
    if (url.endsWith('/telegram/status')) return {status: approved ? 'approved' : 'pending'};
    if (url.endsWith('/telegram/finish')) return {next: '/account'};
    throw new Error('Unexpected request');
  });
  await tick();
  assert.equal(ui.element('google').disabled, false);
  await ui.element('telegram').handlers.click();
  await tick();
  assert.equal(ui.element('telegram').disabled, true);
  assert.equal(ui.element('google').disabled, true);
  assert.equal(ui.element('login-code').textContent, 'ABCD2345ABCD2345');
  assert.equal(ui.popup.url, 'https://t.me/testbot?start=login_token');
  assert.equal(ui.popup.opener, null);
  approved = true;
  await ui.timers.shift()();
  await tick();
  assert.deepEqual(ui.redirects, ['/account']);
  assert.ok(ui.requests.every(({options}) => options.credentials === 'same-origin' && options.cache === 'no-store'));
});

test('failed Google start and expired Telegram flow restore available buttons', async () => {
  const ui = page('/login', (url) => {
    if (url.endsWith('/auth/options')) return {telegram: true, google: true};
    if (url.endsWith('/google/start')) return {status: 503};
    if (url.endsWith('/telegram/start')) return {code: 'ABCD2345ABCD2345', bot_url: 'https://t.me/testbot', challenge_id: 'challenge'};
    if (url.endsWith('/telegram/status')) return {status: 'expired'};
    throw new Error('Unexpected request');
  });
  await tick();
  await ui.element('google').handlers.click();
  assert.equal(ui.element('telegram').disabled, false);
  assert.equal(ui.element('google').disabled, false);
  await ui.element('telegram').handlers.click();
  await tick();
  assert.equal(ui.element('telegram').disabled, false);
  assert.equal(ui.element('google').disabled, false);
  assert.match(ui.element('status').textContent, /истёк/);
});

test('account displays exact kopecks beyond JavaScript safe integer range', async () => {
  const ui = page('/account', () => ({
    user_id: 'customer-id', providers: ['telegram'],
    wallet: {available_kopecks: '12345678901234567', reserved_kopecks: '101'},
  }));
  await tick();
  assert.equal(ui.element('available-balance').textContent.replace(/\s/g, ''), '123456789012345,67₽');
  assert.match(ui.element('reserved-balance').textContent, /1,01/);
  assert.equal(ui.element('account').hidden, false);
});
