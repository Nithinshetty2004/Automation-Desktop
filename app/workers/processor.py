from dotenv import load_dotenv

from ..core.paths import Paths


def run_processor(argv: list[str] | None = None) -> int:
    paths = Paths()
    paths.ensure_runtime_dirs()
    paths.seed_env_if_missing()
    load_dotenv(paths.env_file, override=False)

    from automation_engine.pdf.data_processor import main as processor_main

    return int(processor_main(argv) or 0)
