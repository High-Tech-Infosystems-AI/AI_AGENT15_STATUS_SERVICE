"""Dummy settings so `app.core` imports without a .env (never real credentials)."""
import os
import tempfile

for _k, _v in {
    "APP_ENV": "dev", "DB_HOST": "127.0.0.1", "DB_PORT": "3306", "DB_NAME": "test",
    "DB_USER": "test", "DB_PASSWORD": "test", "REDIS_HOST": "127.0.0.1", "REDIS_PORT": "6399",
    "REDIS_DB": "0", "REDIS_PASSWORD": "", "CONSUL_ENABLED": "false",
    "AUTH_SERVICE_URL": "http://127.0.0.1:9/verify", "ACCESS_TOKEN_EXPIRE_HOURS": "1",
    "JWT_SECRET_KEY": "test", "JWT_ALGORITHM": "HS256", "BASE_URL": "http://127.0.0.1:9",
}.items():
    os.environ.setdefault(_k, _v)
os.environ.setdefault("LOG_FILE_PATH", os.path.join(tempfile.gettempdir(), "status_service_test_logs"))
