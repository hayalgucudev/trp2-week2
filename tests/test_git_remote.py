"""Tests for Factory._push_to_remote using a local bare git repo as the remote (no network)."""
import os
import shutil
import subprocess
import tempfile
import types
import unittest
from unittest import mock

import harness.factory as fm
from harness.factory import Factory


def git(*args, cwd=None):
    return subprocess.check_output(["git", *args], cwd=cwd, text=True, stderr=subprocess.STDOUT).strip()


class PushToRemoteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._old = os.environ.get("SIMHOURS_GIT_REMOTE")
        os.environ.pop("SIMHOURS_GIT_REMOTE", None)
        self.repo = os.path.join(self.tmp, "product")
        os.makedirs(self.repo)
        git("init", "-q", cwd=self.repo)  # default branch may be master or main: the push must not care
        self.sha = self._commit("a.txt", "one", "first")
        # a stand-in for `self` that has only what _push_to_remote needs
        self.stub = types.SimpleNamespace(_redact=lambda t, r: Factory._redact(None, t, r))

    def tearDown(self):
        if self._old is None:
            os.environ.pop("SIMHOURS_GIT_REMOTE", None)
        else:
            os.environ["SIMHOURS_GIT_REMOTE"] = self._old
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _commit(self, name, content, msg):
        with open(os.path.join(self.repo, name), "w") as f:
            f.write(content)
        git("add", "-A", cwd=self.repo)
        git("-c", "user.name=t", "-c", "user.email=t@t.local", "commit", "-q", "-m", msg, cwd=self.repo)
        return git("rev-parse", "HEAD", cwd=self.repo)

    def _bare(self):
        bare = os.path.join(self.tmp, "remote.git")
        git("init", "--bare", "-q", bare)
        return bare

    def test_good_remote_receives_the_commit(self):
        bare = self._bare()
        os.environ["SIMHOURS_GIT_REMOTE"] = bare
        ok = Factory._push_to_remote(self.stub, self.repo, self.sha, "run-1")
        self.assertTrue(ok)
        self.assertEqual(git("--git-dir", bare, "rev-parse", "refs/heads/main"), self.sha)

    def test_second_release_is_pushed_too(self):
        bare = self._bare()
        os.environ["SIMHOURS_GIT_REMOTE"] = bare
        self.assertTrue(Factory._push_to_remote(self.stub, self.repo, self.sha, "run-1"))
        sha2 = self._commit("a.txt", "two", "change order")
        self.assertTrue(Factory._push_to_remote(self.stub, self.repo, sha2, "run-1"))
        self.assertEqual(git("--git-dir", bare, "rev-parse", "refs/heads/main"), sha2)

    def test_bad_remote_returns_false_and_status_is_failed(self):
        bad = os.path.join(self.tmp, "does-not-exist.git")
        os.environ["SIMHOURS_GIT_REMOTE"] = bad
        with mock.patch.object(fm.log, "capture") as cap:
            ok = Factory._push_to_remote(self.stub, self.repo, self.sha, "run-1")
        self.assertFalse(ok)
        self.assertEqual(fm._release_status(ok), "failed")
        self.assertTrue(cap.called)

    def test_remote_text_never_reaches_the_log(self):
        secret_remote = "https://user:TOPSECRETTOKEN@127.0.0.1:1/team/repo.git"
        os.environ["SIMHOURS_GIT_REMOTE"] = secret_remote
        with mock.patch.object(fm.log, "capture") as cap:
            Factory._push_to_remote(self.stub, self.repo, self.sha, "run-1")
        logged = repr(cap.call_args_list)
        self.assertNotIn("TOPSECRETTOKEN", logged)
        self.assertNotIn("127.0.0.1", logged)

    def test_no_remote_skips_and_status_is_ok(self):
        ok = Factory._push_to_remote(self.stub, self.repo, self.sha, "run-1")
        self.assertFalse(ok)
        self.assertEqual(fm._release_status(ok), "ok")
        self.assertEqual(git("remote", cwd=self.repo), "")  # nothing was added

    def test_status_rule(self):
        os.environ.pop("SIMHOURS_GIT_REMOTE", None)
        self.assertEqual(fm._release_status(False), "ok")
        os.environ["SIMHOURS_GIT_REMOTE"] = "x"
        self.assertEqual(fm._release_status(True), "ok")
        self.assertEqual(fm._release_status(False), "failed")


if __name__ == "__main__":
    unittest.main()
