import os
import traceback

from dotenv import load_dotenv

from ..core.paths import Paths


def run_batch_worker() -> int:
    paths = Paths()
    paths.ensure_runtime_dirs()
    paths.seed_env_if_missing()
    home = paths.home
    os.chdir(home)
    load_dotenv(paths.env_file, override=True)

    from automation_engine import batch_runner, control
    from automation_engine.session import StopRun

    try:
        control.set_phase("running", mode="Batch Execution")
        batch_runner.run_batch()
        return 0
    except control.GracefulStop:
        print("Batch execution stopped at a safe point.", flush=True)
        return 0
    except StopRun as exc:
        print(f"Batch run stopped: {exc}", flush=True)
        return 1
    except SystemExit as exc:
        if exc.code not in (None, 0):
            print(exc.code if isinstance(exc.code, str) else f"Exited with code {exc.code}", flush=True)
            return 1
        return 0
    except BaseException:
        traceback.print_exc()
        return 1
    finally:
        control.set_phase("exited")
