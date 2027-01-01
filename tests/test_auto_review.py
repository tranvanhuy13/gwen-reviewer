import base64
import hashlib
import hmac
import json
import os
import time
import unittest
from unittest.mock import MagicMock, Mock, patch

import fakeredis
import requests
from fastapi.testclient import TestClient

import app as entrypoint
import auto_review as ar
import review
import testcase_context as tc_context
from job_admission import AdmissionUnavailable, JobAdmission
from test_job_queue import _sign_qstash

HEAD_SHA = "a" * 40
NEW_SHA = "b" * 40
BASE_SHA = "c" * 40


def _make_resp(data, status_code=200):
    resp = MagicMock(status_code=status_code)
    resp.__enter__.return_value = resp
    resp.iter_content.return_value = [json.dumps(data).encode()]
    resp.json.return_value = data
    return resp


def _b64_json(obj: dict) -> dict:
    raw = json.dumps(obj).encode("utf-8")
    return {"type": "file", "size": len(raw), "encoding": "base64", "content": base64.b64encode(raw).decode()}


class AutoReviewPolicyAndLogicTests(unittest.TestCase):
    def test_gwen_json_supports_both_testcase_and_auto_review_without_breaking_testcase(self):
        cfg = {
            "testcase": {"working_directory": "backend"},
            "auto_review": {"enabled": True, "allow_approve": True},
        }
        # testcase_context accepts top-level auto_review key but NEVER exposes or trusts it.
        project = tc_context.validate_project_settings(cfg)
        self.assertEqual(project["working_directory"], "backend")
        self.assertNotIn("auto_review", project)

        policy = ar.validate_auto_review_policy(cfg)
        self.assertTrue(policy.enabled)
        self.assertTrue(policy.allow_approve)

        # Unknown top-level keys remain rejected.
        with self.assertRaises(ValueError):
            tc_context.validate_project_settings({"unknown": {}})

    def test_policy_is_strictly_base_pinned_and_fails_closed(self):
        def respond(url, **kwargs):
            # Policy loader must request base_sha, never head_sha.
            self.assertEqual(kwargs["params"], {"ref": BASE_SHA})
            return _make_resp(_b64_json({"auto_review": {"enabled": True, "debounce_sync_seconds": 90}}))

        with patch.object(ar.requests, "get", side_effect=respond):
            policy = ar.get_auto_review_policy("owner/repo", BASE_SHA, {}, time.monotonic() + 10)
        self.assertTrue(policy.enabled)
        self.assertFalse(policy.allow_approve)  # Safe default!
        self.assertEqual(policy.debounce_sync_seconds, 90)

        # Symlink or malformed config fails closed (enabled=False).
        with patch.object(ar.requests, "get", return_value=_make_resp({"type": "symlink"})):
            self.assertFalse(ar.get_auto_review_policy("owner/repo", BASE_SHA, {}).enabled)

    def test_all_checks_passed_aggregator_handles_reruns_pending_and_required_checks(self):
        check_runs = {
            "check_runs": [
                {"id": 1, "name": "checks", "status": "completed", "conclusion": "failure"},
                {"id": 2, "name": "checks", "status": "completed", "conclusion": "success"},
                {"id": 3, "name": "Vercel", "status": "completed", "conclusion": "neutral"},
                {"id": 4, "name": "Gwen Review", "status": "in_progress", "conclusion": None},
            ],
        }
        empty_status = {"total_count": 0, "state": "pending", "statuses": []}
        with patch.object(ar.requests, "get", side_effect=[_make_resp(check_runs), _make_resp(empty_status)]):
            self.assertTrue(ar.are_all_checks_passed("owner/repo", HEAD_SHA, {}))

        # Pending non-self check blocks auto-review.
        pending = {"check_runs": [{"id": 5, "name": "checks", "status": "in_progress", "conclusion": None}]}
        with patch.object(ar.requests, "get", side_effect=[_make_resp(pending), _make_resp(empty_status)]):
            self.assertFalse(ar.are_all_checks_passed("owner/repo", HEAD_SHA, {}))

        # Required check must strictly be success (not neutral).
        with patch.object(ar.requests, "get", side_effect=[_make_resp(check_runs), _make_resp(empty_status)]):
            self.assertFalse(ar.are_all_checks_passed("owner/repo", HEAD_SHA, {}, required_checks=("Vercel",)))

    def test_zero_llm_short_circuit_and_removed_file_guard(self):
        trivial = [
            {"filename": "README.md", "status": "modified", "patch": "@@ -1 +1 @@\n-old\n+new"},
            {"filename": "package-lock.json", "status": "modified", "patch": "@@ -1 +1 @@\n-1\n+2"},
            {"filename": "app.py", "status": "modified", "patch": "@@ -1,2 +1,3 @@\n x = 1\n+# only a comment\n+   "},
        ]
        self.assertFalse(ar.has_meaningful_code_changes(trivial))

        meaningful = [{"filename": "app.py", "status": "modified", "patch": "@@ -1 +1 @@\n-return 1\n+return 2"}]
        self.assertTrue(ar.has_meaningful_code_changes(meaningful))

        # Deleting a large patchless Python file is conservatively treated as meaningful.
        removed_large = [{"filename": "legacy_auth.py", "status": "removed"}]
        self.assertTrue(ar.has_meaningful_code_changes(removed_large))

    def test_risk_based_model_routing_only_downgrades_small_low_risk_changes(self):
        small = [{"filename": "utils/format.py", "patch": "@@ -1 +1 @@\n-x = 1\n+x = 2"}]
        self.assertEqual(ar.select_auto_review_model(small, "gemini-4-hydrogen"), "gemini-3.8-flash")

        risky_path = [{"filename": "services/auth_guard.py", "patch": "@@ -1 +1 @@\n-x = 1\n+x = 2"}]
        self.assertEqual(ar.select_auto_review_model(risky_path, "gemini-4-hydrogen"), "gemini-4-hydrogen")

        deleted_guard = [{"filename": "utils/calc.py", "patch": "@@ -1,2 +1 @@\n-if x <= 0:\n-    raise ValueError()"}]
        self.assertEqual(ar.select_auto_review_model(deleted_guard, "gemini-4-hydrogen"), "gemini-4-hydrogen")

    def test_delta_review_intersects_pr_hunks_and_falls_back_on_force_push(self):
        pr_hunks = {"calc.py": [{1, 2, 3}]}
        compare_ahead = {
            "status": "ahead",
            "files": [
                {"filename": "calc.py", "status": "modified", "patch": "@@ -1,2 +1,3 @@\n def f(x):\n+    if x == 0:\n+        return 0"},
                {"filename": "outside_pr.py", "status": "modified", "patch": "@@ -1 +1 @@\n-a\n+b"},
            ],
        }
        with patch.object(ar.requests, "get", return_value=_make_resp(compare_ahead)):
            delta = ar.build_delta_review_context(
                "owner/repo", NEW_SHA, HEAD_SHA, pr_hunks,
                [{"path": "calc.py", "line": 2, "summary": "BLOCKER: zero division"}], {},
            )
        self.assertIsNotNone(delta)
        assert delta is not None
        diff_text, safe_hunks, _ = delta
        self.assertIn("[DELTA REVIEW]", diff_text)
        self.assertIn("BLOCKER: zero division", diff_text)
        self.assertIn("calc.py", safe_hunks)
        self.assertNotIn("outside_pr.py", safe_hunks)

        # Force-push (404) or diverged history returns None so caller safely falls back to Full Review.
        with patch.object(ar.requests, "get", return_value=_make_resp({}, status_code=404)):
            self.assertIsNone(ar.build_delta_review_context("owner/repo", NEW_SHA, HEAD_SHA, pr_hunks, [], {}))
        with patch.object(ar.requests, "get", return_value=_make_resp({"status": "diverged", "files": []})):
            self.assertIsNone(ar.build_delta_review_context("owner/repo", NEW_SHA, HEAD_SHA, pr_hunks, [], {}))

    def test_post_review_respects_allow_approve_false_without_affecting_manual_review(self):
        ok_resp = MagicMock(status_code=200)
        ok_resp.json.return_value = {}
        with patch.object(review.requests, "post", return_value=ok_resp) as post:
            res_auto = review.post_review(
                "owner/repo", 1, HEAD_SHA, {}, review.ReviewResult(summary="Clean"),
                {}, allow_approve=False,
            )
            res_manual = review.post_review(
                "owner/repo", 1, HEAD_SHA, {}, review.ReviewResult(summary="Clean"),
                {},
            )
        self.assertEqual(res_auto["event"], "COMMENT")
        self.assertEqual(res_manual["event"], "APPROVE")
        self.assertIn("không tự động Approve", post.call_args_list[0].kwargs["json"]["body"])


class AutoAdmissionAndWebhookIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.redis = fakeredis.FakeRedis(decode_responses=True)
        self.env = patch.dict(os.environ, {
            "GITHUB_WEBHOOK_SECRET": "test-secret",
            "UPSTASH_REDIS_REST_URL": "https://redis.example",
            "UPSTASH_REDIS_REST_TOKEN": "redis-secret",
            "GWEN_JOB_NAMESPACE": "test-auto-jobs",
            "GWEN_JOB_MAX_CONCURRENCY": "2",
            "QSTASH_TOKEN": "qtok",
            "QSTASH_WORKER_URL": "https://worker.example/internal/worker",
            "QSTASH_FAILURE_CALLBACK_URL": "https://worker.example/internal/dlq",
            "QSTASH_CURRENT_SIGNING_KEY": "sig-current",
        }, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.p_adm = patch("job_admission.requests.post", side_effect=self._redis_post)
        self.p_auto = patch("auto_review.requests.post", side_effect=self._redis_post)
        self.p_adm.start()
        self.p_auto.start()
        self.addCleanup(self.p_adm.stop)
        self.addCleanup(self.p_auto.stop)
        self.client = TestClient(entrypoint.app)

    def _redis_post(self, url, **kwargs):
        res = self.redis.execute_command(*kwargs["json"])
        return Mock(json=Mock(return_value={"result": res}))

    def _sign_gh(self, body: bytes) -> str:
        return "sha256=" + hmac.new(b"test-secret", body, hashlib.sha256).hexdigest()

    def test_manual_command_during_active_auto_job_gets_pr_busy_without_503_or_broken_link(self):
        auto_job = JobAdmission(
            "tranvanhuy13/gemini-pr-reviewer", 1, "review", None, 270,
            request_key=f"auto:1:{HEAD_SHA}:r0:a0", trigger_source="auto",
        )
        self.assertEqual(auto_job.admit().status, "accepted")

        manual_job = JobAdmission("tranvanhuy13/gemini-pr-reviewer", 1, "review", 456, 270)
        decision = manual_job.admit()
        self.assertEqual(decision.status, "pr_busy")
        self.assertEqual(decision.active_comment_id, 0)
        self.assertEqual(decision.active_source, "auto")

        # Notice message never renders broken #issuecomment-0 link.
        with patch.object(entrypoint.github_app, "_get_installation_token", return_value="tok"), patch.object(
            entrypoint.github_app, "_react_to_mention",
        ), patch.object(entrypoint.github_app, "post_status_comment") as post_status:
            entrypoint.github_app._handle_admission_notice(
                "tranvanhuy13/gemini-pr-reviewer", 1, 123, 456, "review", "pr_busy", 0, "auto",
            )
        msg = post_status.call_args.args[3]
        self.assertNotIn("#issuecomment-0", msg)
        self.assertIn("auto-review", msg)

        # Malformed [2, 0, 1] (comment source with 0 id) still fails closed.
        with patch("job_admission.requests.post", return_value=Mock(json=Mock(return_value={"result": [2, 0, 1]}))):
            with self.assertRaises(AdmissionUnavailable):
                JobAdmission("owner/repo", 1, "review", 999, 270).admit()

    def test_check_suite_enqueues_debounced_job_once_without_holding_concurrency_slot(self):
        pr_info = {
            "state": "open", "draft": False, "labels": [],
            "user": {"login": "tranvanhuy13", "type": "User"},
            "head": {"sha": HEAD_SHA}, "base": {"sha": BASE_SHA},
        }
        suite_payload = {
            "action": "completed",
            "repository": {"full_name": "tranvanhuy13/gemini-pr-reviewer"},
            "installation": {"id": 123},
            "check_suite": {"conclusion": "success", "head_sha": HEAD_SHA, "pull_requests": [{"number": 7}]},
        }
        raw = json.dumps(suite_payload).encode()
        with patch.object(entrypoint.github_app, "_get_installation_token", return_value="tok"), patch.object(
            entrypoint.github_app, "get_pr_info", return_value=pr_info,
        ), patch.object(
            entrypoint.github_app, "get_auto_review_policy", return_value=ar.AutoReviewPolicy(enabled=True),
        ), patch.object(
            entrypoint.github_app, "are_all_checks_passed", return_value=True,
        ), patch.object(
            entrypoint.github_app.QStashQueue, "enqueue", return_value="msg_auto_1",
        ) as enqueue:
            first = self.client.post(
                "/webhook", content=raw,
                headers={"X-GitHub-Event": "check_suite", "X-Hub-Signature-256": self._sign_gh(raw)},
            )
            # Duplicate check_suite for same SHA is deduplicated atomically.
            second = self.client.post(
                "/webhook", content=raw,
                headers={"X-GitHub-Event": "check_suite", "X-Hub-Signature-256": self._sign_gh(raw)},
            )
        self.assertEqual(first.status_code, 202)
        self.assertEqual(first.json()["status"], "enqueued")
        self.assertEqual(second.json()["status"], "ignored")
        self.assertEqual(second.json()["reason"], "already_enqueued")
        enqueue.assert_called_once()
        self.assertEqual(enqueue.call_args.kwargs["delay_seconds"], 20)
        # No active JobAdmission concurrency slot is occupied during debounce wait!
        probe = JobAdmission("tranvanhuy13/gemini-pr-reviewer", 7, "review", 1, 270)
        self.assertEqual(self.redis.zcard(probe.slots_key), 0)

    def test_enqueue_failure_rolls_back_sha_claim_for_clean_retry(self):
        pr_info = {
            "state": "open", "draft": False, "labels": [],
            "user": {"login": "tranvanhuy13", "type": "User"},
            "head": {"sha": HEAD_SHA}, "base": {"sha": BASE_SHA},
        }
        auto_state = ar.AutoReviewState()
        queue = entrypoint.github_app.QStashQueue()
        with patch.object(entrypoint.github_app, "_get_installation_token", return_value="tok"), patch.object(
            entrypoint.github_app, "get_pr_info", return_value=pr_info,
        ), patch.object(
            entrypoint.github_app, "get_auto_review_policy", return_value=ar.AutoReviewPolicy(enabled=True),
        ), patch.object(
            entrypoint.github_app, "are_all_checks_passed", return_value=True,
        ), patch.object(
            queue, "enqueue", side_effect=[entrypoint.github_app.QueueUnavailable("down"), "msg_retry_ok"],
        ):
            r1 = entrypoint.github_app._maybe_schedule_auto_review(
                "tranvanhuy13/gemini-pr-reviewer", 7, 123, HEAD_SHA, "opened", auto_state, queue,
            )
            r2 = entrypoint.github_app._maybe_schedule_auto_review(
                "tranvanhuy13/gemini-pr-reviewer", 7, 123, HEAD_SHA, "opened", auto_state, queue,
            )
        self.assertEqual(r1["reason"], "queue_unavailable")
        self.assertEqual(r2["status"], "enqueued")

    def test_worker_aborts_superseded_sha_reschedules_on_busy_and_dlq_stays_silent(self):
        # 1. Newer push records NEW_SHA -> worker for HEAD_SHA aborts before touching Gemini.
        ar.AutoReviewState().record_latest_sha("tranvanhuy13/gemini-pr-reviewer", 7, NEW_SHA)
        payload = {
            "repo": "tranvanhuy13/gemini-pr-reviewer", "pr_number": 7, "installation_id": 123,
            "comment_id": None, "task": "auto_review", "owner": "", "budget": 1260,
            "expected_head_sha": HEAD_SHA, "reschedules": 0,
        }
        raw = json.dumps(payload).encode()
        sig = _sign_qstash(raw, "https://worker.example/internal/worker")
        with patch.object(entrypoint.github_app, "_handle_auto_review_job") as handler:
            resp = self.client.post("/internal/worker", content=raw, headers={"Upstash-Signature": sig})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["status"], "superseded")
        handler.assert_not_called()

        # 2. When slots are busy, auto_review reschedules ONCE instead of raising 503 into DLQ.
        ar.AutoReviewState().record_latest_sha("tranvanhuy13/gemini-pr-reviewer", 7, HEAD_SHA)
        with patch.dict(os.environ, {"GWEN_JOB_MAX_CONCURRENCY": "1"}):
            JobAdmission("other/repo", 9, "review", 100, 270).admit()
            with patch.object(entrypoint.github_app.QStashQueue, "enqueue", return_value="msg_resched") as re_enq:
                resp_busy = self.client.post("/internal/worker", content=raw, headers={"Upstash-Signature": sig})
        self.assertEqual(resp_busy.status_code, 200)
        self.assertEqual(resp_busy.json()["status"], "rescheduled")
        self.assertEqual(re_enq.call_args.kwargs["delay_seconds"], 30)

        # 3. DLQ for auto_review never posts a noisy failure comment to PR.
        dlq_body = json.dumps({"sourceBody": base64.b64encode(raw).decode()}).encode()
        dlq_sig = _sign_qstash(dlq_body, "https://worker.example/internal/dlq")
        with patch.object(entrypoint.github_app, "post_status_comment") as post_status:
            dlq_resp = self.client.post("/internal/dlq", content=dlq_body, headers={"Upstash-Signature": dlq_sig})
        self.assertEqual(dlq_resp.status_code, 200)
        post_status.assert_not_called()

    def test_qstash_retry_after_transient_503_is_not_dropped_as_duplicate(self):
        ar.AutoReviewState().record_latest_sha("tranvanhuy13/gemini-pr-reviewer", 7, HEAD_SHA)
        payload = {
            "repo": "tranvanhuy13/gemini-pr-reviewer", "pr_number": 7, "installation_id": 123,
            "comment_id": None, "task": "auto_review", "owner": "", "budget": 1260,
            "expected_head_sha": HEAD_SHA, "reschedules": 0,
        }
        raw = json.dumps(payload).encode()
        sig = _sign_qstash(raw, "https://worker.example/internal/worker")
        with patch.object(
            entrypoint.github_app, "_handle_auto_review_job",
            side_effect=[entrypoint.github_app.RetryableWorkerError("transient"), {"status": "reviewed"}],
        ) as handler:
            r1 = self.client.post(
                "/internal/worker", content=raw,
                headers={"Upstash-Signature": sig, "Upstash-Retried": "0"},
            )
            r2 = self.client.post(
                "/internal/worker", content=raw,
                headers={"Upstash-Signature": sig, "Upstash-Retried": "1"},
            )
        self.assertEqual(r1.status_code, 503)
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.json()["status"], "completed")
        self.assertEqual(handler.call_count, 2)


if __name__ == "__main__":
    unittest.main()
