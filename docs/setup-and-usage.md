# Hướng dẫn cài đặt, sử dụng và cấu hình người dùng trigger Gwen

Tài liệu này hướng dẫn chi tiết cách cài đặt, triển khai, vận hành Gwen và cách thay đổi danh sách tài khoản GitHub được phép kích hoạt (trigger) bot trên Pull Request.

---

## 1. Cài đặt và triển khai hệ thống

### 1.1. Chuẩn bị

- **Python 3.12** (nếu chạy cục bộ hoặc phát triển).
- **Gemini API Key** tạo từ Google AI Studio (`GEMINI_API_KEY`).
- **GitHub App** đã tạo trên tài khoản/tổ chức GitHub của bạn.
- *(Tùy chọn)* **Upstash Redis REST** để dùng chung khóa concurrency/chống trùng job và cooldown model giữa các instance.
- *(Tùy chọn)* **Upstash QStash + Google Cloud Run** để tách worker dài hạn, bỏ giới hạn 300 giây của Vercel và bật Auto-CI Review.

### 1.2. Tạo và cấu hình GitHub App

1. Vào **GitHub → Settings → Developer settings → GitHub Apps → New GitHub App**.
2. Đặt tên hiển thị (ví dụ **Gwen**), điền **Webhook URL**:
   ```text
   https://<domain-trien-khai>/webhook
   ```
   Bật **SSL verification** và tạo một chuỗi bí mật cho **Webhook secret** (dùng cho `GITHUB_WEBHOOK_SECRET`).
3. Cấp **Repository permissions**:

   | Quyền | Mức truy cập | Mục đích |
   | --- | --- | --- |
   | Contents | Read-only | Đọc source code, diff và `.gwen.json` |
   | Issues | Read and write | Đọc comment gọi bot, quản lý comment tiến trình và reaction |
   | Pull requests | Read and write | Đọc thông tin PR, đăng Pull Request Review và inline suggestions |
   | Actions | Read-only | Đọc báo cáo CI dạng text từ Actions artifacts |
   | Checks | Read-only | *(Tùy chọn cho Auto-CI Review)* Kiểm tra toàn bộ CI checks đã pass trên `head_sha` |

4. Đăng ký **Subscribe to events**:
   - Bắt buộc: **Issue comment**.
   - Nếu bật Auto-CI Review (`auto_review.enabled: true`): đăng ký thêm **Check suite** và **Pull request**.
5. Tạo và tải **Private key (`.pem`)**, lưu **App ID** (`GITHUB_APP_ID`), sau đó **Install App** vào các repository cần dùng.

### 1.3. Chạy và kiểm thử cục bộ

1. Cài dependencies:
   ```sh
   python -m pip install -r requirements.txt
   ```
2. Tạo file biến môi trường từ mẫu [github-app/.env.example](../github-app/.env.example):
   ```sh
   cp github-app/.env.example .env
   ```
   Điền các biến bắt buộc (`GEMINI_API_KEY`, `ALLOWED_USERS`, `GITHUB_APP_ID`, `GITHUB_WEBHOOK_SECRET`, `GITHUB_APP_PRIVATE_KEY`).
3. Chạy server FastAPI cục bộ:
   ```sh
   uvicorn app:app --host 0.0.0.0 --port 8080 --reload
   ```
4. Kiểm tra dịch vụ hoạt động:
   ```sh
   curl http://localhost:8080/health
   # Kết quả kỳ vọng: {"status":"ok","model":"gemini-4-hydrogen"}
   ```
5. Chạy bộ kiểm thử & CI checks cục bộ:
   ```sh
   python -m pip install -r requirements-dev.txt
   python scripts/run_ci_checks.py
   ```

### 1.4. Triển khai lên Vercel (Serverless mặc định)

1. Import repository vào Vercel với **Root Directory** là gốc repo và framework **FastAPI** (không đặt Dockerfile, Build Command hay Output Directory).
2. [app.py](../app.py) sẽ nạp ứng dụng từ [github-app/app.py](../github-app/app.py), còn [vercel.json](../vercel.json) đóng gói các module trong `.github/scripts/*.py` với giới hạn function 300 giây (ngân sách xử lý review/testcase tự động chặn ở 270 giây).
3. Khai báo các biến môi trường trong **Project Settings → Environment Variables** (bảng mục 1.6), sau đó **Redeploy**.
4. Kiểm tra `GET https://<domain-vercel>/health` trả về `{"status":"ok",...}` và đảm bảo Deployment Protection không chặn request từ GitHub Webhook.

