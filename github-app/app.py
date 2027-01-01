import hashlib
import hmac
import logging
import os
import re
import threading
import time
from contextvars import ContextVar
from typing import Literal

import jwt
import requests
from fastapi import BackgroundTasks, FastAPI, Header, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from auto_review import (
    AutoReviewState,
    are_all_checks_passed,
    build_delta_review_context,
    find_open_prs_for_sha,
    get_auto_review_policy,
    has_meaningful_code_changes,
    pr_has_skip_label,
    select_auto_review_model,
)
from job_admission import AdmissionUnavailable, JobAdmission
from job_queue import (
    QStashQueue,
    QueueUnavailable,
    decode_dlq_job_payload,
    verify_qstash_signature,
)
from review import (
    CostGuardError,
    DEFAULT_GEMINI_MODEL,
    REVIEW_BUDGET_SECONDS,
    build_diff_payload,
    get_pr_files,
    get_pr_info,
    github_headers,
    post_status_comment,
    review_total_seconds,
    run_pr_review,
)
from testcase import DEFAULT_TESTCASE_MODEL, run_pr_testcase, testcase_total_seconds
from testcase_context import get_gwen_review_blockers, safe_path

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("gemini-pr-reviewer-app")

app = FastAPI(title="Gwen", version="1.1.0")

REVIEW_COMMAND = re.compile(
    r"(?<![\w/.:-])/(?:gwen|gw)[ \t]+(?:review|rv)(?![\w-])", re.IGNORECASE,
)
TESTCASE_COMMAND = re.compile(
    r"(?<![\w/.:-])/(?:gwen|gw)[ \t]+(?:testcase|test|tc)(?![\w-])", re.IGNORECASE,
)
TESTCASE_TARGET_TOKEN = re.compile(
    r"^[ \t]+`?([A-Za-z0-9_./-]+\.py(?::[A-Za-z_][A-Za-z0-9_.]*)?)`?(?=$|[\s,.;:!?)])"
)
BOT_MENTION = re.compile(r"(?<![\w/.:-])/(?:gwen|gw)(?![\w-])", re.IGNORECASE)


def _extract_testcase_target(comment_body: str, match: re.Match[str]) -> str | None:
    """Extract an optional safe Python path[:symbol] target on the same line as /gw tc."""
    tail = comment_body[match.end():].splitlines()[0] if comment_body[match.end():] else ""
    found = TESTCASE_TARGET_TOKEN.match(tail)
    if not found:
        return None
    token = found.group(1)
    path_part = token.split(":", 1)[0]
    if not safe_path(path_part):
        return None
    return token
INVALID_COMMAND_HELP = (
    "Không tìm thấy lệnh hợp lệ. Hãy dùng một trong các lệnh sau trên cùng dòng:\n\n"
    "- Review code: `/gw review` hoặc `/gw rv`.\n"
    "- Sinh testcase: `/gw testcase`, `/gw tc` hoặc `/gw test`.\n\n"
    "Có thể thay `/gw` bằng `/gwen`; không phân biệt chữ hoa/thường."
)
GEMINI_MODEL = os.getenv("GEMINI_MODEL", DEFAULT_GEMINI_MODEL).strip()
GEMINI_TESTCASE_MODEL = os.getenv("GEMINI_TESTCASE_MODEL", DEFAULT_TESTCASE_MODEL).strip()
ALLOWED_USERS = {
    u.strip().lower()
    for u in os.getenv("ALLOWED_USERS", "tranvanhuy13").split(",")
    if u.strip()
}
INSTALLATION_TOKEN_TTL_SECONDS = 3000
_INSTALLATION_TOKEN_CACHE: dict[int, tuple[str, float]] = {}
_INSTALLATION_TOKEN_LOCK = threading.Lock()
_DURABLE_WORKER_MODE: ContextVar[bool] = ContextVar("gwen_durable_worker_mode", default=False)


class RetryableWorkerError(RuntimeError):
    """Transient worker failure that should be retried by QStash without releasing lease."""


def _clear_installation_token_cache() -> None:
    with _INSTALLATION_TOKEN_LOCK:
        _INSTALLATION_TOKEN_CACHE.clear()


def _get_private_key() -> str:
    raw = os.environ.get("GITHUB_APP_PRIVATE_KEY", "")
    if not raw:
        raise RuntimeError("Thiếu biến môi trường GITHUB_APP_PRIVATE_KEY")
    return raw.replace("\\n", "\n")


def _verify_webhook_signature(payload: bytes, signature_header: str | None) -> None:
    secret = os.environ.get("GITHUB_WEBHOOK_SECRET", "")
    if not secret:
        raise HTTPException(status_code=500, detail="Thiếu GITHUB_WEBHOOK_SECRET trên server")
    if not signature_header or not signature_header.startswith("sha256="):
        raise HTTPException(status_code=401, detail="Thiếu chữ ký X-Hub-Signature-256")

    expected = "sha256=" + hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature_header):
        raise HTTPException(status_code=401, detail="Chữ ký webhook không hợp lệ")


