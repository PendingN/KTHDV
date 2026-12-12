// Planning Service: ngân sách phòng ban và đề nghị kinh phí (nhân viên xin, sếp duyệt, kế toán chi).
//
// Luồng đề nghị kinh phí:
//   nhân viên gửi (loại, nội dung, số tiền, ảnh chứng từ nếu có)
//   -> trưởng phòng duyệt -> giám đốc duyệt nếu vượt ngưỡng (mặc định 20 triệu)
//   -> kế toán chi tiền (Planning gọi Ledger kèm Idempotency-Key)
//   -> kế toán quyết toán theo chứng từ thực tế (Ledger điều chỉnh phiếu chi).
// Mỗi bước đều nhập lại mật khẩu (Identity) và lưu IP, thiết bị, ảnh chụp màn hình.
import {
  start,
  query,
  transaction,
  peer,
  money,
  text,
  date,
  currency,
  integer,
  fields,
  requireThat,
  today,
  allow,
  FINANCE_ROLES,
} from '../common.js';
import { usage } from './usage.js';

export const POLICY = { currency: 'VND' };
// Quy tắc duyệt theo mức tiền (admin sửa ở trang quản trị, lưu bảng approval_rules).
// Mỗi đơn chỉ có 1 người duyệt (trưởng phòng hoặc giám đốc), thêm kế toán trưởng ký nếu quy tắc yêu cầu, rồi kế toán chi.
export const LEVELS = { manager: 'Trưởng phòng', director: 'Giám đốc' };
export const DEFAULT_RULES = [
  { min_amount_minor: 0, approver_level: 'manager', need_chief: 0 },
  { min_amount_minor: 20000000, approver_level: 'director', need_chief: 0 },
  { min_amount_minor: 50000000, approver_level: 'director', need_chief: 1 },
];
// Quy tắc áp cho số tiền: mức "từ" lớn nhất không vượt số tiền.
export function ruleFor(rules, amount) {
  const list = (rules?.length ? rules : DEFAULT_RULES).map((r) => ({ ...r, min_amount_minor: Number(r.min_amount_minor) }));
  list.sort((a, b) => b.min_amount_minor - a.min_amount_minor);
  return list.find((r) => r.min_amount_minor <= Number(amount)) || DEFAULT_RULES[0];
}
// Kế hoạch ký cho một đơn: cấp người duyệt + có cần kế toán trưởng không.
// Trưởng phòng/admin tự xin thì lên giám đốc; giám đốc tự xin thì không cần người duyệt.
export function planFor(rules, role, amount) {
  const rule = ruleFor(rules, amount);
  let level = rule.approver_level === 'director' ? 'director' : 'manager';
  if (level === 'manager' && (role === 'manager' || role === 'admin')) level = 'director';
  if (role === 'director') level = 'none';
  return { approver_level: level, need_chief: Number(rule.need_chief) ? 1 : 0, rule_min_minor: rule.min_amount_minor };
}
async function loadRules(db) {
  const rows = await query(db, 'SELECT * FROM approval_rules ORDER BY min_amount_minor');
  return rows.length ? rows : DEFAULT_RULES;
}
function ruleValues(body) {
  fields(body, ['min_amount', 'approver', 'need_chief'], ['min_amount', 'approver']);
  const min = money(body.min_amount, 'VND');
  requireThat(min >= 0, 'Mức tiền không hợp lệ');
  requireThat(Object.hasOwn(LEVELS, body.approver), 'Người duyệt phải là manager (trưởng phòng) hoặc director (giám đốc)');
  const chief = [true, 1, '1', 'true'].includes(body.need_chief) ? 1 : 0;
  return [min, body.approver, chief];
}
// Loại đề nghị -> mã khoản mục chi trong Ledger.
export const KINDS = {
  travel: { label: 'Công tác', category: 'TRAVEL' },
  purchase: { label: 'Mua sắm', category: 'PURCHASE' },
  entertain: { label: 'Tiếp khách', category: 'ENTERTAIN' },
  other: { label: 'Khác', category: 'OTHER_EXPENSE' },
};
export const STATUS = {
  pending_manager: 'Chờ trưởng phòng duyệt',
  pending_director: 'Chờ giám đốc duyệt',
  pending_chief: 'Chờ kế toán trưởng ký',
  approved: 'Đã duyệt, chờ kế toán chi',
  paid: 'Đã chi, chờ quyết toán',
  settled: 'Đã quyết toán',
  rejected: 'Bị từ chối',
  cancelled: 'Đã hủy',
};
const vnd = (minor) => Number(minor).toLocaleString('vi-VN') + ' ₫';

