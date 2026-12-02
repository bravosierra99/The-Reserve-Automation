"""Decide which of several web versions of a cocktail recipe to trust.

The LLM copies each page's recipe out as written; everything that needs counting
or arithmetic happens here, because the local model got it wrong about one time
in three (picked a minority version, or the largest drink size).
"""

import difflib
import math
import re
from dataclasses import dataclass

# Unit -> oz. "part" has no real size; 1 oz keeps the ratio and is a sane drink.
_OZ = {"oz": 1, "ml": 1 / 30, "cl": 1 / 3, "tbsp": 0.5, "tsp": 1 / 6, "cup": 8, "part": 1}

# Spellings the LLM copies straight off pages instead of using the unit list.
_UNIT_ALIASES = {
    "ounce": "oz", "fl oz": "oz", "fluid ounce": "oz", "milliliter": "ml", "millilitre": "ml",
    "tablespoon": "tbsp", "teaspoon": "tsp", "dashe": "dash",
}

# Swapping one of four ingredients gives 3/5 (a different drink); one optional
# extra on top of three gives 3/4 (the same drink).
_SAME_VERSION = 0.7

_FILLER_WORDS = {
    "a", "an", "and", "the", "of", "with", "cocktail", "drink", "recipe",
    "classic", "best", "easy", "perfect", "homemade",
}


@dataclass
class PageIngredient:
    kind: str  # generic name used to compare pages: "gin", "amaro nonino"
    name: str
    amount: float | None  # for one drink
    unit: str
    notes: str = ""


@dataclass
class PageRecipe:
    page: dict  # {"url", "title", "text"}
    name: str
    ingredients: list[PageIngredient]
    servings: float = 1

    @property
    def measured(self) -> dict[str, float]:
        """Ingredients that define the drink (poured, not dashed), as {kind: oz}."""
        return {i.kind: i.amount for i in self.ingredients if i.unit == "oz" and i.amount}


def words(text: str) -> set[str]:
    return {w for w in re.findall(r"[^\W_]+", text.lower()) if len(w) > 1 or w.isdigit()}


def query_words(query: str) -> set[str]:
    return words(query) - _FILLER_WORDS


def matching(wanted: set[str], have: set[str]) -> set[str]:
    """The wanted words that occur in `have`, allowing for typos ("margerita")."""
    return {w for w in wanted if w in have or difflib.get_close_matches(w, have, n=1, cutoff=0.8)}


def is_asked_for(query: str, page: dict, name: str) -> bool:
    """Whether a page's recipe is for the cocktail the user typed.

    Most query words must be in the drink's name, or the rest must at least be on
    the page ("justine doiron broken plane"). Name words that aren't on the page
    don't count: given a made-up drink, the LLM relabelled a Gin Fizz with it.
    """
    wanted = query_words(query)
    on_page = words(f"{page['title']} {page['url']} {page['text']}")
    in_name = matching(wanted, words(name) & on_page)
    return bool(in_name) and (
        len(in_name) > len(wanted) / 2 or matching(wanted, on_page) == wanted
    )


def bar_measure(oz: float) -> float:
    """Snap to the 1/4 oz steps of a jigger (and of the create form); halfway goes down.

    Scaled batches and ml conversions land between steps: 0.875 and 22 ml are both 3/4 oz.
    """
    if oz < 0.25:
        return max(0.125, round(oz * 8) / 8)
    return math.ceil(oz * 4 - 0.5) / 4


def one_drink(amount, unit: str, servings: float) -> tuple[float | None, str]:
    """A page's amount scaled to one drink, with anything pourable in oz."""
    unit = re.sub(r"\s+", " ", (unit or "").lower().replace(".", "")).strip().removesuffix("s")
    unit = _UNIT_ALIASES.get(unit, unit)
    if isinstance(amount, bool) or not isinstance(amount, (int, float)) or amount <= 0:
        return None, unit
    amount = amount / servings
    if unit in _OZ:
        return bar_measure(amount * _OZ[unit]), "oz"
    return max(1, round(amount)), unit


def _similarity(a: PageRecipe, b: PageRecipe) -> float:
    kinds_a, kinds_b = set(a.measured), set(b.measured)
    return len(kinds_a & kinds_b) / len(kinds_a | kinds_b)


def _distance(a: PageRecipe, b: PageRecipe) -> float:
    """Total oz by which two recipes differ; an unshared dash or garnish counts a little."""
    poured = sum(
        abs(a.measured.get(k, 0) - b.measured.get(k, 0)) for k in set(a.measured) | set(b.measured)
    )
    extras = {i.kind for i in a.ingredients} ^ {i.kind for i in b.ingredients}
    return poured + 0.1 * len(extras)


def pick_version(
    query: str, recipes: list[PageRecipe]
) -> tuple[PageRecipe, list[PageRecipe]] | None:
    """(the recipe to use, every recipe that agrees with it), or None if there are none.

    Pages vote by ingredients, whatever the amounts. Within the biggest group the
    most central page wins: a real recipe from one page, never a blend of several.
    """
    recipes = [r for r in recipes if len(r.measured) >= 2]
    if not recipes:
        return None

    def support(recipe: PageRecipe):
        group = [o for o in recipes if _similarity(recipe, o) >= _SAME_VERSION]
        return (
            len(group),
            # Tied: "Old Fashioned" beats "Honeyed Old Fashioned"...
            sum(query_words(o.name) <= query_words(query) for o in group),
            # ...then the version sharing the most ingredients with the other pages.
            round(sum(_similarity(recipe, o) for o in recipes), 6),
        )

    leader = max(recipes, key=support)
    agreeing = [o for o in recipes if _similarity(leader, o) >= _SAME_VERSION]
    best = min(
        agreeing,
        key=lambda r: (
            # Rounded so float noise can't decide a tie.
            round(sum(_distance(r, o) for o in agreeing), 6),
            sum(r.measured.values()),  # the smaller drink
            r.servings != 1,  # steps that need no scaling
            len(r.page["text"]),  # a recipe card rather than an article
        ),
    )
    return best, agreeing
