// Phần mở rộng của Planning: đơn nhiều dòng, nhiều tệp, người nhận tiền, tạm ứng/thanh toán,
// điều chỉnh ngân sách có duyệt, công nợ tạm ứng và số liệu dự báo dòng tiền.
import { query, transaction, money, text, integer, fields, requireThat, allow, FINANCE_ROLES } from '../common.js';
import { usage } from './usage.js';

export const REQUEST_TYPES = { advance: 'Tạm ứng', reimburse: 'Thanh toán hoàn chi' };
export const MAX_ITEMS = 20;
export const MAX_FILES = 5;
const FILE_RE = /^data:(image\/(?:jpeg|png|webp)|application\/pdf);base64,[A-Za-z0-9+/=]+$/;
const FILE_MAX = 1500000;
const vnd = (minor) => Number(minor).toLocaleString('vi-VN') + ' ₫';

// Khoản chi từ mức này phải nhập thêm mã xác thực 2 lớp (mặc định 50 triệu).
export function otpMin() {
  const value = Number(process.env.OTP_MIN_AMOUNT ?? 50000000);
  return Number.isSafeInteger(value) && value > 0 ? value : 50000000;
}

// Các dòng chi tiết: mô tả, số lượng, đơn giá. Tổng đơn bằng tổng các dòng.
export function itemsOf(value) {
  if (value === undefined || value === null) return null;
  requireThat(Array.isArray(value) && value.length >= 1 && value.length <= MAX_ITEMS, `Đơn có từ 1 đến ${MAX_ITEMS} dòng chi tiết`);
  return value.map((item, i) => {
    requireThat(item && typeof item === 'object' && !Array.isArray(item), `Dòng ${i + 1} không hợp lệ`);
    fields(item, ['description', 'quantity', 'unit_price'], ['description', 'unit_price']);
    const description = text(item.description, 200);
    requireThat(description.length >= 2, `Dòng ${i + 1}: ghi rõ nội dung`);
    const quantity = integer(Number(item.quantity ?? 1), 1, 100000);
    const unit = money(item.unit_price, 'VND');
    requireThat(unit > 0, `Dòng ${i + 1}: đơn giá phải lớn hơn 0`);
    const amount = quantity * unit;
    requireThat(Number.isSafeInteger(amount), `Dòng ${i + 1}: số tiền quá lớn`);
    return { line_no: i + 1, description, quantity, unit_price: unit, amount };
  });
}

// Tệp đính kèm: nhận cả kiểu cũ (attachment + attachment_name) và danh sách attachments [{name, data}].
export function filesOf(body) {
  const list = [];
  if (body.attachment !== undefined && body.attachment !== null && body.attachment !== '')
    list.push({ name: body.attachment_name, data: body.attachment });
  if (body.attachments !== undefined && body.attachments !== null) {
    requireThat(Array.isArray(body.attachments), 'attachments phải là danh sách tệp');
    list.push(...body.attachments);
  }
  requireThat(list.length <= MAX_FILES, `Tối đa ${MAX_FILES} tệp đính kèm`);
  return list.map((file, i) => {
    const data = typeof file === 'string' ? file : file?.data;
    requireThat(
      typeof data === 'string' && FILE_RE.test(data) && data.length <= FILE_MAX,
      `Tệp ${i + 1} phải là ảnh JPG/PNG/WEBP hoặc PDF, tối đa khoảng 1 MB`,
    );
    const name = file?.name ? text(String(file.name), 120) : `chung-tu-${i + 1}`;
    return { name, mime: FILE_RE.exec(data)[1], data };
  });
}

// Tài khoản nhận tiền (để kế toán chuyển khoản và hiện mã VietQR).
export function payeeOf(value) {
  if (value === undefined || value === null) return null;
  requireThat(typeof value === 'object' && !Array.isArray(value), 'Thông tin người nhận không hợp lệ');
  fields(value, ['bank_bin', 'account_no', 'account_name']);
  requireThat(/^\d{6}$/.test(String(value.bank_bin)), 'Mã ngân hàng (BIN) gồm 6 chữ số');
  requireThat(/^[0-9A-Za-z]{4,19}$/.test(String(value.account_no)), 'Số tài khoản gồm 4-19 chữ số/chữ cái');
  const name = String(value.account_name).trim().toUpperCase().replace(/\s+/g, ' ');
  requireThat(/^[A-Z0-9 .,&()-]{2,60}$/.test(name), 'Tên chủ tài khoản viết không dấu, 2-60 ký tự');
  return { bank_bin: String(value.bank_bin), account_no: String(value.account_no), account_name: name };
}

