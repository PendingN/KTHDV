import {
  start,
  query,
  transaction,
  owned,
  records,
  money,
  text,
  date,
  currency,
  integer,
  fields,
  requireThat,
  today,
  peer,
  allow,
  FINANCE_ROLES,
} from '../common.js';

export function nextDate(value, period, anchor) {
  const current = new Date(value + 'T00:00:00Z');
  if (period === 'weekly') {
    current.setUTCDate(current.getUTCDate() + 7);
    return current.toISOString().slice(0, 10);
  }
  const month = current.getUTCMonth() + (period === 'monthly' ? 1 : 0);
  const year = current.getUTCFullYear() + (period === 'yearly' ? 1 : 0);
  const last = new Date(Date.UTC(year, month + 1, 0)).getUTCDate();
  return new Date(Date.UTC(year, month, Math.min(anchor, last))).toISOString().slice(0, 10);
}
// Chi phí định kỳ của công ty: thuê văn phòng, điện nước, phần mềm, bảo hiểm...
function subscriptionValues(body) {
  fields(
    body,
    ['name', 'amount', 'currency', 'period', 'next_due', 'remind_days', 'category_id', 'department_id', 'fund_id'],
    ['name', 'amount', 'next_due', 'category_id', 'department_id'],
  );
  const unit = currency(body.currency),
    due = date(body.next_due),
    period = body.period ?? 'monthly';
  requireThat(['weekly', 'monthly', 'yearly'].includes(period), 'Chu kỳ không hợp lệ');
  return [
    text(body.name),
    money(body.amount, unit),
    unit,
    period,
    due,
    Number(due.slice(-2)),
    integer(body.remind_days ?? 3, 0, 30),
    integer(body.category_id),
    integer(body.department_id),
    body.fund_id == null ? null : integer(body.fund_id),
  ];
}
async function accountants() {
  try {
    return await peer('identity', 'GET', '/internal/users?role=accountant');
  } catch {
    return [];
  }
}
const PERIOD = { weekly: 'hằng tuần', monthly: 'hằng tháng', yearly: 'hằng năm' };
const dmy = (d) => d.split('-').reverse().join('/');
export function autoReason(item, creator) {
  return (
    `Hệ thống tự tạo vì chi phí định kỳ "${item.name}" (${PERIOD[item.period] || item.period}) đến hạn ${dmy(item.next_due)}, ` +
    `tạo trước ${item.remind_days} ngày để kịp duyệt. Khoản định kỳ #${item.id}` +
    (creator ? ` do ${creator} lập.` : '.')
  ).slice(0, 500);
}
// Khoản VND sắp đến hạn: nhờ Planning tạo đơn kinh phí (đi qua đúng luồng duyệt), rồi chuyển sang kỳ sau.
// Planning chống trùng theo khóa sub:{id}:{kỳ}, nên lỗi giữa chừng chỉ cần chạy lại.
async function autoRequest(pool, item, people) {
  const creator = people.find((p) => p.id === item.created_by)?.name;
  const created = await peer('planning', 'POST', '/internal/requests/auto', undefined, {
    source_key: `sub:${item.id}:${item.next_due}`,
    subscription_id: item.id,
    due_on: item.next_due,
    name: item.name,
    amount: String(item.amount_minor),
    department_id: item.department_id,
    category_id: item.category_id,
    period: item.period,
    reason: autoReason(item, creator),
  });
  await transaction(pool, async (db) => {
    await query(db, 'INSERT IGNORE INTO auto_requests(subscription_id,due_on,request_id,created_on) VALUES(?,?,?,?)', [
      item.id,
      item.next_due,
      created.id,
      today(),
    ]);
    await query(db, 'UPDATE subscriptions SET next_due=? WHERE id=? AND next_due=?', [
      nextDate(item.next_due, item.period, item.anchor_day),
      item.id,
      item.next_due,
    ]);
  });
  return created;
}
// Mỗi lượt: khoản VND đến hạn -> tự tạo đơn kinh phí; khoản ngoại tệ -> nhắc kế toán như trước.
async function reminders(pool) {
  const items = await query(pool, 'SELECT * FROM subscriptions WHERE active=1');
  const due = items.filter((item) => {
    const threshold = new Date(item.next_due + 'T00:00:00Z');
    threshold.setUTCDate(threshold.getUTCDate() - item.remind_days);
    return threshold.toISOString().slice(0, 10) <= today();
  });
  if (!due.length) return { created: 0, requests: [] };
  const people = await accountants();
  let created = 0;
  const requests = [];
  for (const item of due) {
    let message = `Chi phí định kỳ "${item.name}" đến hạn thanh toán ${item.next_due}`;
    if (item.currency === 'VND') {
      try {
        const request = await autoRequest(pool, item, people);
        requests.push(request.id);
        message = `Đã tự tạo DN-${request.id} cho chi phí định kỳ "${item.name}" (đến hạn ${dmy(item.next_due)}), đang chờ duyệt`;
      } catch {
        /* Planning tạm ngừng: vẫn nhắc kế toán, lượt sau thử tạo đơn lại */
      }
    }
    for (const person of people) {
      const row = await query(
        pool,
        'INSERT IGNORE INTO notifications(user_id,message,dedup_key,created_on) VALUES(?,?,?,?)',
        [person.id, message, `subscription:${item.id}:${item.next_due}:${person.id}`, today()],
      );
      created += row.affectedRows;
    }
  }
  return { created, requests };
}
if (process.argv.includes('--self-test')) {
  const assert = (await import('node:assert/strict')).default;
  assert.equal(nextDate('2027-01-31', 'monthly', 31), '2027-02-28');
  assert.equal(nextDate('2027-02-28', 'monthly', 31), '2027-03-31');
  assert.equal(nextDate('2024-02-29', 'yearly', 29), '2025-02-28');
  assert.equal(nextDate('2026-12-28', 'weekly', 28), '2027-01-04');
  assert.equal(money('200000', 'VND'), 200000);
  assert.throws(() => money('10.5', 'VND'));
  assert.throws(() => money('10.50', 'USD'));
  assert.throws(() => date('2026-02-30'));
  assert.match(autoReason({ id: 3, name: 'Thuê VP', period: 'monthly', next_due: '2027-01-05', remind_days: 5 }, 'Lê Thu Hà'), /05\/01\/2027.*Lê Thu Hà/);
  console.log('PASS: lịch cuối tháng, năm nhuận, tiền và ngày');
} else
  await start('recurring', async ({ route, method, body, user, pool }) => {
    if (route === '/subscriptions' && method === 'POST') {
      allow(user, ['accountant', 'admin'], 'Chỉ kế toán quản lý chi phí định kỳ');
      const row = await query(
        pool,
        'INSERT INTO subscriptions(name,amount_minor,currency,period,next_due,anchor_day,remind_days,category_id,department_id,fund_id,created_by) VALUES(?,?,?,?,?,?,?,?,?,?,?)',
        [...subscriptionValues(body), user.id],
      );
      return { status: 201, data: { id: row.insertId } };
    }
    if (route === '/subscriptions' && method === 'GET') {
      allow(user, FINANCE_ROLES, 'Chỉ bộ phận tài chính xem chi phí định kỳ');
      return query(
        pool,
        'SELECT s.*,(SELECT MAX(a.request_id) FROM auto_requests a WHERE a.subscription_id=s.id) AS last_request_id FROM subscriptions s ORDER BY s.active DESC,s.next_due',
      );
    }
    let match = /^\/subscriptions\/([1-9]\d*)(\/paid)?$/.exec(route);
    if (match && ['PUT', 'DELETE', 'POST'].includes(method)) {
      if (match[2] ? method !== 'POST' : method === 'POST') return;
      allow(user, ['accountant', 'admin'], 'Chỉ kế toán quản lý chi phí định kỳ');
      const id = integer(Number(match[1])),
        values = method === 'PUT' ? subscriptionValues(body) : null;
      if (method === 'POST') fields(body, ['fund_id'], []);
      return transaction(pool, async (db) => {
        const found = await query(db, 'SELECT * FROM subscriptions WHERE id=? FOR UPDATE', [id]);
        requireThat(found.length, 'Không tìm thấy khoản chi định kỳ', 404);
        const old = found[0];
        if (method === 'PUT') {
          await query(
            db,
            'UPDATE subscriptions SET name=?,amount_minor=?,currency=?,period=?,next_due=?,anchor_day=?,remind_days=?,category_id=?,department_id=?,fund_id=? WHERE id=?',
            [...values, id],
          );
          return { id };
        }
        if (method === 'DELETE') {
          await query(db, 'UPDATE subscriptions SET active=0 WHERE id=?', [id]);
          return { id, active: false };
        }
        requireThat(old.active, 'Khoản định kỳ đã ngừng theo dõi');
        const fund = body.fund_id == null ? old.fund_id : integer(body.fund_id);
        requireThat(fund != null, 'Chọn quỹ chi trả');
        // Lập phiếu chi ở Ledger; khóa chống trùng theo kỳ nên bấm hai lần không chi hai lần.
        const voucher = await peer(
          'ledger',
          'POST',
          '/transactions',
          user.token,
          {
            fund_id: fund,
            category_id: old.category_id,
            department_id: old.department_id,
            kind: 'expense',
            amount: String(old.amount_minor),
            occurred_on: old.next_due,
            note: `Thanh toán định kỳ: ${old.name} kỳ ${old.next_due}`,
            reference: `DK-${id}`,
          },
          `recurring-${id}-${old.next_due}`,
        );
        const next_due = nextDate(old.next_due, old.period, old.anchor_day);
        await query(
          db,
          'INSERT INTO payments(subscription_id,due_on,paid_on,amount_minor,transaction_id) VALUES(?,?,?,?,?)',
          [id, old.next_due, today(), old.amount_minor, voucher.id],
        );
        await query(db, 'UPDATE subscriptions SET next_due=? WHERE id=?', [next_due, id]);
        return { id, next_due, transaction_id: voucher.id, message: 'Đã lập phiếu chi ở Ledger' };
      });
    }
    if (route === '/reminders/check' && method === 'POST') {
      allow(user, FINANCE_ROLES);
      return reminders(pool);
    }
    if (route === '/internal/reminders/check' && method === 'POST') return reminders(pool);
    if (route === '/internal/notifications' && method === 'POST') {
      fields(body, ['user_id', 'message', 'dedup_key']);
      const row = await query(
        pool,
        'INSERT IGNORE INTO notifications(user_id,message,dedup_key,created_on) VALUES(?,?,?,?)',
        [integer(body.user_id), text(body.message, 500), text(body.dedup_key, 160), today()],
      );
      return { status: 201, data: { created: row.affectedRows > 0 } };
    }
    if (route === '/notifications' && method === 'GET')
      return query(pool, 'SELECT * FROM notifications WHERE user_id=? ORDER BY id DESC LIMIT 200', [
        user.id,
      ]);
    if (route === '/notifications/read-all' && method === 'PATCH') {
      const row = await query(pool, 'UPDATE notifications SET is_read=1 WHERE user_id=? AND is_read=0', [user.id]);
      return { updated: row.affectedRows };
    }
    match = /^\/notifications\/([1-9]\d*)\/read$/.exec(route);
    if (match && method === 'PATCH')
      return transaction(pool, async (db) => {
        const id = integer(Number(match[1]));
        await owned(db, 'notifications', id, user.id);
        await query(db, 'UPDATE notifications SET is_read=1 WHERE id=?', [id]);
        return { id, is_read: true };
      });
    if (route === '/suggestions' && method === 'GET') {
      allow(user, FINANCE_ROLES);
      const first = new Date(today() + 'T00:00:00Z');
      first.setUTCDate(first.getUTCDate() - 180);
      const items = await records(null, first.toISOString().slice(0, 10), today());
      const reversed = new Set(items.filter((t) => t.reversal_of).map((t) => t.reversal_of)),
        groups = new Map();
      for (const t of items)
        if (t.kind === 'expense' && !t.reversal_of && !reversed.has(t.id) && t.note) {
          const key = JSON.stringify([t.note.toLowerCase(), t.amount_minor, t.currency]);
          if (!groups.has(key)) groups.set(key, []);
          groups.get(key).push(t.occurred_on);
        }
      const result = [];
      // shortcut: chỉ nhận nhịp tháng qua tên và số tiền; mở rộng khi cần nhận chu kỳ khác.
      for (const [key, dates] of groups) {
        dates.sort();
        const gaps = dates
          .slice(1)
          .map((d, i) => (Date.parse(d) - Date.parse(dates[i])) / 86400000);
        if (dates.length >= 3 && gaps.every((d) => d >= 26 && d <= 35)) {
          const [name, amount_minor, currency] = JSON.parse(key);
          result.push({
            name,
            amount_minor,
            currency,
            occurrences: dates.length,
            period: 'monthly',
          });
        }
      }
      return result;
    }
  });
