"""사람이 정하는 기준 파일(불변식 · 성능 기준 · 알려진 위험)을 AI 가 고치지 못하게 막는다.

PreToolUse 훅: 도구 입력을 stdin 의 JSON 으로 받고, 막을 때 종료 코드 2 와 stderr 의 까닭을 낸다.
--staged: 커밋에 기준 파일이 들어 있으면 1. .githooks/pre-commit 이 부르고, 사람은 BASELINE_OK=1 로 지나간다.
"""
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

BASELINES = {"invariants.md", "slo.json", "known.json"}
NAMED = re.compile(rf"(?<![\w-])(?:{'|'.join(map(re.escape, BASELINES))})(?![\w-])", re.IGNORECASE)
# 셸은 쓰는 방법이 끝없이 많아, 읽기만 하는 명령을 적고 나머지를 막는다
READERS = {"cat", "head", "tail", "less", "more", "nl", "wc", "ls", "stat", "file", "grep", "egrep", "fgrep", "rg", "jq",
           "diff", "cmp", "shasum", "sha256sum", "md5sum", "echo", "printf", "test", "[", "cd", "find", "git"}
GIT_READERS = {"diff", "show", "log", "status", "blame", "grep", "ls-files", "add", "commit"}  # add · commit 은 pre-commit 이 본다
KEYWORDS = {"if", "then", "elif", "else", "while", "until", "do", "!", "{", "time", "sudo", "command"}
GIT_VALUED = {"-C", "-c", "--git-dir", "--work-tree", "--namespace"}  # 값을 따로 받는 git 전체 옵션
# -n 은 --no-verify 의 짧은 꼴이다. -m 처럼 값을 받는 글자 뒤의 n 은 값이다
NO_VERIFY = re.compile(r"-[^-mFCctuS]*n")
HOOKS_PATH = re.compile(r"(--config-env=)?core\.hookspath(=|$)", re.IGNORECASE)
HEREDOC = re.compile(r"^([ \t]*(?:cat|tee|git)\b[^\n]*?<<-?[ \t]*(['\"]?)(\w+)\2[^\n]*\n).*?^[ \t]*\3[ \t]*$",
                     re.MULTILINE | re.DOTALL)


def is_baseline(path: str) -> bool:
    p = Path(path)
    return bool({p.name.lower(), p.resolve().name.lower()} & BASELINES)  # 심볼릭 링크로 돌아가는 것도 본다


def without_body(m: re.Match) -> str:
    """cat · tee 에 넣는 본문은 명령이 아니다. 다만 따옴표 없는 여기 문서의 본문에서는 명령 치환이 돈다."""
    return m[0] if not m[2] and re.search(r"\$\(|`", m[0]) else m[1]


def git_call(words: list[str]) -> tuple[str, list[str]]:
    """git 의 하위 명령과 그 인자."""
    args = iter(words)
    for a in args:
        if a in GIT_VALUED:
            next(args, None)
        elif not a.startswith("-"):
            return a, list(args)
    return "", []


def skips_hooks(words: list[str]) -> bool:
    """커밋 훅을 건너뛰거나 끄는 git 명령인가."""
    at = next((i for i, w in enumerate(words) if os.path.basename(w) == "git"), None)
    if at is None:
        return False
    sub, args = git_call(words[at + 1:])
    return any(HOOKS_PATH.match(w) for w in words[at:]) or (sub == "commit" and any(NO_VERIFY.match(a) for a in args))


def only_reads(words: list[str]) -> bool:
    while words and (words[0] in KEYWORDS or re.match(r"\w+=", words[0])):
        words = words[1:]
    if not words or words[0].startswith("#"):
        return True
    name, args = os.path.basename(words[0]), words[1:]
    if name == "find":
        return not any(re.match(r"-(delete|exec|ok|fprint)", a) for a in args)
    if name == "git":
        sub, rest = git_call(args)
        return sub in GIT_READERS and not any(a.startswith("--ou") for a in rest)  # --output 과 그 줄인 꼴
    return name in READERS


def shell_writes(command: str) -> bool:
    command = HEREDOC.sub(without_body, command.replace("\\\n", " "))
    if re.search(r"\bBASELINE_OK=|--no-v(?!erb)", command):  # 사람만 쓰는 통로다. git 은 긴 옵션을 줄여 써도 받는다
        return True
    named = bool(NAMED.search(command))
    if named and re.search(r"\$\(|`|\bxargs\b", command):  # 안에서 무엇을 하는지 나눠 볼 수 없다
        return True
    lex = shlex.shlex(command, posix=True, punctuation_chars=";|&<>()\n")
    lex.whitespace, lex.whitespace_split, lex.commenters = " \t\r", True, ""
    words, redirected = [], False
    try:
        for token in [*lex, ";"]:
            if redirected:
                if NAMED.search(token):
                    return True
                redirected = False
            elif set(token) <= set(";|&<>()\n") and token:
                if ">" in token:
                    redirected = True
                elif "<" not in token:
                    if skips_hooks(words) or (NAMED.search(" ".join(words)) and not only_reads(words)):
                        return True
                    words = []
            else:
                words.append(token)
    except ValueError:  # 따옴표가 맞지 않아 읽지 못하면, 기준 파일이 나올 때만 막는다
        return named
    return False


def staged() -> int:
    names = subprocess.run(["git", "diff", "--cached", "--name-only", "--no-renames", "-z"],
                           capture_output=True, encoding="utf-8", check=True).stdout.split("\0")
    found = [n for n in names if Path(n).name.lower() in BASELINES]
    if found and os.environ.get("BASELINE_OK") != "1":
        print(f"기준 파일이 커밋에 들어 있다: {', '.join(found)}\n"
              "기준은 사람이 정한다. 사람이 확인했으면 BASELINE_OK=1 git commit 으로 커밋한다.", file=sys.stderr)
        return 1
    return 0


def main() -> int:
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    if "--staged" in sys.argv[1:]:
        return staged()
    call = json.load(sys.stdin)
    tool, args = call["tool_name"], call["tool_input"]
    if tool == "Bash":
        blocked = shell_writes(args.get("command", ""))
    else:
        blocked = tool in ("Edit", "Write", "MultiEdit") and is_baseline(args.get("file_path", ""))
    if blocked:
        print("기준 파일(invariants.md · slo.json · known.json)을 고치거나 커밋 훅을 건너뛰는 것은 사람만 한다."
              " 바꿔야 하면 무엇을 왜 바꿀지 사람에게 말한다. 읽기는 Read 도구나 cat · grep · git diff 로,"
              " $( ) · 백틱 · xargs 없이 한다.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
