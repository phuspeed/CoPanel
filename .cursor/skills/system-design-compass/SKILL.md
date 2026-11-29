---
name: system-design-compass
description: Dùng khi thêm hoặc nâng cấp module, API, cache, đồng bộ dữ liệu, hoặc khi người dùng nói system design, trade-off, chuẩn hoá kiến trúc. Không dùng để vẽ sơ đồ (archify-diagram) hay rà bảo mật (security-code-review). Use when designing or evolving architecture; not for diagrams or security reviews.
---

# Kim chỉ nam thiết kế hệ thống

Chuẩn hoá **dần** khi hệ thống lớn lên: giữ modular monolith, ghi trade-off rõ, không mở epic “áp kiến trúc Big Tech”. Khi phải đánh đổi, thứ tự là: **đúng và không mất dữ liệu → bảo mật → ít hơn / đơn giản hơn → đo được → rồi mới tốc độ**. Lõi (ngôn ngữ, CSDL, auth, hạ tầng) nên nhàm chán; cách tân một chỗ.

Nếu repo đã có skill thiết kế riêng, **skill đó được ưu tiên** khi mâu thuẫn với khung này.

## Khi nào đọc / khi bỏ qua

Đọc khi thêm hoặc nâng module; mở đường ghi mới; thêm cache, đồng bộ hay hàng đợi; đề xuất scale, tách dịch vụ, đổi nơi lưu dữ liệu; hoặc khi người dùng nói “system design”, “trade-off”, “chuẩn hoá kiến trúc”.

Bỏ qua khi chỉ sửa typo, copy UI, token giao diện, hoặc việc không chạm đường ghi / cache / sync / phân quyền.

## Mức áp trong PR này

- Tối đa **một** cải thiện kiến trúc mỗi PR, trừ khi người dùng yêu cầu nhiều hơn. Chỉ sửa luồng và file đang đụng — không “dọn nhà”.
- Áp theo **quy mô hiện tại**, không theo dự định:
  - **S** (công cụ / nội bộ, chưa có người dùng thật): checklist nhẹ, tránh over-design.
  - **M** (đã có người dùng hoặc dữ liệu thật): nhấn đường ghi, timeout/retry, cache, quan sát tối thiểu.
  - **L** (nhiều dịch vụ, SLA, dữ liệu nhạy cảm, quyền cao): mới xét circuit breaker, outbox, tách dịch vụ — khi đã có bằng chứng.
- Thay đổi nhỏ, đảo được. Việc khó hoàn tác cần người duyệt.

## Checklist

Trả lời ngắn (trong đầu hoặc 1–3 dòng PR). Vi phạm cứng → dừng hoặc hỏi người dùng. Không tối ưu hay tách hệ thống khi chưa có số đo.

1. **Idempotency.** Đường ghi (API, job, webhook, retry): gọi lại không nhân side-effect (ghi trùng, gửi trùng, tạo bản ghi kép). Ưu tiên id nghiệp vụ ổn định.
2. **Ranh giới nhất quán.** Trong một đơn vị dữ liệu (một tài khoản, một bản ghi, một giao dịch): thống nhất mạnh cho số liệu và trạng thái lõi. Giữa thiết bị hoặc bản sao, eventual được — nhưng không lấy “ghi đè theo đồng hồ client” làm nguồn sự thật. **Không** gọi HTTP, hàng đợi hay LLM **bên trong** transaction CSDL; commit xong mới phát sự kiện / gọi ngoài.
3. **Một nguồn sự thật.** Mỗi loại dữ liệu có một nơi gốc. Module mới không giả định một CSDL dùng chung “cho dễ scale”, cũng không biến CSDL thành thư viện dùng chung giữa các dịch vụ.
4. **Cache có vòng đời.** Mọi mục cache có TTL hữu hạn và cách vô hiệu hoá đã nghĩ (TTL / sự kiện / phiên bản). Cache chết hoặc lỗi → đọc nguồn, không trả 500. Không cache dữ liệu cá nhân, bí mật, hay phản hồi 5xx.
5. **Monolith trước.** Mặc định một đơn vị triển khai, chia module trong cùng cây mã. Chưa tách dịch vụ nếu chưa có CI/CD cho từng phần, cách lần lỗi xuyên phần (trace hoặc log đủ), và người trực khi sự cố — cộng bằng chứng tải, đội hoặc cách ly.
6. **Đồng bộ và tác động ngoài.** Hai nơi ghi (client + server, hoặc hai bản sao): có id, trạng thái đồng bộ, hoặc hàm gộp; không REPLACE toàn bộ bản ghi cấu hình. Trước tác động khó đảo (ghi ra hệ ngoài, áp cấu hình máy chủ): ghi nhận ý định / trạng thái rồi mới gọi; timeout sau khi đã gửi là “chưa biết kết quả”, phải đối chiếu, không retry mù.
7. **Timeout, retry, giới hạn đồng thời.** Mọi lời gọi ra ngoài (HTTP, CSDL, hàng đợi) có timeout tường minh. Retry chỉ lỗi tạm (timeout, kết nối, 5xx, 429) và chỉ thao tác idempotent; backoff có jitter; **một** tầng retry. Không chạy song song không giới hạn trên danh sách lớn.
8. **Quan sát trước khi scale.** Trước khi thêm máy, CSDL hay hàng đợi: nêu metric sẽ nhìn (lỗi, độ trễ, kích thước hàng đợi, dung lượng). Log đủ để lần sự cố (có id nghiệp vụ), không ghi bí mật hay dữ liệu cá nhân thừa.
9. **Trade-off viết ra.** Được gì / mất gì (độ phức tạp, rủi ro dữ liệu, chi phí vận hành). PR thường: 1–3 dòng. Quyết định **khó đảo** (đổi nguồn sự thật, tách dịch vụ, đổi hợp đồng dữ liệu): bản ghi ngắn kiểu ADR — vấn đề, ≥ 2 phương án (kể cả giữ nguyên), quyết định, hệ quả, điều kiện đọc lại.

