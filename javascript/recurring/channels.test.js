import test from 'node:test';
import assert from 'node:assert/strict';
import { targetsFor, flushDeliveries, insertNotification, MAX_ATTEMPTS } from './channels.js';

test('targetsFor only returns channels that the user enabled and the server configured', () => {
  const setting = { email: 'a@congty.vn', email_enabled: 1, telegram_chat_id: '12345' };
  assert.deepEqual(targetsFor(setting, { email: true, telegram: true }), [
    ['email', 'a@congty.vn'],
    ['telegram', '12345'],
  ]);
  assert.deepEqual(targetsFor({ ...setting, email_enabled: 0 }, { email: true, telegram: false }), []);
  assert.deepEqual(targetsFor({ ...setting, telegram_chat_id: 'abc' }, { email: false, telegram: true }), []);
  assert.deepEqual(targetsFor(undefined, { email: true, telegram: true }), []);
});

// CSDL giả: đủ để chạy các câu lệnh của channels.js.
function fakeDb() {
  const state = { notifications: [], deliveries: [], settings: { 7: { email: 'k@congty.vn', email_enabled: 1, telegram_chat_id: '999' } } };
  async function query(_db, sql, args = []) {
    if (sql.startsWith('INSERT IGNORE INTO notifications')) {
      if (state.notifications.some((n) => n.dedup_key === args[2])) return { affectedRows: 0 };
      const id = state.notifications.length + 1;
      state.notifications.push({ id, user_id: args[0], message: args[1], dedup_key: args[2] });
      return { affectedRows: 1, insertId: id };
    }
    if (sql.startsWith('SELECT * FROM notify_settings')) return state.settings[args[0]] ? [state.settings[args[0]]] : [];
    if (sql.startsWith('INSERT IGNORE INTO notification_deliveries')) {
      state.deliveries.push({ id: state.deliveries.length + 1, notification_id: args[0], channel: args[1], target: args[2], status: 'pending', attempts: 0 });
      return { affectedRows: 1 };
    }
    if (sql.includes("WHERE status='sending' AND claimed_at")) return { affectedRows: 0 };
    if (sql.trim().startsWith('SELECT d.id')) {
      return state.deliveries
        .filter((d) => ['pending', 'failed'].includes(d.status) && d.attempts < args[0])
        .map((d) => ({ ...d, message: state.notifications.find((n) => n.id === d.notification_id).message }));
    }
    const found = state.deliveries.find((d) => d.id === args[args.length - 1]);
    if (sql.includes("SET status='sending'")) {
      if (!['pending', 'failed'].includes(found.status)) return { affectedRows: 0 };
      found.status = 'sending';
      found.attempts++;
      return { affectedRows: 1 };
    }
    if (sql.includes("SET status='sent'")) found.status = 'sent';
    else if (sql.includes("SET status='failed'")) Object.assign(found, { status: 'failed', last_error: args[0] });
    return { affectedRows: 1 };
  }
  return { state, query };
}

test('notifications are queued per channel, sent once, and failures retry up to the limit', async () => {
  process.env.SMTP_HOST = 'smtp.test';
  process.env.TELEGRAM_BOT_TOKEN = 'x';
  try {
    const { state, query } = fakeDb();
    const note = { user_id: 7, message: 'DN-5 chờ bạn duyệt', dedup_key: 'k1', created_on: '2026-12-13' };
    assert.equal(await insertNotification(query, null, note), true);
    assert.equal(await insertNotification(query, null, note), false, 'trùng dedup_key thì không gửi lại');
    assert.equal(state.deliveries.length, 2);

    const sent = [];
    const senders = {
      email: async (to, msg) => sent.push(['email', to, msg]),
      telegram: async () => {
        throw new Error('bot bị chặn');
      },
    };
    assert.deepEqual(await flushDeliveries(query, null, senders), { sent: 1, failed: 1 });
    assert.deepEqual(sent, [['email', 'k@congty.vn', 'DN-5 chờ bạn duyệt']]);
    for (let i = 1; i < MAX_ATTEMPTS + 2; i++) await flushDeliveries(query, null, senders);
    const telegram = state.deliveries.find((d) => d.channel === 'telegram');
    assert.equal(telegram.attempts, MAX_ATTEMPTS);
    assert.equal(telegram.last_error, 'bot bị chặn');
    assert.equal(sent.length, 1, 'email đã gửi không gửi lại');
  } finally {
    delete process.env.SMTP_HOST;
    delete process.env.TELEGRAM_BOT_TOKEN;
  }
});
