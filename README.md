# Finova – Xin và duyệt kinh phí công ty

Nhân viên xin kinh phí, sếp duyệt, kế toán chi tiền. Hệ thống gồm 6 service ở các cổng riêng, gọi nhau qua HTTP:

- Python/FastAPI: Identity `8001` (đăng nhập, vai trò, xác thực lại mật khẩu), Ledger `8002` (quỹ và phiếu chi, Outbox, Idempotency-Key)
- JavaScript/Node.js: Planning `8003` (đơn xin kinh phí, luồng duyệt, nhật ký xác thực, ngân sách phòng), Recurring `8004` (thông báo, chi phí định kỳ)
- PHP: FX `8005` (tỷ giá), Reporting `8006` (tổng hợp số dư quỹ và chi theo phòng cho kế toán)
- **Cổng giao diện `3000`**: một cổng cho mọi người, màn hình theo vai trò đăng nhập
- Trang quản trị `8090`: chỉ admin hệ thống (tài khoản, phòng ban, cấu hình)

## Ai làm gì

| Vai trò | Màn hình ở cổng 3000 |
| --- | --- |
| Nhân viên | **Đề nghị của tôi**: gửi đơn tạm ứng hoặc thanh toán hoàn chi (một số tiền hoặc nhiều dòng), tối đa 5 tệp chứng từ, tài khoản nhận tiền, theo dõi tiến trình và khoản tạm ứng chưa quyết toán |
| Trưởng phòng | **Duyệt đề nghị** của phòng mình (nút ✓ / ✕), xem chứng từ ngay trong hộp duyệt |
| Giám đốc | **Duyệt đề nghị** theo quy tắc mức tiền hoặc của trưởng phòng; xem tất cả và ảnh xác thực |
| Kế toán trưởng | **Duyệt đề nghị**: ký các đơn mà quy tắc yêu cầu kế toán trưởng ký |
| Kế toán | **Chi tiền**: số dư các quỹ, đơn chờ chi (mã VietQR chuyển khoản, mã 2 lớp cho khoản lớn), đơn chờ quyết toán (theo từng dòng), công nợ tạm ứng, đối soát sao kê ngân hàng |
| Mọi người | **Cài đặt**: tài khoản nhận tiền, nhận thông báo qua email/Telegram, xác thực 2 lớp |
| Kế toán, KT trưởng, Giám đốc, Trưởng phòng | **Báo cáo**: chi phí theo phòng tháng này so với tháng trước, ngân sách sắp vượt, đơn đã chi trong tháng |

```
Người đề nghị gửi → 1 người duyệt (trưởng phòng hoặc giám đốc, theo mức tiền) → (Kế toán trưởng ký nếu quy tắc yêu cầu) → Kế toán chi tiền → Kế toán quyết toán
```

Planning gọi Identity (kiểm tra mật khẩu, tìm người duyệt), Ledger (chi tiền với Idempotency-Key `req-{id}-pay`, quyết toán bằng
điều chỉnh phiếu chi với `req-{id}-settle`) và Recurring (thông báo cho người cần xử lý). Ledger ghi sự kiện vào Outbox để Planning
tính lại ngân sách phòng; Reporting gọi Ledger và Planning để tổng hợp cho kế toán.

**Đơn tự động (chi phí định kỳ)**: kế toán khai báo khoản chi lặp lại ở tab **Chi tiền → Chi phí định kỳ** (tên, phòng, số tiền,
chu kỳ, hạn kỳ tới, tạo đơn trước mấy ngày). Khi gần hạn, Recurring gọi Planning `/internal/requests/auto` để tạo đơn với người tạo
"Hệ thống tự động", nhãn **Tự động**, đi đúng luồng duyệt trên (khóa chống trùng `sub:{id}:{kỳ}`, rồi chuyển sang kỳ sau). Runner
kiểm tra mỗi 30 giây; kế toán cũng có nút "Tạo đơn đến hạn ngay". Người duyệt bấm nút con mắt (hoặc "Xem kỹ đơn") để xem đầy đủ:
người tạo, phòng, nội dung, số tiền, vì sao có đơn, các kỳ trước của khoản đó, chứng từ, lịch sử và ảnh xác thực; có thể duyệt
hoặc từ chối ngay trong màn hình này. Kế toán hủy được đơn tự động (ghi lý do). Khoản ngoại tệ vẫn chỉ nhắc kế toán.

