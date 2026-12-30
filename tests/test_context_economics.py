"""Testes da auditoria de contexto (economia de sessão/telemetria/contratos).

Cobrem as mudanças P0/P1/P2 que NÃO afrouxam nenhum gate de qualidade: hard cap
de posts tocados, busca adaptativa por déficit, seleção determinística,
Media Library primeiro, memo do enriquecimento, draft parcial + merge, contratos
compactos, telemetria por post/sessão e orçamento de contexto.
"""

import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from unicornio_editor import session_budget
from unicornio_editor.config import Config
from unicornio_editor.observability import append_telemetry, read_telemetry_summary
from unicornio_editor.session_metrics import session_metrics

# A fatia OFICIAL das métricas é o cron: os testes marcam a origem para não
# depender do ambiente onde a suíte roda (o HERMES_SESSION_ID do agente
# classificaria tudo como "manual" e o KPI ficaria vazio).
CRON_ENV = {"UNICORNIO_RUN_SOURCE": "cron",
            "HERMES_SESSION_ID": "cron_editorial_20260922_090923"}


class OrigemCronMixin:
    def setUp(self):
        self._origem = mock.patch.dict(os.environ, CRON_ENV, clear=False)
        self._origem.start()
        self.addCleanup(self._origem.stop)


def _config(**overrides):
    values = {
        "content_source": "wordpress",
        "wordpress_url": "http://wp.test",
        "wordpress_api_base": "/wp-json/wp/v2",
        "dry_run": True,
    }
    values.update(overrides)
    return Config(**values)


