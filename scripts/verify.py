"""从项目根目录运行 python -m scripts.verify，生成本地覆盖率页面。"""

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCES = ("encore", "scripts", "tests")


def main():
    checks = [
        ("编译", "compileall", "-q", *SOURCES),
        ("格式", "ruff", "format", "--check", *SOURCES),
        (
            "静态检查与圈复杂度",
            "ruff",
            "check",
            "--extend-select",
            "C90",
            "--config",
            "lint.mccabe.max-complexity=7",
            *SOURCES,
        ),
        (
            "自动化测试与分支覆盖率",
            "pytest",
            "tests",
            "-v",
            "--tb=short",
            "--cov=encore",
            "--cov-branch",
            "--cov-report=term-missing",
            "--cov-report=html:htmlcov",
        ),
    ]
    failed = []
    for label, module, *args in checks:
        print(f"\n>>> {label}", flush=True)
        result = subprocess.run(
            [sys.executable, "-m", module, *args], cwd=ROOT, check=False
        )
        if result.returncode:
            failed.append(label)
    if failed:
        print("未通过：" + "、".join(failed))
        return 1
    print("全部检查通过。覆盖率页面：", ROOT / "htmlcov" / "index.html")
    return 0


if __name__ == "__main__":
    sys.exit(main())
