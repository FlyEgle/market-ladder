import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class CredentialHookTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.repo = Path(tmp) / "project"
        self.repo.mkdir()
        self.git("init", "-q")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        self.git("config", "commit.gpgsign", "false")
        self.git("config", "core.hooksPath", ".githooks")
        shutil.copytree(ROOT / ".githooks", self.repo / ".githooks")
        (self.repo / "scripts").mkdir()
        shutil.copy(ROOT / "scripts/check_secrets.py", self.repo / "scripts")
        shutil.copy(ROOT / ".gitignore", self.repo)
        (self.repo / ".env.example").write_text("DEEPSEEK_API_KEY=\n")
        self.git("add", ".")
        self.git("commit", "-qm", "Clean base")
        self.key = "sk-" + "abc123" * 6

    def git(self, *args, success=True):
        proc = subprocess.run(["git", *args], cwd=self.repo, capture_output=True,
                              env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"})
        if success:
            self.assertEqual(proc.returncode, 0)
        return proc

    def test_normal_add_ignores_local_config_and_forced_add_is_blocked(self):
        for name in ("data/feishu.local.json", "config/.env.local", "tonghuashun_token.rtf", ".mcp.json"):
            path = self.repo / name
            path.parent.mkdir(exist_ok=True)
            path.write_text(self.key)
            self.git("check-ignore", "--quiet", name)
        self.git("add", "-f", "data/feishu.local.json")
        result = self.git("commit", "-qm", "change", success=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"feishu.local.json", result.stderr)
        self.assertNotIn(self.key.encode(), result.stderr + result.stdout)

    def test_guard_reads_staged_content_even_if_worktree_was_cleaned(self):
        path = self.repo / "settings.py"
        path.write_text("key = " + repr(self.key))
        self.git("add", "settings.py")
        path.write_text("key = None")
        result = self.git("commit", "-qm", "change", success=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"settings.py", result.stderr)
        self.assertNotIn(self.key.encode(), result.stderr)
        self.git("add", "settings.py")
        self.assertNotEqual(self.git("commit", "-qm", self.key, success=False).returncode, 0)

    def test_push_blocks_secret_deleted_in_later_commit_and_checks_tag(self):
        remote = self.repo.parent / "remote.git"
        self.git("init", "--bare", "-q", str(remote))
        self.git("push", "-q", str(remote), "HEAD:refs/heads/base")
        path = self.repo / "notes.txt"
        path.write_text("eyJ" + "a" * 20 + ".." + "b"*16 + "." + "c"*20 + "." + "d"*16)
        self.git("add", "notes.txt")
        self.git("-c", "core.hooksPath=/dev/null", "commit", "-qm", "Old fixture")
        self.git("rm", "-q", "notes.txt")
        self.git("commit", "-qm", "Remove fixture")
        self.git("tag", "preview")
        result = self.git("push", "-q", str(remote), "refs/tags/preview", success=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"notes.txt", result.stderr)
        self.assertEqual(self.git("--git-dir", str(remote), "tag").stdout.strip(), b"")
