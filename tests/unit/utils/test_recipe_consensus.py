"""Choosing between web versions of a recipe (utils/recipe_consensus.py).

The page sets are the real ones for "broken plane" (Dec 2026), where the model
choosing on its own picked the wrong version or drink size about 1 time in 3.
"""

import pytest

from reserve_automation.utils.recipe_consensus import (
    PageIngredient,
    PageRecipe,
    bar_measure,
    is_asked_for,
    one_drink,
    pick_version,
)


def recipe(url, servings=1, title="Broken Plane", **ounces):
    """PageRecipe from kind=oz for the listed servings; a trailing _dash key is dashes."""
    ingredients = []
    for kind, amount in ounces.items():
        unit = "dash" if kind.endswith("_dash") else "oz"
        amount, unit = one_drink(amount, unit, servings)
        ingredients.append(PageIngredient(kind=kind, name=kind, amount=amount, unit=unit))
    return PageRecipe({"url": url, "title": "", "text": ""}, title, ingredients, servings)


def equal_parts(url, oz, servings=1, **extra):
    return recipe(url, servings, gin=oz, nonino=oz, elderflower=oz, lemon=oz, **extra)


GARNISH = recipe("garnish", gin=1.5, maraschino=0.5, cynar=0.5, nonino=0.25, lemon=0.75, syrup=0.25)
COOKI = recipe("cooki", gin=1.5, maraschino=0.5, cynar=0.5, nonino=0.25, lemon=0.75, syrup=0.25)
BLINNER = recipe("blinner", gin=0.8, aperol=0.8, elderflower=0.8, lemon=0.8)
MIXPHD = recipe("mixphd", gin=1, aperol=1, elderflower=1, lemon=0.75)
ANCHOR = equal_parts("anchor", 0.75)
CASK = equal_parts("cask", 0.75)
BATCH = equal_parts("batch", 3.5, servings=4)
TASTING_TABLE = equal_parts("tasting table", 1.5, orange_bitters_dash=2)


@pytest.mark.parametrize("pages", [
    [GARNISH, ANCHOR, BATCH, TASTING_TABLE, COOKI],
    [GARNISH, COOKI, MIXPHD, BATCH, ANCHOR, TASTING_TABLE],
    [MIXPHD, BATCH, ANCHOR, BLINNER, GARNISH, CASK],
    [TASTING_TABLE, ANCHOR, BLINNER],
    [TASTING_TABLE, BATCH, BLINNER, GARNISH],
    [MIXPHD, BATCH, ANCHOR, BLINNER, GARNISH],
], ids=["identical pair", "3 v 2 v 1", "two aperol", "two sizes", "batch is the small one", "2 v 2 tie"])
def test_majority_ingredients_at_a_normal_size(pages):
    best, agreeing = pick_version("broken plane", pages)
    assert best.measured == {"gin": 0.75, "nonino": 0.75, "elderflower": 0.75, "lemon": 0.75}
    assert {r.page["url"] for r in agreeing} <= {"anchor", "batch", "cask", "tasting table"}


def test_no_two_pages_agree():
    """The version sharing most with the others wins, not the first search hit."""
    assert pick_version("broken plane", [BLINNER, TASTING_TABLE, GARNISH])[0] is TASTING_TABLE


def test_tie_goes_to_the_drink_asked_for_not_a_variation():
    honeyed = recipe("honeyed", title="Honeyed Old Fashioned", bourbon=2, honey=0.5)
    plain = recipe("plain", title="Old Fashioned Cocktail", rye=2, syrup=0.25)
    assert pick_version("old fashioned", [honeyed, plain])[0] is plain


def test_single_drink_page_preferred_over_a_batch():
    assert pick_version("broken plane", [BATCH, ANCHOR])[0] is ANCHOR


def test_optional_extra_is_the_same_drink():
    plain = recipe("plain", tequila=2, lime=1, orange=0.75)
    agave = recipe("agave", tequila=2, lime=1, orange=0.75, agave=0.25)
    best, agreeing = pick_version("margarita", [agave, plain, plain])
    assert best is plain
    assert len(agreeing) == 3


def test_pages_without_amounts_do_not_vote():
    assert pick_version("gin", [recipe("empty"), recipe("one", gin=2)]) is None
    assert pick_version("gin", []) is None


@pytest.mark.parametrize("oz, expected", [
    (0.875, 0.75), (0.8, 0.75), (22 / 30, 0.75), (22.5 / 30, 0.75), (35 / 30, 1.25),
    (1.5, 1.5), (0.25, 0.25), (0.17, 0.125), (0.02, 0.125),
])
def test_bar_measure(oz, expected):
    assert bar_measure(oz) == expected


@pytest.mark.parametrize("amount, unit, servings, expected", [
    (3.5, "oz", 4, (0.75, "oz")),
    (22, "ml", 1, (0.75, "oz")),
    (2, "Fluid Ounces", 1, (2, "oz")),
    (2, "fl. oz.", 1, (2, "oz")),
    (2, "cl", 1, (0.75, "oz")),
    (8, "dashes", 4, (2, "dash")),
    (1, "dash", 4, (1, "dash")),
    (None, "oz", 1, (None, "oz")),
    ("some", None, 1, (None, "")),
])
def test_one_drink(amount, unit, servings, expected):
    assert one_drink(amount, unit, servings) == expected


@pytest.mark.parametrize("query, name, text, expected", [
    ("broken plane", "Broken Plane", "Broken Plane", True),
    ("gin broken plane", "Broken Plane Cocktail", "Broken Plane Cocktail", True),
    ("justine doiron broken plane", "Broken Plane", "Broken Plane by Justine Doiron", True),
    ("margerita", "Margarita", "Margarita", True),
    ("classic margarita", "Margarita", "Margarita", True),
    ("broken plane", "Paper Plane", "Paper Plane", False),
    ("spicy margarita", "Margarita", "Margarita", False),
    ("zorblatt quimby fizz", "Zorblatt Quimby Fizz", "Gin Fizz", False),
])
def test_is_asked_for(query, name, text, expected):
    assert is_asked_for(query, {"title": "", "url": "", "text": text}, name) is expected