// Kiểm tra đơn: 3 ô bắt buộc (loại, nội dung, số tiền), ảnh chứng từ không bắt buộc.
export function requestValues(body) {
  fields(body, ['kind', 'content', 'amount', 'attachment', 'attachment_name', 'password', 'evidence'], ['kind', 'content', 'amount', 'password']);
  requireThat(Object.hasOwn(KINDS, body.kind), 'Loại đề nghị không hợp lệ (travel, purchase, entertain, other)');
  const content = text(body.content, 300);
  requireThat(content.length >= 5, 'Nội dung cần ghi rõ (ít nhất 5 ký tự)');
  const amount = money(body.amount, 'VND');
  requireThat(amount > 0, 'Số tiền phải lớn hơn 0');
  let attachment = null;
  if (body.attachment !== undefined && body.attachment !== null && body.attachment !== '') {
    requireThat(
      typeof body.attachment === 'string' && /^data:(image\/(jpeg|png|webp)|application\/pdf);base64,[A-Za-z0-9+/=]+$/.test(body.attachment) && body.attachment.length <= 1500000,
      'Tệp đính kèm phải là ảnh JPG/PNG/WEBP hoặc PDF, tối đa khoảng 1 MB',
    );
    attachment = { data: body.attachment, name: body.attachment_name ? text(body.attachment_name, 120) : 'chung-tu' };
  }
  return { kind: body.kind, content, amount, attachment };
}

// Đơn do hệ thống tự tạo (chi phí định kỳ): người tạo là "Hệ thống", id 0.
export const SYSTEM_USER = { id: 0, name: 'Hệ thống tự động', role: 'system' };

// Bước đầu tiên theo kế hoạch ký của đơn.
export function firstStatus(plan) {
  if (plan.approver_level === 'manager') return 'pending_manager';
  if (plan.approver_level === 'director') return 'pending_director';
  return Number(plan.need_chief) ? 'pending_chief' : 'approved';
}
export function nextStatus(request) {
  if (request.status === 'pending_manager' || request.status === 'pending_director')
    return Number(request.need_chief) ? 'pending_chief' : 'approved';
  if (request.status === 'pending_chief') return 'approved';
  return null;
}
// Ai được duyệt/từ chối ở bước hiện tại.
export function canApprove(request, user) {
  if (request.requester_id === user.id) return false;
  if (request.status === 'pending_manager')
    return (user.role === 'manager' && user.department_id === request.department_id) || user.role === 'director' || user.role === 'admin';
  if (request.status === 'pending_director') return user.role === 'director' || user.role === 'admin';
  if (request.status === 'pending_chief') return user.role === 'chief' || user.role === 'admin';
  return false;
}
// Người gửi hủy đơn của mình; đơn hệ thống tự tạo thì kế toán (hoặc admin) hủy được.
export function canCancel(request, user) {
  if (!['pending_manager', 'pending_director', 'pending_chief', 'approved'].includes(request.status)) return false;
  if (request.requester_id === user.id && user.id) return true;
  return request.requester_id === SYSTEM_USER.id && ['accountant', 'admin'].includes(user.role);
}
const comment = (body) => (body.comment ? text(body.comment, 500) : '');
function canView(request, user) {
  return (
    request.requester_id === user.id ||
    FINANCE_ROLES.includes(user.role) ||
    (user.role === 'manager' && user.department_id === request.department_id)
  );
}

// Xác thực lại mật khẩu cho mỗi thao tác. Sai mật khẩu trả 422 (không phải 401) để giao diện không đăng xuất.
export async function verifyPassword(user, password) {
  requireThat(typeof password === 'string' && password.length > 0 && password.length <= 128, 'Nhập mật khẩu để xác thực thao tác');
  try {
    await peer('identity', 'POST', '/internal/verify-password', undefined, { user_id: user.id, password });
  } catch (error) {
    if (error.status === 401) requireThat(false, 'Mật khẩu xác thực không đúng', 422);
    throw error;
  }
}
// Ảnh chụp màn hình lúc thao tác (data URL do trình duyệt gửi kèm).
export function evidence(value) {
  if (value === undefined || value === null || value === '') return null;
  requireThat(
    typeof value === 'string' && /^data:image\/(jpeg|png|webp);base64,[A-Za-z0-9+/=]+$/.test(value) && value.length <= 1500000,
    'Ảnh xác thực không hợp lệ hoặc quá lớn',
  );
  return value;
}

