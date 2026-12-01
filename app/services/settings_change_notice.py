"""Email system administrators a before/after record of settings changes."""
from __future__ import annotations

import html
import logging
from typing import Any

from sqlalchemy.orm import Session

from app.models.owner import AccountType, Owner
from app.services.account_type_policy import is_system_administrator
from app.services.email_service import send_settings_change_email
from app.services.system_admin_seed import SYSTEM_ADMIN_EMAIL

logger = logging.getLogger(__name__)

_MAX_VALUE = 500


def display_value(value: Any) -> str:
    """Plain text for one setting value. Secrets are never passed in."""
    if value is None:
        return "(empty)"
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, (list, tuple)):
        parts = [str(item).strip() for item in value if str(item).strip()]
        return ", ".join(parts) if parts else "(empty)"
    text = str(value).strip()
    if not text:
        return "(empty)"
    if len(text) > _MAX_VALUE:
        return text[:_MAX_VALUE] + "…"
    return text


def changed_rows(
    pairs: list[tuple[str, Any, Any]],
) -> list[tuple[str, str, str]]:
    rows: list[tuple[str, str, str]] = []
    for label, before, after in pairs:
        previous = display_value(before)
        current = display_value(after)
        if previous == current:
            continue
        rows.append((label, previous, current))
    return rows


def system_admin_emails(db: Session) -> list[str]:
    """Active system administrator addresses, or the seeded admin email."""
    rows = (
        db.query(Owner)
        .filter(Owner.account_type == AccountType.PRIVATE, Owner.active.is_(True))
        .all()
    )
    found: list[str] = []
    seen: set[str] = set()
    for owner in rows:
        if not is_system_administrator(owner):
            continue
        email = str(owner.email or "").strip()
        key = email.lower()
        if not email or key in seen:
            continue
        seen.add(key)
        found.append(email)
    if found:
        return found
    fallback = str(SYSTEM_ADMIN_EMAIL or "").strip()
    return [fallback] if fallback else []


def _person_line(owner: Owner) -> str:
    name = " ".join(
        part.strip()
        for part in (str(owner.first_name or ""), str(owner.last_name or ""))
        if part and part.strip()
    ) or "Account"
    email = str(owner.email or "").strip() or "no email"
    return f"{name} ({email})"


def notify_settings_change(
    db: Session,
    *,
    actor: Owner,
    area: str,
    changes: list[tuple[str, Any, Any]],
    account: Owner | None = None,
) -> None:
    """Email each system administrator. A failed send does not undo the save."""
    rows = changed_rows(changes)
    if not rows:
        return
    subject_account = account or actor
    recipients = system_admin_emails(db)
    if not recipients:
        logger.warning("Settings change for owner %s has no system administrator email", actor.id)
        return

    actor_line = _person_line(actor)
    account_line = _person_line(subject_account)
    network_id = str(subject_account.zone_id or "").strip() or "(none)"
    detail_lines = [f"{label}\n  Before: {before}\n  After: {after}" for label, before, after in rows]
    plain = (
        f"{actor_line} changed {area}.\n\n"
        f"Account: {account_line}\n"
        f"Account id: {subject_account.id}\n"
        f"Network ID: {network_id}\n\n"
        + "\n\n".join(detail_lines)
        + "\n"
    )
    html_rows = "".join(
        "<tr>"
        f"<td style=\"padding:8px;border-bottom:1px solid #334155;\">{html.escape(label)}</td>"
        f"<td style=\"padding:8px;border-bottom:1px solid #334155;\">{html.escape(before)}</td>"
        f"<td style=\"padding:8px;border-bottom:1px solid #334155;\">{html.escape(after)}</td>"
        "</tr>"
        for label, before, after in rows
    )
    body_html = f"""<!DOCTYPE html>
<html lang="en">
<body style="font-family:system-ui,sans-serif;background:#0B0E11;color:#e2e8f0;padding:24px;">
  <div style="max-width:640px;margin:0 auto;background:#151a20;border:1px solid #334155;border-radius:8px;padding:24px;">
    <h1 style="color:#00E5D1;font-size:20px;margin:0 0 12px;">Settings changed</h1>
    <p style="margin:0 0 8px;">{html.escape(actor_line)} changed {html.escape(area)}.</p>
    <p style="color:#94a3b8;margin:0 0 16px;">
      Account: {html.escape(account_line)}<br>
      Account id: {html.escape(str(subject_account.id))}<br>
      Network ID: {html.escape(network_id)}
    </p>
    <table style="width:100%;border-collapse:collapse;font-size:14px;">
      <thead>
        <tr>
          <th align="left" style="padding:8px;border-bottom:1px solid #334155;">Setting</th>
          <th align="left" style="padding:8px;border-bottom:1px solid #334155;">Before</th>
          <th align="left" style="padding:8px;border-bottom:1px solid #334155;">After</th>
        </tr>
      </thead>
      <tbody>{html_rows}</tbody>
    </table>
  </div>
</body>
</html>"""
    subject = f"Settings changed — {actor_line}"
    for recipient in recipients:
        try:
            result = send_settings_change_email(
                to_email=recipient,
                subject=subject,
                plain=plain,
                html=body_html,
            )
        except Exception:
            logger.exception("Settings change email failed for %s", recipient)
            continue
        if result.get("delivery") == "logged":
            logger.info("Settings change for %s was not emailed:\n%s", recipient, plain)
