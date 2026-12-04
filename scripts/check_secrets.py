"""Check Git objects before publishing. Diagnostics contain paths and rule names only."""

import fnmatch
import hashlib
import os
import re
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CREDENTIALS = {
    "飞书机器人地址": rb"https?://(?:open\.feishu\.cn|open\.larksuite\.com)/open-apis/bot/v2/hook/[A-Za-z0-9_-]{20,}",
    "API 密钥": rb"\bsk-(?:[A-Za-z0-9_-]{24,})\b",
    "GitHub 令牌": rb"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,})\b",
    "私钥": rb"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----",
    "JWT/JWE 令牌": rb"\beyJ[A-Za-z0-9_-]{7,}\.(?:[A-Za-z0-9_-]*\.){1,3}[A-Za-z0-9_-]{12,}",
    "含凭据的 GitHub 地址": rb"https?://[^/\s@\"']+@github\.com[/:\s]",
    "密钥赋值": rb"""(?im)(?:^|[\s"'{,;])(?:IFIND_AUTH_TOKEN|DEEPSEEK_API_KEY|FEISHU_(?:SECRET|WEBHOOK)|[A-Z0-9_]*(?:API_KEY|ACCESS_TOKEN|AUTH_TOKEN|CLIENT_SECRET)|Authorization|apiKey|accessToken|clientSecret|secret)["']?\s*[:=]\s*(?:["'](?:Bearer )?([A-Za-z0-9._~+/=-]{16,})["']|([A-Za-z0-9._~+/=-]{16,})[ \t]*$)""",
}
PATTERNS = {name: re.compile(pattern) for name, pattern in CREDENTIALS.items()}


# Exact historical dummy value used in the UI credential-form regression.
UI_FIXTURE = "4ab633242a67a19d13b2f9ce365ff480c38875f4083b70a083854877cc1820d3"


def finding(data, path=None):
    for name, pattern in PATTERNS.items():
        for match in pattern.finditer(data):
            if (path == "tests/ui.test.cjs" and name == "API 密钥"
                    and hashlib.sha256(match[0]).hexdigest() == UI_FIXTURE):
                continue
            return name
    return None


def git(*args, input_data=None):
    return subprocess.run(["git", *args], input=input_data, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, check=True).stdout


def private_rules():
    lines = (ROOT / ".gitignore").read_text().splitlines()
    start = lines.index("# Private files (also checked by the Git hooks)") + 1
    return lines[start:lines.index("# End private files", start)]


def private_path(path, rules):
    parts = path.split("/")
    for rule in rules:
        if rule.startswith("/"):
            if path == rule[1:] or (rule.endswith("/") and path.startswith(rule[1:])):
                return True
        elif rule.endswith("/"):
            if rule[:-1] in parts[:-1]:
                return True
        elif fnmatch.fnmatchcase(parts[-1], rule):
            if parts[-1] != ".env.example":
                return True
    return False


@contextmanager
def reader():
    proc = subprocess.Popen(["git", "cat-file", "--batch"], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        def read(oid):
            proc.stdin.write(oid + b"\n")
            proc.stdin.flush()
            header = proc.stdout.readline().split()
            if len(header) != 3 or header[0] != oid:
                raise ValueError("无法读取 Git 对象")
            data = proc.stdout.read(int(header[2]))
            if len(data) != int(header[2]) or proc.stdout.read(1) != b"\n":
                raise ValueError("Git 对象不完整")
            return data
        yield read
    finally:
        proc.stdin.close()
        proc.stdout.close()
        proc.wait()


def check(mode, push_input):
    rules, seen, problems = private_rules(), {}, set()
    files = set()
    messages = {}
    if mode == "staged":
        for entry in git("ls-files", "--stage", "-z").split(b"\0"):
            if entry:
                meta, path = entry.split(b"\t", 1)
                perm, oid, stage = meta.split()
                if perm != b"160000":
                    files.add((path, oid))
    else:
        if mode == "push":
            tips = set()
            for line in push_input:
                _, oid, _, _ = line.split()
                if oid.strip(b"0"):  # Ref deletion publishes no objects.
                    if not re.fullmatch(rb"[0-9a-f]{40}|[0-9a-f]{64}", oid):
                        raise ValueError("无效的推送对象")
                    tips.add(oid)
        else:
            tips = set(git("for-each-ref", "--format=%(objectname)", "refs/heads",
                           "refs/remotes", "refs/tags").splitlines())
            tips.add(git("rev-parse", "--verify", "HEAD").strip())
        if not tips:
            return problems
        commit_tips, trees = set(), set()
        for tip in tips:
            current = tip
            kind = git("cat-file", "-t", current).strip()
            while kind == b"tag":
                messages[current] = "标签说明"
                current = git("cat-file", "-p", current).splitlines()[0].split()[1]
                kind = git("cat-file", "-t", current).strip()
            if kind == b"blob":
                files.add((b"tag-object/" + current[:10], current))
            elif kind == b"tree":
                trees.add(current)
            else:
                commit_tips.add(current)
        # Visit every reachable commit, including changes deleted before the tip.
        commits = git("rev-list", "--stdin", input_data=b"\n".join(commit_tips)).splitlines() if commit_tips else []
        messages.update(dict.fromkeys(commits, "提交说明"))
        for oid in trees.union(commits):
            for entry in git("ls-tree", "-rz", oid).split(b"\0"):
                if entry:
                    meta, path = entry.split(b"\t", 1)
                    _, kind, blob = meta.split()
                    if kind == b"blob":
                        files.add((path, blob))

    with reader() as read:
        for raw, oid in files:
            path = os.fsdecode(raw)
            label = "[文件名含凭据]" if finding(raw) else path
            if private_path(path, rules) or label != path:
                problems.add((label, "本机私密文件"))
                continue
            cache_key = (oid, path == "tests/ui.test.cjs")
            if cache_key not in seen:
                seen[cache_key] = finding(read(oid), path)
            if seen[cache_key]:
                problems.add((label, seen[cache_key]))
        for oid, kind in messages.items():
            if issue := finding(read(oid)):
                problems.add((kind + " " + oid[:10].decode(), issue))
    return problems


def main():
    if len(sys.argv) == 3 and sys.argv[1] == "message":
        if finding(Path(sys.argv[2]).read_bytes()):
            print("Git 密钥检查 · 提交说明中含疑似凭据", file=sys.stderr)
            return 1
        return 0
    if len(sys.argv) != 2 or sys.argv[1] not in ("staged", "history", "push"):
        return 2
    try:
        problems = check(sys.argv[1], sys.stdin.buffer)
    except (OSError, ValueError, subprocess.SubprocessError):
        print("无法完成 Git 密钥检查，请修复后重试。", file=sys.stderr)
        return 2
    for path, issue in sorted(problems):
        print(f"Git 密钥检查 · {issue} · {path!r}", file=sys.stderr)
    return int(bool(problems))


if __name__ == "__main__":
    sys.exit(main())