async function contacts(role, departmentId) {
  const dept = departmentId == null ? '' : `&department_id=${departmentId}`;
  try {
    return await peer('identity', 'GET', `/internal/users?role=${role}${dept}`);
  } catch {
    return [];
  }
}
// Thông báo qua Recurring không chặn nghiệp vụ: Recurring tạm ngừng thì việc duyệt vẫn thành công.
async function notify(userIds, message, dedup) {
  for (const id of new Set(userIds)) {
    if (!id) continue; // id 0 là hệ thống, không có hộp thông báo
    try {
      await peer('recurring', 'POST', '/internal/notifications', undefined, { user_id: id, message, dedup_key: `${dedup}:${id}`.slice(0, 160) });
    } catch {
      /* bỏ qua */
    }
  }
}
async function nextPeople(request) {
  if (request.status === 'pending_manager') return contacts('manager', request.department_id);
  if (request.status === 'pending_director') return contacts('director');
  if (request.status === 'pending_chief') return contacts('chief');
  if (request.status === 'approved' || request.status === 'paid') return contacts('accountant');
  return [];
}
async function announce(request, actorName) {
  const label = STATUS[request.status];
  const code = `DN-${request.id}`;
  const next = (await nextPeople(request)).map((u) => u.id).filter((id) => id !== request.requester_id);
  if (next.length) await notify(next, `${code} của ${request.requester_name} (${vnd(request.amount_minor)}): ${label}`, `req:${request.id}:${request.status}:next`);
  await notify([request.requester_id], `${code} (${vnd(request.amount_minor)}): ${label}${actorName ? ' (bởi ' + actorName + ')' : ''}`, `req:${request.id}:${request.status}:owner`);
}

// Đơn kèm nguồn gốc nếu do hệ thống tự tạo (bảng request_sources).
const SELECT_REQUEST =
  'SELECT r.*,s.source,s.reason AS auto_reason,s.subscription_id,s.due_on AS auto_due_on,s.period AS auto_period,s.category_id AS auto_category_id,' +
  'p.approver_level,p.need_chief,p.rule_min_minor' +
  ' FROM requests r LEFT JOIN request_sources s ON s.request_id=r.id LEFT JOIN request_policy p ON p.request_id=r.id';
// Tạo đơn mới kèm kế hoạch ký (lưu riêng để đổi quy tắc sau này không ảnh hưởng đơn cũ).
async function insertRequest(db, values, plan) {
  const row = await query(
    db,
    'INSERT INTO requests(requester_id,requester_name,requester_role,department_id,kind,content,amount_minor,currency,has_attachment,status,created_on,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,NOW())',
    [...values.slice(0, 9), firstStatus(plan), today()],
  );
  await query(db, 'INSERT INTO request_policy(request_id,approver_level,need_chief,rule_min_minor) VALUES(?,?,?,?)', [
    row.insertId, plan.approver_level, plan.need_chief, plan.rule_min_minor ?? 0,
  ]);
  return row;
}
async function loadRequest(db, id, lock = false) {
  const rows = await query(db, SELECT_REQUEST + ' WHERE r.id=?' + (lock ? ' FOR UPDATE' : ''), [id]);
  requireThat(rows.length, 'Không tìm thấy đề nghị', 404);
  return rows[0];
}
// Nhật ký xác thực: ai, lúc nào, IP, thiết bị, kèm ảnh màn hình nếu có.
async function logEvent(db, requestId, user, action, comment = '', client = {}, image = null) {
  const row = await query(
    db,
    'INSERT INTO request_events(request_id,actor_id,actor_name,actor_role,action,comment,ip,user_agent,device,has_screenshot,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,NOW())',
    [requestId, user.id, user.name || user.email, user.role, action, comment, client.ip || '', client.user_agent || '', client.device || '', image ? 1 : 0],
  );
  if (image) await query(db, 'INSERT INTO request_evidence(event_id,image) VALUES(?,?)', [row.insertId, image]);
}
// Khoản mục chi khi lập phiếu: đơn tự động dùng đúng khoản mục của chi phí định kỳ.
async function requestCategory(r) {
  return r.auto_category_id != null ? Number(r.auto_category_id) : categoryId(KINDS[r.kind].category);
}
async function categoryId(code) {
  const categories = await peer('ledger', 'GET', '/internal/categories');
  const found = categories.find((c) => c.code === code && c.active);
  requireThat(found, `Chưa có khoản mục ${code} trong Ledger`, 409);
  return found.id;
}
// Gợi ý cho người duyệt: ngân sách phòng còn bao nhiêu, cấp duyệt.
async function checks(pool, request) {
  const result = [];
  const budgets = await query(pool, 'SELECT * FROM budgets WHERE active=1 AND department_id=? AND start_on<=? AND end_on>=?', [
    request.department_id, request.created_on, request.created_on,
  ]);
  let mine = [];
  try {
    const wanted =
      request.auto_category_id != null
        ? Number(request.auto_category_id)
        : (await peer('ledger', 'GET', '/internal/categories')).find((c) => c.code === KINDS[request.kind]?.category)?.id;
    mine = budgets.filter((x) => x.category_id === wanted);
  } catch {
    mine = [];
  }
  if (!mine.length) result.push({ label: 'Ngân sách phòng', ok: null, detail: `Phòng chưa có ngân sách ${request.source === 'auto' ? 'cho khoản mục này' : KINDS[request.kind]?.label.toLowerCase() || ''} kỳ này` });
  else {
    try {
      for (const budget of await usage(mine)) {
        const enough = BigInt(budget.remaining_minor) >= BigInt(request.amount_minor);
        result.push({ label: 'Ngân sách phòng', ok: enough, detail: `${budget.name}: còn ${vnd(budget.remaining_minor)}` });
      }
    } catch {
      result.push({ label: 'Ngân sách phòng', ok: null, detail: 'Chưa đọc được số liệu từ Ledger' });
    }
  }
  if (request.approver_level)
    result.push({
      label: 'Cấp duyệt',
      ok: true,
      detail:
        `Theo quy tắc từ ${vnd(request.rule_min_minor || 0)}: ` +
        (LEVELS[request.approver_level] ? LEVELS[request.approver_level] + ' duyệt' : 'không cần người duyệt') +
        (Number(request.need_chief) ? ', kế toán trưởng ký' : ''),
    });
  return result;
}