def _create_app_jwt() -> str:
    app_id = os.environ.get("GITHUB_APP_ID", "")
    if not app_id:
        raise RuntimeError("Thiếu biến môi trường GITHUB_APP_ID")

    now = int(time.time())
    payload = {
        "iat": now - 60,
        "exp": now + 540,
        "iss": app_id,
    }
    return jwt.encode(payload, _get_private_key(), algorithm="RS256")


def _get_installation_token(installation_id: int) -> str:
    now = time.monotonic()
    with _INSTALLATION_TOKEN_LOCK:
        cached = _INSTALLATION_TOKEN_CACHE.get(installation_id)
        if cached and cached[1] > now:
            return cached[0]

    app_jwt = _create_app_jwt()
    url = f"https://api.github.com/app/installations/{installation_id}/access_tokens"
    resp = requests.post(
        url,
        headers={
            "Authorization": f"Bearer {app_jwt}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        timeout=30,
    )
    resp.raise_for_status()
    token = str(resp.json()["token"])
    with _INSTALLATION_TOKEN_LOCK:
        _INSTALLATION_TOKEN_CACHE[installation_id] = (token, time.monotonic() + INSTALLATION_TOKEN_TTL_SECONDS)
    return token


def _react_to_mention(repo: str, comment_id: int | None, token: str) -> None:
    """Acknowledge accepted mentions without blocking the requested job on failure."""
    if type(comment_id) is not int or comment_id <= 0:
        return
    try:
        response = requests.post(
            f"https://api.github.com/repos/{repo}/issues/comments/{comment_id}/reactions",
            headers=github_headers(token), json={"content": "eyes"}, timeout=5,
        )
        response.raise_for_status()
    except requests.RequestException:
        logger.warning("Không thể thả reaction cho %s comment=%s", repo, comment_id)


def _handle_review_job(
    repo: str, pr_number: int, installation_id: int, request_comment_id: int | None = None,
) -> None:
    started = time.monotonic()
    token = None
    logger.info("Bắt đầu review %s#%s model=%s", repo, pr_number, GEMINI_MODEL)
    try:
        gemini_api_key = os.environ.get("GEMINI_API_KEY", "")
        try:
            token = _get_installation_token(installation_id)
        except requests.RequestException as exc:
            if _DURABLE_WORKER_MODE.get():
                raise RetryableWorkerError("Lỗi tạm thời khi lấy GitHub installation token") from exc
            raise
        _react_to_mention(repo, request_comment_id, token)
        if not gemini_api_key:
            logger.error("Thiếu GEMINI_API_KEY trên server")
            post_status_comment(
                repo, pr_number, github_headers(token),
                "Không thể chạy review vì thiếu `GEMINI_API_KEY` trên server.",
                request_comment_id,
            )
            return

        result = run_pr_review(
            repo=repo,
            pr_number=pr_number,
            github_token=token,
            gemini_api_key=gemini_api_key,
            model=GEMINI_MODEL,
            request_comment_id=request_comment_id,
            deadline=started + review_total_seconds(),
        )
        logger.info(
            "Kết quả review %s#%s sau %.1fs -> %s",
            repo, pr_number, time.monotonic() - started, result,
        )
    except RetryableWorkerError:
        raise
    except CostGuardError as guard_err:
        logger.warning("Cost guard chặn job %s#%s: %s", repo, pr_number, guard_err)
    except Exception:
        logger.exception("Lỗi khi xử lý review %s#%s", repo, pr_number)
        if token:
            try:
                post_status_comment(
                    repo, pr_number, github_headers(token),
                    "Không thể hoàn tất yêu cầu review do lỗi kết nối hoặc xử lý. "
                    "Chưa xác nhận có review mới; vui lòng kiểm tra PR trước khi thử lại.",
                    request_comment_id,
                )
            except Exception:
                logger.exception("Không thể đăng trạng thái cho %s#%s", repo, pr_number)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "model": GEMINI_MODEL}


def _handle_testcase_job(repo, pr_number, installation_id, request_comment_id=None, target_hint=None):
    token = None
    try:
        api_key = os.environ.get("GEMINI_API_KEY", "")
        try:
            token = _get_installation_token(installation_id)
        except requests.RequestException as exc:
            if _DURABLE_WORKER_MODE.get():
                raise RetryableWorkerError("Lỗi tạm thời khi lấy GitHub installation token") from exc
            raise
        _react_to_mention(repo, request_comment_id, token)
        if not api_key:
            raise ValueError("Thiếu GEMINI_API_KEY")
        if target_hint:
            run_pr_testcase(
                repo, pr_number, token, api_key, GEMINI_TESTCASE_MODEL, request_comment_id,
                target_hint=target_hint,
            )
        else:
            run_pr_testcase(repo, pr_number, token, api_key, GEMINI_TESTCASE_MODEL, request_comment_id)
    except RetryableWorkerError:
        raise
    except Exception:
        logger.exception("Lỗi testcase %s#%s", repo, pr_number)
        if token:
            try:
                post_status_comment(
                    repo, pr_number, github_headers(token),
                    "Không thể hoàn tất testcase. Chưa xác nhận có kết quả mới; "
                    "hãy kiểm tra PR trước khi gọi lại bằng `/gwen tc`.", request_comment_id,
                    task="testcase",
                )
            except Exception:
                logger.exception("Không thể đăng trạng thái testcase")


