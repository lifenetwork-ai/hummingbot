# LIFE Market Making Dashboard — Ba đề xuất API cho vận hành

## Vì sao cần cân nhắc và khi nào có thể hoãn?

**Đề nghị không dùng ba đề xuất này làm điều kiện phát hành dashboard.** Với API hiện tại, operator vẫn có thể theo dõi phiên, kiểm tra lệnh và dùng các thao tác điều khiển hiện có. Ba khoảng trống dưới đây ảnh hưởng đến cách operator xác minh tình huống trước khi hành động. Backend có thể đánh giá và triển khai từng mục độc lập.

| Ưu tiên đề xuất | Quyết định của operator | Nếu giữ nguyên API | Khi nào đáng làm |
|---|---|---|---|
| 1 · BE-01 | Kiểm tra số dư, giá đặt hay nhờ Engineering điều tra một order lỗi? | Phải đối chiếu logs khi lịch sử chỉ ghi OrderFailure. Số dư hiện tại không giải thích được lỗi trong quá khứ. | Khi operator cần tự chẩn đoán hoặc lỗi lặp lại thường xuyên |
| 2 · BE-04 | Có cần kiểm tra ngay vị thế Perp đang gần ngưỡng thanh lý? | Phải xem mark price trên OKX. Khoảng cách từ entry chỉ có giá trị tham khảo. | Trước khi dùng dashboard làm màn hình chính giám sát Perp. Có thể hoãn khi tài khoản không còn vị thế Perp. |
| 3 · BE-03 | Phiên đã Start, Switch và Stop theo trình tự nào? | Vẫn có đủ lịch sử nhưng có thể phải tải nhiều trang hoặc lọc từng loại sự kiện. | Khi các sự kiện guard thường xuyên làm chậm việc tra cứu |

