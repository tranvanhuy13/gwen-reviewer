import base64
import hashlib
import hmac
import json
import os
import time
import unittest
from unittest.mock import Mock, patch

import jwt
from fastapi.testclient import TestClient

import app as entrypoint
from job_queue import QStashQueue, QueueUnavailable, verify_qstash_signature


def _sign_qstash(body: bytes, url: str, key: str = "sig-current") -> str:
    digest = base64.urlsafe_b64encode(hashlib.sha256(body).digest()).rstrip(b"=").decode("ascii")
    now = int(time.time())
    return jwt.encode(
        {"iss": "Upstash", "sub": url, "exp": now + 300, "nbf": now - 5, "body": digest},
        key,
        algorithm="HS256",
    )


class QStashQueueTests(unittest.TestCase):
    def test_enqueue_sends_headers_and_returns_message_id(self):
        env = {
            "QSTASH_TOKEN": "qtok",
            "QSTASH_WORKER_URL": "https://worker.example/internal/worker",
            "QSTASH_FAILURE_CALLBACK_URL": "https://worker.example/internal/dlq",
            "QSTASH_RETRIES": "3",
            "QSTASH_TIMEOUT": "15m",
        }
        with patch.dict(os.environ, env, clear=False), patch("job_queue.requests.post") as post:
            post.return_value = Mock(json=Mock(return_value={"messageId": "msg_123"}))
            queue = QStashQueue()
            msg_id = queue.enqueue({"repo": "o/r"}, deduplication_id="o/r:1:review")
        self.assertEqual(msg_id, "msg_123")
        self.assertEqual(
            post.call_args.args[0],
            "https://qstash.upstash.io/v2/publish/https://worker.example/internal/worker",
        )
        headers = post.call_args.kwargs["headers"]
        self.assertEqual(headers["Upstash-Retries"], "3")
        self.assertEqual(headers["Upstash-Deduplication-Id"], "o/r:1:review")
        self.assertEqual(headers["Upstash-Failure-Callback"], "https://worker.example/internal/dlq")
        self.assertEqual(headers["Upstash-Timeout"], "15m")

    def test_incomplete_or_insecure_config_raises_queue_unavailable(self):
        with patch.dict(os.environ, {"QSTASH_TOKEN": "qtok", "QSTASH_WORKER_URL": ""}, clear=False):
            with self.assertRaises(QueueUnavailable):
                QStashQueue().enqueue({"repo": "o/r"})
        with patch.dict(
            os.environ,
            {"QSTASH_TOKEN": "qtok", "QSTASH_WORKER_URL": "http://insecure.example/worker"},
            clear=False,
        ):
            with self.assertRaises(QueueUnavailable):
                QStashQueue().enqueue({"repo": "o/r"})

    def test_signature_verification_supports_key_rotation_and_rejects_tampering(self):
        body = b'{"repo":"owner/repo"}'
        url = "https://worker.example/internal/worker"
        sig_next = _sign_qstash(body, url, key="sig-next")
        with patch.dict(
            os.environ,
            {"QSTASH_CURRENT_SIGNING_KEY": "sig-current", "QSTASH_NEXT_SIGNING_KEY": "sig-next"},
            clear=False,
        ):
            claims = verify_qstash_signature(sig_next, body, url)
            self.assertEqual(claims["sub"], url)
            with self.assertRaises(ValueError):
                verify_qstash_signature(sig_next, b'{"repo":"tampered"}', url)
            with self.assertRaises(ValueError):
                verify_qstash_signature(sig_next, body, "https://other.example/internal/worker")


class DurableWorkerEndpointTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(
            os.environ,
            {
                "GITHUB_WEBHOOK_SECRET": "test-secret",
                "UPSTASH_REDIS_REST_URL": "",
                "UPSTASH_REDIS_REST_TOKEN": "",
                "QSTASH_TOKEN": "qtok",
                "QSTASH_WORKER_URL": "https://worker.example/internal/worker",
                "QSTASH_FAILURE_CALLBACK_URL": "https://worker.example/internal/dlq",
                "QSTASH_CURRENT_SIGNING_KEY": "sig-current",
            },
            clear=False,
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        self.client = TestClient(entrypoint.app)

    def _post_webhook(self, command: str = "@gwen review"):
        payload = {
            "action": "created",
            "issue": {"number": 7, "pull_request": {}},
            "sender": {"login": "tranvanhuy13", "type": "User"},
            "comment": {"id": 999, "body": command},
            "repository": {"full_name": "tranvanhuy13/gemini-pr-reviewer"},
            "installation": {"id": 123},
        }
        body = json.dumps(payload).encode()
        sig = hmac.new(b"test-secret", body, hashlib.sha256).hexdigest()
        return self.client.post(
            "/webhook",
            content=body,
            headers={"X-GitHub-Event": "issue_comment", "X-Hub-Signature-256": "sha256=" + sig},
        )

    def test_webhook_enqueues_to_qstash_instead_of_background_task(self):
        with patch.object(entrypoint.github_app.QStashQueue, "enqueue", return_value="msg_42") as enqueue, patch.object(
            entrypoint.github_app, "_handle_review_job"
        ) as handler:
            response = self._post_webhook()
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()["status"], "enqueued")
        self.assertEqual(response.json()["message_id"], "msg_42")
        enqueue.assert_called_once()
        handler.assert_not_called()

    def test_internal_worker_verifies_signature_and_runs_handler(self):
        payload = {
            "repo": "tranvanhuy13/gemini-pr-reviewer",
            "pr_number": 7,
            "installation_id": 123,
            "comment_id": 999,
            "task": "review",
            "owner": "",
            "budget": 1260,
        }
        raw = json.dumps(payload).encode()
        sig = _sign_qstash(raw, "https://worker.example/internal/worker")
        with patch.object(entrypoint.github_app, "_handle_review_job") as handler:
            bad = self.client.post("/internal/worker", content=raw)
            self.assertEqual(bad.status_code, 401)
            ok = self.client.post(
                "/internal/worker",
                content=raw,
                headers={"Upstash-Signature": sig},
            )
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.json()["status"], "completed")
        handler.assert_called_once_with("tranvanhuy13/gemini-pr-reviewer", 7, 123, 999)

    def test_internal_dlq_notifies_pr_after_exhausted_retries(self):
        original = {
            "repo": "tranvanhuy13/gemini-pr-reviewer",
            "pr_number": 7,
            "installation_id": 123,
            "comment_id": 999,
            "task": "review",
            "owner": "",
        }
        envelope = {"sourceBody": base64.b64encode(json.dumps(original).encode()).decode("ascii")}
        raw = json.dumps(envelope).encode()
        sig = _sign_qstash(raw, "https://worker.example/internal/dlq")
        with patch.object(entrypoint.github_app, "_get_installation_token", return_value="tok"), patch.object(
            entrypoint.github_app, "post_status_comment"
        ) as post_status:
            response = self.client.post(
                "/internal/dlq",
                content=raw,
                headers={"Upstash-Signature": sig},
            )
        self.assertEqual(response.status_code, 200)
        post_status.assert_called_once()
        self.assertIn("thất bại", post_status.call_args.args[3])


if __name__ == "__main__":
    unittest.main()
