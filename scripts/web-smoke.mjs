#!/usr/bin/env node
/* Small, dependency-free browser smoke test for the demo dashboard.
 * Run from a checkout with: node scripts/web-smoke.mjs
 * It launches an ephemeral Bouncer demo server and headless Chromium, then
 * kills both even when an assertion fails. No auth token or page data is
 * printed.
 */
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { setTimeout as delay } from 'node:timers/promises';

const repo = fileURLToPath(new URL('..', import.meta.url));
const fail = message => { throw new Error(message); };

async function ready(child, stream, pattern) {
  let output = '';
  const match = new Promise((resolve, reject) => {
    child.once('error', reject);
    child.once('exit', () => reject(new Error('process exited during startup')));
    stream.on('data', chunk => {
      output += chunk;
      const found = output.match(pattern);
      if (found) resolve(found[1]);
    });
  });
  const timer = AbortSignal.timeout(15000);
  try {
    return await Promise.race([match, once(timer, 'abort').then(() => fail('startup timed out'))]);
  } finally {
    stream.removeAllListeners('data');
    stream.resume();
  }
}

async function stop(child) {
  if (!child?.pid || child.exitCode != null || child.signalCode) return;
  const exited = once(child, 'exit');
  const timer = setTimeout(() => child.kill('SIGKILL'), 3000);
  child.kill();
  try { await exited; } finally { clearTimeout(timer); }
}

class Cdp {
  constructor(url) { this.ws = new WebSocket(url); this.id = 0; this.pending = new Map(); }
  async open() {
    await new Promise((resolve, reject) => {
      this.ws.addEventListener('open', resolve, { once: true });
      this.ws.addEventListener('error', reject, { once: true });
    });
    this.ws.addEventListener('message', event => {
      const message = JSON.parse(event.data);
      const pending = this.pending.get(message.id);
      if (!pending) return;
      this.pending.delete(message.id);
      if (message.error) pending.reject(new Error(message.error.message));
      else pending.resolve(message.result);
    });
  }
  send(method, params = {}) {
    const id = ++this.id;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => { this.pending.delete(id); reject(new Error(`CDP timeout: ${method}`)); }, 5_000);
      this.pending.set(id, { resolve: value => { clearTimeout(timer); resolve(value); }, reject: error => { clearTimeout(timer); reject(error); } });
      this.ws.send(JSON.stringify({ id, method, params }));
    });
  }
  async eval(expression) {
    const result = await this.send('Runtime.evaluate', { expression, returnByValue: true, awaitPromise: true });
    if (result.exceptionDetails) fail(result.exceptionDetails.text || 'page evaluation failed');
    return result.result?.value;
  }
  close() { try { this.ws.close(); } catch {} }
}

