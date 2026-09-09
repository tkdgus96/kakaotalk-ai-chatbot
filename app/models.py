from pydantic import BaseModel
from typing import Literal


class KakaoMsg(BaseModel):
    room_id: int
    room: str
    msg: str
    sender: str
    is_command: bool
    # Stable KakaoTalk user id, only available on the Iris webhook path. `sender`
    # is a nickname this room's members change daily, so identity-keyed features
    # (per-user facts, memory opt-out) prefer this when it's present.
    user_id: int | None = None


class OutboxAckRequest(BaseModel):
    status: Literal["SENT", "FAILED"]
