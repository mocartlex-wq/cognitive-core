import shutil
import subprocess
from pathlib import Path

import pytest


def test_executor_actions_have_real_controls_and_idempotent_receipts():
    html = (Path(__file__).parents[1] / "sandbox/coordination.html").read_text(encoding="utf-8")

    assert 'id="openClaim"' in html
    assert 'id="submitDialog"' in html
    assert 'id="submitComment"' in html
    assert 'id="submitEvidenceDescription"' in html
    assert "action: 'claim'" in html
    assert "action: 'submit'" in html
    assert "receipt('claim', payload)" in html
    assert "receipt('submit', payload)" in html
    assert "attempt_id: state.executionBase.attempt_id" in html


def test_confirmed_404_clears_selected_task_history_and_action_forms():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js required for coordination UI regression")
    fixture = Path(__file__).parents[1] / "tests/fixtures/coordination_stale_selection.cjs"
    result = subprocess.run([node, str(fixture)], capture_output=True, text=True, timeout=20, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
