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
import { pathToFileURL } from 'node:url';
import { usage } from './usage.js';
import {
  REQUEST_TYPES, MAX_ITEMS, MAX_FILES, otpMin, itemsOf, filesOf, payeeOf, typeOf, saveExtras, loadExtras, settleLines,
  advances, extraChecks, budgetChangeRoutes, forecastData,
} from './extras.js';
import { aiEnabled, readInvoice, allowRead } from './invoice.js';

export const POLICY = { currency: 'VND' };
// Đơn đứng ở một bước quá số ngày này thì coi là quá hạn: nhắc lại người cần xử lý, giám đốc thấy để duyệt thay.
const envDays = (name, fallback) => {
  const value = Number(process.env[name] ?? fallback);
  return Number.isInteger(value) && value > 0 && value <= 60 ? value : fallback;
};
POLICY.stale_days = envDays('REQUEST_STALE_DAYS', 2);
POLICY.settle_days = envDays('REQUEST_SETTLE_DAYS', 7);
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
  fields(
    body,
    ['kind', 'content', 'amount', 'currency', 'attachment', 'attachment_name', 'attachments', 'items', 'payee', 'type', 'password', 'evidence'],
    ['kind', 'content', 'password'],
  );
  // Đơn công tác nước ngoài có thể nhập bằng USD; máy chủ tự quy ra VND theo tỷ giá của FX.
  const unit = body.currency ?? 'VND';
  requireThat(REQUEST_CURRENCIES.includes(unit), 'Chỉ nhận đơn bằng VND hoặc USD');
  requireThat(Object.hasOwn(KINDS, body.kind), 'Loại đề nghị không hợp lệ (travel, purchase, entertain, other)');
  const content = text(body.content, 300);
  requireThat(content.length >= 5, 'Nội dung cần ghi rõ (ít nhất 5 ký tự)');
  // Sổ sách công ty chỉ dùng VND; số USD (đơn vị cent) chỉ để quy đổi, không đi vào Ledger.
  // Đơn nhiều dòng: tổng tiền bằng tổng các dòng (chỉ VND); nhập kèm amount thì phải khớp.
  const items = itemsOf(body.items);
  requireThat(!items || unit === 'VND', 'Đơn nhiều dòng chỉ nhập bằng VND');
  requireThat(items || (body.amount !== undefined && body.amount !== null && body.amount !== ''), 'Nhập số tiền hoặc các dòng chi tiết');
  let amount;
  if (items) {
    amount = items.reduce((sum, item) => sum + item.amount, 0);
    requireThat(Number.isSafeInteger(amount), 'Tổng tiền quá lớn');
    requireThat(body.amount == null || body.amount === '' || money(body.amount, 'VND') === amount, 'Số tiền không khớp tổng các dòng');
  } else if (unit === 'USD') {
    const m = /^(0|[1-9]\d{0,8})(?:\.(\d{1,2}))?$/.exec(String(body.amount).trim());
    requireThat(m, 'Số tiền USD không hợp lệ (ví dụ 1200 hoặc 1200.50)');
    amount = Number(m[1]) * 100 + Number((m[2] || '').padEnd(2, '0'));
  } else amount = money(body.amount, 'VND');
  requireThat(amount > 0, 'Số tiền phải lớn hơn 0');
  const files = filesOf(body);
  const type = typeOf(body.type);
  // Thanh toán hoàn chi: nhân viên đã tự chi, phải có hóa đơn/chứng từ để kế toán chi trả một lần là xong.
  requireThat(type === 'advance' || files.length, 'Đơn thanh toán hoàn chi cần kèm hóa đơn/chứng từ');
  return { kind: body.kind, content, amount, currency: unit, files, items, payee: payeeOf(body.payee), type };
}
export const REQUEST_CURRENCIES = ['VND', 'USD'];
// Số tiền ngoại tệ (đơn vị nhỏ nhất, 2 số lẻ) thành chuỗi thập phân để gửi FX.
export const decimalOf = (minor) => `${Math.floor(minor / 100)}.${String(minor % 100).padStart(2, '0')}`;
// Hỏi FX tỷ giá ngày hôm nay; FX chưa có tỷ giá thì báo rõ để admin nhập.
async function toVnd(user, currencyCode, minor) {
  let quote;
  try {
    quote = await peer('fx', 'POST', '/convert', user.token, { base: currencyCode, quote: 'VND', amount: decimalOf(minor), as_of: today() });
  } catch (error) {
    requireThat(false, `Chưa quy đổi được ${currencyCode} sang VND: ${error.message || 'FX tạm ngừng'}`, error.status === 404 ? 409 : 503);
  }
  const vndMinor = Number(String(quote.converted_amount).split('.')[0]);
  requireThat(Number.isSafeInteger(vndMinor) && vndMinor > 0, 'Tỷ giá trả về không hợp lệ');
  return { amount_minor: vndMinor, rate: String(quote.rate), effective_on: String(quote.effective_on).slice(0, 10) };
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
  if (isRequester(request, user)) return false;
  if (request.status === 'pending_manager')
    return (user.role === 'manager' && user.department_id === request.department_id) || user.role === 'director' || user.role === 'admin';
  if (request.status === 'pending_director') return user.role === 'director' || user.role === 'admin';
  if (request.status === 'pending_chief') return user.role === 'chief' || user.role === 'admin';
  return false;
}
// Tách nhiệm vụ: người gửi đơn không tự duyệt, tự chi hay tự quyết toán đơn của mình (đơn hệ thống có id 0).
export const isRequester = (request, user) => Boolean(user.id) && Number(request.requester_id) === Number(user.id);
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
// Khoản chi lớn (requireOtp) cần thêm mã 6 số từ ứng dụng xác thực.
export async function verifyPassword(user, password, otp = undefined, requireOtp = false) {
  requireThat(typeof password === 'string' && password.length > 0 && password.length <= 128, 'Nhập mật khẩu để xác thực thao tác');
  requireThat(otp == null || (typeof otp === 'string' && /^\d{6}$/.test(otp)), 'Mã xác thực gồm 6 chữ số');
  try {
    await peer('identity', 'POST', '/internal/verify-password', undefined, {
      user_id: user.id,
      password,
      ...(requireOtp ? { require_otp: true, otp: otp ?? null } : {}),
    });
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
// Như contacts nhưng trả null khi Identity lỗi (để không tự chuyển cấp duyệt vì lỗi mạng).
async function contactsStrict(role, departmentId) {
  try {
    return await peer('identity', 'GET', `/internal/users?role=${role}${departmentId == null ? '' : `&department_id=${departmentId}`}`);
  } catch {
    return null;
  }
}
// Phòng chưa có trưởng phòng thì đơn cấp trưởng phòng chuyển thẳng giám đốc, tránh đơn bị treo.
async function routePlan(plan, departmentId) {
  if (plan.approver_level !== 'manager') return { plan, note: '' };
  const managers = await contactsStrict('manager', departmentId);
  if (managers && managers.length === 0)
    return { plan: { ...plan, approver_level: 'director' }, note: 'Phòng chưa có trưởng phòng: chuyển giám đốc duyệt' };
  return { plan, note: '' };
}
// Ai đang phải xử lý đơn (để người gửi và người duyệt nhìn là biết đang chờ ai).
async function waitingOn(request, cache = new Map()) {
  const look = async (role, dept) => {
    const key = role + ':' + (dept ?? '');
    if (!cache.has(key)) cache.set(key, contacts(role, dept));
    return (await cache.get(key)).filter((u) => u.id !== request.requester_id).map((u) => u.name);
  };
  if (request.status === 'pending_manager') return { role: 'Trưởng phòng', names: await look('manager', request.department_id) };
  if (request.status === 'pending_director') return { role: 'Giám đốc', names: await look('director') };
  if (request.status === 'pending_chief') return { role: 'Kế toán trưởng', names: await look('chief') };
  if (request.status === 'approved') return { role: 'Kế toán', names: request.assignee_name ? [request.assignee_name] : await look('accountant') };
  if (request.status === 'paid') return { role: 'Người đề nghị nộp chứng từ, kế toán quyết toán', names: request.assignee_name ? [request.assignee_name] : [] };
  return null;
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
  'p.approver_level,p.need_chief,p.rule_min_minor,a.user_id AS assignee_id,a.user_name AS assignee_name,a.claimed_at,' +
  'f.currency AS fx_currency,f.amount_minor AS fx_amount_minor,f.rate AS fx_rate,f.effective_on AS fx_effective_on,' +
  "COALESCE(t.type,'advance') AS request_type,py.bank_bin AS payee_bin,py.account_no AS payee_account,py.account_name AS payee_name" +
  ' FROM requests r LEFT JOIN request_types t ON t.request_id=r.id LEFT JOIN request_payees py ON py.request_id=r.id LEFT JOIN request_sources s ON s.request_id=r.id LEFT JOIN request_policy p ON p.request_id=r.id' +
  ' LEFT JOIN request_assignments a ON a.request_id=r.id LEFT JOIN request_fx f ON f.request_id=r.id';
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
      // Trừ cả các đơn cùng phòng, cùng khoản mục đã gửi/duyệt nhưng chưa chi (nhiều người duyệt cùng lúc không vượt ngân sách).
      const wantedId = mine[0].category_id;
      const codeToId = new Map((await peer('ledger', 'GET', '/internal/categories')).map((c) => [c.code, c.id]));
      const open = await query(
        pool,
        SELECT_REQUEST + " WHERE r.department_id=? AND r.id<>? AND r.status IN ('pending_manager','pending_director','pending_chief','approved')",
        [request.department_id, request.id],
      );
      const committed = open
        .filter((o) => (o.auto_category_id != null ? Number(o.auto_category_id) : codeToId.get(KINDS[o.kind]?.category)) === wantedId)
        .reduce((sum, o) => sum + BigInt(o.amount_minor), 0n);
      for (const budget of await usage(mine)) {
        const left = BigInt(budget.remaining_minor) - committed;
        const enough = left >= BigInt(request.amount_minor);
        result.push({
          label: 'Ngân sách phòng',
          ok: enough,
          detail: `${budget.name}: còn ${vnd(budget.remaining_minor)}` + (committed ? `, trừ ${vnd(committed)} đơn khác đang chờ chi còn ${vnd(left)}` : ''),
        });
      }
    } catch {
      result.push({ label: 'Ngân sách phòng', ok: null, detail: 'Chưa đọc được số liệu từ Ledger' });
    }
  }
  // Đơn trùng: cùng người gửi, cùng số tiền hoặc cùng nội dung trong 30 ngày.
  if (request.requester_id) {
    const same = await query(
      pool,
      "SELECT id,created_on,amount_minor,status FROM requests WHERE requester_id=? AND id<>? AND status NOT IN ('rejected','cancelled') AND created_on>=DATE_SUB(?, INTERVAL 30 DAY) AND (amount_minor=? OR content=?) ORDER BY id DESC LIMIT 3",
      [request.requester_id, request.id, request.created_on, request.amount_minor, request.content],
    );
    if (same.length)
      result.push({
        label: 'Đơn tương tự',
        ok: false,
        detail: 'Có đơn giống trong 30 ngày: ' + same.map((x) => `DN-${x.id} (${vnd(x.amount_minor)}, ${STATUS[x.status]})`).join('; '),
      });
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
  result.push(...(await extraChecks(pool, request)));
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
  if (scope === 'mine') return query(pool, base + ' WHERE r.requester_id=? ORDER BY r.id DESC', [user.id]);
  if (scope === 'approve') {
    // Hàng chờ của người duyệt, đơn chờ lâu nhất lên đầu.
    // Giám đốc thấy thêm đơn quá hạn ở trưởng phòng để duyệt thay (tránh đơn treo khi trưởng phòng vắng).
    let rows = [];
    if (user.role === 'manager') rows = await query(pool, base + " WHERE r.status='pending_manager' AND r.department_id=? ORDER BY r.updated_at", [user.department_id]);
    else if (user.role === 'chief') rows = await query(pool, base + " WHERE r.status='pending_chief' ORDER BY r.updated_at");
    else if (user.role === 'director')
      rows = await query(
        pool,
        base + " WHERE r.status='pending_director' OR (r.status='pending_manager' AND r.updated_at < NOW() - INTERVAL ? DAY) ORDER BY r.status='pending_director' DESC, r.updated_at",
        [POLICY.stale_days],
      );
    else if (user.role === 'admin') rows = await query(pool, base + " WHERE r.status IN ('pending_manager','pending_director','pending_chief') ORDER BY r.updated_at");
    return rows.filter((r) => canApprove(r, user));
  }
  if (scope === 'pay') {
    // Kế toán: đơn đã duyệt chờ chi và đơn đã chi chờ quyết toán, cũ nhất lên đầu, kèm người đang nhận xử lý.
    allow(user, ['accountant', 'admin'], 'Chỉ kế toán xem danh sách chi tiền');
    return query(pool, base + " WHERE r.status IN ('approved','paid') ORDER BY r.status='approved' DESC, r.updated_at");
  }
  requireThat(scope === 'all', 'Phạm vi không hợp lệ (mine, approve, pay, all)');
  if (FINANCE_ROLES.includes(user.role)) return query(pool, base + ' ORDER BY r.id DESC LIMIT 500');
  if (user.role === 'manager') return query(pool, base + ' WHERE r.department_id=? ORDER BY r.id DESC LIMIT 500', [user.department_id]);
  return query(pool, base + ' WHERE r.requester_id=? ORDER BY r.id DESC', [user.id]);
}
// Tra cứu toàn bộ đơn có lọc và phân trang ở máy chủ (dùng khi có nhiều nhân viên, nhiều đơn).
function searchWhere(user, params) {
  const where = [],
    args = [];
  if (FINANCE_ROLES.includes(user.role)) {
    /* xem tất cả */
  } else if (user.role === 'manager') {
    where.push('r.department_id=?');
    args.push(user.department_id);
  } else {
    where.push('r.requester_id=?');
    args.push(user.id);
  }
  const dept = params.get('department_id');
  if (dept) {
    where.push('r.department_id=?');
    args.push(integer(Number(dept)));
  }
  const status = params.get('status');
  if (status) {
    const list = status.split(',').filter((x) => Object.hasOwn(STATUS, x));
    requireThat(list.length, 'Trạng thái không hợp lệ');
    where.push(`r.status IN (${list.map(() => '?').join(',')})`);
    args.push(...list);
  }
  const q = (params.get('q') || '').trim().slice(0, 100);
  if (q) {
    const code = /^(?:dn-?)?(\d{1,9})$/i.exec(q);
    if (code) {
      where.push('r.id=?');
      args.push(Number(code[1]));
    } else {
      where.push('(r.content LIKE ? OR r.requester_name LIKE ?)');
      args.push(`%${q}%`, `%${q}%`);
    }
  }
  // Lọc theo ngày tạo đơn và ngày chi tiền (dùng cho tra cứu và xuất Excel).
  for (const [key, op] of [['from', '>='], ['to', '<=']]) {
    const v = params.get(key);
    if (v) {
      where.push(`r.created_on${op}?`);
      args.push(date(v));
    }
  }
  const paidFrom = params.get('paid_from'),
    paidTo = params.get('paid_to');
  if (paidFrom || paidTo) {
    where.push(
      "EXISTS(SELECT 1 FROM request_events pe WHERE pe.request_id=r.id AND pe.action='pay' AND pe.created_at>=? AND pe.created_at<DATE_ADD(?, INTERVAL 1 DAY))",
    );
    args.push(date(paidFrom || '2000-01-01'), date(paidTo || '2999-12-31'));
  }
  return { where, args };
}
async function searchRequests(pool, user, params) {
  const { where, args } = searchWhere(user, params);
  // Số nguyên trong giới hạn an toàn: số quá lớn (vd. 1e20) thành "1e+21" làm hỏng câu SQL.
  const size = Math.min(100, Math.max(1, Math.trunc(Number(params.get('size'))) || 20));
  const page = Math.min(1000000, Math.max(1, Math.trunc(Number(params.get('page'))) || 1));
  const sql = where.length ? ' WHERE ' + where.join(' AND ') : '';
  const total = Number((await query(pool, 'SELECT COUNT(*) AS n FROM requests r' + sql, args))[0].n);
  const items = await query(pool, SELECT_REQUEST + sql + ` ORDER BY r.id DESC LIMIT ${size} OFFSET ${(page - 1) * size}`, args);
  return { items, total, page, size };
}
// Xuất danh sách đơn ra Excel: tối đa 5000 dòng, kèm ai duyệt, ai chi, ngày chi, quyết toán.
const EXPORT_LIMIT = 5000;
async function exportRequests(pool, user, params) {
  requireThat(FINANCE_ROLES.includes(user.role) || user.role === 'manager', 'Chỉ bộ phận tài chính hoặc trưởng phòng xuất danh sách', 403);
  const { where, args } = searchWhere(user, params);
  const sql = where.length ? ' WHERE ' + where.join(' AND ') : '';
  const rows = await query(pool, SELECT_REQUEST + sql + ` ORDER BY r.id DESC LIMIT ${EXPORT_LIMIT + 1}`, args);
  const truncated = rows.length > EXPORT_LIMIT;
  const items = rows.slice(0, EXPORT_LIMIT).map(withLabel);
  const byId = new Map(items.map((r) => [r.id, r]));
  if (items.length) {
    const events = await query(
      pool,
      `SELECT request_id,action,actor_name,comment,created_at FROM request_events WHERE request_id IN (${items.map(() => '?').join(',')}) ORDER BY id`,
      items.map((r) => r.id),
    );
    for (const e of events) {
      const r = byId.get(e.request_id);
      if (e.action === 'approve') (r.approved_by ??= []).push(e.actor_name);
      if (e.action === 'pay') Object.assign(r, { paid_by: e.actor_name, paid_at: e.created_at, pay_note: e.comment });
      if (e.action === 'settle') Object.assign(r, { settled_by: e.actor_name, settled_at: e.created_at });
    }
  }
  return { items, total: items.length, truncated };
}

// Tình hình ngân sách: đã chi (Ledger) + đang chờ chi (đơn chưa chi) so với hạn mức.
// near = chạm ngưỡng cảnh báo, over = vượt hạn mức nếu duyệt hết các đơn đang chờ.
const OPEN_STATUSES = ['pending_manager', 'pending_director', 'pending_chief', 'approved'];
async function budgetStatus(pool, user, departmentId, on = today()) {
  let budgets;
  if (FINANCE_ROLES.includes(user.role) || user.role === 'system') {
    budgets = departmentId
      ? await query(pool, 'SELECT * FROM budgets WHERE active=1 AND department_id=? AND start_on<=? AND end_on>=? ORDER BY department_id,id', [departmentId, on, on])
      : await query(pool, 'SELECT * FROM budgets WHERE active=1 AND start_on<=? AND end_on>=? ORDER BY department_id,id', [on, on]);
  } else {
    requireThat(user.role === 'manager' && user.department_id != null, 'Chỉ bộ phận tài chính hoặc trưởng phòng xem ngân sách', 403);
    budgets = await query(pool, 'SELECT * FROM budgets WHERE active=1 AND department_id=? AND start_on<=? AND end_on>=? ORDER BY id', [user.department_id, on, on]);
  }
  if (!budgets.length) return [];
  await usage(budgets);
  const codeToId = new Map((await peer('ledger', 'GET', '/internal/categories')).map((c) => [c.code, c.id]));
  const depts = [...new Set(budgets.map((b) => b.department_id))];
  const open = await query(
    pool,
    SELECT_REQUEST + ` WHERE r.status IN (${OPEN_STATUSES.map(() => '?').join(',')}) AND r.department_id IN (${depts.map(() => '?').join(',')})`,
    [...OPEN_STATUSES, ...depts],
  );
  return budgets.map((b) => {
    const pending = open.filter(
      (o) => o.department_id === b.department_id && (o.auto_category_id != null ? Number(o.auto_category_id) : codeToId.get(KINDS[o.kind]?.category)) === b.category_id,
    );
    const committed = pending.reduce((sum, o) => sum + Number(o.amount_minor), 0);
    const projected = Number(b.spent_minor) + committed;
    const limit = Number(b.limit_minor);
    const percent = limit ? Math.round((projected * 1000) / limit) / 10 : 0;
    return {
      id: b.id, name: b.name, department_id: b.department_id, category_id: b.category_id, threshold: b.threshold,
      start_on: b.start_on, end_on: b.end_on, limit_minor: limit, spent_minor: Number(b.spent_minor),
      committed_minor: committed, pending_count: pending.length, projected_minor: projected,
      remaining_minor: limit - projected, used_percent: b.used_percent, projected_percent: percent,
      level: projected > limit ? 'over' : percent >= b.threshold ? 'near' : 'ok',
    };
  });
}
// Sau khi có đơn mới: phòng sắp vượt hoặc sẽ vượt ngân sách thì báo trưởng phòng, kế toán trưởng và kế toán (mỗi mức một lần).
async function warnBudget(pool, request) {
  try {
    const list = await budgetStatus(pool, SYSTEM_USER, request.department_id);
    for (const b of list.filter((x) => x.level !== 'ok')) {
      const people = [...(await contacts('manager', request.department_id)), ...(await contacts('chief')), ...(await contacts('accountant'))];
      const text =
        b.level === 'over'
          ? `Cảnh báo: ${b.name} sẽ VƯỢT ngân sách nếu duyệt hết ${b.pending_count} đơn đang chờ (${b.projected_percent}% hạn mức). Mới nhất: DN-${request.id}.`
          : `Ngân sách ${b.name} sắp hết: đã chi và đang chờ chi ${b.projected_percent}% (ngưỡng ${b.threshold}%). Mới nhất: DN-${request.id}.`;
      await notify(people.map((p) => p.id), text, `budget-${b.level}:${b.id}`);
    }
  } catch {
    /* cảnh báo không được làm hỏng việc gửi đơn */
  }
}
const withLabel = (r) => ({
  ...r,
  auto: r.source === 'auto',
  status_label: STATUS[r.status],
  kind_label: r.source === 'auto' ? 'Chi phí định kỳ' : KINDS[r.kind]?.label || r.kind,
  type_label: REQUEST_TYPES[r.request_type] || REQUEST_TYPES.advance,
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
    const routed = await routePlan(planFor(await loadRules(db), SYSTEM_USER.role, v.amount), v.department);
    const row = await insertRequest(db, [SYSTEM_USER.id, SYSTEM_USER.name, SYSTEM_USER.role, v.department, 'other', content, v.amount, 'VND', 0], routed.plan);
    await query(
      db,
      'INSERT INTO request_sources(request_id,source_key,source,subscription_id,due_on,period,category_id,reason) VALUES(?,?,?,?,?,?,?,?)',
      [row.insertId, v.key, 'auto', v.subscription, v.due, v.period, v.category, v.reason],
    );
    await logEvent(db, row.insertId, SYSTEM_USER, 'submit', ['Tự tạo từ chi phí định kỳ', routed.note].filter(Boolean).join('. '));
    return loadRequest(db, row.insertId);
  });
  await announce(created);
  return { status: 201, data: withLabel(created) };
}

