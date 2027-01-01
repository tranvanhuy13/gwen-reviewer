"""Opt-in auto-CI review pipeline: base-pinned policy, check aggregation, delta diff, and Redis state."""

import base64
import hashlib
import json
import logging
import os
import re
import time
from dataclasses import dataclass
from typing import Any

import requests

from review import (
    DOC_DIFF_SUFFIXES,
    MODEL_PRIORITY,
    NOISE_DIFF_FILENAMES,
    NOISE_DIFF_SUFFIXES,
    build_diff_payload,
    request_timeout,
)
from testcase_context import safe_path

logger = logging.getLogger(__name__)

SAFE_REF = re.compile(r"^[A-Za-z0-9._/-]{1,120}$")
SAFE_LABEL = re.compile(r"^[A-Za-z0-9 _.:/-]{1,64}$")
SAFE_CHECK_NAME = re.compile(r"^[A-Za-z0-9 _.:/()\[\]-]{1,120}$")
HIGH_RISK_PATH_TOKENS = (
    "auth", "security", "crypto", "secret", "token", "permission",
    "payment", "billing", "sql", "migration", "webhook", "admission", "sandbox",
)
SELF_CHECK_PREFIXES = ("gwen", "gemini code review")
MAX_DELTA_FILES = 30
MAX_DELTA_DIFF_CHARS = 60_000
LATEST_SHA_TTL = 86_400
ENQUEUED_SHA_TTL = 86_400
PR_STATE_TTL = 7 * 86_400

ALLOWED_AUTO_REVIEW_KEYS = {
    "enabled",
    "allow_approve",
    "auto_testcase_on_blocker",
    "max_auto_reviews_per_pr",
    "debounce_opened_seconds",
    "debounce_sync_seconds",
    "required_checks",
    "skip_labels",
    "risk_based_routing",
    "delta_review",
}

# Atomically update latest_sha, check duplicate SHA enqueue, and check per-PR cap.
# Returns: {claimed(0/1), reason_code(0=ok, 1=already_enqueued, 2=max_reviews)}
CLAIM_ENQUEUE = """
redis.call('SET', KEYS[1], ARGV[1], 'EX', ARGV[2])
if redis.call('EXISTS', KEYS[2]) == 1 then
  return {0, 1}
end
local count = tonumber(redis.call('HGET', KEYS[3], 'count') or '0') or 0
if count >= tonumber(ARGV[3]) then
  return {0, 2}
end
redis.call('SET', KEYS[2], '1', 'EX', ARGV[4])
return {1, 0}
"""

RECORD_OUTCOME = """
local count = (tonumber(redis.call('HGET', KEYS[1], 'count') or '0') or 0) + 1
redis.call('HSET', KEYS[1],
  'count', count,
  'last_reviewed_sha', ARGV[1],
  'has_open_blocker', ARGV[2],
  'last_event', ARGV[3]
)
redis.call('EXPIRE', KEYS[1], ARGV[4])
return count
"""


@dataclass(frozen=True)
class AutoReviewPolicy:
    enabled: bool = False
    allow_approve: bool = False
    auto_testcase_on_blocker: bool = False
    max_auto_reviews_per_pr: int = 3
    debounce_opened_seconds: int = 20
    debounce_sync_seconds: int = 120
    required_checks: tuple[str, ...] = ()
    skip_labels: tuple[str, ...] = ("skip-ai-review", "wip")
    risk_based_routing: bool = True
    delta_review: bool = True


def _valid_ref(ref: str) -> bool:
    return bool(ref and SAFE_REF.fullmatch(ref) and ".." not in ref and not ref.startswith("/"))


