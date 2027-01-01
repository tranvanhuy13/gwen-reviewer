import base64
import hashlib
import hmac
import json
import os
import time
import unittest
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

import app as entrypoint
import testcase as tc
import testcase_context as tc_context
import testcase_runner as tc_runner
import testcase_selection as tc_sel

HEAD_SHA = "a" * 40
BASE_SHA = "b" * 40


def _make_resp(data, status_code=200):
    resp = MagicMock(status_code=status_code)
    resp.__enter__.return_value = resp
    resp.iter_content.return_value = [json.dumps(data).encode()]
    resp.json.return_value = data
    return resp


def _b64_file(text: str) -> dict:
    raw = text.encode("utf-8")
    return {"type": "file", "size": len(raw), "encoding": "base64", "content": base64.b64encode(raw).decode()}


def _sample_proposal(**overrides) -> tc.TestProposal:
    data = {
        "path": "pagination.py",
        "line": 2,
        "target_symbol": "paginate",
        "input_case": "paginate([1], page_size=0)",
        "actual_behavior": "ZeroDivisionError instead of ValueError",
        "explanation": "Removed zero check causes ZeroDivisionError.",
        "expected": "Raises ValueError when page_size <= 0",
        "contract_source": "pr_description",
        "contract_source_type": "pr_description",
        "contract_excerpt": "page_size must be positive; 0 raises ValueError.",
        "is_contract_compatible_with_base": True,
        "framework": "pytest",
        "test_path": "tests/test_gwen_pagination.py",
        "test_code": (
            "import pytest\n"
            "from pagination import paginate\n\n"
            "def test_rejects_zero_page_size():\n"
            "    with pytest.raises(ValueError):\n"
            "        paginate([1], page_size=0)\n"
        ),
        **overrides,
    }
    return tc.TestProposal(**data)


class FakeSandboxExecutor:
    def __init__(self, outcomes: list[tc_runner.ExecutionRun], enabled: bool = True):
        self._enabled = enabled
        self._outcomes = list(outcomes)
        self.requests: list[tc_runner.SandboxRequest] = []

    @property
    def enabled(self) -> bool:
        return self._enabled

    def execute(self, request: tc_runner.SandboxRequest, deadline: float) -> tc_runner.ExecutionRun:
        self.requests.append(request)
        if not self._outcomes:
            return tc_runner.ExecutionRun(revision=request.revision, sha=request.sha, outcome="infra_error")
        return self._outcomes.pop(0)


class ContextAndHarvesterRedesignTests(unittest.TestCase):
    def test_git_tree_discovers_nested_tests_conftest_and_changed_docs(self):
        pr = {
            "head": {"sha": HEAD_SHA, "repo": {"id": 1, "full_name": "owner/repo"}},
            "base": {"sha": BASE_SHA, "repo": {"id": 1, "full_name": "owner/repo"}},
            "body": "Contract described in docs/spec.md.",
        }
        tree_payload = {
            "truncated": False,
            "tree": [
                {"type": "blob", "path": "src/pagination.py"},
                {"type": "blob", "path": "tests/unit/nested/test_pagination.py"},
                {"type": "blob", "path": "tests/unit/conftest.py"},
                {"type": "blob", "path": "docs/spec.md"},
            ],
        }
        head_contents = {
            "src/pagination.py": "def paginate(items, page_size):\n    return len(items) // page_size\n",
            "tests/unit/nested/test_pagination.py": "from pagination import paginate\ndef test_ok():\n    assert paginate([1, 2], 1) == 2\n",
            "tests/unit/conftest.py": "import pytest\n@pytest.fixture\ndef sample_items():\n    return [1, 2]\n",
            "docs/spec.md": "page_size must be positive; 0 raises ValueError.\n",
        }
        base_contents = {
            "src/pagination.py": 'def paginate(items, page_size):\n    """page_size must be positive."""\n    if page_size <= 0:\n        raise ValueError("bad")\n    return len(items) // page_size\n',
            "tests/unit/nested/test_pagination.py": head_contents["tests/unit/nested/test_pagination.py"],
        }

        def respond(url, **kwargs):
            if "/git/trees/" in url:
                return _make_resp(tree_payload)
            if "/pulls/" in url and "/comments" in url:
                return _make_resp([])
            ref = kwargs["params"]["ref"]
            path = url.split("/contents/")[1]
            store = head_contents if ref == HEAD_SHA else base_contents
            return _make_resp(_b64_file(store[path]))

        files = [
            {"filename": "src/pagination.py", "status": "modified", "testcase_lines": [2]},
            {"filename": "docs/spec.md", "status": "modified"},
        ]
        with patch.object(tc_context.requests, "get", side_effect=respond):
            ctx = tc_context.get_source_context(
                pr, files, {"Authorization": "Bearer tok"}, time.monotonic() + 30,
                use_git_tree=True, include_base=True, repo="owner/repo", pr_number=5,
            )
        self.assertIn("tests/unit/nested/test_pagination.py", ctx["files"])
        self.assertIn("tests/unit/conftest.py", ctx["files"])
        self.assertIn("docs/spec.md", ctx["files"])
        self.assertIn("src/pagination.py", ctx.get("base_files", {}))
        self.assertIn("tests/unit/nested/test_pagination.py", ctx.get("base_files", {}))

    def test_gwen_review_blockers_filter_exact_head_sha_and_bot_only(self):
        comments = [
            {"id": 1, "commit_id": HEAD_SHA, "user": {"type": "Bot"}, "path": "pagination.py", "line": 2,
             "body": "🔴 **BLOCKER**: Zero page_size crashes\n\n```suggestion\nif page_size <= 0: raise ValueError\n```"},
            {"id": 2, "commit_id": BASE_SHA, "user": {"type": "Bot"}, "path": "pagination.py", "line": 2,
             "body": "🔴 **BLOCKER**: Old commit comment"},
            {"id": 3, "commit_id": HEAD_SHA, "user": {"type": "User"}, "path": "pagination.py", "line": 2,
             "body": "BLOCKER from human"},
            {"id": 4, "commit_id": HEAD_SHA, "user": {"type": "Bot"}, "path": "pagination.py", "line": 2,
             "body": "💡 SUGGESTION: rename variable"},
        ]
        with patch.object(tc_context.requests, "get", return_value=_make_resp(comments)):
            blockers = tc_context.get_gwen_review_blockers("owner/repo", 1, HEAD_SHA, {}, time.monotonic() + 10)
        self.assertEqual(len(blockers), 1)
        self.assertEqual(blockers[0]["path"], "pagination.py")
        self.assertEqual(blockers[0]["line"], 2)
        self.assertNotIn("```suggestion", blockers[0]["summary"])

    def test_python_profile_validation_in_project_settings(self):
        valid = tc_context.validate_project_settings({"testcase": {"python_profile": "py312-pytest"}})
        self.assertEqual(valid["python_profile"], "py312-pytest")
        for bad in ("py312; rm -rf /", "../profile", "https://evil.test", ""):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                tc_context.validate_project_settings({"testcase": {"python_profile": bad}})