async function budgetValues(body, user) {
  fields(
    body,
    ['name', 'department_id', 'category_id', 'currency', 'limit_amount', 'start_on', 'end_on', 'threshold'],
    ['name', 'department_id', 'category_id', 'limit_amount', 'start_on', 'end_on'],
  );
  const unit = currency(body.currency);
  const department = integer(body.department_id);
  const category = integer(body.category_id);
  const first = date(body.start_on),
    last = date(body.end_on);
  requireThat(first <= last, 'Khoảng thời gian không hợp lệ');
  const departments = await peer('identity', 'GET', '/departments');
  requireThat(
    departments.some((d) => d.id === department && d.active),
    'Phòng ban không tồn tại hoặc đã ngừng hoạt động',
  );
  const categories = await peer('ledger', 'GET', '/categories', user.token);
  requireThat(
    categories.some((c) => c.id === category && c.kind === 'expense' && c.active),
    'Khoản mục chi không tồn tại hoặc đã ngừng dùng',
  );
  return [
    text(body.name),
    department,
    category,
    unit,
    money(body.limit_amount, unit),
    first,
    last,
    integer(body.threshold ?? 80, 1, 100),
  ];
}
async function visibleBudgets(pool, user, departmentId) {
  if (FINANCE_ROLES.includes(user.role)) {
    return departmentId
      ? query(pool, 'SELECT * FROM budgets WHERE department_id=? ORDER BY start_on DESC,id', [departmentId])
      : query(pool, 'SELECT * FROM budgets ORDER BY start_on DESC,id');
  }
  requireThat(user.department_id != null, 'Tài khoản chưa thuộc phòng ban', 403);
  return query(pool, 'SELECT * FROM budgets WHERE department_id=? ORDER BY start_on DESC,id', [user.department_id]);
}
async function evaluate(pool, departmentId) {
  const budgets = await usage(
    await query(pool, 'SELECT * FROM budgets WHERE department_id=? AND active=1', [departmentId]),
  );
  for (const budget of budgets) {
    const thresholds = [...new Set([budget.threshold, 100])].sort((a, b) => a - b);
    for (const threshold of thresholds) {
      if (BigInt(budget.spent_minor) * 100n < BigInt(budget.limit_minor) * BigInt(threshold)) continue;
      const existing = await query(pool, 'SELECT id FROM alerts WHERE budget_id=? AND threshold=?', [
        budget.id,
        threshold,
      ]);
      if (existing.length) continue;
      const people = [...(await contacts('manager', departmentId)), ...(await contacts('accountant'))];
      await notify(
        people.map((p) => p.id),
        `Ngân sách ${budget.name} đã dùng ${budget.used_percent}% (ngưỡng ${threshold}%)`,
        `budget:${budget.id}:${threshold}`,
      );
      await query(pool, 'INSERT IGNORE INTO alerts(budget_id,threshold) VALUES(?,?)', [budget.id, threshold]);
    }
  }
  return budgets;
}

async function listRequests(pool, user, scope) {
  const base = SELECT_REQUEST;
  if (scope === 'mine') return query(pool, base + ' WHERE requester_id=? ORDER BY id DESC', [user.id]);
  if (scope === 'approve') {
    // Sếp: các đơn đang chờ mình duyệt.
    let rows = [];
    if (user.role === 'manager') rows = await query(pool, base + " WHERE status='pending_manager' AND department_id=? ORDER BY id", [user.department_id]);
    else if (user.role === 'chief') rows = await query(pool, base + " WHERE status='pending_chief' ORDER BY id");
    else if (user.role === 'director' || user.role === 'admin') rows = await query(pool, base + " WHERE status IN ('pending_manager','pending_director','pending_chief') ORDER BY status='pending_director' DESC, id");
    return rows.filter((r) => canApprove(r, user));
  }
  if (scope === 'pay') {
    // Kế toán: đơn đã duyệt chờ chi và đơn đã chi chờ quyết toán.
    allow(user, ['accountant', 'admin'], 'Chỉ kế toán xem danh sách chi tiền');
    return query(pool, base + " WHERE status IN ('approved','paid') ORDER BY status='approved' DESC, id");
  }
  requireThat(scope === 'all', 'Phạm vi không hợp lệ (mine, approve, pay, all)');
  if (FINANCE_ROLES.includes(user.role)) return query(pool, base + ' ORDER BY id DESC LIMIT 500');
  if (user.role === 'manager') return query(pool, base + ' WHERE department_id=? ORDER BY id DESC LIMIT 500', [user.department_id]);
  return query(pool, base + ' WHERE requester_id=? ORDER BY id DESC', [user.id]);
}
const withLabel = (r) => ({
  ...r,
  auto: r.source === 'auto',
  status_label: STATUS[r.status],
  kind_label: r.source === 'auto' ? 'Chi phí định kỳ' : KINDS[r.kind]?.label || r.kind,
});