def validate_auto_review_policy(config: Any) -> AutoReviewPolicy:
    """Parse and strictly validate only the auto_review section; fail closed on invalid input."""
    if not isinstance(config, dict):
        raise ValueError("Invalid .gwen.json root object")
    raw = config.get("auto_review")
    if raw is None:
        return AutoReviewPolicy(enabled=False)
    if not isinstance(raw, dict) or set(raw) - ALLOWED_AUTO_REVIEW_KEYS:
        raise ValueError("Unsupported keys in auto_review configuration")

    def bool_field(name: str, default: bool) -> bool:
        val = raw.get(name, default)
        if not isinstance(val, bool):
            raise ValueError(f"auto_review.{name} must be boolean")
        return val

    def int_field(name: str, default: int, lo: int, hi: int) -> int:
        val = raw.get(name, default)
        if type(val) is not int or not (lo <= val <= hi):
            raise ValueError(f"auto_review.{name} must be integer in [{lo}, {hi}]")
        return val

    def list_field(name: str, default: tuple[str, ...], pattern: re.Pattern[str]) -> tuple[str, ...]:
        if name not in raw:
            return default
        val = raw[name]
        if not isinstance(val, list) or len(val) > 20:
            raise ValueError(f"auto_review.{name} must be a bounded list")
        items: list[str] = []
        for entry in val:
            if not isinstance(entry, str) or not pattern.fullmatch(entry.strip()):
                raise ValueError(f"Invalid item in auto_review.{name}")
            items.append(entry.strip())
        return tuple(dict.fromkeys(items))

    return AutoReviewPolicy(
        enabled=bool_field("enabled", False),
        allow_approve=bool_field("allow_approve", False),
        auto_testcase_on_blocker=bool_field("auto_testcase_on_blocker", False),
        max_auto_reviews_per_pr=int_field("max_auto_reviews_per_pr", 3, 1, 10),
        debounce_opened_seconds=int_field("debounce_opened_seconds", 20, 0, 300),
        debounce_sync_seconds=int_field("debounce_sync_seconds", 120, 0, 300),
        required_checks=list_field("required_checks", (), SAFE_CHECK_NAME),
        skip_labels=list_field("skip_labels", ("skip-ai-review", "wip"), SAFE_LABEL),
        risk_based_routing=bool_field("risk_based_routing", True),
        delta_review=bool_field("delta_review", True),
    )


def get_auto_review_policy(
    repo: str, base_ref: str, headers: dict[str, str], deadline: float | None = None,
) -> AutoReviewPolicy:
    """Read auto_review policy ONLY from the trusted base/default branch, never from PR head."""
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo) or not _valid_ref(base_ref):
        return AutoReviewPolicy(enabled=False)
    timeout = request_timeout(deadline, 4.0) if deadline is not None else 4.0
    url = f"https://api.github.com/repos/{repo}/contents/.gwen.json"
    try:
        with requests.get(
            url, headers=headers, params={"ref": base_ref},
            timeout=timeout, stream=True, allow_redirects=False,
        ) as response:
            if response.status_code == 404:
                return AutoReviewPolicy(enabled=False)
            response.raise_for_status()
            if response.status_code != 200:
                return AutoReviewPolicy(enabled=False)
            raw = bytearray()
            for chunk in response.iter_content(4096):
                raw.extend(chunk)
                if len(raw) > 16_384:
                    return AutoReviewPolicy(enabled=False)
        item = json.loads(raw)
        if (not isinstance(item, dict) or item.get("type") != "file"
                or item.get("encoding") != "base64" or item.get("size", 0) > 8192
                or item.get("target") or item.get("submodule_git_url")):
            return AutoReviewPolicy(enabled=False)
        content = base64.b64decode(item["content"].replace("\n", ""), validate=True)
        if len(content) > 8192:
            return AutoReviewPolicy(enabled=False)
        return validate_auto_review_policy(json.loads(content))
    except Exception:
        logger.warning("Failed to load base auto_review policy for %s@%s; failing closed", repo, base_ref)
        return AutoReviewPolicy(enabled=False)


def _is_self_check(name: str) -> bool:
    lower = name.strip().lower()
    return any(lower.startswith(prefix) for prefix in SELF_CHECK_PREFIXES)


