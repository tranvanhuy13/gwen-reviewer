# Đề xuất: sinh test tái hiện lỗi trong PR

Trạng thái: kiến trúc Two-Plane (Control Plane tối ưu + Execution Plane opt-in qua `testcase_runner.py`) đã được triển khai cùng tài liệu này; sandbox bên ngoài (`GWEN_SANDBOX_URL`) là tùy chọn và tự động degrade về trạng thái `proposed` khi chưa cấu hình. Xem README để biết hành vi và giới hạn thực tế. Phạm vi ban đầu: Python và pytest hoặc unittest, tối đa 3 finding liên quan lỗi hành vi mỗi yêu cầu.

## Mục tiêu

Khi Gwen báo một lỗi, người review có thể xem input, kết quả mong đợi, kết quả thực tế và test tối thiểu để kiểm tra lại. Test chỉ có ý nghĩa khi kỳ vọng dựa vào yêu cầu hoặc contract đã có; AI không được tự đặt yêu cầu để khiến code thất bại.

Không cam kết mọi finding đều sinh được test. Test vượt qua cũng không chứng minh code đúng trong mọi trường hợp.

## Trải nghiệm trên PR

Lệnh riêng `@gwen testcase`, có alias `@gw testcase`; `tc` và `test` tương đương `testcase` với cả hai mention. Giữ nguyên hành vi `review` và `rv`. Lệnh mới phân tích đúng head SHA, chọn lỗi hành vi có thể tái hiện, rồi đăng một comment kết quả; không tự approve/request changes, commit test hoặc sửa code.

Mỗi finding hiển thị:

- Vị trí code và tình huống gây lỗi.
- Kỳ vọng cùng nguồn: tiêu chí trong PR, tài liệu hoặc test hiện có tại revision đã đọc.
- Test trong khối code có thể sao chép và lệnh chạy cụ thể.
- Trạng thái bằng chứng, SHA đã xét và lý do nếu chưa kiểm chứng.
- Khi đã chạy: assertion thất bại, actual/expected, tóm tắt môi trường và liên kết log đã giới hạn nội dung.

Ví dụ minh họa, không phải kết quả chạy thực tế trong repo:

````text
Test tái hiện đề xuất — chưa chạy
src/pagination.py:24 · commit abc1234

Contract: page_size phải lớn hơn 0; giá trị 0 gây ValueError.
Nguồn: docs/pagination.md tại abc1234.
Tình huống: page_size=0 đang gây ZeroDivisionError.

```python
import pytest
from pagination import paginate

def test_rejects_zero_page_size():
    with pytest.raises(ValueError):
        paginate([1], page_size=0)
```

Chạy: python -m pytest tests/test_gwen_pagination.py -q
````

Nếu không tìm được contract: ghi “Thiếu cơ sở xác định kết quả đúng”, nêu context còn thiếu; không tạo assertion khẳng định lỗi.

## Các mức bằng chứng

| Trạng thái | Điều kiện | Cách diễn đạt |
| --- | --- | --- |
| `proposed` | Đã sinh test và kiểm tra cấu trúc, chưa chạy | Test tái hiện đề xuất — chưa chạy |
| `reproduced` | Test được thu thập và chạy trên đúng head, thất bại tại assertion/hành vi đích phù hợp contract | Đã tái hiện hành vi sai trên head |
| `regression` | Cùng test và kỳ vọng: pass trên base, tái hiện lỗi trên head; contract áp dụng cho cả hai | Đã xác nhận hồi quy giữa base và head |
| `not_reproduced` | Test chạy thành công trên head | Test này chưa tái hiện được lỗi |
| `inconclusive` | Thiếu dependency, lỗi import/setup, timeout hoặc kết quả không ổn định | Chưa thể kết luận |
| `stale` | PR đã chuyển sang head khác trước khi công bố | Kết quả thuộc commit cũ |

Lỗi assertion do test sai vẫn có thể xảy ra: `reproduced` cần contract độc lập với code và kiểm tra test gọi implementation thật. Không coi exit code khác 0 bất kỳ là bằng chứng. Lỗi import khi thu thập test không được gắn nhãn tái hiện lỗi hành vi. Timeout mặc định là chưa kết luận; chỉ đánh giá lỗi hiệu năng khi có contract và phép đo phù hợp.

Nếu thử patch sửa lỗi và test pass, chỉ ghi “pass với patch đề xuất”, không gọi đó là bằng chứng hồi quy. Không sửa expected sau khi xem actual chỉ để thu được test đỏ.

## Kiến trúc theo hai giai đoạn

### Giai đoạn 1: sinh test, chưa chạy

Chạy được ngay cả khi chưa bật sandbox thực thi: webhook FastAPI xử lý qua `BackgroundTasks` (mặc định) hoặc đẩy sang worker dài hạn qua Upstash QStash (`REVIEW_TOTAL_SECONDS` mặc định 1.260 giây, bị chặn 270 giây trên Vercel; `TESTCASE_TOTAL_SECONDS` mặc định 210 giây, tối đa 600 giây, bị chặn 270 giây trên Vercel). Khi chưa cấu hình Execution Plane (`GWEN_SANDBOX_URL`), bot vẫn hoàn tất đầy đủ bước sinh và kiểm tra cấu trúc với nhãn `proposed`.