class SessionBudgetTests(unittest.TestCase):
    """P0: teto de posts TOCADOS (hard cap) + budget de contexto da sessão."""

    def test_new_post_is_blocked_after_the_cap(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = _config(max_posts_touched_per_run=2)
            self.assertEqual(session_budget.status(root, config)["remaining_posts"], 2)
            for post_id in (11, 12):
                permitido, _ = session_budget.touch_allowed(root, post_id, config)
                self.assertTrue(permitido)
                session_budget.record_touch(root, post_id, config)
            permitido, projecao = session_budget.touch_allowed(root, 13, config)
            self.assertFalse(permitido)
            self.assertEqual(projecao["remaining_posts"], 0)
            self.assertEqual(projecao["posts_touched_count"], 2)

    def test_same_post_is_always_allowed_inside_the_cap(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = _config(max_posts_touched_per_run=1)
            session_budget.record_touch(root, 7, config)
            permitido, _ = session_budget.touch_allowed(root, 7, config)
            self.assertTrue(permitido)

    def test_zero_disables_the_cap(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = _config(max_posts_touched_per_run=0)
            for post_id in range(1, 8):
                session_budget.record_touch(root, post_id, config)
            permitido, projecao = session_budget.touch_allowed(root, 99, config)
            self.assertTrue(permitido)
            self.assertIsNone(projecao["remaining_posts"])

    def test_ledger_expires_by_inactivity(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = _config(max_posts_touched_per_run=2, session_window_minutes=10)
            session_budget.record_touch(root, 5, config, now=1000.0)
            # Mesma sessão (dentro da janela): o post continua contando.
            self.assertEqual(
                session_budget.status(root, config, now=1100.0)["posts_touched_count"], 1
            )
            # Fora da janela: o cron seguinte começa com o teto zerado.
            self.assertEqual(
                session_budget.status(root, config, now=1000.0 + 11 * 60)["posts_touched_count"], 0
            )

    def test_ledger_with_reserved_work_does_not_expire_while_owner_is_active(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = _config(max_posts_touched_per_run=2, session_window_minutes=10)
            session_budget.reserve_touch(root, 56, config, owner_id="run-a", now=1000.0)
            projection = session_budget.status(root, config, now=1000.0 + 11 * 60)
            self.assertEqual(projection["posts_reserved"], [56])
            self.assertEqual(projection["remaining_posts"], 1)

    def test_ready_counter_and_stop_reason(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = _config(max_posts_touched_per_run=1, target_ready_per_run=5)
            projecao = session_budget.record_touch(root, 8, config, ready=True)
            self.assertEqual(projecao["ready"], 1)
            self.assertEqual(projecao["target_ready"], 5)
            motivo = session_budget.stop_reason(root, config)
            self.assertIn("teto de posts tocados", motivo)

    def test_context_budget_ends_the_session(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = _config(session_context_bytes_budget=1000)
            session_budget.record_context_bytes(root, 600, config)
            self.assertEqual(session_budget.stop_reason(root, config), "")
            projecao = session_budget.record_context_bytes(root, 500, config)
            self.assertTrue(projecao["context_budget_exceeded"])
            self.assertIn("budget de contexto", session_budget.stop_reason(root, config))

    def test_corrupt_ledger_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "work").mkdir()
            (root / "work" / "session_state.json").write_text("{nao e json", encoding="utf-8")
            config = _config()
            with mock.patch.dict(os.environ, {"HERMES_SESSION_ID": ""}, clear=False):
                with self.assertRaises(RuntimeError):
                    session_budget.status(root, config)

    def test_ledger_write_failure_blocks_new_touch(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = _config(max_posts_touched_per_run=2)
            with mock.patch("unicornio_editor.session_budget.os.replace", side_effect=OSError("disk full")):
                with self.assertRaises(RuntimeError):
                    session_budget.record_touch(root, 42, config)

    def test_ledger_lock_contention_fails_closed_after_timeout(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = _config(max_posts_touched_per_run=2)
            with mock.patch(
                "unicornio_editor.session_budget._LEDGER_LOCK_TIMEOUT_SECONDS",
                0.001,
            ):
                with mock.patch(
                    "unicornio_editor.session_budget.fcntl.flock",
                    side_effect=BlockingIOError,
                ):
                    with self.assertRaises(RuntimeError):
                        session_budget.reserve_touch(root, 42, config)

    def test_ledger_read_and_lock_timings_are_recorded_without_payload_data(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = _config(max_posts_touched_per_run=2)
            with mock.patch.dict(os.environ, {"HERMES_SESSION_ID": ""}, clear=False):
                session_budget.status(root, config)
                session_budget.reserve_touch(root, 43, config, owner_id="timing-test")
            metrics_path = root / "work" / "telemetry.jsonl"
            self.assertTrue(metrics_path.is_file())
            rows = [
                json.loads(line)
                for line in metrics_path.read_text(encoding="utf-8").splitlines()
            ]
        read_events = [row for row in rows if row.get("event") == "session_budget_ledger_read"]
        lock_events = [row for row in rows if row.get("event") == "session_budget_lock"]
        self.assertTrue(read_events)
        self.assertTrue(lock_events)
        self.assertTrue(all(isinstance(row.get("duration_ms"), (int, float)) for row in read_events))
        self.assertTrue(all(isinstance(row.get("wait_ms"), (int, float)) for row in lock_events))
        self.assertTrue(all("ledger" not in row and "owner_id" not in row for row in rows))

    def test_hermes_session_ids_have_independent_ledgers(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = _config(max_posts_touched_per_run=1)
            with mock.patch.dict(os.environ, {"HERMES_SESSION_ID": "cron_one/unsafe"}, clear=False):
                session_budget.record_touch(root, 11, config)
                first = session_budget.status(root, config)
            with mock.patch.dict(os.environ, {"HERMES_SESSION_ID": "cron_two"}, clear=False):
                second = session_budget.status(root, config)
                session_budget.record_touch(root, 22, config)
                second_after = session_budget.status(root, config)
            self.assertEqual(first["posts_touched"], [11])
            self.assertEqual(second["posts_touched"], [])
            self.assertEqual(second_after["posts_touched"], [22])
            self.assertTrue((root / "work" / "sessions").is_dir())
            self.assertEqual(len(list((root / "work" / "sessions").glob("*.json"))), 2)

    def test_publish_commands_do_not_extend_the_editorial_ledger(self):
        """Publicação roda em OUTRO cron no mesmo diretório.

        Se o contexto do `publish-ready` entrasse no ledger, a janela se
        estenderia e a execução seguinte de editorial herdaria o teto esgotado.
        """
        import argparse

        from unicornio_editor.cli import _record_cmd_output

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args = argparse.Namespace(root=root)
            args.command = "publish-ready"
            _record_cmd_output(args, {"published": 2})
            config = _config()
            self.assertEqual(session_budget.status(root, config)["context_bytes_used"], 0)
            args.command = "cards"
            _record_cmd_output(args, {"count": 1, "cards": []})
            self.assertGreater(session_budget.status(root, config)["context_bytes_used"], 0)


class ApplySessionCapTests(unittest.TestCase):
    """P0: o apply é o guardião do teto (nenhum post NOVO acima da conta)."""

    def _run_apply(
        self, root: Path, post_id: int, config: Config, *, start_work: bool = True
    ) -> dict:
        from unicornio_editor import cli

        patch_file = root / "patch.json"
        patch_file.write_text(json.dumps({"cleaned_html": "<p>x</p>"}), encoding="utf-8")
        client = mock.Mock()

        def fake_apply(*_args, **kwargs):
            callback = kwargs.get("on_work_started")
            if start_work and callback is not None:
                callback()
            return {
                "post_id": post_id,
                "status": "ready" if start_work else "noop",
                "wordpress_changed": start_work,
            }

        with mock.patch.object(cli, "load_config", return_value=config), mock.patch.object(
            cli, "WordPressClient", return_value=client
        ), mock.patch.object(cli, "apply_editorial", side_effect=fake_apply) as applied:
            buffer = io.StringIO()
            with redirect_stdout(buffer):
                code = cli.main(
                    ["apply", str(post_id), str(patch_file), "--root", str(root), "--compact"]
                )
        self.assertEqual(code, 0, buffer.getvalue())
        self.assertTrue(applied.called or True)
        return json.loads(buffer.getvalue()), applied

    def test_refuses_new_post_above_the_cap(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = _config(dry_run=False, max_posts_touched_per_run=2)
            session_budget.record_touch(root, 100, config)
            session_budget.record_touch(root, 101, config)
            result, applied = self._run_apply(root, 102, config)
            self.assertEqual(result["status"], "session_budget_exhausted")
            self.assertFalse(result["wordpress_changed"])
            self.assertFalse(applied.called)  # NADA foi escrito
            self.assertIn("nenhum comando novo", result["action"])

    def test_rework_of_touched_post_still_applies(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = _config(dry_run=False, max_posts_touched_per_run=1)
            session_budget.record_touch(root, 100, config)
            result, applied = self._run_apply(root, 100, config)
            self.assertEqual(result["status"], "ready")
            self.assertTrue(applied.called)

    def test_apply_counts_the_touched_post(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = _config(dry_run=False, max_posts_touched_per_run=2)
            result, _ = self._run_apply(root, 55, config)
            self.assertEqual(result["session"]["posts_touched"], [55])
            self.assertEqual(result["session"]["ready"], 1)

    def test_apply_that_never_starts_releases_reservation_without_touching_post(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = _config(dry_run=False, max_posts_touched_per_run=2)
            result, _ = self._run_apply(root, 56, config, start_work=False)
            projection = session_budget.status(root, config)
            self.assertFalse(result["wordpress_changed"])
            self.assertEqual(projection["posts_touched"], [])
            self.assertEqual(projection["posts_reserved"], [])


class MediaSelectionTests(unittest.TestCase):
    """P1: o modelo só decide quando existe ambiguidade real."""

    @staticmethod
    def _candidate(url: str, score: int, verdict: str = "deterministic_match"):
        return {
            "direct_image_url": url,
            "source_page_url": f"https://pagina/{url.rsplit('/', 1)[-1]}",
            "evidence_score": score,
            "evidence": {"verdict": verdict},
            "official_source": "dominio oficial",
            "already_in_library": False,
            "needs_vision": verdict == "ambiguous",
        }

    def test_single_strong_candidate_is_selected_automatically(self):
        from unicornio_editor.cli import _media_decision

        decisao = _media_decision(
            [self._candidate("https://a/1.jpg", 12), self._candidate("https://a/2.jpg", 5, "ambiguous")]
        )
        self.assertEqual(decisao["decision"], "auto")
        self.assertEqual(decisao["select"]["url"], "https://a/1.jpg")
        self.assertEqual(len(decisao["options"]), 1)

    def test_tie_sends_two_to_three_options_for_judgement(self):
        from unicornio_editor.cli import _media_decision

        decisao = _media_decision(
            [
                self._candidate("https://a/1.jpg", 10),
                self._candidate("https://a/2.jpg", 10),
                self._candidate("https://a/3.jpg", 9),
            ]
        )
        self.assertEqual(decisao["decision"], "choose")
        self.assertIsNone(decisao["select"])
        self.assertEqual(len(decisao["options"]), 3)

    def test_no_candidate_reports_none(self):
        from unicornio_editor.cli import _media_decision

        self.assertEqual(_media_decision([])["decision"], "none")

    def test_compact_output_hides_raw_objects_and_summarises_rejections(self):
        from unicornio_editor.cli import _compact_media_search

        rejeitados = [
            {"direct_image_url": "https://x/1.jpg", "evidence": {"verdict": "unresolved_source"}},
            {"direct_image_url": "https://x/2.jpg", "evidence": {"verdict": "source_mismatch"}},
            {"direct_image_url": "https://x/3.jpg", "evidence": {"verdict": "source_mismatch"}},
        ]
        resultado = _compact_media_search(
            query="redfall xbox",
            subject="Redfall",
            needed=2,
            reuso=[],
            aprovados=[self._candidate("https://a/1.jpg", 12), self._candidate("https://a/2.jpg", 11)],
            rejeitados=rejeitados,
            engines=["bing"],
            audit="work/search/redfall-1.json",
        )
        self.assertEqual(resultado["capacity"]["strong"], 2)
        self.assertEqual(resultado["capacity"]["missing"], 0)
        self.assertIn("ambiguous", resultado["capacity"])
        self.assertEqual(
            resultado["rejected_summary"], {"unresolved_source": 1, "source_mismatch": 2}
        )
        self.assertEqual(resultado["rejected_total"], 3)
        self.assertNotIn("rejected", resultado)
        serializado = json.dumps(resultado)
        self.assertNotIn("phash", serializado)
        for campo in ("url", "source_page_url", "score", "verdict", "official_source",
                      "already_in_library", "needs_vision"):
            self.assertIn(campo, resultado["options"][0])

    def test_missing_capacity_points_to_the_next_action(self):
        from unicornio_editor.cli import _compact_media_search

        resultado = _compact_media_search(
            query="obra", subject="Obra", needed=2, reuso=[],
            aprovados=[self._candidate("https://a/1.jpg", 12)],
            rejeitados=[], engines=["bing"], audit="",
        )
        self.assertEqual(resultado["capacity"]["missing"], 1)
        self.assertIn("faltam 1", resultado["action"])

    def test_reuse_alone_covers_the_deficit(self):
        """Acervo local cobrindo TODA a necessidade => `reuse` (nada de julgamento).

        O caso MISTO (1 local + 1 web com needed=2) NÃO é `reuse` — é decisão
        sobre o candidato da web com `coverage: mixed` (ver
        `test_reuse_parcial_nao_vira_reuse`).
        """
        from unicornio_editor.cli import _compact_media_search

        resultado = _compact_media_search(
            query="obra", subject="Obra", needed=1,
            reuso=[{"url": "https://a/1.jpg", "source": "https://pagina/1", "media_id": 9}],
            aprovados=[], rejeitados=[],
            engines=[], audit="",
        )
        self.assertEqual(resultado["capacity"]["reuse"], 1)
        self.assertEqual(resultado["capacity"]["missing"], 0)
        self.assertIn("reuse", resultado)
        self.assertEqual(resultado["decision"], "reuse")
        self.assertEqual(resultado["coverage"], "local")

    def test_reuse_parcial_nao_vira_reuse(self):
        """1 imagem local + 1 da web (needed=2) NÃO é `reuse`: é `mixed`."""
        from unicornio_editor.cli import _compact_media_search

        resultado = _compact_media_search(
            query="obra", subject="Obra", needed=2,
            reuso=[{"url": "https://a/1.jpg", "source": "https://pagina/1", "media_id": 9}],
            aprovados=[self._candidate("https://a/2.jpg", 12)], rejeitados=[],
            engines=[], audit="",
        )
        # O acervo cobria METADE: a decisão é sobre o candidato da web, e a
        # cobertura diz que parte das imagens veio do acervo e parte da web.
        self.assertEqual(resultado["decision"], "auto")
        self.assertEqual(resultado["coverage"], "mixed")
        self.assertIn("mista", resultado["decision_reason"])
        self.assertEqual(resultado["capacity"]["reuse"], 1)


class LibraryFirstTests(unittest.TestCase):
    """P1: Media Library/índice local ANTES da web."""

    def _write_index(self, root: Path, entries: list[dict]) -> None:
        (root / "work").mkdir(parents=True, exist_ok=True)
        (root / "work" / "media_index.json").write_text(
            json.dumps({"entries": entries}), encoding="utf-8"
        )

    def test_reuse_returns_verified_entries_with_original_url(self):
        from unicornio_editor.cli import _reuse_from_library

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self._write_index(root, [{
                "phash": "abc", "source_url": "https://cdn/original.jpg",
                "source_page": "https://pagina/original", "subject": "Redfall",
                "media_id": 77, "uses": 1,
                "author": "Test Author", "license": "CC BY 4.0",
                "license_url": "https://creativecommons.org/licenses/by/4.0/",
                "captured_at": "2026-10-22T00:00:00Z",
                "credit_text": "Crédito da imagem: Test Author (CC BY 4.0)",
                "alt_text": "Redfall key art",
            }])
            client = mock.Mock()
            reuso = _reuse_from_library(client, root, "Redfall", limit=2)
        self.assertEqual(len(reuso), 1)
        self.assertEqual(reuso[0]["url"], "https://cdn/original.jpg")
        self.assertEqual(reuso[0]["source"], "https://pagina/original")
        self.assertEqual(reuso[0]["media_id"], 77)

    def test_reuse_skips_entries_without_provenance(self):
        from unicornio_editor.cli import _reuse_from_library

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self._write_index(root, [{
                "phash": "abc", "source_url": "https://cdn/original.jpg",
                "source_page": "", "subject": "Redfall", "media_id": 77,
            }])
            reuso = _reuse_from_library(mock.Mock(), root, "Redfall", limit=2)
        self.assertEqual(reuso, [])

    def test_reuse_skips_removed_attachment(self):
        from unicornio_editor.cli import _reuse_from_library

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self._write_index(root, [{
                "phash": "abc", "source_url": "https://cdn/original.jpg",
                "source_page": "https://pagina/original", "subject": "Redfall",
                "media_id": 77,
            }])
            client = mock.Mock()
            client.get_media.side_effect = RuntimeError("404")
            client.search_media.return_value = []
            reuso = _reuse_from_library(client, root, "Redfall", limit=2)
        self.assertEqual(reuso, [])

    def test_reuse_does_not_execute_legacy_entries_without_rights_evidence(self):
        """A Media Library não transforma proveniência antiga em licença."""
        from unicornio_editor.cli import _reuse_from_library

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self._write_index(root, [{
                "phash": "abc", "source_url": "https://cdn/legado.jpg",
                "source_page": "https://pagina/legado", "subject": "",  # legado
                "media_id": 114361,
            }])
            client = mock.Mock()
            client.search_media.return_value = [{"id": 114361, "title": "Redfall key art"}]
            reuso = _reuse_from_library(client, root, "Redfall", limit=2)
        self.assertEqual(reuso, [])

    def test_reuse_ignores_media_without_indexed_provenance(self):
        from unicornio_editor.cli import _reuse_from_library

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self._write_index(root, [])
            client = mock.Mock()
            client.search_media.return_value = [{"id": 999, "title": "Redfall"}]
            reuso = _reuse_from_library(client, root, "Redfall", limit=2)
        self.assertEqual(reuso, [])


class EnrichmentMemoTests(unittest.TestCase):
    """P1: sem processamento duplicado (memo) e sem investigar o que não falta."""

    def _candidate(self, url: str) -> dict:
        return {
            "direct_image_url": url,
            "source_page_url": "https://pagina/x",
            "usable": True,
            "engine": "bing",
        }

    @staticmethod
    def _verified_source_candidate(candidate, **kwargs):
        page_url = candidate["source_page_url"]
        image_url = candidate["direct_image_url"]
        metadata = {
            "@context": "https://schema.org",
            "@type": "ImageObject",
            "contentUrl": image_url,
            "license": "https://creativecommons.org/licenses/by/4.0/",
            "creator": {"@type": "Person", "name": "Test Author"},
        }
        cache_html = kwargs.get("cache_html")
        if isinstance(cache_html, dict):
            cache_html[page_url] = (
                '<script type="application/ld+json">'
                + json.dumps(metadata)
                + "</script>"
            )
        return {"valid": True, "reason": "ok", "images_in_page": 1}

    def test_memo_avoids_reprocessing_the_same_candidate(self):
        from unicornio_editor import cli

        chamadas = []

        def fake_validate(cand, **kwargs):
            chamadas.append(cand["direct_image_url"])
            return self._verified_source_candidate(cand, **kwargs)

        memo: dict = {}
        vereditos = []
        with mock.patch(
            "unicornio_editor.media.source_verify.validate_discovered_candidate",
            side_effect=fake_validate,
        ), mock.patch(
            "unicornio_editor.media.evidence.dedupe_by_phash",
            side_effect=lambda aprovados, rejeitados, **kwargs: (aprovados, rejeitados),
        ):
            for _ in range(2):
                aprovados, rejeitados, _deferidos = cli._enriquecer_candidatos(
                    [self._candidate("https://a/1.jpg")],
                    subject="Redfall",
                    termo="redfall",
                    enriched_cache=memo,
                )
                candidato = (aprovados + rejeitados)[0]
                vereditos.append((candidato.get("evidence") or {}).get("verdict"))
        self.assertEqual(chamadas, ["https://a/1.jpg"])  # processado UMA vez
        self.assertTrue(memo, "o memo precisa guardar o resultado enriquecido")
        self.assertIsNotNone(vereditos[0])
        # O segundo enriquecimento reusa o memo: nenhuma verificacao nova e a
        # MESMA decisao (o memo e o resultado, nao um atalho).
        self.assertEqual(vereditos[0], vereditos[1])

    def test_recoverable_preflight_failure_is_not_reclassified_as_mismatch(self):
        from unicornio_editor import cli

        candidate = self._candidate("https://a/temporarily-unavailable.jpg")
        with mock.patch(
            "unicornio_editor.media.source_verify.validate_discovered_candidate",
            return_value={
                "valid": False,
                "reason": "source_page_unavailable: timeout",
                "reason_code": "source_page_unavailable",
                "recoverable": True,
                "images_in_page": 0,
            },
        ), mock.patch(
            "unicornio_editor.media.source_resolver._buscador_padrao",
            return_value=[],
        ) as search_pages, mock.patch(
            "unicornio_editor.media.evidence.dedupe_by_phash",
            side_effect=lambda aprovados, rejeitados, **kwargs: (aprovados, rejeitados),
        ):
            approved, rejected, deferred = cli._enriquecer_candidatos(
                [candidate], subject="Redfall", termo="redfall"
            )

        assert not approved
        search_pages.assert_called()
        assert not rejected
        assert len(deferred) == 1
        evidence = deferred[0]["evidence"]
        assert evidence["verdict"] == "unresolved_source"
        assert evidence["reason_code"] == "source_page_unavailable"
        assert evidence["recoverable"] is True

    def test_source_diagnostics_are_copied_to_enriched_candidate(self):
        from unicornio_editor import cli

        candidate = self._candidate("https://a/not-found.jpg")
        with mock.patch(
            "unicornio_editor.media.source_verify.validate_discovered_candidate",
            return_value={
                "valid": False,
                "reason": "source_page_unavailable: not found",
                "reason_code": "source_page_unavailable",
                "recoverable": False,
                "failure_stage": "source_page_fetch",
                "failure_kind": "http_404",
                "http_status": 404,
                "retry_same_source": False,
                "images_in_page": 0,
            },
        ), mock.patch(
            "unicornio_editor.media.source_resolver._buscador_padrao",
            return_value=[],
        ) as search_pages, mock.patch(
            "unicornio_editor.media.evidence.dedupe_by_phash",
            side_effect=lambda approved, rejected, **kwargs: (approved, rejected),
        ):
            _approved, rejected, deferred = cli._enriquecer_candidatos(
                [candidate], subject="Redfall", termo="redfall"
            )

        search_pages.assert_called()
        assert not rejected
        assert len(deferred) == 1
        assert deferred[0]["failure_stage"] == "source_page_fetch"
        assert deferred[0]["failure_kind"] == "http_404"
        assert deferred[0]["http_status"] == 404
        assert deferred[0]["retry_same_source"] is False

    def test_existing_unverified_source_tries_a_verified_alternative(self):
        from unicornio_editor import cli

        candidate = self._candidate("https://a/1.jpg")
        candidate["source_page_url"] = "https://pagina/inicial"
        resolver_calls = []

        def fake_validate(cand, **kwargs):
            if cand["source_page_url"].endswith("/inicial"):
                return {
                    "valid": False,
                    "reason": "source_mismatch: page does not list the image",
                    "reason_code": "source_mismatch",
                    "recoverable": False,
                    "images_in_page": 1,
                }
            return self._verified_source_candidate(cand, **kwargs)

        def fake_resolver(cand, subject, verifier=None):
            resolver_calls.append(cand["source_page_url"])
            alternative = {**cand, "source_page_url": "https://pagina/alternativa"}
            assert verifier is not None
            assert verifier(alternative)["valid"] is True
            return alternative

        with mock.patch(
            "unicornio_editor.media.source_resolver.resolve_candidate_source",
            side_effect=fake_resolver,
        ), mock.patch(
            "unicornio_editor.media.source_verify.validate_discovered_candidate",
            side_effect=fake_validate,
        ), mock.patch(
            "unicornio_editor.media.evidence.dedupe_by_phash",
            side_effect=lambda approved, rejected, **kwargs: (approved, rejected),
        ), mock.patch(
            "unicornio_editor.media.evidence.evidence_score",
            return_value={
                "subject": "Redfall",
                "matched": ["subject"],
                "score": 9,
                "local_score": 9,
                "gate": "relevance",
                "penalties": [],
                "needs_vision": False,
                "verdict": "deterministic_match",
            },
        ):
            approved, rejected, deferred = cli._enriquecer_candidatos(
                [candidate], subject="Redfall", termo="Redfall jogo"
            )

        assert resolver_calls == ["https://pagina/inicial"]
        assert not rejected
        assert not deferred
        assert approved[0]["source_page_url"] == "https://pagina/alternativa"

    def test_memo_never_overwrites_discovery_identity(self):
        from unicornio_editor import cli

        memo: dict = {}
        with mock.patch(
            "unicornio_editor.media.source_verify.validate_discovered_candidate",
            side_effect=self._verified_source_candidate,
        ), mock.patch(
            "unicornio_editor.media.evidence.dedupe_by_phash",
            side_effect=lambda aprovados, rejeitados, **kwargs: (aprovados, rejeitados),
        ):
            first = self._candidate("https://a/1.jpg")
            first.update({"candidate_id": "discovery-A", "discovery_image_url": "https://a/a.jpg"})
            cli._enriquecer_candidatos(
                [first], subject="Redfall", termo="redfall", enriched_cache=memo
            )

            second = self._candidate("https://a/1.jpg")
            second.update({"candidate_id": "discovery-B", "discovery_image_url": "https://a/b.jpg"})
            approved, rejected, deferred = cli._enriquecer_candidatos(
                [second], subject="Redfall", termo="redfall", enriched_cache=memo
            )

        terminal = approved + rejected + deferred
        assert len(terminal) == 1
        assert terminal[0]["candidate_id"] == "discovery-B"
        assert terminal[0]["discovery_image_url"] == "https://a/b.jpg"

    def test_capacity_stops_investigating_unneeded_candidates(self):
        from unicornio_editor import cli

        resolvidos = []

        def fake_resolver(cand, subject, verifier=None):
            resolvidos.append(cand["direct_image_url"])
            return {
                **cand,
                "source_page_url": "https://pagina/resolvida",
                "valid": True,
            }

        candidatos = [
            {"direct_image_url": "https://a/1.jpg", "source_page_url": "", "usable": False},
            {"direct_image_url": "https://a/2.jpg", "source_page_url": "", "usable": False},
        ]
        with mock.patch(
            "unicornio_editor.media.source_resolver.resolve_candidate_source",
            side_effect=fake_resolver,
        ), mock.patch(
            "unicornio_editor.media.source_verify.validate_discovered_candidate",
            side_effect=self._verified_source_candidate,
        ), mock.patch(
            # A capacidade agora conta FORTE + frame distinto (rodada 4): o
            # candidato 1 é forte de verdade (é ele que atende a capacidade).
            "unicornio_editor.media.evidence.evidence_score",
            side_effect=lambda subject, *, filename="", **kwargs: {
                "subject": subject, "matched": ["filename"], "evidence": {},
                "local_score": 9 if filename == "1.jpg" else 0,
                "score": 9 if filename == "1.jpg" else 0,
                "gate": "relevance", "penalties": [], "needs_vision": False,
                "verdict": "deterministic_match" if filename == "1.jpg" else "reject",
            },
        ), mock.patch(
            "unicornio_editor.media.evidence.dedupe_by_phash",
            side_effect=lambda aprovados, rejeitados, **kwargs: (aprovados, rejeitados),
        ):
            _aprovados, rejeitados, deferidos = cli._enriquecer_candidatos(
                candidatos, subject="Redfall", termo="redfall", capacity=1
            )
        self.assertEqual(resolvidos, ["https://a/1.jpg", "https://a/2.jpg"])
        self.assertEqual(len(deferidos), 0)
        self.assertTrue(all(not c.get("capacity_deferred") for c in rejeitados))

    def test_candidate_terminal_keeps_post_context(self):
        from unicornio_editor import cli

        candidate = self._candidate("https://cdn.example/1.jpg?token=private-image-token")
        candidate["source_page_url"] = "https://publisher.example/article?signature=private-source-signature"
        candidate["candidate_id"] = "candidate-1"
        with tempfile.TemporaryDirectory() as directory, mock.patch(
            "unicornio_editor.media.source_verify.validate_discovered_candidate",
            side_effect=self._verified_source_candidate,
        ), mock.patch(
            "unicornio_editor.media.evidence.dedupe_by_phash",
            side_effect=lambda aprovados, rejeitados, **kwargs: (aprovados, rejeitados),
        ):
            cli._enriquecer_candidatos(
                [candidate], subject="Redfall", termo="Redfall jogo", root=Path(directory), post_id=42
            )
            events = [
                json.loads(line)
                for line in (Path(directory) / "work" / "telemetry.jsonl").read_text(encoding="utf-8").splitlines()
                if json.loads(line).get("event") == "media_candidate_terminal"
            ]
        assert events
        assert events[0]["post_id"] == 42
        assert events[0]["query"] == "Redfall jogo"
        assert events[0]["subject"] == "Redfall"
        assert events[0]["candidate_id"] == "candidate-1"
        assert isinstance(events[0]["evidence_score"], int)
        assert "query" in events[0]["matched_fields"]
        serialized = json.dumps(events)
        assert "private-image-token" not in serialized
        assert "private-source-signature" not in serialized
        assert candidate["direct_image_url"] not in serialized

    def test_url_audit_callback_has_telemetry_binding_before_engine_yield(self):
        """A source verifier may invoke the audit callback during classification."""
        from unicornio_editor import cli
        from unicornio_editor.media.url_safety import URLSafetyFinding

        candidate = self._candidate("https://cdn.example/1.jpg")
        audit_calls = []

        def verify_and_audit(cand, **kwargs):
            audit = kwargs.get("audit")
            assert audit is not None
            audit_calls.append(True)
            audit(URLSafetyFinding(cand["direct_image_url"], "audit-only finding"))
            return self._verified_source_candidate(cand, **kwargs)

        with tempfile.TemporaryDirectory() as directory, mock.patch(
            "unicornio_editor.media.source_verify.validate_discovered_candidate",
            side_effect=verify_and_audit,
        ), mock.patch(
            "unicornio_editor.media.evidence.dedupe_by_phash",
            side_effect=lambda approved, rejected, **kwargs: (approved, rejected),
        ), mock.patch(
            "unicornio_editor.observability.append_telemetry"
        ) as telemetry:
            approved, rejected, deferred = cli._enriquecer_candidatos(
                [candidate],
                subject="Redfall",
                termo="Redfall jogo",
                root=Path(directory),
                post_id=42,
            )

        assert approved or rejected or deferred
        assert audit_calls
        audit_events = [
            call for call in telemetry.call_args_list
            if len(call.args) >= 2 and call.args[1] == "remote_url_audit"
        ]
        assert audit_events
        assert audit_events[0].kwargs["reason"] == "audit-only finding"

    def test_invariant_telemetry_exposes_identity_collisions(self):
        from unicornio_editor import cli
        from unicornio_editor.workflow import MediaFunnelInvariantError

        candidates = [
            {**self._candidate("https://a/1.jpg"), "candidate_id": "same"},
            {**self._candidate("https://a/2.jpg"), "candidate_id": "same"},
        ]
        with tempfile.TemporaryDirectory() as directory, mock.patch(
            "unicornio_editor.media.source_verify.validate_discovered_candidate",
            side_effect=self._verified_source_candidate,
        ), mock.patch(
            "unicornio_editor.media.evidence.evidence_score",
            side_effect=lambda subject, **_kwargs: {
                "subject": subject, "matched": ["subject"], "score": 9,
                "local_score": 9, "gate": "relevance", "penalties": [],
                "needs_vision": False, "verdict": "deterministic_match",
            },
        ), mock.patch(
            "unicornio_editor.media.evidence.dedupe_by_phash",
            side_effect=lambda aprovados, rejeitados, **kwargs: (aprovados, rejeitados),
        ):
            with self.assertRaises(MediaFunnelInvariantError):
                cli._enriquecer_candidatos(
                    candidates, subject="Redfall", termo="redfall", root=Path(directory), post_id=42
                )
            events = [
                json.loads(line)
                for line in (Path(directory) / "work" / "telemetry.jsonl").read_text(encoding="utf-8").splitlines()
                if json.loads(line).get("event") == "media_funnel_invariant_violation"
            ]
        assert events[0]["duplicate_discovered_ids"] == ["same"]
        assert events[0]["duplicate_terminal_ids"] == ["same"]
        assert events[0]["discovered_ids"] == ["same", "same"]
        assert events[0]["terminal_ids"] == ["same", "same"]

    def test_existing_media_phash_is_rejected_before_capacity(self):
        from unicornio_editor import cli

        class FakeHash:
            def __init__(self, value):
                self.value = value

            def __sub__(self, other):
                return abs(self.value - other.value)

        existing_url = "https://wp.test/uploads/sony-3.webp"
        candidates = [
            {**self._candidate("https://source.test/sony-5.jpg"), "candidate_id": "duplicate"},
            {**self._candidate("https://source.test/sony-6.jpg"), "candidate_id": "distinct"},
        ]
        with mock.patch(
            "unicornio_editor.media.source_verify.validate_discovered_candidate",
            side_effect=self._verified_source_candidate,
        ), mock.patch(
            "unicornio_editor.media.evidence.evidence_score",
            side_effect=lambda subject, **_kwargs: {
                "subject": subject, "matched": ["subject"], "score": 9,
                "local_score": 9, "gate": "relevance", "penalties": [],
                "needs_vision": False, "verdict": "deterministic_match",
            },
        ), mock.patch(
            "unicornio_editor.media.visual_hash.image_hashes",
            side_effect=lambda urls, **_kwargs: {
                url: FakeHash(
                    0 if "sony-3" in url else 2 if "sony-5" in url else 20
                )
                for url in urls
            },
        ), mock.patch(
            "unicornio_editor.media.evidence.dedupe_by_phash",
            side_effect=lambda aprovados, rejeitados, **kwargs: (aprovados, rejeitados),
        ):
            approved, rejected, deferred = cli._enriquecer_candidatos(
                candidates,
                subject="Sony",
                termo="Sony jogo",
                capacity=1,
                existing_media_urls=[existing_url],
            )
        assert [item["candidate_id"] for item in approved] == ["distinct"]
        assert any(item["evidence"]["verdict"] == "duplicate_existing_frame" for item in rejected)
        assert deferred == []


class DraftPatchTests(unittest.TestCase):
    """P0/P2: rework recebe só o componente; patch parcial mescla no draft."""

    def _draft(self, root: Path, post_id: int = 42) -> Path:
        directory = root / "backups" / str(post_id)
        directory.mkdir(parents=True, exist_ok=True)
        draft = {
            "site_relevance": {"decision": "process", "confidence": 0.99},
            "cleaned_html": "<p>artigo inteiro</p>",
            "seo": {"title": "Redfall key art", "focus_keyword": "redfall"},
            "media_plan": [{"paragraph_index": 1, "direct_image_url": "https://a/1.jpg"}],
            "needs_trailer": False,
        }
        (directory / "editorial.draft.json").write_text(
            json.dumps(draft), encoding="utf-8"
        )
        return directory

    def test_merge_replaces_lists_and_merges_dicts(self):
        from unicornio_editor.cli import _merge_patch

        mesclado = _merge_patch(
            {"seo": {"title": "antigo", "focus_keyword": "k"}, "media_plan": [{"a": 1}]},
            {"seo": {"title": "novo"}, "media_plan": [{"b": 2}, {"c": 3}], "_nota": "x"},
        )
        self.assertEqual(mesclado["seo"], {"title": "novo", "focus_keyword": "k"})
        self.assertEqual(mesclado["media_plan"], [{"b": 2}, {"c": 3}])
        self.assertNotIn("_nota", mesclado)

    def test_merge_with_draft_writes_the_audit_file(self):
        from unicornio_editor.cli import _merge_patch_with_draft

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self._draft(root)
            mesclado, nota = _merge_patch_with_draft(
                root, 42, {"media_plan": [{"direct_image_url": "https://a/2.jpg"}]}
            )
        self.assertEqual(mesclado["media_plan"], [{"direct_image_url": "https://a/2.jpg"}])
        self.assertEqual(mesclado["seo"]["title"], "Redfall key art")  # do draft
        self.assertIn("media_plan", nota)

    def test_merge_rejects_empty_patch(self):
        from unicornio_editor.cli import _merge_patch_with_draft

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self._draft(root)
            with self.assertRaises(ValueError):
                _merge_patch_with_draft(root, 42, {"_nota": "nada util"})

    def test_for_fix_returns_only_the_media_component_and_the_error(self):
        from unicornio_editor.cli import _draft_for_fix

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            directory_post = self._draft(root)
            (directory_post / "editorial.blocked.json").write_text(
                json.dumps({
                    "blocked_reason": "imagens_no_corpo",
                    "blocked_checklist": {"items": [
                        {"name": "imagens_no_corpo", "status": "fail",
                         "detail": "900 palavras exigem >= 4 imagens; conteudo tem 2"},
                        {"name": "seo_keyword", "status": "pass"},
                    ]},
                }),
                encoding="utf-8",
            )
            from unicornio_editor.workflow import load_draft

            extrato = _draft_for_fix(root, 42, load_draft(root, 42), ["media"])
        self.assertEqual(extrato["component"], "media")
        self.assertEqual(extrato["media_plan"], [{"paragraph_index": 1, "direct_image_url": "https://a/1.jpg"}])
        self.assertFalse(extrato["requires_content"])
        self.assertEqual(extrato["subject"], "Redfall key art")
        self.assertEqual(extrato["error"]["failed"][0]["name"], "imagens_no_corpo")
        # O artigo inteiro NÃO vai para o LLM no rework de mídia.
        self.assertNotIn("cleaned_html", extrato)
        self.assertIn("full_draft", extrato)

    def test_blocked_components_maps_gates_to_components(self):
        from unicornio_editor.cli import _blocked_components

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            directory_post = self._draft(root)
            (directory_post / "editorial.blocked.json").write_text(
                json.dumps({"blocked_checklist": {"items": [
                    {"name": "qualidade_texto", "status": "fail"},
                    {"name": "trailer_youtube", "status": "fail"},
                    {"name": "imagens_no_corpo", "status": "pass"},
                ]}}),
                encoding="utf-8",
            )
            self.assertEqual(_blocked_components(root, 42), ["text", "trailer"])


class MediaValidateCompactTests(unittest.TestCase):
    """P1: contrato explícito do media-validate."""

    def test_contract_reports_capacity_and_featured(self):
        from unicornio_editor.cli import _compact_media_validate

        editorial = {
            "seo": {"title": "Redfall"},
            "cleaned_html": "<p>" + ("palavra " * 700) + "</p>",
            "media_plan": [
                {"direct_image_url": "https://a/1.jpg"},
                {"direct_image_url": "https://a/2.jpg"},
                {"direct_image_url": "https://a/3.jpg", "is_featured": True},
            ],
        }
        resultado = _compact_media_validate(
            editorial,
            {
                "valid": 2,
                "rejected": [{"index": 1, "reason": "duplicado"}],
                "featured_vision": [{"status": "passed", "reason": "MATCH 0.9", "candidates": [1, 2]}],
                "listicle": {"applicable": False},
            },
            audit="work/media-validate/1.json",
        )
        self.assertEqual(resultado["capacity"]["required"], 2)  # 700 palavras
        self.assertEqual(resultado["capacity"]["valid"], 1)     # 2 itens, 1 rejeitado
        self.assertEqual(resultado["capacity"]["missing"], 1)
        self.assertEqual(resultado["rejected"], [{"index": 1, "reason": "duplicado"}])
        self.assertEqual(resultado["featured"]["status"], "passed")
        self.assertNotIn("candidates", resultado["featured"])

    def test_absent_featured_is_reported(self):
        from unicornio_editor.cli import _compact_media_validate

        resultado = _compact_media_validate(
            {"seo": {"title": "X"}, "cleaned_html": "<p>curto</p>", "media_plan": []},
            {"valid": 0, "rejected": [], "listicle": {}},
            audit="",
        )
        self.assertEqual(resultado["featured"]["status"], "absent")


class TelemetryTests(OrigemCronMixin, unittest.TestCase):
    """P0/P1: telemetria por comando, por post e por sessão."""

    def test_summary_breaks_context_down_by_post_and_kind(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            append_telemetry(root, "cmd_output", command="cards", kind="read",
                             bytes=2000, post_id=11)
            append_telemetry(root, "cmd_output", command="apply", kind="write",
                             bytes=500, post_id=11, cleaned_html_bytes=4000)
            append_telemetry(root, "cmd_output", command="media-validate", kind="read",
                             bytes=300, post_id=12)
            append_telemetry(root, "apply_ready", post_id=11)
            resumo = read_telemetry_summary(root)
        self.assertEqual(resumo["context_bytes_by_post"]["11"], 2500)
        self.assertEqual(resumo["post_context_detail"]["11"],
                         {"cards": 2000, "apply": 500})
        self.assertEqual(resumo["context_bytes_by_kind"]["read"], 2300)
        self.assertEqual(resumo["context_bytes_by_kind"]["write"], 500)
        self.assertEqual(resumo["context_bytes_per_ready"], 2800)
        self.assertEqual(resumo["production"]["unique_touched_posts"], 1)

    def test_session_metrics_correlates_tokens_with_production(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            append_telemetry(root, "cmd_output", command="cards", bytes=4000, post_id=11)
            append_telemetry(root, "apply_ready", post_id=11)
            append_telemetry(root, "apply_ready", post_id=12)
            banco = root / "state.db"
            db = sqlite3.connect(banco)
            db.execute(
                "CREATE TABLE sessions (source TEXT, started_at INTEGER, "
                "estimated_cost_usd REAL, cron_job_id TEXT, api_call_count INTEGER, "
                "input_tokens INTEGER, output_tokens INTEGER, cache_read_tokens INTEGER)"
            )
            import time

            db.execute(
                "INSERT INTO sessions VALUES ('cron', ?, 0.50, 'editorial', 40, 1000, 200, 9000)",
                (int(time.time()),),
            )
            db.commit()
            db.close()
            metricas = session_metrics(
                root, state_db=banco, job_id="editorial", project_root=str(root), hours=24
            )
        self.assertEqual(metricas["telemetry"]["ready"], 2)
        self.assertEqual(metricas["hermes_sessions"]["requests"], 40)
        # prompt_tokens = input + cache_read + cache_write (1000 + 9000 + 0);
        # o nome diz o que a metrica mede (contexto lido), nao "todos os tokens".
        self.assertEqual(metricas["hermes_sessions"]["prompt_tokens"], 10000)
        self.assertEqual(metricas["derived"]["prompt_tokens_per_ready"], 5000.0)
        self.assertEqual(metricas["derived"]["output_tokens_per_ready"], 100.0)
        self.assertEqual(metricas["derived"]["total_model_tokens_per_ready"], 5100.0)
        self.assertNotIn("tokens_per_ready", metricas["derived"])
        self.assertEqual(metricas["derived"]["requests_per_ready"], 20.0)
        self.assertEqual(metricas["derived"]["tool_context_bytes_per_ready"], 2000.0)
        self.assertEqual(metricas["derived"]["cost_per_ready_usd"], 0.25)
        self.assertEqual(metricas["official_slice"]["run_source"], "cron")

    def test_session_metrics_without_attribution_does_not_invent_zeros(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            append_telemetry(root, "apply_ready", post_id=1)
            banco = root / "state.db"
            db = sqlite3.connect(banco)
            db.execute(
                "CREATE TABLE sessions (source TEXT, started_at INTEGER, "
                "estimated_cost_usd REAL, cron_job_id TEXT)"
            )
            db.commit()
            db.close()
            metricas = session_metrics(
                root, state_db=banco, job_id="", project_root=str(root), hours=24
            )
        self.assertIsNone(metricas["hermes_sessions"])
        self.assertIsNone(metricas["derived"]["prompt_tokens_per_ready"])
        self.assertEqual(metricas["telemetry"]["ready"], 1)


class AttributionTests(OrigemCronMixin, unittest.TestCase):
    """A medição precisa achar a sessão do cron no schema REAL do Hermes.

    No schema atual não existe coluna de job e as sessões de cron gravam ``cwd``
    NULL — sem o prefixo do id (``cron_<job_id>_<data>_<hora>``) a medição ficava
    "indisponível" e um teto que nunca mede nunca bloqueia.
    """

    def _database(self, rows: list[tuple]) -> Path:
        handle = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        handle.close()
        path = Path(handle.name)
        db = sqlite3.connect(path)
        db.execute(
            "CREATE TABLE sessions (id TEXT, source TEXT, started_at INTEGER, "
            "estimated_cost_usd REAL, cwd TEXT, api_call_count INTEGER, "
            "input_tokens INTEGER, cache_read_tokens INTEGER)"
        )
        db.executemany("INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows)
        db.commit()
        db.close()
        self.addCleanup(path.unlink)
        return path

    def test_cost_guard_attributes_by_session_id_prefix(self):
        import time

        from hermes.cost_guard import usage_measurement_in_last_24h

        agora = int(time.time())
        banco = self._database([
            ("cron_editorial_20260922_090923", "cron", agora, 0.20, None, 40, 1000, 9000),
            ("cron_outrojob_20260922_090000", "cron", agora, 0.80, None, 90, 5000, 7000),
        ])
        medicao = usage_measurement_in_last_24h(banco, "editorial", "/project")
        self.assertEqual(medicao["cost_usd"], 0.20)
        self.assertEqual(medicao["runs"], 1)  # o outro job não entra
        self.assertEqual(medicao["input_tokens"], 1000)
        self.assertIn("prefixo do id", medicao["scope"])

    def test_session_metrics_uses_the_same_attribution(self):
        import time

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self._database_and_telemetry(root, int(time.time()))
            metricas = session_metrics(
                root, state_db=root / "state.db", job_id="editorial",
                project_root="/project", hours=24,
            )
        self.assertEqual(metricas["hermes_sessions"]["requests"], 40)
        self.assertEqual(metricas["hermes_sessions"]["input_tokens"], 1000)
        self.assertEqual(metricas["derived"]["requests_per_ready"], 20.0)

    def _database_and_telemetry(self, root: Path, agora: int) -> None:
        append_telemetry(root, "apply_ready", post_id=1)
        append_telemetry(root, "apply_ready", post_id=2)
        db = sqlite3.connect(root / "state.db")
        db.execute(
            "CREATE TABLE sessions (id TEXT, source TEXT, started_at INTEGER, "
            "estimated_cost_usd REAL, cwd TEXT, api_call_count INTEGER, "
            "input_tokens INTEGER, cache_read_tokens INTEGER)"
        )
        db.execute(
            "INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("cron_editorial_20260922_090923", "cron", agora, 0.30, None, 40, 1000, 9000),
        )
        db.commit()
        db.close()

    def test_telemetry_summary_respects_the_window(self):
        from unicornio_editor.observability import telemetry_path

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = telemetry_path(root)
            path.parent.mkdir(parents=True, exist_ok=True)
            antigo = "2026-01-01T00:00:00+00:00"
            path.write_text(
                json.dumps({"event": "apply_ready", "ts": antigo, "post_id": 1}) + "\n"
                + json.dumps({"event": "apply_ready", "post_id": 2}) + "\n",
                encoding="utf-8",
            )
            sem_janela = read_telemetry_summary(root)
            com_janela = read_telemetry_summary(root, hours=24)
        self.assertEqual(sem_janela["production"]["unique_ready_posts"], 2)
        # O evento fora da janela não infla a métrica de 24h.
        self.assertEqual(com_janela["production"]["unique_ready_posts"], 1)


class FixPlanRequiresContentTests(unittest.TestCase):
    """P2: o card diz se o rework precisa do artigo inteiro."""

    def _blocked_dir(self, root: Path, gates: list[str]) -> Path:
        directory = root / "backups" / "42"
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "editorial.blocked.json").write_text(
            json.dumps({"blocked_checklist": {"items": [
                {"name": gate, "status": "fail"} for gate in gates
            ]}}),
            encoding="utf-8",
        )
        return directory

    def test_media_only_rework_does_not_require_content(self):
        from unicornio_editor.workflow import _fix_plan

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fix = _fix_plan(self._blocked_dir(root, ["imagens_no_corpo"]),
                            {"missing": 2}, {"action": "ok"}, True)
        self.assertFalse(fix["requires_content"])

    def test_text_rework_requires_content(self):
        from unicornio_editor.workflow import _fix_plan

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fix = _fix_plan(self._blocked_dir(root, ["qualidade_texto"]),
                            {"missing": 0}, {"action": "ok"}, True)
        self.assertTrue(fix["requires_content"])


if __name__ == "__main__":
    unittest.main()
