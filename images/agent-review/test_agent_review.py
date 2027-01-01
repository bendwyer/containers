"""Runs the whole job against stand-ins for GitHub and Omnigent.

ALLOWED is every request the job may make. Anything else fails the test, so giving the job a new
ability means changing this list on purpose.
"""

import contextlib
import io
import json
import os
import re
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

REPO = r"/gh/repos/me/[a-z]+"
ALLOWED = [
    ("POST", r"/gh/app/installations/42/access_tokens"),
    ("GET", r"/gh/installation/repositories\?per_page=100"),
    ("GET", REPO + r"/pulls\?state=open&per_page=100"),
    ("GET", REPO + r"/pulls/\d+"),
    ("DELETE", REPO + r"/issues/\d+/labels/agent-review"),
    ("POST", REPO + r"/issues/\d+/comments"),
    ("POST", r"/om/oauth/token"),
    ("GET", r"/om/v1/agents"),
    ("POST", r"/om/v1/sessions"),
    ("PUT", r"/om/v1/sessions/s1/permissions"),
    ("GET", r"/om/v1/sessions/s1"),
    ("GET", r"/om/v1/sessions/s1/items\?order=desc&limit=20"),
    ("DELETE", r"/om/v1/sessions/s1"),
]
GITHUB_TOKEN, OMNIGENT_TOKEN, MACHINE_SECRET = "github-token", "omnigent-token", "machine-secret"


