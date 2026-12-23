"""Local prerequisites only. Never load dotenv, contact services or install packages."""

import shutil
import sys
from importlib.util import find_spec

from .test_plan import NODE, ROOT


def main() -> int:
    checks = {
        "Python 3.12": sys.version_info[:2] == (3, 12),
        "Git": shutil.which("git") is not None and (ROOT / ".git").exists(),
        "Node": shutil.which(NODE) is not None,
        "web TypeScript (npm ci in apps/web)": (
            ROOT / "apps/web/node_modules/typescript/package.json"
        ).is_file(),
    }
    for module in ("pytest", "pytest_asyncio", "ruff", "litellm", "openai"):
        checks[module] = find_spec(module) is not None
    for name, ok in checks.items():
        print(f"{'OK' if ok else 'MISSING'}  {name}")
    if not all(checks.values()):
        print("Python setup: uv sync --locked --extra legacy-gateway")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