## Khi đụng… hỏi gì

| Vùng | Hỏi | Hướng tốt | Tránh |
|---|---|---|---|
| REST / lệnh ghi | Retry có nhân tác động? Có timeout? | Khoá idempotent hoặc re-POST an toàn | Coi mỗi lần gọi là duy nhất |
| Đổi trạng thái có tranh chấp | Hai client cùng ghi? | Transaction hoặc ràng buộc duy nhất | Chỉ chặn ở UI |
| Realtime / push | Phát trước khi lưu xong? Trùng tin? | Phát sau commit; khử trùng; không retry 4xx | Emit rồi mới commit |
| Cache | Sửa xong còn bản cũ? | Invalidate hoặc TTL; mất cache thì về nguồn | Cache vô hạn; cache dữ liệu cá nhân |
| Danh sách lớn | Có trần? | Cursor / phân trang; giới hạn mặc định | Dump toàn bộ |
| Gọi hệ ngoài | Timeout? TLS? | Timeout + backoff; không tin dữ liệu ngoài là lệnh | Gọi không timeout; retry mù |
| Quyền | Kiểm ở API? | Kiểm phía server | Chỉ ẩn nút |
| File / đường dẫn | Client đưa path tuỳ ý? | Allowlist | Path traversal |
| Backup | Đã khôi phục thử? | Chỉ tính backup khi restore đã chạy | “Có dump” chưa mở ra |
| Log / lỗi | Lần sau debug được? | Log có id; vài metric lõi | Nuốt lỗi; log secret |

## Không đề xuất sớm

- Microservice, message bus, GraphQL thay toàn bộ, event sourcing “cho đúng chuẩn”
- Shard, replica hoặc tách CSDL khi chưa đo bottleneck
- Cache phía client làm nguồn sự thật của trạng thái lõi
- Tối ưu hoặc tách hệ khi chưa có số
- Học và vá cả catalog thiết kế trong một PR


## Gợi ý khi áp cho panel máy chủ Linux

Các ví dụ thuộc phạm vi skill này — không thay checklist trên: ghi unit systemd, file nginx/php-fpm, lệnh apt, ranh giới quyền (user panel → root), và hoàn tác thay đổi cấu hình. Thao tác khó đảo (sudoers, firewall, ghi đè file prod) cần bản cũ / ý định rồi mới áp; rollback là khôi phục file hoặc unit trước đó, không phải “ghi lại cho xong”.

## Quan hệ với skill khác

- `archify-diagram` — khi người dùng *xin vẽ* sơ đồ; skill này không đòi sơ đồ.
- `security-code-review` — rà chiếm quyền, inject mã độc, leo quyền.
- `release-checklist` — sẵn sàng phát hành (backup đã restore, rollback, smoke).
- `session-handover` — bàn giao phiên.

## Ghi chú PR (khi đụng kiến trúc)

- Tiêu chí nào áp dụng
- Trade-off đã chọn
- Việc cố ý **không** làm (ví dụ: không tách dịch vụ)
