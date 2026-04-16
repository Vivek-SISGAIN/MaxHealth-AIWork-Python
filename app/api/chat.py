from typing import Optional
from fastapi import APIRouter, Depends, Body, HTTPException
from sqlalchemy.orm import Session
from app.database import get_sql_server_db
from app.chat.engine import process_chat
from pydantic import BaseModel, Field

router = APIRouter()

class ChatRequest(BaseModel):
    user_id: str = Field(..., description="AspNetUserID (used as chat session id)")
    message: Optional[str] = Field(default=None, description="User message")
    role: Optional[str] = Field(default=None, description="User role (broker/admin/super_admin)")
    user_code: Optional[str] = Field(default=None, description="User identifier/code")
    aspnet_user_id: Optional[str] = Field(default=None, description="AspNetUserID from dbo.User")
    service: Optional[str] = Field(default=None, description="Selected service key")


@router.post("/chat")
async def chat(
    user_id: Optional[str] = None,
    message: Optional[str] = None,
    role: Optional[str] = None,
    user_code: Optional[str] = None,
    service: Optional[str] = None,
    payload: Optional[ChatRequest] = Body(default=None),
    sql_server_db: Session = Depends(get_sql_server_db),
):

    if payload:
        user_id = payload.user_id
        message = payload.message
        role = payload.role
        user_code = payload.user_code or payload.aspnet_user_id or payload.user_id
        service = payload.service

    if not user_id:
        raise HTTPException(status_code=400, detail="user_id is required")

    return await process_chat(user_id, message, sql_server_db, role=role, user_code=user_code, service=service)
