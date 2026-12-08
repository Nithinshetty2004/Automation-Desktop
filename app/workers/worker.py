import os
import traceback

from dotenv import load_dotenv

from ..core.paths import Paths


def run_worker() -> int:
    paths = Paths()
    paths.ensure_runtime_dirs()
    paths.seed_env_if_missing()
    home = paths.home
    os.chdir(home)
    load_dotenv(paths.env_file, override=True)

    from automation_engine import control
    from automation_engine.session import StopRun

    try:
        from automation_engine import runner

        control.set_phase("running")
        runner.run()
        return 0
    except control.GracefulStop:
        print("Stopped at a safe point. State saved; the next start resumes.", flush=True)
        return 0
    except StopRun as exc:
        print(f"Run stopped: {exc}", flush=True)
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