class SelectionAndGatekeeperRedesignTests(unittest.TestCase):
    def test_diff_hunk_with_deletions_and_blocker_linkage_prioritize_candidate(self):
        code = (
            "def helper_a(x):\n    return x + 1\n\n"
            "def helper_b(x):\n    return x + 2\n\n"
            "def helper_c(x):\n    return x + 3\n\n"
            "def paginate(items, page_size):\n    return len(items) // page_size\n"
        )
        patch_text = (
            "@@ -10,5 +10,2 @@\n"
            " def paginate(items, page_size):\n"
            "-    if page_size <= 0:\n"
            "-        raise ValueError('bad')\n"
            "     return len(items) // page_size\n"
        )
        source = {"files": {"pagination.py": code}, "notes": []}
        files = [{"filename": "pagination.py", "testcase_lines": [2, 5, 8, 11], "patch": patch_text}]
        blockers = [{"path": "pagination.py", "line": 11, "summary": "BLOCKER: missing zero guard"}]
        focus = tc_sel.FocusedContext(source, files, {"findings": []}, review_blockers=blockers)
        self.assertEqual(focus.candidates[0]["symbol"], "paginate")
        self.assertIn("-    if page_size <= 0:", focus.candidates[0]["diff_hunk"])
        self.assertIn("BLOCKER: missing zero guard", focus.candidates[0]["review_blockers"][0])

    def test_target_hint_overrides_ranking(self):
        code = "def alpha():\n    return 1\n\ndef beta(x):\n    if x > 0 and x < 10:\n        return x\n    return 0\n"
        source = {"files": {"mod.py": code}, "notes": []}
        files = [{"filename": "mod.py", "testcase_lines": [2, 5, 6]}]
        focus = tc_sel.FocusedContext(source, files, {"findings": []}, target_hint="alpha")
        self.assertEqual(focus.candidates[0]["symbol"], "alpha")

    def test_deep_ast_gatekeeper_rejects_shadowing_mocking_tautology_and_unsafe_calls(self):
        source = {"pagination.py": "def paginate(items, page_size):\n    return len(items) // page_size\n"}
        desc = "page_size must be positive; 0 raises ValueError."
        hunks = {"pagination.py": [{1, 2}]}
        bad_cases = {
            "reimplements_target": (
                "import pytest\nfrom pagination import paginate\n"
                "def paginate(items, page_size):\n    return 0\n"
                "def test_x():\n    assert paginate([1], 0) == 0\n"
            ),
            "mocks_target": (
                "from unittest.mock import patch\nfrom pagination import paginate\n"
                "def test_x():\n    with patch('pagination.paginate', return_value=1):\n        assert paginate([1], 0) == 1\n"
            ),
            "assert_false": (
                "from pagination import paginate\ndef test_x():\n    paginate([1], 1)\n    assert False\n"
            ),
            "unconditional_fail": (
                "import pytest\nfrom pagination import paginate\ndef test_x():\n    paginate([1], 1)\n    pytest.fail('boom')\n"
            ),
            "no_assertion": (
                "from pagination import paginate\ndef test_x():\n    paginate([1], 1)\n"
            ),
            "never_calls_target": (
                "from pagination import paginate\ndef test_x():\n    assert 1 + 1 == 2\n"
            ),
            "forbidden_subprocess": (
                "import subprocess\nfrom pagination import paginate\ndef test_x():\n    assert paginate([1], 1) == 1\n"
            ),
            "long_sleep": (
                "import time\nfrom pagination import paginate\ndef test_x():\n    time.sleep(5)\n    assert paginate([1], 1) == 1\n"
            ),
        }
        for label, code in bad_cases.items():
            with self.subTest(label=label):
                prop = _sample_proposal(test_code=code)
                res = tc.validate_proposals(tc.TestcaseResult(tests=[prop]), source, desc, hunks)
                self.assertEqual(res.tests, [], f"Expected {label} to be rejected")

    def test_independent_contract_corpus_rejects_head_code_body_and_short_excerpts(self):
        source = {
            "files": {
                "pagination.py": 'def paginate(items, page_size):\n    """page_size must be positive."""\n    return len(items) // page_size\n',
                "docs/spec.md": "page_size must be positive; 0 raises ValueError.\n",
            },
            "notes": [],
        }
        focus = tc_sel.FocusedContext(source, [{"filename": "pagination.py", "testcase_lines": [3]}], {"findings": []})
        corpus = focus.independent_contracts()
        hunks = {"pagination.py": [{3}]}

        # Head code body is NOT an independent contract.
        bad_code_contract = _sample_proposal(
            line=3, contract_source="pagination.py", contract_excerpt="return len(items) // page_size",
        )
        res = tc.validate_proposals(
            tc.TestcaseResult(tests=[bad_code_contract]), focus.validation_files(), "", hunks, contract_corpus=corpus,
        )
        self.assertEqual(res.tests, [])

        # Docstring IS an independent contract.
        good_doc_contract = _sample_proposal(
            line=3, contract_source="pagination.py", contract_excerpt="page_size must be positive.",
        )
        res_ok = tc.validate_proposals(
            tc.TestcaseResult(tests=[good_doc_contract]), focus.validation_files(), "", hunks, contract_corpus=corpus,
        )
        self.assertEqual(len(res_ok.tests), 1)

        # Too-short excerpt is rejected.
        short_contract = _sample_proposal(line=3, contract_source="docs/spec.md", contract_excerpt="0 raises")
        res_short = tc.validate_proposals(
            tc.TestcaseResult(tests=[short_contract]), focus.validation_files(), "", hunks, contract_corpus=corpus,
        )
        self.assertEqual(res_short.tests, [])