async function main() {
  const home = await mkdtemp(join(tmpdir(), 'bouncer-test-'));
  let web, chrome, cdp;
  try {
    web = spawn(process.env.PYTHON || 'python3', ['-m', 'bouncer', 'web', '--demo', '--port', '0'], {
      cwd: repo, stdio: ['ignore', 'pipe', 'ignore'],
      env: { ...process.env, BOUNCER_HOME: home, BOUNCER_CONFIG: join(home, 'none.toml'), PYTHONUNBUFFERED: '1' },
    });
    const url = await ready(web, web.stdout, /(http:\/\/127\.0\.0\.1:\d+\/auth\?token=\S+)\s/);
    chrome = spawn(process.env.CHROMIUM || 'chromium', [
      '--headless=new', '--disable-gpu', '--no-first-run', '--no-default-browser-check',
      '--remote-debugging-port=0', `--user-data-dir=${join(home, 'profile')}`, 'about:blank',
    ], { stdio: ['ignore', 'ignore', 'pipe'] });
    const port = await ready(chrome, chrome.stderr, /DevTools listening on ws:\/\/127\.0\.0\.1:(\d+)\//);
    const listed = await (await fetch(`http://127.0.0.1:${port}/json/list`, {signal: AbortSignal.timeout(5000)})).json();
    const page = listed.find(item => item.type === 'page');
    if (!page) fail('no browser page');
    cdp = new Cdp(page.webSocketDebuggerUrl);
    await cdp.open();
    const check = async (expression, message) => {
      const deadline = Date.now() + 8000;
      while (!(await cdp.eval(expression))) {
        if (Date.now() >= deadline) fail(message);
        await delay(80);
      }
    };
    const el = selector => `document.querySelector(${JSON.stringify(selector)})`;
    const click = async selector => {
      await check(`${el(selector)}?.offsetWidth > 0`, `hidden or missing ${selector}`);
      await cdp.eval(`${el(selector)}.focus(); ${el(selector)}.click()`);
    };
    const key = async (key, modifiers = 0) => {
      for (const type of ['keyDown', 'keyUp']) {
        await cdp.send('Input.dispatchKeyEvent', {type, key, modifiers, windowsVirtualKeyCode: {Tab: 9, Escape: 27}[key]});
      }
    };
    const resize = width => cdp.send('Emulation.setDeviceMetricsOverride',
      { width, height: 850, deviceScaleFactor: 1, mobile: false });
    // Hidden tabs intentionally suspend status polling, including on headless Chromium.
    await cdp.send('Emulation.setFocusEmulationEnabled', {enabled: true});
    await resize(1440);
    await cdp.send('Page.navigate', { url });
    await check("!document.hidden && document.querySelector('.machine-toggle')", 'dashboard is hidden or has no machines');
    await click('.machine-toggle');
    await check("document.querySelector('.hardware:not([hidden]) .ledger')?.offsetWidth", 'missing hardware');
    await click('.fleet-toggle');
    await check("document.querySelector('#ov-machines').hidden", 'machines did not collapse');
    await click('.fleet-toggle');
    await click('.machine-toggle');
    await click('#ov-run .lease-link');
    await check("document.querySelector('[data-act=view-log]') && document.activeElement.id === 'drawer'", 'drawer did not receive focus');
    await key('Tab', 8);
    await check("document.activeElement.dataset.act === 'prio'", 'reverse tab escaped drawer');
    await click('#drawer [data-act=stop]');
    await check("document.activeElement.matches('#dlg[open] [data-close]')", 'unsafe confirmation default');
    await key('Escape');
    await resize(390);
    await click('[data-act=view-log]');
    await check("document.querySelector('#dr-log-view')?.clientHeight > 400", 'log is clipped');
    await cdp.send('Input.insertText', {text:'no-such-line-12345'});
    await check("document.querySelector('#dr-log-view').textContent.includes('No log lines match')", 'log search failed');
    await cdp.eval("window.oldLog = document.querySelector('#dr-log-search')");
    await check("!window.oldLog.isConnected && document.activeElement.id === 'dr-log-search' && document.activeElement.value === 'no-such-line-12345'", 'log refresh lost search or focus');
    await click('[data-act=view-details]');
    await check("document.querySelector('.dr-summary')?.offsetWidth", 'could not return to details');
    await key('Escape');
    await check("document.activeElement.matches('#ov-run .lease-link')", 'did not restore job focus');
    await key('q');
    await check("document.querySelector('#ov-queue .why .txt')?.offsetWidth", 'queue shortcut failed');
    const ref = await cdp.eval("document.querySelector('#ov-queue tbody tr:nth-child(2)').dataset.leaseRow");
    await key('/');
    await cdp.send('Input.insertText', {text:ref});
    await check("document.querySelector('#ov-queue .rank').textContent === '2'", 'search changed queue rank');
    await click('#ov-search-clear');
    for (const view of ['queue', 'recent', 'run']) {
      await click(`#job-views [data-ref=${view}]`);
      for (const width of [390, 480, 760, 1024, 1280]) {
        await resize(width);
        await check(`document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1 &&
          Array.from(document.querySelectorAll('#ov-${view} .scroll-x')).some(x => x.clientWidth && x.scrollWidth <= x.clientWidth + 1)`, `${view} overflow at ${width}px`);
      }
    }
    await key('k', 2);
    await check("document.activeElement.id === 'cmdk-q'", 'command palette did not receive focus');
    await key('Escape');
    await click('[data-view=performance]');
    await check("document.querySelector('.chart svg')?.clientWidth", 'performance chart missing');
    await click('[data-view=audit]');
    await check("document.querySelector('#aud-list .ev-msg')?.offsetWidth", 'audit events missing');
    console.log('Web smoke passed. Hardware, drawer focus, stop guard, live log, queue, filters, 5 widths, charts and audit.');
  } finally {
    cdp?.close();
    await Promise.all([stop(chrome), stop(web)]);
    await rm(home, {recursive: true, force: true, maxRetries: 3});
  }
}

main().catch(error => { console.error(error.message); process.exitCode = 1; });
