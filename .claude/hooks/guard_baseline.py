"""사람이 정하는 기준 파일(invariants.md · known.json · cases/)과 이 훅의 배선을 AI 가 고치지 못하게 막는다(구현 계획 6-1).

PreToolUse 훅: stdin 의 JSON 을 읽고, 막으면 stderr 에 까닭을 쓰고 2.
--staged: 커밋에 기준 파일이 들어 있으면 1. 사람이 확인했으면 BASELINE_OK=1.
"""
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
# 뒤의 넷은 훅 자신과 배선이다. 고칠 수 있으면 훅을 끄고 기준을 고친다
BASELINE = (r"targets/[^/]+/(?:invariants\.md|known\.json|cases(?:/.*)?)"
            r"|\.claude/(?:hooks(?:/.*)?|settings\.json)|\.githooks(?:/.*)?|\.git/config")
# 명령 문자열(python -c 의 코드 등) 안에 박힌 경로를 찾는다
NAMED = re.compile(r"(?<![\w-])(?:targets/+[^/\s'\"]+/+(?:invariants\.md|known\.json|cases)"
                   r"|\.claude/+(?:hooks|settings\.json)|\.githooks|\.git/+config)(?![\w.-])", re.IGNORECASE)
# 셸로 파일을 쓰는 방법은 끝이 없어, 읽기만 하는 명령을 적고 나머지를 막는다
READERS = {"cat", "head", "tail", "less", "wc", "ls", "grep", "diff", "sha256sum",
           "get-content", "select-string", "get-childitem", "test-path", "get-filehash"}
GIT_READERS = {"diff", "show", "log", "status", "blame", "ls-files"}
GIT_VALUED = {"-C", "-c", "--git-dir", "--work-tree", "--namespace"}  # 값을 따로 받는 git 전체 옵션
CD = {"cd", "pushd", "set-location", "push-location", "popd", "pop-location"}
SHELLS = {"sh": "Bash", "bash": "Bash", "pwsh": "PowerShell", "powershell": "PowerShell"}
OPAQUE = re.compile(r"\$\(|`|\bxargs\b|\bInvoke-Expression\b|\biex\b", re.IGNORECASE)
# GIT_CONFIG_* 환경 변수로도 core.hooksPath 를 바꿀 수 있다
ALWAYS = re.compile(r"BASELINE_OK\s*=|GIT_CONFIG_\w*\s*=")
PIN = re.compile(r"(?<![\w-])_?pin(?![\w-])")
# -n 은 --no-verify 의 짧은 꼴이다. -m 처럼 값을 받는 글자 뒤의 n 은 값이다. git 은 긴 옵션을 줄여 써도 받는다
NO_VERIFY = re.compile(r"-[^-mFCctuS]*n|--no-veri")
HOOKS_PATH = re.compile(r"(?:--config-env=)?core\.hookspath(?:=|$)", re.IGNORECASE)


def is_baseline(path: str, cwd: Path = ROOT) -> bool:
    try:
        # resolve 는 심볼릭 링크와 정션을 따라간다
        rel = os.path.relpath((cwd / path.replace("\\", "/")).resolve(), ROOT)
    except (OSError, ValueError):  # 경로가 아닌 토큰, 다른 드라이브
        return False
    return bool(re.fullmatch(BASELINE, rel.replace("\\", "/"), re.IGNORECASE))


def git_call(words: list[str]) -> tuple[str, list[str]]:
    """git 의 하위 명령과 그 인자."""
    args = iter(words)
    for a in args:
        if a in GIT_VALUED:
            next(args, None)
        elif not a.startswith("-"):
            return a, list(args)
    return "", []


def command_name(word: str) -> str:
    return os.path.basename(word).lower().removesuffix(".exe")


def skips_hooks(words: list[str]) -> bool:
    """커밋 훅을 건너뛰거나 끄는 git 명령인가."""
    at = next((i for i, w in enumerate(words) if command_name(w) == "git"), None)
    if at is None:
        return False
    sub, args = git_call(words[at + 1:])
    before = words[at:len(words) - len(args)]  # -c core.hooksPath=x 같은 전체 옵션
    if any(HOOKS_PATH.match(w) for w in before) or (sub == "commit" and any(NO_VERIFY.match(a) for a in args)):
        return True
    keys = [i for i, a in enumerate(args) if HOOKS_PATH.match(a)]
    if sub != "config" or not keys:
        return False
    # 키 뒤에 값이 없고 지우는 옵션도 없으면 읽기만 한다
    return keys[0] < len(args) - 1 or any("unset" in a for a in args)


def only_reads(words: list[str]) -> bool:
    while words and re.match(r"\w+=", words[0]):
        words = words[1:]
    if not words:  # 대입만 있는 문장(F=경로)은 읽기가 아니다
        return False
    name = command_name(words[0])
    if name in CD:
        return True
    if name == "git":
        sub, args = git_call(words[1:])
        options = words[1:len(words) - len(args)]
        if any(w == "-c" or w.startswith("--config-env") for w in options):  # core.pager 등으로 읽기 명령이 쓴다
            return False
        return sub in GIT_READERS and not any(a.startswith("--ou") for a in args)  # --output
    return name in READERS


