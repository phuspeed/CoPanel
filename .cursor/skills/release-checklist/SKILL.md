---
name: release-checklist
description: Dùng khi chuẩn bị phát hành, deploy, cắt bản, hoặc kiểm sẵn sàng lên production — checklist theo quy mô S/M/L (backup, rollback, migration, secrets, smoke test). Use when releasing, deploying, tagging, or checking release readiness.
---

# Checklist sẵn sàng phát hành

Dùng trước khi cắt bản, deploy production, phát hành exe/extension, hoặc khi người dùng hỏi "đã sẵn sàng lên chưa". Không dùng cho mọi PR nhỏ. Không cài X-Templates vào dự án; đây là checklist rút gọn.

**MUST** thiếu → không phát hành. **SHOULD** thiếu → được phát hành nếu ghi nợ + hạn. **N/A** cần lý do một dòng. "Trông ổn" không tính đạt — cần lệnh, ngày diễn tập, hoặc `file:dòng`.

## 0. Chọn quy mô theo hiện trạng (không theo dự định)

| Thang | Khi nào | Ví dụ |
|---|---|---|
| **S** | Công cụ cá nhân, app nhỏ, chưa phục vụ người dùng/dữ liệu thật | CLI hoặc công cụ nội bộ, bản thử |
| **M** | Đã có người dùng thật hoặc dữ liệu thật | Web app trên VPS |
| **L** | Nhiều dịch vụ, SLA, dữ liệu nhạy cảm, hoặc hệ thống quyền root / control plane | Linux control panel chạy service root |

Lên M/L ngay trước lần phát hành đầu cho người dùng thật. Đánh dấu từng mục MUST/SHOULD của thang đã chọn; mục không áp dụng ghi N/A.

## 1. Cổng chất lượng (mọi thang)

- Chạy đúng lệnh có sẵn của repo (test, lint, typecheck, build). Không suy lệnh từ văn xuôi nếu repo đã khai.
- Không skip/disable test, không hạ ngưỡng để xanh.
- Không bí mật trong diff hay repo: `.env` đã gitignore; `git diff` không chứa `password|secret|api_key|token`.
- Đổi API hoặc schema → cập nhật hợp đồng/CHANGELOG và có đường lùi (mục 3–4).

## 2. Phiên bản và ghi chú

- Số phiên bản rõ (SemVer khi phù hợp), khớp tag/`VERSION`/manifest.
- Tag đã phát hành là bất biến: lỗi thì ra bản mới, không dời tag.
- `CHANGELOG.md` (Added/Changed/Fixed/Security, ngày): SHOULD ở S, MUST ở M/L. Ghi chú cho người dùng tách khỏi git log khi có user ngoài đội (SHOULD).
- Artefact kèm SHA-256: SHOULD ở S, MUST ở M/L.
- App tự báo phiên bản (log khởi động hoặc `/version`): SHOULD ở M, MUST ở L.

- Nếu bản này nâng runtime hay thư viện: chỉ bản **ổn định** (không alpha/rc trừ khi đã ghi lý do); vá bảo mật làm trước. Major thì đọc changelog upstream, chạy đủ cổng mục 1, và có đường lùi (revert / giữ runtime cũ). Không hạ ngưỡng hay ghim ngược im lặng.

## 3. Backup và rollback

Backup chưa khôi phục thử thì coi như chưa có backup. Replica không thay backup (xoá nhầm sẽ lan).

- **S — MUST:** Có bản dump/snapshot hoặc artefact bản trước, **đã mở hoặc khôi phục thử được ít nhất một lần** (máy dev cũng được); biết lệnh khôi phục/cài lại. Bản chưa từng restore không tính là đã có backup.
- **M — MUST:** Backup tự động, lưu tách khỏi máy prod; đã restore thử ít nhất một lần (ghi ngày + thời gian); kế hoạch rollback deploy (artefact/image cũ) đã viết lệnh cụ thể.
- **L — MUST:** Như M, thêm PITR hoặc tương đương nếu có CSDL giao dịch; snapshot/restore-point trước migration; quyền xoá backup tách khỏi quyền ghi; diễn tập định kỳ (quý hoặc thường hơn).
- Sau deploy nếu production lỗi: **rollback hoặc tắt cờ trước**, tìm nguyên nhân sau. Không tự chạy lệnh phá dữ liệu thật — đề xuất rồi chờ người.

## 4. Migration CSDL (chỉ khi đổi schema/dữ liệu)

- File migration có phiên bản trong repo; **không sửa** file đã áp lên môi trường chung — sửa bằng migration mới.
- Expand/contract: thêm cấu trúc mới → code tương thích hai phía → backfill → xoá cũ ở bản sau. Không đổi tên/kiểu cột tại chỗ.
- Đường lùi đã chạy thử, hoặc ghi rõ "lùi = restore backup" kèm bản backup.
- **M/L — MUST:** backup/snapshot mới trước khi chạm dữ liệu production.
- **L — MUST:** `lock_timeout` ngắn; index tạo không khoá lâu; backfill theo lô, lũy đẳng; migration chạy tách khỏi lúc khởi động app.
- Agent không tự áp migration lên dữ liệu người dùng thật.

## 5. Bí mật và cấu hình

