import os
import sys
import traceback


def run_worker():
    from .core.paths import home_dir

    home = home_dir()
    os.chdir(home)
    from dotenv import load_dotenv

    load_dotenv(home / ".env", override=True)
    import control
    from session import StopRun

    try:
        import runner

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