1. Xác thực webhook và ALLOWED_USERS như hiện tại, nhận diện lệnh mới.
2. Đọc PR, pin head repo/SHA và base SHA, lấy diff để tìm candidate.
3. Chuẩn hóa summary CI đúng SHA/repository, loại đúng dòng thêm mới đã được công cụ phân tích tĩnh báo lỗi. Dùng AST chọn tối đa 3 symbol còn lại, rồi lấy các đoạn source nguyên vẹn, import/helper/nơi gọi và test/fixture liên quan. Không gửi raw log, toàn bộ diff hoặc toàn bộ file cho model; thiếu summary hợp lệ không được coi là check pass.
4. Gộp candidate trong một lượt Gemini (`temperature=0`) để sinh test tối thiểu cùng nguồn contract/giả định. Model có thể yêu cầu một lần bổ sung symbol từ danh mục context đã đọc khi trả tests rỗng, hoặc thực hiện tối đa 1 lượt sửa kỹ thuật có khóa cứng contract (`Immutable Contract Lock`); không chấp nhận đường dẫn tùy ý hay sửa đổi contract/expected. Tổng tối đa 3 lượt gọi cho testcase, gồm bổ sung, sửa kỹ thuật và fallback, tắt retry SDK ở các lượt này. Nếu context chưa đủ thì nêu lý do, không đoán.
5. Validate schema, đường dẫn, kích thước và cú pháp test; bảo đảm test import code thật, không sao chép hàm nghi lỗi vào test. Kiểm tra cú pháp không đồng nghĩa chạy thành công.
6. Đọc lại head trước khi công bố. Nếu đã đổi, đánh dấu stale; không gắn kết quả vào head mới.
7. Cập nhật comment loading thành kết quả có nhãn `proposed` hoặc lý do không thể sinh test; không đăng comment lỗi thứ hai. Chỉ tạo comment thay thế nếu loading chưa tạo được hoặc đã bị xóa. Không diễn giải text từ model như kết quả runner.

Giới hạn đọc MVP: 20 file context, 100 KB/file, 60.000 ký tự source tổng; prompt chọn khoảng 24.000 ký tự fragment source đã serialize và 4.000 ký tự description theo đoạn nguyên vẹn. Symbol không vừa ngân sách được hoãn, không cắt giữa hàm. Tối đa 10.000 ký tự/test. Giữ cost guard/allowlist model, nhưng ngân sách lượt gọi testcase được tính chung cho retry/fallback/bổ sung; review thường không đổi. Đo tổng token provider báo cho mọi lượt và token/test đề xuất qua validation; thiếu metadata phải đánh dấu chưa đủ dữ liệu, không giả định bằng 0 hoặc gọi đề xuất là test hữu ích đã chạy.

### Giai đoạn 2: chạy và xác nhận

Chỉ triển khai sau khi có worker, hàng đợi và sandbox cô lập. Webhook tạo job bền vững rồi trả về; không thực thi code PR trong function Vercel đang giữ token App/API key.

- Worker nhận job gắn với repo ID, head repo ID/SHA, base SHA, request comment ID và hash bộ test. Retry không tạo nhiều comment kết quả cho cùng job; yêu cầu mới vẫn có job riêng.
- Runner dùng môi trường dùng một lần, user không đặc quyền, giới hạn CPU/RAM/process/disk và timeout. Không mount host, Docker socket hoặc secret; tắt mạng khi chạy test.
- Bước lấy source/dependency tách khỏi chạy code. Source loader chỉ đọc đường dẫn nằm trong checkout, không theo symlink thoát thư mục. Chưa hỗ trợ dependency cần build script tùy ý hoặc credential; trường hợp đó báo inconclusive.
- MVP runner chỉ hỗ trợ profile Python được cấu hình và image/dependency đã chuẩn bị. Chạy pytest/unittest qua adapter cố định, không chạy shell command do model sinh. Command trong comment được dựng từ adapter và đường dẫn đã validate.
- PR, test và dependency đều là code không đáng tin cậy. Log từ chúng không đủ để tự xác nhận trạng thái: controller ghi exit/timeout/SHA/test hash ngoài sandbox; runner không có quyền đăng kết quả lên GitHub.
- Chạy lại test head trong môi trường sạch ít nhất một lần trước khi gắn `reproduced`; khác kết quả thì inconclusive. Với regression, giữ nguyên test bytes, dependency profile và cấu hình cho base/head. Nếu API hoặc contract thay đổi có chủ đích, không kết luận regression từ pass/fail đơn thuần.
- Giới hạn đề xuất: 60 giây/lượt, tối đa 3 candidate/job, 10 phút/job và log 32 KB/candidate. Hết ngân sách ghi rõ kết quả từng candidate, dọn sandbox khi lỗi/hủy.
- Coordinator kiểm tra head hiện tại trước khi publish, sanitize/truncate log, rồi cập nhật comment. Không để nội dung log hoặc repo điều khiển coordinator.