def _handle_invalid_command_job(repo, pr_number, installation_id, request_comment_id=None):
    """Reply only to an authorized user's explicit bot mention; no Gemini call."""
    try:
        token = _get_installation_token(installation_id)
        _react_to_mention(repo, request_comment_id, token)
        post_status_comment(repo, pr_number, github_headers(token), INVALID_COMMAND_HELP,
                            request_comment_id, task="command")
    except Exception:
        logger.exception("Không thể đăng hướng dẫn lệnh cho %s#%s", repo, pr_number)


def _handle_admission_notice(
    repo, pr_number, installation_id, comment_id, task, status, active_comment_id=0, active_source="",
):
    if status == 'pr_busy':
        if active_comment_id > 0:
            message = (
                f"Đã có yêu cầu {task} đang xử lý trên PR này. "
                f"[Theo dõi yêu cầu đang chạy](https://github.com/{repo}/pull/{pr_number}"
                f"#issuecomment-{active_comment_id}). Yêu cầu mới không được xếp hàng; "
                "hãy đợi kết quả trước khi gọi lại."
            )
        else:
            source_label = "tự động (auto-review)" if active_source == "auto" else "khác"
            message = (
                f"Đã có yêu cầu {task} {source_label} đang xử lý trên PR này. "
                "Yêu cầu mới không được xếp hàng; hãy đợi kết quả trước khi gọi lại."
            )
    elif status == 'busy':
        message = (
            "Gwen đang bận: đã đạt giới hạn tác vụ chạy đồng thời. "
            "Yêu cầu này chưa được chạy và không được xếp hàng. Hãy gọi lại bằng comment mới sau."
        )
    else:
        message = (
            "Yêu cầu chưa được chạy vì không xác nhận được suất xử lý còn hiệu lực. "
            "Hãy kiểm tra trạng thái trên PR trước khi gọi lại bằng comment mới."
        )
    try:
        token = _get_installation_token(installation_id)
        _react_to_mention(repo, comment_id, token)
        post_status_comment(repo, pr_number, github_headers(token), message, comment_id, task=task)
    except Exception:
        logger.exception("Không thể báo trạng thái điều phối cho %s#%s", repo, pr_number)


def _run_admitted_job(handler, admission, repo, pr_number, installation_id, comment_id, task, target_hint=None):
    should_release = True
    try:
        try:
            ready = admission.start()
        except AdmissionUnavailable:
            logger.warning("Không xác nhận được suất xử lý cho %s#%s", repo, pr_number)
            ready = False
        if ready:
            if task == 'testcase' and target_hint:
                handler(repo, pr_number, installation_id, comment_id, target_hint=target_hint)
            else:
                handler(repo, pr_number, installation_id, comment_id)
        else:
            _handle_admission_notice(repo, pr_number, installation_id, comment_id, task, 'expired')
    except RetryableWorkerError:
        # Preserve the admission lease so QStash retries can still run under the same owner.
        should_release = False
        raise
    finally:
        if should_release:
            admission.release()


def _maybe_schedule_auto_review(
    repo: str,
    pr_number: int,
    installation_id: int,
    head_sha: str,
    trigger_kind: Literal["opened", "sync"],
    auto_state: AutoReviewState,
    queue: QStashQueue,
) -> dict[str, str]:
    """Run 5-layer Gatekeeper before enqueuing a debounced auto-review (no concurrency slot held)."""
    deadline = time.monotonic() + 12
    try:
        token = _get_installation_token(installation_id)
        headers = github_headers(token)
        pr_info = get_pr_info(repo, pr_number, headers, deadline=deadline)
    except Exception:
        logger.warning("Auto-review gatekeeper could not load PR %s#%s", repo, pr_number)
        return {"status": "ignored", "reason": "pr_unavailable"}

    if pr_info.get("state") != "open" or pr_info.get("draft"):
        return {"status": "ignored", "reason": "draft_or_closed"}
    live_sha = (pr_info.get("head") or {}).get("sha", "")
    if live_sha != head_sha:
        return {"status": "ignored", "reason": "sha_superseded"}
    author = pr_info.get("user") or {}
    author_login = str(author.get("login") or "").lower()
    if author.get("type") == "Bot" or author_login not in ALLOWED_USERS:
        return {"status": "ignored", "reason": "unauthorized_author"}

    base_sha = (pr_info.get("base") or {}).get("sha", "")
    policy = get_auto_review_policy(repo, base_sha, headers, deadline=deadline)
    if not policy.enabled:
        return {"status": "ignored", "reason": "auto_review_disabled"}
    if pr_has_skip_label(pr_info, policy.skip_labels):
        return {"status": "ignored", "reason": "skip_label"}

    pr_state = auto_state.get_pr_state(repo, pr_number)
    if pr_state["count"] >= policy.max_auto_reviews_per_pr:
        return {"status": "ignored", "reason": "max_reviews_reached"}
    if pr_state["count"] > 0 and not pr_state["has_open_blocker"]:
        return {"status": "ignored", "reason": "pr_already_clean"}

    if not are_all_checks_passed(
        repo, head_sha, headers, deadline=deadline, required_checks=policy.required_checks,
    ):
        return {"status": "ignored", "reason": "checks_not_passed"}

    claimed, claim_reason = auto_state.claim_auto_enqueue(
        repo, pr_number, head_sha, policy.max_auto_reviews_per_pr,
    )
    if not claimed:
        return {"status": "ignored", "reason": claim_reason}

    delay = (
        policy.debounce_opened_seconds
        if trigger_kind == "opened" or pr_state["count"] == 0
        else policy.debounce_sync_seconds
    )
    job_payload = {
        "repo": repo,
        "pr_number": int(pr_number),
        "installation_id": int(installation_id),
        "comment_id": None,
        "task": "auto_review",
        "owner": "",
        "budget": review_total_seconds(),
        "expected_head_sha": head_sha,
        "reschedules": 0,
    }
    dedup_id = f"{repo.lower()}:auto:{pr_number}:{head_sha}"
    try:
        message_id = queue.enqueue(job_payload, deduplication_id=dedup_id, delay_seconds=delay)
    except QueueUnavailable:
        auto_state.release_auto_enqueue(repo, pr_number, head_sha)
        logger.warning("Could not enqueue auto-review for %s#%s@%s", repo, pr_number, head_sha[:7])
        return {"status": "ignored", "reason": "queue_unavailable"}
    return {"status": "enqueued", "message_id": message_id, "repo": repo, "pr_number": str(pr_number)}