### 1.5. Triển khai Worker dài hạn (Google Cloud Run + Upstash QStash)

Phù hợp khi PR lớn cần dùng trọn ngân sách `REVIEW_TOTAL_SECONDS=1260` hoặc muốn bật hàng đợi bền vững/retry/Auto-CI Review:

1. Build và push Docker image từ [github-app/Dockerfile](../github-app/Dockerfile):
   ```sh
   docker build -f github-app/Dockerfile -t REGION-docker.pkg.dev/PROJECT_ID/gwen/gwen-reviewer:latest .
   docker push REGION-docker.pkg.dev/PROJECT_ID/gwen/gwen-reviewer:latest
   ```
2. Cập nhật image và biến môi trường/Secret Manager trong [deploy/cloudrun-service.yaml](../deploy/cloudrun-service.yaml) (`timeoutSeconds: 1800`), rồi triển khai:
   ```sh
   gcloud run services replace deploy/cloudrun-service.yaml --region <REGION>
   ```
3. Cấu hình thêm nhóm biến QStash (`QSTASH_TOKEN`, `QSTASH_WORKER_URL=https://<cloudrun-url>/internal/worker`, `QSTASH_FAILURE_CALLBACK_URL=https://<cloudrun-url>/internal/dlq`, `QSTASH_CURRENT_SIGNING_KEY`, `QSTASH_NEXT_SIGNING_KEY`) và Upstash Redis trên cả webhook receiver và worker.

### 1.6. Bảng biến môi trường chính

| Biến | Bắt buộc | Mặc định | Mô tả |
| --- | --- | --- | --- |
| `GEMINI_API_KEY` | Có | — | API key Google AI Studio |
| `GITHUB_APP_ID` | Có | — | ID của GitHub App |
| `GITHUB_WEBHOOK_SECRET` | Có | — | Secret dùng xác thực chữ ký `X-Hub-Signature-256` |
| `GITHUB_APP_PRIVATE_KEY` | Có | — | Nội dung khóa `.pem` của GitHub App (có thể giữ `\n` dạng escape) |
| `ALLOWED_USERS` | Nên cấu hình | `tranvanhuy13` | Danh sách GitHub username được phép trigger bot, cách nhau bằng dấu phẩy |
| `GEMINI_MODEL` | Không | `gemini-4-hydrogen` | Model ưu tiên cho lệnh review |
| `GEMINI_TESTCASE_MODEL` | Không | `gemini-3.8-flash` | Model ưu tiên cho lệnh testcase |
| `REVIEW_TOTAL_SECONDS` | Không | `1260` | Ngân sách tổng (giây) cho review (bị chặn `270` trên Vercel) |
| `TESTCASE_TOTAL_SECONDS` | Không | `210` | Ngân sách tổng (giây) cho testcase (tối đa `600`, chặn `270` trên Vercel) |
| `UPSTASH_REDIS_REST_URL` / `UPSTASH_REDIS_REST_TOKEN` | Không | — | Redis REST cho `JobAdmission`, cooldown model và `AutoReviewState` |
| `GWEN_JOB_MAX_CONCURRENCY` | Không | `2` | Số job review + testcase tối đa chạy song song trong cùng namespace Redis |
| `QSTASH_TOKEN` / `QSTASH_WORKER_URL` / `QSTASH_FAILURE_CALLBACK_URL` | Không | — | Đẩy job sang hàng đợi bền vững Upstash QStash và DLQ |
| `QSTASH_CURRENT_SIGNING_KEY` / `QSTASH_NEXT_SIGNING_KEY` | Khi dùng QStash | — | Khóa xác thực chữ ký `Upstash-Signature` trên worker và DLQ |
| `GWEN_SANDBOX_URL` / `GWEN_SANDBOX_TOKEN` | Không | — | Execution Plane sandbox cô lập để thực thi kiểm chứng testcase (Phase 2) |

---

## 2. Sửa tên người dùng được phép trigger bot

Gwen kiểm tra quyền người gọi lệnh thủ công dựa trên biến môi trường `ALLOWED_USERS` trong [github-app/app.py](../github-app/app.py):

```python
ALLOWED_USERS = {
    u.strip().lower()
    for u in os.getenv("ALLOWED_USERS", "tranvanhuy13").split(",")
    if u.strip()
}
```

### Quy tắc định dạng

