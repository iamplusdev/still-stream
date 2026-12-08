"""发版前自检：四个 workflow 的 YAML 与内嵌 shell 有没有写坏。

不是模拟 Actions，只回答两个问题：
  1. YAML 能不能解析（缩进一错，整条流水线根本不会触发）；
  2. 每个 `run:` 脚本的 **shell 语法** 对不对（bash 只会在真跑到那一行时才报错，
     而那时候镜像已经构建了十分钟）。

再顺手验一下版本闸用的那个判据（`tools/set-version.py --check --expect`）：
一致时退出 0、不一致时退出 1。闸门本身只是一层 shell 包装，语法由上面第 2 条保证。

用法：
    python tools/check-workflows.py
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WF = ROOT / ".github/workflows"
SCRATCH = ROOT / "build"        # 已在 .gitignore 里

try:
    import yaml
except ImportError:             # pragma: no cover
    raise SystemExit("需要 pyyaml：python -m pip install pyyaml")

EXPR = re.compile(r"\$\{\{[^}]*\}\}")


def steps_with_run(doc: dict):
    for job_name, job in (doc.get("jobs") or {}).items():
        for i, step in enumerate(job.get("steps") or []):
            if "run" in step:
                yield job_name, i, step


def bash_syntax(script: str) -> str | None:
    """把脚本交给 `bash -n`，有语法错就返回错误摘要。

    必须用**相对路径**：这台机器上把 Windows 绝对路径（`C:/…` 或 `D:\\…`）交给
    git-bash，反斜杠会被吃掉、盘符也对不上，报出来的「没有那个文件」是假错——
    检查器自己制造假错，比不检查更糟。
    """
    SCRATCH.mkdir(exist_ok=True)
    tmp = SCRATCH / "_wf_syntax_check.sh"
    tmp.write_text(script, encoding="utf-8", newline="\n")
    try:
        r = subprocess.run(["bash", "-n", f"build/{tmp.name}"], cwd=str(ROOT),
                           capture_output=True, text=True, encoding="utf-8", errors="replace")
    finally:
        tmp.unlink(missing_ok=True)
    return None if r.returncode == 0 else r.stderr.strip()


def check_version_gate() -> list[str]:
    """版本闸的判据：一致 → 0，不一致 → 非 0。"""
    bad: list[str] = []
    cur = subprocess.run([sys.executable, "tools/set-version.py", "--print"],
                         cwd=str(ROOT), capture_output=True, text=True)
    version = cur.stdout.strip()
    if not version:
        return ["读不到当前版本号（tools/set-version.py --print）"]

    cases = [
        (["--check"], True, "五处一致时应通过"),
        (["--check", "--expect", version], True, f"tag 也是 {version} 时应通过"),
        (["--check", "--expect", "9.9.9"], False, "tag 与仓库不一致时应失败"),
    ]
    for args, should_pass, label in cases:
        r = subprocess.run([sys.executable, "tools/set-version.py", *args],
                           cwd=str(ROOT), capture_output=True, text=True)
        if (r.returncode == 0) != should_pass:
            bad.append(f"版本闸：{label}（退出码 {r.returncode}）")
    return bad


def main() -> int:
    problems: list[str] = []
    for path in sorted(WF.glob("*.yml")):
        try:
            doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        except Exception as e:                       # noqa: BLE001
            problems.append(f"{path.name}: YAML 解析失败 → {e}")
            continue
        jobs = list((doc.get("jobs") or {}))
        if not jobs:
            problems.append(f"{path.name}: 一个 job 都没有")
            continue
        # `on:` 在 YAML 1.1 里会被读成布尔 True，两种写法都认
        triggers = doc.get("on") or doc.get(True) or {}
        trig = list(triggers) if isinstance(triggers, dict) else triggers
        print(f"[OK] {path.name}: jobs={jobs} on={trig}")

        for job, i, step in steps_with_run(doc):
            err = bash_syntax(EXPR.sub("expr", step["run"]))
            if err:
                problems.append(f"{path.name}:{job}[{i}] {step.get('name', '(未命名)')} → {err}")

    problems.extend(check_version_gate())

    if problems:
        print("\n[失败]")
        for p in problems:
            print("  -", p)
        return 1
    print("\n[通过] 四个 workflow 的 YAML 与 run 脚本语法正常；版本闸判断符合预期")
    return 0


if __name__ == "__main__":
    sys.exit(main())