def _handle_auto_review_job(
    repo: str,
    pr_number: int,
    installation_id: int,
    expected_head_sha: str,
) -> dict[str, object]:
    """Execute a debounced auto-review with pre-LLM stale abort, delta diff, short-circuit, and risk routing."""
    started = time.monotonic()
    budget = review_total_seconds()
    deadline = started + budget
    auto_state = AutoReviewState()
    if not auto_state.is_latest_sha(repo, pr_number, expected_head_sha):
        return {"status": "skipped", "reason": "superseded"}
    gemini_api_key = os.environ.get("GEMINI_API_KEY", "")
    if not gemini_api_key:
        logger.error("Thiếu GEMINI_API_KEY trên server cho auto_review %s#%s", repo, pr_number)
        return {"status": "skipped", "reason": "missing_api_key"}
    try:
        token = _get_installation_token(installation_id)
    except requests.RequestException as exc:
        if _DURABLE_WORKER_MODE.get():
            raise RetryableWorkerError("Lỗi tạm thời khi lấy GitHub installation token cho auto_review") from exc
        raise
    headers = github_headers(token)
    try:
        pr_info = get_pr_info(repo, pr_number, headers, deadline=deadline)
    except requests.RequestException as exc:
        if _DURABLE_WORKER_MODE.get():
            raise RetryableWorkerError("Lỗi tạm thời khi đọc PR cho auto_review") from exc
        raise
    if pr_info.get("state") != "open" or pr_info.get("draft"):
        return {"status": "skipped", "reason": "draft_or_closed"}
    if (pr_info.get("head") or {}).get("sha") != expected_head_sha:
        return {"status": "skipped", "reason": "superseded"}
    author = pr_info.get("user") or {}
    if author.get("type") == "Bot" or str(author.get("login") or "").lower() not in ALLOWED_USERS:
        return {"status": "skipped", "reason": "unauthorized_author"}

    base_sha = (pr_info.get("base") or {}).get("sha", "")
    policy = get_auto_review_policy(repo, base_sha, headers, deadline=deadline)
    if not policy.enabled or pr_has_skip_label(pr_info, policy.skip_labels):
        return {"status": "skipped", "reason": "policy_disabled"}
    if not are_all_checks_passed(
        repo, expected_head_sha, headers, deadline=deadline, required_checks=policy.required_checks,
    ):
        return {"status": "skipped", "reason": "checks_not_passed"}

    pr_files = get_pr_files(repo, pr_number, headers, deadline=deadline)
    pr_state = auto_state.get_pr_state(repo, pr_number)
    effective_files = pr_files
    override_diff = None
    extra_note = "Chế độ auto-review sau khi CI pass."
    if policy.delta_review and pr_state["last_reviewed_sha"]:
        _, pr_valid_hunks = build_diff_payload(pr_files)
        open_blockers = get_gwen_review_blockers(
            repo, pr_number, pr_state["last_reviewed_sha"], headers, deadline,
        )
        delta = build_delta_review_context(
            repo, expected_head_sha, pr_state["last_reviewed_sha"],
            pr_valid_hunks, open_blockers, headers, deadline=deadline,
        )
        if delta is not None:
            delta_diff, safe_hunks, delta_files = delta
            override_diff = (delta_diff, safe_hunks)
            effective_files = delta_files
            extra_note = f"Auto Delta Review từ `{pr_state['last_reviewed_sha'][:7]}`."

    # Zero-LLM Short-Circuit: skip docs/lock/comment/whitespace-only commits when no open BLOCKER remains.
    if not pr_state["has_open_blocker"] and not has_meaningful_code_changes(effective_files):
        auto_state.record_review_outcome(
            repo, pr_number, expected_head_sha, has_blocker=False, event="SKIPPED_TRIVIAL",
        )
        logger.info("Zero-LLM short-circuit skipped trivial auto-review for %s#%s@%s", repo, pr_number, expected_head_sha[:7])
        return {"status": "skipped", "reason": "no_meaningful_code_changes"}

    chosen_model = (
        select_auto_review_model(effective_files, GEMINI_MODEL)
        if policy.risk_based_routing
        else GEMINI_MODEL
    )
    result = run_pr_review(
        repo=repo,
        pr_number=pr_number,
        github_token=token,
        gemini_api_key=gemini_api_key,
        model=chosen_model,
        request_comment_id=None,
        deadline=deadline,
        allow_approve=policy.allow_approve,
        expected_head_sha=expected_head_sha,
        stale_check=lambda: not auto_state.is_latest_sha(repo, pr_number, expected_head_sha),
        override_diff=override_diff,
        extra_context_note=extra_note,
        auto_mode=True,
    )
    if result.get("status") == "reviewed" and not result.get("stale"):
        has_blocker = bool(result.get("has_blocker"))
        auto_state.record_review_outcome(
            repo, pr_number, expected_head_sha,
            has_blocker=has_blocker,
            event=str(result.get("event") or "COMMENT"),
        )
        if has_blocker and policy.auto_testcase_on_blocker:
            queue = QStashQueue()
            if queue.enabled:
                try:
                    queue.enqueue(
                        {
                            "repo": repo,
                            "pr_number": int(pr_number),
                            "installation_id": int(installation_id),
                            "comment_id": None,
                            "task": "auto_testcase",
                            "owner": "",
                            "budget": testcase_total_seconds(),
                            "expected_head_sha": expected_head_sha,
                        },
                        deduplication_id=f"{repo.lower()}:autotc:{pr_number}:{expected_head_sha}",
                    )
                except QueueUnavailable:
                    logger.warning("Could not enqueue auto_testcase after BLOCKER for %s#%s", repo, pr_number)
    return result