**Xác thực ở mọi bước** (gửi, duyệt, từ chối, hủy, chi tiền, quyết toán): bấm nút thì hộp xác nhận mới hiện, người dùng nhập lại mật
khẩu (sai 5 lần khóa 2 phút). Planning lưu vào `request_events` tài khoản, thời gian, IP, trình duyệt, thiết bị và ảnh chụp trang
lúc xác nhận (`request_evidence`, ô mật khẩu không bị chụp). Giám đốc và kế toán bấm "Ảnh xác thực" trong lịch sử đơn để xem.
Lưu ý: trình duyệt không cho web tự chụp cả màn hình máy, nên ảnh là nội dung trang Finova lúc xác nhận.
IP trong nhật ký là IP của kết nối; header `X-Forwarded-For` do trình duyệt gửi bị bỏ qua, chỉ cổng giao diện (kèm khóa nội bộ)
được báo IP thật của người dùng.

**Tài khoản và phiên đăng nhập**: chỉ admin cấp tài khoản (Identity `POST /users`, trang quản trị); không có tự đăng ký. Mọi
service hỏi Identity (`/internal/sessions/check`, nhớ kết quả 10 giây) để biết phiên còn hiệu lực và vai trò hiện tại, nên khóa
tài khoản, đổi vai trò hoặc đăng xuất có hiệu lực ngay ở mọi service. Người gửi đơn không tự duyệt, tự chi tiền hay tự quyết toán
đơn của mình (kế toán gửi đơn thì kế toán khác chi).

**Quy tắc duyệt theo mức tiền** (bảng `approval_rules` của Planning, admin sửa ở trang quản trị `8090` → Planning → các
thao tác "Quy tắc duyệt: xem / thêm mức / sửa mức / xóa mức"). Mỗi mức gồm: từ số tiền, người duyệt (Trưởng phòng hoặc Giám đốc),
có cần kế toán trưởng ký không. Đơn dùng mức lớn nhất không vượt số tiền đơn. Mặc định: dưới 20 triệu trưởng phòng duyệt; từ 20
triệu giám đốc duyệt; từ 50 triệu giám đốc duyệt và kế toán trưởng ký. Trưởng phòng tự xin thì lên giám đốc; giám đốc tự xin thì
không cần người duyệt. Quy tắc áp cho đơn được lưu cùng đơn (`request_policy`), nên đổi quy tắc không ảnh hưởng đơn đã gửi.
Giấy đề nghị A4 chỉ có các ô ký: người đề nghị, người duyệt, kế toán trưởng (nếu cần), kế toán.

**Báo cáo và cảnh báo ngân sách** (tab **Báo cáo**): biểu đồ chi phí từng phòng tháng này so với tháng trước (Reporting
`/compare`), tình hình ngân sách (Planning `/budgets/status`: đã chi theo Ledger cộng các đơn đang chờ chi, mức *Còn đủ / Sắp hết /
Sẽ vượt*) và danh sách đơn đã chi trong tháng. Mỗi khi có đơn mới làm phòng chạm ngưỡng hoặc sẽ vượt ngân sách, trưởng phòng, kế toán
trưởng và kế toán nhận thông báo (mỗi mức một lần). Trưởng phòng chỉ thấy phòng mình.

**Xuất file**: chỗ nào in được thì tải được file. Giấy đề nghị và báo cáo có nút **In, Tải PDF, Tải Word, Tải Excel**; các danh
sách (Tra cứu tất cả, Chờ chi tiền, Chờ quyết toán, Chi phí định kỳ, Đơn đã chi) có nút **Xuất Excel** theo đúng bộ lọc đang xem
(Planning `/requests/export`, tối đa 5000 đơn, kèm người duyệt, người chi, ngày chi, ngày quyết toán). File .xlsx và .pdf được tạo
ngay trong trình duyệt, không cần thư viện ngoài.

**Đơn công tác nước ngoài bằng USD**: khi admin hoặc kế toán đã nhập tỷ giá USD/VND ở FX, ô Số tiền của loại *Công tác* có thêm lựa
chọn VND / USD. Planning gọi FX `/convert` lúc gửi đơn, lưu đơn bằng VND (để duyệt, ngân sách, chi tiền như thường) và giữ số USD,
tỷ giá, ngày tỷ giá ở bảng `request_fx`; giấy đề nghị ghi rõ "850,50 USD × tỷ giá 25.400 = 21.602.700 đ". Dữ liệu mẫu có sẵn tỷ
giá 25.400 và ngân sách mua sắm quý cho phòng KD, KTH.

**Đơn nhiều dòng, nhiều tệp, người nhận tiền**: đơn có thể gồm 1–20 dòng (nội dung, số lượng, đơn giá; tổng đơn bằng tổng các dòng,
chỉ VND) và tối đa 5 tệp ảnh/PDF (bảng `request_items`, `request_files`; API cũ `/attachment` vẫn trả tệp đầu tiên). Tài khoản nhận
tiền lưu ở Identity (`/me/bank-account`) để điền sẵn, hoặc nhập tài khoản khác (trả thẳng cho nhà cung cấp); khi chi, kế toán thấy mã
**VietQR** (chuẩn EMVCo của NAPAS, tạo ngay trong trình duyệt bởi `giao_dien/vietqr.js`) đã điền ngân hàng, số tài khoản, số tiền và
nội dung `DN-…`.

