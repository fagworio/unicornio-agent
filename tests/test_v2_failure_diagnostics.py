import json
from types import SimpleNamespace

import pytest

from unicornio_editor.pipeline_v2.model import (
    BlockerCode, InlineMedia, MediaProgress, Phase, RetryInfo, WorkState,
)
from unicornio_editor.pipeline_v2.production_stages import ProductionMediaStage
from unicornio_editor.pipeline_v2.runner import PipelineRunner
from unicornio_editor.pipeline_v2.runtime import (
    BufferedStateStore, _record_v2_writer_exception, _v2_failure_diagnostic,
)
from unicornio_editor.workflow import MediaFunnelInvariantError


def _run(initial, context, *, media, validation):
    store = BufferedStateStore(initial)
    outcome = PipelineRunner(store, {
        "editorial": lambda *_: context["editorial"],
        "media": media,
        "compose": lambda *_: {},
        "validate": lambda *_: validation,
    }).run_one(115084, context)
    return outcome, store.state


@pytest.mark.parametrize(("validation", "code", "gate"), [
    ({"passed": False, "failures": [{"gate": "new_gate", "detail": "private payload"}]},
     "unknown_validation_gate", "new_gate"),
    ({"passed": False, "failures": [{"gate": "https://private.example/path"}]},
     "unknown_validation_gate", None),
    ({"passed": False, "failures": [{"blocker": "not_registered", "gate": "imagens_no_corpo"}]},
     "unknown_validation_blocker", "imagens_no_corpo"),
    ({"passed": False, "failures": []}, "validation_result_incomplete", None),
    ({"passed": False, "failures": [{"blocker": "internal_error", "gate": "imagens_no_corpo"}]},
     "cause_unknown", "imagens_no_corpo"),
])
def test_classifies_internal_results_without_changing_outcome(validation, code, gate):
    context = {"editorial": {"decision": "process"}}
    outcome, _ = _run(WorkState(), context, media=lambda *_: MediaProgress(), validation=validation)
    assert outcome.type.value == "retry" and outcome.blocker is BlockerCode.INTERNAL_ERROR
    diagnostic = context["_v2_failure"]
    assert diagnostic == {"failure_stage": "validate", "failure_code": code, **({"gate": gate} if gate else {})}


def test_normal_rejection_has_no_internal_diagnostic_and_clears_stale_cause():
    context = {"editorial": {"decision": "process"}, "_v2_failure": {"failure_code": "old"}}
    outcome, _ = _run(
        WorkState(), context, media=lambda *_: MediaProgress(),
        validation={"passed": False, "failures": [{"gate": "relevancia_imagens"}]},
    )
    assert outcome.blocker is BlockerCode.MEDIA_INVALID
    assert "_v2_failure" not in context


@pytest.mark.parametrize(("error", "blocker", "code"), [
    (MediaFunnelInvariantError, BlockerCode.INTERNAL_ERROR, "media_invariant"),
    (TimeoutError, BlockerCode.PROVIDER_ERROR, "provider_failure"),
    (TypeError, BlockerCode.INTERNAL_ERROR, "stage_exception"),
])
@pytest.mark.parametrize("uploaded", [False, True])
def test_media_exception_keeps_verified_progress_and_cause(tmp_path, monkeypatch, error, blocker, code, uploaded):
    import unicornio_editor.pipeline_v2.production_stages as stages
    monkeypatch.setattr(stages, "_ensure_prepared_media_structure", lambda *a, **k: ({}, {}, {}))
    retained = InlineMedia(41, "https://example.com/old.webp", 1)
    new = InlineMedia(42, "https://example.com/new.webp", 2)
    initial = WorkState(phase=Phase.MEDIA, retry=RetryInfo(no_progress=1), media=MediaProgress(required=2, inline=(retained,)))
    context = {"editorial": {"decision": "process"}, "post_id": 115084, "v2_run_id": "owned-run"}

    def resolver(ctx, *_):
        if uploaded:
            ctx.update(_v2_media_upload_started=True, _v2_media_upload_confirmed=True)
            ctx["_v2_media_progress"] = MediaProgress(required=2, inline=(retained, new))
        raise error("secret=should-not-be-in-diagnostic")

    outcome, state = _run(
        initial, context, media=ProductionMediaStage(None, SimpleNamespace(), tmp_path, resolver), validation={},
    )
    assert outcome.type.value == "retry" and outcome.blocker is blocker
    assert state.retry.no_progress == 1
    assert state.media.inline == ((retained, new) if uploaded else (retained,))
    diagnostic = _v2_failure_diagnostic(context, 115084, "owned-run", blocker.value, journal={"writer_started": False})
    assert diagnostic["failure_code"] == code
    assert diagnostic["exception_type"] == error.__name__
    assert diagnostic["writer_started"] is False and diagnostic["readback_confirmed"] is False
    assert diagnostic["media_effects"] == ("confirmed" if uploaded else "unknown")
    assert "should-not-be-in-diagnostic" not in json.dumps(diagnostic)


def test_writer_failure_retains_uncertainty_and_authorization(tmp_path):
    journal = tmp_path / "work/v2-journal/115084.json"
    journal.parent.mkdir(parents=True)
    before = {
        "run_id": "owned", "status": "readback_failed", "writer_started": True,
        "authorization_id": "original", "readback": False, "state": WorkState().to_dict(),
    }
    journal.write_text(json.dumps(before))
    _record_v2_writer_exception(
        tmp_path, 115084, WorkState(), run_id="owned", error=RuntimeError("unconfirmed"),
        context={
            "_v2_operation": "writer", "_v2_media_upload_started": True,
            "_v2_failure": {"failure_stage": "media", "failure_code": "media_invariant"},
        },
    )
    after = json.loads(journal.read_text())
    assert {key: after[key] for key in before} == before
    diagnostic = after["failure_diagnostic"]
    assert diagnostic["failure_code"] == "writer_exception"
    assert diagnostic["writer_started"] is True and diagnostic["readback_confirmed"] is False
    assert diagnostic["media_upload_started"] is True and diagnostic["media_effects"] == "unknown"
    assert diagnostic["prior_stage_failure"]["failure_code"] == "media_invariant"