def are_all_checks_passed(
    repo: str,
    head_sha: str,
    headers: dict[str, str],
    deadline: float | None = None,
    *,
    required_checks: tuple[str, ...] = (),
) -> bool:
    """Verify all relevant CI checks on head_sha have completed cleanly; fail closed on errors."""
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo) or not re.fullmatch(r"[0-9a-f]{40}", head_sha):
        return False
    timeout = request_timeout(deadline, 6.0) if deadline is not None else 6.0
    try:
        cr_resp = requests.get(
            f"https://api.github.com/repos/{repo}/commits/{head_sha}/check-runs",
            headers=headers, params={"per_page": 100}, timeout=timeout, allow_redirects=False,
        )
        cr_resp.raise_for_status()
        raw_runs = cr_resp.json().get("check_runs", [])
        if not isinstance(raw_runs, list):
            return False
    except Exception:
        logger.warning("Could not fetch check-runs for %s@%s", repo, head_sha[:7])
        return False

    # Keep the latest check run per name (highest id) so re-runs supersede old failures.
    latest_by_name: dict[str, dict[str, Any]] = {}
    for run in raw_runs:
        if not isinstance(run, dict):
            continue
        name = str(run.get("name") or "").strip()
        if not name or _is_self_check(name):
            continue
        run_id = run.get("id")
        prev = latest_by_name.get(name)
        if prev is None or (isinstance(run_id, int) and run_id > int(prev.get("id") or 0)):
            latest_by_name[name] = run

    # Also read legacy commit statuses (non-fatal if absent; fail closed if explicitly failed/pending).
    status_total = 0
    combined_state = ""
    status_contexts: dict[str, str] = {}
    try:
        st_resp = requests.get(
            f"https://api.github.com/repos/{repo}/commits/{head_sha}/status",
            headers=headers, timeout=timeout, allow_redirects=False,
        )
        if st_resp.status_code == 200:
            st_data = st_resp.json()
            if isinstance(st_data, dict):
                status_total = int(st_data.get("total_count") or 0)
                combined_state = str(st_data.get("state") or "")
                for st in st_data.get("statuses", []) or []:
                    if isinstance(st, dict) and st.get("context"):
                        ctx = str(st["context"]).strip()
                        if ctx and not _is_self_check(ctx):
                            status_contexts[ctx] = str(st.get("state") or "")
    except Exception:
        logger.warning("Could not fetch commit status for %s@%s", repo, head_sha[:7])
        return False

    if required_checks:
        for req in required_checks:
            if req in latest_by_name:
                run = latest_by_name[req]
                if run.get("status") != "completed" or run.get("conclusion") != "success":
                    return False
            elif req in status_contexts:
                if status_contexts[req] != "success":
                    return False
            else:
                return False
        return True

    if not latest_by_name and status_total == 0:
        return False

    has_success = False
    for run in latest_by_name.values():
        if run.get("status") != "completed":
            return False
        conclusion = run.get("conclusion")
        if conclusion == "success":
            has_success = True
        elif conclusion not in {"neutral", "skipped"}:
            return False

    if status_total > 0:
        if combined_state == "success":
            has_success = True
        else:
            return False

    return has_success


def has_meaningful_code_changes(files: list[dict[str, Any]]) -> bool:
    """Zero-LLM Short-Circuit: return False when diff only touches lockfiles, docs, comments, or whitespace."""
    for file in files:
        filename = str(file.get("filename") or "")
        if not filename:
            continue
        lower = filename.lower()
        basename = lower.rsplit("/", 1)[-1]
        if basename in NOISE_DIFF_FILENAMES or lower.endswith(NOISE_DIFF_SUFFIXES):
            continue
        if lower.endswith(DOC_DIFF_SUFFIXES):
            continue
        patch = file.get("patch")
        if not isinstance(patch, str) or not patch.strip():
            # Renamed/binary/removed/large code file without patch: treat conservatively as meaningful.
            return True
        is_python = lower.endswith(".py")
        for raw_line in patch.splitlines():
            if raw_line.startswith(("+++", "---", "@@")):
                continue
            if not raw_line.startswith(("+", "-")):
                continue
            content = raw_line[1:].strip()
            if not content:
                continue
            if is_python and content.startswith("#"):
                continue
            if not is_python and content.startswith(("//", "/*", "*")):
                continue
            return True
    return False