export async function handler({ route, method, body, user, pool, url, client = {} }) {
  if (route === '/policy' && method === 'GET')
    return {
      ...POLICY,
      rules: await loadRules(pool),
      levels: LEVELS,
      statuses: STATUS,
      kinds: Object.fromEntries(Object.entries(KINDS).map(([k, v]) => [k, v.label])),
      types: REQUEST_TYPES,
      max_items: MAX_ITEMS,
      max_files: MAX_FILES,
      otp_min: otpMin(),
      ai_enabled: await aiEnabled(),
    };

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
  if (route === '/budgets/status' && method === 'GET') {
    const dept = url.searchParams.get('department_id');
    const on = url.searchParams.get('on');
    return budgetStatus(pool, user, dept ? integer(Number(dept)) : null, on ? date(on) : today());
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
    const fx = v.currency === 'VND' ? null : await toVnd(user, v.currency, v.amount);
    const vndAmount = fx ? fx.amount_minor : v.amount;
    const created = await transaction(pool, async (db) => {
      const routed = await routePlan(planFor(await loadRules(db), user.role, vndAmount), user.department_id);
      const row = await insertRequest(db, [user.id, user.name || user.email, user.role, user.department_id, v.kind, v.content, vndAmount, 'VND', v.files.length], routed.plan);
      if (fx)
        await query(db, 'INSERT INTO request_fx(request_id,currency,amount_minor,rate,effective_on) VALUES(?,?,?,?,?)', [
          row.insertId, v.currency, v.amount, fx.rate, fx.effective_on,
        ]);
      await saveExtras(db, row.insertId, v);
      await logEvent(db, row.insertId, user, 'submit', routed.note, client, image);
      return loadRequest(db, row.insertId);
    });
    await announce(created);
    await warnBudget(pool, created);
    if (v.files.length) scanInvoices(pool, created.id).catch(() => {}); // đọc hóa đơn chạy nền, không chờ
    return { status: 201, data: withLabel(created) };
  }
  if (route === '/requests/export' && method === 'GET') return exportRequests(pool, user, url.searchParams);
  if (route === '/requests/forecast' && method === 'GET') return forecastData(pool, user);
  if (route === '/advances' && method === 'GET') return advances(pool, user);
  if (route.startsWith('/budget-changes')) {
    const result = await budgetChangeRoutes({ route, method, body, user, pool, url }, { verifyPassword, notify, contacts });
    if (result !== undefined) return result;
  }
  if (route === '/invoices/read' && method === 'POST') {
    // Đọc thử hóa đơn để điền sẵn đơn (chưa lưu gì).
    fields(body, ['file', 'name'], ['file']);
    requireThat(allowRead(user.id), 'Đã đọc quá nhiều hóa đơn trong một giờ, thử lại sau', 429);
    try {
      return await readInvoice(body.file);
    } catch (error) {
      requireThat(false, error.message, error.status || 502);
    }
  }
  if (route === '/requests' && method === 'GET') {
    const scope = url.searchParams.get('scope') || 'mine';
    if (scope === 'all' && url.searchParams.has('page')) {
      const found = await searchRequests(pool, user, url.searchParams);
      return { ...found, items: found.items.map(withLabel) };
    }
    const rows = (await listRequests(pool, user, scope)).map(withLabel);
    if (scope === 'mine') {
      const cache = new Map();
      for (const r of rows) r.waiting_on = await waitingOn(r, cache);
    }
    return rows;
  }
  if (route === '/internal/requests/remind' && method === 'POST') return remindStale(pool);
  if (route === '/requests/bulk' && method === 'POST') {
    // Duyệt hoặc chi nhiều đơn một lần: nhập mật khẩu một lần, từng đơn vẫn được kiểm tra và ghi nhật ký riêng.
    requireThat(['approve', 'pay'].includes(body.action), 'Chỉ duyệt hoặc chi nhiều đơn một lần');
    requireThat(Array.isArray(body.ids) && body.ids.length >= 1 && body.ids.length <= 50, 'Chọn từ 1 đến 50 đơn');
    fields(body, ['action', 'ids', 'fund_id', 'comment', 'password', 'evidence', 'otp'], ['action', 'ids', 'password']);
    const ids = [...new Set(body.ids.map((x) => integer(Number(x))))];
    const image = evidence(body.evidence);
    await verifyPassword(user, body.password, body.otp, body.action === 'pay' && (await largestOpen(pool, ids)) >= otpMin());
    const done = [],
      failed = [];
    for (const id of ids) {
      try {
        const r = await act(pool, user, id, body.action, { fund_id: body.fund_id, comment: body.comment }, client, image);
        done.push({ id, status: r.status, status_label: STATUS[r.status] });
      } catch (error) {
        if (!error.status) throw error;
        failed.push({ id, detail: error.message });
      }
    }
    return { done, failed };
  }
  match = /^\/requests\/([1-9]\d*)\/claim$/.exec(route);
  if (match && ['POST', 'DELETE'].includes(method)) {
    // Kế toán nhận đơn để xử lý: người khác thấy ngay "đang do ai xử lý", tránh hai người cùng làm một đơn.
    allow(user, ['accountant', 'admin'], 'Chỉ kế toán nhận đơn');
    const id = integer(Number(match[1]));
    return transaction(pool, async (db) => {
      const r = await loadRequest(db, id, true);
      requireThat(['approved', 'paid'].includes(r.status), 'Đơn không còn ở bước của kế toán', 409);
      if (method === 'DELETE') {
        requireThat(r.assignee_id === user.id, 'Chỉ người đã nhận mới trả lại đơn', 403);
        await query(db, 'DELETE FROM request_assignments WHERE request_id=?', [id]);
        return { id, assignee_id: null };
      }
      requireThat(
        r.assignee_id == null || r.assignee_id === user.id || body?.take_over === true,
        `${'DN-' + id} đang do ${r.assignee_name} xử lý từ ${r.claimed_at}`,
        409,
      );
      await query(db, 'REPLACE INTO request_assignments(request_id,user_id,user_name,claimed_at) VALUES(?,?,?,NOW())', [id, user.id, user.name || user.email]);
      return { id, assignee_id: user.id, assignee_name: user.name || user.email };
    });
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
        waiting_on: await waitingOn(request),
        events,
        ...(await loadExtras(pool, request.id)),
        previous: previous.map(withLabel),
        checks: approver ? await checks(pool, request) : [],
      },
    };
  }
  match = /^\/requests\/([1-9]\d*)\/attachment$/.exec(route);
  if (match && method === 'GET') {
    const request = await loadRequest(pool, integer(Number(match[1])));
    requireThat(canView(request, user), 'Không có quyền xem chứng từ này', 403);
    let rows = await query(pool, 'SELECT name,file FROM request_attachments WHERE request_id=?', [request.id]);
    if (!rows.length) rows = await query(pool, 'SELECT name,file FROM request_files WHERE request_id=? ORDER BY id LIMIT 1', [request.id]);
    requireThat(rows.length, 'Đề nghị không có tệp đính kèm', 404);
    return { status: 200, data: rows[0] };
  }
  match = /^\/requests\/([1-9]\d*)\/files\/([1-9]\d*)$/.exec(route);
  if (match && method === 'GET') {
    const request = await loadRequest(pool, integer(Number(match[1])));
    requireThat(canView(request, user), 'Không có quyền xem chứng từ này', 403);
    const rows = await query(pool, 'SELECT id,name,mime,file FROM request_files WHERE request_id=? AND id=?', [request.id, integer(Number(match[2]))]);
    requireThat(rows.length, 'Không tìm thấy tệp', 404);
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
    const allowed = { approve: ['comment'], reject: ['comment'], cancel: ['comment'], pay: ['fund_id', 'otp'], settle: ['actual_amount', 'items', 'note'] }[action];
    const required = { reject: ['comment'], pay: ['fund_id'] }[action] || [];
    fields(body, [...allowed, 'password', 'evidence'], [...required, 'password']);
    if (action === 'settle') requireThat((body.actual_amount != null) !== (body.items != null), 'Nhập tổng số thực chi hoặc số thực chi từng dòng');
    const image = evidence(body.evidence);
    await verifyPassword(user, body.password, body.otp, action === 'pay' && (await largestOpen(pool, [id])) >= otpMin());
    const request = await act(pool, user, id, action, body, client, image);
    // Bọc trong data vì bản ghi có cột "status" trùng tên với mã HTTP của khung phản hồi.
    return { status: 200, data: withLabel(request) };
  }
}

