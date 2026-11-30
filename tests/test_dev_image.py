"""The development image keeps tool state out of the bind-mounted source tree
and watches only the application package for hot reload."""

import json
import re
from pathlib import Path

_DOCKERFILE = (Path(__file__).parents[1] / "Dockerfile").read_text()


def _dev_stage() -> str:
    return _DOCKERFILE.split("AS dev", 1)[1].split("\nFROM ", 1)[0]


def _dev_command() -> list[str]:
    match = re.search(r"^CMD (\[.*\])$", _dev_stage(), flags=re.MULTILINE)
    assert match is not None
    return json.loads(match.group(1))


def test_dev_stage_moves_home_out_of_the_mounted_source_tree():
    assert re.search(r"^ENV HOME=/tmp$", _dev_stage(), flags=re.MULTILINE)


def test_dev_stage_does_not_leak_into_the_production_stage():
    prod_stage = _DOCKERFILE.split("AS prod", 1)[1]

    assert "HOME=/tmp" not in prod_stage
    assert "--reload" not in prod_stage


def test_dev_reload_watches_only_the_application_package():
    command = _dev_command()

    assert "--reload" in command
    assert command[command.index("--reload-dir") + 1] == "app"
    assert command.count("--reload-dir") == 1