def select_auto_review_model(files: list[dict[str, Any]], default_model: str) -> str:
    """Risk-Based Model Routing for auto-review only (manual /gw rv always uses GEMINI_MODEL)."""
    code_files = 0
    changed_lines = 0
    high_risk = False
    for file in files:
        filename = str(file.get("filename") or "")
        lower = filename.lower()
        basename = lower.rsplit("/", 1)[-1]
        if (not filename or basename in NOISE_DIFF_FILENAMES
                or lower.endswith(NOISE_DIFF_SUFFIXES) or lower.endswith(DOC_DIFF_SUFFIXES)):
            continue
        code_files += 1
        if any(token in lower for token in HIGH_RISK_PATH_TOKENS):
            high_risk = True
        patch = str(file.get("patch") or "")
        for raw in patch.splitlines():
            if raw.startswith(("+++", "---", "@@")):
                continue
            if raw.startswith(("+", "-")):
                changed_lines += 1
                stripped = raw[1:].lstrip()
                if raw.startswith("-") and stripped.startswith(("if ", "raise ", "assert ", "return ")):
                    high_risk = True
    if high_risk or code_files > 3 or changed_lines > 80:
        return default_model
    if "gemini-3.8-flash" in MODEL_PRIORITY:
        return "gemini-3.8-flash"
    return default_model


def build_delta_review_context(
    repo: str,
    head_sha: str,
    last_reviewed_sha: str,
    pr_valid_hunks: dict[str, list[set[int]]],
    open_blockers: list[dict[str, Any]],
    headers: dict[str, str],
    deadline: float | None = None,
) -> tuple[str, dict[str, list[set[int]]], list[dict[str, Any]]] | None:
    """Build a safe incremental diff `last_reviewed_sha...head_sha`, falling back to None on force-push/rebase."""
    if (not re.fullmatch(r"[\w.-]+/[\w.-]+", repo)
            or not re.fullmatch(r"[0-9a-f]{40}", head_sha)
            or not re.fullmatch(r"[0-9a-f]{40}", last_reviewed_sha)
            or head_sha == last_reviewed_sha):
        return None
    timeout = request_timeout(deadline, 10.0) if deadline is not None else 10.0
    url = f"https://api.github.com/repos/{repo}/compare/{last_reviewed_sha}...{head_sha}"
    try:
        response = requests.get(url, headers=headers, timeout=timeout, allow_redirects=False)
        if response.status_code != 200:
            logger.info("Delta compare unavailable (%s) for %s; falling back to full review", response.status_code, repo)
            return None
        data = response.json()
        if not isinstance(data, dict) or data.get("status") != "ahead":
            # Force-push / rebase / diverged history: always fall back safely to Full Review.
            logger.info("Delta compare status=%s for %s; falling back to full review", data.get("status"), repo)
            return None
        compare_files = data.get("files")
        if not isinstance(compare_files, list) or not compare_files or len(compare_files) > MAX_DELTA_FILES:
            return None
    except Exception:
        logger.warning("Delta compare request failed for %s; falling back to full review", repo)
        return None

    delta_diff_text, delta_hunks = build_diff_payload(compare_files)
    if not delta_diff_text.strip() or len(delta_diff_text) > MAX_DELTA_DIFF_CHARS:
        return None

    # Intersect delta hunks with actual PR base..head hunks so GitHub never rejects inline comments (HTTP 422).
    safe_hunks: dict[str, list[set[int]]] = {}
    for path, hunks in delta_hunks.items():
        if not safe_path(path) or path not in pr_valid_hunks:
            continue
        pr_lines = set().union(*pr_valid_hunks[path]) if pr_valid_hunks[path] else set()
        intersected = [hunk & pr_lines for hunk in hunks if hunk & pr_lines]
        if intersected:
            safe_hunks[path] = intersected

    header_lines = [
        f"### [DELTA REVIEW] Chỉ rà soát phần thay đổi mới từ `{last_reviewed_sha[:7]}` đến `{head_sha[:7]}`.",
        "Yêu cầu: (1) xác minh các BLOCKER cũ đã được sửa đúng chưa; (2) chỉ báo lỗi phát sinh trong delta mới.",
    ]
    if open_blockers:
        header_lines.append("Các BLOCKER trước đó cần đối chiếu:")
        for item in open_blockers[:5]:
            header_lines.append(f"- `{item.get('path')}:{item.get('line')}`: {str(item.get('summary') or '')[:200]}")
    combined_diff = "\n".join(header_lines) + "\n\n" + delta_diff_text
    return combined_diff, safe_hunks, compare_files


