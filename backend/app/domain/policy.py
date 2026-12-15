"""Policy evaluation guards for dry-run modes and emergency kill switches."""

from __future__ import annotations

from dataclasses import dataclass

from app.config import Settings


@dataclass(frozen=True, slots=True)
class ExternalExecutionPolicy:
    """Immutable view of current external side-effect gates."""

    external_actions_paused: bool
    crm_dry_run: bool
    email_dry_run: bool
    llm_dry_run: bool

    @classmethod
    def from_settings(cls, settings: Settings) -> ExternalExecutionPolicy:
        return cls(
            external_actions_paused=settings.external_actions_paused,
            crm_dry_run=settings.crm_dry_run,
            email_dry_run=settings.email_dry_run,
            llm_dry_run=settings.llm_dry_run,
        )

    def can_execute_crm_write(self) -> bool:
        return not self.external_actions_paused

    def can_execute_email_send(self) -> bool:
        return not self.external_actions_paused