Không mặc định dùng workflow đặc quyền hoặc runner dùng chung để chạy code từ fork. Nếu sau này chọn GitHub Actions làm runner, cần thiết kế riêng quyền, nguồn workflow và tính xác thực của kết quả trước khi triển khai.

## Contract dữ liệu đề xuất

Tách phần model sinh khỏi phần runner xác nhận:

```text
TestCaseProposal
  finding_id, path, line, explanation
  contract: {expected_behavior, source_path_or_pr_field, revision, excerpt}
  framework: pytest | unittest
  test_path, test_code, target_symbol
  assumptions[], context_files[], missing_context[]

TestCaseEvidence (chỉ controller/runner được ghi)
  job_id, finding_id, head_repository_id, head_sha, base_sha, test_hash
  status, reason
  runs[]: {revision, environment_id, collected_test_ids,
           outcome, exit_code, duration_ms, assertion_summary, log_reference}
```

`contract` có thể thiếu trong candidate chưa đủ context, nhưng candidate đó không được phát hành như test chứng minh lỗi. Trạng thái và số lần chạy không nằm trong output schema của Gemini. Không tin `status=passed/failed` trong code fence, artifact hoặc câu trả lời model.

## Điểm tích hợp và kế hoạch

| Kết quả | Module thực tế | Cách kiểm tra |
| --- | --- | --- |
| Nhận lệnh riêng, giữ quyền và lệnh review cũ | `github-app/app.py`, `tests/test_vercel_app.py` | Alias, boundary lệnh, bot/unauthorized bị bỏ qua; không chạy đồng thời hai mode vì regex mơ hồ |
| Lấy context đúng revision với giới hạn | `.github/scripts/testcase_context.py`, `.github/scripts/testcase_selection.py` | Fork/head identity, thiếu file, traversal/symlink, truncation và deadline |
| Sinh proposal có contract, gatekeeper và xuất kết quả | `.github/scripts/testcase.py` | Mock Gemini: JSON sai, thiếu contract, framework lạ, code vượt giới hạn, sửa kỹ thuật khóa contract, fallback/timeout |
| Theo dõi tiến trình theo từng request | `.github/scripts/review_progress.py` | Không cleanup nhầm comment; lỗi testcase không làm hỏng review thường |
| Runner bất đồng bộ & Execution Plane (giai đoạn 2) | `.github/scripts/job_queue.py`, `.github/scripts/testcase_runner.py` | Job retry/idempotency (QStash), ma trận H1/H2/B1 chống flaky, timeout, sandbox cleanup và sanitize log |

Không buộc thêm testcase vào `ReviewComment` ở MVP: field `body` hiện yêu cầu suggestion và `severity` đang quyết định trạng thái review. Module mới có schema riêng, có thể tái dùng các helper GitHub, ngân sách và Gemini sau khi tách phần dùng chung mà vẫn giữ contract review cũ.

## Tiêu chí nghiệm thu

1. Với PR Python có contract rõ và lỗi biên, người gọi hợp lệ nhận test gọi code thật, nguồn expected, command chạy và SHA; giai đoạn 1 luôn ghi chưa chạy.
2. Khi thiếu code, fixture hoặc contract, người dùng thấy lý do cụ thể; không có bằng chứng hoặc log giả.
3. Review thường vẫn giữ hành vi approve/request changes hiện tại; yêu cầu testcase không tự thay đổi quyết định review.
4. Giai đoạn 2: fixture head có bug tạo reproduced; base pass/head fail tạo regression chỉ khi contract tương thích; head pass tạo not_reproduced; setup fail/timeout/flaky tạo inconclusive.
5. PR đổi commit khi đang xử lý tạo stale, không bị hiểu là bằng chứng của commit mới.
6. Job lỗi hoặc hết hạn vẫn có trạng thái cuối, log giới hạn và sandbox được dọn; runner không lấy được credential của coordinator.

## Các quyết định đề xuất cần chốt trước triển khai

- Bắt đầu bằng Python, lệnh riêng và chỉ sinh test ở MVP; không cần thêm hạ tầng chạy code để thử giá trị tính năng.
- Chỉ sinh test cho lỗi hành vi có contract; bỏ qua style/readability và trường hợp cần hệ thống bên ngoài chưa mô phỏng được.
- Worker/queue/sandbox, lưu log và chính sách chi phí là dependency của giai đoạn 2; chưa chọn dịch vụ trong thiết kế này.

Nguồn đối chiếu ban đầu: `README.md`, `github-app/app.py`, `.github/scripts/review.py`, `.github/scripts/review_context.py`, `.github/scripts/review_progress.py`. Tài liệu giữ hướng phát triển giai đoạn 2; README mô tả MVP đã triển khai.