export function typeOf(value) {
  const type = value ?? 'advance';
  requireThat(Object.hasOwn(REQUEST_TYPES, type), 'Loại đơn phải là advance (tạm ứng) hoặc reimburse (thanh toán hoàn chi)');
  return type;
}

// Lưu phần mở rộng của một đơn mới.
export async function saveExtras(db, requestId, { items, files, payee, type }) {
  if (type !== 'advance') await query(db, 'INSERT INTO request_types(request_id,type) VALUES(?,?)', [requestId, type]);
  for (const item of items || [])
    await query(
      db,
      'INSERT INTO request_items(request_id,line_no,description,quantity,unit_price_minor,amount_minor) VALUES(?,?,?,?,?,?)',
      [requestId, item.line_no, item.description, item.quantity, item.unit_price, item.amount],
    );
  for (const file of files || [])
    await query(db, 'INSERT INTO request_files(request_id,name,mime,file,created_at) VALUES(?,?,?,?,NOW())', [requestId, file.name, file.mime, file.data]);
  if (payee)
    await query(db, 'INSERT INTO request_payees(request_id,bank_bin,account_no,account_name) VALUES(?,?,?,?)', [
      requestId, payee.bank_bin, payee.account_no, payee.account_name,
    ]);
}

// Phần mở rộng khi xem chi tiết đơn (không kèm nội dung tệp).
export async function loadExtras(db, requestId) {
  const [items, files, reads] = await Promise.all([
    query(db, 'SELECT line_no,description,quantity,unit_price_minor,amount_minor,actual_minor FROM request_items WHERE request_id=? ORDER BY line_no', [requestId]),
    query(db, 'SELECT id,name,mime,created_at FROM request_files WHERE request_id=? ORDER BY id', [requestId]),
    query(db, 'SELECT file_id,status,vendor,tax_code,invoice_no,invoice_date,currency,total_minor,confidence,lines_json,error FROM request_invoice_reads WHERE request_id=? ORDER BY file_id', [requestId]),
  ]);
  return {
    items,
    files,
    invoice_reads: reads.map(({ lines_json, ...r }) => ({ ...r, lines: lines_json ? JSON.parse(lines_json) : [] })),
  };
}

// Quyết toán theo từng dòng: [{line_no, actual_amount}]; dòng không nhập giữ số đề nghị.
export function settleLines(items, given) {
  requireThat(Array.isArray(given) && given.length >= 1, 'Nhập số thực chi cho ít nhất một dòng');
  requireThat(items.length, 'Đơn này không có dòng chi tiết, nhập tổng số thực chi');
  const actual = new Map(items.map((i) => [Number(i.line_no), Number(i.amount_minor)]));
  for (const row of given) {
    requireThat(row && typeof row === 'object', 'Dòng quyết toán không hợp lệ');
    fields(row, ['line_no', 'actual_amount']);
    const no = integer(Number(row.line_no));
    requireThat(actual.has(no), `Không có dòng ${no}`);
    actual.set(no, money(row.actual_amount, 'VND'));
  }
  return { lines: actual, total: [...actual.values()].reduce((a, b) => a + b, 0) };
}

// ---- Công nợ tạm ứng: đơn tạm ứng đã chi, chưa quyết toán ----
const ADVANCE_SQL =
  "SELECT r.id,r.requester_id,r.requester_name,r.department_id,r.content,r.amount_minor,r.updated_at," +
  "(SELECT MAX(e.created_at) FROM request_events e WHERE e.request_id=r.id AND e.action='pay') AS paid_at " +
  "FROM requests r LEFT JOIN request_types t ON t.request_id=r.id WHERE r.status='paid' AND COALESCE(t.type,'advance')='advance'";