def inner_blocks(words: list[str], cwd: Path) -> bool:
    """sh -c "..." 처럼 문자열로 넘긴 명령도 같은 판정으로 본다."""
    at = next((i for i, w in enumerate(words) if command_name(w) in SHELLS), None)
    if at is None:
        return False
    shell = SHELLS[command_name(words[at])]
    flag = r"-[a-z]*c" if shell == "Bash" else r"-c(o(m(m(a(n(d)?)?)?)?)?)?"
    for i in range(at + 1, len(words) - 1):
        if re.fullmatch(flag, words[i], re.IGNORECASE):
            rest = words[i + 1:] if shell == "PowerShell" else words[i + 1:i + 2]
            return blocks(" ".join(rest), shell, cwd)
    return False


def blocks(command: str, shell: str, cwd: Path) -> bool:
    powershell = shell == "PowerShell"
    opaque = bool(OPAQUE.search(command))
    if powershell:  # 백틱은 이스케이프라 kno`wn.json 이 known.json 이다
        command = re.sub(r"`\r?\n", " ", command).replace("`", "")
    else:  # 주석 끝의 \ 는 다음 줄을 잇지 않는다. # 이 든 줄은 잇지 않고 다음 줄을 따로 본다
        command = re.sub(r"(?m)^([^\n]*#[^\n]*?)\\+(\r?)$", r"\1\2", command)
        command = re.sub(r"\\\r?\n", " ", command)
    if ALWAYS.search(command) or (re.search(r"\bharness\b", command) and PIN.search(command)):
        return True
    lex = shlex.shlex(command, posix=True, punctuation_chars=";|&<>()\n")
    lex.whitespace, lex.whitespace_split, lex.commenters = " \t\r", True, ""
    if powershell:
        lex.escape = ""
    words, redirected, line_start = [], False, True
    named = bool(NAMED.search(command.replace("\\", "/")))
    fed = False  # 같은 파이프의 앞 조각이 기준 파일을 불렀다
    lost = False  # cd - · popd 뒤처럼 어느 폴더인지 모른다

    def names(token: str, at: Path) -> bool:
        path = token.replace("\\", "/")
        if lost:
            parts = path.lower().split("/")
            if parts[-1] in ("known.json", "invariants.md") or "cases" in parts:
                return True
        return bool(NAMED.search(path)) or is_baseline(path, at)

    def git_dir() -> Path:
        """git -C <폴더> 는 그 명령만 폴더를 옮긴다."""
        at = cwd
        if words and command_name(words[0]) == "git":
            _, args = git_call(words[1:])
            options = words[1:len(words) - len(args)]
            for flag, value in zip(options, options[1:]):
                if flag == "-C":
                    at = at / value.replace("\\", "/")
        return at

    try:
        for token in [*lex, ";"]:
            if token and set(token) <= set(";|&<>()\n"):
                if ">" in token:
                    redirected = True
                elif "<" not in token:
                    comment = not powershell and line_start and words and words[0].startswith("#")
                    line_start = "\n" in token
                    if not comment:
                        if skips_hooks(words) or inner_blocks(words, cwd):
                            return True
                        here = git_dir()
                        if any(names(w, here) for w in words):
                            named = fed = True
                        if fed and words and not only_reads(words):
                            return True
                        name = command_name(words[0]) if words else ""
                        if name in CD:
                            if name not in ("cd", "set-location") or len(words) == 1 or words[-1] == "-":
                                lost = True
                            if len(words) > 1:
                                cwd = cwd / words[-1].replace("\\", "/")
                    words = []
                    if token.strip("()\n") not in ("|", "|&"):
                        fed = False
            elif redirected:
                if names(token, git_dir()):
                    return True
                redirected = False
            else:
                words.append(token)
    except ValueError:  # 따옴표가 맞지 않아 나눠 보지 못한다
        return named
    # PowerShell 의 <# #> 주석은 나눠 보지 못한다
    return named and (opaque or (powershell and "<#" in command))


def staged() -> int:
    done = subprocess.run(["git", "diff", "--cached", "--name-only", "--no-renames", "-z"],
                          check=True, capture_output=True, encoding="utf-8")
    found = [n for n in done.stdout.split("\0") if re.fullmatch(BASELINE, n, re.IGNORECASE)]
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
    try:
        call = json.load(sys.stdin)
        tool, args = call["tool_name"], call["tool_input"]
        cwd = Path(call.get("cwd") or ROOT)
        if tool in ("Bash", "PowerShell"):
            blocked = blocks(args["command"], tool, cwd)
        else:
            path = args.get("file_path") or args.get("notebook_path")
            blocked = tool in ("Edit", "Write", "MultiEdit", "NotebookEdit") and is_baseline(path, cwd)
    except Exception as exc:  # 1 로 끝나면 Claude Code 는 도구를 그대로 실행한다. 판단하지 못하면 막는다
        print(f"guard_baseline 이 입력을 판단하지 못해 막는다: {exc!r}", file=sys.stderr)
        return 2
    if blocked:
        print("기준 파일(targets/*/invariants.md · known.json · cases/)이나 훅 배선(.claude/hooks · .claude/settings.json"
              " · .githooks · .git/config)을 고치거나, 사례를 pin 하거나, 커밋 훅을 건너뛰는 것은 사람만 한다. 바꿔야 하면 무엇을 왜 바꿀지 사람에게 말한다. 읽기는 Read 도구나"
              " cat · grep · git diff 로, $( ) · 백틱 · xargs 없이 한다.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
