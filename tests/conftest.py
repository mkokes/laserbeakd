import os

import pytest


def pytest_collection_modifyitems(config, items):
    port = os.environ.get("LASERBEAKD_PORT", "").strip()
    skip_hw = pytest.mark.skip(reason="hardware test: set LASERBEAKD_PORT to a live device to run")
    for item in items:
        if "hardware" in item.keywords and not port:
            item.add_marker(skip_hw)
