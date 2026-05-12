import os
import shutil
from pathlib import Path
from typing import Callable, Iterable, Optional


def _truthy_env(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _safe_int_env(name: str, default: int, minimum: int = 0) -> int:
    try:
        return max(int(os.getenv(name, str(default))), minimum)
    except Exception:
        return default


def _is_relative_to(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _path_size(path: Path) -> int:
    if not path.exists():
        return 0
    if path.is_file() or path.is_symlink():
        try:
            return path.stat().st_size
        except OSError:
            return 0
    total = 0
    for item in path.rglob("*"):
        if item.is_file() or item.is_symlink():
            try:
                total += item.stat().st_size
            except OSError:
                pass
    return total


def _remove_path(path: Path, safe_root: Path, summary: dict) -> None:
    try:
        resolved = path.resolve()
        root = safe_root.resolve()
        if resolved == root or not _is_relative_to(resolved, root):
            summary["skipped"] += 1
            return

        bytes_removed = _path_size(resolved)
        if resolved.is_dir() and not resolved.is_symlink():
            shutil.rmtree(resolved, ignore_errors=True)
        else:
            resolved.unlink(missing_ok=True)

        summary["removed"] += 1
        summary["bytes"] += bytes_removed
    except Exception as exc:
        summary["errors"].append(f"{path}: {exc}")


def _trim_log_file(path: Path, max_bytes: int, summary: dict) -> None:
    if max_bytes <= 0 or not path.exists() or not path.is_file():
        return
    try:
        size = path.stat().st_size
        if size <= max_bytes:
            return
        with open(path, "rb") as f:
            f.seek(max(0, size - max_bytes))
            data = f.read()
        marker = b"\n... log truncated by cleanup ...\n"
        with open(path, "wb") as f:
            f.write(marker + data)
        summary["bytes"] += max(0, size - path.stat().st_size)
        summary["removed"] += 1
    except Exception as exc:
        summary["errors"].append(f"{path}: {exc}")


def _keep_latest(files: Iterable[Path], keep_count: int, safe_root: Path, summary: dict) -> None:
    sorted_files = sorted(
        [path for path in files if path.exists() and path.is_file()],
        key=lambda p: (p.stat().st_mtime, p.name),
        reverse=True,
    )
    for path in sorted_files[keep_count:]:
        _remove_path(path, safe_root, summary)


def cleanup_after_task(
    outputs_root: str,
    output_dir: str,
    result_dir: str,
    chrome_cache_dir: str = "",
    screenshots_dir: str = "",
    logs_file: str = "",
    status: str = "",
    active_chrome_cache_dirs: Optional[Iterable[str]] = None,
    logger: Optional[Callable[[str], None]] = None,
) -> dict:
    """Remove regenerable runtime artifacts after a task finishes."""
    summary = {"removed": 0, "bytes": 0, "skipped": 0, "errors": []}
    if not _truthy_env("CERT_CLEANUP_ENABLED", True):
        return summary

    outputs = Path(outputs_root).resolve()
    workspace = Path(output_dir).resolve()
    results = Path(result_dir).resolve()

    active = set()
    for item in active_chrome_cache_dirs or []:
        try:
            active.add(str(Path(item).resolve()).lower())
        except Exception:
            pass

    # Chrome profiles are the biggest runtime artifact. Remove the completed
    # task profile and any stale sibling profiles that are not currently active.
    chrome_root = workspace / "chrome_cache"
    if chrome_cache_dir:
        current_cache = Path(chrome_cache_dir)
        if str(current_cache.resolve()).lower() not in active:
            _remove_path(current_cache, outputs, summary)
    if chrome_root.exists():
        for child in chrome_root.iterdir():
            try:
                if str(child.resolve()).lower() in active:
                    continue
            except Exception:
                pass
            _remove_path(child, outputs, summary)

    # Screenshots are uploaded to Feishu during update; keep them only when
    # explicitly requested, or when a task failed and the images may help debug.
    cleanup_screenshots = _truthy_env("CERT_CLEANUP_SCREENSHOTS", True)
    if cleanup_screenshots and status == "completed" and screenshots_dir:
        screenshots = Path(screenshots_dir)
        if screenshots.exists():
            for item in screenshots.iterdir():
                _remove_path(item, outputs, summary)

    # Temporary console/browser inspection output.
    tmp_dir = outputs / "tmp"
    if tmp_dir.exists():
        for item in tmp_dir.iterdir():
            _remove_path(item, outputs, summary)

    # Per-run JSONL files are intermediate data. Keep the latest merged one
    # for traceability and remove worker fragments immediately.
    keep_result_files = _safe_int_env("CERT_KEEP_RESULT_FILES", 1, minimum=0)
    if results.exists():
        for path in results.glob("*_w*.jsonl"):
            _remove_path(path, outputs, summary)
        _keep_latest(results.glob("查询结果_*.jsonl"), keep_result_files, outputs, summary)
        _keep_latest(results.glob("证书查询汇总_*.xlsx"), keep_result_files, outputs, summary)

    max_log_bytes = _safe_int_env("CERT_CLEANUP_LOG_BYTES", 200_000, minimum=0)
    if logs_file:
        _trim_log_file(Path(logs_file), max_log_bytes, summary)

    if logger:
        mb = summary["bytes"] / 1024 / 1024
        logger(f"自动瘦身完成：清理 {summary['removed']} 项，释放约 {mb:.2f} MB")
        if summary["errors"]:
            logger(f"自动瘦身有 {len(summary['errors'])} 项未清理，可稍后重试")

    return summary


def cleanup_project_build_artifacts(project_root: str, keep_zip: bool = True) -> dict:
    """Remove build intermediates from a development checkout."""
    summary = {"removed": 0, "bytes": 0, "skipped": 0, "errors": []}
    root = Path(project_root).resolve()
    build = root / "build_output"
    if not build.exists():
        return summary

    removable = [
        build / "CertificateQuerySystem_onefile",
        build / "pyinstaller_work",
        build / "runtime_bundle",
        build / ".cache",
        build / "onefile_build.spec",
    ]
    if not keep_zip:
        removable.extend(build.glob("*.zip"))

    for path in removable:
        _remove_path(path, root, summary)
    return summary
