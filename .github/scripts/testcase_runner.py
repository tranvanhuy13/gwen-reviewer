"""Controller-owned execution evidence and Zero-Trust sandbox verification for @gw tc.

Execution never happens inside the webhook/coordinator process holding secrets.
When an external isolated sandbox endpoint (GWEN_SANDBOX_URL) and a declarative
python_profile in .gwen.json are configured, this controller dispatches immutable
test bundles, verifies collected test IDs against AST, runs anti-flaky dual
head checks (H1 + H2), and checks base_sha (B1) for regression confirmation.
"""

import ast
import hashlib
import logging
import os
import re
import time
from typing import Any, Literal, Protocol

import requests
from pydantic import BaseModel, ConfigDict, Field

logger = logging.getLogger(__name__)

EvidenceStatus = Literal[
    "proposed",
    "reproduced",
    "regression",
    "not_reproduced",
    "inconclusive",
    "stale",
]
RunOutcome = Literal[
    "passed",
    "failed",
    "collection_error",
    "setup_error",
    "timeout",
    "infra_error",
]

MAX_SANDBOX_RUN_SECONDS = 60
MAX_LOG_EXCERPT_CHARS = 4_000
MAX_STORED_LOG_CHARS = 32_000
ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
SECRET_PATTERNS = (
    re.compile(r"gh[pousr]_[A-Za-z0-9_]{16,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"AIza[0-9A-Za-z\-_]{20,}"),
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._\-]{16,}"),
)


