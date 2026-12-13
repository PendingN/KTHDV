// Mã VietQR (chuẩn EMVCo của NAPAS) để kế toán quét bằng app ngân hàng: điền sẵn ngân hàng, số tài khoản,
// số tiền và nội dung chuyển khoản. Chạy được trong trình duyệt (window.VietQR) và trong kiểm thử Node.
(function (root) {
  'use strict';
  // Mã BIN ngân hàng (NAPAS) thường dùng.
  const BANKS = [
    ['970436', 'Vietcombank'], ['970415', 'VietinBank'], ['970418', 'BIDV'], ['970405', 'Agribank'],
    ['970407', 'Techcombank'], ['970422', 'MB Bank'], ['970416', 'ACB'], ['970432', 'VPBank'],
    ['970423', 'TPBank'], ['970403', 'Sacombank'], ['970437', 'HDBank'], ['970441', 'VIB'],
    ['970443', 'SHB'], ['970440', 'SeABank'], ['970448', 'OCB'], ['970426', 'MSB'],
    ['970431', 'Eximbank'], ['970449', 'LPBank'], ['970428', 'Nam A Bank'], ['970409', 'Bac A Bank'],
    ['970427', 'VietABank'], ['970452', 'KienlongBank'], ['970412', 'PVcomBank'], ['970425', 'ABBANK'],
    ['970438', 'BaoViet Bank'], ['970419', 'NCB'], ['970400', 'Saigonbank'], ['970429', 'SCB'],
    ['970430', 'PG Bank'], ['970433', 'Vietbank'],
  ].map(([bin, name]) => ({ bin, name }));

  // CRC-16/CCITT-FALSE (đa thức 0x1021, khởi tạo 0xFFFF) theo yêu cầu của EMVCo.
  function crc16(text) {
    let crc = 0xffff;
    for (let i = 0; i < text.length; i++) {
      crc ^= text.charCodeAt(i) << 8;
      for (let k = 0; k < 8; k++) crc = crc & 0x8000 ? ((crc << 1) ^ 0x1021) & 0xffff : (crc << 1) & 0xffff;
    }
    return crc.toString(16).toUpperCase().padStart(4, '0');
  }
  const tlv = (id, value) => id + String(value.length).padStart(2, '0') + value;
  // Nội dung chuyển khoản: bỏ dấu tiếng Việt, chỉ giữ chữ/số/khoảng trắng, tối đa 50 ký tự.
  function plain(text) {
    return String(text || '')
      .normalize('NFD').replace(/[̀-ͯ]/g, '').replace(/đ/g, 'd').replace(/Đ/g, 'D')
      .replace(/[^A-Za-z0-9 -]/g, ' ').replace(/\s+/g, ' ').trim().slice(0, 50);
  }
  // Chuỗi dữ liệu của mã QR. amount là số đồng (VND); bỏ trống thì người quét tự nhập.
  function payload({ bin, account, amount, message }) {
    if (!/^\d{6}$/.test(String(bin))) throw new Error('Mã ngân hàng (BIN) gồm 6 chữ số');
    if (!/^[0-9A-Za-z]{4,19}$/.test(String(account))) throw new Error('Số tài khoản không hợp lệ');
    const money = amount == null || amount === '' ? '' : String(amount);
    if (money && !/^[1-9]\d{0,12}$/.test(money)) throw new Error('Số tiền phải là số đồng nguyên dương');
    const beneficiary = tlv('00', String(bin)) + tlv('01', String(account));
    const merchant = tlv('00', 'A000000727') + tlv('01', beneficiary) + tlv('02', 'QRIBFTTA');
    const note = plain(message);
    let data =
      tlv('00', '01') + tlv('01', money ? '12' : '11') + tlv('38', merchant) + tlv('53', '704') +
      (money ? tlv('54', money) : '') + tlv('58', 'VN') + (note ? tlv('62', tlv('08', note)) : '');
    data += '6304';
    return data + crc16(data);
  }
  const bankName = (bin) => (BANKS.find((b) => b.bin === String(bin)) || {}).name || 'Ngân hàng ' + bin;
  // Vẽ mã QR thành ảnh SVG (cần thư viện qrcode-generator đã nạp: /vendor/qrcode.js).
  function svg(data, size = 220) {
    const make = root.qrcode;
    if (!make) throw new Error('Chưa nạp thư viện QR');
    const qr = make(0, 'M');
    qr.addData(data, 'Byte');
    qr.make();
    const n = qr.getModuleCount(), cell = size / (n + 8);
    let path = '';
    for (let r = 0; r < n; r++) for (let c = 0; c < n; c++) if (qr.isDark(r, c)) path += `M${((c + 4) * cell).toFixed(2)} ${((r + 4) * cell).toFixed(2)}h${cell.toFixed(2)}v${cell.toFixed(2)}h-${cell.toFixed(2)}z`;
    return `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ${size} ${size}" width="${size}" height="${size}" role="img"><rect width="100%" height="100%" fill="#fff"/><path d="${path}" fill="#000"/></svg>`;
  }
  root.VietQR = { BANKS, crc16, payload, plain, bankName, svg };
})(typeof window !== 'undefined' ? window : globalThis);