export async function advances(pool, user) {
  let rows;
  if (FINANCE_ROLES.includes(user.role)) rows = await query(pool, ADVANCE_SQL + ' ORDER BY r.id');
  else if (user.role === 'manager') rows = await query(pool, ADVANCE_SQL + ' AND r.department_id=? ORDER BY r.id', [user.department_id]);
  else rows = await query(pool, ADVANCE_SQL + ' AND r.requester_id=? ORDER BY r.id', [user.id]);
  const now = Date.now();
  const items = rows.map((r) => ({
    ...r,
    amount_minor: Number(r.amount_minor),
    days: Math.max(0, Math.floor((now - Date.parse(String(r.paid_at || r.updated_at).replace(' ', 'T') + '+07:00')) / 86400000)),
  }));
  const people = new Map();
  for (const r of items) {
    const p = people.get(r.requester_id) || { requester_id: r.requester_id, requester_name: r.requester_name, department_id: r.department_id, count: 0, total_minor: 0, oldest_days: 0 };
    p.count++;
    p.total_minor += r.amount_minor;
    p.oldest_days = Math.max(p.oldest_days, r.days);
    people.set(r.requester_id, p);
  }
  return { items, by_person: [...people.values()].sort((a, b) => b.total_minor - a.total_minor), total_minor: items.reduce((s, r) => s + r.amount_minor, 0) };
}

// Gợi ý thêm cho người duyệt: người gửi còn nợ tạm ứng; số trên hóa đơn (AI đọc) khác số đề nghị.
export async function extraChecks(pool, request) {
  const result = [];
  if (request.requester_id) {
    const open = await query(pool, ADVANCE_SQL + ' AND r.requester_id=? AND r.id<>?', [request.requester_id, request.id]);
    if (open.length) {
      const total = open.reduce((s, r) => s + Number(r.amount_minor), 0);
      result.push({
        label: 'Tạm ứng chưa quyết toán',
        ok: false,
        detail: `${request.requester_name} còn ${open.length} khoản tạm ứng chưa quyết toán, tổng ${vnd(total)}: ` + open.slice(0, 5).map((r) => `DN-${r.id}`).join(', '),
      });
    }
  }
  const reads = await query(pool, "SELECT status,currency,total_minor,vendor,invoice_no,confidence FROM request_invoice_reads WHERE request_id=?", [request.id]);
  const ok = reads.filter((r) => r.status === 'ok' && r.currency === 'VND' && Number(r.total_minor) > 0);
  if (ok.length) {
    const sum = ok.reduce((s, r) => s + Number(r.total_minor), 0);
    const same = sum === Number(request.amount_minor);
    result.push({
      label: 'Đối chiếu hóa đơn (AI)',
      ok: same,
      detail:
        `${ok.length} hóa đơn đọc được, tổng ${vnd(sum)}` +
        (same ? ', khớp số đề nghị' : `, đề nghị ${vnd(request.amount_minor)} (lệch ${vnd(Math.abs(sum - Number(request.amount_minor)))})`) +
        (ok.some((r) => r.confidence === 'low') ? '. Có hóa đơn AI đọc không chắc chắn, hãy xem tệp gốc' : ''),
    });
  }
  return result;
}

// ---- Điều chỉnh ngân sách: tăng hạn mức hoặc chuyển từ ngân sách khác, giám đốc duyệt ----
export const CHANGE_STATUS = { pending: 'Chờ giám đốc duyệt', approved: 'Đã duyệt', rejected: 'Bị từ chối' };
export function changeValues(body) {
  fields(body, ['kind', 'budget_id', 'from_budget_id', 'amount', 'reason', 'password', 'evidence'], ['kind', 'budget_id', 'amount', 'reason', 'password']);
  requireThat(['increase', 'transfer'].includes(body.kind), 'Loại điều chỉnh phải là increase (tăng hạn mức) hoặc transfer (chuyển từ ngân sách khác)');
  const target = integer(Number(body.budget_id));
  const source = body.kind === 'transfer' ? integer(Number(body.from_budget_id)) : null;
  requireThat(body.kind === 'increase' ? body.from_budget_id == null : source !== target, 'Ngân sách nguồn phải khác ngân sách nhận');
  const amount = money(body.amount, 'VND');
  requireThat(amount > 0, 'Số tiền điều chỉnh phải lớn hơn 0');
  const reason = text(body.reason, 500);
  requireThat(reason.length >= 10, 'Ghi rõ lý do điều chỉnh (ít nhất 10 ký tự)');
  return { kind: body.kind, target, source, amount, reason };
}
const canDecideChange = (change, user) => ['director', 'admin'].includes(user.role) && Number(change.requested_by) !== Number(user.id);