class ExecutionRun(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: Literal["head", "base"]
    sha: str = Field(max_length=64)
    environment_id: str = Field(default="unknown", max_length=120)
    collected_test_ids: list[str] = Field(default_factory=list, max_length=50)
    outcome: RunOutcome
    exit_code: int | None = None
    duration_ms: int = Field(default=0, ge=0)
    assertion_summary: str = Field(default="", max_length=1000)
    actual_summary: str = Field(default="", max_length=1000)
    log_excerpt: str = Field(default="", max_length=MAX_LOG_EXCERPT_CHARS)
    log_reference: str = Field(default="", max_length=512)


class TestCaseEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid")
    finding_id: str = Field(max_length=80)
    head_repository_id: int | None = None
    head_sha: str = Field(max_length=64)
    base_sha: str = Field(default="", max_length=64)
    test_hash: str = Field(max_length=64)
    status: EvidenceStatus
    reason: str = Field(default="", max_length=500)
    repairable_error: str = Field(default="", max_length=500)
    runs: list[ExecutionRun] = Field(default_factory=list, max_length=6)


class SandboxRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    repo_full_name: str
    sha: str
    revision: Literal["head", "base"]
    framework: Literal["pytest", "unittest"]
    test_path: str
    test_code: str
    test_hash: str
    working_directory: str
    source_root: str
    test_root: str
    python_profile: str
    timeout_seconds: int = Field(ge=5, le=MAX_SANDBOX_RUN_SECONDS)
    network_disabled: bool = True


class SandboxExecutor(Protocol):
    @property
    def enabled(self) -> bool: ...

    def execute(self, request: SandboxRequest, deadline: float) -> ExecutionRun: ...


def test_code_hash(test_code: str) -> str:
    return hashlib.sha256(test_code.encode("utf-8")).hexdigest()


def extract_expected_test_names(test_code: str) -> set[str]:
    try:
        tree = ast.parse(test_code)
    except SyntaxError:
        return set()
    return {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_")
    }


def sanitize_sandbox_log(raw: str, limit: int = MAX_LOG_EXCERPT_CHARS) -> str:
    cleaned = ANSI_RE.sub("", str(raw or ""))
    cleaned = "".join(ch for ch in cleaned if ch in "\n\t" or ord(ch) >= 32)
    for pattern in SECRET_PATTERNS:
        cleaned = pattern.sub("[REDACTED]", cleaned)
    cleaned = cleaned.replace("```", "` ` `")
    if len(cleaned) > limit:
        return cleaned[: limit - 24].rstrip() + "\n... [log truncated]"
    return cleaned.strip()


def _collected_matches_expected(collected_ids: list[str], expected_names: set[str]) -> bool:
    if not collected_ids or not expected_names:
        return False
    for test_id in collected_ids:
        tail = test_id.split("::")[-1].split(".")[-1].split("[")[0]
        if tail in expected_names:
            return True
    return False


class HttpSandboxExecutor:
    """Client for an isolated external execution sandbox (never shares bot secrets)."""

    def __init__(self) -> None:
        self.url = os.getenv("GWEN_SANDBOX_URL", "").strip().rstrip("/")
        self.token = os.getenv("GWEN_SANDBOX_TOKEN", "").strip()
        self.enabled_flag = self.url.startswith("https://") and bool(self.token)

    @property
    def enabled(self) -> bool:
        return self.enabled_flag

    def execute(self, request: SandboxRequest, deadline: float) -> ExecutionRun:
        if not self.enabled:
            return ExecutionRun(
                revision=request.revision,
                sha=request.sha,
                environment_id="unconfigured",
                outcome="infra_error",
                assertion_summary="Sandbox execution is not configured",
            )
        remaining = deadline - time.monotonic()
        if remaining < 5:
            return ExecutionRun(
                revision=request.revision,
                sha=request.sha,
                environment_id="budget",
                outcome="timeout",
                assertion_summary="Insufficient time budget for sandbox run",
            )
        effective_timeout = min(request.timeout_seconds, int(remaining))
        payload = request.model_copy(update={"timeout_seconds": max(5, effective_timeout)}).model_dump()
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        started = time.monotonic()
        try:
            response = requests.post(
                f"{self.url}/v1/execute",
                json=payload,
                headers=headers,
                timeout=(5, effective_timeout + 10),
                allow_redirects=False,
            )
            response.raise_for_status()
            data = response.json()
            if not isinstance(data, dict):
                raise ValueError("Invalid sandbox response payload")
        except requests.Timeout:
            return ExecutionRun(
                revision=request.revision,
                sha=request.sha,
                environment_id="sandbox",
                outcome="timeout",
                duration_ms=round((time.monotonic() - started) * 1000),
                assertion_summary="Sandbox execution timed out",
            )
        except (requests.RequestException, ValueError, TypeError) as exc:
            logger.warning("Sandbox execution failed for %s@%s: %s", request.repo_full_name, request.sha[:7], type(exc).__name__)
            return ExecutionRun(
                revision=request.revision,
                sha=request.sha,
                environment_id="sandbox",
                outcome="infra_error",
                duration_ms=round((time.monotonic() - started) * 1000),
                assertion_summary="Sandbox transport or protocol failure",
            )

        raw_outcome = data.get("outcome")
        valid_outcomes = {"passed", "failed", "collection_error", "setup_error", "timeout", "infra_error"}
        outcome: RunOutcome = raw_outcome if raw_outcome in valid_outcomes else "infra_error"
        raw_ids = data.get("collected_test_ids")
        collected = [str(item)[:200] for item in raw_ids[:50]] if isinstance(raw_ids, list) else []
        exit_code = data.get("exit_code")
        duration = data.get("duration_ms")
        log_ref = str(data.get("log_reference") or "")[:512]
        if log_ref and not log_ref.startswith("https://"):
            log_ref = ""
        return ExecutionRun(
            revision=request.revision,
            sha=request.sha,
            environment_id=str(data.get("environment_id") or request.python_profile)[:120],
            collected_test_ids=collected,
            outcome=outcome,
            exit_code=exit_code if type(exit_code) is int else None,
            duration_ms=duration if type(duration) is int and duration >= 0 else round((time.monotonic() - started) * 1000),
            assertion_summary=sanitize_sandbox_log(str(data.get("assertion_summary") or ""), limit=1000),
            actual_summary=sanitize_sandbox_log(str(data.get("actual_summary") or ""), limit=1000),
            log_excerpt=sanitize_sandbox_log(str(data.get("log_excerpt") or ""), limit=MAX_LOG_EXCERPT_CHARS),
            log_reference=log_ref,
        )


def _normalize_run_against_ast(run: ExecutionRun, expected_test_names: set[str]) -> ExecutionRun:
    """Never treat uncollected or non-matching exits as valid behavioral reproduction."""
    if run.outcome in ("passed", "failed") and not _collected_matches_expected(
        run.collected_test_ids, expected_test_names,
    ):
        return run.model_copy(update={
            "outcome": "collection_error",
            "assertion_summary": run.assertion_summary or "Không thu thập được test function khớp AST đã sinh",
        })
    return run


def verify_proposal(
    *,
    finding_id: str,
    proposal: Any,
    pr_info: dict[str, Any],
    project: dict[str, str],
    executor: SandboxExecutor,
    deadline: float,
) -> TestCaseEvidence:
    """Execute controller-owned verification matrix: H1 -> H2 (anti-flaky) -> B1 (regression)."""
    head = pr_info["head"]
    base = pr_info.get("base") or {}
    head_repo_full = (head.get("repo") or {}).get("full_name", "")
    head_repo_id = (head.get("repo") or {}).get("id")
    head_sha = head["sha"]
    base_repo_full = (base.get("repo") or {}).get("full_name", "") or head_repo_full
    base_sha = base.get("sha", "")
    profile = project.get("python_profile", "")
    test_hash = test_code_hash(proposal.test_code)
    repository_test_path = project["test_root"] + "/" + proposal.test_path.split("/")[-1]
    expected_names = extract_expected_test_names(proposal.test_code)

    if not executor.enabled or not profile:
        reason = (
            "Sandbox chưa được cấu hình trên server."
            if not executor.enabled
            else "Repo chưa khai báo `testcase.python_profile` trong `.gwen.json`."
        )
        return TestCaseEvidence(
            finding_id=finding_id,
            head_repository_id=head_repo_id if type(head_repo_id) is int else None,
            head_sha=head_sha,
            base_sha=base_sha,
            test_hash=test_hash,
            status="proposed",
            reason=reason,
            runs=[],
        )

    def make_request(revision: Literal["head", "base"], repo_name: str, sha: str) -> SandboxRequest:
        return SandboxRequest(
            repo_full_name=repo_name,
            sha=sha,
            revision=revision,
            framework=proposal.framework,
            test_path=repository_test_path,
            test_code=proposal.test_code,
            test_hash=test_hash,
            working_directory=project["working_directory"],
            source_root=project["source_root"],
            test_root=project["test_root"],
            python_profile=profile,
            timeout_seconds=MAX_SANDBOX_RUN_SECONDS,
            network_disabled=True,
        )

    runs: list[ExecutionRun] = []
    # Run H1 on head_sha in a clean ephemeral sandbox.
    h1 = _normalize_run_against_ast(
        executor.execute(make_request("head", head_repo_full, head_sha), deadline),
        expected_names,
    )
    runs.append(h1)

    if h1.outcome in ("collection_error", "setup_error"):
        return TestCaseEvidence(
            finding_id=finding_id,
            head_repository_id=head_repo_id if type(head_repo_id) is int else None,
            head_sha=head_sha,
            base_sha=base_sha,
            test_hash=test_hash,
            status="inconclusive",
            reason=f"Lỗi thu thập/thiết lập test trên head ({h1.outcome}); không coi là tái hiện lỗi hành vi.",
            repairable_error=(h1.assertion_summary or h1.log_excerpt)[:500],
            runs=runs,
        )
    if h1.outcome in ("timeout", "infra_error"):
        return TestCaseEvidence(
            finding_id=finding_id,
            head_repository_id=head_repo_id if type(head_repo_id) is int else None,
            head_sha=head_sha,
            base_sha=base_sha,
            test_hash=test_hash,
            status="inconclusive",
            reason="Lượt chạy vượt giới hạn thời gian hoặc sandbox gặp sự cố hạ tầng.",
            runs=runs,
        )
    if h1.outcome == "passed":
        return TestCaseEvidence(
            finding_id=finding_id,
            head_repository_id=head_repo_id if type(head_repo_id) is int else None,
            head_sha=head_sha,
            base_sha=base_sha,
            test_hash=test_hash,
            status="not_reproduced",
            reason="Test chạy thành công (pass) trên head nên chưa tái hiện được lỗi.",
            runs=runs,
        )

    # Run H2 in a second clean sandbox to rule out flakiness before claiming reproduced.
    h2 = _normalize_run_against_ast(
        executor.execute(make_request("head", head_repo_full, head_sha), deadline),
        expected_names,
    )
    runs.append(h2)
    if h2.outcome != "failed":
        return TestCaseEvidence(
            finding_id=finding_id,
            head_repository_id=head_repo_id if type(head_repo_id) is int else None,
            head_sha=head_sha,
            base_sha=base_sha,
            test_hash=test_hash,
            status="inconclusive",
            reason="Kết quả không nhất quán giữa hai lượt chạy độc lập trên head (flaky).",
            runs=runs,
        )

    # Run B1 on base_sha only when the contract applies to both base and head.
    if (getattr(proposal, "is_contract_compatible_with_base", False)
            and re.fullmatch(r"[0-9a-f]{40}", base_sha)
            and base_sha != head_sha):
        b1 = _normalize_run_against_ast(
            executor.execute(make_request("base", base_repo_full, base_sha), deadline),
            expected_names,
        )
        runs.append(b1)
        if b1.outcome == "passed":
            return TestCaseEvidence(
                finding_id=finding_id,
                head_repository_id=head_repo_id if type(head_repo_id) is int else None,
                head_sha=head_sha,
                base_sha=base_sha,
                test_hash=test_hash,
                status="regression",
                reason="Cùng test và contract: pass trên base, tái hiện lỗi ổn định trên head.",
                runs=runs,
            )
        if b1.outcome == "failed":
            return TestCaseEvidence(
                finding_id=finding_id,
                head_repository_id=head_repo_id if type(head_repo_id) is int else None,
                head_sha=head_sha,
                base_sha=base_sha,
                test_hash=test_hash,
                status="reproduced",
                reason="Đã tái hiện lỗi ổn định trên head (test cũng thất bại trên base).",
                runs=runs,
            )
        return TestCaseEvidence(
            finding_id=finding_id,
            head_repository_id=head_repo_id if type(head_repo_id) is int else None,
            head_sha=head_sha,
            base_sha=base_sha,
            test_hash=test_hash,
            status="reproduced",
            reason=f"Đã tái hiện lỗi ổn định trên head; chưa kiểm chứng được trên base ({b1.outcome}).",
            runs=runs,
        )

    return TestCaseEvidence(
        finding_id=finding_id,
        head_repository_id=head_repo_id if type(head_repo_id) is int else None,
        head_sha=head_sha,
        base_sha=base_sha,
        test_hash=test_hash,
        status="reproduced",
        reason="Đã tái hiện hành vi sai ổn định qua 2 lượt chạy độc lập trên head.",
        runs=runs,
    )


def evidence_label(status: EvidenceStatus) -> str:
    return {
        "proposed": "Test tái hiện đề xuất — chưa chạy",
        "reproduced": "Đã tái hiện hành vi sai trên head",
        "regression": "Đã xác nhận hồi quy giữa base và head",
        "not_reproduced": "Test này chưa tái hiện được lỗi",
        "inconclusive": "Chưa thể kết luận",
        "stale": "Kết quả thuộc commit cũ",
    }[status]
