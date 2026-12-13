// Đọc hóa đơn/chứng từ bằng Claude: ảnh hoặc PDF -> nhà cung cấp, số hóa đơn, ngày, các dòng hàng, tổng tiền.
// Dùng để điền sẵn đơn đề nghị và để người duyệt so số tiền đề nghị với số trên hóa đơn.
// Tắt bằng INVOICE_AI=off; không có thông tin đăng nhập Anthropic thì tự tắt.
import { createHash } from 'node:crypto';

export const MODEL = process.env.INVOICE_AI_MODEL || 'claude-opus-5-5';

const LINE = {
  type: 'object',
  additionalProperties: false,
  properties: {
    description: { type: 'string' },
    quantity: { type: 'number' },
    unit_price: { type: 'integer' },
    amount: { type: 'integer' },
  },
  required: ['description', 'quantity', 'unit_price', 'amount'],
};
export const INVOICE_SCHEMA = {
  type: 'object',
  additionalProperties: false,
  properties: {
    is_invoice: { type: 'boolean' },
    vendor: { type: 'string' },
    tax_code: { type: 'string' },
    invoice_no: { type: 'string' },
    invoice_date: { type: 'string' },
    currency: { type: 'string' },
    total: { type: 'integer' },
    lines: { type: 'array', items: LINE },
    confidence: { type: 'string', enum: ['high', 'medium', 'low'] },
  },
  required: ['is_invoice', 'vendor', 'tax_code', 'invoice_no', 'invoice_date', 'currency', 'total', 'lines', 'confidence'],
};

const PROMPT = `Đây là chứng từ nhân viên nộp kèm đề nghị thanh toán (hóa đơn GTGT, hóa đơn bán lẻ, biên lai, vé...).
Trích các thông tin sau, chỉ lấy những gì đọc được trên chứng từ, không suy đoán:
- is_invoice: false nếu đây không phải hóa đơn/biên lai/chứng từ thanh toán.
- vendor: tên người bán/đơn vị xuất hóa đơn; tax_code: mã số thuế người bán (chuỗi rỗng nếu không có).
- invoice_no: số hóa đơn (kèm ký hiệu nếu có); invoice_date: ngày lập dạng YYYY-MM-DD (rỗng nếu không rõ).
- currency: mã tiền tệ ISO (VND nếu là đồng Việt Nam).
- total: tổng tiền thanh toán (đã gồm thuế) theo đơn vị nhỏ nhất của tiền tệ, là số nguyên (VND: số đồng; USD: số cent).
- lines: từng dòng hàng hóa/dịch vụ; unit_price và amount theo cùng đơn vị với total. Không có bảng dòng hàng thì để mảng rỗng.
- confidence: mức chắc chắn về total (low nếu ảnh mờ, bị cắt hoặc có nhiều số tổng khác nhau).`;

let client;
let checked = false;
// Bật khi có thông tin đăng nhập (ANTHROPIC_API_KEY, hoặc `ant auth login` trên máy chạy dịch vụ).
export async function aiEnabled() {
  if (process.env.INVOICE_AI === 'off') return false;
  if (!checked) {
    checked = true;
    try {
      let found = Boolean(process.env.ANTHROPIC_API_KEY || process.env.ANTHROPIC_AUTH_TOKEN || process.env.INVOICE_AI === 'on');
      if (!found) {
        // Hồ sơ đăng nhập của `ant auth login` (SDK trả null khi không có).
        const chain = await import('@anthropic-ai/sdk/lib/credentials/credential-chain');
        found = Boolean(await chain.defaultCredentials({ baseURL: process.env.ANTHROPIC_BASE_URL || 'https://api.anthropic.com' }));
      }
      if (found) {
        const { default: Anthropic } = await import('@anthropic-ai/sdk');
        client = new Anthropic();
      }
    } catch {
      client = null;
    }
  }
  return Boolean(client);
}

// Tách data URL thành loại tệp và dữ liệu base64.
export function parseDataUrl(value) {
  const m = /^data:(image\/(?:jpeg|png|webp)|application\/pdf);base64,([A-Za-z0-9+/=]+)$/.exec(String(value || ''));
  return m ? { mime: m[1], data: m[2] } : null;
}

