import argparse
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from gleanerd.config import Config, ConfigError, load_config


@dataclass(frozen=True)
class CycleResult:
    received: int


def run_cycle(config: Config) -> CycleResult:
    """Run one application cycle."""
    return CycleResult(received=0)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run one gleanerd cycle.")
    parser.add_argument(
        "--config", required=True, type=Path, help="Path to a TOML file."
    )
    args = parser.parse_args(argv)

    try:
        config = load_config(args.config)
    except ConfigError as error:
        parser.error(str(error))

    result = run_cycle(config)
    print(f"Received {result.received} items.")
    return 0