def _handle_auto_testcase_job(
    repo: str,
    pr_number: int,
    installation_id: int,
    expected_head_sha: str,
) -> None:
    """Run opt-in auto_testcase after a BLOCKER review, aborting cleanly if superseded."""
    auto_state = AutoReviewState()
    if not auto_state.is_latest_sha(repo, pr_number, expected_head_sha):
        return
    try:
        token = _get_installation_token(installation_id)
        pr_info = get_pr_info(repo, pr_number, github_headers(token), deadline=time.monotonic() + 10)
    except requests.RequestException as exc:
        if _DURABLE_WORKER_MODE.get():
            raise RetryableWorkerError("Lỗi tạm thời khi đọc PR cho auto_testcase") from exc
        raise
    if (pr_info.get("state") != "open" or pr_info.get("draft")
            or (pr_info.get("head") or {}).get("sha") != expected_head_sha):
        return
    api_key = os.environ.get("GEMINI_API_KEY", "")
    if not api_key:
        logger.error("Thiếu GEMINI_API_KEY cho auto_testcase %s#%s", repo, pr_number)
        return
    run_pr_testcase(repo, pr_number, token, api_key, GEMINI_TESTCASE_MODEL, None)


@app.post("/webhook", status_code=202)
async def webhook(
    request: Request,
    background_tasks: BackgroundTasks,
    x_github_event: str | None = Header(default=None),
    x_hub_signature_256: str | None = Header(default=None),
) -> dict[str, str]:
    raw_body = await request.body()
    _verify_webhook_signature(raw_body, x_hub_signature_256)

    if x_github_event == "ping":
        return {"status": "pong"}

    if x_github_event == "pull_request":
        auto_state = AutoReviewState()
        queue = QStashQueue()
        if not (auto_state.enabled and queue.enabled):
            return {"status": "ignored", "reason": f"event={x_github_event}"}
        data = await request.json()
        action = data.get("action")
        if action not in ("opened", "reopened", "ready_for_review", "synchronize"):
            return {"status": "ignored", "reason": f"pr_action={action}"}
        repo = (data.get("repository") or {}).get("full_name")
        pr_obj = data.get("pull_request") or {}
        pr_number = pr_obj.get("number")
        installation_id = (data.get("installation") or {}).get("id")
        head_sha = (pr_obj.get("head") or {}).get("sha", "")
        if not repo or not pr_number or not installation_id or not re.fullmatch(r"[0-9a-f]{40}", head_sha):
            return {"status": "ignored", "reason": "incomplete_pr_event"}
        await run_in_threadpool(auto_state.record_latest_sha, repo, int(pr_number), head_sha)
        if action == "ready_for_review" and not pr_obj.get("draft"):
            return await run_in_threadpool(
                _maybe_schedule_auto_review, repo, int(pr_number), int(installation_id),
                head_sha, "opened", auto_state, queue,
            )
        return {"status": "recorded_sha", "repo": repo, "pr_number": str(pr_number)}

    if x_github_event == "check_suite":
        auto_state = AutoReviewState()
        queue = QStashQueue()
        if not (auto_state.enabled and queue.enabled):
            return {"status": "ignored", "reason": f"event={x_github_event}"}
        data = await request.json()
        if data.get("action") != "completed":
            return {"status": "ignored", "reason": "check_suite_not_completed"}
        suite = data.get("check_suite") or {}
        if suite.get("conclusion") != "success":
            return {"status": "ignored", "reason": f"check_suite={suite.get('conclusion')}"}
        repo = (data.get("repository") or {}).get("full_name")
        installation_id = (data.get("installation") or {}).get("id")
        head_sha = suite.get("head_sha", "")
        if (not isinstance(repo, str) or not repo or not isinstance(installation_id, int)
                or isinstance(installation_id, bool) or not re.fullmatch(r"[0-9a-f]{40}", head_sha)):
            return {"status": "ignored", "reason": "incomplete_check_suite"}
        repo_name = repo
        inst_id = installation_id

        def process_suite() -> dict[str, str]:
            try:
                token = _get_installation_token(inst_id)
            except requests.RequestException:
                return {"status": "ignored", "reason": "token_unavailable"}
            pr_numbers = find_open_prs_for_sha(repo_name, head_sha, suite, github_headers(token))
            if not pr_numbers:
                return {"status": "ignored", "reason": "no_open_pr"}
            enqueued_result: dict[str, str] | None = None
            last_result: dict[str, str] = {"status": "ignored", "reason": "no_eligible_pr"}
            for num in pr_numbers:
                res = _maybe_schedule_auto_review(
                    repo_name, num, inst_id, head_sha, "sync", auto_state, queue,
                )
                if res.get("status") == "enqueued" and enqueued_result is None:
                    enqueued_result = res
                last_result = res
            return enqueued_result or last_result

        return await run_in_threadpool(process_suite)

    if x_github_event != "issue_comment":
        return {"status": "ignored", "reason": f"event={x_github_event}"}

    data = await request.json()
    if data.get("action") != "created":
        return {"status": "ignored", "reason": "not_created"}

    issue = data.get("issue") or {}
    if "pull_request" not in issue:
        return {"status": "ignored", "reason": "not_pull_request"}

    sender = data.get("sender") or {}
    sender_login = (sender.get("login") or "").lower()
    if sender.get("type") == "Bot" or sender_login not in ALLOWED_USERS:
        return {"status": "ignored", "reason": f"unauthorized_sender={sender_login}"}

    comment_body = (data.get("comment") or {}).get("body") or ""
    review_match = REVIEW_COMMAND.search(comment_body)
    testcase_match = TESTCASE_COMMAND.search(comment_body)
    if not review_match and not testcase_match and not BOT_MENTION.search(comment_body):
        return {"status": "ignored", "reason": "no_trigger"}

    repo = (data.get("repository") or {}).get("full_name")
    pr_number = issue.get("number")
    installation_id = (data.get("installation") or {}).get("id")

    if not repo or not pr_number or not installation_id:
        raise HTTPException(status_code=400, detail="Thiếu thông tin repo, PR hoặc installation.id")

    comment_id = (data.get("comment") or {}).get("id")
    comment_id = comment_id if type(comment_id) is int and comment_id > 0 else None
    if not review_match and not testcase_match:
        background_tasks.add_task(
            _handle_invalid_command_job, repo, int(pr_number), int(installation_id), comment_id,
        )
        return {"status": "queued", "reason": "invalid_command", "repo": repo, "pr_number": str(pr_number)}
    # One job per comment: the first recognized command selects the mode.
    task = ('testcase' if testcase_match and (
        not review_match or testcase_match.start() < review_match.start()
    ) else 'review')
    target_hint = _extract_testcase_target(comment_body, testcase_match) if task == 'testcase' and testcase_match else None
    handler = _handle_testcase_job if task == 'testcase' else _handle_review_job
    budget = testcase_total_seconds() if task == 'testcase' else review_total_seconds()
    admission = JobAdmission(repo, int(pr_number), task, comment_id, budget)
    try:
        decision = await run_in_threadpool(admission.admit)
    except AdmissionUnavailable:
        logger.warning("Shared job admission unavailable; webhook not scheduled")
        raise HTTPException(
            status_code=503, detail="Không thể xác nhận suất xử lý; yêu cầu chưa được lên lịch.",
            headers={"Retry-After": "15"},
        ) from None
    logger.info(
        "Job admission %s#%s task=%s comment=%s status=%s",
        repo, pr_number, task, comment_id, decision.status,
    )
    if decision.status == 'duplicate':
        return {"status": "duplicate", "repo": repo, "pr_number": str(pr_number)}
    if decision.status in ('busy', 'pr_busy'):
        if decision.active_source == 'auto':
            background_tasks.add_task(
                _handle_admission_notice, repo, int(pr_number), int(installation_id), comment_id,
                task, decision.status, decision.active_comment_id, decision.active_source,
            )
        else:
            background_tasks.add_task(
                _handle_admission_notice, repo, int(pr_number), int(installation_id), comment_id,
                task, decision.status, decision.active_comment_id,
            )
        return {"status": decision.status, "repo": repo, "pr_number": str(pr_number)}
    if decision.status in ('accepted', 'unmanaged'):
        queue = QStashQueue()
        if queue.configured:
            job_payload = {
                "repo": repo,
                "pr_number": int(pr_number),
                "installation_id": int(installation_id),
                "comment_id": comment_id,
                "task": task,
                "owner": admission.owner if decision.status == "accepted" else "",
                "budget": budget,
            }
            if target_hint:
                job_payload["target_hint"] = target_hint
            dedup_id = f"{repo.lower()}:{comment_id}:{task}" if comment_id else None
            try:
                message_id = await run_in_threadpool(
                    queue.enqueue, job_payload, deduplication_id=dedup_id,
                )
            except QueueUnavailable:
                if decision.status == 'accepted':
                    await run_in_threadpool(admission.release)
                logger.warning("Durable queue unavailable; webhook not scheduled for %s#%s", repo, pr_number)
                raise HTTPException(
                    status_code=503,
                    detail="Không thể đưa yêu cầu vào hàng đợi xử lý; vui lòng thử lại sau.",
                    headers={"Retry-After": "15"},
                ) from None
            return {
                "status": "enqueued",
                "message_id": message_id,
                "repo": repo,
                "pr_number": str(pr_number),
            }
    if decision.status == 'accepted':
        if target_hint:
            background_tasks.add_task(
                _run_admitted_job, handler, admission, repo, int(pr_number), int(installation_id),
                comment_id, task, target_hint,
            )
        else:
            background_tasks.add_task(
                _run_admitted_job, handler, admission, repo, int(pr_number), int(installation_id), comment_id, task,
            )
    else:
        # Preserve existing operation when Redis is intentionally not configured.
        if task == 'testcase' and target_hint:
            background_tasks.add_task(
                _handle_testcase_job, repo, int(pr_number), int(installation_id), comment_id, target_hint=target_hint,
            )
        else:
            background_tasks.add_task(handler, repo, int(pr_number), int(installation_id), comment_id)
    return {"status": "queued", "repo": repo, "pr_number": str(pr_number)}


