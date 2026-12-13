import test from 'node:test';
import assert from 'node:assert/strict';
import { itemsOf, filesOf, payeeOf, typeOf, settleLines, changeValues, otpMin } from './extras.js';
import { readInvoice, cleanResult, allowRead, INVOICE_SCHEMA } from './invoice.js';
import { requestValues } from './main.js';

const PNG = 'data:image/png;base64,iVBORw0KGgo=';

test('items: total is the sum of quantity x unit price, and must match a given amount', () => {
  const items = itemsOf([
    { description: 'Vé máy bay HN-SG', quantity: 2, unit_price: '1500000' },
    { description: 'Khách sạn', unit_price: '800000' },
  ]);
  assert.deepEqual(items.map((i) => i.amount), [3000000, 800000]);
  const v = requestValues({ kind: 'travel', content: 'Công tác Sài Gòn', items: [{ description: 'Taxi', unit_price: '250000', quantity: 3 }], password: 'x' });
  assert.equal(v.amount, 750000);
  assert.throws(() => requestValues({ kind: 'travel', content: 'Công tác Sài Gòn', amount: '1', items: [{ description: 'Taxi', unit_price: '250000' }], password: 'x' }), /không khớp/);
  assert.throws(() => requestValues({ kind: 'travel', content: 'Công tác Sài Gòn', currency: 'USD', items: [{ description: 'Taxi', unit_price: '25' }], password: 'x' }), /chỉ nhập bằng VND/);
  assert.throws(() => requestValues({ kind: 'travel', content: 'Công tác Sài Gòn', password: 'x' }), /Nhập số tiền/);
  assert.throws(() => itemsOf([]));
  assert.throws(() => itemsOf(Array.from({ length: 21 }, () => ({ description: 'ab', unit_price: '1' }))));
  assert.throws(() => itemsOf([{ description: 'ab', unit_price: '0' }]));
  assert.throws(() => itemsOf([{ description: 'ab', unit_price: '1', extra: 1 }]));
});

test('files: legacy single attachment and the list are merged, at most 5, only images/PDF', () => {
  const files = filesOf({ attachment: PNG, attachment_name: 'a.png', attachments: [{ name: 'b.pdf', data: 'data:application/pdf;base64,JVBERi0=' }] });
  assert.deepEqual(files.map((f) => [f.name, f.mime]), [['a.png', 'image/png'], ['b.pdf', 'application/pdf']]);
  assert.throws(() => filesOf({ attachments: Array(6).fill(PNG) }), /Tối đa 5/);
  assert.throws(() => filesOf({ attachments: ['data:text/html;base64,AAAA'] }));
  assert.throws(() => requestValues({ kind: 'other', content: 'Mua văn phòng phẩm', amount: '100000', type: 'reimburse', password: 'x' }), /cần kèm hóa đơn/);
  assert.equal(requestValues({ kind: 'other', content: 'Mua văn phòng phẩm', amount: '100000', type: 'reimburse', attachments: [PNG], password: 'x' }).type, 'reimburse');
  assert.throws(() => typeOf('loan'));
});

test('payee is normalised to upper-case without accents and validated', () => {
  assert.deepEqual(payeeOf({ bank_bin: '970436', account_no: '0011001234567', account_name: ' nguyen  van an ' }), {
    bank_bin: '970436', account_no: '0011001234567', account_name: 'NGUYEN VAN AN',
  });
  assert.throws(() => payeeOf({ bank_bin: '9704', account_no: '001100', account_name: 'A B' }));
  assert.throws(() => payeeOf({ bank_bin: '970436', account_no: '001100', account_name: 'Nguyễn Văn An' }), /không dấu/);
  assert.equal(payeeOf(null), null);
});

test('settle per line keeps lines not given at their requested amount', () => {
  const items = [{ line_no: 1, amount_minor: '3000000' }, { line_no: 2, amount_minor: '800000' }];
  const { total, lines } = settleLines(items, [{ line_no: 1, actual_amount: '2700000' }]);
  assert.equal(total, 3500000);
  assert.equal(lines.get(2), 800000);
  assert.throws(() => settleLines(items, [{ line_no: 3, actual_amount: '1' }]), /Không có dòng 3/);
  assert.throws(() => settleLines([], [{ line_no: 1, actual_amount: '1' }]));
});

test('budget change validation and OTP threshold', () => {
  const ok = changeValues({ kind: 'transfer', budget_id: 2, from_budget_id: 1, amount: '5000000', reason: 'Dồn ngân sách cho hội chợ', password: 'x' });
  assert.deepEqual([ok.target, ok.source, ok.amount], [2, 1, 5000000]);
  assert.throws(() => changeValues({ kind: 'transfer', budget_id: 2, from_budget_id: 2, amount: '1', reason: 'Dồn ngân sách cho hội chợ', password: 'x' }));
  assert.throws(() => changeValues({ kind: 'increase', budget_id: 2, amount: '1', reason: 'ngắn', password: 'x' }));
  assert.equal(otpMin(), 50000000);
});

test('invoice reading: request shape, refusal and result cleaning (fake API)', async () => {
  let sent;
  const reply = { invoice_no: 'AA/26E-123', vendor: 'Cty ABC', tax_code: '0101234567', invoice_date: '2026-12-01', currency: 'VND', total: 1650000, is_invoice: true, confidence: 'high', lines: [{ description: 'Mực in', quantity: 1, unit_price: 1500000, amount: 1500000 }] };
  const result = await readInvoice(PNG, async (params) => {
    sent = params;
    return { stop_reason: 'end_turn', content: [{ type: 'text', text: JSON.stringify(reply) }] };
  });
  assert.equal(result.total, 1650000);
  assert.equal(sent.model, 'claude-opus-5-5');
  assert.equal(sent.fallbacks, 'default');
  assert.deepEqual(sent.betas, ['server-side-fallback-2026-07-01']);
  assert.equal(sent.output_config.format.schema, INVOICE_SCHEMA);
  assert.equal(sent.messages[0].content[0].type, 'image');
  // Cùng tệp: dùng lại kết quả đã đọc, không gọi lại.
  assert.equal((await readInvoice(PNG, async () => assert.fail('không được gọi lại'))).invoice_no, 'AA/26E-123');
  await assert.rejects(
    readInvoice('data:application/pdf;base64,JVBERi0xLjQ=', async (p) => {
      assert.equal(p.messages[0].content[0].type, 'document');
      return { stop_reason: 'refusal', content: [] };
    }),
    (e) => e.status === 422,
  );
  assert.deepEqual(cleanResult({ total: -5, invoice_date: '01/12/2026', currency: 'vnd', confidence: '?', lines: [{ quantity: 0, unit_price: 1.5 }] }).lines[0], {
    description: '', quantity: 1, unit_price: 0, amount: 0,
  });
  assert.equal(allowRead(42, 0, 2) && allowRead(42, 1, 2), true);
  assert.equal(allowRead(42, 2, 2), false);
  assert.equal(allowRead(42, 3600002, 2), true);
});
