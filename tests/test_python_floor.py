# -*- coding: utf-8 -*-
"""声明的 Python 下限，必须与代码实际用到的东西对得上。

CI 上线第一天两个测试 job 一起红，却是两种不同的红：3.12 绿，3.10 报
`ModuleNotFoundError: No module named 'tomllib'`。tomllib 是 3.11 才进标准库的，
而 `requires-python` 当时写的是 ">=3.10"——包在**自己声明的下限**上根本导不进来。

这种错在本机永远发现不了（本机是 3.12，文件导得进来就是导得进来），只有真把
那个解释器装起来跑一次才知道。所以两道检查都留在这儿：用过的东西决定下限，
下限必须真的进了 CI 矩阵——否则「支持 3.10」就只是一行没人验证过的字。
"""
from __future__ import annotations

import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# 这些模块只在 3.11 起才有，用到哪个，声明的下限就至少得到那个版本
NEEDS_311 = ("tomllib",)


def _floor() -> tuple[int, int]:
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    spec = data["project"]["requires-python"]
    m = re.search(r">=\s*(\d+)\.(\d+)", spec)
    assert m, f"requires-python 写成了 {spec!r}，解析不出下限"
    return int(m.group(1)), int(m.group(2))


def _python_sources():
    """src 会被安装，tests 会在 CI 的下限解释器上跑，两边都算命。"""
    return list((ROOT / "src").rglob("*.py")) + list((ROOT / "tests").rglob("*.py"))


def test_floor_covers_what_the_code_imports():
    floor = _floor()
    for mod in NEEDS_311:
        if any(re.search(rf"(?m)^\s*(?:import {mod}\b|from {mod}\b)",
                         f.read_text(encoding="utf-8")) for f in _python_sources()):
            assert floor >= (3, 11), (
                f"代码里 import 了 {mod}（3.11 才进标准库），"
                f"但 requires-python 声明的是 {floor[0]}.{floor[1]}"
            )


def test_ci_matrix_actually_runs_the_floor():
    """下限没进矩阵，这个下限就是一句没人验证过的声明。"""
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    versions = {tuple(int(x) for x in v.split("."))
                for v in re.findall(r'-\s*python:\s*"(\d+\.\d+)"', ci)}
    assert versions, "ci.yml 里没找到单测矩阵的 python 版本"
    assert _floor() in versions, (
        f"声明的下限是 {_floor()}，而 CI 只跑 {sorted(versions)}——"
        "下限必须有个 job 真在上面跑过"
    )
