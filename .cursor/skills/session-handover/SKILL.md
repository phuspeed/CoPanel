---
name: session-handover
description: Dùng khi kết thúc phiên, bàn giao cho agent/phiên sau, hoặc bắt đầu việc còn dở — ghi và đọc docs/HANDOVER.md để tiếp tục không phải đọc lại toàn bộ. Use when handing off a session, winding down, or resuming unfinished work.
---

# Bàn giao phiên

Mục đích: phiên hoặc agent sau chỉ cần đọc **một file ngắn** là tiếp được, không phải đọc lại cả transcript hay git log.

## File quy ước

Dùng `docs/HANDOVER.md` (tạo thư mục `docs/` nếu chưa có). Giữ ngắn — khoảng một hai màn hình, tốt nhất dưới 8 KB. Không ghi secret, token, nội dung `.env`, hay dữ liệu người dùng thật.

Nếu repo **đã có** `PROGRESS.md` (hoặc file bàn giao khác) đóng đúng vai trò này thì dùng file đó, **không** tạo thêm file thứ hai.

Lịch sử dài để `CHANGELOG.md` hoặc git log — không nhồi vào file bàn giao.

Mẫu chép sẵn: `HANDOVER.template.md` cạnh skill này.

## Nội dung (đủ 6 mục, không thêm mục trang trí)

```markdown
# HANDOVER — <tên dự án>

Cập nhật: <YYYY-MM-DD HH:mm, múi giờ Asia/Saigon> · Nhánh: <nhánh> · Commit: `<SHA>`

## Mục tiêu
<Một đoạn: đang làm gì, thế nào là xong.>

## Hiện trạng
- Đã xong: <file, PR, hành vi>
- Dở ở đâu: <file / bước dừng>
- Việc chưa commit: <không | mô tả + file>
- Kiểm lần cuối: `<lệnh>` → <kết quả, lúc nào>
- Chặn bởi người: <không | câu hỏi>

## Quyết định
- <YYYY-MM-DD> <quyết định> — lý do: <…> — ADR: docs/adr/<NNNN>-… (nếu có)

## Việc còn mở
1. <việc> — cách kiểm: `<lệnh>` hoặc tiêu chí cụ thể
2. …

## Cách kiểm
`<lệnh hoặc bước xác nhận trạng thái hiện tại>`

## Bước tiếp theo
<Một việc cụ thể để phiên sau làm ngay.>
```


## Quyết định

- Mỗi quyết định một dòng: **ngày + nội dung + lý do**. Thiếu lý do thì phiên sau dễ làm ngược.
- Không sửa dòng đã ghi. Đổi ý: thêm dòng mới, ghi "thay cho quyết định <ngày>".
- Quyết định kiến trúc/công nghệ lớn: viết ADR trong `docs/adr/` (nếu dự án dùng) rồi trỏ từ đây. Việc nhỏ không cần ADR.
- Không lập sổ task/evidence/decision riêng trừ khi repo đã có — gộp vào file này.

## Khi nào viết hoặc cập nhật

- Cuối phiên còn việc dở, trước khi dừng vì hết thời gian/token, hoặc khi người dùng nói "bàn giao" / "dừng ở đây" / "tiếp tục sau".
- Sau một quyết định đổi hướng, hoặc khi mở PR/việc lớn chưa xong.
- Việc đã merge và không còn việc mở: cập nhật thành "không còn việc dở" (mục tiêu đã đạt, bước tiếp theo: không) — hoặc xoá file nếu đội không muốn giữ file rỗng.
- Không cần viết khi chỉ trả lời một câu, không đụng repo.

## Kết phiên

1. Dừng ở **điểm an toàn gần nhất**: test xanh, hoặc WIP rõ ràng. Tránh để file nửa chừng phá build; nếu bắt buộc thì ghi rõ trong Hiện trạng.
2. Cập nhật `docs/HANDOVER.md` (đủ 6 mục, SHA thật của commit hiện tại).
3. Commit `docs(handover): <ngày hoặc việc>` khi file thuộc repo và thay đổi đáng giữ. Không ép commit nếu người dùng không muốn ghi vào git.
4. Trả lời ngắn: đã xong gì, dở ở đâu, câu hỏi cần họ quyết (nếu có).

## Bắt đầu phiên

1. Đọc `docs/HANDOVER.md` (hoặc file bàn giao đang dùng) **trước** khi khám phá rộng.
2. Đối chiếu nhanh: nhánh, `git status`, SHA còn khớp không. Chạy mục **Cách kiểm** nếu lệnh vẫn còn đúng.
3. Không làm lại việc đã ghi là xong, trừ khi có bằng chứng ngược (test đỏ, file mất, SHA khác).
4. Làm đúng **Bước tiếp theo**; nếu ngữ cảnh đã đổi, ghi lại trước khi đi hướng khác.
5. Trước khi kết thúc phiên, cập nhật lại file.

## Không làm

- Không chép transcript, log CI đầy đủ, hay toàn bộ diff vào file.
- Không ghi bí mật hay dẫn đường tới file credential.
- Không bắt phiên sau đọc hàng chục tài liệu "cho chắc" — chỉ trỏ file thật sự cần (ADR, PR, runbook).
- Không tạo khung nhiều tầng kiểm chéo hay vòng agent đối kháng chỉ để bàn giao.
