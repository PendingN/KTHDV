import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { generateKeyPairSync, sign } from 'node:crypto';
import { test } from 'node:test';
import {
  buildOpenApi,
  currency,
  date,
  fields,
  integer,
  money,
  peer,
  requestContext,
  root,
  text,
  transaction,
  verifyJwt,
} from './common.js';

function createJwt(payload, privateKey, header = { alg: 'RS256', typ: 'JWT' }) {
  const h = Buffer.from(JSON.stringify(header)).toString('base64url');
  const p = Buffer.from(JSON.stringify(payload)).toString('base64url');
  const sig = sign('RSA-SHA256', Buffer.from(`${h}.${p}`), privateKey).toString('base64url');
  return `${h}.${p}.${sig}`;
}

test('money validates VND integer scale and rejects invalid precision, range or foreign currency', () => {
  assert.equal(money('1000000000000', 'VND'), 1000000000000);
  assert.equal(money('250000', 'VND'), 250000);
  assert.equal(money('10.00', 'VND'), 10);
  for (const value of ['0', '-1', '10.5', '0.001', '1000000000001', 'NaN', '1e3']) {
    assert.throws(
      () => money(value, 'VND'),
      (error) => error.status === 422,
    );
  }
  assert.throws(
    () => money('10.50', 'USD'),
    (error) => error.status === 422,
  );
});

test('verifyJwt accepts valid RS256 tokens and rejects expired, tampered, wrong-key and alg:none tokens', () => {
  const { publicKey, privateKey } = generateKeyPairSync('rsa', {
    modulusLength: 2048,
    publicKeyEncoding: { type: 'spki', format: 'pem' },
    privateKeyEncoding: { type: 'pkcs8', format: 'pem' },
  });
  const wrongKeys = generateKeyPairSync('rsa', {
    modulusLength: 2048,
    publicKeyEncoding: { type: 'spki', format: 'pem' },
    privateKeyEncoding: { type: 'pkcs8', format: 'pem' },
  });
  const now = Math.floor(Date.now() / 1000);
  const validToken = createJwt(
    {
      sub: '42',
      email: 'linh@example.test',
      name: 'Vũ Thuỳ Linh',
      role: 'employee',
      dept: 3,
      exp: now + 3600,
    },
    privateKey,
  );
  assert.deepEqual(verifyJwt(validToken, publicKey), {
    id: 42,
    email: 'linh@example.test',
    name: 'Vũ Thuỳ Linh',
    role: 'employee',
    department_id: 3,
    token: validToken,
  });

  const numericSubToken = createJwt(
    { sub: 7, email: 'admin@example.test', role: 'admin', exp: now + 3600 },
    privateKey,
  );
  assert.equal(verifyJwt(numericSubToken, publicKey).id, 7);

  const expiredToken = createJwt(
    { sub: '42', email: 'linh@example.test', role: 'employee', exp: now - 10 },
    privateKey,
  );
  assert.throws(
    () => verifyJwt(expiredToken, publicKey),
    (error) => error.status === 401,
  );

  const [headerPart, , sigPart] = validToken.split('.');
  const tamperedPayload = Buffer.from(
    JSON.stringify({ sub: '1', email: 'admin@example.test', role: 'admin', exp: now + 3600 }),
  ).toString('base64url');
  const tamperedToken = `${headerPart}.${tamperedPayload}.${sigPart}`;
  assert.throws(
    () => verifyJwt(tamperedToken, publicKey),
    (error) => error.status === 401,
  );

  const wrongKeyToken = createJwt(
    { sub: '42', email: 'linh@example.test', role: 'employee', exp: now + 3600 },
    wrongKeys.privateKey,
  );
  assert.throws(
    () => verifyJwt(wrongKeyToken, publicKey),
    (error) => error.status === 401,
  );

  const noneHeader = Buffer.from(JSON.stringify({ alg: 'none', typ: 'JWT' })).toString('base64url');
  const nonePayload = Buffer.from(
    JSON.stringify({ sub: '42', email: 'linh@example.test', role: 'admin', exp: now + 3600 }),
  ).toString('base64url');
  for (const candidate of [`${noneHeader}.${nonePayload}.`, `${noneHeader}.${nonePayload}.x`]) {
    assert.throws(
      () => verifyJwt(candidate, publicKey),
      (error) => error.status === 401,
    );
  }
});

