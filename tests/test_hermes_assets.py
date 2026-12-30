import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).parents[1]


class HermesAssetsTests(unittest.TestCase):
    def test_project_skill_contains_safety_invariants(self):
        content = (ROOT / "hermes" / "SKILL.md").read_text()
        self.assertIn("pending", content)
        self.assertIn("dry-run", content)
        self.assertIn("status", content)
        self.assertIn("Google Images", content)
        self.assertIn("5 posts READY", content)
        self.assertIn("liberam a vaga", content)

    def test_v1_queue_continuation_contract_is_in_runtime_skill_and_installer(self):
        skill = (ROOT / "hermes" / "SKILL.md").read_text()
        installer = (ROOT / "hermes" / "cron-install.sh").read_text()
        section = skill.split("<!-- v1-queue-continuation:start -->")[1].split(
            "<!-- v1-queue-continuation:end -->"
        )[0]
        for item in ("H2/layout", "v1_media_progress", "--exclude-post-id", "count=0", "backoff"):
            self.assertIn(item, section)
        self.assertIn("bloqueio individual (lock, retomada, H2/layout", installer)
        self.assertIn("--exclude-post-id repetido", installer)

    def test_natural_editorial_deadline_does_not_use_scheduled_seo(self):
        skill = (ROOT / "hermes" / "SKILL.md").read_text()
        start = "<!-- v1-natural-deadline:start -->"
        end = "<!-- v1-natural-deadline:end -->"
        self.assertEqual(skill.count(start), 1)
        self.assertEqual(skill.count(end), 1)
        section = skill.split(start)[1].split(end)[0]
        section = " ".join(section.split())
        for item in (
            "self_only", "dispatch manual", "SEO apenas agendado",
            "continue para `prepare-batch`", "escritor ativo",
            "gravação anterior não conciliada", "janela real do Publisher",
            "prazo efetivamente atingido",
        ):
            self.assertIn(item, section)

    def test_partial_media_count_drift_is_not_an_admission_veto(self):
        skill = (ROOT / "hermes" / "SKILL.md").read_text()
        start = "<!-- v1-partial-count-drift:start -->"
        end = "<!-- v1-partial-count-drift:end -->"
        self.assertEqual(skill.count(start), 1)
        self.assertEqual(skill.count(end), 1)
        section = " ".join(skill.split(start)[1].split(end)[0].split())
        for item in (
            "`partial_media_drift`",
            "somente diagnóstico de contagem",
            "stored 2/0/2 e derived 4/0/4",
            "execute `prepare-batch` normalmente",
            "partial_resume_source_changed",
            "partial_resume_unbound",
            "Não edite o manifesto",
            "não conte a projeção como READY",
        ):
            self.assertIn(item, section)

    def test_publisher_overlap_recheck_preserves_guards(self):
        skill = (ROOT / "hermes" / "SKILL.md").read_text()
        start = "<!-- v1-publisher-overlap-recheck:start -->"
        end = "<!-- v1-publisher-overlap-recheck:end -->"
        self.assertEqual(skill.count(start), 1)
        self.assertEqual(skill.count(end), 1)
        section = " ".join(skill.split(start)[1].split(end)[0].split())
        for item in (
            "cron natural", "self_only", "único impedimento", "UMA vez",
            "timeout 75s", "--wait-publisher-execution", "60 s",
            "não é autorização de escrita", "escritores reais", "gravação não conciliada",
            "locks", "proteção de época", "margem real", "NO_TRIGGER",
            "Não use esse helper em dispatch manual", "não altere agenda",
        ):
            self.assertIn(item, section)

    def test_receipt_mutex_recheck_preserves_independent_fences(self):
        skill = (ROOT / "hermes" / "SKILL.md").read_text()
        start = "<!-- v1-receipt-mutex-admission:start -->"
        end = "<!-- v1-receipt-mutex-admission:end -->"
        self.assertEqual(skill.count(start), 1)
        self.assertEqual(skill.count(end), 1)
        section = " ".join(skill.split(start)[1].split(end)[0].split())
        for item in (
            "arquivo persistente", "Não apague", "--probe-receipt-mutex",
            "flock", "sem escrever ou criar", "receipt_mutex_available",
            "receipt_mutex_absent", "Não são autorização de escrita", "self_only",
            "escritores reais", "gravações não conciliados", "locks dos posts",
            "proteção de época", "margem do Publisher", "NO_TRIGGER",
            "nem trate ausência de FD como prova de reconciliação",
        ):
            self.assertIn(item.lower(), section.lower())

    def test_wordpress_meta_exposes_publish_operation_identity(self):
        content = (ROOT / "wp" / "mu-plugins" / "unicornio-rest-meta.php").read_text()
        self.assertIn("'_ai_editor_publish_operation_id'", content)
        self.assertIn("sanitize_text_field", content)

    def test_cron_installer_has_valid_shell_and_project_workdir(self):
        script = ROOT / "hermes" / "cron-install.sh"
        result = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        content = script.read_text()
        self.assertIn("--workdir", content)
        self.assertIn("--skill", content)
        self.assertIn("unicorniohater-editor", content)
        self.assertIn("PROMPT='Execute o lifecycle editorial V1", content)
        self.assertIn("prepare-batch", content)
        self.assertIn("editorial-generate-batch", content)
        self.assertIn("apply-batch/apply", content)
        self.assertNotIn("./hermes/supervisor/start-v2-cycle.sh", content)
        self.assertNotIn("v2-cycle --root", content)
        self.assertNotIn("v2-run --root", content)
        self.assertIn("_hermes_work_state V2", content)
        self.assertIn("vision_analyze", content)
        self.assertIn("lock_blocked significa bloqueio individual", content)
        self.assertIn("continue com os demais cards elegíveis", content)
        self.assertIn("retry_after_seconds", content)
        self.assertIn("resume_batch_id", content)

    def test_publish_cron_is_fail_closed_when_publication_is_disabled(self):
        script = ROOT / "hermes" / "publish-cron.sh"
        content = script.read_text()
        self.assertIn("set -euo pipefail", content)
        self.assertIn("PUBLISH_ENABLED:-false", content)
        self.assertNotIn("export PUBLISH_ENABLED=true", content)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".env").write_text("PUBLISH_ENABLED=false\n", encoding="utf-8")
            result = subprocess.run(
                ["bash", str(script)],
                cwd=root,
                env={**os.environ, "UNICORNIO_AGENT_ROOT": str(root)},
                capture_output=True,
                text=True,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Publicacao desabilitada", result.stderr)

    def test_publish_cron_reports_no_ready_with_178_epoch_protected_pending(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "hermes").mkdir()
            script = root / "hermes" / "publish-cron.sh"
            shutil.copy2(ROOT / "hermes" / "publish-cron.sh", script)
            (root / "hermes" / "relatorio_publicacao.py").write_text("import sys; sys.stdin.read()\n")
            (root / ".env").write_text("PUBLISH_ENABLED=true\n")
            quarantine = root / "config" / "v2-quarantine.json"
            quarantine.parent.mkdir(exist_ok=True)
            quarantine.write_text(json.dumps({"version": 1, "posts": [], "release_history": []}))
            epoch = root / "work" / "v2-epochs" / "active" / "epoch.json"
            epoch.parent.mkdir(parents=True)
            protected_ids = list(range(115000, 115178))
            epoch.write_text(json.dumps({
                "schema_version": 1, "epoch_id": "test", "protected_transaction_ids": protected_ids,
            }))

            # Run the unchanged real shell wrapper, CLI report, queue and
            # Publisher code. Replace only the external WordPress transport.
            bin_dir = root / ".venv" / "bin"
            bin_dir.mkdir(parents=True)
            editor = bin_dir / "unicornio-editor"
            editor.write_text(
                f"#!{sys.executable}\n"
                "import sys\n"
                "from pathlib import Path\n"
                "from unicornio_editor import cli\n"
                "from unicornio_editor.config import Config\n"
                "class Client:\n"
                "    def __init__(self, *_args, **_kwargs): pass\n"
                "    def list_pending(self, *, page=1, per_page=100, status='pending'):\n"
                "        if status != 'pending': return []\n"
                f"        ids = {protected_ids!r}\n"
                "        return [{'id': i, 'status': 'pending', 'meta': {'_hermes_state': 'new'}}\n"
                "                for i in ids[(page-1)*per_page:page*per_page]]\n"
                "    def __getattr__(self, action): raise AssertionError(action)\n"
                "cli.WordPressClient = Client\n"
                "cli.load_config = lambda: Config('wordpress', 'http://wp.test', '/wp-json/wp/v2', publish_enabled=True)\n"
                "cli._carregar_env_do_projeto = lambda *_args: None\n"
                "with Path('publish-calls.log').open('a') as f: f.write('invoked\\n')\n"
                "raise SystemExit(cli.main(sys.argv[1:] + ['--root', str(Path.cwd())]))\n"
            )
            editor.chmod(0o755)
            result = subprocess.run(
                ["bash", str(script)], cwd=root,
                env={**os.environ, "UNICORNIO_AGENT_ROOT": str(root), "PYTHONPATH": str(ROOT / "src")},
                capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            report = json.loads((root / "work" / "publish-window.log").read_text())
            self.assertEqual((root / "publish-calls.log").read_text().splitlines(), ["invoked"])
            self.assertEqual(report["ready_post_ids"], [])
            self.assertTrue(report["ready_snapshot_available"])
            self.assertEqual(report["pending_current"], 178)
            self.assertEqual(report["published"], 0)
            self.assertEqual(report["zero_publication_reason"], "NO_READY")
            self.assertEqual(report["final_classification"], "NO_READY")
            self.assertEqual([item["post_id"] for item in report["blocked_posts"]], protected_ids)
            self.assertEqual(report["cli_exit_code"], 0)

    def test_publish_cron_reports_partial_success_without_replaying_publish_ready(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "hermes").mkdir()
            (root / "work").mkdir()
            (root / ".env").write_text("PUBLISH_ENABLED=true\n", encoding="utf-8")
            script = root / "hermes" / "publish-cron.sh"
            shutil.copy2(ROOT / "hermes" / "publish-cron.sh", script)

            bin_dir = root / ".venv" / "bin"
            bin_dir.mkdir(parents=True)
            editor = bin_dir / "unicornio-editor"
            editor.write_text(
                "#!/usr/bin/env bash\n"
                "printf 'run\\n' >> \"$PUBLISH_CALL_LOG\"\n"
                "python3 - <<'PY'\n"
                "import json, os\n"
                "print(json.dumps({\n"
                "    \"window_id\": os.environ[\"PUBLISH_WINDOW_ID\"],\n"
                "    \"published\": 3,\n"
                "    \"posts\": [{\"post_id\": 115700}, {\"post_id\": 115701}, {\"post_id\": 115704}],\n"
                "    \"ready_snapshot_available\": True,\n"
                "    \"ready_at_window\": 3,\n"
                "    \"ready_post_ids\": [115700, 115701, 115704],\n"
                "    \"error_count\": 0,\n"
                "    \"retryable_count\": 1,\n"
                "    \"retryable_posts\": [{\"post_id\": 115702}],\n"
                "    \"zero_publication_reason\": None,\n"
                "    \"cli_exit_code\": 75,\n"
                "}))\n"
                "PY\n"
                "exit 75\n",
                encoding="utf-8",
            )
            editor.chmod(0o755)
            fake_python = bin_dir / "python"
            fake_python.write_text(
                "#!/usr/bin/env bash\n"
                "if [[ \"$1\" == \"-\" ]]; then exec /usr/bin/python3 \"$@\"; fi\n"
                "exec cat > \"$PUBLISH_REPORT_CAPTURE\"\n",
                encoding="utf-8",
            )
            fake_python.chmod(0o755)
            (root / "hermes" / "relatorio_publicacao.py").write_text(
                "import os, sys\n"
                "data = sys.stdin.read()\n"
                "sys.stdout.write(data)\n"
                "open(os.environ['PUBLISH_REPORT_CAPTURE'], 'w').write(data)\n",
                encoding="utf-8"
            )
            call_log = root / "publish-calls.log"
            report_capture = root / "report.json"

            result = subprocess.run(
                ["bash", str(script)],
                cwd=root,
                env={
                    **os.environ,
                    "UNICORNIO_AGENT_ROOT": str(root),
                    "PUBLISH_CALL_LOG": str(call_log),
                    "PUBLISH_REPORT_CAPTURE": str(report_capture),
                },
                capture_output=True,
                text=True,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(call_log.read_text(encoding="utf-8").splitlines(), ["run"])
            reported = json.loads(report_capture.read_text(encoding="utf-8"))
            self.assertEqual(reported["published"], 3)
            self.assertEqual(reported["retryable_posts"][0]["post_id"], 115702)
            window_log = (root / "work" / "publish-window.log").read_text(encoding="utf-8")
            compatibility = json.loads(window_log)
            self.assertEqual(compatibility["published"], 3)
            self.assertEqual(compatibility["wrapper_exit_code"], 0)
            self.assertEqual(compatibility["cli_exit_code"], 75)
            self.assertEqual(compatibility["final_classification"], "PARTIAL_SUCCESS")

    def test_publish_cron_reports_structured_failure_without_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "hermes").mkdir()
            (root / "work").mkdir()
            (root / ".env").write_text("PUBLISH_ENABLED=true\n", encoding="utf-8")
            script = root / "hermes" / "publish-cron.sh"
            shutil.copy2(ROOT / "hermes" / "publish-cron.sh", script)
            bin_dir = root / ".venv" / "bin"
            bin_dir.mkdir(parents=True)
            calls = root / "calls.log"
            editor = bin_dir / "unicornio-editor"
            editor.write_text(
                "#!/usr/bin/env bash\n"
                "printf x >> \"$PUBLISH_CALL_LOG\"\n"
                "printf '%s\\n' '{\"error\":\"transport failure\"}'\n"
                "exit 1\n", encoding="utf-8"
            )
            editor.chmod(0o755)
            (bin_dir / "python").symlink_to(sys.executable)
            sleep_bin = root / "fake-bin"
            sleep_bin.mkdir()
            sleep = sleep_bin / "sleep"
            sleep.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
            sleep.chmod(0o755)
            result = subprocess.run(
                ["bash", str(script)], cwd=root,
                env={**os.environ, "PATH": f"{sleep_bin}:{os.environ['PATH']}",
                     "UNICORNIO_AGENT_ROOT": str(root), "PUBLISH_CALL_LOG": str(calls)},
                capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 1)
            self.assertEqual(calls.read_text(), "x")
            reports = list((root / "work" / "publish-windows").glob("*.json"))
            self.assertEqual(len(reports), 1)
            report = json.loads(reports[0].read_text())
            self.assertEqual(report["wrapper_exit_code"], 1)
            self.assertEqual(report["cli_exit_code"], 1)
            self.assertEqual(report["final_classification"], "PUBLISHER_INTERNAL_ERROR")

    def test_publish_cron_does_not_replay_possible_committed_write(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "hermes").mkdir()
            (root / "work").mkdir()
            (root / ".env").write_text("PUBLISH_ENABLED=true\n", encoding="utf-8")
            script = root / "hermes" / "publish-cron.sh"
            shutil.copy2(ROOT / "hermes" / "publish-cron.sh", script)
            bin_dir = root / ".venv" / "bin"
            bin_dir.mkdir(parents=True)
            editor = bin_dir / "unicornio-editor"
            editor.write_text(
                "#!/usr/bin/env bash\n"
                "printf x >> \"$PUBLISH_CALL_LOG\"\n"
                "printf '%s\\n' '{\"error\":\"response lost after commit\",\"retry_safe\":false,\"write_started\":true}'\n"
                "exit 1\n", encoding="utf-8"
            )
            editor.chmod(0o755)
            (bin_dir / "python").symlink_to(sys.executable)
            report_script = root / "hermes" / "relatorio_publicacao.py"
            report_script.write_text("import sys; sys.stdin.read()\n", encoding="utf-8")
            calls = root / "calls.log"
            result = subprocess.run(
                ["bash", str(script)], cwd=root,
                env={**os.environ, "UNICORNIO_AGENT_ROOT": str(root), "PUBLISH_CALL_LOG": str(calls)},
                capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 1)
            self.assertEqual(calls.read_text(), "x")
            report = json.loads(next((root / "work" / "publish-windows").glob("*.json")).read_text())
            self.assertEqual(report["final_classification"], "PUBLISHER_INTERNAL_ERROR")
            self.assertEqual(report["wrapper_exit_code"], 1)

    def test_publish_cron_reports_maintenance_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "hermes").mkdir()
            (root / "work").mkdir()
            (root / "work" / "v2-maintenance.lock").write_text("lock\n")
            (root / ".env").write_text("PUBLISH_ENABLED=true\n", encoding="utf-8")
            script = root / "hermes" / "publish-cron.sh"
            shutil.copy2(ROOT / "hermes" / "publish-cron.sh", script)
            result = subprocess.run(
                ["bash", str(script)], cwd=root,
                env={**os.environ, "UNICORNIO_AGENT_ROOT": str(root)},
                capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 75)
            reports = list((root / "work" / "publish-windows").glob("*.json"))
            self.assertEqual(len(reports), 1)
            report = json.loads(reports[0].read_text())
            self.assertEqual(report["zero_publication_reason"], "MAINTENANCE_LOCK")
            self.assertEqual(report["wrapper_exit_code"], 75)

        script = ROOT / "hermes" / "cron-install.sh"
        content = script.read_text()
        self.assertIn("--monitor-script", content)
        self.assertIn("unicornio-editor-monitor.sh", content)
        self.assertIn("references", content)
        self.assertIn("validate-monitor.sh", content)

    def test_publish_cron_stops_on_empty_output_without_replay(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "hermes").mkdir()
            (root / "work").mkdir()
            (root / ".env").write_text("PUBLISH_ENABLED=true\n", encoding="utf-8")
            script = root / "hermes" / "publish-cron.sh"
            shutil.copy2(ROOT / "hermes" / "publish-cron.sh", script)
            bin_dir = root / ".venv" / "bin"
            bin_dir.mkdir(parents=True)
            editor = bin_dir / "unicornio-editor"
            editor.write_text(
                "#!/usr/bin/env bash\n"
                "printf x >> \"$PUBLISH_CALL_LOG\"\n"
                "exit 0\n", encoding="utf-8"
            )
            editor.chmod(0o755)
            (bin_dir / "python").symlink_to(sys.executable)
            (root / "hermes" / "relatorio_publicacao.py").write_text("import sys; sys.stdin.read()\n", encoding="utf-8")
            calls = root / "calls.log"
            result = subprocess.run(
                ["bash", str(script)], cwd=root,
                env={**os.environ, "UNICORNIO_AGENT_ROOT": str(root), "PUBLISH_CALL_LOG": str(calls)},
                capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 1)
            self.assertEqual(calls.read_text(), "x")
            report = json.loads(next((root / "work" / "publish-windows").glob("*.json")).read_text())
            self.assertEqual(report["final_classification"], "PUBLISHER_INCONSISTENCY")
            self.assertEqual(report["zero_publication_reason"], "PUBLISHER_INCONSISTENCY")
            self.assertEqual(report["raw_output"].strip(), "")

    def test_publish_cron_rejects_incomplete_success_json(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "hermes").mkdir()
            (root / "work").mkdir()
            (root / ".env").write_text("PUBLISH_ENABLED=true\n", encoding="utf-8")
            script = root / "hermes" / "publish-cron.sh"
            shutil.copy2(ROOT / "hermes" / "publish-cron.sh", script)
            bin_dir = root / ".venv" / "bin"
            bin_dir.mkdir(parents=True)
            editor = bin_dir / "unicornio-editor"
            editor.write_text(
                "#!/usr/bin/env bash\n"
                "printf x >> \"$PUBLISH_CALL_LOG\"\n"
                "printf '%s\\n' '{}'\n"
                "exit 0\n",
                encoding="utf-8",
            )
            editor.chmod(0o755)
            (bin_dir / "python").symlink_to(sys.executable)
            (root / "hermes" / "relatorio_publicacao.py").write_text(
                "import sys; sys.stdin.read()\n", encoding="utf-8",
            )
            calls = root / "calls.log"
            result = subprocess.run(
                ["bash", str(script)], cwd=root,
                env={**os.environ, "UNICORNIO_AGENT_ROOT": str(root), "PUBLISH_CALL_LOG": str(calls)},
                capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertEqual(calls.read_text(), "x")
            reports = list((root / "work" / "publish-windows").glob("publish-*.json"))
            self.assertEqual(len(reports), 1)
            report = json.loads(reports[0].read_text())
            self.assertEqual(report["final_classification"], "PUBLISHER_INCONSISTENCY")
            self.assertEqual(report["raw_output"].strip(), "{}")
            self.assertEqual(report["published"], 0)
            self.assertEqual(report["wrapper_exit_code"], 1)

    def test_publish_cron_concurrent_windows_share_operational_dir_without_interference(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "hermes").mkdir()
            (root / "work").mkdir()
            (root / ".env").write_text("PUBLISH_ENABLED=true\n", encoding="utf-8")
            for name in ("publish-a.sh", "publish-b.sh"):
                shutil.copy2(ROOT / "hermes" / "publish-cron.sh", root / "hermes" / name)
            shutil.copy2(ROOT / "hermes" / "relatorio_publicacao.py", root / "hermes" / "relatorio_publicacao.py")
            bin_dir = root / ".venv" / "bin"
            bin_dir.mkdir(parents=True)
            (bin_dir / "python").symlink_to(sys.executable)
            editor = bin_dir / "unicornio-editor"
            editor.write_text(
                "#!/usr/bin/env bash\n"
                "printf 'start-%s\\n' \"$PUBLISH_TEST_LABEL\" >> \"$PUBLISH_EVENTS\"\n"
                "touch \"$PUBLISH_ROOT/start-$PUBLISH_TEST_LABEL\"\n"
                "while [[ ! -f \"$PUBLISH_ROOT/start-a\" || ! -f \"$PUBLISH_ROOT/start-b\" ]]; do sleep 0.01; done\n"
                "if [[ \"$PUBLISH_TEST_LABEL\" == a ]]; then sleep 0.1; fi\n"
                "printf 'end-%s\\n' \"$PUBLISH_TEST_LABEL\" >> \"$PUBLISH_EVENTS\"\n"
                "python3 - <<'PY'\n"
                "import json, os\n"
                "post_id = 115701 if os.environ[\"PUBLISH_TEST_LABEL\"] == \"a\" else 115702\n"
                "print(json.dumps({\n"
                "    \"window_id\": os.environ[\"PUBLISH_WINDOW_ID\"],\n"
                "    \"published\": 1,\n"
                "    \"posts\": [{\"post_id\": post_id}],\n"
                "    \"ready_snapshot_available\": True,\n"
                "    \"ready_at_window\": 1,\n"
                "    \"ready_post_ids\": [post_id],\n"
                "    \"error_count\": 0,\n"
                "    \"retryable_count\": 0,\n"
                "    \"zero_publication_reason\": None,\n"
                "    \"cli_exit_code\": 0,\n"
                "}))\n"
                "PY\n",
                encoding="utf-8",
            )
            editor.chmod(0o755)
            events = root / "events.log"
            env_base = {**os.environ, "UNICORNIO_AGENT_ROOT": str(root), "PUBLISH_EVENTS": str(events), "PUBLISH_ROOT": str(root)}
            processes = [
                subprocess.Popen(
                    ["bash", str(root / "hermes" / script_name)], cwd=root,
                    env={**env_base, "PUBLISH_TEST_LABEL": label},
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                )
                for script_name, label in (("publish-a.sh", "a"), ("publish-b.sh", "b"))
            ]
            results = [process.communicate(timeout=30) for process in processes]
            self.assertEqual([process.returncode for process in processes], [0, 0], results)
            events_read = events.read_text(encoding="utf-8").splitlines()
            self.assertEqual(set(events_read[:2]), {"start-a", "start-b"})
            self.assertEqual(set(events_read[2:]), {"end-a", "end-b"})
            self.assertLess(events_read.index("end-b"), events_read.index("end-a"))
            reports = list((root / "work" / "publish-windows").glob("publish-*.json"))
            self.assertEqual(len(reports), 2)
            data = [json.loads(report.read_text(encoding="utf-8")) for report in reports]
            self.assertEqual({item["posts"][0]["post_id"] for item in data}, {115701, 115702})
            compatibility = json.loads((root / "work" / "publish-window.log").read_text(encoding="utf-8"))
            self.assertIn(compatibility["posts"][0]["post_id"], {115701, 115702})

    def test_monitor_sync_updates_only_installed_script_with_backup(self):
        script = ROOT / "hermes" / "sync-monitor.sh"
        result = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        with tempfile.TemporaryDirectory() as directory:
            hermes_home = Path(directory) / "hermes"
            target_dir = hermes_home / "scripts"
            target_dir.mkdir(parents=True)
            target = target_dir / "unicornio-editor-monitor.sh"
            target.write_text("old monitor\n", encoding="utf-8")
            target.chmod(0o755)
            jobs_file = hermes_home / "cron" / "jobs.json"
            jobs_file.parent.mkdir()
            jobs_file.write_text('{"jobs": []}\n', encoding="utf-8")
            jobs_before = jobs_file.read_text(encoding="utf-8")

            completed = subprocess.run(
                ["bash", str(script)],
                cwd=ROOT,
                env={**os.environ, "HERMES_HOME": str(hermes_home)},
                capture_output=True,
                text=True,
            )

            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertIn(f'ROOT="{ROOT}"', target.read_text(encoding="utf-8"))
            self.assertNotIn("old monitor", target.read_text(encoding="utf-8"))
            backups = list(target_dir.glob("unicornio-editor-monitor.sh.bak.*"))
            self.assertEqual(len(backups), 1)
            self.assertEqual(backups[0].read_text(encoding="utf-8"), "old monitor\n")
            self.assertEqual(jobs_file.read_text(encoding="utf-8"), jobs_before)

    def test_monitor_sync_rejects_invalid_rendered_bash_before_backup(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory) / "project"
            hermes_dir = project / "hermes"
            target_dir = Path(directory) / "hermes-home" / "scripts"
            hermes_dir.mkdir(parents=True)
            target_dir.mkdir(parents=True)
            shutil.copy2(ROOT / "hermes" / "sync-monitor.sh", hermes_dir / "sync-monitor.sh")
            shutil.copy2(ROOT / "hermes" / "validate-monitor.sh", hermes_dir / "validate-monitor.sh")
            (hermes_dir / "monitor.sh").write_text(
                'ROOT="@PROJECT_ROOT@"\n'
                'if then\n'
                '  queue --monitor --root "$ROOT"\n'
                'fi\n',
                encoding="utf-8",
            )
            target = target_dir / "unicornio-editor-monitor.sh"
            target.write_text("old monitor\n", encoding="utf-8")
            target.chmod(0o755)
            completed = subprocess.run(
                ["bash", str(hermes_dir / "sync-monitor.sh")],
                env={**os.environ, "HERMES_HOME": str(target_dir.parents[1])},
                capture_output=True,
                text=True,
            )

            self.assertNotEqual(completed.returncode, 0)
            self.assertEqual(target.read_text(encoding="utf-8"), "old monitor\n")
            self.assertEqual(list(target_dir.glob("unicornio-editor-monitor.sh.bak.*")), [])

    def test_rendered_monitor_validator_rejects_unresolved_placeholder(self):
        validator = ROOT / "hermes" / "validate-monitor.sh"
        with tempfile.TemporaryDirectory() as directory:
            rendered = Path(directory) / "monitor.sh"
            rendered.write_text(
                'ROOT="@PROJECT_ROOT@"\n'
                'queue --monitor --root "$ROOT"\n',
                encoding="utf-8",
            )
            result = subprocess.run(
                ["bash", str(validator), str(rendered), directory],
                capture_output=True,
                text=True,
            )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unresolved @PROJECT_ROOT@", result.stderr)

    def test_cron_install_renders_monitor_and_is_idempotent(self):
        protected_paths = (
            ROOT / ".env",
            ROOT / "hermes" / "cron-install.sh",
            ROOT / "hermes" / "monitor.sh",
            ROOT / "hermes" / "validate-monitor.sh",
        )
        protected_before = {
            path: path.read_bytes() if path.is_file() else None
            for path in protected_paths
        }
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory) / "project"
            project_hermes = project / "hermes"
            project_hermes.mkdir(parents=True)
            for name in ("cron-install.sh", "monitor.sh", "validate-monitor.sh", "SKILL.md"):
                shutil.copy2(ROOT / "hermes" / name, project_hermes / name)
            shutil.copytree(
                ROOT / "hermes" / "references",
                project_hermes / "references",
            )
            (project / ".env").write_text(
                "HERMES_EDITORIAL_CRON_JOB_ID=original\n", encoding="utf-8"
            )
            hermes_home = Path(directory) / "hermes-home"
            fake_bin = Path(directory) / "bin"
            fake_bin.mkdir()
            fake_hermes = fake_bin / "hermes"
            fake_hermes.write_text(
                """#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

home = Path(os.environ["HERMES_HOME"])
if os.environ.get("FAKE_HERMES_FAIL") == "1":
    raise SystemExit(42)
jobs_file = home / "cron" / "jobs.json"
jobs_file.parent.mkdir(parents=True, exist_ok=True)
data = json.loads(jobs_file.read_text()) if jobs_file.exists() else {"jobs": []}
args = sys.argv[1:]
command = args[1] if len(args) > 1 else ""
name = args[args.index("--name") + 1] if "--name" in args else "UnicornioHater editorial pending"
jobs = data.setdefault("jobs", [])
if command == "create":
    jobs.append({"id": "fake-editorial", "name": name})
elif command == "edit":
    pass
elif command == "remove":
    jobs[:] = [job for job in jobs if job.get("id") != args[2]]
jobs_file.write_text(json.dumps(data), encoding="utf-8")
""",
                encoding="utf-8",
            )
            fake_hermes.chmod(0o755)
            env = {
                **os.environ,
                "HERMES_HOME": str(hermes_home),
                "PATH": f"{fake_bin}:{os.environ['PATH']}",
            }
            first = subprocess.run(
                ["bash", str(project_hermes / "cron-install.sh"), "every 2h"],
                cwd=project,
                env=env,
                capture_output=True,
                text=True,
            )
            second = subprocess.run(
                ["bash", str(project_hermes / "cron-install.sh"), "every 2h"],
                cwd=project,
                env=env,
                capture_output=True,
                text=True,
            )
            env_before_failure = (project / ".env").read_bytes()
            failed = subprocess.run(
                ["bash", str(project_hermes / "cron-install.sh"), "every 2h"],
                cwd=project,
                env={**env, "FAKE_HERMES_FAIL": "1"},
                capture_output=True,
                text=True,
            )
            monitor = hermes_home / "scripts" / "unicornio-editor-monitor.sh"
            jobs = json.loads(
                (hermes_home / "cron" / "jobs.json").read_text(encoding="utf-8")
            )["jobs"]
            monitor_exists = monitor.is_file()
            monitor_executable = os.access(monitor, os.X_OK)
            rendered = monitor.read_text(encoding="utf-8") if monitor_exists else ""
            job_count = len(jobs)
            env_after_failure = (project / ".env").read_bytes()

        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertNotEqual(failed.returncode, 0)
        self.assertTrue(monitor_exists)
        self.assertTrue(monitor_executable)
        self.assertNotIn("@PROJECT_ROOT@", rendered)
        self.assertIn(f'ROOT="{project}"', rendered)
        self.assertEqual(job_count, 1)
        self.assertEqual(env_after_failure, env_before_failure)
        for path, before in protected_before.items():
            self.assertEqual(
                path.read_bytes() if path.is_file() else None,
                before,
                f"operational file changed during isolated cron install: {path}",
            )

    def test_cron_installer_is_idempotent(self):
        # Nao duplica jobs: o install DEVE editar um job existente (em vez de
        # sempre criar) e remover duplicatas deixadas por installs antigos.
        script = ROOT / "hermes" / "cron-install.sh"
        content = script.read_text()
        self.assertIn("cron edit", content)          # atualiza em vez de duplicar
        self.assertIn("cron create", content)        # cria quando nao existe
        self.assertIn("cron remove", content)        # remove duplicados
        self.assertIn("jobs.json", content)          # le o estado real dos crons
        self.assertIn("MATCH_IDS", content)
        self.assertIn("HERMES_EDITORIAL_CRON_JOB_ID", content)
        self.assertIn("ID editorial registrado", content)

    def test_skill_assets_referenced_actually_exist(self):
        skill = (ROOT / "hermes" / "SKILL.md").read_text()
        # Referencias do skill devem existir no repo (senao o agente tenta ler
        # arquivos inexistentes e gasta chamadas).
        self.assertTrue((ROOT / "hermes" / "references" / "politica-imagens.md").is_file())
        self.assertTrue((ROOT / "hermes" / "references" / "editorial-texto.md").is_file())
        self.assertTrue((ROOT / "hermes" / "references" / "operacao.md").is_file())
        # Contrato dos comandos de economia de contexto (orcamento de sessao,
        # media-search-web compacto, draft --for-fix, telemetry --sessions).
        self.assertTrue((ROOT / "hermes" / "references" / "economia-contexto.md").is_file())
        self.assertIn("references/economia-contexto.md", skill)
        # O diagnostico referenciado pelo skill existe em scripts/.
        self.assertTrue((ROOT / "scripts" / "diagnostico.sh").is_file())
        self.assertIn("scripts/diagnostico.sh", skill)

    def test_skill_keeps_the_session_budget_rules(self):
        # O SKILL precisa lembrar o agente de que o TETO de posts tocados existe
        # (parar e parte do trabalho) e de que o checklist nunca e simplificado
        # para caber no orcamento.
        content = (ROOT / "hermes" / "SKILL.md").read_text()
        self.assertIn("EDITOR_MAX_POSTS_TOUCHED_PER_RUN", content)
        self.assertIn("session_budget_exhausted", content)
        self.assertIn("NUNCA simplifique o checklist", content)
        self.assertIn("telemetry --sessions", content)
        self.assertIn("content_not_required", content)
        self.assertIn("`lock_blocked` significa bloqueio individual", content)
        self.assertIn("continue com os demais cards elegíveis", content)
        self.assertIn("retry_after_seconds", content)
        self.assertIn("editorial-provider-backoff.json", content)

    def test_cost_guard_also_guards_context_volume(self):
        # Dolar nao percebe regressao de contexto: o guard tambem mede requests,
        # PROMPT tokens (input + cache_read + cache_write) e os bytes devolvidos
        # ao modelo.
        content = (ROOT / "hermes" / "cost_guard.py").read_text()
        self.assertIn("--limit-requests", content)
        self.assertIn("--limit-prompt-tokens", content)
        self.assertIn("--limit-input-tokens", content)  # alias deprecated
        self.assertIn("--limit-context-bytes", content)
        self.assertIn("prompt_tokens", content)
        monitor = (ROOT / "hermes" / "monitor.sh").read_text()
        self.assertIn("HERMES_EDITORIAL_WINDOW_CONTEXT_BYTES_LIMIT", monitor)
        self.assertIn("HERMES_EDITORIAL_WINDOW_PROMPT_TOKEN_LIMIT", monitor)

    def test_monitor_freezes_the_signature_when_the_budget_blocks(self):
        # O Hermes hasheia a saida: imprimir "BUDGET_EXHAUSTED {json}" no bloqueio
        # seria uma MUDANCA de hash e acordaria o LLM justamente no freio.
        content = (ROOT / "hermes" / "monitor.sh").read_text()
        self.assertIn("monitor_effective_output", content)
        self.assertIn("emitir_assinatura_congelada", content)
        self.assertIn("monitor-budget.log", content)
        self.assertIn("budget_epoch", content)
        self.assertIn("monitor-budget-state", content)
        self.assertNotIn("BUDGET_EXHAUSTED ", content)

    def test_env_example_documents_the_new_windows(self):
        content = (ROOT / ".env.example").read_text()
        self.assertIn("HERMES_EDITORIAL_WINDOW_PROMPT_TOKEN_LIMIT", content)
        self.assertIn("EDITOR_AUTO_SCORE_MARGIN", content)
        self.assertIn(
            "EDITOR_MEDIA_SEARCH_PROVIDERS=duckduckgo,bing,yandex,google", content
        )
        self.assertIn("EDITOR_MEDIA_SEARCH_REQUIRED_PROVIDERS=bing,yandex", content)
        self.assertNotIn("EDITOR_GOOGLE_BROWSER_ENABLED", content)

    def test_monitor_template_is_valid_shell(self):
        script = ROOT / "hermes" / "monitor.sh"
        result = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        content = script.read_text()
        self.assertIn("@PROJECT_ROOT@", content)
        # O monitor precisa refletir somente a fila. Um timestamp/tick muda o
        # hash em todo polling e acorda o LLM sem que exista trabalho novo.
        self.assertNotIn("tick=", content)
        self.assertNotIn("date +%s", content)
        self.assertIn("cost_guard.py", content)

    def test_monitor_resolves_stale_budget_job_id_from_hermes_catalog(self):
        template = (ROOT / "hermes" / "monitor.sh").read_text()
        actual_id = "66126ac17de0"

        def run_with_catalog(catalog, configured="fake-editorial"):
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory) / "project"
                hermes_home = Path(directory) / "hermes"
                root.mkdir()
                (root / "work").mkdir()
                (root / ".env").write_text(
                    "HERMES_EDITORIAL_CRON_JOB_ID=" + configured + "\n"
                    "HERMES_EDITORIAL_WINDOW_REQUEST_LIMIT=1\n",
                    encoding="utf-8",
                )
                (hermes_home / "cron").mkdir(parents=True)
                jobs_file = hermes_home / "cron" / "jobs.json"
                if catalog is not None:
                    jobs_file.write_text(catalog, encoding="utf-8")
                venv_bin = root / ".venv" / "bin"
                venv_bin.mkdir(parents=True)
                call_log = Path(directory) / "cost-guard-args.json"
                python_wrapper = venv_bin / "python"
                python_wrapper.write_text(
                    "#!/usr/bin/env python3\n"
                    "import json, os, subprocess, sys\n"
                    "if sys.argv[1:2] == ['-']:\n"
                    f"    raise SystemExit(subprocess.call([{sys.executable!r}, *sys.argv[1:]]))\n"
                    "if sys.argv[1:2] and sys.argv[1].endswith('cost_guard.py'):\n"
                    "    with open(os.environ['CALL_LOG'], 'w', encoding='utf-8') as handle:\n"
                    "        json.dump(sys.argv[1:], handle)\n"
                    "    print(json.dumps({'decision': 'allow'}))\n"
                    "    raise SystemExit(0)\n"
                    "raise SystemExit(0)\n",
                    encoding="utf-8",
                )
                python_wrapper.chmod(0o755)
                editor = venv_bin / "unicornio-editor"
                editor.write_text("#!/bin/sh\nprintf '0\\n'\n", encoding="utf-8")
                editor.chmod(0o755)
                monitor = root / "monitor.sh"
                monitor.write_text(
                    template.replace("@PROJECT_ROOT@", str(root)), encoding="utf-8"
                )
                monitor.chmod(0o755)
                result = subprocess.run(
                    ["bash", str(monitor)],
                    env={
                        **os.environ,
                        "HOME": directory,
                        "HERMES_HOME": str(hermes_home),
                        "CALL_LOG": str(call_log),
                    },
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                args = json.loads(call_log.read_text(encoding="utf-8"))
                return args[args.index("--job-id") + 1]

        one_job = json.dumps({"jobs": [{"id": actual_id, "name": "UnicornioHater editorial pending"}]})
        duplicate_jobs = json.dumps({"jobs": [
            {"id": actual_id, "name": "UnicornioHater editorial pending"},
            {"id": "other-editorial", "name": "UnicornioHater editorial pending"},
        ]})
        self.assertEqual(run_with_catalog(one_job), actual_id)
        self.assertEqual(run_with_catalog(one_job, configured=actual_id), actual_id)
        self.assertEqual(run_with_catalog(duplicate_jobs), "")
        self.assertEqual(run_with_catalog(json.dumps({"jobs": []})), "")
        self.assertEqual(run_with_catalog("not-json"), "")
        self.assertEqual(run_with_catalog(None), "")

    def test_cost_guard_is_valid_python(self):
        script = ROOT / "hermes" / "cost_guard.py"
        result = subprocess.run(["python3", "-m", "py_compile", str(script)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
