"""Quality evidence the Studio measures itself: readiness score plus open sweep findings."""

from __future__ import annotations

from typing import Any

from apps.projects.models import Project
from apps.runs.models import PipelineRun

READY_SCORE = 75


def _grade(score: int | None) -> str | None:
    if score is None:
        return None
    for floor, letter in ((90, "A"), (80, "B"), (70, "C"), (60, "D")):
        if score >= floor:
            return letter
    return "F"


def latest_score(project: Project) -> int | None:
    run = (
        PipelineRun.objects.filter(project=project, status=PipelineRun.Status.COMPLETED)
        .order_by("-completed_at")
        .first()
    )
    if run and run.readiness_score is not None:
        return run.readiness_score
    return (project.scan_data or {}).get("lastReadinessScore")


def _open_counts(slug: str) -> dict[str, int]:
    from apps.stripe_core.models import SweepFinding

    open_findings = SweepFinding.objects.filter(app_slug=slug, status__in=("open", "needs_approval"))
    return {
        "fail": open_findings.filter(severity=SweepFinding.Severity.FAIL).count(),
        "warn": open_findings.filter(severity=SweepFinding.Severity.WARN).count(),
    }


def studio_project_quality(project: Project) -> dict[str, Any]:
    score = latest_score(project)
    findings = _open_counts(project.slug)
    if score is None:
        return {
            "linked": False,
            "connected": False,
            "status": "unavailable",
            "source": "studio",
            "message": "No measured readiness yet. Run a Full check on the Operations page.",
            "findings": findings,
        }
    unresolved = findings["fail"] > 0
    return {
        "linked": False,
        "connected": True,
        "status": "ready",
        "source": "studio",
        "score": score,
        "grade": _grade(score),
        "summary": f"Measured readiness {score}; {findings['fail']} open failure(s), {findings['warn']} warning(s).",
        "findings": findings,
        "drift": {
            "detected": unresolved,
            "commitsBehind": 0,
            "message": f"{findings['fail']} unresolved failure(s) from the portfolio sweep" if unresolved else "",
        },
    }


def studio_quality_summary(projects) -> dict[str, Any]:
    rows = [(p, latest_score(p), _open_counts(p.slug)) for p in projects]
    scores = [score for _, score, _ in rows if score is not None]
    return {
        "connected": True,
        "status": "ready",
        "source": "studio",
        "summary": {
            "totalProjects": len(rows),
            "scoredProjects": len(scores),
            "averageScore": round(sum(scores) / len(scores)) if scores else None,
            "documentationCoverage": None,
            "testCoverage": None,
            "driftedThisWeek": 0,
            "needsAttention": sum(1 for _, s, f in rows if s is None or s < READY_SCORE or f["fail"] > 0),
            "openFailures": sum(f["fail"] for _, _, f in rows),
            "openWarnings": sum(f["warn"] for _, _, f in rows),
        },
        "projects": [
            {"id": p.id, "name": p.name, "score": s, "framework": p.framework} for p, s, _ in rows
        ],
    }
