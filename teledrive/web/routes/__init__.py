from .auth_api import auth_api_bp
from .diagnostics_api import diagnostics_api_bp
from .files_api import files_api_bp
from .media import media_bp
from .pages import pages_bp
from .settings_api import settings_api_bp
from .telegram_api import telegram_api_bp
from .uploads_api import uploads_api_bp


def register_blueprints(app):
    app.register_blueprint(pages_bp)
    app.register_blueprint(auth_api_bp)
    app.register_blueprint(telegram_api_bp)
    app.register_blueprint(files_api_bp)
    app.register_blueprint(uploads_api_bp)
    app.register_blueprint(media_bp)
    app.register_blueprint(settings_api_bp)
    app.register_blueprint(diagnostics_api_bp)
