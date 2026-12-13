const assert = require("node:assert/strict");
const { test } = require("node:test");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const context = vm.createContext({});
vm.runInContext(fs.readFileSync(path.join(__dirname, "statement.js"), "utf8"), context);
const S = context.Statement;

test("bank CSV with preamble, debit/credit columns and quoted thousands", () => {
  const csv = [
    "﻿SAO KÊ TÀI KHOẢN 0011001234567",
    "Từ ngày 01/12/2026 đến 13/12/2026",
    "Ngày giao dịch;Số tham chiếu;Ghi nợ;Ghi có;Nội dung chi tiết",
    '13/12/2026 09:15;FT001;;"7.000.123";KH CHUYEN TIEN HD 12',
    "13/12/2026;FT002;15.000;;Phi SMS banking",
    ";;;;Cộng phát sinh",
  ].join("\r\n");
  const { lines, skipped, columns } = S.toLines(csv);
  assert.equal(columns.description, 4);
  assert.deepEqual(JSON.parse(JSON.stringify(lines)), [
    { on: "2026-12-13", amount: "7000123", description: "KH CHUYEN TIEN HD 12", ref: "FT001" },
    { on: "2026-12-13", amount: "-15000", description: "Phi SMS banking", ref: "FT002" },
  ]);
  assert.equal(skipped.length, 1);
});

test("signed amount column, ISO dates and comma separator", () => {
  const csv = 'Date,Amount,Description,Reference\n2026-12-01,"-1,500,000.00","Chi DN-7, tam ung",X1\n2026-12-02,(250000),Fee,X2\n';
  const { lines } = S.toLines(csv);
  assert.deepEqual(JSON.parse(JSON.stringify(lines.map((l) => [l.on, l.amount, l.description]))), [["2026-12-01", "-1500000", "Chi DN-7, tam ung"], ["2026-12-02", "-250000", "Fee"]]);
});

test("rejects files without the needed columns and bad values", () => {
  assert.throws(() => S.toLines("a,b\n1,2"), /tiêu đề/);
  assert.throws(() => S.toLines("Ngày,Số tiền\n32/13,100"), /Dòng 2.*ngày/);
  assert.throws(() => S.money("12.5"), /phần lẻ/);
  assert.equal(S.money("1.234.567 ₫"), 1234567);
});
