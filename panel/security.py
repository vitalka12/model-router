from fastapi import Request
from starlette.responses import JSONResponse


ALLOWED_HOST = "127.0.0.1:8765"
ALLOWED_ORIGIN = "http://127.0.0.1:8765"


async def security_middleware(request: Request, call_next):
    response = None

    if request.headers.get("host") != ALLOWED_HOST:
        response = JSONResponse(
            {"detail": "Invalid host"}, status_code=403
        )

    elif request.client is None or request.client.host != "127.0.0.1":
        response = JSONResponse(
            {"detail": "Local access only"}, status_code=403
        )

    else:
        origin = request.headers.get("origin")

        if request.method not in {"GET", "HEAD"} and origin is not None and origin != ALLOWED_ORIGIN:
            response = JSONResponse(
                {"detail": "Invalid origin"}, status_code=403
            )

        elif request.method not in {"GET", "HEAD"}:
            allowed = (
                request.method == "POST"
                and request.url.path in {"/login", "/logout", "/providers/new", "/providers/edit", "/providers/state", "/providers/backup", "/models/state", "/models/configuration", "/models/tariff", "/providers/key", "/providers/key/delete", "/activity/security/stop", "/activity/security/resume", "/activity/approvals/decision", "/activity/settings/limit", "/activity/queue/cancel", "/activity/queue/priority", "/activity/network/install", "/activity/network/remove", "/activity/network/assign", "/activity/network/cancel", "/activity/settings/paid", "/activity/projects/create", "/activity/projects/rotate", "/activity/projects/state", "/activity/employees/create", "/activity/employees/update", "/activity/employees/state", "/activity/employees/cancel", "/activity/employees/parallel", "/activity/employees/memory/save", "/activity/employees/memory/update", "/activity/employees/memory/delete", "/activity/employees/message", "/activity/employees/message/task", "/activity/employees/dispatch", "/activity/employees/delegate", "/activity/timeweb/check", "/activity/timeweb/import", "/activity/timeweb/tariff", "/activity/timeweb/select", "/activity/executor/start", "/activity/executor/stop", "/activity/executor/restart", "/activity/executor/auto"}
            )

            if not allowed:
                response = JSONResponse(
                    {"detail": "Write operations disabled"},
                    status_code=405,
                )

            elif origin != ALLOWED_ORIGIN:
                response = JSONResponse(
                    {"detail": "Origin required"},
                    status_code=403,
                )

            elif request.headers.get(
                "content-type", ""
            ).split(";")[0] != "application/x-www-form-urlencoded":
                response = JSONResponse(
                    {"detail": "Invalid content type"},
                    status_code=415,
                )

            else:
                try:
                    length = int(
                        request.headers.get("content-length", "-1")
                    )
                except ValueError:
                    length = -1

                max_length = (
                    65536 if request.url.path in {
                        "/activity/network/assign",
                        "/providers/key",
                        "/activity/employees/memory/save",
                        "/activity/employees/memory/update",
                        "/activity/employees/message",
                    } else 4096
                )

                if not 0 <= length <= max_length:
                    response = JSONResponse(
                        {"detail": "Invalid request size"},
                        status_code=413,
                    )

    if response is None:
        response = await call_next(request)

    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "same-origin"

    response.headers["Content-Security-Policy"] = (
        "default-src 'none'; "
        "style-src 'self'; "
        "script-src 'self'; "
        "img-src 'self'; "
        "connect-src 'self'; "
        "frame-ancestors 'none'; "
        "base-uri 'none'; "
        "form-action 'self'"
    )

    return response








