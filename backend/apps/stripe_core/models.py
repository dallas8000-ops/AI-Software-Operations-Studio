"""Persistent state for the portfolio sweep: one row per (app, check) problem."""

from __future__ import annotations

import uuid

from django.db import models


class SweepFinding(models.Model):
    class Status(models.TextChoices):
        OPEN = "open", "Open"
        NEEDS_APPROVAL = "needs_approval", "Needs approval"
        RESOLVED = "resolved", "Resolved"
        DISMISSED = "dismissed", "Dismissed"

    class Severity(models.TextChoices):
        WARN = "warn", "Warning"
        FAIL = "fail", "Failure"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    app_slug = models.CharField(max_length=120)
    app_name = models.CharField(max_length=200)
    check_id = models.CharField(max_length=160)
    severity = models.CharField(max_length=8, choices=Severity.choices, default=Severity.FAIL)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.OPEN)
    message = models.TextField(blank=True)

    # Only actions the sweep knows how to run (see portfolio_sweep.APPROVABLE_ACTIONS).
    proposed_action = models.CharField(max_length=60, blank=True)
    action_params = models.JSONField(default=dict, blank=True)
    repair_log = models.JSONField(default=list, blank=True)

    first_seen = models.DateTimeField()
    last_seen = models.DateTimeField()
    occurrences = models.PositiveIntegerField(default=1)
    resolved_at = models.DateTimeField(null=True, blank=True)
    decided_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-last_seen"]
        constraints = [
            models.UniqueConstraint(fields=["app_slug", "check_id"], name="unique_sweep_finding_per_check"),
        ]
        indexes = [models.Index(fields=["status", "last_seen"])]

    def __str__(self) -> str:
        return f"{self.app_slug}:{self.check_id} [{self.status}]"

    def to_dict(self) -> dict:
        return {
            "id": str(self.id),
            "appSlug": self.app_slug,
            "appName": self.app_name,
            "checkId": self.check_id,
            "severity": self.severity,
            "status": self.status,
            "message": self.message,
            "proposedAction": self.proposed_action,
            "repairLog": self.repair_log,
            "firstSeen": self.first_seen.isoformat(),
            "lastSeen": self.last_seen.isoformat(),
            "occurrences": self.occurrences,
            "resolvedAt": self.resolved_at.isoformat() if self.resolved_at else None,
        }