**Tạm ứng và thanh toán hoàn chi**: *Tạm ứng* (mặc định) đi như trước: chi tiền rồi quyết toán theo chứng từ, có thể nhập số thực chi
từng dòng. *Thanh toán hoàn chi* (nhân viên đã tự chi) bắt buộc kèm hóa đơn; kế toán chi xong là đơn tự quyết toán. Tab **Chi tiền →
Công nợ tạm ứng** (Planning `/advances`) liệt kê ai đang giữ tạm ứng, bao nhiêu, bao lâu; người duyệt được nhắc khi người gửi còn nợ
tạm ứng.

**Điều chỉnh ngân sách** (tab **Duyệt đề nghị → Điều chỉnh ngân sách**): trưởng phòng, kế toán hoặc kế toán trưởng đề nghị tăng hạn mức
hoặc chuyển từ ngân sách khác (trưởng phòng chỉ trong phòng mình); giám đốc duyệt hoặc từ chối, người đề nghị không tự duyệt. Khi
chuyển, Planning kiểm tra ngân sách nguồn còn đủ (theo số đã chi ở Ledger) ngay lúc duyệt.

**Dự báo dòng tiền** (tab **Báo cáo**, bộ phận tài chính; Reporting `/forecast?days=30|60|90`): số dư các quỹ VND hôm nay, trừ các
đơn đang chờ duyệt/chờ chi (ngày chi ước tính theo bước) và các kỳ chi phí định kỳ sắp tới, cộng thu bình quân 90 ngày qua nếu chọn;
chia theo tuần và cảnh báo ngày đầu tiên quỹ có thể âm.

**Đối soát sao kê** (tab **Chi tiền → Đối soát sao kê**): tải file CSV xuất từ internet banking (`giao_dien/statement.js` tự nhận cột
Ngày, Số tiền hoặc Ghi nợ/Ghi có, Nội dung, Mã GD; bỏ các dòng tiêu đề phía trên). Ledger (`/statements/import`) bỏ dòng đã nhập,
tự ghép dòng sao kê với phiếu cùng quỹ, cùng số tiền, trong khoảng −5/+3 ngày, ưu tiên dòng có mã `DN-…`; dòng còn lại ghép tay.
Màn hình cũng liệt kê phiếu trong sổ chưa thấy trên sao kê.

**Đọc hóa đơn bằng AI**: ở mẫu đơn, bấm "AI đọc" trên tệp đính kèm để Claude (`claude-opus-5-5`, SDK `@anthropic-ai/sdk`) đọc người
bán, số hóa đơn, ngày, các dòng hàng và tổng tiền rồi điền sẵn đơn (dòng thuế được thêm tự động). Sau khi gửi, Planning đọc nền các
tệp và lưu kết quả (`request_invoice_reads`); người duyệt thấy "Đối chiếu hóa đơn (AI)" khớp hay lệch số đề nghị. Yêu cầu bị từ chối
được máy chủ Anthropic tự chạy lại trên mô hình dự phòng (`fallbacks: "default"`). Mỗi người tối đa 30 lượt đọc mỗi giờ. Tính năng tự
bật khi máy chạy Planning có thông tin đăng nhập Anthropic (xem *Cấu hình tùy chọn*), tắt bằng `INVOICE_AI=off`.

**Xác thực 2 lớp cho khoản chi lớn**: mỗi người bật ở **Cài đặt** (quét mã QR bằng Google/Microsoft Authenticator, mã TOTP 6 số,
mã đã dùng không dùng lại). Chi tiền từ `OTP_MIN_AMOUNT` (mặc định 50 triệu, kể cả chi nhiều đơn một lần) phải nhập thêm mã; kế toán
chưa bật thì không chi được khoản đó. Admin gỡ 2 lớp cho người mất điện thoại bằng `PATCH /users/{id}` với `{"reset_totp": true}`.

**Thông báo ngoài app**: mỗi thông báo trong app được Recurring xếp hàng gửi qua email (SMTP) và/hoặc Telegram theo **Cài đặt** của
người nhận (`notify_settings`, `notification_deliveries`); gửi lỗi được thử lại ở các vòng 30 giây, tối đa 5 lần. Nút "Gửi thử"
kiểm tra kênh ngay.

## Cài đặt

Yêu cầu: Python, Node.js 20 trở lên, PHP có PDO MySQL, cURL, BCMath và MySQL/MariaDB.