export async function budgetChangeRoutes({ route, method, body, user, pool, url }, { verifyPassword, notify, contacts }) {
  if (route === '/budget-changes' && method === 'POST') {
    allow(user, ['manager', 'accountant', 'chief', 'admin'], 'Chỉ trưởng phòng hoặc bộ phận tài chính đề nghị điều chỉnh ngân sách');
    const v = changeValues(body);
    await verifyPassword(user, body.password);
    const ids = [v.target, v.source].filter(Boolean);
    const budgets = await query(pool, `SELECT * FROM budgets WHERE active=1 AND id IN (${ids.map(() => '?').join(',')})`, ids);
    const target = budgets.find((b) => b.id === v.target);
    requireThat(target, 'Không tìm thấy ngân sách nhận hoặc ngân sách đã ngừng', 404);
    requireThat(target.currency === 'VND', 'Chỉ điều chỉnh ngân sách bằng VND');
    if (user.role === 'manager') requireThat(target.department_id === user.department_id, 'Trưởng phòng chỉ đề nghị cho ngân sách phòng mình', 403);
    if (v.source) {
      const source = budgets.find((b) => b.id === v.source);
      requireThat(source, 'Không tìm thấy ngân sách nguồn hoặc ngân sách đã ngừng', 404);
      requireThat(source.currency === target.currency, 'Hai ngân sách phải cùng loại tiền');
      if (user.role === 'manager') requireThat(source.department_id === user.department_id, 'Trưởng phòng chỉ chuyển giữa các ngân sách của phòng mình', 403);
    }
    const row = await query(
      pool,
      "INSERT INTO budget_changes(kind,budget_id,from_budget_id,amount_minor,reason,status,requested_by,requested_name,created_at) VALUES(?,?,?,?,?,'pending',?,?,NOW())",
      [v.kind, v.target, v.source, v.amount, v.reason, user.id, user.name || user.email],
    );
    const directors = (await contacts('director')).map((u) => u.id).filter((id) => id !== user.id);
    await notify(directors, `${user.name || user.email} đề nghị ${v.kind === 'increase' ? 'tăng' : 'chuyển'} ${vnd(v.amount)} cho ngân sách ${target.name}`, `bc:${row.insertId}:new`);
    return { status: 201, data: { id: row.insertId, status: 'pending' } };
  }
  if (route === '/budget-changes' && method === 'GET') {
    const status = url.searchParams.get('status');
    requireThat(!status || Object.hasOwn(CHANGE_STATUS, status), 'Trạng thái không hợp lệ');
    const sql =
      'SELECT c.*,b.name AS budget_name,b.department_id,b.limit_minor,f.name AS from_budget_name FROM budget_changes c ' +
      'JOIN budgets b ON b.id=c.budget_id LEFT JOIN budgets f ON f.id=c.from_budget_id';
    const where = [],
      args = [];
    if (status) where.push('c.status=?'), args.push(status);
    if (!FINANCE_ROLES.includes(user.role)) {
      requireThat(user.role === 'manager', 'Chỉ trưởng phòng hoặc bộ phận tài chính xem điều chỉnh ngân sách', 403);
      where.push('(b.department_id=? OR c.requested_by=?)');
      args.push(user.department_id, user.id);
    }
    const rows = await query(pool, sql + (where.length ? ' WHERE ' + where.join(' AND ') : '') + ' ORDER BY c.status="pending" DESC, c.id DESC LIMIT 200', args);
    return rows.map((c) => ({ ...c, status_label: CHANGE_STATUS[c.status], can_decide: c.status === 'pending' && canDecideChange(c, user) }));
  }
  const match = /^\/budget-changes\/([1-9]\d*)\/(approve|reject)$/.exec(route);
  if (match && method === 'POST') {
    fields(body, ['comment', 'password', 'evidence'], ['password']); // evidence: ảnh xác nhận do cổng gửi kèm, không lưu
    const id = integer(Number(match[1])),
      action = match[2];
    const note = body.comment ? text(body.comment, 500) : '';
    requireThat(action === 'approve' || note.length >= 5, 'Ghi lý do từ chối (ít nhất 5 ký tự)');
    await verifyPassword(user, body.password);
    const change = await transaction(pool, async (db) => {
      const found = await query(db, 'SELECT * FROM budget_changes WHERE id=? FOR UPDATE', [id]);
      requireThat(found.length, 'Không tìm thấy đề nghị điều chỉnh', 404);
      const c = found[0];
      requireThat(c.status === 'pending', `Đề nghị đã ${CHANGE_STATUS[c.status].toLowerCase()} trước đó`, 409);
      requireThat(['director', 'admin'].includes(user.role), 'Chỉ giám đốc duyệt điều chỉnh ngân sách', 403);
      requireThat(canDecideChange(c, user), 'Không tự duyệt đề nghị điều chỉnh của chính mình', 403);
      if (action === 'approve') {
        // Khóa theo thứ tự id để hai lượt duyệt chéo nhau không chờ nhau mãi.
        const ids = [c.budget_id, c.from_budget_id].filter(Boolean).sort((a, b) => a - b);
        const locked = await query(db, `SELECT * FROM budgets WHERE id IN (${ids.map(() => '?').join(',')}) ORDER BY id FOR UPDATE`, ids);
        const target = locked.find((b) => b.id === c.budget_id);
        requireThat(target && target.active, 'Ngân sách nhận đã ngừng', 409);
        if (c.from_budget_id) {
          const source = locked.find((b) => b.id === c.from_budget_id);
          requireThat(source && source.active, 'Ngân sách nguồn đã ngừng', 409);
          const [used] = await usage([{ ...source }]);
          requireThat(
            BigInt(used.limit_minor) - BigInt(used.spent_minor) >= BigInt(c.amount_minor),
            `Ngân sách ${source.name} chỉ còn ${vnd(BigInt(used.limit_minor) - BigInt(used.spent_minor))}, không đủ chuyển ${vnd(c.amount_minor)}`,
            409,
          );
          await query(db, 'UPDATE budgets SET limit_minor=limit_minor-? WHERE id=?', [c.amount_minor, source.id]);
        }
        await query(db, 'UPDATE budgets SET limit_minor=limit_minor+? WHERE id=?', [c.amount_minor, target.id]);
      }
      await query(db, 'UPDATE budget_changes SET status=?,decided_by=?,decided_name=?,decided_at=NOW(),decision_note=? WHERE id=?', [
        action === 'approve' ? 'approved' : 'rejected', user.id, user.name || user.email, note, id,
      ]);
      return (await query(db, 'SELECT * FROM budget_changes WHERE id=?', [id]))[0];
    });
    await notify(
      [change.requested_by],
      `Đề nghị điều chỉnh ngân sách #${id} (${vnd(change.amount_minor)}): ${CHANGE_STATUS[change.status]}${note ? ' - ' + note : ''}`,
      `bc:${id}:${change.status}`,
    );
    // Bọc trong data: bản ghi có cột "status" trùng tên với mã HTTP của khung phản hồi.
    return { status: 200, data: { ...change, status_label: CHANGE_STATUS[change.status] } };
  }
}

