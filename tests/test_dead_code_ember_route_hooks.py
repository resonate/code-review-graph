"""Dead code: Ember route hooks are not dead code, ordinary helpers still are (round 15).

``Route.extend({...})`` members such as ``model`` and ``beforeModel`` are called by the
framework. A route file that ``app/router.js`` does not name (an abstract base route)
used to list them as ``no_callers``. Query-side only: ``refactor.py`` is not built in.
"""

from pathlib import Path

from tests.test_dead_code_ember_conventions import EMBER, _dead

ROUTER = "Router.map(function () {\n  this.route('dashboard');\n  this.route('resGPT');\n});\n"

BASE_ROUTE = (
    "import Route from '@ember/routing/route';\n"
    "export default Route.extend({\n"
    "  model: function (params) { return params; },\n"
    "  beforeModel() { return 1; },\n"
    "  afterModel() { return 2; },\n"
    "  setupController(controller, model) { controller.set('model', model); },\n"
    "  willTransition: function () { return true; },\n"
    "  orphanHelper() { return 3; },\n"
    "});\n"
)


def test_hooks_of_undeclared_route_not_reported_but_helper_is(tmp_path: Path) -> None:
    dead = _dead(tmp_path, {
        **EMBER, "app/router.js": ROUTER, "app/routes/abstract/base-list.js": BASE_ROUTE,
    })
    for hook in ("model", "beforeModel", "afterModel", "setupController", "willTransition"):
        assert hook not in dead, hook
    assert "orphanHelper" in dead


def test_hook_name_outside_routes_still_reported(tmp_path: Path) -> None:
    dead = _dead(tmp_path, {
        **EMBER, "app/router.js": ROUTER,
        "app/utils/thing.js": "export function model() { return 1; }\n",
    })
    assert "model" in dead


def test_hooks_need_an_ember_app(tmp_path: Path) -> None:
    dead = _dead(tmp_path, {"app/routes/abstract/base-list.js": BASE_ROUTE})
    assert "beforeModel" in dead


def test_camel_case_route_name_matches_kebab_file(tmp_path: Path) -> None:
    src = "export default class ResGptRoute {\n  openDialog() {}\n}\n"
    dead = _dead(tmp_path, {**EMBER, "app/router.js": ROUTER, "app/routes/res-gpt.js": src})
    assert "openDialog" not in dead