// Recurring gọi khi một khoản chi định kỳ sắp đến hạn: tạo đơn đi qua đúng luồng duyệt như đơn nhân viên gửi.
// source_key cố định theo khoản và kỳ, nên gọi lại (mạng lỗi, chạy lại) chỉ trả đơn đã có.
export function autoValues(body) {
  fields(
    body,
    ['source_key', 'subscription_id', 'due_on', 'name', 'amount', 'department_id', 'category_id', 'period', 'reason'],
    ['source_key', 'subscription_id', 'due_on', 'name', 'amount', 'department_id', 'reason'],
  );
  const key = text(body.source_key, 80);
  const due = date(body.due_on);
  const amount = money(body.amount, 'VND');
  requireThat(amount > 0, 'Số tiền phải lớn hơn 0');
  return {
    key,
    subscription: integer(body.subscription_id),
    due,
    name: text(body.name, 120),
    amount,
    department: integer(body.department_id),
    category: body.category_id == null ? null : integer(body.category_id),
    period: ['weekly', 'monthly', 'yearly'].includes(body.period) ? body.period : null,
    reason: text(body.reason, 500),
  };
}
async function createAuto(pool, body) {
  const v = autoValues(body);
  const existing = await query(pool, 'SELECT request_id FROM request_sources WHERE source_key=?', [v.key]);
  if (existing.length) return { status: 200, data: withLabel(await loadRequest(pool, existing[0].request_id)) };
  const created = await transaction(pool, async (db) => {
    const content = `${v.name} - kỳ ${v.due.split('-').reverse().join('/')}`.slice(0, 300);
    const plan = planFor(await loadRules(db), SYSTEM_USER.role, v.amount);
    const row = await insertRequest(db, [SYSTEM_USER.id, SYSTEM_USER.name, SYSTEM_USER.role, v.department, 'other', content, v.amount, 'VND', 0], plan);
    await query(
      db,
      'INSERT INTO request_sources(request_id,source_key,source,subscription_id,due_on,period,category_id,reason) VALUES(?,?,?,?,?,?,?,?)',
      [row.insertId, v.key, 'auto', v.subscription, v.due, v.period, v.category, v.reason],
    );
    await logEvent(db, row.insertId, SYSTEM_USER, 'submit', 'Tự tạo từ chi phí định kỳ');
    return loadRequest(db, row.insertId);
  });
  await announce(created);
  return { status: 201, data: withLabel(created) };
}

