const assert = require("node:assert/strict");
const { test } = require("node:test");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

// Nạp vietqr.js và thư viện QR như trình duyệt nạp (script thường, gán biến toàn cục).
function load() {
  const context = vm.createContext({});
  vm.runInContext(fs.readFileSync(path.join(__dirname, "vendor", "qrcode.js"), "utf8"), context);
  vm.runInContext("globalThis.qrcode = qrcode;", context);
  vm.runInContext(fs.readFileSync(path.join(__dirname, "vietqr.js"), "utf8"), context);
  return context.VietQR;
}

test("VietQR payload follows EMVCo layout with a valid CRC", () => {
  const Q = load();
  assert.equal(Q.crc16("123456789"), "29B1"); // giá trị kiểm tra chuẩn của CRC-16/CCITT-FALSE
  const data = Q.payload({ bin: "970436", account: "0011001234567", amount: 1500000, message: "Chi DN-12 Nguyễn Văn Đạt" });
  assert.ok(data.startsWith("000201010212"), data);
  assert.ok(data.includes("0010A000000727"));
  assert.ok(data.includes("0006970436011300110012345670208QRIBFTTA"));
  assert.ok(data.includes("5303704") && data.includes("54071500000") && data.includes("5802VN"));
  assert.ok(data.includes("0824Chi DN-12 Nguyen Van Dat"));
  assert.equal(data.slice(-4), Q.crc16(data.slice(0, -4)));
  // Không có số tiền: mã tĩnh (11), không có trường 54.
  const open = Q.payload({ bin: "970436", account: "0011001234567" });
  assert.ok(open.startsWith("000201010211") && !open.includes("530370454"));
  assert.throws(() => Q.payload({ bin: "97043", account: "001100" }));
  assert.throws(() => Q.payload({ bin: "970436", account: "001100", amount: "1.5" }));
  assert.equal(Q.bankName("970436"), "Vietcombank");
});

test("VietQR draws an SVG QR code", () => {
  const Q = load();
  const svg = Q.svg(Q.payload({ bin: "970422", account: "123456789", amount: 50000 }), 200);
  assert.match(svg, /^<svg[^>]+viewBox="0 0 200 200"/);
  assert.ok((svg.match(/h[\d.]+v/g) || []).length > 100);
});
