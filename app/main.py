import sys


def _strip_flag(argv: list[str], flag: str) -> list[str]:
    return [arg for arg in argv if arg != flag]


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)

    if "--version" in args:
        from app.core.version import load_version_info

        info = load_version_info()
        print(f"{info.app_name} {info.version} (build {info.build_number})")
        return 0

    if "--worker" in args:
        from app.workers.worker import run_worker

        return run_worker()

    if "--batch-worker" in args:
        from app.workers.batch_worker import run_batch_worker

        return run_batch_worker()

    if "--processor" in args:
        from app.workers.processor import run_processor

        return run_processor(_strip_flag(args, "--processor"))

    from app.ui.app import run_app

    return run_app()


if __name__ == "__main__":
    sys.exit(main())