export async function handler({ route, method, body, user, pool, url, client = {} }) {
  if (route === '/policy' && method === 'GET')
    return { ...POLICY, rules: await loadRules(pool), levels: LEVELS, statuses: STATUS, kinds: Object.fromEntries(Object.entries(KINDS).map(([k, v]) => [k, v.label])) };

  // ---- Quy tắc duyệt theo mức tiền (chỉ admin sửa) ----
  if (route === '/approval-rules' && method === 'GET') return loadRules(pool);
  if (route === '/approval-rules' && method === 'POST') {
    allow(user, ['admin'], 'Chỉ admin sửa quy tắc duyệt');
    const row = await query(pool, 'INSERT INTO approval_rules(min_amount_minor,approver_level,need_chief) VALUES(?,?,?)', ruleValues(body));
    return { status: 201, data: { id: row.insertId } };
  }
  let ruleMatch = /^\/approval-rules\/([1-9]\d*)$/.exec(route);
  if (ruleMatch && ['PUT', 'DELETE'].includes(method)) {
    allow(user, ['admin'], 'Chỉ admin sửa quy tắc duyệt');
    const id = integer(Number(ruleMatch[1]));
    const row =
      method === 'PUT'
        ? await query(pool, 'UPDATE approval_rules SET min_amount_minor=?,approver_level=?,need_chief=? WHERE id=?', [...ruleValues(body), id])
        : await query(pool, 'DELETE FROM approval_rules WHERE id=?', [id]);
    requireThat(row.affectedRows, 'Không tìm thấy quy tắc', 404);
    return { id, rules: await loadRules(pool) };
  }

  // ---- Ngân sách phòng ban ----
  if (route === '/budgets' && method === 'POST') {
    allow(user, FINANCE_ROLES, 'Chỉ kế toán, giám đốc hoặc admin lập ngân sách');
    const values = await budgetValues(body, user);
    const row = await query(
      pool,
      'INSERT INTO budgets(name,department_id,category_id,currency,limit_minor,start_on,end_on,threshold,created_by) VALUES(?,?,?,?,?,?,?,?,?)',
      [...values, user.id],
    );
    return { status: 201, data: { id: row.insertId } };
  }
  if (route === '/budgets' && method === 'GET') {
    const dept = url.searchParams.get('department_id');
    return usage(await visibleBudgets(pool, user, dept ? integer(Number(dept)) : null));
  }
  if (route === '/budgets/evaluate' && method === 'POST') {
    allow(user, FINANCE_ROLES);
    const departments = await query(pool, 'SELECT DISTINCT department_id FROM budgets WHERE active=1');
    const result = [];
    for (const d of departments) result.push(...(await evaluate(pool, d.department_id)));
    return result;
  }
  let match = /^\/internal\/evaluate\/([1-9]\d*)$/.exec(route);
  if (match && method === 'POST') return evaluate(pool, integer(Number(match[1])));
  match = /^\/budgets\/([1-9]\d*)$/.exec(route);
  if (match && ['PUT', 'DELETE'].includes(method)) {
    allow(user, FINANCE_ROLES, 'Chỉ kế toán, giám đốc hoặc admin sửa ngân sách');
    const id = integer(Number(match[1]));
    const values = method === 'PUT' ? await budgetValues(body, user) : null;
    return transaction(pool, async (db) => {
      const found = await query(db, 'SELECT * FROM budgets WHERE id=? FOR UPDATE', [id]);
      requireThat(found.length, 'Không tìm thấy ngân sách', 404);
      const old = found[0];
      if (method === 'DELETE') {
        await query(db, 'UPDATE budgets SET active=0 WHERE id=?', [id]);
        return { id, active: false };
      }
      requireThat(
        old.department_id === values[1] &&
          old.category_id === values[2] &&
          old.currency === values[3] &&
          old.start_on === values[5] &&
          old.end_on === values[6],
        'Tạo ngân sách mới nếu đổi phòng ban, khoản mục hoặc kỳ',
      );
      await query(db, 'UPDATE budgets SET name=?,limit_minor=?,threshold=? WHERE id=?', [
        values[0],
        values[4],
        values[7],
        id,
      ]);
      return { id };
    });
  }

  // ---- Đề nghị kinh phí ----
  if (route === '/internal/requests/auto' && method === 'POST') return createAuto(pool, body);
  if (route === '/requests' && method === 'POST') {
    requireThat(user.department_id != null, 'Tài khoản chưa thuộc phòng ban nào, liên hệ admin', 403);
    const v = requestValues(body);
    const image = evidence(body.evidence);
    await verifyPassword(user, body.password);
    const created = await transaction(pool, async (db) => {
      const plan = planFor(await loadRules(db), user.role, v.amount);
      const row = await insertRequest(db, [user.id, user.name || user.email, user.role, user.department_id, v.kind, v.content, v.amount, 'VND', v.attachment ? 1 : 0], plan);
      if (v.attachment) await query(db, 'INSERT INTO request_attachments(request_id,name,file) VALUES(?,?,?)', [row.insertId, v.attachment.name, v.attachment.data]);
      await logEvent(db, row.insertId, user, 'submit', '', client, image);
      return loadRequest(db, row.insertId);
    });
    await announce(created);
    return { status: 201, data: withLabel(created) };
  }
  if (route === '/requests' && method === 'GET') {
    return (await listRequests(pool, user, url.searchParams.get('scope') || 'mine')).map(withLabel);
  }
  match = /^\/requests\/([1-9]\d*)$/.exec(route);
  if (match && method === 'GET') {
    const request = await loadRequest(pool, integer(Number(match[1])));
    requireThat(canView(request, user), 'Không có quyền xem đề nghị này', 403);
    const events = await query(pool, 'SELECT * FROM request_events WHERE request_id=? ORDER BY id', [request.id]);
    const approver = user.role !== 'employee' && request.requester_id !== user.id;
    // Đơn tự động: kèm các kỳ trước của cùng khoản để người duyệt so sánh.
    const previous =
      request.subscription_id == null
        ? []
        : await query(
            pool,
            'SELECT r.id,r.status,r.amount_minor,r.actual_minor,s.due_on FROM request_sources s JOIN requests r ON r.id=s.request_id WHERE s.subscription_id=? AND r.id<>? ORDER BY s.due_on DESC LIMIT 6',
            [request.subscription_id, request.id],
          );
    return {
      status: 200,
      data: {
        ...withLabel(request),
        can_approve: canApprove(request, user),
        can_cancel: canCancel(request, user),
        events,
        previous: previous.map(withLabel),
        checks: approver ? await checks(pool, request) : [],
      },
    };
  }
  match = /^\/requests\/([1-9]\d*)\/attachment$/.exec(route);
  if (match && method === 'GET') {
    const request = await loadRequest(pool, integer(Number(match[1])));
    requireThat(canView(request, user), 'Không có quyền xem chứng từ này', 403);
    const rows = await query(pool, 'SELECT name,file FROM request_attachments WHERE request_id=?', [request.id]);
    requireThat(rows.length, 'Đề nghị không có tệp đính kèm', 404);
    return { status: 200, data: rows[0] };
  }
  match = /^\/request-events\/([1-9]\d*)\/screenshot$/.exec(route);
  if (match && method === 'GET') {
    const rows = await query(pool, 'SELECT e.*,v.image FROM request_events e LEFT JOIN request_evidence v ON v.event_id=e.id WHERE e.id=?', [integer(Number(match[1]))]);
    requireThat(rows.length, 'Không tìm thấy nhật ký', 404);
    requireThat(FINANCE_ROLES.includes(user.role) || rows[0].actor_id === user.id, 'Chỉ kế toán, giám đốc, admin hoặc chính người thao tác xem được ảnh xác thực', 403);
    return { status: 200, data: rows[0] };
  }
  match = /^\/requests\/([1-9]\d*)\/(approve|reject|cancel|pay|settle)$/.exec(route);
  if (match && method === 'POST') {
    const id = integer(Number(match[1])),
      action = match[2];
    const allowed = { approve: ['comment'], reject: ['comment'], cancel: ['comment'], pay: ['fund_id'], settle: ['actual_amount', 'note'] }[action];
    const required = { reject: ['comment'], pay: ['fund_id'], settle: ['actual_amount'] }[action] || [];
    fields(body, [...allowed, 'password', 'evidence'], [...required, 'password']);
    const image = evidence(body.evidence);
    await verifyPassword(user, body.password);
    const log = (db, act, comment) => logEvent(db, id, user, act, comment, client, image);
    const request = await transaction(pool, async (db) => {
      const r = await loadRequest(db, id, true);
      if (action === 'approve' || action === 'reject') {
        requireThat(canApprove(r, user), 'Bạn không phải người duyệt ở bước này', 403);
        const comment = body.comment ? text(body.comment, 500) : '';
        if (action === 'reject') {
          requireThat(comment.length >= 5, 'Cần ghi lý do từ chối (ít nhất 5 ký tự)');
          await query(db, "UPDATE requests SET status='rejected',updated_at=NOW() WHERE id=?", [id]);
        } else {
          await query(db, 'UPDATE requests SET status=?,updated_at=NOW() WHERE id=?', [nextStatus(r), id]);
        }
        await log(db, action, comment);
      } else if (action === 'cancel') {
        requireThat(canCancel({ ...r, status: 'pending_manager' }, user), 'Chỉ người gửi (hoặc kế toán với đơn tự động) được hủy đề nghị', 403);
        requireThat(canCancel(r, user), 'Đề nghị đã chi hoặc đã kết thúc, không thể hủy', 409);
        requireThat(comment(body).length >= 5 || r.source !== 'auto', 'Ghi lý do hủy đơn tự động (ít nhất 5 ký tự)');
        await query(db, "UPDATE requests SET status='cancelled',updated_at=NOW() WHERE id=?", [id]);
        await log(db, 'cancel', comment(body));
      } else if (action === 'pay') {
        allow(user, ['accountant', 'admin'], 'Chỉ kế toán được chi tiền');
        requireThat(r.status === 'approved', 'Đề nghị chưa được duyệt đầy đủ', 409);
        const fund = integer(body.fund_id);
        // Idempotency-Key cố định theo đơn: gọi lại do lỗi mạng cũng không chi tiền hai lần.
        const result = await peer(
          'ledger',
          'POST',
          '/transactions',
          user.token,
          {
            fund_id: fund,
            category_id: await requestCategory(r),
            department_id: r.department_id,
            kind: 'expense',
            amount: String(r.amount_minor),
            occurred_on: today(),
            note: `Chi đề nghị DN-${id}: ${r.requester_name} - ${r.content}`.slice(0, 300),
            reference: `DN-${id}`,
          },
          `req-${id}-pay`,
        );
        await query(db, "UPDATE requests SET status='paid',fund_id=?,pay_tx_id=?,updated_at=NOW() WHERE id=?", [fund, result.id, id]);
        await log(db, 'pay', `Phiếu chi #${result.id}`);
      } else {
        allow(user, ['accountant', 'admin'], 'Chỉ kế toán quyết toán');
        requireThat(r.status === 'paid', 'Đề nghị chưa được chi tiền', 409);
        const actual = money(body.actual_amount, 'VND');
        const note = body.note ? text(body.note, 300) : '';
        // Điều chỉnh phiếu chi về số thực chi theo chứng từ: chênh lệch tự vào/ra quỹ.
        const result = await peer(
          'ledger',
          'POST',
          `/transactions/${r.pay_tx_id}/adjust`,
          user.token,
          {
            fund_id: r.fund_id,
            category_id: await requestCategory(r),
            department_id: r.department_id,
            kind: 'expense',
            amount: String(actual),
            occurred_on: today(),
            note: `Quyết toán DN-${id}${note ? ': ' + note : ''}`.slice(0, 300),
            reference: `DN-${id}`,
          },
          `req-${id}-settle`,
        );
        const diff = BigInt(r.amount_minor) - BigInt(actual);
        await query(db, "UPDATE requests SET status='settled',actual_minor=?,settle_tx_id=?,updated_at=NOW() WHERE id=?", [actual, result.replacement.id, id]);
        await log(db, 'settle', [diff > 0n ? `Hoàn lại quỹ ${vnd(diff)}` : diff < 0n ? `Chi bổ sung ${vnd(-diff)}` : 'Thực chi bằng số đã chi', note].filter(Boolean).join('. '));
      }
      return loadRequest(db, id);
    });
    await announce(request, user.name || user.email);
    // Bọc trong data vì bản ghi có cột "status" trùng tên với mã HTTP của khung phản hồi.
    return { status: 200, data: withLabel(request) };
  }
}