// ---- Dự báo dòng tiền: các khoản sẽ chi từ đơn đang mở, kèm ngày chi dự kiến ----
const EXPECT_DAYS = { approved: 1, pending_chief: 2, pending_director: 3, pending_manager: 4 };
export async function forecastData(pool, user) {
  allow(user, FINANCE_ROLES, 'Chỉ bộ phận tài chính xem dự báo dòng tiền');
  const rows = await query(
    pool,
    "SELECT r.id,r.status,r.amount_minor,r.department_id,r.updated_at,s.due_on FROM requests r LEFT JOIN request_sources s ON s.request_id=r.id WHERE r.status IN ('pending_manager','pending_director','pending_chief','approved')",
  );
  const base = new Date(new Date().toLocaleDateString('en-CA', { timeZone: 'Asia/Ho_Chi_Minh' }) + 'T00:00:00Z');
  return rows.map((r) => {
    const guess = new Date(base);
    guess.setUTCDate(guess.getUTCDate() + EXPECT_DAYS[r.status]);
    // Đơn tự tạo từ chi phí định kỳ: chi vào ngày đến hạn nếu muộn hơn ngày ước tính.
    const due = r.due_on && r.due_on > guess.toISOString().slice(0, 10) ? r.due_on : guess.toISOString().slice(0, 10);
    return { id: r.id, status: r.status, amount_minor: Number(r.amount_minor), department_id: r.department_id, expected_on: due, from_subscription: Boolean(r.due_on) };
  });
}
