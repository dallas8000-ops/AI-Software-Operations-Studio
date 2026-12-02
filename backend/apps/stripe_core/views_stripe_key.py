"""API to replace the portfolio's Stripe secret key from the Studio (portfolio owner only)."""

from __future__ import annotations

from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from apps.stripe_core.key_rotation import rotate_stripe_key
from apps.stripe_core.portfolio_register import is_portfolio_owner


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def rotate_key(request):
    """Body: ``newKey`` (required), ``saasKey`` (optional), ``dryRun`` (optional). Keys are never echoed back."""
    if not is_portfolio_owner(request.user):
        return Response({"error": "Only the portfolio owner can replace the Stripe key"}, status=status.HTTP_403_FORBIDDEN)
    try:
        result = rotate_stripe_key(
            request.user,
            str(request.data.get("newKey") or ""),
            saas_key=str(request.data.get("saasKey") or ""),
            dry_run=bool(request.data.get("dryRun")),
        )
    except ValueError as exc:
        return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    return Response(result)