class Fake(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def handle_any(self):
        world, path = self.server.world, self.path
        body = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()
        auth = self.headers.get("Authorization", "").removeprefix("Bearer ")
        world.requests.append((self.command, path, body))
        status, answer = 200, {}
        if not any(m == self.command and re.fullmatch(p, path) for m, p in ALLOWED):
            world.problems.append(f"not allowed: {self.command} {path}")
            status = 500
        elif path.endswith("/access_tokens"):
            answer = {"token": GITHUB_TOKEN}
        elif path == "/om/oauth/token":
            answer = {"access_token": OMNIGENT_TOKEN}
        elif auth != (GITHUB_TOKEN if path.startswith("/gh") else OMNIGENT_TOKEN):
            world.problems.append(f"wrong credential: {self.command} {path}")
        elif path.startswith("/gh/installation/"):
            answer = {"repositories": world.repos}
        elif "/pulls?" in path:
            answer = [p for p in world.pulls if path.startswith(f"/gh/repos/{p['in']}/")]
        elif re.search(r"/pulls/\d+$", path):
            if self.headers["Accept"] != "application/vnd.github.diff":
                world.problems.append("the diff was not asked for as a diff")
            answer = world.diff
        elif path == "/om/v1/agents":
            names = ("pr-review", "outside-pr-review")
            answer = {"data": [{"name": name, "id": f"id-{name}"} for name in names]}
        elif path == "/om/v1/sessions":
            answer = {"id": "s1"}
        elif "/items?" in path:
            part = {"type": "output_text", "text": world.answer}
            answer = {"data": [{"type": "message", "role": "assistant", "content": [part]}]}
        elif path == "/om/v1/sessions/s1" and self.command == "GET":
            answer = {"status": world.status}
        data = (answer if isinstance(answer, str) else json.dumps(answer)).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = do_PUT = do_DELETE = handle_any


def pull(number=1, repo="me/app", head="me/app", labels=("agent-review",), title="A change"):
    return {
        "in": repo,
        "number": number,
        "title": title,
        "body": None,
        "labels": [{"name": name} for name in labels],
        "head": {"repo": head and {"full_name": head}, "ref": "evil-branch"},
        "base": {"repo": {"default_branch": "main"}},
    }


class AgentReview(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{cls.server.server_port}"
        cls.key = (
            rsa.generate_private_key(65537, 2048)
            .private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
            .decode()
        )
        os.environ.update(
            OMNIGENT_URL=base + "/om",
            GITHUB_URL=base + "/gh",
            MACHINE_CLIENT_ID="machine",
            MACHINE_CLIENT_SECRET=MACHINE_SECRET,
            APP_CLIENT_ID="app",
            APP_INSTALLATION_ID="42",
            APP_PRIVATE_KEY=cls.key,
            ADMINS="first second",
        )
        import agent_review

        cls.job = agent_review

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        self.server.world = self
        self.requests, self.problems = [], []
        self.repos = [{"full_name": "me/app", "private": False}]
        self.pulls, self.diff, self.answer, self.status = [pull()], "+ a line", "Fine.", "idle"

    def run_job(self):
        self.log = io.StringIO()
        with (
            mock.patch.object(self.job.time, "sleep"),
            contextlib.redirect_stdout(self.log),
            contextlib.redirect_stderr(self.log),
        ):
            failed = self.job.main()
        self.assertEqual(self.problems, [])
        return failed

    def sent(self, method, ending):
        return [json.loads(b or "null") for m, p, b in self.requests if m == method and p.endswith(ending)]

    def comment(self):
        (body,) = self.sent("POST", "/comments")
        return body["body"]

    def session(self):
        (body,) = self.sent("POST", "/v1/sessions")
        return body

    def test_branch_gets_a_read_only_agent_on_the_default_branch(self):
        self.assertFalse(self.run_job())
        session = self.session()
        self.assertEqual(session["agent_id"], "id-pr-review")
        self.assertEqual(session["sandbox_profile_id"], "public-repos")
        self.assertEqual(session["workspace"], "https://github.com/me/app#main")
        self.assertEqual(
            session["terminal_launch_args"],
            [
                "--restricted",
                "--strict-mcp-config",
                "--permission-mode",
                "dontAsk",
                "--tools=Read,Grep,Glob",
            ],
        )
        self.assertIn("Fine.", self.comment())
        self.assertEqual(len(self.sent("DELETE", "/v1/sessions/s1")), 1)

    def test_outside_pull_requests_get_no_tools_and_no_checkout(self):
        for head in ("stranger/app", None):  # None is a fork that was deleted.
            with self.subTest(head=head):
                self.setUp()
                self.pulls = [pull(head=head)]
                self.assertFalse(self.run_job())
                session = self.session()
                self.assertEqual(session["agent_id"], "id-outside-pr-review")
                self.assertEqual(session["sandbox_profile_id"], "no-github")
                self.assertIsNone(session["workspace"])
                self.assertIn("--restricted", session["terminal_launch_args"])
                self.assertEqual(session["terminal_launch_args"][-1], "--tools=")

    def test_only_labelled_pull_requests_in_public_repositories(self):
        self.repos.append({"full_name": "me/secret", "private": True})
        self.pulls = [pull(labels=()), pull(labels=("agent-review-later",)), pull(repo="me/secret")]
        self.assertFalse(self.run_job())
        self.assertEqual(self.sent("POST", "/v1/sessions"), [])
        self.assertEqual(self.sent("POST", "/comments"), [])

    def test_github_token_can_only_work_with_pull_requests(self):
        self.run_job()
        for body in self.sent("POST", "/access_tokens"):
            self.assertEqual(body, {"permissions": {"pull_requests": "write"}})

    def test_no_credential_reaches_the_sandbox(self):
        self.run_job()
        session = json.dumps(self.session())
        for secret in (GITHUB_TOKEN, OMNIGENT_TOKEN, MACHINE_SECRET, "PRIVATE KEY"):
            self.assertNotIn(secret, session)

    def test_answers_with_a_secret_are_held_back(self):
        for secret in (
            GITHUB_TOKEN,
            MACHINE_SECRET,
            self.key,
            "ghs_" + "a" * 36,
            "github_pat_" + "a" * 40,
            "sk-ant-oat01-" + "a" * 20,
            "eyJhbGciOiJSUzI1NiJ9.e30.x",
        ):
            with self.subTest(secret=secret[:12]):
                self.setUp()
                self.answer = f"Looks good {secret}"
                self.assertTrue(self.run_job())
                self.assertIn("did not finish", self.comment())
                self.assertNotIn(secret, self.comment() + self.log.getvalue())

    def test_answers_cannot_leave_the_code_block(self):
        for answer in (
            "```\n````\n@someone [a](//evil.test)",
            "`" * 5000,
            "``\u200b``\n<img src=//evil.test>",
            "``\r``\n@someone",
            "  ````\n@someone",
            "\u202e````\u202c\n@someone",
        ):
            with self.subTest(answer=answer[:20]):
                self.setUp()
                self.answer = answer
                self.assertFalse(self.run_job())
                text = self.comment().removeprefix(self.job.NOTE)
                self.assertTrue(text.startswith("````text\n"))
                self.assertTrue(text.endswith("\n````"))
                self.assertEqual(text.count("````"), 2)
                self.assertNotRegex(text, "[\u200b\u202c\u202e\r]")

    def test_long_diffs_and_answers_are_cut(self):
        self.diff, self.answer = "x" * 2_000_000, "y " * 500_000
        self.assertFalse(self.run_job())
        prompt = self.session()["initial_input"]["data"]["content"][0]["text"]
        self.assertLess(len(prompt), self.job.MAX_DIFF + 1000)
        self.assertIn("was cut off here", prompt)
        self.assertLess(len(self.comment()), 65_536)

    def test_a_failed_review_says_so_and_does_not_stop_the_next(self):
        self.status = "failed"
        self.pulls = [pull(1), pull(2)]
        self.assertTrue(self.run_job())
        comments = self.sent("POST", "/comments")
        self.assertEqual(len(comments), 2)
        self.assertTrue(all("did not finish" in body["body"] for body in comments))
        self.assertEqual(self.sent("DELETE", "/v1/sessions/s1"), [])

    def test_label_goes_before_the_review_starts(self):
        self.run_job()
        calls = [(method, path) for method, path, _ in self.requests]
        label = calls.index(("DELETE", "/gh/repos/me/app/issues/1/labels/agent-review"))
        self.assertLess(label, calls.index(("POST", "/om/v1/sessions")))


if __name__ == "__main__":
    unittest.main()
