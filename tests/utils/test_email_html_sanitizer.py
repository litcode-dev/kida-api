"""Tests for the broadcast email HTML sanitizer and plain-text extractor."""
from app.utils.email_html_sanitizer import html_to_plain_text, sanitize_email_html


def test_preserves_formatting_fonts_lists_links_and_images():
    raw = (
        '<h2 style="text-align:center;color:#1FBF62;">New Release</h2>'
        '<p>Check out <strong>bold</strong>, <em>italic</em>, <u>underline</u>, '
        '<s>strike</s>, and <span style="font-family:Georgia, serif;font-size:18px;color:#111;">styled</span>.</p>'
        '<ul><li>First</li><li><a href="https://kida.app/packs">Browse</a></li></ul>'
        '<img src="https://cdn.kida.test/banner.png" alt="Banner" />'
    )
    clean = sanitize_email_html(raw)

    assert "<strong>bold</strong>" in clean
    assert "<em>italic</em>" in clean
    assert "<u>underline</u>" in clean
    assert "<s>strike</s>" in clean
    assert "font-family:Georgia, serif" in clean
    assert "font-size:18px" in clean
    assert "text-align:center" in clean
    assert "color:#1FBF62" in clean
    assert 'href="https://kida.app/packs"' in clean
    assert 'rel="noopener noreferrer"' in clean
    assert 'src="https://cdn.kida.test/banner.png"' in clean


def test_strips_scripts_event_handlers_bad_urls_and_css_injections():
    raw = (
        '<script>alert("xss")</script>'
        '<style>body{display:none}</style>'
        '<p onclick="evil()" style="color:red;background-image:url(https://evil/x);font-size:999px;">Hi</p>'
        '<a href="javascript:alert(1)">Bad link</a>'
        '<img src="data:image/svg+xml;base64,PHN2Zz4=" onerror="alert(1)" />'
        '<iframe src="https://evil.test">nope</iframe>'
    )
    clean = sanitize_email_html(raw)

    assert "alert(" not in clean
    assert "<script" not in clean
    assert "<style" not in clean
    assert "<iframe" not in clean
    assert "onclick" not in clean
    assert "onerror" not in clean
    assert "javascript:" not in clean
    assert "data:" not in clean
    assert "url(" not in clean
    assert "999px" not in clean
    assert "color:red" in clean
    assert "Hi" in clean
    assert "Bad link" in clean


def test_html_to_plain_text_extracts_readable_fallback():
    raw = (
        '<h2>Big Drop</h2>'
        '<p>Hello <strong>producers</strong>!<br>Line two.</p>'
        '<ul><li>Afrobeat pack</li><li><a href="https://kida.app">Shop now</a></li></ul>'
        '<script>ignored()</script>'
    )
    plain = html_to_plain_text(raw)

    assert "Big Drop" in plain
    assert "Hello producers!\nLine two." in plain
    assert "- Afrobeat pack" in plain
    assert "- Shop now (https://kida.app)" in plain
    assert "ignored" not in plain
