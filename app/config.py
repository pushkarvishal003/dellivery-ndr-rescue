import os
from dotenv import load_dotenv
load_dotenv()
TMS_BASE_URL = os.getenv('TMS_BASE_URL', 'https://d2fx6o52qv8n2b.cloudfront.net').rstrip('/')
TMS_API_KEY = os.getenv('TMS_API_KEY', '')
EVAL_ENABLED = os.getenv('EVAL_ENABLED', 'false').lower() == 'true'
DATABASE_PATH = os.getenv('DATABASE_PATH', './data/ndr_rescue.db')
ADDRESS_ENCRYPTION_KEY = os.getenv("ADDRESS_ENCRYPTION_KEY", "")
WHATSAPP_PHONE_HASH_SECRET = os.getenv("WHATSAPP_PHONE_HASH_SECRET", "")
WHATSAPP_APP_SECRET = os.getenv("WHATSAPP_APP_SECRET", "").strip()
WHATSAPP_WEBHOOK_VERIFY_TOKEN = os.getenv("WHATSAPP_WEBHOOK_VERIFY_TOKEN", "").strip()
REMINDER_TIMEOUT_SECONDS = int(os.getenv("NDR_REMINDER_TIMEOUT_SECONDS", "3600"))
REMINDER_BATCH_SIZE = int(os.getenv("REMINDER_BATCH_SIZE", "100"))
REMINDER_MAX_ATTEMPTS = int(os.getenv("REMINDER_MAX_ATTEMPTS", "3"))
REMINDER_POLL_INTERVAL_SECONDS = int(
    os.getenv("REMINDER_POLL_INTERVAL_SECONDS", "5")
)
REMINDER_RATE_LIMIT_RETRY_SECONDS = int(
    os.getenv("REMINDER_RATE_LIMIT_RETRY_SECONDS", "60")
)
REMINDER_PROVIDER_IDEMPOTENT = (
    os.getenv("REMINDER_PROVIDER_IDEMPOTENT", "false").lower() == "true"
)

OPERATOR_AUTH_ENABLED = os.getenv("OPERATOR_AUTH_ENABLED", "false").lower() == "true"
OPERATOR_USERNAME = os.getenv("OPERATOR_USERNAME", "")
OPERATOR_PASSWORD_HASH = os.getenv("OPERATOR_PASSWORD_HASH", "")
OPERATOR_TOKEN_SECRET = os.getenv("OPERATOR_TOKEN_SECRET", "")
OPERATOR_TOKEN_TTL_SECONDS = int(os.getenv("OPERATOR_TOKEN_TTL_SECONDS", "28800"))
SQLITE_BUSY_TIMEOUT_MS = int(os.getenv("SQLITE_BUSY_TIMEOUT_MS", "5000"))
SQLITE_WAL = os.getenv("SQLITE_WAL", "true").lower() == "true"
LIVE_NDR_MAX_PAGES = int(os.getenv("LIVE_NDR_MAX_PAGES", "100"))
REMINDER_PROVIDER = os.getenv("REMINDER_PROVIDER", "").strip().lower()
REMINDER_PROVIDER_WEBHOOK_URL = os.getenv("REMINDER_PROVIDER_WEBHOOK_URL", "")
REMINDER_PROVIDER_API_KEY = os.getenv("REMINDER_PROVIDER_API_KEY", "")
ENVIRONMENT = os.getenv("ENVIRONMENT", "development").strip().lower()
CORS_ALLOWED_ORIGINS = [
    value.strip()
    for value in os.getenv("CORS_ALLOWED_ORIGINS", "").split(",")
    if value.strip()
]
OPERATOR_ADMIN_USERNAME = os.getenv("OPERATOR_ADMIN_USERNAME", "")
OPERATOR_ADMIN_PASSWORD_HASH = os.getenv("OPERATOR_ADMIN_PASSWORD_HASH", "")
RESCUE_COST_PER_SHIPMENT = float(os.getenv("RESCUE_COST_PER_SHIPMENT", "175"))
BRAND_CONFIG_JSON = os.getenv("BRAND_CONFIG_JSON", "{}")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "")
WEBHOOK_SIGNATURE_HEADER = os.getenv("WEBHOOK_SIGNATURE_HEADER", "X-Webhook-Signature")
WEBHOOK_TIMESTAMP_HEADER = os.getenv("WEBHOOK_TIMESTAMP_HEADER", "X-Webhook-Timestamp")
WEBHOOK_EVENT_ID_HEADER = os.getenv("WEBHOOK_EVENT_ID_HEADER", "X-Webhook-Event-ID")
WEBHOOK_REPLAY_WINDOW_SECONDS = int(os.getenv("WEBHOOK_REPLAY_WINDOW_SECONDS", "300"))
CHAT_VERIFICATION_MODE = os.getenv("CHAT_VERIFICATION_MODE", "demo").strip().lower()
CHAT_VERIFICATION_SECRET = os.getenv("CHAT_VERIFICATION_SECRET", "")
CHAT_TOKEN_SECRET = os.getenv("CHAT_TOKEN_SECRET", "")
CHAT_TOKEN_TTL_SECONDS = int(os.getenv("CHAT_TOKEN_TTL_SECONDS", "900"))

if REMINDER_TIMEOUT_SECONDS <= 0:
    raise ValueError("NDR_REMINDER_TIMEOUT_SECONDS must be greater than zero.")
if REMINDER_BATCH_SIZE <= 0:
    raise ValueError("REMINDER_BATCH_SIZE must be greater than zero.")
if REMINDER_MAX_ATTEMPTS <= 0:
    raise ValueError("REMINDER_MAX_ATTEMPTS must be greater than zero.")
if REMINDER_POLL_INTERVAL_SECONDS <= 0:
    raise ValueError("REMINDER_POLL_INTERVAL_SECONDS must be greater than zero.")
if REMINDER_RATE_LIMIT_RETRY_SECONDS <= 0:
    raise ValueError("REMINDER_RATE_LIMIT_RETRY_SECONDS must be greater than zero.")


def get_brand_config():
    import json
    try:
        value = json.loads(BRAND_CONFIG_JSON)
        return value if isinstance(value, dict) else {}
    except (json.JSONDecodeError, TypeError):
        return {}