// Số tiền lớn nhất trong các đơn sắp chi (để biết có cần mã 2 lớp không).
async function largestOpen(pool, ids) {
  if (!ids.length) return 0;
  const rows = await query(pool, `SELECT MAX(amount_minor) AS m FROM requests WHERE id IN (${ids.map(() => '?').join(',')})`, ids);
  return Number(rows[0]?.m || 0);
}
// Đọc hóa đơn của một đơn vừa gửi bằng AI và lưu kết quả để người duyệt đối chiếu.
async function scanInvoices(pool, requestId) {
  if (!(await aiEnabled())) return;
  const files = await query(
    pool,
    'SELECT f.id,f.file FROM request_files f LEFT JOIN request_invoice_reads x ON x.file_id=f.id WHERE f.request_id=? AND x.file_id IS NULL ORDER BY f.id',
    [requestId],
  );
  for (const f of files) {
    try {
      const r = await readInvoice(f.file);
      await query(
        pool,
        "INSERT IGNORE INTO request_invoice_reads(file_id,request_id,status,vendor,tax_code,invoice_no,invoice_date,currency,total_minor,confidence,lines_json,created_at) VALUES(?,?,'ok',?,?,?,?,?,?,?,?,NOW())",
        [f.id, requestId, r.vendor, r.tax_code, r.invoice_no, r.invoice_date || null, r.currency, r.is_invoice ? r.total : null, r.confidence, JSON.stringify(r.lines)],
      );
    } catch (error) {
      await query(pool, "INSERT IGNORE INTO request_invoice_reads(file_id,request_id,status,error,created_at) VALUES(?,?,'failed',?,NOW())", [
        f.id, requestId, String(error.message || error).slice(0, 300),
      ]);
    }
  }
}

