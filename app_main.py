import sys


def main():
    if "--worker" in sys.argv:
        from app.worker import run_worker

        return run_worker()
    from app.ui.app import run_app

    return run_app()


if __name__ == "__main__":
    sys.exit(main())
