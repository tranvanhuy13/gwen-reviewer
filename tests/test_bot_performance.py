import base64
import json
import os
import time
import unittest
from unittest.mock import MagicMock, patch

import fakeredis
import requests
from fastapi.testclient import TestClient

import app as entrypoint
import review
import testcase as tc
import testcase_context as tc_context
import testcase_selection as tc_sel
from test_job_queue import _sign_qstash


class ReviewPerformanceAndBugfixTests(unittest.TestCase):
    def test_build_diff_payload_skips_noise_and_prioritizes_source_files(self):
        files = [
            {
                "filename": "a_docs.md",
                "status": "modified",
                "patch": "@@ -1,1 +1,2 @@\n # doc\n+updated",
            },
            {
                "filename": "package-lock.json",
                "status": "modified",
                "patch": "@@ -1,1 +1,2 @@\n {}\n+" + ("x" * 5000),
            },
            {
                "filename": "z_core.py",
                "status": "modified",
                "patch": "@@ -1,1 +1,2 @@\n def run():\n+    return 1",
            },
        ]
        diff_text, hunks = review.build_diff_payload(files)
        self.assertIn("z_core.py", hunks)
        self.assertNotIn("package-lock.json", hunks)
        self.assertIn("bỏ qua patch file lock/tự sinh", diff_text)
        self.assertLess(diff_text.index("### File: z_core.py"), diff_text.index("### File: a_docs.md"))

    def test_compact_diff_handles_real_markdown_headers_from_build_diff_payload(self):
        files = [
            {
                "filename": "a_config.json",
                "status": "modified",
                "patch": "@@ -1,1 +1,2 @@\n {\n+" + ("\"k\": 1," * 200),
            },
            {
                "filename": "z_service.py",
                "status": "modified",
                "patch": "@@ -1,1 +1,2 @@\n def calc(x):\n+    return x + 1",
            },
        ]
        diff_text, _ = review.build_diff_payload(files)
        compacted = review.compact_diff_for_fast_fallback(diff_text, limit=180)
        self.assertIn("z_service.py", compacted)
        self.assertLessEqual(len(compacted), 180)

    def test_max_output_tokens_and_dynamic_thinking_budget(self):
        self.assertGreaterEqual(review.MAX_OUTPUT_TOKENS, 8_192)
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(review.review_thinking_config("gemini-4-hydrogen", prompt_chars=1_000).thinking_budget, 512)
            self.assertEqual(review.review_thinking_config("gemini-4-hydrogen", prompt_chars=20_000).thinking_budget, 2048)
            self.assertEqual(review.review_thinking_config("gemini-3.5-flash-lite", prompt_chars=20_000).thinking_budget, 0)
            self.assertEqual(review.review_thinking_config("gemini-4-hydrogen", fast_mode=True, prompt_chars=20_000).thinking_budget, 0)

    def test_post_review_422_fallback_does_not_duplicate_out_of_hunk_comments(self):
        inline_c = review.ReviewComment(
            path="app.py", line=2, body="Inline issue\n\n```suggestion\nx = 2\n```", severity="BLOCKER",
        )
        outside_c = review.ReviewComment(
            path="other.py", line=99, body="Outside hunk issue", severity="SUGGESTION",
        )
        rejected = MagicMock(status_code=422, text="Invalid position")
        accepted = MagicMock(status_code=200)
        accepted.json.return_value = {}
        with patch.object(review.requests, "post", side_effect=[rejected, accepted]) as post:
            result = review.post_review(
                "owner/repo", 1, "sha1", {},
                review.ReviewResult(summary="Summary", comments=[inline_c, outside_c]),
                {"app.py": [{1, 2, 3}]},
            )
        fallback_body = post.call_args_list[1].kwargs["json"]["body"]
        self.assertEqual(fallback_body.count("Outside hunk issue"), 1)
        self.assertEqual(fallback_body.count("Inline issue"), 1)
        self.assertEqual(result["inline_comments"], 0)
        self.assertEqual(result["fallback_comments"], 2)

    def test_stale_head_downgrades_approval_to_comment(self):
        progress = MagicMock()
        progress.__enter__.return_value = progress
        with patch.object(review, "ReviewProgress", return_value=progress), patch.object(
            review, "get_pr_info", side_effect=[
                {"head": {"sha": "old-sha"}, "title": "PR", "body": "Body"},
                {"head": {"sha": "new-sha"}, "title": "PR", "body": "Body"},
            ],
        ), patch.object(
            review, "get_pr_files", return_value=[{"filename": "a.py", "status": "modified", "patch": "@@ -1,1 +1,2 @@\n x = 1\n+y = 2"}],
        ), patch.object(
            review, "get_artifact_context", return_value={"reports": [], "notes": []},
        ), patch.object(
            review, "call_gemini_review", return_value=review.ReviewResult(summary="Looks good"),
        ), patch.object(
            review.requests, "post", return_value=MagicMock(status_code=200, json=MagicMock(return_value={})),
        ) as post:
            result = review.run_pr_review("owner/repo", 1, "tok", "key", "gemini-4-hydrogen")
        self.assertEqual(result["status"], "reviewed")
        self.assertTrue(result.get("stale"))
        self.assertEqual(result["event"], "COMMENT")
        payload = post.call_args.kwargs["json"]
        self.assertEqual(payload["event"], "COMMENT")
        self.assertIn("stale", payload["body"].lower())

    def test_review_falls_back_on_500_502_and_404(self):
        for status_code, reason in ((500, "api_error"), (502, "api_error"), (404, "model_not_found")):
            with self.subTest(status_code=status_code):
                progress = MagicMock()
                progress.__enter__.return_value = progress
                with patch.object(review, "ReviewProgress", return_value=progress), patch.object(
                    review, "get_pr_info", return_value={"head": {"sha": "sha1"}, "title": "T", "body": "B"},
                ), patch.object(
                    review, "get_pr_files", return_value=[],
                ), patch.object(
                    review, "build_diff_payload", return_value=("+ ok", {}),
                ), patch.object(
                    review, "get_artifact_context", return_value={"reports": [], "notes": []},
                ), patch.object(
                    review, "call_gemini_review", side_effect=[
                        review.ModelUnavailable(review.MODEL_PRIORITY[0], reason, status_code),
                        review.ReviewResult(summary="Recovered"),
                    ],
                ) as call, patch.object(
                    review, "post_review", return_value={"event": "APPROVE", "inline_comments": 0, "fallback_comments": 0},
                ):
                    result = review.run_pr_review("owner/repo", 1, "tok", "key", review.MODEL_PRIORITY[0])
                self.assertEqual(result["status"], "reviewed")
                self.assertEqual(result["model"], review.MODEL_PRIORITY[1])
                self.assertEqual(call.call_count, 2)


