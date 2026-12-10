import argparse
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class CycleResult:
    received: int


def run_cycle(config: Mapping[str, object]) -> CycleResult:
    """Run one application cycle."""
    return CycleResult(received=0)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run one gleanerd cycle.")
    parser.add_argument(
        "--config", required=True, type=Path, help="Path to a TOML file."
    )
    args = parser.parse_args(argv)

    try:
        with args.config.open("rb") as file:
            config = tomllib.load(file)
    except OSError as error:
        parser.error(f"Cannot read configuration: {error.strerror}")
    except UnicodeError, tomllib.TOMLDecodeError:
        parser.error("Configuration must be a valid UTF-8 TOML file.")

    result = run_cycle(config)
    print(f"Received {result.received} items.")
    return 0
