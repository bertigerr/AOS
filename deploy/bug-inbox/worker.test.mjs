import assert from 'node:assert/strict';
import test from 'node:test';
import worker from './worker.mjs';

const env = {
  GITHUB_REPO: 'example/reports', GITHUB_TOKEN: 'test-only',
  BUG_LIMIT: { limit: async () => ({ success: true }) },
};
const metadata = { visibility: 'private', has_issues: true, archived: false };
const report = '## What happened\nОшибка\r![image](https://example.invalid)\n\n## Diagnostics\n- UTC: now';
function post(body = report, config = env) {
  return worker.fetch(new Request('https://example.invalid/bugs', {
    method: 'POST', body, headers: {
      'Content-Length': String(Buffer.byteLength(body)), 'Content-Type': 'text/markdown; charset=utf-8',
    },
  }), config);
}

test('creates a private issue and returns only its number', async t => {
  const github = t.mock.method(globalThis, 'fetch', async (url, options) => {
    assert.equal(options.redirect, 'manual');
    assert.equal(options.headers.Authorization, 'Bearer test-only');
    if (!options.method) {
      assert.equal(url, 'https://api.github.com/repos/example/reports');
      return Response.json(metadata);
    }
    assert.equal(url, 'https://api.github.com/repos/example/reports/issues');
    assert.equal(options.method, 'POST');
    const { body } = JSON.parse(options.body);
    assert.ok(body.includes('Ошибка'));
    assert.ok(body.split('\n').every(line => line.startsWith('    ')));
    return Response.json({ number: 42, body }, { status: 201 });
  });
  const result = await post();
  assert.equal(result.status, 201);
  assert.equal(await result.text(), '#42');
  assert.equal(github.mock.callCount(), 2);
});

test('same open crash increments the title, preserving issue content; new version is distinct', async t => {
  const issues = [];
  const postCrash = version => post(`## What happened\nCrash: ${version} KeyError entity.daemon.run:23\n\n## Diagnostics\n- Platform: linux`);
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    assert.equal(options.redirect, 'manual');
    if (!options.method) return Response.json(url.includes('/issues?') ? issues : metadata);
    const data = JSON.parse(options.body);
    if (options.method === 'POST') {
      issues.push({ ...data, number: issues.length + 1 });
      return Response.json(issues.at(-1), { status: 201 });
    }
    assert.equal(options.method, 'PATCH');
    assert.ok(url.endsWith('/issues/1'));
    assert.deepEqual(Object.keys(data), ['title']);
    issues[0].title = data.title;
    return Response.json(issues[0]);
  });
  assert.equal(await (await postCrash('0.2.0rc1')).text(), '#1');
  assert.equal(await (await postCrash('0.2.0rc1')).text(), '#1');
  assert.equal(await (await postCrash('0.2.1')).text(), '#2');
  assert.equal(issues.length, 2);
  assert.ok(issues[0].title.endsWith('×2'));
  assert.ok(issues[1].title.endsWith('×1'));
});

test('rejects invalid and throttled requests before GitHub', async t => {
  const github = t.mock.method(globalThis, 'fetch', () => assert.fail());
  assert.equal((await post('bad')).status, 400);
  assert.equal((await post('a'.repeat(65537))).status, 413);
  assert.equal((await post(report, { ...env, GITHUB_TOKEN: '' })).status, 503);
  const limited = { ...env, BUG_LIMIT: { limit: async () => ({ success: false }) } };
  assert.equal((await post(report, limited)).status, 429);
  assert.equal(github.mock.callCount(), 0);
});

test('never sends the body to public, archived or disabled repositories', async t => {
  const github = t.mock.method(globalThis, 'fetch');
  for (const change of [{ visibility: 'public' }, { archived: true }, { has_issues: false }]) {
    github.mock.mockImplementation(async () => Response.json({ ...metadata, ...change }));
    assert.equal((await post()).status, 503);
  }
  assert.equal(github.mock.callCount(), 3);
  assert.ok(github.mock.calls.every(call => !call.arguments[1].body));
});

test('rejects a repository redirect without posting the report', async t => {
  t.mock.method(console, 'error', () => {});
  const github = t.mock.method(globalThis, 'fetch', async () => Response.redirect('https://example.invalid/other'));
  assert.equal((await post()).status, 502);
  assert.equal(github.mock.callCount(), 1);
  assert.equal(github.mock.calls[0].arguments[1].redirect, 'manual');
});

test('no disclosure or retry on GitHub error', async t => {
  const log = t.mock.method(console, 'error', () => {});
  const github = t.mock.method(globalThis, 'fetch', async (_, options) => options.method
    ? new Response('private upstream details', { status: 403 }) : Response.json(metadata));
  const response = await post();
  assert.equal(response.status, 502);
  assert.equal(await response.text(), '');
  assert.deepEqual(log.mock.calls.map(call => call.arguments), [['inbox-failure issue 403']]);
  assert.equal(github.mock.callCount(), 2);
});