// Nhắc đơn bị treo: mỗi ngày một lần cho người cần xử lý; đơn đã chi lâu chưa quyết toán thì nhắc người gửi nộp chứng từ.
async function remindStale(pool) {
  const day = today();
  let reminded = 0;
  const stuck = await query(
    pool,
    SELECT_REQUEST + " WHERE r.status IN ('pending_manager','pending_director','pending_chief','approved') AND r.updated_at < NOW() - INTERVAL ? DAY",
    [POLICY.stale_days],
  );
  for (const r of stuck) {
    const people = (await nextPeople(r)).map((u) => u.id).filter((uid) => uid !== r.requester_id);
    // Trưởng phòng chưa duyệt quá hạn: báo cả giám đốc để duyệt thay.
    if (r.status === 'pending_manager') people.push(...(await contacts('director')).map((u) => u.id));
    if (r.status === 'approved' && r.assignee_id) people.splice(0, people.length, Number(r.assignee_id));
    await notify(people, `Nhắc: DN-${r.id} của ${r.requester_name} (${vnd(r.amount_minor)}) đã chờ "${STATUS[r.status]}" hơn ${POLICY.stale_days} ngày`, `req:${r.id}:${r.status}:stale:${day}`);
    reminded += people.length ? 1 : 0;
  }
  const unsettled = await query(pool, SELECT_REQUEST + " WHERE r.status='paid' AND r.updated_at < NOW() - INTERVAL ? DAY", [POLICY.settle_days]);
  for (const r of unsettled) {
    await notify([r.requester_id], `Nhắc: DN-${r.id} đã chi hơn ${POLICY.settle_days} ngày, hãy nộp hóa đơn/chứng từ để kế toán quyết toán`, `req:${r.id}:settle:${day}`);
    if (r.assignee_id) await notify([Number(r.assignee_id)], `Nhắc: DN-${r.id} đã chi hơn ${POLICY.settle_days} ngày chưa quyết toán`, `req:${r.id}:settle-acc:${day}`);
    reminded++;
  }
  return { reminded };
}