@app.post("/internal/worker")
async def internal_worker(
    request: Request,
    upstash_signature: str | None = Header(default=None, alias="Upstash-Signature"),
    upstash_retried: str | None = Header(default=None, alias="Upstash-Retried"),
) -> dict[str, str]:
    """Durable worker endpoint invoked by Upstash QStash (e.g. on Cloud Run)."""
    raw_body = await request.body()
    expected_url = os.getenv("QSTASH_WORKER_URL", "").strip() or None
    try:
        verify_qstash_signature(upstash_signature, raw_body, expected_url)
    except ValueError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from None

    payload = await request.json()
    repo = payload.get("repo")
    pr_number = payload.get("pr_number")
    installation_id = payload.get("installation_id")
    comment_id = payload.get("comment_id")
    task = payload.get("task")
    owner = payload.get("owner") or ""
    budget = payload.get("budget")
    raw_target = payload.get("target_hint")
    target_hint = raw_target if isinstance(raw_target, str) and raw_target else None

    if not repo or not pr_number or not installation_id or task not in ("review", "testcase", "auto_review", "auto_testcase"):
        raise HTTPException(status_code=400, detail="Payload worker không hợp lệ")

    if task in ("auto_review", "auto_testcase"):
        expected_sha = str(payload.get("expected_head_sha") or "")
        if not re.fullmatch(r"[0-9a-f]{40}", expected_sha):
            raise HTTPException(status_code=400, detail="Thiếu expected_head_sha hợp lệ cho tác vụ tự động")
        reschedules = payload.get("reschedules") if type(payload.get("reschedules")) is int else 0
        auto_state = AutoReviewState()
        if not await run_in_threadpool(auto_state.is_latest_sha, str(repo), int(pr_number), expected_sha):
            return {"status": "superseded", "repo": str(repo), "pr_number": str(pr_number), "task": str(task)}

        slot_task = "review" if task == "auto_review" else "testcase"
        effective_budget = (
            int(budget)
            if isinstance(budget, int) and budget > 0
            else (testcase_total_seconds() if slot_task == "testcase" else review_total_seconds())
        )
        qstash_attempt = int(upstash_retried) if upstash_retried and upstash_retried.isdigit() else 0
        req_key = f"{'auto' if slot_task == 'review' else 'autotc'}:{int(pr_number)}:{expected_sha}:r{reschedules}:a{qstash_attempt}"
        admission = JobAdmission(
            str(repo), int(pr_number), slot_task, None, effective_budget,
            request_key=req_key, trigger_source="auto",
        )
        try:
            decision = await run_in_threadpool(admission.admit)
        except AdmissionUnavailable:
            logger.warning("Auto-job deferred admission unavailable for %s#%s; skipping cleanly", repo, pr_number)
            return {"status": "skipped_storage", "repo": str(repo), "pr_number": str(pr_number), "task": str(task)}

        if decision.status == "duplicate":
            return {"status": "duplicate", "repo": str(repo), "pr_number": str(pr_number), "task": str(task)}
        if decision.status in ("busy", "pr_busy"):
            # Never raise 503 into DLQ when capacity is busy; optionally reschedule once cleanly.
            if task == "auto_review" and reschedules < 1:
                queue = QStashQueue()
                if queue.enabled:
                    try:
                        await run_in_threadpool(
                            queue.enqueue,
                            {**payload, "reschedules": reschedules + 1},
                            deduplication_id=f"{str(repo).lower()}:auto:{int(pr_number)}:{expected_sha}:r{reschedules + 1}",
                            delay_seconds=30,
                        )
                        return {"status": "rescheduled", "repo": str(repo), "pr_number": str(pr_number), "task": str(task)}
                    except QueueUnavailable:
                        pass
            return {"status": f"skipped_{decision.status}", "repo": str(repo), "pr_number": str(pr_number), "task": str(task)}

        mode_token = _DURABLE_WORKER_MODE.set(True)
        try:
            if task == "auto_review":
                await run_in_threadpool(
                    _handle_auto_review_job, str(repo), int(pr_number), int(installation_id), expected_sha,
                )
            else:
                await run_in_threadpool(
                    _handle_auto_testcase_job, str(repo), int(pr_number), int(installation_id), expected_sha,
                )
        except RetryableWorkerError as exc:
            raise HTTPException(
                status_code=503,
                detail="Lỗi kết nối tạm thời trên worker auto-pipeline; yêu cầu sẽ được thử lại.",
            ) from exc
        finally:
            _DURABLE_WORKER_MODE.reset(mode_token)
            if decision.status == "accepted":
                await run_in_threadpool(admission.release)
        return {"status": "completed", "repo": str(repo), "pr_number": str(pr_number), "task": str(task)}

    handler = _handle_testcase_job if task == "testcase" else _handle_review_job
    mode_token = _DURABLE_WORKER_MODE.set(True)
    try:
        if owner:
            effective_budget = (
                int(budget)
                if isinstance(budget, int) and budget > 0
                else (testcase_total_seconds() if task == "testcase" else review_total_seconds())
            )
            admission = JobAdmission(
                repo, int(pr_number), task, comment_id, effective_budget, owner=str(owner),
            )
            if task == "testcase" and target_hint:
                await run_in_threadpool(
                    _run_admitted_job, handler, admission, repo, int(pr_number), int(installation_id),
                    comment_id, task, target_hint,
                )
            else:
                await run_in_threadpool(
                    _run_admitted_job, handler, admission, repo, int(pr_number), int(installation_id), comment_id, task,
                )
        else:
            if task == "testcase" and target_hint:
                await run_in_threadpool(
                    _handle_testcase_job, repo, int(pr_number), int(installation_id), comment_id, target_hint=target_hint,
                )
            else:
                await run_in_threadpool(handler, repo, int(pr_number), int(installation_id), comment_id)
    except RetryableWorkerError as exc:
        raise HTTPException(
            status_code=503,
            detail="Lỗi kết nối tạm thời trên worker; yêu cầu sẽ được thử lại.",
        ) from exc
    finally:
        _DURABLE_WORKER_MODE.reset(mode_token)
    return {"status": "completed", "repo": str(repo), "pr_number": str(pr_number), "task": str(task)}