class AutoReviewState:
    """Redis state for auto-review dedup, latest-SHA cancel-in-flight, and delta tracking (no slot locking)."""

    def __init__(self) -> None:
        self.url = os.getenv("UPSTASH_REDIS_REST_URL", "").rstrip("/")
        self.token = os.getenv("UPSTASH_REDIS_REST_TOKEN", "")
        self.enabled = self.url.startswith("https://") and bool(self.token)
        namespace = os.getenv("GWEN_JOB_NAMESPACE", "gwen-jobs")
        scope = hashlib.sha256(f"auto:{namespace}".encode()).hexdigest()[:24]
        self.prefix = f"{{gwen-auto:{scope}}}:"

    def _exec(self, command: list[Any]) -> Any:
        if not self.enabled:
            return None
        try:
            response = requests.post(
                self.url,
                json=command,
                headers={"Authorization": f"Bearer {self.token}"},
                timeout=(1, 2),
                allow_redirects=False,
            )
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict) or payload.get("error"):
                raise ValueError("Invalid Redis auto-state response")
            return payload.get("result")
        except (requests.RequestException, ValueError, TypeError):
            logger.warning("AutoReviewState Redis call unavailable")
            return None

    def _latest_key(self, repo: str, pr_number: int) -> str:
        return f"{self.prefix}latest:{repo.lower()}:{pr_number}"

    def _enqueued_key(self, repo: str, pr_number: int, head_sha: str) -> str:
        return f"{self.prefix}enqueued:{repo.lower()}:{pr_number}:{head_sha}"

    def _pr_state_key(self, repo: str, pr_number: int) -> str:
        return f"{self.prefix}state:{repo.lower()}:{pr_number}"

    def record_latest_sha(self, repo: str, pr_number: int, head_sha: str) -> None:
        if not self.enabled or not re.fullmatch(r"[0-9a-f]{40}", head_sha):
            return
        self._exec(["SET", self._latest_key(repo, pr_number), head_sha, "EX", str(LATEST_SHA_TTL)])

    def is_latest_sha(self, repo: str, pr_number: int, expected_sha: str) -> bool:
        if not self.enabled:
            return True
        current = self._exec(["GET", self._latest_key(repo, pr_number)])
        if isinstance(current, str) and current and current != expected_sha:
            return False
        return True

    def claim_auto_enqueue(
        self, repo: str, pr_number: int, head_sha: str, max_reviews: int,
    ) -> tuple[bool, str]:
        if not self.enabled:
            return False, "redis_unconfigured"
        result = self._exec([
            "EVAL", CLAIM_ENQUEUE, 3,
            self._latest_key(repo, pr_number),
            self._enqueued_key(repo, pr_number, head_sha),
            self._pr_state_key(repo, pr_number),
            head_sha, str(LATEST_SHA_TTL), str(max_reviews), str(ENQUEUED_SHA_TTL),
        ])
        if not isinstance(result, list) or len(result) != 2 or any(type(x) is not int for x in result):
            return False, "storage_unavailable"
        claimed, reason_code = result
        reasons = {0: "claimed", 1: "already_enqueued", 2: "max_reviews_reached"}
        return claimed == 1, reasons.get(reason_code, "storage_unavailable")

    def release_auto_enqueue(self, repo: str, pr_number: int, head_sha: str) -> None:
        """Roll back the SHA enqueue receipt when QStash publish fails transiently."""
        if not self.enabled or not re.fullmatch(r"[0-9a-f]{40}", head_sha):
            return
        self._exec(["DEL", self._enqueued_key(repo, pr_number, head_sha)])

    def get_pr_state(self, repo: str, pr_number: int) -> dict[str, Any]:
        if not self.enabled:
            return {"count": 0, "last_reviewed_sha": "", "has_open_blocker": False}
        raw = self._exec(["HGETALL", self._pr_state_key(repo, pr_number)])
        parsed: dict[str, str] = {}
        if isinstance(raw, list):
            for idx in range(0, len(raw) - 1, 2):
                parsed[str(raw[idx])] = str(raw[idx + 1])
        elif isinstance(raw, dict):
            parsed = {str(k): str(v) for k, v in raw.items()}
        try:
            count = int(parsed.get("count", "0"))
        except ValueError:
            count = 0
        return {
            "count": count,
            "last_reviewed_sha": parsed.get("last_reviewed_sha", ""),
            "has_open_blocker": parsed.get("has_open_blocker") == "1",
            "last_event": parsed.get("last_event", ""),
        }

    def record_review_outcome(
        self, repo: str, pr_number: int, head_sha: str, *, has_blocker: bool, event: str,
    ) -> None:
        if not self.enabled or not re.fullmatch(r"[0-9a-f]{40}", head_sha):
            return
        self._exec([
            "EVAL", RECORD_OUTCOME, 1,
            self._pr_state_key(repo, pr_number),
            head_sha, "1" if has_blocker else "0", event, str(PR_STATE_TTL),
        ])