- Không bí mật trong repo, image, log, hay tham số dòng lệnh (`ps` đọc được).
- Có `.env.example` đủ biến (giá trị giả); `.env` / `*.pem` / `*.key` nằm trong `.gitignore`.
- Cấu hình validate lúc khởi động: thiếu/sai thì thoát ≠ 0, nêu tên biến, không in giá trị bí mật.
- Mặc định an toàn: `DEBUG` tắt, không bind `0.0.0.0` khi chưa có auth, TLS verify bật.
- **M/L — MUST:** bí mật prod đi qua env/secret store của máy, không hard-code; đổi cấu hình prod có dấu vết (ai, khi nào) và đảo được.

## 6. Log và giám sát

- **Mọi thang — MUST:** không nuốt lỗi; phản hồi cho user không lộ stack/SQL/đường dẫn nội bộ; không ghi mật khẩu, token, chuỗi kết nối vào log.
- **M — MUST:** log đủ để lần sự cố (thời gian, mức, thông điệp; nên có request id); lỗi `ERROR` có chỗ xem hoặc cảnh báo; health check đơn giản.
- **L — MUST:** `/healthz` (sống) và `/readyz` (phụ thuộc chính); phiên bản trong log khởi động; đã thử kích hoạt cảnh báo tới đúng kênh; metric cơ bản (lỗi, latency hoặc tương đương).

## 7. Bảo mật tối thiểu

Không lặp lại bài review sâu. Sanity trước phát hành:

- Quyền kiểm ở server (không chỉ ở UI); helper nâng quyền (sudoers, polkit, service root) chỉ nhận **hành động định sẵn + tham số đã validate** — cấm `exec "$@"` / `sh -c` lệnh tuỳ ý.
- Không nới cổng, tắt auth, hay bỏ verify để "cho lên được".
- Web app, panel, hoặc service chạy root: chạy skill `security-code-review` (SHOULD ở M, MUST ở L) và ghi kết quả tóm tắt vào báo cáo. Không quét máy không thuộc quyền sở hữu.

## 8. Smoke sau deploy

- SHOULD ở S, MUST ở M/L.
- Kiểm: dịch vụ lên, phiên bản khớp bản vừa phát, luồng chính (đăng nhập + một thao tác quan trọng).
- Có tiêu chí lùi trong cửa sổ theo dõi ngắn (lỗi tăng, health đỏ → rollback).
- Đã có CI/CD thì không deploy tay bỏ pipeline, trừ sự cố có ghi chú.
- Khi giải nén hoặc cập nhật lên máy chủ (VPS/NAS): **không ghi đè** `.env`, `data/`, `uploads/`, `docker-compose.yml` (và file cấu hình prod tương đương), trừ khi người dùng yêu cầu rõ.

## 9. Desktop / PyInstaller

- Phiên bản hiện trong UI hoặc `--version`, khớp tag.
- **MUST:** không nhúng `.env`, khoá, mật khẩu vào bundle; smoke trên **bản đã build** (không chỉ chạy file `.py`); kèm SHA-256; dữ liệu người dùng để ngoài bundle (`%APPDATA%` / tương đương).
- Token/mật khẩu lưu keychain nếu có, không plaintext trong config.
- **SHOULD (M/L):** ký mã (Authenticode); build phát hành từ CI, không chỉ máy cá nhân.
- Có auto-update: chỉ cài bản chữ ký hợp lệ, không cho hạ cấp.
- Packer kiểu UPX: cân nhắc cảnh báo giả của antivirus.
- Helper nâng quyền: cùng luật mục 7.

## 10. Chrome / trình duyệt mở rộng

- Số phiên bản trong `manifest` khớp changelog / trang store.
- Quyền xin tối thiểu, giải thích vì sao cần.
- **MUST:** không nhúng API key/secret trong mã tiện ích; thử trên profile sạch (cài, luồng chính, reload sau cập nhật).
- CSP chặt; không `eval` hay kéo script remote tuỳ ý nếu không cần (SHOULD: cấm hẳn).

## 11. Sẵn sàng sự cố (nhẹ)

- **S:** biết cách chạy lại hoặc cài bản cũ.
- **M/L — SHOULD:** runbook ngắn (rollback, restore, chỗ xem log, ai liên hệ). Sau sự cố: nguyên nhân có bằng chứng, việc khắc phục ưu tiên thêm test hoặc cảnh báo — không đổ lỗi.

## Báo cáo

```
# Phát hành <tên> v<VERSION> — <YYYY-MM-DD> — quy mô S/M/L
Commit/tag: <SHA hoặc tag>
Cổng chất lượng: `<lệnh>` → exit <n>
Backup: lần restore thử <ngày, mất bao lâu> / N/A: <lý do>
Unpack máy chủ: không đè .env/data/uploads/compose? / N/A: <lý do>
Rollback: <lệnh hoặc artefact bản trước>
Migration: không | có — đường lùi: <…>
Secrets/cấu hình: sạch? validate lúc khởi động?
Log/giám sát: <health, cảnh báo nếu M/L>
Bảo mật: đã chạy security-code-review? tóm tắt / N/A
Smoke: các bước + kết quả
Phụ thuộc: không bump | đã nâng <tên, bản> — đường lùi: <…>
SHOULD còn nợ: <mục — hạn>
KẾT LUẬN: GO / NO-GO
```

NO-GO nếu bất kỳ MUST thiếu hoặc FAIL. Không tự merge/phát hành nếu người dùng chưa bảo làm việc đó.
