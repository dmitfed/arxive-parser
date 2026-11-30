"""Exercise client-side history and subject-selection race conditions."""

from pathlib import Path
import shutil
import subprocess

import pytest


def test_subject_ui_restores_search_criteria_without_losing_edits():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js не установлен; браузерная проверка JavaScript пропущена")
    project = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [node, str(project / "tests" / "ui_subjects.test.cjs")],
        cwd=project, capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr
