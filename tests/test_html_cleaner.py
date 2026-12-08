import unittest

from unicornio_editor.html_cleaner import clean_html, has_empty_paragraphs, remove_empty_paragraphs


class HtmlCleanerTests(unittest.TestCase):
    def test_unwraps_article_and_div_but_preserves_content(self):
        result = clean_html("<article><div><p>Texto <strong>importante</strong>.</p></div></article>")
        self.assertEqual(result, "<p>Texto <strong>importante</strong>.</p>")

    def test_removes_imported_images_and_dangerous_elements(self):
        result = clean_html(
            '<p onclick="bad()">Antes<img src="legacy.jpg" alt="old">depois</p>'
            '<script>alert(1)</script><iframe src="bad"></iframe>'
        )
        self.assertEqual(result, '<p>Antesdepois</p>')

    def test_removes_only_bare_empty_paragraphs_without_reserializing_html(self):
        kept = (
            '<!-- <p></p> -->'
            '<p id="secao"></p><p><a id="fonte"></a></p>'
            '<pre><p></p></pre><textarea><p></p></textarea>'
            '<figure><figcaption>Legenda com &amp; <a href="/fonte">crédito</a></figcaption></figure>'
        )
        content = "<P> &nbsp;<BR />&#xA0; </P>\n" + kept + "<p>\n&#160; </p>"
        self.assertEqual(remove_empty_paragraphs(content), "\n" + kept)

    def test_removes_formatted_spacers_without_reserializing_wp_body(self):
        kept = (
            '<!-- wp:paragraph --><p><br></p><!-- /wp:paragraph -->'
            '<p id="secao"><br></p><p><span title="âncora"></span></p>'
            '<p><a href="/fonte?a=1&amp;b=2">Fonte</a></p>'
            '<p><strong>Texto &amp; contexto.</strong></p>'
            '<figure><img src="https://exemplo.test/a.webp" alt="Cena">'
            '<figcaption>Crédito &amp; legenda</figcaption></figure>'
            '<p><span><em></span></em></p>'
        )
        dirty = '<p><span><strong>&nbsp;</strong><br /></span></p>' + kept + '<p>&#160;</p>'
        result = remove_empty_paragraphs(dirty)
        self.assertEqual(result, kept)
        self.assertEqual(remove_empty_paragraphs(result), result)

    def test_gate_ignores_protected_markup_but_rejects_real_spacers(self):
        kept = (
            '<!-- <p></p> --><pre><p></p></pre><p id="secao"><br></p>'
            '<!-- wp:paragraph --><p><br></p><!-- /wp:paragraph -->'
        )
        self.assertFalse(has_empty_paragraphs(kept))
        self.assertTrue(has_empty_paragraphs(kept + '<p>&#xA0;<br /></p>'))
        self.assertTrue(has_empty_paragraphs('<!-- wp:separator /--><p></p>'))

    def test_removes_paragraph_left_empty_after_imported_image_cleanup(self):
        cleaned = clean_html('<p><img src="legacy.jpg"></p><p>Texto da notícia.</p>')
        self.assertEqual(cleaned, "<p></p><p>Texto da notícia.</p>")
        self.assertEqual(remove_empty_paragraphs(cleaned), "<p>Texto da notícia.</p>")

    def test_removes_javascript_links_and_event_attributes(self):
        result = clean_html(
            '<a href="javascript:alert(1)" onmouseover="bad" class="link">Link</a>'
            '<a href="https://example.com" target="_blank">Seguro</a>'
        )
        self.assertEqual(
            result,
            '<a class="link">Link</a><a href="https://example.com" target="_blank">Seguro</a>',
        )

    def test_malformed_urls_do_not_abort_cleanup_of_the_article(self):
        result = clean_html(
            '<p><a href="https://[invalid">Texto do link</a> '
            '<a href="/fonte">Fonte íntegra</a></p>'
            '<figure><img src="https://[invalid"><figcaption>Crédito textual</figcaption></figure>'
            '[caption]<img src="https://[invalid">Legenda externa[/caption]'
            '<figure><img src="https://example.test/valid.webp"></figure>'
        )
        self.assertIn('<a>Texto do link</a>', result)
        self.assertIn('<a href="/fonte">Fonte íntegra</a>', result)
        self.assertIn('<figcaption>Crédito textual</figcaption>', result)
        self.assertIn('https://example.test/valid.webp', result)
        self.assertNotIn('https://[invalid', result)

    def test_removes_old_canonical_cta_and_source(self):
        result = clean_html(
            "<p>Notícia.</p><h3>Confira mais novidades em nosso Portal de Notícias!</h3>"
            '<em>Fonte: <a href="https://old.example">Site</a></em>'
        )
        self.assertEqual(result, "<p>Notícia.</p>")

    def test_removes_h1_and_its_duplicate_title_from_content(self):
        result = clean_html(
            "<h1>Título já exibido pelo WordPress</h1><p>Texto do post.</p>",
            post_title="Título já exibido pelo WordPress",
        )
        self.assertEqual(result, "<p>Texto do post.</p>")

    def test_demotes_distinct_h1_without_losing_its_text(self):
        result = clean_html("<h1>Contexto da notícia</h1><p>Texto do post.</p>", post_title="Título principal")
        self.assertEqual(result, "<h2>Contexto da notícia</h2><p>Texto do post.</p>")

    def test_keeps_image_inside_figure_with_optional_caption(self):
        result = clean_html(
            '<figure class="aligncenter"><img src="https://s3.example/img.webp" alt="Cena" />'
            "<figcaption>Crédito da imagem: Autor (via Wikimedia Commons). Cena do jogo. "
            "Licença CC BY-SA 4.0 (https://creativecommons.org/licenses/by-sa/4.0).</figcaption>"
            "</figure>"
        )
        self.assertIn('<img src="https://s3.example/img.webp" alt="Cena" />', result)
        self.assertIn("Crédito da imagem: Autor", result)

    def test_keeps_image_without_license_or_credit_metadata(self):
        result = clean_html(
            '<figure><img src="https://s3.example/sem.webp" alt="Cena" />'
            "<figcaption>Legenda editorial opcional.</figcaption></figure>"
        )
        self.assertIn('<img src="https://s3.example/sem.webp" alt="Cena" />', result)
        self.assertIn("Legenda editorial opcional.", result)

    def test_repairs_orphan_img_next_to_figure_with_optional_caption(self):
        from unicornio_editor.html_cleaner import _repair_orphan_media

        broken = (
            '<p>Texto.</p><figure class="aligncenter">'
            "<figcaption>Legenda editorial opcional.</figcaption></figure>"
            '<img width="1280" height="720" src="https://s3.example/cena.jpg" />'
        )
        cleaned = clean_html(_repair_orphan_media(broken))
        self.assertIn('<figure class="aligncenter"><img width="1280" height="720" src="https://s3.example/cena.jpg" />', cleaned)
        self.assertIn("Legenda editorial opcional.", cleaned)

    def test_repairs_orphan_img_before_figure_without_caption(self):
        from unicornio_editor.html_cleaner import _repair_orphan_media

        cleaned = clean_html(
            _repair_orphan_media('<img src="https://cdn.example/cena.jpg" /><figure></figure>')
        )
        self.assertIn('<figure><img src="https://cdn.example/cena.jpg" /></figure>', cleaned)

    def test_keeps_image_when_figure_has_no_figcaption(self):
        result = clean_html(
            '<figure class="aligncenter"><img src="https://s3.example/x.webp" alt="x" /></figure>'
        )
        self.assertIn('<img src="https://s3.example/x.webp" alt="x" />', result)

    def test_drops_unsafe_figure_image_url(self):
        result = clean_html(
            '<figure><img src="javascript:alert(1)" alt="x" /></figure>'
        )
        self.assertNotIn("<img", result)

    def test_strips_event_attributes_from_kept_image(self):
        result = clean_html(
            '<figure><img src="https://s3.example/s.webp" alt="a" onclick="bad()" />'
            "<figcaption>Crédito da imagem: Autor. Licença CC BY 4.0 "
            "(https://creativecommons.org/licenses/by/4.0).</figcaption></figure>"
        )
        self.assertNotIn("onclick", result)
        self.assertIn('<img src="https://s3.example/s.webp" alt="a" />', result)


    def test_keeps_image_inside_wp_caption_shortcode(self):
        # O shortcode nativo [caption]...[/caption] (que o WP renderiza como
        # figure com credito) deve PRESERVAR o <img> interno — nao dropar como
        # se fosse uma imagem importada fora de <figure>.
        html = (
            '[caption id="" align="aligncenter" width="1280"]'
            '<img src="https://s3.example/wp-inline.webp" width="1280" height="721" alt="Filme" /> '
            "Crédito da imagem: Autor. Filme. Uso com crédito.[/caption]"
        )
        result = clean_html(html)
        self.assertIn("<img", result)
        self.assertIn("Crédito da imagem: Autor. Filme. Uso com crédito.", result)
        self.assertIn("[caption", result)
        self.assertIn("[/caption]", result)

    def test_keeps_caption_img_with_other_content(self):
        html = (
            "<p>Texto do post.</p>"
            '[caption id="" align="aligncenter" width="1280"]'
            '<img src="https://s3.example/inline.webp" width="1280" height="721" alt="A" /> '
            "Crédito da imagem: Autor. Uso com crédito.[/caption]"
            "<p>Mais texto.</p>"
        )
        result = clean_html(html)
        self.assertIn("<p>Texto do post.</p>", result)
        self.assertIn("<p>Mais texto.</p>", result)
        self.assertIn('<img src="https://s3.example/inline.webp"', result)

    def test_wp_caption_image_uses_safe_attributes_and_optional_caption(self):
        unsafe = clean_html(
            '[caption]<img src="javascript:alert(1)" onerror="run()" alt="x"> '
            "Crédito da imagem: Autor. Uso com crédito.[/caption]"
        )
        self.assertNotIn("<img", unsafe)
        self.assertNotIn("javascript:", unsafe)
        safe = clean_html(
            '[caption]<img src="https://cdn.example/a.jpg" onerror="run()" alt="x"> '
            "Legenda opcional.[/caption]"
        )
        self.assertIn('<img src="https://cdn.example/a.jpg" alt="x" />', safe)
        self.assertNotIn("onerror", safe)
        self.assertIn("Legenda opcional.", safe)


if __name__ == "__main__":
    unittest.main()