class TestcaseAlgorithmTests(unittest.TestCase):
    def test_validate_proposals_accepts_package_level_submodule_import(self):
        project = tc_context.validate_project_settings({"testcase": {"working_directory": "backend"}})
        source = {"backend/pkg/calc.py": "def div(a, b):\n    return a / b\n"}
        prop = tc.TestProposal(
            path="backend/pkg/calc.py",
            line=2,
            explanation="Division by zero",
            expected="ValueError",
            contract_source="pr_description",
            contract_excerpt="b=0 raises ValueError",
            framework="pytest",
            test_path="tests/test_gwen_div.py",
            test_code="import pytest\nfrom pkg import calc\ndef test_div():\n    with pytest.raises(ValueError):\n        calc.div(1, 0)\n",
        )
        result = tc.validate_proposals(
            tc.TestcaseResult(tests=[prop]),
            source,
            "b=0 raises ValueError",
            {"backend/pkg/calc.py": [{1, 2}]},
            project=project,
        )
        self.assertEqual(len(result.tests), 1)

    def test_deletion_only_patch_still_produces_eligible_candidate(self):
        patch_text = "@@ -1,4 +1,3 @@\n def withdraw(amount):\n-    if amount <= 0:\n-        raise ValueError('bad')\n     return amount\n"
        files = [{"filename": "bank.py", "status": "modified", "patch": patch_text}]
        eligible, excluded = tc_sel.eligible_changes(files, {"findings": []})
        self.assertEqual(excluded, 0)
        self.assertEqual(len(eligible), 1)
        self.assertTrue(eligible[0]["testcase_lines"])

    def test_risk_scoring_prioritizes_complex_and_described_symbols(self):
        code = (
            "def fmt_a(x):\n    return str(x)\n\n"
            "def fmt_b(x):\n    return str(x)\n\n"
            "def fmt_c(x):\n    return str(x)\n\n"
            "def calculate_discount(price, pct):\n"
            "    if price < 0 or pct > 100:\n"
            "        raise ValueError('invalid')\n"
            "    return price - (price * pct / 100)\n"
        )
        source = {"files": {"pricing.py": code}, "notes": []}
        changed_lines = [2, 5, 8, 11, 12, 13]
        focus = tc_sel.FocusedContext(
            source,
            [{"filename": "pricing.py", "testcase_lines": changed_lines}],
            {"findings": []},
            description="Fix calculate_discount boundary handling.",
        )
        symbols = [c["symbol"] for c in focus.candidates]
        self.assertIn("calculate_discount", symbols)
        self.assertEqual(symbols[0], "calculate_discount")

    def test_speculative_missing_tests_do_not_starve_source_files(self):
        sha = "a" * 40
        pr = {"head": {"sha": sha, "repo": {"id": 1, "full_name": "owner/repo"}}, "body": ""}
        contents = {
            "pkg/a.py": "from pkg.helper import run\ndef f():\n    return run()\n",
            "pkg/helper.py": "def run():\n    return 1\n",
        }

        def make_resp(data):
            resp = MagicMock(status_code=200)
            resp.__enter__.return_value = resp
            resp.iter_content.return_value = [json.dumps(data).encode()]
            return resp

        def respond(url, **kwargs):
            path = url.split("/contents/")[1]
            if path == "tests":
                return make_resp([])
            if path not in contents:
                resp = make_resp({})
                resp.raise_for_status.side_effect = requests.HTTPError("404")
                return resp
            raw = contents[path].encode()
            return make_resp({"type": "file", "size": len(raw), "encoding": "base64", "content": base64.b64encode(raw).decode()})

        with patch.object(tc_context.requests, "get", side_effect=respond), patch.object(tc_context, "MAX_FILES", 2):
            result = tc_context.get_source_context(
                pr,
                [{"filename": "pkg/a.py", "testcase_lines": [3]}],
                {},
                time.monotonic() + 30,
            )
        self.assertEqual(set(result["files"]), {"pkg/a.py", "pkg/helper.py"})

    def test_testcase_skips_cooling_model_via_shared_model_state(self):
        sha = "a" * 40
        pr = {"head": {"sha": sha, "repo": {"id": 1, "full_name": "owner/repo"}}, "title": "T", "body": "Zero fails"}
        source = {"files": {"calc.py": "def div(x):\n    return 1 / x\n"}, "notes": []}
        fake_redis = fakeredis.FakeRedis(decode_responses=True)

        def redis_post(url, **kwargs):
            res = fake_redis.execute_command(*kwargs["json"])
            return MagicMock(json=MagicMock(return_value={"result": res}))

        progress = MagicMock()
        with patch.dict(os.environ, {
            "UPSTASH_REDIS_REST_URL": "https://redis.example",
            "UPSTASH_REDIS_REST_TOKEN": "secret",
        }, clear=False), patch("review_model_state.requests.post", side_effect=redis_post):
            state = tc.ModelState("api-key", time.monotonic() + 200)
            state.failure(tc.DEFAULT_TESTCASE_MODEL, "overloaded")

            with patch.object(tc, "get_pr_info", side_effect=[pr, pr]), patch.object(
                tc, "get_pr_files", return_value=[{"filename": "calc.py", "status": "added", "patch": "@@ -0,0 +1,2 @@\n+def div(x):\n+    return 1 / x"}],
            ), patch.object(
                tc, "get_artifact_context", return_value={"reports": [], "notes": []},
            ), patch.object(
                tc, "get_project_settings", return_value=dict(tc_context.DEFAULT_PROJECT),
            ), patch.object(
                tc, "get_source_context", return_value=source,
            ), patch.object(
                tc, "call_gemini_json", return_value=tc.TestcaseResult(),
            ) as call_model:
                outcome = tc._run("owner/repo", 1, {}, "api-key", tc.DEFAULT_TESTCASE_MODEL, 7, progress, time.monotonic() + 100)
        self.assertEqual(outcome["model"], tc.TESTCASE_MODEL_PRIORITY[1])
        self.assertEqual(call_model.call_args.args[4], tc.TESTCASE_MODEL_PRIORITY[1])
        self.assertIsNotNone(call_model.call_args.kwargs.get("thinking_config"))