```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
npm.cmd install --prefix javascript
Copy-Item config.example.json config.local.json
```

Database dùng tiền tố `kthdv_cty_` nên không đụng dữ liệu của bản quản lý tài chính cá nhân cũ (`kthdv_`).

## Chạy

```powershell
.\.venv\Scripts\python.exe run.py --create-admin --email admin@congty.vn
.\.venv\Scripts\python.exe run.py --seed-demo
.\.venv\Scripts\python.exe run.py
```

`--seed-demo` tạo tài khoản mẫu (mật khẩu `Demo@1234`), số dư đầu kỳ cho các quỹ, ngân sách công tác quý hiện tại và 2 khoản
chi định kỳ sắp đến hạn (thuê kho KD 25 triệu, phần mềm KTH 4,5 triệu) để thấy hệ thống tự tạo đơn ngay khi chạy.
Nếu đã chạy bản trước, xóa các database `kthdv_cty_*` trong phpMyAdmin rồi chạy lại 2 lệnh đầu vì cấu trúc bảng đã đổi.

| Vai trò | Email |
| --- | --- |
| Giám đốc | giamdoc@congty.vn |
| Kế toán | ketoan@congty.vn |
| Kế toán trưởng | ketoantruong@congty.vn |
| Trưởng phòng Kinh doanh | truongphong.kd@congty.vn |
| Nhân viên Kinh doanh | nhanvien.kd@congty.vn |
| Trưởng phòng Kỹ thuật | truongphong.kth@congty.vn |
| Nhân viên Kỹ thuật | nhanvien.kth@congty.vn |

Mở `http://127.0.0.1:3000` và đăng nhập bằng một tài khoản mẫu ở trên. Trang quản trị (chỉ admin): `http://127.0.0.1:8090/admin`. Dùng `Ctrl+C` để dừng.

Bật MySQL trong XAMPP trước khi chạy. Nếu cổng mặc định thuộc ứng dụng khác:

```powershell
$env:PORT_BASE = "18001"     # 6 API: 18001–18006
$env:FRONTEND_PORT = "3100"
$env:ADMIN_PORT = "8190"
.\.venv\Scripts\python.exe run.py
```

Chạy riêng một service (dùng khi demo Outbox: tắt Planning, ghi phiếu chi, gọi `/internal/dispatch`, bật lại Planning):

```powershell
.\.venv\Scripts\python.exe run.py --service identity
```

Không commit `config.local.json` hoặc `data/internal.key`.

### Cấu hình tùy chọn (biến môi trường)

| Biến | Dùng cho |
| --- | --- |
| `SMTP_HOST`, `SMTP_PORT` (587; 465 dùng SSL), `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_FROM` | Gửi thông báo qua email |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_BOT_USERNAME` | Gửi thông báo qua bot Telegram (tạo bot với @BotFather; người dùng nhắn `/start` cho bot rồi lưu mã chat ở Cài đặt) |
| `PORTAL_URL` | Liên kết trong email/Telegram (mặc định `http://127.0.0.1:3000`) |
| `OTP_MIN_AMOUNT` | Mức chi cần mã 2 lớp, số đồng (mặc định `50000000`) |
| `INVOICE_AI` | `off` để tắt đọc hóa đơn bằng AI; `on` để bật khi đã có thông tin đăng nhập theo cách khác |
| `ANTHROPIC_API_KEY` | Khóa API cho đọc hóa đơn, nếu không dùng `ant auth login` |

Đọc hóa đơn bằng AI cần thông tin đăng nhập Anthropic trên máy chạy Planning: chạy `ant auth login` (đăng nhập bằng trình duyệt vào
tài khoản Claude Console), hoặc đặt `ANTHROPIC_API_KEY`. Chi phí gọi API tính vào tài khoản Console đó.

## Kiểm thử

```powershell
npm.cmd --prefix javascript test
node --test giao_dien/*.test.cjs
php php/fx/index.php --self-test
.\.venv\Scripts\python.exe -m pytest tests
```

`tests/test_integration.py` khởi động cả 6 service trên cổng `18301–18306` với database tạm `kthdv_e2e_*`, chạy luồng xin, duyệt,
chi tiền, quyết toán, cảnh báo ngân sách, chi phí định kỳ, báo cáo và kịch bản Planning tạm ngừng (Outbox), đơn nhiều dòng/nhiều tệp,
tạm ứng và thanh toán hoàn chi, xác thực 2 lớp, điều chỉnh ngân sách, gửi Telegram (máy chủ giả), đối soát sao kê và dự báo dòng
tiền, rồi xóa database tạm. Kiểm thử không gọi AI thật (`INVOICE_AI=off`; phần đọc hóa đơn được kiểm bằng hàm gọi giả).
