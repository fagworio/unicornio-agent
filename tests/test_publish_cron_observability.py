"""Shell-level regressions for the Publisher's operational diagnostics."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


REPO = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    ("cli_exit", "published", "session_id", "expected_job_id", "expected_classification"),
    [
        (75, 0, "opaque-session", "", "RETRYABLE_FAILURE"),
        (75, 1, "no_agent_ab1234_20261204_080000", "ab1234", "PARTIAL_SUCCESS"),
        (0, 0, "opaque-session", "", "NO_READY"),
    ],
)
def test_publisher_diagnostics_do_not_replay_or_attribute_to_editorial(
    tmp_path, cli_exit, published, session_id, expected_job_id, expected_classification,
):
    scripts = tmp_path / "hermes"
    scripts.mkdir()
    wrapper = scripts / "publish-cron.sh"
    shutil.copy2(REPO / "hermes" / wrapper.name, wrapper)
    (tmp_path / ".env").write_text(
        "PUBLISH_ENABLED=true\nHERMES_EDITORIAL_CRON_JOB_ID=editorial-job\n", encoding="utf-8",
    )
    report = scripts / "relatorio_publicacao.py"
    report.write_text(
        "import os, pathlib, sys\n"
        "assert os.environ['HERMES_EDITORIAL_CRON_JOB_ID'] == 'editorial-job'\n"
        "pathlib.Path('formatted-input.json').write_text(sys.stdin.read())\n",
        encoding="utf-8",
    )
    bin_dir = tmp_path / ".venv" / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "python").symlink_to(sys.executable)
    cli = bin_dir / "unicornio-editor"
    cli.write_text(
        f"#!{sys.executable}\n"
        "import json, os, pathlib, sys\n"
        "from unicornio_editor.observability import run_context\n"
        "assert sys.argv[1:] == ['publish-ready']\n"
        "with pathlib.Path('publisher-invocations.jsonl').open('a') as calls:\n"
        "    calls.write(json.dumps(run_context()) + '\\n')\n"
        f"exit_code, published = {cli_exit!r}, {published!r}\n"
        "retries = int(exit_code == 75)\n"
        "print(json.dumps({\n"
        "    'window_id': os.environ['PUBLISH_WINDOW_ID'],\n"
        "    'published': published,\n"
        "    'posts': [{'post_id': 210}] if published else [],\n"
        "    'cli_exit_code': exit_code,\n"
        "    'ready_snapshot_available': True,\n"
        "    'ready_at_window': published + retries,\n"
        "    'ready_post_ids': ([210] if published else []) + ([220] if retries else []),\n"
        "    'error_count': 0,\n"
        "    'retryable_count': retries,\n"
        "    'retryable_posts': [{'post_id': 220}] if retries else [],\n"
        "    'zero_publication_reason': (None if published else\n"
        "        'PUBLISHER_INTERNAL_ERROR' if retries else 'NO_READY'),\n"
        "}))\n"
        "raise SystemExit(exit_code)\n",
        encoding="utf-8",
    )
    cli.chmod(0o755)

    result = subprocess.run(
        ["bash", str(wrapper)], cwd=tmp_path,
        env={
            **os.environ,
            "UNICORNIO_AGENT_ROOT": str(tmp_path),
            "PYTHONPATH": str(REPO / "src"),
            "UNICORNIO_RUN_SOURCE": "cron",
            "HERMES_SESSION_ID": session_id,
        },
        capture_output=True, text=True, check=False, timeout=15,
    )

    assert result.returncode == 0, result.stderr
    calls = (tmp_path / "publisher-invocations.jsonl").read_text().splitlines()
    assert len(calls) == 1
    assert json.loads(calls[0])["cron_job_id"] == expected_job_id
    formatted = json.loads((tmp_path / "formatted-input.json").read_text())
    assert formatted["cli_exit_code"] == cli_exit
    snapshots = list((tmp_path / "work" / "publish-windows").glob("*.json"))
    assert len(snapshots) == 1
    receipt = json.loads(snapshots[0].read_text())
    assert receipt == json.loads((tmp_path / "work" / "publish-window.log").read_text())
    assert receipt["wrapper_exit_code"] == 0
    assert receipt["cli_exit_code"] == cli_exit
    assert receipt["published"] == published
    assert receipt["final_classification"] == expected_classification
    if cli_exit == 75:
        assert f"Publisher: {expected_classification}" in result.stdout
        assert "CLI 75" in result.stdout
        assert "sem repetir" in result.stdout
    else:
        assert "Publisher:" not in result.stdout

