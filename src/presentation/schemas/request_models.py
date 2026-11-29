from __future__ import annotations

from pydantic import BaseModel, Field


class ProofreadRequest(BaseModel):
    text: str
    # 省くと設定の `proofread_timeout_sec` を使う
    timeout_sec: float | None = Field(default=None, gt=0)


class FinalizeSessionRequest(BaseModel):
    session_id: str
    text: str


class SendToHerdrRequest(BaseModel):
    pane_id: str
    text: str
