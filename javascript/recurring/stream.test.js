import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import { test } from 'node:test';
import { createStreamHub } from './stream.js';

function fakeResponse() {
  const res = new EventEmitter();
  res.chunks = [];
  res.writableEnded = false;
  res.write = (chunk) => {
    res.chunks.push(chunk);
    return true;
  };
  return res;
}

test('stream hub delivers notifications only to matching user and cleans up on close', () => {
  const hub = createStreamHub(60000);
  const resA1 = fakeResponse();
  const resA2 = fakeResponse();
  const resB = fakeResponse();

  hub.add(7, resA1);
  hub.add(7, resA2);
  hub.add(8, resB);
  assert.equal(hub.count(7), 2);
  assert.equal(hub.count(8), 1);

  const delivered = hub.publish(7, { id: 10, message: 'Vượt 80%' });
  assert.equal(delivered, 2);
  assert.equal(resA1.chunks.length, 1);
  assert.match(resA1.chunks[0], /^event: notification\ndata: \{"id":10,"message":"Vượt 80%"\}\n\n$/);
  assert.equal(resA2.chunks.length, 1);
  assert.equal(resB.chunks.length, 0);

  resA1.emit('close');
  assert.equal(hub.count(7), 1);
  resA2.emit('close');
  assert.equal(hub.count(7), 0);
  resB.emit('close');
  assert.equal(hub.count(), 0);
});

test('stream hub sends periodic ping frames until closed', async () => {
  const hub = createStreamHub(25);
  const res = fakeResponse();
  hub.add(5, res);
  await new Promise((resolve) => setTimeout(resolve, 70));
  res.emit('close');
  assert.ok(res.chunks.some((chunk) => chunk === ': ping\n\n'));
  const countAfterClose = res.chunks.length;
  await new Promise((resolve) => setTimeout(resolve, 50));
  assert.equal(res.chunks.length, countAfterClose);
});