Đánh giá dựa trên [source dev tại 3fe73fda9f](https://github.com/lifenetwork-ai/hummingbot/commit/3fe73fda9f25c1df73c6dbfdcfaf047517423b6e) và [OpenAPI](api/openapi.json). Chưa đo tần suất các tình huống trên production. Các ví dụ dưới đây là tình huống minh họa để kiểm thử. [PR #7](https://github.com/lifenetwork-ai/hummingbot/pull/7) theo dõi riêng việc điều tra số executor FAILED.

## BE-01 · Giải thích OrderFailure

**Vì sao cần.** Khi nhiều BUY liên tiếp thất bại, cùng một trạng thái có thể dẫn tới các bước kiểm tra khác nhau. Với bằng chứng OKX từ chối vì thiếu tiền, operator có thể kiểm tra số dư khả dụng. Nếu chưa rõ sàn đã nhận lệnh hay chưa, operator cần xác minh trạng thái lệnh trước khi hành động.

**Cách làm.** Bổ sung hai trường string nullable trên từng order trong `GET /api/v1/admin/orders` và `GET /api/v1/admin/orders/{order_id}`. Ví dụ khi OKX xác nhận thiếu tiền:

```json
{
  "failure_reason": "exchange_insufficient_funds",
  "exchange_error_code": "51008"
}
```

- Dùng [receipt đã lưu](../hummingbot/model/runtime_journal.py#L43) và [hàm xác minh phản hồi OKX](../hummingbot/connector/okx_order_status.py#L352). Chỉ trả mã sàn khi khớp client order ID và có bằng chứng từ chối. Thiếu bằng chứng ở trường nào thì trả null ở trường đó.
- Với lỗi cục bộ chỉ có trong [failure event](../hummingbot/core/event/events.py#L74), đánh giá chi phí lưu mã nguyên nhân khi ghi trạng thái. Có thể giao phần dùng receipt trước nếu việc lưu bổ sung cần migration. Tránh thêm I/O đồng bộ trên đường gửi lệnh hoặc truy vấn riêng từng order.
- FE hiển thị lý do ngắn trên danh sách và mã sàn ở chi tiết. Giữ trạng thái gốc khi thiếu dữ liệu. Không trả raw receipt hoặc exception.

**Kết quả và nghiệm thu.** Cùng một order có cùng lý do ở danh sách và chi tiết. Receipt sai ID, timeout chưa rõ kết quả và lịch sử thiếu bằng chứng không được ghi thành sàn từ chối. Trường hợp partial fill giữ nguyên số lượng đã khớp. Guard chặn trước khi tạo order vẫn được giải thích ở màn hình guard.

## BE-04 · Đánh giá khoảng cách thanh lý từ mark price

**Vì sao cần.** Với vị thế LONG có entry 100, giá thanh lý 80 và mark 82, khoảng cách từ entry là 20% nhưng khoảng cách theo mark chỉ còn 2,44%. [Dashboard hiện tại](../dashboard/src/features/overview/CapitalRiskCard.tsx#L714) đã ghi rõ mốc entry. Operator vẫn cần mở OKX để biết khoảng cách hiện tại.

**Cách làm.** Thêm `mark_price` dạng decimal string nullable cho từng vị thế trong `GET /api/v1/admin/positions`. Ưu tiên cùng [bản ghi vị thế OKX](../hummingbot/connector/okx_position_evidence.py#L335) với `liquidation_price`, dùng chung `observed_at`. Trả null nếu bản ghi thiếu giá hợp lệ. Chưa đề xuất gọi thêm API sàn hay tăng tần suất polling.

**Kết quả và nghiệm thu.** Với dữ liệu mới, đúng instrument, mark dương và giá thanh lý hợp lệ, FE tính LONG theo `(mark − liq) / mark × 100%` và SHORT theo `(liq − mark) / mark × 100%`. Giữ dấu khi chạm hoặc vượt ngưỡng. Khi giá thiếu, không hợp lệ hoặc snapshot cũ, FE báo chưa xác định được khoảng cách hiện tại. Kiểm thử cả hai chiều và bảo toàn thời điểm quan sát.

## BE-03 · Tra cứu các mốc phiên trên cùng một dòng thời gian

**Vì sao cần.** [Timeline](../dashboard/src/features/activity/SessionEventsTimeline.tsx#L139) ẩn guard của observer sau khi tải từng trang. Nếu 30 sự kiện mới nhất đều là guard, operator có thể phải tải đến trang thứ tư mới thấy mốc vận hành đầu tiên khi mỗi trang có 10 dòng. Lọc riêng từng loại sự kiện làm mất ngữ cảnh về thứ tự các bước.

**Cách làm.** Thêm một tham số tùy chọn, áp dụng trước LIMIT và đưa vào [phạm vi cursor](../hummingbot/model/mm_event.py#L212).

```http
GET /api/v1/admin/sessions/{session_id}/events?exclude_event_type=guard_changed&limit=10
```

FE dùng bộ lọc ở chế độ xem các mốc chính. Khi xem toàn bộ hoặc chọn riêng guard, FE bỏ tham số và tải lại từ đầu. Giữ nguyên [cơ chế ghi chuyển trạng thái](../hummingbot/model/mm_event.py#L161).

**Kết quả và nghiệm thu.** Với 30 guard event mới nhất và 12 sự kiện khác cũ hơn, hai trang trả lần lượt 10 và 2 dòng đúng thứ tự, không thiếu hay trùng. Cursor không dùng chéo giữa các bộ lọc. Request cũ giữ nguyên hành vi và ý nghĩa của `history_complete`.

## Câu hỏi cho Backend trước khi triển khai

1. BE-01 có thể phục vụ những nguyên nhân nào từ receipt hiện tại? Phần còn thiếu có đáng để thay đổi lưu trữ không?
2. BE-04 có lấy được mark price từ cùng snapshot cho cả LONG và SHORT mà không thêm request không?
3. BE-03 có đáng ưu tiên theo mức sử dụng thực tế? Nếu có, cách lọc trên có giữ được hiệu năng phân trang khi một phiên có nhiều guard event không?

Khi triển khai từng mục, cập nhật OpenAPI, type FE được sinh tự động, [hướng dẫn tích hợp](fe-integration.md) và test tương thích. Backend cần hỗ trợ tham số lọc trước khi FE gửi tham số mới. Giữ nguyên logic giao dịch, risk limits, Stop và Disconnect.