def pr_has_skip_label(pr_info: dict[str, Any], skip_labels: tuple[str, ...]) -> bool:
    skip_set = {label.lower() for label in skip_labels}
    for label in pr_info.get("labels") or []:
        if isinstance(label, dict) and str(label.get("name") or "").strip().lower() in skip_set:
            return True
    return False


def find_open_prs_for_sha(
    repo: str,
    head_sha: str,
    check_suite: dict[str, Any],
    headers: dict[str, str],
    deadline: float | None = None,
) -> list[int]:
    """Resolve open PR numbers for check_suite head_sha, handling GitHub's empty pull_requests on forks."""
    numbers: list[int] = []
    for item in check_suite.get("pull_requests") or []:
        if isinstance(item, dict) and type(item.get("number")) is int and item["number"] > 0:
            numbers.append(item["number"])
    if numbers:
        return list(dict.fromkeys(numbers))[:3]

    # Fallback ONLY when check_suite belongs to a branch and pull_requests was omitted (e.g. fork PRs).
    head_branch = check_suite.get("head_branch")
    if not isinstance(head_branch, str) or not head_branch:
        return []
    timeout = request_timeout(deadline, 5.0) if deadline is not None else 5.0
    try:
        resp = requests.get(
            f"https://api.github.com/repos/{repo}/pulls",
            headers=headers,
            params={"state": "open", "per_page": "30"},
            timeout=timeout,
            allow_redirects=False,
        )
        resp.raise_for_status()
        pulls = resp.json()
        if not isinstance(pulls, list):
            return []
        for pr in pulls:
            if (isinstance(pr, dict) and (pr.get("head") or {}).get("sha") == head_sha
                    and type(pr.get("number")) is int and pr["number"] > 0):
                numbers.append(pr["number"])
    except Exception:
        logger.warning("Could not resolve open PRs for %s@%s", repo, head_sha[:7])
    return list(dict.fromkeys(numbers))[:3]
