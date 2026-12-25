# Điểm danh trên điện thoại + cài lên màn hình chính iPhone

**Mục đích:** điểm danh học sinh/giáo viên nhanh, dễ chạm trên điện thoại; mở toàn màn hình như app.
**Không làm:** đổi giao diện máy tính, phân quyền, cơ sở dữ liệu, `app.py`; chế độ offline (không có service worker, tránh hiện dữ liệu cũ).

## Các cách đã cân nhắc
- **A. Thanh Lưu nổi ở đáy (đã chọn):** giữ nguyên logic lưu, chạm nhầm sửa được trước khi lưu.
- B. Chạm là lưu ngay: nhanh hơn nhưng cần API mới, xử lý mạng chập chờn, chạm nhầm bị ghi luôn.

## Thiết kế
- `static/css/mobile.css` chỉ nạp cho màn hình điện thoại (qua thuộc tính `media`), nên máy tính không đổi.
- Một bộ checkbox duy nhất: bảng cũ được CSS biến thành thẻ, không dựng HTML thứ hai.
- `static/js/attendance.js`: đếm thay đổi (`checked` so với `defaultChecked`), hỏi khi rời trang, lưu nháp
  trong localStorage theo người dùng + ngày + ca (iOS có thể tắt app ngầm, `beforeunload` không đáng tin).
- Hợp đồng POST giữ nguyên: `present_student_ids`, `visible_student_ids`, `present_<ca>`, `late_teacher_ids`, `active_slots`.
- Lưu điểm danh giáo viên luôn bấm được, kể cả 0 thay đổi (ca được tick sẵn theo lịch vẫn cần ghi).
- PWA: `static/manifest.json`, icon vuông, `static/js/pwa.js` (hướng dẫn cài, tự tick "Ghi nhớ đăng nhập" khi chạy như app).