@app.post("/internal/dlq")
async def internal_dlq(
    request: Request,
    upstash_signature: str | None = Header(default=None, alias="Upstash-Signature"),
) -> dict[str, str]:
    """Failure callback invoked by Upstash QStash after retries are exhausted."""
    raw_body = await request.body()
    expected_url = os.getenv("QSTASH_FAILURE_CALLBACK_URL", "").strip() or None
    try:
        verify_qstash_signature(upstash_signature, raw_body, expected_url)
    except ValueError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from None

    envelope = await request.json()
    payload = decode_dlq_job_payload(envelope if isinstance(envelope, dict) else {})
    repo = payload.get("repo")
    pr_number = payload.get("pr_number")
    installation_id = payload.get("installation_id")
    comment_id = payload.get("comment_id")
    raw_task = payload.get("task")
    is_auto_task = raw_task in ("auto_review", "auto_testcase")
    task: Literal["review", "testcase"] = "testcase" if raw_task in ("testcase", "auto_testcase") else "review"
    owner = payload.get("owner") or ""

    if repo and pr_number and owner:
        admission = JobAdmission(str(repo), int(pr_number), task, comment_id, REVIEW_BUDGET_SECONDS, owner=str(owner))
        await run_in_threadpool(admission.release)

    if is_auto_task:
        # Never spam noisy DLQ failure comments onto PRs for background auto jobs.
        logger.warning("Auto-pipeline job %s reached DLQ for %s#%s", raw_task, repo, pr_number)
        return {"status": "recorded"}

    if repo and pr_number and installation_id:
        def notify_dlq() -> None:
            try:
                token = _get_installation_token(int(installation_id))
                post_status_comment(
                    str(repo),
                    int(pr_number),
                    github_headers(token),
                    f"⚠️ **Tác vụ {task} thất bại sau tất cả các lần thử lại của hàng đợi.** "
                    "Kiểm tra trạng thái trên PR và gọi lại bằng comment mới nếu cần.",
                    comment_id if isinstance(comment_id, int) else None,
                    task=task,
                )
            except Exception:
                logger.exception("Không thể đăng thông báo DLQ cho %s#%s", repo, pr_number)

        await run_in_threadpool(notify_dlq)
    return {"status": "recorded"}
