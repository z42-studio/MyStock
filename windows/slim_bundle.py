r"""Windows 绿色版嵌入式 Python 体积瘦身脚本。

用法（在 MyStock 绿色包根目录执行）：
  # 演练模式：仅统计可清理体积，不删除任何文件
  python\python.exe windows\slim_bundle.py --python-dir python --dry-run

  # 实际瘦身（清理 __pycache__、tests、C/C++ 头文件与调试符号，并可选移除 pip/setuptools/wheel）
  python\python.exe windows\slim_bundle.py --python-dir python --strip-pip
"""
from __future__ import annotations

import argparse
from pathlib import Path
import shutil

# 注意：不可包含 "testing"，pandas/__init__.py 顶层直接执行 `from pandas import testing`
_PRUNE_DIR_NAMES = frozenset({
    "__pycache__",
    "tests",
    "test",
    "docs",
    "doc",
    "examples",
    "benchmarks",
})

_PRUNE_SUFFIXES = frozenset({
    ".pyc",
    ".pyo",
    ".pdb",
    ".lib",
    ".a",
    ".h",
    ".hpp",
    ".c",
    ".cpp",
    ".pxd",
    ".pyx",
    ".pyi",
})

_PIP_PREFIXES = ("pip", "setuptools", "wheel", "pkg_resources", "_distutils_hack")

# MyStock 仅使用 NiceGUI 的基础 Quasar 组件 + echart + aggrid，其余重型前端元素的静态 JS 包可安全裁剪（~12 MB）
_NICEGUI_UNUSED_ELEMENTS = (
    "plotly",
    "mermaid",
    "scene",
    "json_editor",
    "codemirror",
    "leaflet",
    "xterm",
    "joystick",
)

# site-packages 下相对路径级安全裁剪目标（运行期不会触达）
_PRUNE_REL_DIRS = (
    "numpy/f2py",
    *[f"nicegui/elements/{name}/dist" for name in _NICEGUI_UNUSED_ELEMENTS],
)


def _path_size(p: Path) -> int:
    if p.is_file() or p.is_symlink():
        try:
            return p.stat().st_size
        except OSError:
            return 0
    total = 0
    for f in p.rglob("*"):
        if f.is_file():
            try:
                total += f.stat().st_size
            except OSError:
                pass
    return total


def slim_python_dir(
    python_dir: Path,
    *,
    strip_pip: bool = False,
    dry_run: bool = False,
) -> dict[str, int | float]:
    """清理嵌入式 Python 目录中运行期非必需文件，返回释放统计。"""
    py_root = Path(python_dir).resolve()
    if not py_root.is_dir():
        raise FileNotFoundError(f"未找到 Python 目录: {py_root}")

    before_bytes = _path_size(py_root)
    removed_bytes = 0
    removed_dirs = 0
    removed_files = 0
    pruned_dirs: set[Path] = set()
    pruned_files: set[Path] = set()

    site_pkgs = py_root / "Lib" / "site-packages"
    if not site_pkgs.is_dir():
        site_pkgs = py_root

    # 1. 可选移除 pip / setuptools / wheel（绿色包分发给终端用户时无需包管理器）
    if strip_pip and site_pkgs.is_dir():
        for child in list(site_pkgs.iterdir()):
            low = child.name.lower()
            if any(low == p or low.startswith(f"{p}-") or low.startswith(f"{p}.") for p in _PIP_PREFIXES):
                sz = _path_size(child)
                removed_bytes += sz
                if child.is_dir():
                    pruned_dirs.add(child)
                    removed_dirs += 1
                    if not dry_run:
                        shutil.rmtree(child, ignore_errors=True)
                else:
                    pruned_files.add(child)
                    removed_files += 1
                    if not dry_run:
                        child.unlink(missing_ok=True)

    # 1.5 清理已知运行期不使用的重型子目录（如 NiceGUI 未用元素的 dist/ JS 包与 numpy/f2py）
    for rel in _PRUNE_REL_DIRS:
        target = site_pkgs / rel
        if not target.is_dir():
            continue
        if target in pruned_dirs or any(parent in pruned_dirs for parent in target.parents):
            continue
        removed_bytes += _path_size(target)
        pruned_dirs.add(target)
        removed_dirs += 1
        if not dry_run:
            shutil.rmtree(target, ignore_errors=True)

    # 2. 递归清理非必需目录（__pycache__ / tests / docs / examples）
    to_remove_dirs: list[Path] = []
    for d in sorted(site_pkgs.rglob("*")):
        if not d.is_dir():
            continue
        if d in pruned_dirs or any(parent in pruned_dirs for parent in d.parents):
            continue
        if d.name.lower() in _PRUNE_DIR_NAMES:
            to_remove_dirs.append(d)
            pruned_dirs.add(d)

    for d in to_remove_dirs:
        removed_bytes += _path_size(d)
        removed_dirs += 1
        if not dry_run:
            shutil.rmtree(d, ignore_errors=True)

    # 3. 清理调试符号与编译期头文件（跳过已在上面标记清理的目录/文件，避免 dry-run 重复统计）
    for f in list(site_pkgs.rglob("*")):
        if not f.is_file():
            continue
        if f in pruned_files or any(parent in pruned_dirs for parent in f.parents):
            continue
        if f.suffix.lower() in _PRUNE_SUFFIXES:
            removed_bytes += _path_size(f)
            removed_files += 1
            if not dry_run:
                f.unlink(missing_ok=True)

    after_bytes = max(0, before_bytes - removed_bytes) if dry_run else _path_size(py_root)
    return {
        "before_mb": round(before_bytes / (1024 * 1024), 2),
        "after_mb": round(after_bytes / (1024 * 1024), 2),
        "saved_mb": round(removed_bytes / (1024 * 1024), 2),
        "removed_dirs": removed_dirs,
        "removed_files": removed_files,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="瘦身 Windows 嵌入式 Python 运行时目录")
    parser.add_argument("--python-dir", type=Path, default=Path("python"), help="嵌入式 Python 目录路径")
    parser.add_argument("--strip-pip", action="store_true", help="同时移除 pip / setuptools / wheel（推荐最终打包时开启）")
    parser.add_argument("--dry-run", action="store_true", help="仅统计预计释放空间，不实际删除")
    args = parser.parse_args()

    stats = slim_python_dir(args.python_dir, strip_pip=args.strip_pip, dry_run=args.dry_run)
    tag = "[DRY-RUN]" if args.dry_run else "[DONE]"
    print(
        f"{tag} {args.python_dir}: {stats['before_mb']} MB -> {stats['after_mb']} MB "
        f"(预计/实际释放 {stats['saved_mb']} MB, dirs={stats['removed_dirs']}, files={stats['removed_files']})"
    )


if __name__ == "__main__":
    main()