class WorkerReliabilityAndCacheTests(unittest.TestCase):
    def setUp(self):
        entrypoint.github_app._clear_installation_token_cache()

    def tearDown(self):
        entrypoint.github_app._clear_installation_token_cache()

    def test_installation_token_is_cached_within_ttl(self):
        resp = MagicMock()
        resp.json.return_value = {"token": "cached-tok"}
        with patch.object(entrypoint.github_app, "_create_app_jwt", return_value="jwt"), patch.object(
            entrypoint.github_app.requests, "post", return_value=resp,
        ) as post:
            first = entrypoint.github_app._get_installation_token(42)
            second = entrypoint.github_app._get_installation_token(42)
        self.assertEqual(first, "cached-tok")
        self.assertEqual(second, "cached-tok")
        post.assert_called_once()

    def test_internal_worker_returns_503_and_preserves_lease_on_transient_token_error(self):
        client = TestClient(entrypoint.app)
        payload = {
            "repo": "tranvanhuy13/gemini-pr-reviewer",
            "pr_number": 7,
            "installation_id": 123,
            "comment_id": 999,
            "task": "review",
            "owner": "owner-123",
            "budget": 1260,
        }
        raw = json.dumps(payload).encode()
        url = "https://worker.example/internal/worker"
        sig = _sign_qstash(raw, url)
        with patch.dict(os.environ, {
            "QSTASH_WORKER_URL": url,
            "QSTASH_CURRENT_SIGNING_KEY": "sig-current",
        }, clear=False), patch.object(
            entrypoint.github_app.JobAdmission, "start", return_value=True,
        ), patch.object(
            entrypoint.github_app.JobAdmission, "release",
        ) as release, patch.object(
            entrypoint.github_app, "_get_installation_token", side_effect=requests.ConnectionError("transient"),
        ):
            response = client.post("/internal/worker", content=raw, headers={"Upstash-Signature": sig})
        self.assertEqual(response.status_code, 503)
        release.assert_not_called()

    def test_missing_gemini_api_key_posts_status_comment(self):
        with patch.dict(os.environ, {"GEMINI_API_KEY": ""}, clear=False), patch.object(
            entrypoint.github_app, "_get_installation_token", return_value="tok",
        ), patch.object(
            entrypoint.github_app, "_react_to_mention",
        ), patch.object(
            entrypoint.github_app, "post_status_comment",
        ) as status_comment:
            entrypoint.github_app._handle_review_job("owner/repo", 1, 10, 456)
        status_comment.assert_called_once()
        self.assertIn("GEMINI_API_KEY", status_comment.call_args.args[3])


if __name__ == "__main__":
    unittest.main()
