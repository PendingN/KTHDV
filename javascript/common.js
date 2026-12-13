import http from 'node:http';
import fs from 'node:fs';
import path from 'node:path';
import { AsyncLocalStorage } from 'node:async_hooks';
import { fileURLToPath } from 'node:url';
import { randomBytes, timingSafeEqual, verify } from 'node:crypto';
import mysql from 'mysql2/promise';

export const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
export const names = ['identity', 'ledger', 'planning', 'recurring', 'fx', 'reporting'];
export const scales = { VND: 0, USD: 2, EUR: 2, JPY: 0 };
export const requestContext = new AsyncLocalStorage();
export const today = () => new Date().toLocaleDateString('en-CA', { timeZone: 'Asia/Ho_Chi_Minh' });
export function requireThat(ok, message, status = 422) {
  if (!ok) throw Object.assign(new Error(message), { status });
}
export function integer(value, min = 1, max = Number.MAX_SAFE_INTEGER) {
  requireThat(
    typeof value === 'number' && Number.isSafeInteger(value) && value >= min && value <= max,
    'Số nguyên không hợp lệ',
  );
  return value;
}
export function text(value, max = 120) {
  requireThat(
    typeof value === 'string' && value.trim().length > 0 && value.trim().length <= max,
    'Nội dung không hợp lệ',
  );
  return value.trim();
}
export function currency(value = 'VND') {
  requireThat(value === 'VND', 'Chỉ hỗ trợ tiền Việt (VND)');
  return value;
}
export function date(value) {
  requireThat(
    typeof value === 'string' &&
      /^\d{4}-\d{2}-\d{2}$/.test(value) &&
      !Number.isNaN(Date.parse(value)) &&
      new Date(value).toISOString().slice(0, 10) === value,
    'Ngày không hợp lệ',
  );
  return value;
}
export function fields(body, allowed, required = allowed) {
  requireThat(body && typeof body === 'object' && !Array.isArray(body), 'Cần JSON object');
  requireThat(
    Object.keys(body).every((key) => allowed.includes(key)) &&
      required.every((key) => Object.hasOwn(body, key)),
    'Thiếu trường hoặc có trường không được phép',
  );
}
export function safe(value) {
  const result = Number(value);
  requireThat(Number.isSafeInteger(result), 'Tổng tiền vượt giới hạn bản học tập');
  return result;
}
export function money(value, unit) {
  const s = String(value).trim();
  requireThat(/^(?:0|[1-9]\d*)(?:\.\d+)?$/.test(s), 'Số tiền không hợp lệ');
  const [whole, fraction = ''] = s.split('.');
  const digits = scales[currency(unit)];
  requireThat(!/[1-9]/.test(fraction.slice(digits)), 'Số tiền có quá nhiều chữ số thập phân');
  const amount =
    BigInt(whole) * 10n ** BigInt(digits) +
    BigInt(fraction.slice(0, digits).padEnd(digits, '0') || '0');
  requireThat(
    amount > 0n && amount <= 1000000000000n * 10n ** BigInt(digits),
    'Số tiền phải dương và không quá 10^12',
  );
  return safe(amount);
}
function loadPublicKey(publicKeyPem) {
  if (typeof publicKeyPem === 'string' && publicKeyPem.trim()) {
    return publicKeyPem.replace(/\\n/g, '\n');
  }
  if (process.env.JWT_PUBLIC_KEY && process.env.JWT_PUBLIC_KEY.trim()) {
    return process.env.JWT_PUBLIC_KEY.replace(/\\n/g, '\n');
  }
  const keyFile = process.env.JWT_PUBLIC_KEY_FILE || path.join(root, 'data', 'jwt_public.pem');
  try {
    return fs.readFileSync(keyFile, 'utf8');
  } catch {
    requireThat(false, 'Phiên đã hết hạn hoặc token không hợp lệ', 401);
  }
}
export function verifyJwt(token, publicKeyPem) {
  const invalid = 'Phiên đã hết hạn hoặc token không hợp lệ';
  requireThat(typeof token === 'string', invalid, 401);
  const parts = token.split('.');
  requireThat(
    parts.length === 3 && parts.every((part) => /^[A-Za-z0-9_-]+$/.test(part)),
    invalid,
    401,
  );
  let header, payload;
  try {
    header = JSON.parse(Buffer.from(parts[0], 'base64url').toString('utf8'));
    payload = JSON.parse(Buffer.from(parts[1], 'base64url').toString('utf8'));
  } catch {
    requireThat(false, invalid, 401);
  }
  requireThat(
    header && typeof header === 'object' && !Array.isArray(header) && header.alg === 'RS256',
    invalid,
    401,
  );
  const pem = loadPublicKey(publicKeyPem);
  let validSig = false;
  try {
    validSig = verify(
      'RSA-SHA256',
      Buffer.from(`${parts[0]}.${parts[1]}`),
      pem,
      Buffer.from(parts[2], 'base64url'),
    );
  } catch {
    validSig = false;
  }
  requireThat(validSig, invalid, 401);
  requireThat(payload && typeof payload === 'object' && !Array.isArray(payload), invalid, 401);
  requireThat(
    typeof payload.exp === 'number' &&
      Number.isFinite(payload.exp) &&
      payload.exp > Math.floor(Date.now() / 1000),
    invalid,
    401,
  );
  const sub =
    typeof payload.sub === 'number'
      ? payload.sub
      : typeof payload.sub === 'string' && /^[1-9]\d*$/.test(payload.sub)
        ? Number(payload.sub)
        : NaN;
  requireThat(Number.isSafeInteger(sub) && sub >= 1, invalid, 401);
  requireThat(
    typeof payload.email === 'string' &&
      payload.email.trim().length > 0 &&
      typeof payload.role === 'string' &&
      payload.role.trim().length > 0,
    invalid,
    401,
  );
  const dept = payload.dept;
  requireThat(dept === undefined || dept === null || Number.isSafeInteger(dept), invalid, 401);
  return {
    id: sub,
    email: payload.email,
    name: typeof payload.name === 'string' ? payload.name : '',
    role: payload.role,
    department_id: Number.isSafeInteger(dept) ? dept : null,
    token,
  };
}
export function buildOpenApi(name, metadata) {
  const title = name[0].toUpperCase() + name.slice(1) + ' Service';
  const paths = {
    '/health': {
      get: {
        summary: 'Kiểm tra trạng thái dịch vụ và cơ sở dữ liệu',
        responses: {
          200: { description: 'Dịch vụ hoạt động bình thường' },
          503: { description: 'Chưa kết nối được cơ sở dữ liệu' },
        },
      },
    },
    '/auth/login': {
      post: {
        summary: 'Đăng nhập qua Identity Service',
        requestBody: {
          required: true,
          content: {
            'application/json': {
              schema: {
                type: 'object',
                required: ['email', 'password'],
                properties: {
                  email: { type: 'string', format: 'email' },
                  password: { type: 'string' },
                },
              },
            },
          },
        },
        responses: {
          200: { description: 'Đăng nhập thành công' },
          401: { description: 'Sai email hoặc mật khẩu' },
        },
      },
    },
    '/auth/me': {
      get: {
        summary: 'Thông tin người dùng hiện tại từ JWT',
        security: [{ BearerAuth: [] }],
        responses: {
          200: { description: 'Thông tin người dùng' },
          401: { description: 'Token không hợp lệ hoặc đã hết hạn' },
        },
      },
    },
    '/auth/logout': {
      post: {
        summary: 'Đăng xuất phiên hiện tại',
        security: [{ BearerAuth: [] }],
        responses: {
          200: { description: 'Đã đăng xuất' },
          401: { description: 'Cần đăng nhập' },
        },
      },
    },
  };
  if (name === 'recurring') {
    paths['/subscriptions'] = {
      get: {
        summary: 'Danh sách khoản chi định kỳ',
        security: [{ BearerAuth: [] }],
        responses: {
          200: { description: 'Danh sách khoản định kỳ của người dùng' },
          401: { description: 'Cần đăng nhập' },
        },
      },
    };
  }
  for (const action of metadata.actions || []) {
    const cleanPath = action.path.split('?')[0];
    const method = action.method.toLowerCase();
    const parameters = [...cleanPath.matchAll(/\{([a-z_]+)\}/g)].map((m) => ({
      name: m[1],
      in: 'path',
      required: true,
      schema: { type: 'integer', minimum: 1 },
    }));
    const operation = {
      summary: action.label,
      security: [{ BearerAuth: [] }],
      ...(parameters.length ? { parameters } : {}),
      responses: {
        200: { description: 'Thành công' },
        401: { description: 'Cần đăng nhập' },
        422: { description: 'Dữ liệu đầu vào không hợp lệ' },
      },
    };
    if (action.body && typeof action.body === 'object') {
      const properties = {};
      for (const [k, v] of Object.entries(action.body)) {
        properties[k] = {
          type:
            typeof v === 'number'
              ? Number.isInteger(v)
                ? 'integer'
                : 'number'
              : typeof v === 'boolean'
                ? 'boolean'
                : 'string',
          example: v,
        };
      }
      operation.requestBody = {
        required: true,
        content: {
          'application/json': {
            schema: {
              type: 'object',
              properties,
              example: action.body,
            },
          },
        },
      };
    }
    paths[cleanPath] ??= {};
    paths[cleanPath][method] = operation;
  }
  return {
    openapi: '3.0.3',
    info: { title, version: '1.0.0' },
    paths,
    components: {
      securitySchemes: {
        BearerAuth: {
          type: 'http',
          scheme: 'bearer',
          bearerFormat: 'JWT',
        },
      },
    },
  };
}
function swaggerHtml(name) {
  const title = name[0].toUpperCase() + name.slice(1) + ' Service - Swagger UI';
  return `<!doctype html>
<html lang="vi">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>${title}</title>
  <link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui.css">
</head>
<body>
  <div id="swagger-ui"></div>
  <script src="https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui-bundle.js"></script>
  <script>
    window.ui = SwaggerUIBundle({
      url: './openapi.json',
      dom_id: '#swagger-ui',
      deepLinking: true,
      persistAuthorization: true,
    });
  </script>
</body>
</html>`;
}
export async function peer(name, method, route, token, body, idempotencyKey) {
  const base = (
    process.env[name.toUpperCase() + '_URL'] ||
    `http://127.0.0.1:${Number(process.env.PORT_BASE || 8001) + names.indexOf(name)}`
  ).replace(/\/+$/, '');
  const requestId = requestContext.getStore();
  let response;
  try {
    response = await fetch(base + route, {
      method,
      signal: AbortSignal.timeout(10000),
      headers: {
        ...(token
          ? { Authorization: 'Bearer ' + token }
          : { 'X-Service-Key': process.env.INTERNAL_KEY || '' }),
        ...(body === undefined ? {} : { 'Content-Type': 'application/json' }),
        ...(idempotencyKey ? { 'Idempotency-Key': idempotencyKey } : {}),
        ...(requestId ? { 'X-Request-ID': requestId } : {}),
      },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch {
    requireThat(false, `Service ${name} không kết nối được`, 503);
  }
  let data;
  try {
    data = await response.json();
  } catch {
    requireThat(false, 'Service ' + name + ' trả dữ liệu không hợp lệ', 502);
  }
  requireThat(
    response.ok,
    (data && typeof data === 'object' && data.detail) || `Service ${name} báo lỗi`,
    response.status >= 500 ? 502 : response.status,
  );
  return data;
}
// JWT chỉ chứng minh token do Identity ký; phiên còn hiệu lực và vai trò, phòng ban hiện tại phải hỏi Identity
// để đăng xuất, khóa tài khoản hoặc đổi vai trò có hiệu lực ngay. Kết quả được nhớ vài giây cho đỡ tải.
const SESSION_CACHE_MS = 10000;
const sessionCache = new Map();
export async function sessionUser(user, check = (jti) => peer('identity', 'POST', '/internal/sessions/check', undefined, { jti })) {
  const invalid = 'Phiên đã hết hạn hoặc tài khoản bị khóa';
  let jti;
  try {
    jti = JSON.parse(Buffer.from(user.token.split('.')[1], 'base64url').toString('utf8')).jti;
  } catch {
    jti = undefined;
  }
  requireThat(typeof jti === 'string' && jti.length > 0 && jti.length <= 64, invalid, 401);
  const cached = sessionCache.get(jti);
  let fresh = cached && cached.until > Date.now() ? cached.user : null;
  if (!fresh) {
    try {
      fresh = await check(jti);
    } catch (error) {
      sessionCache.delete(jti);
      if (error.status === 401) requireThat(false, invalid, 401);
      requireThat(false, 'Chưa kiểm tra được phiên đăng nhập', 503);
    }
    if (sessionCache.size > 5000) sessionCache.clear();
    sessionCache.set(jti, { user: fresh, until: Date.now() + SESSION_CACHE_MS });
  }
  requireThat(fresh && fresh.id === user.id, invalid, 401);
  return {
    ...user,
    email: fresh.email,
    name: fresh.name || '',
    role: fresh.role,
    department_id: Number.isSafeInteger(fresh.department_id) ? fresh.department_id : null,
  };
}
// IP người dùng cho nhật ký xác thực. Không tin X-Forwarded-For vì trình duyệt tự đặt được.
// Chỉ nhận X-Client-IP khi cổng giao diện (proxy của hệ thống) gửi kèm khóa nội bộ; còn lại dùng IP của kết nối.
export function clientIp(remoteAddress, headers, key = process.env.INTERNAL_KEY || '') {
  const clean = (value) => String(value || '').trim().replace(/^::ffff:/, '').slice(0, 64);
  const given = Buffer.from(String(headers['x-proxy-key'] || ''));
  const expected = Buffer.from(key);
  const fromProxy = expected.length > 0 && given.length === expected.length && timingSafeEqual(given, expected);
  return fromProxy && headers['x-client-ip'] ? clean(headers['x-client-ip']) : clean(remoteAddress);
}
export const FINANCE_ROLES =['accountant', 'chief', 'director', 'admin']; // chief: kế toán trưởng
export function allow(user, roles, message = 'Vai trò của bạn không được phép thực hiện thao tác này') {
  requireThat(user && roles.includes(user.role), message, 403);
}
// Đọc phiếu thu/chi từ Ledger; departmentId = null nghĩa là toàn công ty.
export async function records(departmentId, start, end) {
  const result = [];
  const dept = departmentId == null ? '' : `&department_id=${departmentId}`;
  for (;;) {
    const page = await peer(
      'ledger',
      'GET',
      `/internal/transactions?start=${start}&end=${end}${dept}&offset=${result.length}`,
    );
    result.push(...page);
    if (page.length < 500) return result;
  }
}
export async function query(db, sql, args = []) {
  const [result] = await db.execute(sql, args);
  return result;
}
export async function transaction(pool, work) {
  const db = await pool.getConnection();
  try {
    await db.beginTransaction();
    const value = await work(db);
    await db.commit();
    return value;
  } catch (error) {
    await db.rollback();
    throw error;
  } finally {
    db.release();
  }
}
export async function owned(db, table, id, user) {
  const rows = await query(db, `SELECT * FROM ${table} WHERE id=? AND user_id=? FOR UPDATE`, [
    id,
    user,
  ]);
  requireThat(rows.length, 'Không tìm thấy dữ liệu thuộc người dùng', 404);
  return rows[0];
}
export async function start(name, handler) {
  const metadata = JSON.parse(
    fs.readFileSync(path.join(root, 'javascript', name, 'service.json'), 'utf8'),
  );
  const file = path.join(root, 'config.local.json');
  const local = fs.existsSync(file)
    ? JSON.parse(fs.readFileSync(file, 'utf8').replace(/^\uFEFF/, ''))
    : {};
  const config = {
    host: process.env.DB_HOST ?? local.host ?? '127.0.0.1',
    port: Number(process.env.DB_PORT ?? local.port ?? 3306),
    user: process.env.DB_USER ?? local.user ?? 'root',
    password: process.env.DB_PASSWORD ?? local.password ?? '',
    dateStrings: true,
    supportBigNumbers: true,
    bigNumberStrings: true,
    connectionLimit: 5,
  };
  const database = (process.env.DB_PREFIX ?? local.prefix ?? 'kthdv_cty_') + name;
  requireThat(/^[a-zA-Z0-9_]{1,64}$/.test(database), 'Tên database không hợp lệ');
  const setup = await mysql.createConnection(config);
  try {
    await query(
      setup,
      `CREATE DATABASE IF NOT EXISTS \`${database}\` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci`,
    );
  } finally {
    await setup.end();
  }
  const pool = mysql.createPool({ ...config, database });
  for (const sql of metadata.schema.split(';'))
    if (sql.trim())
      await query(pool, /^\s*CREATE\s+TABLE\b/i.test(sql) ? sql + ' ENGINE=InnoDB' : sql);
  if (process.argv.includes('--setup')) {
    await pool.end();
    return;
  }
  const openApiSpec = buildOpenApi(name, metadata);
  const docsHtml = swaggerHtml(name);
  const corsRegex = new RegExp(
    process.env.CORS_ORIGIN_REGEX || '^http://(127\\.0\\.0\\.1|localhost)(:\\d+)?$',
  );
  const port = Number(process.env.PORT_BASE || 8001) + names.indexOf(name);
  const host = process.env.HOST || '127.0.0.1';
  const server = http.createServer(async (request, response) => {
    const rawReqId = request.headers['x-request-id'];
    const requestId =
      typeof rawReqId === 'string' && rawReqId.trim()
        ? rawReqId.trim()
        : randomBytes(8).toString('hex');
    // Cổng giao diện (3000) và trang quản trị chạy ở cổng khác với API nên cần CORS cho localhost.
    const origin = request.headers.origin || '';
    const cors = corsRegex.test(origin)
      ? {
          'Access-Control-Allow-Origin': origin,
          'Access-Control-Allow-Methods': 'GET, POST, PUT, PATCH, DELETE',
          'Access-Control-Allow-Headers':
            'Authorization, Content-Type, Idempotency-Key, X-Request-ID',
          'Access-Control-Expose-Headers': 'X-Request-ID',
          Vary: 'Origin',
        }
      : {};
    function send(data, status = 200, type = 'application/json; charset=utf-8') {
      response.writeHead(status, { 'Content-Type': type, 'X-Request-ID': requestId, ...cors });
      response.end(type.startsWith('application/json') ? JSON.stringify(data) : data);
    }
    await requestContext.run(requestId, async () => {
      try {
        const url = new URL(request.url, 'http://localhost');
        const route = url.pathname;
        const method = request.method;
        if (method === 'OPTIONS') {
          response.writeHead(204, { 'X-Request-ID': requestId, ...cors });
          return response.end();
        }
        if (method === 'GET' && ['/', '/admin'].includes(route))
          return send(
            fs.readFileSync(path.join(root, 'giao_dien', 'admin.html'), 'utf8'),
            200,
            'text/html; charset=utf-8',
          );
        if (method === 'GET' && route === '/health') {
          try {
            await query(pool, 'SELECT 1');
            return send({ service: name, status: 'ok', database: 'connected' });
          } catch {
            return send(
              {
                service: name,
                status: 'degraded',
                detail: 'Chưa kết nối được cơ sở dữ liệu',
              },
              503,
            );
          }
        }
        if (method === 'GET' && route === '/openapi.json') return send(openApiSpec);
        if (method === 'GET' && route === '/docs')
          return send(docsHtml, 200, 'text/html; charset=utf-8');
        let body = {};
        const chunks = [];
        let size = 0;
        for await (const chunk of request) {
          size += chunk.length;
          requireThat(size <= (metadata.max_body || 65536), 'JSON quá lớn', 413);
          chunks.push(chunk);
        }
        if (size) {
          try {
            body = JSON.parse(Buffer.concat(chunks).toString());
          } catch {
            requireThat(false, 'JSON không hợp lệ', 422);
          }
        }
        if (method === 'POST' && route === '/auth/login')
          return send(await peer('identity', method, route, undefined, body));
        const internal = route.startsWith('/internal/');
        let user;
        if (internal) {
          const expected = Buffer.from(process.env.INTERNAL_KEY || '');
          const actual = Buffer.from(request.headers['x-service-key'] || '');
          requireThat(
            expected.length > 0 &&
              expected.length === actual.length &&
              timingSafeEqual(expected, actual),
            'Chỉ dành cho giao tiếp nội bộ',
            403,
          );
        } else {
          const match = /^Bearer\s+(\S+)$/i.exec(request.headers.authorization || '');
          requireThat(match, 'Cần đăng nhập', 401);
          user = await sessionUser(verifyJwt(match[1]));
        }
        if (method === 'GET' && route === '/auth/me') {
          const { token, ...publicUser } = user;
          return send(publicUser);
        }
        if (method === 'POST' && route === '/auth/logout')
          return send(await peer('identity', method, route, user.token));
        if (route.startsWith('/admin/')) {
          // Trang quản trị chỉ dành cho admin hệ thống; kế toán làm việc ở cổng giao diện.
          requireThat(user.role === 'admin', 'Cần quyền admin', 403);
          if (method === 'GET' && route === '/admin/actions')
            return send({
              service: name,
              actions: metadata.actions,
              services: names.map((n, i) => ({
                name: n,
                url: `http://127.0.0.1:${Number(process.env.PORT_BASE || 8001) + i}/admin`,
              })),
            });
          if (method === 'GET' && route === '/admin/data') {
            const data = {};
            for (const [label, sql] of Object.entries(metadata.tables))
              data[label] = await query(pool, sql);
            return send(data);
          }
        }
        // Thông tin máy gửi yêu cầu, dùng cho nhật ký xác thực (IP, trình duyệt, thiết bị).
        const client = {
          ip: clientIp(request.socket.remoteAddress, request.headers),
          user_agent: String(request.headers['user-agent'] || '').slice(0, 300),
          device: String(request.headers['x-client-device'] || '').slice(0, 200),
        };
        const result = await handler({ route, method, body, user, pool, url, client });
        requireThat(result !== undefined, 'Không tìm thấy API', 404);
        send(result.data ?? result, result.status ?? 200);
      } catch (error) {
        const conflict = ['ER_DUP_ENTRY', 'ER_NO_REFERENCED_ROW_2'].includes(error.code);
        const dbDown = [
          'ECONNREFUSED',
          'PROTOCOL_CONNECTION_LOST',
          'ER_CON_COUNT_ERROR',
          'ETIMEDOUT',
          'ENOTFOUND',
        ].includes(error.code);
        const status = error.status || (conflict ? 409 : dbDown ? 503 : 500);
        const detail = error.status
          ? error.message
          : conflict
            ? 'Dữ liệu trùng hoặc vi phạm ràng buộc'
            : dbDown
              ? 'Chưa kết nối được cơ sở dữ liệu'
              : 'Lỗi xử lý dữ liệu';
        if (!error.status && !conflict && !dbDown) console.error(error);
        send({ detail }, status);
      }
    });
  });
  server.listen(port, host, () => console.log(`${name}: ${port}`));
  server.on('error', (error) => {
    console.error(error.message);
    process.exit(1);
  });
}
