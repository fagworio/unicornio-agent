import json

import pytest

from unicornio_editor.media.inserter import remove_confirmed_cover_blocks


COVER = "https://site.example/media/capa.webp"
IMG = f'<img src="{COVER}" alt="Capa" />'
KEEP = '<figure><img src="https://site.example/media/outra.webp" /><figcaption>Crédito: acervo</figcaption></figure>'


@pytest.mark.parametrize("block", [
    f'<figure>{IMG}<figcaption>Crédito: estúdio</figcaption></figure>',
    f'<p>{IMG}</p>',
    f'<!-- wp:image {{"id":42}} -->\n<figure class="wp-block-image">{IMG}</figure>\n<!-- /wp:image -->',
])
def test_remove_only_proven_cover_and_keep_other_blocks_byte_for_byte(block):
    html = '<p id="inicio">Abertura.</p>\n' + block + '\n' + KEEP + '<p>Final.</p>'
    actual, count = remove_confirmed_cover_blocks(html, lambda src: src == COVER)
    assert count == 1
    assert actual == '<p id="inicio">Abertura.</p>\n\n' + KEEP + '<p>Final.</p>'
    assert remove_confirmed_cover_blocks(actual, lambda src: src == COVER) == (actual, 0)


@pytest.mark.parametrize("html", [
    f'<figure id="referencia">{IMG}</figure>',
    f'<figure>{IMG}<figcaption>Descrição editorial única</figcaption></figure>',
    f'<figure>{IMG}<a href="/fonte">Fonte</a></figure>',
    f'<figure>{IMG}<img src="outra.webp"></figure>',
    f'<figure><a href="/original">{IMG}</a></figure>',
    f'<pre><figure>{IMG}</figure></pre>',
    f'[caption]{IMG} Criação do artista[/caption]',
    f'<!-- wp:group --><figure>{IMG}</figure><!-- /wp:group -->',
    f'<p>Texto {IMG}</p>',
    f'<figure><img data-src="{COVER}" src="unrelated.webp"></figure>',
    f'<figure><img src="{COVER}" srcset="unrelated.webp 800w" /></figure>',
    f'<figure><img alt="src=&quot;some-string&quot;" src="unrelated.webp"></figure>',
    f'<figure>{IMG}</figure><div>',
])
def test_ambiguous_or_meaningful_markup_kept(html):
    assert remove_confirmed_cover_blocks(html, lambda src: src == COVER) == (html, 0)

def test_confirmed_cover_is_not_counted_and_only_missing_inline_is_requested(tmp_path):
    from unicornio_editor.batch import (
        batch_directory,
        build_media_resolve_batch_input,
        load_editorial_batch,
        load_media_resolve_batch,
        normalize_batch_featured_repeat,
    )

    directory = batch_directory(tmp_path, "cover-repeat")
    directory.mkdir(parents=True)
    text = (
        "<p>Trilha de aventura e trabalho dos desenvolvedores descreve a preparação "
        "deste lançamento com detalhes suficientes sobre Hollow Knight Silksong.</p>"
    )
    body = text * 2 + f"<figure>{IMG}</figure>" + text * 2 + KEEP.replace(
        ' /><figcaption>', ' alt="Hollow Knight Silksong" /><figcaption>'
    ) + text * 4
    signature = "1" * 64
    batch = {
        "batch_id": "cover-repeat", "results": [{
            "post_id": 40, "status": "ok",
            "editorial": {
                "cleaned_html": None, "site_relevance": {"decision": "process"},
                "game_name": "Hollow Knight Silksong",
            },
        }],
    }
    variants = [f"https://site.example/media/capa-{index}.webp" for index in range(1, 17)]
    context = {
        "batch_id": "cover-repeat", "post_id": 40, "cleaned_html": body,
        "title": "Hollow Knight Silksong mostra sua nova aventura",
        "entities": ["hollow", "knight", "silksong"],
        "featured": {"action": "preserve", "source_url": COVER, "variant_urls": variants},
        "queue_source_signature": signature,
    }
    envelope = directory / "post-40.json"
    envelope.write_text(json.dumps(context))
    normalize_batch_featured_repeat(batch, tmp_path)
    result = batch["results"][0]
    assert result["editorial"]["cleaned_html"] == body.replace(f"<figure>{IMG}</figure>", "")
    assert result["cover_repair_source_signature"] == signature
    output = directory / "editorial.output.json"
    output.write_text(json.dumps(batch))
    normalized = load_editorial_batch(output)["items"][0]
    assert normalized["cover_repair_source_signature"] == signature
    request = build_media_resolve_batch_input(batch, tmp_path)["posts"][0]
    assert request["inline_deficit"] == request["needed"] == 1
    assert not request["featured_required"]
    resolved = load_media_resolve_batch(directory / "media.input.json")
    assert resolved["posts"][0]["excluded_direct_image_urls"] == [COVER, *variants]
    assert request["excluded_direct_image_urls"] == [COVER, *variants]
    assert not resolved.get("rejected_posts")
    assert json.loads(envelope.read_text())["cleaned_html"] == body


