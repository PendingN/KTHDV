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
| Nhân viên | **Đề nghị của tôi**: gửi đơn 3 ô (Loại, Nội dung, Số tiền) + ảnh hóa đơn/báo giá nếu có, theo dõi tiến trình |
| Trưởng phòng | **Duyệt đề nghị** của phòng mình (nút ✓ / ✕), xem chứng từ ngay trong hộp duyệt |
| Giám đốc | **Duyệt đề nghị** theo quy tắc mức tiền hoặc của trưởng phòng; xem tất cả và ảnh xác thực |
| Kế toán trưởng | **Duyệt đề nghị**: ký các đơn mà quy tắc yêu cầu kế toán trưởng ký |
| Kế toán | **Chi tiền**: số dư các quỹ, đơn chờ chi (chọn quỹ, chi qua Ledger), đơn chờ quyết toán (nhập số thực tế theo chứng từ) |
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

## Kiểm thử

```powershell
npm.cmd --prefix javascript test
node --test giao_dien/*.test.cjs
php php/fx/index.php --self-test
.\.venv\Scripts\python.exe -m pytest tests
```

`tests/test_integration.py` khởi động cả 6 service trên cổng `18301–18306` với database tạm `kthdv_e2e_*`, chạy luồng xin, duyệt,
chi tiền, quyết toán, cảnh báo ngân sách, chi phí định kỳ, báo cáo và kịch bản Planning tạm ngừng (Outbox), rồi xóa database tạm.
