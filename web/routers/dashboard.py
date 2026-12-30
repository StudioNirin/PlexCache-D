"""Dashboard routes"""

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from web.config import templates
from web.services import get_operation_runner
from core.activity import _get_activity_retention_hours
from web.services.web_cache import get_dashboard_stats

router = APIRouter()


def _retention_label(hours: int) -> str:
    """Convert retention hours to a human-readable label."""
    if hours % 24 == 0 and hours >= 24:
        days = hours // 24
        return f"{days} day{'s' if days != 1 else ''}"
    return f"{hours} hour{'s' if hours != 1 else ''}"


@router.get("/", response_class=HTMLResponse)
def dashboard(request: Request):
    """Main dashboard page - loads instantly with skeleton, data fetched via HTMX"""
    operation_runner = get_operation_runner()

    # Only get operation status - stats will be lazy loaded
    op_status = operation_runner.get_status_dict()

    retention_hours = _get_activity_retention_hours()
    retention_label = _retention_label(retention_hours)

    return templates.TemplateResponse(
        request,
        "dashboard.html",
        {
            "page_title": "Dashboard",
            "op_status": op_status,
            "retention_label": retention_label
        }
    )


@router.post("/refresh-stats", response_class=HTMLResponse)
def refresh_stats(request: Request):
    """Force refresh dashboard stats and return updated container"""
    stats, cache_age, _ = get_dashboard_stats(use_cache=False)

    return templates.TemplateResponse(
        request,
        "partials/dashboard_stats_container.html",
        {
            "stats": stats,
            "cache_age": cache_age
        }
    )
