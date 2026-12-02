"""Run outside pytest's root handlers, as a real CLI process does."""

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest


@pytest.mark.parametrize(
    "level,debug,info",
    [("", False, True), ("debug", True, True), ("WARNING", False, False), ("bad", False, True)],
)
@pytest.mark.parametrize("configuration", ["default", "before", "after", "named"])
def test_runtime_logging_defaults_and_user_configuration(level, debug, info, configuration):
    script = textwrap.dedent("""
        import logging, sys
        from ksadk.cli.runtime_logging import configure_runtime_logging
        mode = sys.argv[1]
        if mode == "before":
            logging.basicConfig(level=logging.ERROR, format="CUSTOM %(message)s")
        if mode == "named":
            logging.getLogger("business").setLevel(logging.WARNING)
        configure_runtime_logging()
        configure_runtime_logging()
        if mode == "after":
            logging.basicConfig(level=logging.DEBUG, format="CUSTOM %(message)s")
        import uvicorn
        uvicorn.Config("unused:app")
        logger = logging.getLogger("business")
        logger.debug("PROBE_DEBUG")
        logger.info("PROBE_INFO")
        logger.warning("PROBE_WARNING")
        logger.error("PROBE_ERROR")
        logging.getLogger("uvicorn.error").info("PROBE_UVICORN")
    """)
    result = subprocess.run(
        [sys.executable, "-c", script, configuration],
        cwd=Path(__file__).resolve().parents[2],
        env={**os.environ, "LOG_LEVEL": level},
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    output = result.stderr
    expected_debug = configuration == "after" or (configuration == "default" and debug)
    expected_info = configuration == "after" or (configuration == "default" and info)
    assert output.count("PROBE_DEBUG") == int(expected_debug)
    assert output.count("PROBE_INFO") == int(expected_info)
    assert output.count("PROBE_WARNING") == int(configuration != "before")
    assert output.count("PROBE_ERROR") == 1
    assert output.count("PROBE_UVICORN") == 1
    if configuration in {"before", "after"}:
        assert "CUSTOM PROBE_ERROR" in output
    if level == "bad" and configuration != "before":
        assert output.count("Invalid LOG_LEVEL") == 1
    assert "PROBE_" not in result.stdout
