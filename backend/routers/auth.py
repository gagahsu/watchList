from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel

from auth import (
    COOKIE_NAME, TOKEN_TTL_SECONDS,
    create_token, current_username, require_auth, verify_password, hash_password,
)
from database import get_db

router = APIRouter(prefix="/auth", tags=["auth"])


class LoginIn(BaseModel):
    username: str
    password: str


class PasswordChangeIn(BaseModel):
    current_password: str
    new_password: str


@router.post("/login")
def login(body: LoginIn, request: Request, response: Response):
    with get_db() as conn:
        row = conn.execute(
            "SELECT username, password_hash FROM users WHERE username=%s", (body.username,)
        ).fetchone()
    if not row or not verify_password(body.password, row["password_hash"]):
        raise HTTPException(status_code=401, detail="帳號或密碼錯誤")
    token = create_token(row["username"])
    response.set_cookie(
        COOKIE_NAME, token,
        max_age=TOKEN_TTL_SECONDS, httponly=True, samesite="lax", path="/",
        # https on Render is TLS-terminated at the proxy; uvicorn's
        # --proxy-headers (on by default) turns X-Forwarded-Proto into this
        # request's scheme, so this is "https" in prod, "http" for local dev.
        secure=request.url.scheme == "https",
    )
    return {"username": row["username"]}


@router.post("/logout")
def logout(response: Response):
    response.delete_cookie(COOKIE_NAME, path="/")
    return {"ok": True}


@router.get("/me")
def me(request: Request):
    username = current_username(request)
    return {"authenticated": username is not None, "username": username}


@router.post("/change-password")
def change_password(body: PasswordChangeIn, username: str = Depends(require_auth)):
    with get_db() as conn:
        row = conn.execute(
            "SELECT password_hash FROM users WHERE username=%s", (username,)
        ).fetchone()
        if not row or not verify_password(body.current_password, row["password_hash"]):
            raise HTTPException(status_code=401, detail="目前密碼錯誤")
        conn.execute(
            "UPDATE users SET password_hash=%s WHERE username=%s",
            (hash_password(body.new_password), username),
        )
    return {"ok": True}
