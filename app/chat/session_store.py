from typing import Dict, Optional
from pydantic import BaseModel, Field

class ChatState(BaseModel):
    user_id: Optional[str] = None
    role: Optional[str] = None
    user_code: Optional[str] = None
    user_name: Optional[str] = None
    service: Optional[str] = None
    data: dict = Field(default_factory=dict)

CHAT_SESSIONS: Dict[str, ChatState] = {}
