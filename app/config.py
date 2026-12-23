import os
from dotenv import load_dotenv
load_dotenv()
TMS_BASE_URL = os.getenv('TMS_BASE_URL', 'https://d2fx6o52qv8n2b.cloudfront.net').rstrip('/')
TMS_API_KEY = os.getenv('TMS_API_KEY', '')
EVAL_ENABLED = os.getenv('EVAL_ENABLED', 'false').lower() == 'true'
DATABASE_PATH = os.getenv('DATABASE_PATH', './data/ndr_rescue.db')
ADDRESS_ENCRYPTION_KEY = os.getenv("ADDRESS_ENCRYPTION_KEY", "")
