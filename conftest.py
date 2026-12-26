"""When a test fails, show what our programs wrote. GitHub's machine is gone afterwards."""

from collections.abc import Generator

import pytest


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item,
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    report = yield
    home = getattr(item, "funcargs", {}).get("tmp_path")
    if report.failed and home is not None:
        for log in sorted([*home.glob("said"), *home.glob("logs/*.log")]):
            report.sections.append((f"end of {log.name}", log.read_text(errors="replace")[-3_000:]))
    return report
