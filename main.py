import os
import sys

from dotenv import load_dotenv

from app.core.paths import Paths


def _cli_main() -> int:
    paths = Paths()
    paths.ensure_runtime_dirs()
    paths.seed_env_if_missing()
    os.chdir(paths.home)
    load_dotenv(paths.env_file, override=True)

    from automation_engine.runner import run

    run()
    return 0


if __name__ == "__main__":
    sys.exit(_cli_main())
