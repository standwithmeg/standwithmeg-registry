#!/usr/bin/env python3
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from unittest.mock import patch


MODULE_PATH = Path(__file__).with_name("spotlight_build.py")
SPEC = importlib.util.spec_from_file_location("spotlight_build", MODULE_PATH)
assert SPEC and SPEC.loader
spotlight_build = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = spotlight_build
SPEC.loader.exec_module(spotlight_build)


def test_only_the_moderated_count_is_used() -> None:
    assert spotlight_build.verified_public_count({"count": 3, "submission_count": 7}) == 3
    assert spotlight_build.verified_public_count({"count": 4, "submission_count": 3}) == 4


def test_no_fallback_to_raw_volume_without_three_families() -> None:
    for actor in [None, {}, {"count": 2, "submission_count": 8}]:
        assert spotlight_build.verified_public_count(actor) is None


def test_scheduled_snapshot_does_not_call_retired_endpoint() -> None:
    with patch.object(spotlight_build, "PUBLIC_ACTORS_CACHE_FILE", MODULE_PATH), \
            patch.object(spotlight_build, "_fetch_public_actors_for_state") as fetch:
        assert spotlight_build.resolve_public_family_count_via_api("Example Judge", "CA", None) == (None, None)
        fetch.assert_not_called()


if __name__ == "__main__":
    tests = [value for name, value in globals().items() if name.startswith("test_") and callable(value)]
    for test in tests:
        test()
    print(f"{len(tests)} passed")
