import argparse
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    parser = argparse.ArgumentParser(description="Clean generated project artifacts.")
    parser.add_argument(
        "--include-build",
        action="store_true",
        help="Remove build_output intermediates. Keeps final ZIP by default.",
    )
    parser.add_argument(
        "--runtime",
        action="store_true",
        help="Clean runtime outputs/users caches, screenshots, and old result fragments.",
    )
    parser.add_argument(
        "--remove-zip",
        action="store_true",
        help="Also remove deployment ZIP files under build_output.",
    )
    args = parser.parse_args()

    import sys

    app_dir = PROJECT_ROOT / "app"
    if str(app_dir) not in sys.path:
        sys.path.insert(0, str(app_dir))

    from cleanup import cleanup_after_task, cleanup_project_build_artifacts

    total = {"removed": 0, "bytes": 0, "skipped": 0, "errors": []}
    if args.runtime:
        outputs_root = PROJECT_ROOT / "outputs"
        users_root = outputs_root / "users"
        if users_root.exists():
            for user_dir in users_root.iterdir():
                if not user_dir.is_dir():
                    continue
                workspace = user_dir / "workspace"
                summary = cleanup_after_task(
                    outputs_root=str(outputs_root),
                    output_dir=str(workspace),
                    result_dir=str(user_dir),
                    chrome_cache_dir="",
                    screenshots_dir=str(workspace / "screenshots"),
                    logs_file=str(workspace / "logs.txt"),
                    status="completed",
                    active_chrome_cache_dirs=[],
                    logger=None,
                )
                total["removed"] += summary["removed"]
                total["bytes"] += summary["bytes"]
                total["skipped"] += summary["skipped"]
                total["errors"].extend(summary["errors"])

    if args.include_build:
        summary = cleanup_project_build_artifacts(
            str(PROJECT_ROOT), keep_zip=not args.remove_zip
        )
        total["removed"] += summary["removed"]
        total["bytes"] += summary["bytes"]
        total["skipped"] += summary["skipped"]
        total["errors"].extend(summary["errors"])

    print(f"removed={total['removed']}")
    print(f"freed_mb={total['bytes'] / 1024 / 1024:.2f}")
    if total["errors"]:
        print(f"errors={len(total['errors'])}")
        for err in total["errors"][:20]:
            print(err)


if __name__ == "__main__":
    main()