def test_cover_repair_leaves_a_verified_resume_unchanged(tmp_path):
    from unicornio_editor.batch import batch_directory, normalize_batch_featured_repeat

    directory = batch_directory(tmp_path, "retained")
    directory.mkdir(parents=True)
    body = f"<figure>{IMG}</figure>"
    (directory / "post-40.json").write_text(json.dumps({
        "batch_id": "retained", "post_id": 40, "title": "Uma matéria",
        "cleaned_html": body, "queue_source_signature": "1" * 64,
        "featured": {"action": "preserve", "source_url": COVER},
        "v1_media_progress": {"resume_draft": {"cleaned_html": body}},
    }))
    row = {"post_id": 40, "status": "ok", "editorial": {
        "site_relevance": {"decision": "process"}, "cleaned_html": body,
    }}
    normalize_batch_featured_repeat({"batch_id": "retained", "results": [row]}, tmp_path)
    assert row["editorial"]["cleaned_html"] == body
    assert "cover_repair_source_signature" not in row

def test_v1_technical_cover_match_requires_attachment_evidence():
    from unittest.mock import patch
    from test_checklist import FakeClient, editorial_payload, make_post
    from unicornio_editor.checklist import run_pre_publish_checklist
    from unicornio_editor.config import Config

    size = "https://site.example/media/capa-240x180.webp"
    guessed_variant = "https://site.example/media/capa-800x450.webp"
    query_variant = COVER + "?frame=2"
    retained = "https://site.example/media/reused-cover.webp"
    other = "https://site.example/media/other.webp"
    calls = []

    class Client(FakeClient):
        def get_media(self, media_id):
            return {
                **super().get_media(media_id), "source_url": COVER, "mime_type": "image/webp",
                "media_details": {
                    "width": 1280, "height": 720,
                    "sizes": {"thumbnail": {"source_url": size}},
                },
            }

    def pairs(urls, **_kwargs):
        calls.append(urls)
        return [(COVER, guessed_variant, 4)] if COVER in urls else []

    def checks(url, rows=()):
        html = "<p>Redfall é um jogo de aventura.</p>" + "".join(
            f'<figure><img src="{item}" alt="Redfall" width="800" height="450"></figure>'
            for item in (url, other)
        )
        with patch("unicornio_editor.media.visual_hash.image_hashes", return_value={}):
            with patch("unicornio_editor.media.visual_hash.similar_image_pairs", side_effect=pairs):
                result = run_pre_publish_checklist(
                    post=make_post(), editorial=editorial_payload(game_name="Redfall", cleaned_html=html),
                    content=html, backup_path=None,
                    config=Config("wordpress", "http://wp.test", "/wp-json/wp/v2", dry_run=True),
                    client=Client(), technical_cover_only=True, v1_media_quota=True,
                    media_context={"inline": {"accepted": rows}},
                )
        return {row["name"]: row for row in result["items"]}

    for unfounded in (guessed_variant, query_variant):
        result = checks(unfounded)
        assert result["featured_inline_position"]["status"] == "pass"
        assert result["imagens_no_corpo"]["status"] == "pass"
        assert result["destaque_1280x720"]["status"] == result["destaque_formato"]["status"] == "pass"
        assert result["imagens_visao"]["status"] == "skip"
    assert calls and all(COVER not in call for call in calls)

    for exact in (COVER, size):
        result = checks(exact)["featured_inline_position"]
        assert result["status"] == "fail"
        assert result["identity_evidence"] == [{"image_index": 0, "proof": "wordpress_attachment_url"}]

    row = checks(retained, [{"media_url": retained, "media_id": 7}])["featured_inline_position"]
    assert row["status"] == "fail"
    assert row["identity_evidence"] == [{"image_index": 0, "proof": "same_attachment_id"}]
