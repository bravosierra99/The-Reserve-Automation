"""Recipe text extraction from web pages (utils/recipe_page.py) and its fetch wrapper."""

import json

import httpx
import pytest

from reserve_automation.llm.tool_executor import ToolExecutor
from reserve_automation.utils.recipe_page import extract_recipe_text

# IP literal: the SSRF check resolves hosts, and this needs no DNS.
PUBLIC_URL = "http://93.184.216.34/broken-plane"


def json_ld_page(data, body="<p>Blog chatter</p>"):
    return (
        "<html><head><title>Broken Plane | Example</title>"
        f'<script type="application/ld+json">{json.dumps(data)}</script>'
        f"</head><body>{body}</body></html>"
    )


BATCH_RECIPE = {
    "@type": ["Recipe", "NewsArticle"],
    "name": "Broken Plane",
    "recipeYield": ["4", "4 servings"],
    "recipeIngredient": ["3.5 oz Amaro Nonino", "3.5 oz gin (like Hendrick&#8217;s)"],
    "recipeInstructions": [
        {"@type": "HowToSection", "itemListElement": [{"@type": "HowToStep", "text": "Shake."}]},
        {"@type": "HowToStep", "text": "Strain."},
    ],
}


class TestExtractRecipeText:
    def test_json_ld_preferred_over_visible_text(self):
        page = extract_recipe_text(json_ld_page(
            {"@context": "https://schema.org", "@graph": [{"@type": "WebPage"}, BATCH_RECIPE]},
            body="<p>Sidebar: 2 oz rum, 1 oz lime</p>",
        ))
        assert page["title"] == "Broken Plane | Example"
        assert "Yield: 4, 4 servings" in page["text"]
        assert "- 3.5 oz Amaro Nonino" in page["text"]
        assert "Hendrick’s" in page["text"]
        assert "- Shake.\n- Strain." in page["text"]
        assert "rum" not in page["text"]

    def test_json_ld_without_amounts_falls_back_to_visible_text(self):
        page = extract_recipe_text(json_ld_page(
            {"@type": "Recipe", "name": "Broken Plane", "recipeIngredient": ["Gin", "Amaro Nonino"]},
            body="<li>22 ml Gin</li><li>22 ml Amaro Nonino</li>",
        ))
        assert "22 ml Amaro Nonino" in page["text"]

    def test_broken_json_ld_is_ignored(self):
        html = (
            '<script type="application/ld+json">{not json</script>'
            "<ul><li>¾ oz Gin</li><li>¾ oz Amaro Nonino</li></ul>"
        )
        assert "¾ oz Amaro Nonino" in extract_recipe_text(html)["text"]

    def test_plain_html_drops_scripts_and_nav(self):
        page = extract_recipe_text(
            "<title>Broken Plane</title><nav>Home 1 oz</nav><script>var x = '9 oz';</script>"
            "<p>22,5 ml Gin</p><p>22,5 ml Amaro Nonino</p>"
        )
        assert "22,5 ml Gin\n22,5 ml Amaro Nonino" in page["text"]
        assert "Home" not in page["text"]
        assert "9 oz" not in page["text"]

    def test_long_page_keeps_the_recipe_not_the_top(self):
        story = "<p>In 1 oz of summer nostalgia, my grandmother...</p>" + "<p>filler text</p>" * 2000
        page = extract_recipe_text(
            f"{story}<h2>Ingredients</h2><p>¾ oz Gin</p><p>¾ oz Amaro Nonino</p>{'<p>comment</p>' * 500}",
            max_chars=1000,
        )
        assert len(page["text"]) <= 1000
        assert "Ingredients\n¾ oz Gin\n¾ oz Amaro Nonino" in page["text"]

    @pytest.mark.parametrize("html", [
        "",
        "<html><body>Log in to TikTok</body></html>",
        "<p>This Paper Plane riff by a 2025 influencer is delicious.</p>",
    ])
    def test_page_without_a_recipe(self, html):
        assert extract_recipe_text(html) is None


class TestFetchRecipePage:
    @staticmethod
    def executor(handler):
        executor = ToolExecutor()
        executor.http_client = httpx.Client(
            transport=httpx.MockTransport(handler), follow_redirects=False, timeout=30.0
        )
        return executor

    def test_returns_text_and_uses_the_short_timeout(self):
        seen = []

        def handler(request):
            seen.append(request.extensions["timeout"]["read"])
            return httpx.Response(200, text=json_ld_page(BATCH_RECIPE))

        page = self.executor(handler).fetch_recipe_page(PUBLIC_URL, timeout=5.0)
        assert page["url"] == PUBLIC_URL
        assert "Amaro Nonino" in page["text"]
        assert seen == [5.0]

    def test_web_fetch_keeps_its_output_and_default_timeout(self):
        seen = []

        def handler(request):
            seen.append(request.extensions["timeout"]["read"])
            return httpx.Response(200, text='<img src="https://x.example/bottle.jpg">')

        result = self.executor(handler).execute("web_fetch", {"url": PUBLIC_URL})
        assert result["images"] == ["https://x.example/bottle.jpg"]
        assert seen == [30.0]

    def test_http_error_is_reported(self):
        page = self.executor(lambda r: httpx.Response(403, text="no")).fetch_recipe_page(PUBLIC_URL)
        assert set(page) == {"error"}

    @pytest.mark.parametrize("url", ["http://127.0.0.1/", "http://192.168.86.2:1234/v1/models", "file:///etc/passwd"])
    def test_internal_url_never_requested(self, url):
        requests = []
        page = self.executor(lambda r: requests.append(r)).fetch_recipe_page(url)
        assert "error" in page
        assert requests == []

    def test_redirect_to_internal_url_rejected(self):
        requests = []

        def handler(request):
            requests.append(str(request.url))
            return httpx.Response(302, headers={"location": "http://169.254.169.254/latest"})

        page = self.executor(handler).fetch_recipe_page(PUBLIC_URL)
        assert "error" in page
        assert requests == [PUBLIC_URL]
