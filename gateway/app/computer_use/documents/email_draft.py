"""Local standards-compliant Email Draft (.eml) creator (NEVER sends mail automatically)."""

from __future__ import annotations

import json
import mimetypes
import time
import uuid
from email.message import EmailMessage
from pathlib import Path
from typing import Any

from app.security.workspace_jail import WorkspaceJail
from app.workspace import WORKSPACE


class LocalEmailDraftBuilder:
    """Creates reviewable .eml email drafts inside the workspace without sending them."""

    def __init__(self, *, workspace_root: Path | None = None) -> None:
        self._workspace_root = Path(workspace_root or WORKSPACE).resolve()
        self._jail = WorkspaceJail(self._workspace_root)

    def create_draft(
        self,
        *,
        rel_path: str,
        to_address: str,
        subject: str,
        body: str,
        from_address: str = "operator@localhost",
        attachments: list[str] | None = None,
    ) -> dict[str, Any]:
        target = self._jail.resolve_path(rel_path)
        if target.suffix.lower() != ".eml":
            target = target.with_suffix(".eml")
        target.parent.mkdir(parents=True, exist_ok=True)

        msg = EmailMessage()
        msg["From"] = from_address.strip()
        msg["To"] = to_address.strip()
        msg["Subject"] = subject.strip()[:300]
        msg["X-Unsent"] = "1"
        msg["X-AI-OS-Draft-Status"] = "draft_not_sent_requires_human_confirmation"
        msg.set_content(body)

        attached_names: list[str] = []
        for att_rel in attachments or []:
            att_path = self._jail.resolve_path(att_rel)
            if not att_path.is_file():
                raise FileNotFoundError(f"Attachment not found in workspace: {att_rel}")
            ctype, _ = mimetypes.guess_type(str(att_path))
            maintype, subtype = (ctype or "application/octet-stream").split("/", 1)
            msg.add_attachment(att_path.read_bytes(), maintype=maintype, subtype=subtype, filename=att_path.name)
            attached_names.append(att_path.name)

        target.write_bytes(msg.as_bytes())
        draft_id = f"eml_{uuid.uuid4().hex[:10]}"
        meta = {
            "draft_id": draft_id,
            "path": str(target),
            "relative_path": target.relative_to(self._workspace_root).as_posix(),
            "to": to_address.strip(),
            "subject": subject.strip()[:300],
            "attachments": attached_names,
            "sent": False,
            "status": "draft_created_pending_human_review",
            "created_at": round(time.time(), 3),
            "size_bytes": target.stat().st_size,
        }
        meta_path = target.with_suffix(".draft.json")
        meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")
        return meta
