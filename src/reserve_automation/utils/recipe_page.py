"""Pull recipe text out of a web page, for feeding to an LLM.

Prefers schema.org Recipe JSON-LD (exact amounts, no page furniture) and falls
back to the visible text around the densest run of measurements. Returns None
for pages with no recipe on them (TikTok, Pinterest, bot walls, ...).
"""

import html
import json
import re

from bs4 import BeautifulSoup

# "22 ml", "¾ oz", "1 ½ ounces", "2 dashes", "1 part"
_MEASURE = re.compile(
    r"[\d¼½¾⅓⅔⅛⅜⅝⅞]\s*(?:fl\.?\s*)?"
    r"(?:oz|ounces?|ml|cl|dash(?:es)?|parts?|tsps?|teaspoons?|tbsps?|tablespoons?|cups?|barspoons?)\b",
    re.IGNORECASE,
)
# Fewer than this many measurements is prose about a drink, not a recipe.
_MIN_MEASURES = 2
# Text kept before the first measurement, so the recipe's heading comes along.
_LEAD_IN = 300
# Some pages are multi-MB of inlined data; don't parse an unbounded document.
_MAX_HTML = 4_000_000


def extract_recipe_text(page_html: str, max_chars: int = 4000) -> dict | None:
    """Return {"title": str, "text": str} for a recipe page, else None."""
    soup = BeautifulSoup(page_html[:_MAX_HTML], "html.parser")
    title = _clean(soup.title.get_text()) if soup.title else ""

    text = _json_ld_text(soup) or _visible_text(soup, max_chars)
    if not text:
        return None
    return {"title": title, "text": text[:max_chars]}


def _clean(value) -> str:
    """Collapse whitespace and undo entities/markup left inside JSON-LD strings."""
    text = re.sub(r"<[^>]+>", " ", html.unescape(str(value or "")))
    return re.sub(r"\s+", " ", text).strip()


def _as_list(value) -> list:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _find_recipes(node) -> list[dict]:
    """Every Recipe object in a JSON-LD document, however deeply nested (@graph etc.)."""
    if isinstance(node, list):
        return [r for item in node for r in _find_recipes(item)]
    if not isinstance(node, dict):
        return []
    if "Recipe" in _as_list(node.get("@type")):
        return [node]
    return [r for value in node.values() for r in _find_recipes(value)]


def _steps(node) -> list[str]:
    """Flatten recipeInstructions: a string, strings, HowToSteps or HowToSections."""
    if isinstance(node, list):
        return [s for item in node for s in _steps(item)]
    if isinstance(node, dict):
        if node.get("itemListElement"):
            return _steps(node["itemListElement"])
        node = node.get("text") or node.get("name")
    text = _clean(node)
    return [text] if text else []


def _json_ld_text(soup: BeautifulSoup) -> str:
    blocks = []
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            # strict=False: real sites put raw newlines inside JSON strings.
            recipes = _find_recipes(json.loads(script.get_text(), strict=False))
        except (ValueError, RecursionError):
            continue
        for recipe in recipes:
            ingredients = [_clean(i) for i in _as_list(recipe.get("recipeIngredient"))]
            # Some sites list bare names here; the visible text has the amounts.
            if len(_MEASURE.findall("\n".join(ingredients))) < _MIN_MEASURES:
                continue
            lines = [f"Recipe: {_clean(recipe.get('name'))}"]
            servings = ", ".join(_clean(y) for y in _as_list(recipe.get("recipeYield")))
            if servings:
                lines.append(f"Yield: {servings}")
            lines.append("Ingredients:")
            lines += [f"- {i}" for i in ingredients if i]
            steps = _steps(recipe.get("recipeInstructions"))
            if steps:
                lines.append("Instructions:")
                lines += [f"- {s}" for s in steps]
            blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def _visible_text(soup: BeautifulSoup, max_chars: int) -> str:
    for tag in soup(["script", "style", "noscript", "template", "svg", "nav", "footer", "form"]):
        tag.decompose()
    lines = (re.sub(r"\s+", " ", line).strip() for line in soup.get_text("\n").splitlines())
    text = "\n".join(line for line in lines if line)

    starts = [m.start() for m in _MEASURE.finditer(text)]
    if len(starts) < _MIN_MEASURES:
        return ""
    # Recipe blogs put the recipe at the bottom: keep the window holding the most
    # measurements rather than the top of the page.
    window = max_chars - _LEAD_IN
    best = max(starts, key=lambda s: sum(s <= other < s + window for other in starts))
    begin = max(0, best - _LEAD_IN)
    return text[begin:begin + max_chars]
