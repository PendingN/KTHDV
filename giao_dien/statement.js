// Đọc file sao kê ngân hàng (CSV xuất từ internet banking) thành các dòng {on, amount, description, ref}
// để gửi Ledger đối soát. Nhận diện cột theo tên tiêu đề tiếng Việt hoặc tiếng Anh.
(function (root) {
  'use strict';
  // Tách CSV có ngoặc kép; tự nhận dấu phân cách ',' ';' hoặc tab theo dòng tiêu đề.
  function parseCsv(text) {
    text = String(text || '').replace(/^﻿/, '');
    const firstLine = text.split(/\r?\n/, 1)[0];
    const sep = [';', '\t', ','].map((c) => [c, firstLine.split(c).length]).sort((a, b) => b[1] - a[1])[0][0];
    const rows = [];
    let row = [], cell = '', quoted = false;
    for (let i = 0; i < text.length; i++) {
      const ch = text[i];
      if (quoted) {
        if (ch === '"' && text[i + 1] === '"') { cell += '"'; i++; }
        else if (ch === '"') quoted = false;
        else cell += ch;
      } else if (ch === '"') quoted = true;
      else if (ch === sep) { row.push(cell); cell = ''; }
      else if (ch === '\n' || ch === '\r') {
        if (ch === '\r' && text[i + 1] === '\n') i++;
        row.push(cell); cell = '';
        if (row.some((c) => c.trim())) rows.push(row);
        row = [];
      } else cell += ch;
    }
    row.push(cell);
    if (row.some((c) => c.trim())) rows.push(row);
    return rows.map((r) => r.map((c) => c.trim()));
  }

  const plain = (s) => String(s || '').normalize('NFD').replace(/[̀-ͯ]/g, '').replace(/đ/gi, 'd').toLowerCase().replace(/[^a-z0-9]+/g, ' ').trim();
  const COLUMNS = {
    on: ['ngay giao dich', 'ngay gd', 'ngay hach toan', 'ngay', 'date', 'transaction date', 'posting date', 'value date'],
    credit: ['ghi co', 'so tien ghi co', 'tien vao', 'credit', 'co', 'phat sinh co'],
    debit: ['ghi no', 'so tien ghi no', 'tien ra', 'debit', 'no', 'phat sinh no'],
    amount: ['so tien', 'amount', 'so tien giao dich', 'phat sinh'],
    description: ['noi dung', 'dien giai', 'mo ta', 'noi dung giao dich', 'description', 'details', 'narrative', 'remark'],
    ref: ['so tham chieu', 'ma giao dich', 'so but toan', 'ma gd', 'reference', 'ref', 'transaction id', 'so ct'],
  };
  // Chọn cột cho từng trường: khớp đúng tên trước, rồi khớp phần đầu tên.
  function detect(header) {
    const names = header.map(plain);
    const used = new Set();
    const pick = {};
    for (const exact of [true, false])
      for (const [key, words] of Object.entries(COLUMNS)) {
        if (pick[key] !== undefined) continue;
        const i = names.findIndex((n, j) => !used.has(j) && words.some((w) => (exact ? n === w : n.startsWith(w + ' '))));
        if (i >= 0) { pick[key] = i; used.add(i); }
      }
    return pick;
  }
  // "1.500.000", "1,500,000.00", "-15.000", "(15,000)" -> số đồng nguyên (có dấu).
  function money(text) {
    let t = String(text || '').replace(/\s|₫|VND|đ/gi, '');
    if (!t) return 0;
    let negative = /^-/.test(t) || /^\(.*\)$/.test(t);
    t = t.replace(/[()+-]/g, '');
    t = t.replace(/[.,]\d{1,2}$/, (m) => (/[.,]0{1,2}$/.test(m) ? '' : m)); // bỏ phần lẻ ",00"
    if (/[.,]\d{1,2}$/.test(t)) throw new Error(`Số tiền "${text}" có phần lẻ, sao kê VND phải là số đồng nguyên`);
    t = t.replace(/[.,]/g, '');
    if (!/^\d+$/.test(t)) throw new Error(`Không đọc được số tiền "${text}"`);
    const n = Number(t);
    return negative ? -n : n;
  }
  // "13/12/2026", "13-12-2026 10:20", "2026-12-13" -> "2026-12-13".
  function day(text) {
    const t = String(text || '').trim();
    let m = /^(\d{4})-(\d{1,2})-(\d{1,2})/.exec(t);
    if (m) return `${m[1]}-${m[2].padStart(2, '0')}-${m[3].padStart(2, '0')}`;
    m = /^(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})/.exec(t);
    if (m) return `${m[3]}-${m[2].padStart(2, '0')}-${m[1].padStart(2, '0')}`;
    throw new Error(`Không đọc được ngày "${text}" (dùng dd/mm/yyyy hoặc yyyy-mm-dd)`);
  }
  // Bỏ các dòng phía trên bảng (tên ngân hàng, số tài khoản...) bằng cách tìm dòng tiêu đề có cột ngày.
  function toLines(text) {
    const rows = parseCsv(text);
    const start = rows.findIndex((r) => { const p = detect(r); return p.on !== undefined && (p.amount !== undefined || p.credit !== undefined || p.debit !== undefined); });
    if (start < 0) throw new Error('Không thấy dòng tiêu đề có cột Ngày và Số tiền (hoặc Ghi nợ/Ghi có)');
    const pick = detect(rows[start]);
    const lines = [], skipped = [];
    for (const [k, r] of rows.slice(start + 1).entries()) {
      try {
        if (!r[pick.on]) { skipped.push(start + k + 2); continue; }
        const on = day(r[pick.on]);
        let amount = pick.amount !== undefined ? money(r[pick.amount]) : 0;
        if (pick.credit !== undefined || pick.debit !== undefined) {
          const credit = pick.credit !== undefined ? Math.abs(money(r[pick.credit])) : 0;
          const debit = pick.debit !== undefined ? Math.abs(money(r[pick.debit])) : 0;
          if (credit || debit) amount = credit - debit;
        }
        if (!amount) { skipped.push(start + k + 2); continue; }
        lines.push({ on, amount: String(amount), description: (r[pick.description] || '').slice(0, 500), ref: (r[pick.ref] || '').slice(0, 100) });
      } catch (error) {
        throw new Error(`Dòng ${start + k + 2}: ${error.message}`);
      }
    }
    return { lines, skipped, columns: pick };
  }
  root.Statement = { parseCsv, toLines, money, day };
})(typeof window !== 'undefined' ? window : globalThis);
