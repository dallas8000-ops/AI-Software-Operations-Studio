"""API for the portfolio sweep: review findings, approve queued actions, trigger a sweep."""

from __future__ import annotations

from datetime import timedelta

from django.utils import timezone
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from apps.stripe_core.models import SweepFinding
from apps.stripe_core.portfolio_register import is_portfolio_owner
from apps.stripe_core.portfolio_sweep import (
    active_entries,
    approve_finding,
    dismiss_finding,
    run_app_step,
    run_deep_for_slug,
    run_discovery_step,
)

RECENTLY_RESOLVED_DAYS = 7


def _forbidden() -> Response:
    return Response({"error": "Only the portfolio owner can manage sweep findings"}, status=status.HTTP_403_FORBIDDEN)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def sweep_findings(request):
    if not is_portfolio_owner(request.user):
        return _forbidden()
    since = timezone.now() - timedelta(days=RECENTLY_RESOLVED_DAYS)
    active = SweepFinding.objects.filter(
        status__in=[SweepFinding.Status.OPEN, SweepFinding.Status.NEEDS_APPROVAL]
    ).order_by("-severity", "app_slug", "check_id")
    resolved = SweepFinding.objects.filter(status=SweepFinding.Status.RESOLVED, resolved_at__gte=since)
    return Response(
        {
            "active": [f.to_dict() for f in active],
            "recentlyResolved": [f.to_dict() for f in resolved],
        }
    )


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def sweep_finding_approve(request, finding_id):
    if not is_portfolio_owner(request.user):
        return _forbidden()
    finding = SweepFinding.objects.filter(pk=finding_id).first()
    if finding is None:
        return Response({"error": "Finding not found"}, status=status.HTTP_404_NOT_FOUND)
    try:
        outcome = approve_finding(finding, request.user)
    except ValueError as exc:
        return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    if not outcome["ok"]:
        return Response({**outcome, "error": outcome["detail"], "finding": finding.to_dict()}, status=status.HTTP_502_BAD_GATEWAY)
    return Response({**outcome, "finding": finding.to_dict()})


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def sweep_finding_dismiss(request, finding_id):
    if not is_portfolio_owner(request.user):
        return _forbidden()
    finding = SweepFinding.objects.filter(pk=finding_id).first()
    if finding is None:
        return Response({"error": "Finding not found"}, status=status.HTTP_404_NOT_FOUND)
    dismiss_finding(finding)
    return Response({"finding": finding.to_dict()})


SWEEP_STEPS = ("plan", "discover", "app", "deep")


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def sweep_run(request):
    """Run one sweep step now. Nothing runs unless this is called.

    ``plan`` lists the app slugs; the caller then runs ``discover`` once and ``app`` (or ``deep``) per slug,
    one request each, so no single request has to wake every sleeping app.
    """
    if not is_portfolio_owner(request.user):
        return _forbidden()
    step = str(request.data.get("step") or "")
    if step not in SWEEP_STEPS:
        return Response({"error": f"step must be one of {', '.join(SWEEP_STEPS)}"}, status=status.HTTP_400_BAD_REQUEST)
    if step == "plan":
        return Response({"slugs": [str(e["projectSlug"]) for e in active_entries() if e.get("projectSlug")]})
    if step == "discover":
        return Response(run_discovery_step())
    slug = str(request.data.get("slug") or "")
    if not slug:
        return Response({"error": "slug is required"}, status=status.HTTP_400_BAD_REQUEST)
    return Response(run_app_step(slug) if step == "app" else run_deep_for_slug(slug))