test('peer normalizes upstream failures and forwards X-Request-ID', async (t) => {
  let capturedHeaders;
  t.mock.method(globalThis, 'fetch', async (_url, init) => {
    capturedHeaders = init.headers;
    return new Response('<html>502 Bad Gateway</html>', {
      status: 200,
      headers: { 'content-type': 'text/html' },
    });
  });
  await assert.rejects(
    requestContext.run('req-trace-123', () => peer('ledger', 'GET', '/categories', 'tok')),
    (error) => error.status === 502 && /không hợp lệ/.test(error.message),
  );
  assert.equal(capturedHeaders['X-Request-ID'], 'req-trace-123');

  t.mock.method(globalThis, 'fetch', async () =>
    Response.json({ detail: 'Crash' }, { status: 500 }),
  );
  await assert.rejects(
    peer('ledger', 'GET', '/categories', 'tok'),
    (error) => error.status === 502,
  );

  t.mock.method(globalThis, 'fetch', async () =>
    Response.json({ detail: 'Cần đăng nhập' }, { status: 401 }),
  );
  await assert.rejects(
    peer('identity', 'POST', '/auth/login', undefined, {}),
    (error) => error.status === 401,
  );
});

test('buildOpenApi includes service actions, BearerAuth and recurring GET /subscriptions', () => {
  for (const svc of ['planning', 'recurring']) {
    const meta = JSON.parse(
      fs.readFileSync(path.join(root, 'javascript', svc, 'service.json'), 'utf8'),
    );
    const spec = buildOpenApi(svc, meta);
    assert.equal(spec.openapi, '3.0.3');
    assert.ok(spec.components.securitySchemes.BearerAuth);
    assert.ok(spec.paths['/health']?.get);
    assert.ok(spec.paths['/auth/me']?.get);
    if (svc === 'recurring') {
      assert.ok(spec.paths['/subscriptions']?.get);
      assert.ok(spec.paths['/subscriptions']?.post);
    }
  }
});

test('input validation rejects invalid dates, fields, IDs and currencies', () => {
  assert.equal(date('2024-02-29'), '2024-02-29');
  assert.equal(text('  Tiền nhà  '), 'Tiền nhà');
  assert.equal(currency(), 'VND');
  for (const invalid of ['2026-02-29', '2026-02-30', '2026-13-01', '1/2/2026']) {
    assert.throws(() => date(invalid));
  }
  for (const invalid of [0, 1.5, '1', Number.MAX_SAFE_INTEGER + 1]) {
    assert.throws(() => integer(invalid));
  }
  assert.throws(() => currency('__proto__'));
  assert.throws(() => text('   '));
  assert.throws(() => fields([], []));
  assert.throws(() => fields({ name: 'A', admin: true }, ['name']));
  assert.throws(() => fields({}, ['name']));
  assert.doesNotThrow(() => fields({ name: 'A' }, ['name', 'note'], ['name']));
});

test('successful transactions commit before releasing the connection', async () => {
  const calls = [];
  const db = {
    beginTransaction: async () => calls.push('begin'),
    commit: async () => calls.push('commit'),
    rollback: async () => calls.push('rollback'),
    release: () => calls.push('release'),
  };
  const result = await transaction({ getConnection: async () => db }, async (connection) => {
    assert.equal(connection, db);
    calls.push('work');
    return 42;
  });
  assert.equal(result, 42);
  assert.deepEqual(calls, ['begin', 'work', 'commit', 'release']);
});

test('failed work or commit rolls back and releases the connection', async () => {
  for (const failAt of ['work', 'commit']) {
    const calls = [];
    const failure = new Error(failAt);
    const db = {
      beginTransaction: async () => calls.push('begin'),
      commit: async () => {
        calls.push('commit');
        if (failAt === 'commit') throw failure;
      },
      rollback: async () => calls.push('rollback'),
      release: () => calls.push('release'),
    };
    await assert.rejects(
      transaction({ getConnection: async () => db }, async () => {
        calls.push('work');
        if (failAt === 'work') throw failure;
      }),
      (error) => error === failure,
    );
    assert.deepEqual(calls.slice(-2), ['rollback', 'release']);
  }
});
