"""
Flask Web 应用（监控版）
"""
import os
from flask import Flask
from waitress import serve
from loguru import logger


MIN_SECRET_KEY_LENGTH = 32
INSECURE_SECRET_KEYS = {
    'dev-secret-key-change-in-production',
    'change_this_to_a_random_secret_key',
}


def _load_secret_key() -> str:
    """读取并校验 Web 会话签名密钥，拒绝缺失、占位值和过短密钥。"""
    secret_key = (os.getenv('SECRET_KEY') or '').strip()
    if (
        len(secret_key) < MIN_SECRET_KEY_LENGTH
        or secret_key in INSECURE_SECRET_KEYS
    ):
        raise RuntimeError(
            'SECRET_KEY must be set to a random value of at least '
            f'{MIN_SECRET_KEY_LENGTH} characters; generate one with '
            "`python -c 'import secrets; print(secrets.token_hex(32))'`"
        )
    return secret_key


def create_app(config_manager, db_manager, data_collector, market_monitor, alert_manager,
               liquidation_monitor=None):
    """创建 Flask 应用"""
    app = Flask(__name__)
    app.config.update(
        SECRET_KEY=_load_secret_key(),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE='Lax',
    )

    app.config['CONFIG_MANAGER'] = config_manager
    app.config['DB_MANAGER'] = db_manager
    app.config['DATA_COLLECTOR'] = data_collector
    app.config['MARKET_MONITOR'] = market_monitor
    app.config['ALERT_MANAGER'] = alert_manager
    app.config['LIQUIDATION_MONITOR'] = liquidation_monitor

    from web.routes import auth_bp, pages_bp, api_bp
    app.register_blueprint(auth_bp)
    app.register_blueprint(pages_bp)
    app.register_blueprint(api_bp)

    logger.info("Flask app created (monitor mode)")
    return app


def run_web_server(app, host='0.0.0.0', port=5000):
    logger.info(f"Starting Waitress web server on {host}:{port}")
    serve(app, host=host, port=port)
