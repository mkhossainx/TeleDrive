from flask import Blueprint, current_app

from ..helpers import container, ok, require_owner

diagnostics_api_bp = Blueprint("diagnostics_api", __name__)


@diagnostics_api_bp.get("/api/diagnostics")
def api_diagnostics():
    uid = require_owner()
    ctx = container()
    return ok({
        "diagnostics": ctx.diagnostics.snapshot(uid, current_app.config.get("MAX_CONTENT_LENGTH")),
    })


@diagnostics_api_bp.post("/api/diagnostics/clear")
def api_diagnostics_clear():
    require_owner()
    container().errors.clear()
    return ok({"cleared": True})


@diagnostics_api_bp.post("/api/selftest")
def api_selftest():
    uid = require_owner()
    ctx = container()
    return ok({
        "checks": ctx.diagnostics.run_selftest(uid),
        "errors": ctx.errors.snapshot(10),
    })