- Nhập **GitHub username (login)** — phần hiển thị trong URL `https://github.com/<username>`, **không** dùng tên hiển thị (Display Name), **không** dùng email và **không** thêm ký tự `@`.
- Nhiều người dùng được ngăn cách bằng dấu phẩy `,` (khoảng trắng quanh dấu phẩy được tự động bỏ qua).
- Không phân biệt chữ hoa/chữ thường (`Alice` và `alice` đều hợp lệ).
- Tài khoản có `type == "Bot"` luôn bị bỏ qua kể cả khi thêm tên vào `ALLOWED_USERS`.

Ví dụ hợp lệ:

```env
ALLOWED_USERS=nguyen-van-a,tran-thi-b,dev-lead
```

### Cách 1: Đổi qua biến môi trường (Khuyến nghị — không cần sửa code)

#### Trên Vercel

1. Mở project trên Vercel Dashboard → **Settings → Environment Variables**.
2. Tìm biến `ALLOWED_USERS` (hoặc tạo mới nếu chưa có), nhập danh sách username mới (ví dụ `alice,bob`).
3. Chọn các môi trường áp dụng (**Production**, **Preview**, **Development**) và nhấn **Save**.
4. Vào tab **Deployments** → chọn bản deploy mới nhất → **Redeploy**.

> **Lưu ý:** `ALLOWED_USERS` được nạp một lần khi ứng dụng khởi động, vì vậy **bắt buộc Redeploy** sau khi sửa biến môi trường trên Vercel để giá trị mới có hiệu lực.

#### Trên Google Cloud Run

Cập nhật biến môi trường (tạo revision mới tự động):

```sh
gcloud run services update gwen-reviewer \
  --region <REGION> \
  --update-env-vars "ALLOWED_USERS=alice,bob"
```

Nếu quản lý qua manifest [deploy/cloudrun-service.yaml](../deploy/cloudrun-service.yaml) hoặc Secret Manager, cập nhật giá trị tại đó rồi chạy lại `gcloud run services replace`.

#### Khi chạy Docker hoặc cục bộ

- Với file `.env`: sửa dòng `ALLOWED_USERS=alice,bob` và khởi động lại `uvicorn`.
- Với Docker:
  ```sh
  docker run -p 8080:8080 -e ALLOWED_USERS="alice,bob" --env-file .env gwen-reviewer:latest
  ```

### Cách 2: Đổi giá trị mặc định trong mã nguồn (khi fork repo)

Nếu bạn tự duy trì bản fork riêng và muốn đổi username mặc định khi không khai báo biến môi trường:

1. Mở [github-app/app.py](../github-app/app.py), sửa giá trị fallback của `os.getenv("ALLOWED_USERS", "tranvanhuy13")` thành username mặc định của bạn.
2. Cập nhật dòng `ALLOWED_USERS=...` trong [github-app/.env.example](../github-app/.env.example) cho đồng bộ.
3. Chạy lại `python scripts/run_ci_checks.py` (cập nhật các test liên quan nếu có test kiểm tra giá trị mặc định).

---

## 3. Hướng dẫn sử dụng hệ thống

### 3.1. Các lệnh gọi thủ công trên Pull Request

Comment trực tiếp trên Pull Request (tạo **comment mới**, không sửa comment cũ) bằng tài khoản có trong `ALLOWED_USERS`:

| Mục đích | Lệnh hợp lệ | Ví dụ |
| --- | --- | --- |
| Review PR & đề xuất sửa code | `/gwen review`, `/gwen rv`, `/gw review`, `/gw rv` | `Nhờ /gw rv giúp PR này` |
| Sinh testcase tái hiện lỗi | `/gwen testcase`, `/gwen tc`, `/gwen test`, `/gw testcase`, `/gw tc`, `/gw test` | `/gwen tc` |
| Sinh testcase cho file/symbol cụ thể | `/gw tc <path.py>` hoặc `/gw tc <path.py>:<symbol>` | `/gw tc src/pagination.py:paginate` |

Quy tắc nhận lệnh:
- `/gwen` và `/gw` là hai alias tương đương, không phân biệt chữ hoa/thường.
- Giữa alias và lệnh phải có ít nhất một dấu cách hoặc tab trên **cùng một dòng**.
- Nếu comment có nhiều lệnh hợp lệ, chỉ lệnh hợp lệ **đầu tiên** được xử lý.
- Nếu tag `/gwen`/`/gw` nhưng thiếu hoặc sai tên lệnh (ví dụ `/gw tcc`), bot trả lời hướng dẫn cú pháp mà không gọi Gemini.
- Biến `TRIGGER_KEYWORD` cũ đã bị loại bỏ và không còn tác dụng.

