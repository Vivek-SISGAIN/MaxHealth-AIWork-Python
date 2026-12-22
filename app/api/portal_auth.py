"""
/api/v1/auth/* — Max sessions for users who signed in on the Broker Portal (.NET /api/auth/login).

The browser logs in against the .NET API itself, then hands the portal token here so Max can act
on the portal as that user (case creation, Ask Max actions) even from background jobs.
"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, Header
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.api.intake import agent_db, require_intake_key
from app.integrations import portal_session as ps

router = APIRouter()
secured = [Depends(require_intake_key)]


class SessionBody(BaseModel):
    access_token: str


@router.post("/session", dependencies=secured)
def portal_session(payload: SessionBody, db: Session = Depends(agent_db)):
    try:
        result = ps.register_token(db, payload.access_token)
    except ps.PortalLoginError as exc:
        return JSONResponse(status_code=exc.status, content={"message": str(exc)})
    db.commit()
    return {"success": True, "profile": result["profile"], "expiresAt": result["expires_at"]}


@router.get("/me", dependencies=secured)
def portal_me(x_user_id: Optional[str] = Header(default=None), db: Session = Depends(agent_db)):
    session = ps.get_session(db, x_user_id)
    if not session:
        return JSONResponse(status_code=401, content={"message": "Broker Portal session expired. Sign in again."})
    return {"profile": session["profile"], "expiresAt": session["expires_at"]}


@router.post("/logout", dependencies=secured)
def portal_logout(x_user_id: Optional[str] = Header(default=None), db: Session = Depends(agent_db)):
    ps.logout(db, x_user_id)
    db.commit()
    return {"success": True}