if (process.argv.includes('--self-test')) {
  const assert = (await import('node:assert/strict')).default;
  const ok = requestValues({ kind: 'purchase', content: 'Mua máy in phòng KD', amount: '4500000', password: 'x' });
  assert.equal(ok.amount, 4500000);
  assert.throws(() => requestValues({ kind: 'xyz', content: 'Mua máy in', amount: '1', password: 'x' }));
  assert.throws(() => requestValues({ kind: 'other', content: 'abc', amount: '1', password: 'x' }));
  assert.throws(() => requestValues({ kind: 'other', content: 'Mua máy in', amount: '1', password: 'x', bogus: 1 }));
  assert.throws(() => requestValues({ kind: 'other', content: 'Mua máy in', amount: '1', password: 'x', attachment: 'data:text/html;base64,AAAA' }));
  assert.equal(firstStatus(planFor(DEFAULT_RULES, 'employee', 1)), 'pending_manager');
  assert.equal(firstStatus(planFor(DEFAULT_RULES, 'employee', 25000000)), 'pending_director');
  assert.equal(firstStatus(planFor(DEFAULT_RULES, 'manager', 1)), 'pending_director');
  assert.equal(firstStatus(planFor(DEFAULT_RULES, 'director', 1)), 'approved');
  assert.equal(firstStatus(planFor(DEFAULT_RULES, 'director', 60000000)), 'pending_chief');
  assert.deepEqual(planFor(DEFAULT_RULES, 'employee', 50000000), { approver_level: 'director', need_chief: 1, rule_min_minor: 50000000 });
  assert.equal(nextStatus({ status: 'pending_manager', need_chief: 0 }), 'approved');
  assert.equal(nextStatus({ status: 'pending_director', need_chief: 1 }), 'pending_chief');
  assert.equal(nextStatus({ status: 'pending_chief', need_chief: 1 }), 'approved');
  assert.equal(canApprove({ status: 'pending_chief', requester_id: 1 }, { id: 7, role: 'chief' }), true);
  assert.equal(canApprove({ status: 'pending_chief', requester_id: 1 }, { id: 7, role: 'accountant' }), false);
  assert.equal(ruleFor([{ min_amount_minor: '0', approver_level: 'manager', need_chief: 0 }, { min_amount_minor: '10000000', approver_level: 'director', need_chief: 1 }], 10000000).need_chief, 1);
  assert.throws(() => ruleValues({ min_amount: '100', approver: 'boss' }));
  assert.equal(canApprove({ status: 'pending_manager', department_id: 2, requester_id: 1 }, { id: 5, role: 'manager', department_id: 3 }), false);
  assert.equal(canApprove({ status: 'pending_director', department_id: 2, requester_id: 1 }, { id: 5, role: 'manager', department_id: 2 }), false);
  assert.equal(firstStatus(planFor(DEFAULT_RULES, 'system', 5000000)), 'pending_manager');
  const auto = { status: 'pending_manager', requester_id: 0, department_id: 2 };
  assert.equal(canCancel(auto, { id: 9, role: 'accountant' }), true);
  assert.equal(canCancel(auto, { id: 9, role: 'employee' }), false);
  assert.equal(canApprove(auto, { id: 5, role: 'manager', department_id: 2 }), true);
  const a = autoValues({ source_key: 'sub:1:2027-01-05', subscription_id: 1, due_on: '2027-01-05', name: 'Thuê VP', amount: '35000000', department_id: 2, reason: 'Định kỳ' });
  assert.equal(a.amount, 35000000);
  assert.throws(() => autoValues({ source_key: 'x', subscription_id: 1, due_on: '2027-02-30', name: 'a', amount: '1', department_id: 2, reason: 'r' }));
  console.log('PASS: đơn xin kinh phí, luồng duyệt, đơn tự động');
} else {
  await start('planning', handler);
}