// Kết quả đọc theo mã băm tệp: đọc trước để điền đơn rồi gửi đơn thì không phải đọc lại.
const cache = new Map();
export const fileHash = (data) => createHash('sha256').update(data).digest('hex');

// Chuẩn hóa kết quả: số không âm, ngày đúng dạng, dòng hàng tối đa 20.
export function cleanResult(raw) {
  const int = (x) => (Number.isSafeInteger(x) && x >= 0 ? x : 0);
  const str = (x, n) => String(x ?? '').trim().slice(0, n);
  const date = /^\d{4}-\d{2}-\d{2}$/.test(raw.invoice_date || '') ? raw.invoice_date : '';
  return {
    is_invoice: Boolean(raw.is_invoice),
    vendor: str(raw.vendor, 200),
    tax_code: str(raw.tax_code, 20),
    invoice_no: str(raw.invoice_no, 60),
    invoice_date: date,
    currency: /^[A-Z]{3}$/.test(raw.currency || '') ? raw.currency : 'VND',
    total: int(raw.total),
    confidence: ['high', 'medium', 'low'].includes(raw.confidence) ? raw.confidence : 'low',
    lines: (Array.isArray(raw.lines) ? raw.lines : []).slice(0, 20).map((l) => ({
      description: str(l.description, 200),
      quantity: Number.isFinite(l.quantity) && l.quantity > 0 ? l.quantity : 1,
      unit_price: int(l.unit_price),
      amount: int(l.amount),
    })),
  };
}

// Gọi Claude đọc một tệp. Ném lỗi có .status để API trả mã phù hợp.
export async function readInvoice(dataUrl, create = null) {
  const file = parseDataUrl(dataUrl);
  if (!file) throw Object.assign(new Error('Tệp phải là ảnh JPG/PNG/WEBP hoặc PDF'), { status: 422 });
  const key = fileHash(file.data);
  if (cache.has(key)) return cache.get(key);
  if (!create) {
    if (!(await aiEnabled())) throw Object.assign(new Error('Chưa bật đọc hóa đơn bằng AI trên máy chủ'), { status: 503 });
    create = (params) => client.beta.messages.create(params);
  }
  const source =
    file.mime === 'application/pdf'
      ? { type: 'document', source: { type: 'base64', media_type: 'application/pdf', data: file.data } }
      : { type: 'image', source: { type: 'base64', media_type: file.mime, data: file.data } };
  let response;
  try {
    response = await create({
      model: MODEL,
      max_tokens: 4000,
      // Bị từ chối thì máy chủ Anthropic tự chạy lại trên mô hình dự phòng được khuyến nghị.
      betas: ['server-side-fallback-2026-07-01'],
      fallbacks: 'default',
      output_config: { effort: 'low', format: { type: 'json_schema', schema: INVOICE_SCHEMA } },
      messages: [{ role: 'user', content: [source, { type: 'text', text: PROMPT }] }],
    });
  } catch (error) {
    throw Object.assign(new Error('Dịch vụ AI tạm thời không đọc được hóa đơn: ' + String(error.message || error).slice(0, 160)), {
      status: 503,
    });
  }
  if (response.stop_reason === 'refusal')
    throw Object.assign(new Error('AI từ chối đọc tệp này, hãy nhập tay'), { status: 422 });
  if (response.stop_reason === 'max_tokens')
    throw Object.assign(new Error('Hóa đơn quá dài để đọc tự động, hãy nhập tay'), { status: 422 });
  const text = response.content.find((b) => b.type === 'text')?.text;
  let parsed;
  try {
    parsed = cleanResult(JSON.parse(text));
  } catch {
    throw Object.assign(new Error('AI trả kết quả không đọc được, hãy nhập tay'), { status: 502 });
  }
  if (cache.size >= 200) cache.delete(cache.keys().next().value);
  cache.set(key, parsed);
  return parsed;
}

// Giới hạn mỗi người 30 lượt đọc mỗi giờ (chặn gọi AI hàng loạt tốn chi phí).
const usage = new Map();
export function allowRead(userId, now = Date.now(), limit = 30) {
  const list = (usage.get(userId) || []).filter((t) => now - t < 3600000);
  if (list.length >= limit) return false;
  list.push(now);
  usage.set(userId, list);
  return true;
}
