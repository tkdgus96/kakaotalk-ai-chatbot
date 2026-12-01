"""Post a deploy result to the KakaoTalk self-chat (REPORT_CHAT_ID) via bot_outbox.

Used by deploy/auto-deploy/auto-deploy.sh. Prints nothing and exits 0 when no
chat is configured, so a missing setting never fails a deploy.
"""

import sys

from dotenv import load_dotenv

load_dotenv()

from app.config import settings  # noqa: E402
from app.services.room_features import post_to_room  # noqa: E402

if __name__ == "__main__" and settings.report_chat_id and len(sys.argv) > 1:
    post_to_room(settings.report_chat_id, sys.argv[1])
