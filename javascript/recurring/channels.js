// Gửi thông báo ra ngoài app: email (SMTP) và Telegram (bot).
// Mỗi thông báo trong app được xếp hàng thành các lượt gửi (notification_deliveries) theo cài đặt của người nhận;
// lượt gửi lỗi được thử lại ở các vòng nhắc sau, tối đa MAX_ATTEMPTS lần.
export const MAX_ATTEMPTS = 5;

export function portalLink() {
  return (process.env.PORTAL_URL || 'http://127.0.0.1:3000').replace(/\/+$/, '');
}

let mailer;
async function smtpTransport() {
  if (!process.env.SMTP_HOST) return null;
  if (!mailer) {
    const nodemailer = (await import('nodemailer')).default;
    const port = Number(process.env.SMTP_PORT || 587);
    mailer = nodemailer.createTransport({
      host: process.env.SMTP_HOST,
      port,
      secure: port === 465,
      auth: process.env.SMTP_USER ? { user: process.env.SMTP_USER, pass: process.env.SMTP_PASSWORD || '' } : undefined,
    });
  }
  return mailer;
}

// Bộ gửi mặc định đọc cấu hình từ biến môi trường; kiểm thử truyền bộ gửi giả vào.
export const defaultSenders = {
  async email(target, message) {
    const transport = await smtpTransport();
    if (!transport) throw new Error('Chưa cấu hình SMTP_HOST');
    await transport.sendMail({
      from: process.env.SMTP_FROM || process.env.SMTP_USER || 'finova@localhost',
      to: target,
      subject: 'Finova: ' + message.slice(0, 90),
      text: `${message}\n\nMở Finova: ${portalLink()}\n`,
    });
  },
  async telegram(target, message) {
    const token = process.env.TELEGRAM_BOT_TOKEN;
    if (!token) throw new Error('Chưa cấu hình TELEGRAM_BOT_TOKEN');
    const response = await fetch(`${(process.env.TELEGRAM_API_URL || 'https://api.telegram.org').replace(/\/+$/, '')}/bot${token}/sendMessage`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ chat_id: target, text: `Finova: ${message}\n${portalLink()}`, disable_web_page_preview: true }),
      signal: AbortSignal.timeout(10000),
    });
    if (!response.ok) {
      const detail = await response.json().catch(() => ({}));
      throw new Error(`Telegram ${response.status}: ${detail.description || 'lỗi không rõ'}`);
    }
  },
};

export function channelsReady() {
  return { email: Boolean(process.env.SMTP_HOST), telegram: Boolean(process.env.TELEGRAM_BOT_TOKEN) };
}

export const EMAIL_RE = /^[^\s@]{1,64}@[^\s@]{1,190}\.[^\s@]{2,}$/;
export const CHAT_RE = /^-?\d{3,20}$/;

// Những kênh sẽ nhận một thông báo, từ cài đặt của người dùng và cấu hình máy chủ.
export function targetsFor(setting, ready = channelsReady()) {
  if (!setting) return [];
  const out = [];
  if (ready.email && setting.email_enabled && EMAIL_RE.test(setting.email || '')) out.push(['email', setting.email]);
  if (ready.telegram && CHAT_RE.test(setting.telegram_chat_id || '')) out.push(['telegram', setting.telegram_chat_id]);
  return out;
}

// Ghi thông báo trong app rồi xếp hàng các lượt gửi ra ngoài. Trả về true nếu là thông báo mới.
export async function insertNotification(query, db, { user_id, message, dedup_key, created_on }) {
  const row = await query(
    db,
    'INSERT IGNORE INTO notifications(user_id,message,dedup_key,created_on) VALUES(?,?,?,?)',
    [user_id, message, dedup_key, created_on],
  );
  if (!row.affectedRows) return false;
  const settings = await query(db, 'SELECT * FROM notify_settings WHERE user_id=?', [user_id]);
  for (const [channel, target] of targetsFor(settings[0]))
    await query(
      db,
      'INSERT IGNORE INTO notification_deliveries(notification_id,channel,target,status,attempts,created_at) VALUES(?,?,?,?,0,NOW())',
      [row.insertId, channel, target, 'pending'],
    );
  return true;
}

// Gửi các lượt đang chờ. Hai vòng chạy chồng nhau không gửi trùng nhờ bước "giữ chỗ" bằng UPDATE có điều kiện.
let flushing = null;
export function flushDeliveries(query, pool, senders = defaultSenders, limit = 50) {
  if (flushing) return flushing;
  flushing = (async () => {
    // Lượt bị kẹt ở 'sending' (tiến trình dừng giữa chừng) được đưa lại hàng chờ sau 5 phút.
    await query(
      pool,
      "UPDATE notification_deliveries SET status='failed',last_error='Gửi bị gián đoạn' WHERE status='sending' AND claimed_at<NOW()-INTERVAL 5 MINUTE",
    );
    const pending = await query(
      pool,
      `SELECT d.id,d.channel,d.target,d.attempts,n.message FROM notification_deliveries d
       JOIN notifications n ON n.id=d.notification_id
       WHERE d.status IN ('pending','failed') AND d.attempts<? ORDER BY d.id LIMIT ?`,
      [MAX_ATTEMPTS, limit],
    );
    let sent = 0,
      failed = 0;
    for (const item of pending) {
      const claim = await query(
        pool,
        "UPDATE notification_deliveries SET status='sending',attempts=attempts+1,claimed_at=NOW() WHERE id=? AND status IN ('pending','failed')",
        [item.id],
      );
      if (!claim.affectedRows) continue;
      try {
        const send = senders[item.channel];
        if (!send) throw new Error('Kênh không hỗ trợ');
        await send(item.target, item.message);
        await query(pool, "UPDATE notification_deliveries SET status='sent',sent_at=NOW(),last_error=NULL WHERE id=?", [item.id]);
        sent++;
      } catch (error) {
        await query(pool, "UPDATE notification_deliveries SET status='failed',last_error=? WHERE id=?", [
          String(error.message || error).slice(0, 300),
          item.id,
        ]);
        failed++;
      }
    }
    return { sent, failed };
  })().finally(() => {
    flushing = null;
  });
  return flushing;
}
