import json
import re

from vezina.web import shell
from vezina.web.app import STATIC_DIR


def state_of(page: str) -> object:
    start = page.index(f'id="{shell.STATE_ID}">') + len(f'id="{shell.STATE_ID}">')
    return json.loads(page[start : page.index("</script>", start)])


def test_the_page_embeds_its_data_as_json():
    data = {"state": {"member": {"name": "Sam", "cash": 100}, "bet": None}}
    assert state_of(shell.html(data)) == data


def test_embedded_json_cant_end_its_script_element():
    data = {"name": "</script><!-- & \u2028 é"}
    text = shell.embedded_json(data)
    assert "<" not in text and ">" not in text and "&" not in text
    assert text.isascii()  # no raw line separator either
    assert json.loads(text) == data


def test_the_page_runs_nothing_inline():
    page = shell.html({"error": "Betting is off right now."})
    # its one script is the static file; the other script element is data
    assert page.count("<script") == 2
    assert '<script src="/static/page.js" defer></script>' in page
    assert f'<script type="application/json" id="{shell.STATE_ID}">' in page
    assert "style=" not in page and "<style" not in page
    assert re.search(r"\son\w+=", page) is None  # no event handler attributes
    assert "http" not in page  # nothing from elsewhere


def test_the_page_says_it_needs_javascript():
    assert "<noscript>" in shell.html({"error": "x"})


def test_the_page_is_titled_hockbeting():
    """vezina-kv6: the shell's <title>; page.js heads the slip with the same."""
    assert "<title>Hock(b)et(ting)</title>" in shell.html({"error": "x"})
    assert shell.TITLE == "Hock(b)et(ting)"
    script = (STATIC_DIR / "page.js").read_text()
    assert f'title: "{shell.TITLE}"' in script


def test_the_pages_live_region_is_outside_what_page_js_draws():
    """vezina-gcm.3 (V-25): page.js redraws #page; what it says is read out
    through a live region that stays, out of sight but not display: none."""
    page = shell.html({"error": "x"})
    region = f'<p id="{shell.ANNOUNCE_ID}" class="visually-hidden" role="status"></p>'
    assert f"</main>\n{region}\n</body>" in page
    assert f'document.getElementById("{shell.ANNOUNCE_ID}")' in (STATIC_DIR / "page.js").read_text()
    css = (STATIC_DIR / "style.css").read_text()
    rule = css[css.index(".visually-hidden,") : css.index("}", css.index(".visually-hidden,"))]
    assert "clip-path" in rule and "display" not in rule