### 3.2. Theo dõi tiến trình và đọc kết quả

1. **Xác nhận tiếp nhận:** Gwen thả reaction 👀 vào chính comment gọi bot và tạo một comment loading có hoạt ảnh trạng thái.
2. **Kết quả Review (`review` / `rv`):**
   - Gwen đăng **Pull Request Review** với tiêu đề **Gemini Code Review**, gồm phần tổng kết và các nhận xét inline phân loại `BLOCKER` hoặc `SUGGESTION` (kèm khối `suggestion` để commit nhanh trên GitHub).
   - Không có `BLOCKER` → gửi trạng thái **Approve** (`APPROVE`) và thả reaction 🎉 lên review vừa đăng.
   - Có ít nhất một `BLOCKER` → gửi **Request changes** (`REQUEST_CHANGES`) và thả reaction 😕 lên review vừa đăng.
   - Comment loading được tự động xóa sau khi đăng review thành công.
3. **Kết quả Testcase (`testcase` / `tc` / `test`):**
   - Comment loading được cập nhật trực tiếp thành tối đa 3 test đề xuất (pytest/unittest), kèm `target_symbol`, nguồn contract, đường dẫn lưu và lệnh chạy.
   - Khi chưa bật Execution Plane sandbox, kết quả có nhãn **Test đề xuất — chưa chạy** (`proposed`).
   - Khi đã bật sandbox (`GWEN_SANDBOX_URL`), bot đăng bản đề xuất trước rồi tự động cập nhật nhãn bằng chứng thật (`reproduced`, `regression`, `not_reproduced`, `inconclusive`, hoặc `stale`).

### 3.3. Cấu hình tùy chọn `.gwen.json` trong repository đích

Bạn có thể tạo file `.gwen.json` ở thư mục gốc của repository đích để tùy chỉnh đường dẫn sinh testcase hoặc bật Auto-CI Review:

```json
{
  "testcase": {
    "working_directory": ".",
    "source_root": "src",
    "test_root": "tests",
    "python_profile": "3.12"
  },
  "auto_review": {
    "enabled": true,
    "allow_approve": false,
    "auto_testcase_on_blocker": false,
    "max_auto_reviews_per_pr": 3,
    "debounce_opened_seconds": 20,
    "debounce_sync_seconds": 120,
    "required_checks": ["checks"],
    "skip_labels": ["skip-ai-review", "wip"],
    "risk_based_routing": true,
    "delta_review": true
  }
}
```

> **Lưu ý bảo mật:** Mọi cấu hình trong mục `auto_review` luôn được đọc từ **nhánh gốc (`base_sha`)**, không đọc từ nhánh PR (`head_sha`), và yêu cầu đã cấu hình cả **Upstash Redis** lẫn **Upstash QStash**.

### 3.4. Khắc phục sự cố nhanh

| Triệu chứng | Nguyên nhân thường gặp | Cách xử lý |
| --- | --- | --- |
| Comment `/gw rv` nhưng bot không phản ứng và không thả 👀 | Username chưa nằm trong `ALLOWED_USERS`, ghi nhầm `@username`/Display Name, hoặc chưa Redeploy sau khi đổi env | Kiểm tra log webhook tìm `unauthorized_sender=...`, cập nhật `ALLOWED_USERS` đúng GitHub login và redeploy |
| Sửa comment cũ để thêm `/gwen review` nhưng bot không chạy | Bot chỉ xử lý sự kiện `issue_comment` với `action=created` | Tạo một comment mới trên PR |
| Webhook trả HTTP `401` | `GITHUB_WEBHOOK_SECRET` trên server không khớp với cấu hình GitHub App | Đồng bộ lại secret ở cả hai nơi và redeploy |
| Webhook trả HTTP `503` kèm `Retry-After: 15` | Cấu hình thiếu một trong hai biến Redis (`URL`/`TOKEN`) hoặc Redis/QStash đang lỗi | Kiểm tra cấu hình Upstash Redis/QStash hoặc bỏ cả hai biến Redis nếu muốn chạy chế độ `unmanaged` |
| Review không đọc được báo cáo CI | GitHub App chưa có quyền `Actions: Read-only` hoặc CI chưa upload xong artifact trước khi gọi bot | Bổ sung quyền `Actions: Read-only` (chấp nhận lại quyền trên installation) và đợi CI hoàn tất trước khi gọi bot |
