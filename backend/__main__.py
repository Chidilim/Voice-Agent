import os
from pathlib import Path

from dotenv import load_dotenv
import uvicorn

from .app import create_app

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / '.env')
app = create_app(ROOT, api_key=os.getenv('OPENAI_API_KEY', ''), model=os.getenv('OPENAI_REALTIME_MODEL', 'gpt-realtime-2.1'))

if __name__ == '__main__':
    uvicorn.run(app, host='127.0.0.1', port=int(os.getenv('PORT', '3000')), ws_max_size=65536)