// Nếu đơn đã được người khác xử lý trước (nhiều người cùng mở một đơn), báo rõ ai đã làm, lúc nào.
const ACTION_LABEL = { submit: 'gửi', approve: 'duyệt', reject: 'từ chối', cancel: 'hủy', pay: 'chi tiền', settle: 'quyết toán' };
async function handledBy(db, r) {
  const last = (await query(db, 'SELECT actor_name,action,created_at FROM request_events WHERE request_id=? ORDER BY id DESC LIMIT 1', [r.id]))[0];
  return last ? `DN-${r.id} đã được ${last.actor_name} ${ACTION_LABEL[last.action] || last.action} lúc ${String(last.created_at).slice(11, 16)} ${String(last.created_at).slice(8, 10)}/${String(last.created_at).slice(5, 7)} (hiện: ${STATUS[r.status]}). Danh sách đã được làm mới.` : `DN-${r.id} đã đổi trạng thái: ${STATUS[r.status]}`;
}
// Một thao tác trên một đơn (dùng cho thao tác đơn lẻ và thao tác nhiều đơn). Mật khẩu đã được kiểm tra trước.
async function act(pool, user, id, action, body, client, image) {
  const log = (db, act, comment) => logEvent(db, id, user, act, comment, client, image);
  const request = await transaction(pool, async (db) => {
      const r = await loadRequest(db, id, true);
      if (action === 'approve' || action === 'reject') {
        if (!['pending_manager', 'pending_director', 'pending_chief'].includes(r.status)) requireThat(false, await handledBy(db, r), 409);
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
        requireThat(!isRequester(r, user), 'Không được tự chi tiền cho đề nghị của chính mình, nhờ kế toán khác chi', 403);
        if (['paid', 'settled', 'cancelled'].includes(r.status)) requireThat(false, await handledBy(db, r), 409);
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
        // Người chi trở thành người phụ trách quyết toán đơn này.
        await query(db, 'REPLACE INTO request_assignments(request_id,user_id,user_name,claimed_at) VALUES(?,?,?,NOW())', [id, user.id, user.name || user.email]);
        const payee = r.payee_account ? ` cho TK ${r.payee_account} (${r.payee_name})` : '';
        if (r.request_type === 'reimburse') {
          // Thanh toán hoàn chi: chứng từ đã có từ lúc gửi, chi xong là quyết toán luôn.
          await query(db, "UPDATE requests SET status='settled',fund_id=?,pay_tx_id=?,actual_minor=amount_minor,settle_tx_id=?,updated_at=NOW() WHERE id=?", [fund, result.id, result.id, id]);
          await query(db, 'UPDATE request_items SET actual_minor=amount_minor WHERE request_id=?', [id]);
          await log(db, 'pay', `Phiếu chi #${result.id}${payee}`);
          await log(db, 'settle', 'Thanh toán hoàn chi theo chứng từ đã nộp');
        } else {
          await query(db, "UPDATE requests SET status='paid',fund_id=?,pay_tx_id=?,updated_at=NOW() WHERE id=?", [fund, result.id, id]);
          await log(db, 'pay', `Phiếu chi #${result.id}${payee}`);
        }
      } else {
        allow(user, ['accountant', 'admin'], 'Chỉ kế toán quyết toán');
        requireThat(!isRequester(r, user), 'Không được tự quyết toán đề nghị của chính mình, nhờ kế toán khác', 403);
        if (r.status === 'settled') requireThat(false, await handledBy(db, r), 409);
        requireThat(r.status === 'paid', 'Đề nghị chưa được chi tiền', 409);
        let actual, lines = null;
        if (body.items != null) {
          const items = await query(db, 'SELECT line_no,amount_minor FROM request_items WHERE request_id=? ORDER BY line_no', [id]);
          ({ lines, total: actual } = settleLines(items, body.items));
        } else actual = money(body.actual_amount, 'VND');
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
        for (const [no, value] of lines || []) await query(db, 'UPDATE request_items SET actual_minor=? WHERE request_id=? AND line_no=?', [value, id, no]);
        await log(db, 'settle', [diff > 0n ? `Hoàn lại quỹ ${vnd(diff)}` : diff < 0n ? `Chi bổ sung ${vnd(-diff)}` : 'Thực chi bằng số đã chi', note].filter(Boolean).join('. '));
      }
      return loadRequest(db, id);
    });
  await announce(request, user.name || user.email);
  return request;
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
  assert.equal(isRequester({ requester_id: '7' }, { id: 7 }), true);
  assert.equal(isRequester({ requester_id: 0 }, { id: 0, role: 'system' }), false);
  assert.equal(isRequester({ requester_id: 7 }, { id: 8 }), false);
  const a = autoValues({ source_key: 'sub:1:2027-01-05', subscription_id: 1, due_on: '2027-01-05', name: 'Thuê VP', amount: '35000000', department_id: 2, reason: 'Định kỳ' });
  assert.equal(a.amount, 35000000);
  assert.throws(() => autoValues({ source_key: 'x', subscription_id: 1, due_on: '2027-02-30', name: 'a', amount: '1', department_id: 2, reason: 'r' }));
  console.log('PASS: đơn xin kinh phí, luồng duyệt, đơn tự động');
} else if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  // Chỉ chạy máy chủ khi gọi trực tiếp (node planning/main.js); kiểm thử import module thì không.
  await start('planning', handler);
}