class BoundedRepairAndExecutionPlaneTests(unittest.TestCase):
    def setUp(self):
        self.pr = {
            "head": {"sha": HEAD_SHA, "repo": {"id": 10, "full_name": "owner/repo"}},
            "base": {"sha": BASE_SHA, "repo": {"id": 10, "full_name": "owner/repo"}},
            "title": "Refactor pagination",
            "body": "page_size must be positive; 0 raises ValueError.",
        }
        self.source = {
            "files": {"pagination.py": "def paginate(items, page_size):\n    return len(items) // page_size\n"},
            "notes": [],
        }
        self.files = [{
            "filename": "pagination.py", "status": "modified",
            "patch": "@@ -1,4 +1,2 @@\n def paginate(items, page_size):\n-    if page_size <= 0:\n-        raise ValueError\n     return len(items) // page_size",
        }]

    def test_model_priority_explicitly_includes_gemini_4_hydrogen_within_call_budget(self):
        self.assertEqual(
            tc.TESTCASE_MODEL_PRIORITY,
            (
                "gemini-3.8-flash",
                "gemini-3.6-flash",
                "gemini-4-hydrogen",
                "gemini-3.5-flash-lite",
                "gemini-3.1-flash-lite",
            ),
        )
        self.assertLess(tc.TESTCASE_MODEL_PRIORITY.index("gemini-4-hydrogen"), tc.MAX_MODEL_CALLS)
        self.assertEqual(tc.testcase_timeout_ms("gemini-4-hydrogen"), 90_000)
        self.assertEqual(tc.testcase_timeout_ms("gemini-3.8-flash"), 45_000)

    def test_technical_repair_succeeds_when_contract_stays_locked(self):
        broken_import = _sample_proposal(
            test_code="import pytest\nfrom wrong_mod import paginate\ndef test_zero():\n    with pytest.raises(ValueError):\n        paginate([1], 0)\n",
        )
        repaired_good = _sample_proposal()
        progress = MagicMock()
        with patch.object(tc, "get_pr_info", side_effect=[self.pr, self.pr]), patch.object(
            tc, "get_pr_files", return_value=self.files,
        ), patch.object(tc, "get_source_context", return_value=self.source), patch.object(
            tc, "get_artifact_context", return_value={"reports": [], "notes": []},
        ), patch.object(tc, "get_project_settings", return_value=dict(tc_context.DEFAULT_PROJECT)), patch.object(
            tc, "call_gemini_json", side_effect=[
                tc.TestcaseResult(tests=[broken_import]),
                tc.TestcaseResult(tests=[repaired_good]),
            ],
        ) as call_model:
            outcome = tc._run(
                "owner/repo", 1, {}, "key", tc.DEFAULT_TESTCASE_MODEL, 7, progress, time.monotonic() + 120,
            )
        self.assertEqual(outcome["status"], "testcase_generated")
        self.assertEqual(outcome["test_count"], 1)
        self.assertEqual(call_model.call_count, 2)
        self.assertEqual(outcome["usage"]["technical_repairs"], 1)

    def test_immutable_contract_lock_rejects_repair_that_alters_expected(self):
        broken_import = _sample_proposal(
            test_code="import pytest\nfrom wrong_mod import paginate\ndef test_zero():\n    with pytest.raises(ValueError):\n        paginate([1], 0)\n",
        )
        cheating_repair = _sample_proposal(expected="Raises ZeroDivisionError")
        progress = MagicMock()
        with patch.object(tc, "get_pr_info", side_effect=[self.pr, self.pr]), patch.object(
            tc, "get_pr_files", return_value=self.files,
        ), patch.object(tc, "get_source_context", return_value=self.source), patch.object(
            tc, "get_artifact_context", return_value={"reports": [], "notes": []},
        ), patch.object(tc, "get_project_settings", return_value=dict(tc_context.DEFAULT_PROJECT)), patch.object(
            tc, "call_gemini_json", side_effect=[
                tc.TestcaseResult(tests=[broken_import]),
                tc.TestcaseResult(tests=[cheating_repair]),
            ],
        ):
            outcome = tc._run(
                "owner/repo", 1, {}, "key", tc.DEFAULT_TESTCASE_MODEL, 7, progress, time.monotonic() + 120,
            )
        self.assertEqual(outcome["test_count"], 0)
        self.assertEqual(outcome["status"], "validation_rejected")

    def test_execution_plane_verdict_matrix_and_log_sanitization(self):
        project = {**tc_context.DEFAULT_PROJECT, "python_profile": "py312-pytest"}
        prop = _sample_proposal()
        head_fail = tc_runner.ExecutionRun(
            revision="head", sha=HEAD_SHA, environment_id="py312-pytest",
            collected_test_ids=["tests/test_gwen_pagination.py::test_rejects_zero_page_size"],
            outcome="failed", exit_code=1, duration_ms=120,
            assertion_summary="DID NOT RAISE ValueError; raised ZeroDivisionError",
            actual_summary="ZeroDivisionError: integer division or modulo by zero",
            log_excerpt="Traceback ... ghs_secret12345678901234567890",
        )
        base_pass = tc_runner.ExecutionRun(
            revision="base", sha=BASE_SHA, environment_id="py312-pytest",
            collected_test_ids=["tests/test_gwen_pagination.py::test_rejects_zero_page_size"],
            outcome="passed", exit_code=0, duration_ms=95,
        )

        # 1. Regression: H1 fail + H2 fail + B1 pass
        ev = tc_runner.verify_proposal(
            finding_id="tc-1", proposal=prop, pr_info=self.pr, project=project,
            executor=FakeSandboxExecutor([head_fail, head_fail, base_pass]), deadline=time.monotonic() + 120,
        )
        self.assertEqual(ev.status, "regression")
        self.assertEqual(len(ev.runs), 3)

        # 2. Flaky: H1 fail + H2 pass -> inconclusive
        head_pass = base_pass.model_copy(update={"revision": "head", "sha": HEAD_SHA})
        ev_flaky = tc_runner.verify_proposal(
            finding_id="tc-2", proposal=prop, pr_info=self.pr, project=project,
            executor=FakeSandboxExecutor([head_fail, head_pass]), deadline=time.monotonic() + 120,
        )
        self.assertEqual(ev_flaky.status, "inconclusive")

        # 3. Not reproduced: H1 pass
        ev_nr = tc_runner.verify_proposal(
            finding_id="tc-3", proposal=prop, pr_info=self.pr, project=project,
            executor=FakeSandboxExecutor([head_pass]), deadline=time.monotonic() + 120,
        )
        self.assertEqual(ev_nr.status, "not_reproduced")

        # 4. Uncollected test exit != 0 downgraded to collection_error -> inconclusive
        fake_fail = head_fail.model_copy(update={"collected_test_ids": []})
        ev_uncollected = tc_runner.verify_proposal(
            finding_id="tc-4", proposal=prop, pr_info=self.pr, project=project,
            executor=FakeSandboxExecutor([fake_fail]), deadline=time.monotonic() + 120,
        )
        self.assertEqual(ev_uncollected.status, "inconclusive")
        self.assertEqual(ev_uncollected.runs[0].outcome, "collection_error")

        # 5. Log sanitizer strips secrets
        sanitized = tc_runner.sanitize_sandbox_log("token ghs_secret12345678901234567890 AIzaSyDummyKey123456789012345")
        self.assertNotIn("ghs_secret", sanitized)
        self.assertNotIn("AIzaSy", sanitized)
        self.assertIn("[REDACTED]", sanitized)

    def test_progressive_publish_and_stale_guard_with_sandbox(self):
        project = {**tc_context.DEFAULT_PROJECT, "python_profile": "py312-pytest"}
        head_fail = tc_runner.ExecutionRun(
            revision="head", sha=HEAD_SHA, environment_id="py312-pytest",
            collected_test_ids=["tests/test_gwen_pagination.py::test_rejects_zero_page_size"],
            outcome="failed", exit_code=1, duration_ms=110,
            assertion_summary="Failed: DID NOT RAISE ValueError",
            actual_summary="ZeroDivisionError",
        )
        base_pass = tc_runner.ExecutionRun(
            revision="base", sha=BASE_SHA, environment_id="py312-pytest",
            collected_test_ids=["tests/test_gwen_pagination.py::test_rejects_zero_page_size"],
            outcome="passed", exit_code=0, duration_ms=90,
        )
        executor = FakeSandboxExecutor([head_fail, head_fail, base_pass])
        progress = MagicMock()
        with patch.object(tc, "get_pr_info", side_effect=[self.pr, self.pr]), patch.object(
            tc, "get_pr_files", return_value=self.files,
        ), patch.object(tc, "get_source_context", return_value=self.source), patch.object(
            tc, "get_artifact_context", return_value={"reports": [], "notes": []},
        ), patch.object(tc, "get_project_settings", return_value=project), patch.object(
            tc, "call_gemini_json", return_value=tc.TestcaseResult(tests=[_sample_proposal()]),
        ):
            outcome = tc._run(
                "owner/repo", 1, {}, "key", tc.DEFAULT_TESTCASE_MODEL, 7, progress,
                time.monotonic() + 180, executor=executor,
            )
        self.assertEqual(outcome["status"], "regression_confirmed")
        self.assertEqual(outcome["evidences"], {"1": "regression"})
        self.assertEqual(outcome["usage"]["sandbox_runs"], 3)
        # Checkpoint 1 preview happened before final publish.
        self.assertTrue(any("đang xác minh trong sandbox" in str(c.args[0]) for c in progress.phase.call_args_list))
        final_body = progress.publish.call_args.args[0]
        self.assertIn("Đã xác nhận hồi quy giữa base và head", final_body)
        self.assertIn("ZeroDivisionError", final_body)


class WebhookTargetHintTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {
            "GITHUB_WEBHOOK_SECRET": "test-secret",
            "UPSTASH_REDIS_REST_URL": "",
            "UPSTASH_REDIS_REST_TOKEN": "",
            "QSTASH_TOKEN": "",
            "QSTASH_WORKER_URL": "",
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.client = TestClient(entrypoint.app)

    def _post(self, body_text: str):
        payload = {
            "action": "created",
            "issue": {"number": 1, "pull_request": {}},
            "sender": {"login": "tranvanhuy13", "type": "User"},
            "comment": {"id": 456, "body": body_text},
            "repository": {"full_name": "tranvanhuy13/gemini-pr-reviewer"},
            "installation": {"id": 123},
        }
        raw = json.dumps(payload).encode()
        sig = hmac.new(b"test-secret", raw, hashlib.sha256).hexdigest()
        return self.client.post(
            "/webhook", content=raw,
            headers={"X-GitHub-Event": "issue_comment", "X-Hub-Signature-256": "sha256=" + sig},
        )

    def test_optional_target_hint_is_extracted_only_for_safe_python_targets(self):
        with patch.object(entrypoint.github_app, "_handle_testcase_job") as job:
            resp = self._post("/gw tc `src/pagination.py:paginate`")
        self.assertEqual(resp.status_code, 202)
        job.assert_called_once_with(
            "tranvanhuy13/gemini-pr-reviewer", 1, 123, 456, target_hint="src/pagination.py:paginate",
        )

        # Unsafe traversal path is ignored cleanly (falls back to normal 4-arg call).
        with patch.object(entrypoint.github_app, "_handle_testcase_job") as job:
            resp = self._post("/gw tc ../secret.py")
        self.assertEqual(resp.status_code, 202)
        job.assert_called_once_with("tranvanhuy13/gemini-pr-reviewer", 1, 123, 456)


if __name__ == "__main__":
    unittest.main()
