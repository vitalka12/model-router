from pathlib import Path
import json
import logging
import re
import secrets

import uvicorn

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, FileSystemLoader, select_autoescape
from starlette.concurrency import run_in_threadpool

from panel.catalog_management import (
    CatalogManagementService,
    CatalogValidationError,
    CatalogConflictError,
    CatalogNotFoundError,
    CatalogStaleError,
    CatalogKeyBindingError,
)

from panel.catalog_forms import (
    read_provider_form,
    provider_arguments,
    read_provider_edit_form,
    provider_edit_arguments,
    read_provider_transition_form,
    provider_transition_arguments,
    FormSizeError,
    MAX_SQLITE_INTEGER,
    parse_integer,
    read_catalog_form,
)

from src.agent_mailbox import MailboxError
from src.agent_permissions import PermissionDenied
from src.agent_runtime import (
    AgentBudgetError, AgentConflictError, AgentLimitError, AgentListError,
    AgentNotFoundError, AgentParentError, AgentRoleError, AgentTtlError,
)
from src.integration_gateway import GatewayError
from src.key_import import KeyImportError, describe_key_error
from src.mcp_installer import InstallerError
from src.owner_ipc import OwnerChannelUnavailable, OwnerClient
from src.paid_policy import PaidPolicyConflict
from src.runner_service import (
    RunnerAlreadyRunning, RunnerLockHeld, RunnerRestartTimeout,
    RunnerServiceError, RunnerSpawnFailed,
)
from src.shutdown import StaleShutdownState
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

from panel.security import security_middleware
from panel.dashboard import format_money
from router_mcp.config import RouterConfig, CONFIG_PATH
from panel.auth import (
    OwnerAuth,
    AUTH_PATH,
    COOKIE_NAME,
    SESSION_SECONDS,
)


PANEL_ROOT = Path(__file__).resolve().parent
HOST = "127.0.0.1"
PORT = 8765

LOGIN_CSRF_COOKIE = "model_router_login_csrf"

templates = Environment(
    loader=FileSystemLoader(
        PANEL_ROOT / "templates",
        encoding="utf-8-sig",
    ),
    autoescape=select_autoescape(["html", "xml"]),
)


def format_epoch(value):
    from datetime import datetime, timezone
    try:
        return datetime.fromtimestamp(int(value), timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    except (TypeError, ValueError, OverflowError, OSError):
        return "н/д"


def format_duration(value):
    try:
        seconds = max(0, int(value))
    except (TypeError, ValueError):
        return "н/д"
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours} ч {minutes:02d} мин {seconds:02d} с"


templates.filters["epoch"] = format_epoch
templates.filters["duration"] = format_duration


def panel_error(message, *, status_code=400, title="Ошибка",
                back_url="/providers", back_label="Назад"):
    return HTMLResponse(
        templates.get_template("error.html").render(
            title=title, message=message, back_url=back_url,
            back_label=back_label),
        status_code=status_code,
    )


def runner_error_page(error, status=None):
    if isinstance(error, RunnerAlreadyRunning):
        return panel_error("Исполнитель уже запущен. Остановите его или используйте «Перезапустить».",
                           status_code=409, title="Исполнитель не запущен",
                           back_url="/activity/executor", back_label="К исполнителю")
    if isinstance(error, RunnerLockHeld):
        return panel_error("Lock-файл удерживает другой процесс исполнителя. "
                           "Проверьте процессы python/pythonw и остановите зависший.",
                           status_code=409, title="Исполнитель не запущен",
                           back_url="/activity/executor", back_label="К исполнителю")
    if isinstance(error, RunnerSpawnFailed):
        detail = (status or {}).get("last_error") or str(error)
        if detail == "Owner command refused":
            detail = "процесс завершился до heartbeat"
        return panel_error("Дочерний процесс исполнителя не стартовал: "
                           + str(detail)[:300] + ". Проверьте журнал исполнителя.",
                           status_code=503, title="Исполнитель не запущен",
                           back_url="/activity/executor", back_label="К исполнителю")
    if isinstance(error, RunnerRestartTimeout):
        return panel_error("Исполнитель не остановился за отведённое время. "
                           "Проверьте heartbeat и lock-файл.",
                           status_code=409, title="Перезапуск не выполнен",
                           back_url="/activity/executor", back_label="К исполнителю")
    return panel_error("Некорректные параметры запуска исполнителя.",
                       status_code=400, title="Исполнитель не запущен",
                       back_url="/activity/executor", back_label="К исполнителю")


async def error_page_middleware(request, call_next):
    """Render short plain-text HTML errors as a normal panel page."""
    response = await call_next(request)
    if request.method == "HEAD" or response.status_code < 400:
        return response
    content_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
    if content_type != "text/html":
        return response
    if hasattr(response, "body"):
        body = response.body
    else:
        body = b"".join([chunk async for chunk in response.body_iterator])
    if not body or len(body) > 2048:
        headers = {k: v for k, v in response.headers.items()
                   if k.lower() != "content-length"}
        return HTMLResponse(content=body, status_code=response.status_code,
                            headers=headers)
    stripped = body.lstrip()
    if stripped[:9].lower() == b"<!doctype" or stripped[:5].lower() == b"<html":
        headers = {k: v for k, v in response.headers.items()
                   if k.lower() != "content-length"}
        return HTMLResponse(content=body, status_code=response.status_code,
                            headers=headers)
    path = request.url.path
    if path.startswith("/providers"):
        back_url = "/providers"
    elif path.startswith("/activity/"):
        back_url = "/activity/" + path.split("/")[2]
    else:
        back_url = "/"
    try:
        message = body.decode("utf-8")
    except UnicodeError:
        message = "Операция отклонена."
    return panel_error(message.strip()[:500], status_code=response.status_code,
                       title="Ошибка панели", back_url=back_url,
                       back_label="Назад")


EMPLOYEE_ERRORS = (
    AgentConflictError, AgentParentError, AgentNotFoundError, AgentRoleError,
    AgentListError, AgentBudgetError, AgentTtlError, AgentLimitError,
    PermissionDenied,
)

_EMPLOYEE_MESSAGES = (
    (AgentConflictError, 409, "Сотрудник с таким ID уже существует."),
    (AgentParentError, 400, "Руководитель не найден, отключён или превышает допустимые полномочия, модели или бюджет."),
    (AgentNotFoundError, 404, "Сотрудник не найден в этом проекте."),
    (AgentRoleError, 400, "Некорректная роль: нужен текст без управляющих символов, не более 128 символов."),
    (AgentListError, 400, "Некорректные модели или инструменты: только идентификаторы через запятую."),
    (AgentBudgetError, 400, "Некорректный бюджет сотрудника: целые копейки, не меньше уже израсходованного."),
    (AgentTtlError, 400, "Некорректный TTL: от 30 до 86400 секунд."),
    (AgentLimitError, 400, "Некорректные лимиты шагов, вызовов, времени или токенов."),
    (PermissionDenied, 403, "Недостаточно полномочий для этой операции с сотрудником."),
)


def employee_failure(error):
    """Concrete safe reason instead of a generic unavailable component."""
    for kind, status_code, message in _EMPLOYEE_MESSAGES:
        if isinstance(error, kind):
            return HTMLResponse(message, status_code=status_code)
    name = type(error).__name__
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", name):
        name = "InternalError"
    return HTMLResponse(f"Ошибка runtime сотрудников ({name}).", status_code=503)


def create_app(password_path=AUTH_PATH, auth=None, *, owner_transport=None):
    app = FastAPI(
        title="MODEL ROUTER",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        debug=False,
    )

    owner = auth if auth is not None else OwnerAuth(password_path)
    app.state.owner_auth = owner
    config = RouterConfig.load(CONFIG_PATH)
    controller = OwnerClient(owner_transport)
    app.state.dashboard = controller.group("dashboard")
    app.state.catalog = controller.group("catalog")
    app.state.catalog_management = controller.group("catalog_management")
    app.state.queue = controller.group("queue")
    app.state.installer = controller.group("installer")
    app.state.mailbox = controller.group("mailbox")
    app.state.projects = controller.group("projects")
    app.state.employees = controller.group("employees")
    app.state.runner = controller.group("runner")
    app.state.guardian = controller.group("guardian")
    app.state.timeweb = controller.group("timeweb")
    approvals = controller.group("approvals")
    shutdown = controller.group("shutdown")
    finance = controller.group("finance")
    keys = controller.group("keys")

    @app.exception_handler(OwnerChannelUnavailable)
    async def controller_unavailable(request, error):
        return HTMLResponse("Контроллер владельца недоступен.", status_code=503)

    app.middleware("http")(error_page_middleware)
    app.middleware("http")(security_middleware)

    app.mount(
        "/static",
        StaticFiles(directory=PANEL_ROOT / "static"),
        name="static",
    )

    def login_page(error="", status_code=200):
        csrf_token = secrets.token_urlsafe(32)

        response = HTMLResponse(
            templates.get_template("login.html").render(
                configured=owner.configured(),
                csrf_token=csrf_token,
                error=error,
            ),
            status_code=status_code,
        )

        response.set_cookie(
            LOGIN_CSRF_COOKIE,
            csrf_token,
            httponly=True,
            samesite="strict",
            max_age=600,
            path="/login",
        )

        return response

    @app.get("/login")
    async def login_form(request: Request):
        if owner.get_session(request.cookies.get(COOKIE_NAME)):
            return RedirectResponse("/", status_code=303)

        return login_page()

    @app.post("/login")
    async def login(request: Request):
        body = await request.body()

        if len(body) > 4096:
            return HTMLResponse("Invalid request size", status_code=413)

        form = await request.form()

        csrf_token = form.get("csrf_token", "")
        cookie_token = request.cookies.get(LOGIN_CSRF_COOKIE, "")

        if (
            not isinstance(csrf_token, str)
            or not isinstance(cookie_token, str)
            or len(csrf_token) != 43
            or len(cookie_token) != 43
            or not csrf_token.isascii()
            or not cookie_token.isascii()
            or not secrets.compare_digest(csrf_token, cookie_token)
        ):
            return login_page("Недействительный запрос.", 403)

        token, result = await run_in_threadpool(
            owner.login, form.get("password", "")
        )

        if result == "locked":
            return login_page(
                "Вход временно заблокирован. Повторите через 15 минут.",
                429,
            )

        if result != "success":
            return login_page("Вход не выполнен.", 401)

        owner.logout(request.cookies.get(COOKIE_NAME))

        response = RedirectResponse("/", status_code=303)

        response.set_cookie(
            COOKIE_NAME,
            token,
            httponly=True,
            samesite="strict",
            max_age=SESSION_SECONDS,
            path="/",
        )

        response.delete_cookie(LOGIN_CSRF_COOKIE, path="/login")

        return response

    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request):
        session = owner.get_session(
            request.cookies.get(COOKIE_NAME)
        )

        if session is None:
            return RedirectResponse("/login", status_code=303)

        return HTMLResponse(
            templates.get_template("index.html").render(
                csrf_token=session.csrf_token,
                dashboard=await run_in_threadpool(app.state.dashboard.get_snapshot),
                money=format_money,
                current="home",
                sections=panel_sections,
            )
        )

    panel_sections = {
        "tasks": "Задачи", "errors": "Ошибки", "finance": "Финансы",
        "statistics": "Статистика", "scores": "Оценки моделей",
        "analytics": "Аналитика", "memory": "Память", "queue": "Очередь выполнения",
        "network": "Локальная сеть", "localhost": "Локальный хост",
        "projects": "Внешние проекты", "employees": "ИИ-сотрудники",
        "executor": "Исполнитель",
        "approvals": "Согласование расходов",
        "timeweb": "Timeweb AI Gateway",
        "settings": "Настройки", "security": "Безопасность",
        "guardian": "Контроль Анны",
    }

    @app.get("/activity/{section}")
    async def activity_page(request: Request, section: str):
        session = owner.get_session(request.cookies.get(COOKIE_NAME))
        if session is None:
            return RedirectResponse("/login", status_code=303)
        if section not in panel_sections:
            return HTMLResponse("Раздел не найден", status_code=404)
        view = {}
        status = 200
        flash = ""
        new_secret = ""
        try:
            if section == "settings":
                settings_view = await run_in_threadpool(finance.settings_view)
                view["budget"] = settings_view["budget"]
                view["paid"] = settings_view["paid"]
                view["summary"] = [
                    ("Адрес", f"{HOST}:{PORT}"),
                    ("Суточный лимит", format_money(view["budget"]["limit_kopecks"])),
                    ("Финансовый часовой пояс", "Europe/Moscow"),
                    ("Срок разрешения, с", config.ttl_seconds),
                    ("Единица ставки", "Копейки за 1000 токенов"),
                    ("Согласование платных запросов", "Обязательно"),
                    ("Платные запросы",
                     "Разрешены" if view["paid"]["enabled"] else "Запрещены"),
                ]
            elif section == "projects":
                view = await run_in_threadpool(app.state.projects.status)
                new_secret = owner.consume_project_secret(
                    request.cookies.get(COOKIE_NAME))
                flash = {
                    "created": "Проект создан. Скопируйте секрет: повторно он не показывается.",
                    "rotated": "Секрет заменён. Скопируйте новый: старый больше не действует.",
                }.get(request.query_params.get("flash", ""), "")
            elif section == "employees":
                project = request.query_params.get("project", "cliner24")
                view = await run_in_threadpool(app.state.employees.status, project)
            elif section == "executor":
                project = request.query_params.get("project", "cliner24")
                view = await run_in_threadpool(app.state.runner.status)
                view["project_query"] = project
            elif section == "timeweb":
                view = await run_in_threadpool(app.state.timeweb.status)
            elif section == "guardian":
                project = request.query_params.get("project", "cliner24")
                report = await run_in_threadpool(
                    app.state.guardian.check, project)
                view = {
                    "columns": ["Уровень", "Код", "Сотрудник", "Детали"],
                    "rows": [[item["severity"], item["code"],
                              item.get("agent_id") or "—",
                              json.dumps(item.get("detail") or {}, ensure_ascii=False,
                                         sort_keys=True)]
                             for item in report["anomalies"]],
                    "summary": [
                        ("Сотрудники", report["agents"]),
                        ("Задачи", report["jobs"]),
                        ("Уведомления", len(report["notifications"])),
                    ],
                }
            elif section == "security":
                stopped, state_revision = await run_in_threadpool(shutdown.state)
                view["stopped"] = stopped
                view["state_revision"] = state_revision
                if stopped:
                    view["confirmation"] = owner.issue_resume_confirmation(
                        request.cookies.get(COOKIE_NAME), state_revision
                    )
                view["summary"] = [
                    ("Платное исполнение", "Заблокировано"),
                    ("Управление ключами", "Отдельный защищённый контур"),
                    ("Доступ", "Только локальный интерфейс владельца"),
                    ("Аварийное отключение", "Активно" if stopped else "Не активно"),
                ]
            else:
                view = await run_in_threadpool(app.state.dashboard.get_section, section)
            if section == "network":
                try:
                    view["installer"] = await run_in_threadpool(app.state.installer.status)
                except Exception:
                    view["installer"] = {"unavailable": True, "targets": []}
                try:
                    view["mailbox"] = await run_in_threadpool(app.state.mailbox.status)
                except Exception:
                    view["mailbox"] = {"unavailable": True, "tasks": [], "status": {}}
                flash = {
                    "installed": "MCP установлен. Перезапустите агентов, чтобы они подключились.",
                    "removed": "Запись MCP удалена из выбранных конфигураций.",
                    "partial": "Установка завершена с ошибками. Проверьте таблицу конфигураций.",
                    "assigned": "Задание поставлено в очередь. Агент заберёт его инструментом claim_agent_task.",
                    "cancelled": "Задание отменено.",
                }.get(request.query_params.get("flash", ""), "")
            elif section == "executor":
                flash = {
                    "started": "Исполнитель запускается. Статус обновится после первого heartbeat.",
                    "stopped": "Запрошена остановка. Текущая задача будет завершена безопасно.",
                    "restarted": "Исполнитель перезапущен.",
                    "auto": "Настройка автоматического восстановления сохранена.",
                }.get(request.query_params.get("flash", ""), "")
            elif section == "timeweb":
                flash = {
                    "checked": "Синтетическая проверка подключения выполнена. Реальный запрос не отправлялся.",
                    "imported": "Модели добавлены как неактивные и непроверенные. Активируйте их вручную.",
                    "tariff": "Тариф сохранён в копейках за 1000 токенов.",
                    "selected": "Автоматический выбор выполнен без исполнения запроса.",
                }.get(request.query_params.get("flash", ""), "")
        except Exception:
            log.exception("panel section failed: %s", section)
            status = 503
        return HTMLResponse(templates.get_template("activity.html").render(
            title=panel_sections[section], sections=panel_sections, current=section,
            csrf_token=session.csrf_token, view=view, flash=flash,
            new_secret=new_secret, unavailable=status == 503,
        ), status_code=status)

    @app.get("/providers", response_class=HTMLResponse)
    async def providers_page(request: Request):
        session = owner.get_session(
            request.cookies.get(COOKIE_NAME)
        )

        if session is None:
            return RedirectResponse("/login", status_code=303)

        catalog = await run_in_threadpool(
            app.state.catalog.get_providers
        )


        flash_message = ""

        if catalog["available"]:
            flash_message = owner.consume_flash(
                request.cookies.get(COOKIE_NAME)
            )

        return HTMLResponse(
            templates.get_template("providers.html").render(
                csrf_token=session.csrf_token,
                catalog=catalog,
                flash_message=flash_message,
            ),
            status_code=200 if catalog["available"] else 503,
        )


    @app.get("/models", response_class=HTMLResponse)
    async def models_page(request: Request):
        session = owner.get_session(
            request.cookies.get(COOKIE_NAME)
        )

        if session is None:
            return RedirectResponse("/login", status_code=303)

        provider_id = request.query_params.get("provider") or None
        level = request.query_params.get("level") or None

        if provider_id is not None and len(provider_id) > 256:
            return HTMLResponse(
                "Invalid provider filter", status_code=400
            )

        if level not in (None, "L1", "L2", "L3", "L4", "L5"):
            return HTMLResponse(
                "Invalid complexity level", status_code=400
            )

        catalog = await run_in_threadpool(
            app.state.catalog.get_models,
            provider_id,
            level,
        )

        return HTMLResponse(
            templates.get_template("models.html").render(
                csrf_token=session.csrf_token,
                catalog=catalog,
            ),
            status_code=200 if catalog["available"] else 503,
        )

    @app.get("/providers/new")
    async def new_provider_page(request: Request):
        session = owner.get_session(
            request.cookies.get(COOKIE_NAME)
        )

        if session is None:
            return RedirectResponse(
                "/login", status_code=303
            )

        return HTMLResponse(
            templates.get_template(
                "provider_new.html"
            ).render(
                csrf_token=session.csrf_token,
                error="",
            )
        )

    @app.post("/providers/new")
    async def create_provider(request: Request):
        token = request.cookies.get(COOKIE_NAME)
        session = owner.get_session(token)

        if session is None:
            return HTMLResponse(
                "Forbidden", status_code=403
            )

        try:
            form = await read_provider_form(request)

            if not owner.verify_csrf(
                token, form["csrf_token"]
            ):
                return HTMLResponse(
                    "Forbidden", status_code=403
                )

            arguments = provider_arguments(form)

            await run_in_threadpool(
                app.state.catalog_management.create_provider,
                **arguments,
            )

        except FormSizeError:
            return HTMLResponse(
                "Invalid request size",
                status_code=413,
            )

        except CatalogValidationError:
            return HTMLResponse(
                templates.get_template(
                    "provider_new.html"
                ).render(
                    csrf_token=session.csrf_token,
                    error="Проверьте параметры провайдера.",
                ),
                status_code=400,
            )

        except CatalogConflictError:
            return HTMLResponse(
                templates.get_template(
                    "provider_new.html"
                ).render(
                    csrf_token=session.csrf_token,
                    error="Конфликт записи в каталоге.",
                ),
                status_code=409,
            )

        except Exception:
            return HTMLResponse(
                "Catalog unavailable",
                status_code=503,
            )

        return RedirectResponse(
            "/providers", status_code=303
        )


    @app.get("/providers/edit")
    async def edit_provider_page(request: Request):
        session = owner.get_session(
            request.cookies.get(COOKIE_NAME)
        )

        if session is None:
            return RedirectResponse(
                "/login", status_code=303
            )

        ids = request.query_params.getlist("provider_id")

        if len(ids) != 1:
            return HTMLResponse(
                "Invalid provider ID",
                status_code=400,
            )

        try:
            provider = await run_in_threadpool(
                app.state.catalog_management.get_provider_for_edit,
                ids[0],
            )

        except CatalogValidationError:
            return HTMLResponse(
                "Invalid provider ID",
                status_code=400,
            )

        except CatalogNotFoundError:
            return HTMLResponse(
                "Provider not found",
                status_code=404,
            )

        except CatalogConflictError:
            return HTMLResponse(
                "Provider cannot be edited",
                status_code=409,
            )

        except Exception:
            return HTMLResponse(
                "Catalog unavailable",
                status_code=503,
            )

        def rubles(kopecks):
            whole, fraction = divmod(kopecks, 100)
            return f"{whole}.{fraction:02d}"

        allow_local = (
            provider["protocol"] == "ollama"
            and urlsplit(
                provider["base_url"] or ""
            ).hostname in (
                "localhost",
                "127.0.0.1",
                "::1",
            )
        )

        return HTMLResponse(
            templates.get_template(
                "provider_edit.html"
            ).render(
                csrf_token=session.csrf_token,
                provider=provider,
                allow_local=allow_local,
                daily_limit_rub=rubles(
                    provider["daily_limit_kopecks"]
                ),
                individual_limit_rub=rubles(
                    provider["individual_limit_kopecks"]
                ),
            )
        )

    async def provider_edit_error(
        session,
        form,
        message,
        status_code=400,
        reload_required=False,
    ):
        if not form:
            return HTMLResponse(
                templates.get_template(
                    "provider_edit_error.html"
                ).render(error=message),
                status_code=status_code,
            )

        try:
            provider = await run_in_threadpool(
                app.state.catalog_management.get_provider_for_edit,
                form["provider_id"],
            )
        except Exception:
            return HTMLResponse(
                templates.get_template(
                    "provider_edit_error.html"
                ).render(error=message),
                status_code=status_code,
            )

        provider = dict(provider)

        submitted_revision = form["catalog_revision"]

        if submitted_revision != str(
            provider["catalog_revision"]
        ):
            reload_required = True

        provider["catalog_revision"] = submitted_revision

        provider["name"] = form["name"][:128]
        provider["priority"] = form["priority"][:19]
        provider["timeout_seconds"] = (
            form["timeout_seconds"][:19]
        )

        if form["protocol"] in (
            "builtin",
            "openai_compatible",
            "openai_responses",
            "anthropic_messages",
            "google_gemini",
            "ollama",
        ):
            provider["protocol"] = form["protocol"]

        # Do not reflect an unvalidated submitted API URL.
        provider["base_url"] = ""

        return HTMLResponse(
            templates.get_template(
                "provider_edit.html"
            ).render(
                csrf_token=session.csrf_token,
                provider=provider,
                allow_local=form.get("allow_local") == "1",
                daily_limit_rub=form["daily_limit_rub"][:20],
                individual_limit_rub=(
                    form["individual_limit_rub"][:20]
                ),
                error=message + (
                    " Повторно укажите базовый адрес API, "
                    "если он необходим."
                ),
                reload_required=reload_required,
            ),
            status_code=status_code,
        )


    
    @app.post("/providers/edit")
    async def update_provider(request: Request):
        token = request.cookies.get(COOKIE_NAME)
        session = owner.get_session(token)

        if session is None:
            return HTMLResponse(
                "Forbidden",
                status_code=403,
            )

        form = None
        csrf_verified = False

        try:
            form = await read_provider_edit_form(
                request
            )

            if not owner.verify_csrf(
                token, form["csrf_token"]
            ):
                return HTMLResponse(
                    "Forbidden",
                    status_code=403,
                )

            csrf_verified = True

            arguments = provider_edit_arguments(form)

            await run_in_threadpool(
                app.state.catalog_management.update_provider,
                **arguments,
            )

        except FormSizeError:
            return HTMLResponse(
                "Invalid request size",
                status_code=413,
            )

        except CatalogValidationError:
            return await provider_edit_error(
                session,
                form if csrf_verified else None,
                (
                    "Проверьте параметры провайдера. "
                    "Суммы должны быть указаны без "
                    "пробелов и символа рубля. "
                    "Лимит запроса не должен "
                    "превышать дневной лимит."
                ),
                status_code=400,
            )

        except CatalogNotFoundError:
            return await provider_edit_error(
                session,
                None,
                "Провайдер не найден или недоступен.",
                status_code=404,
            )

        except CatalogStaleError:
            return await provider_edit_error(
                session,
                form,
                (
                    "Конфигурация была изменена. "
                    "Загрузите актуальную версию."
                ),
                status_code=409,
                reload_required=True,
            )

        except CatalogKeyBindingError:
            return await provider_edit_error(
                session,
                form,
                (
                    "Изменение протокола или адреса API "
                    "запрещено, пока у провайдера "
                    "сохранён API-ключ."
                ),
                status_code=409,
            )

        except CatalogConflictError:
            return await provider_edit_error(
                session,
                form,
                "Конфликт записи в каталоге.",
                status_code=409,
                reload_required=True,
            )

        except Exception:
            return await provider_edit_error(
                session,
                None,
                "Каталог временно недоступен.",
                status_code=503,
            )

        owner.set_flash(token, "provider_updated")

        return RedirectResponse(
            "/providers",
            status_code=303,
        )

    def provider_state_error(message, status_code):
        return HTMLResponse(
            templates.get_template(
                "provider_state.html"
            ).render(
                provider=None,
                action=None,
                error=message,
            ),
            status_code=status_code,
        )

    @app.get("/providers/state")
    async def provider_state_page(request: Request):
        token = request.cookies.get(COOKIE_NAME)
        session = owner.get_session(token)

        if session is None:
            return RedirectResponse(
                "/login", status_code=303
            )

        ids = request.query_params.getlist(
            "provider_id"
        )
        actions = request.query_params.getlist(
            "action"
        )

        if len(ids) != 1 or len(actions) != 1:
            return provider_state_error(
                "Некорректные параметры запроса.",
                400,
            )

        provider_id = ids[0]
        action = actions[0]

        if action not in (
            "verify",
            "activate",
            "disable",
            "archive",
            "restore",
        ):
            return provider_state_error(
                "Неизвестное действие.",
                400,
            )

        try:
            provider = await run_in_threadpool(
                app.state.catalog_management
                .get_provider_for_transition,
                provider_id,
            )

        except CatalogValidationError:
            return provider_state_error(
                "Некорректный идентификатор.",
                400,
            )

        except CatalogNotFoundError:
            return provider_state_error(
                "Провайдер не найден.",
                404,
            )

        except CatalogConflictError:
            return provider_state_error(
                "Состояние провайдера недоступно.",
                409,
            )

        except Exception:
            return provider_state_error(
                "Каталог временно недоступен.",
                503,
            )

        if action not in provider["available_actions"]:
            return provider_state_error(
                "Действие недоступно для текущего состояния.",
                409,
            )

        return HTMLResponse(
            templates.get_template(
                "provider_state.html"
            ).render(
                provider=provider,
                action=action,
                csrf_token=session.csrf_token,
                error="",
            )
        )

    @app.post("/providers/state")
    async def provider_state_submit(request: Request):
        token = request.cookies.get(COOKIE_NAME)
        session = owner.get_session(token)

        if session is None:
            return HTMLResponse(
                "Access denied",
                status_code=403,
            )

        try:
            form = await read_provider_transition_form(
                request
            )

            if not owner.verify_csrf(
                token, form["csrf_token"]
            ):
                return HTMLResponse(
                    "Invalid CSRF token",
                    status_code=403,
                )

            arguments = provider_transition_arguments(
                form
            )

            result = await run_in_threadpool(
                app.state.catalog_management
                .transition_provider,
                **arguments,
            )

        except FormSizeError:
            return provider_state_error(
                "Превышен допустимый размер запроса.",
                413,
            )

        except CatalogValidationError:
            return provider_state_error(
                "Некорректные параметры операции.",
                400,
            )

        except CatalogNotFoundError:
            return provider_state_error(
                "Провайдер не найден.",
                404,
            )

        except CatalogStaleError:
            return provider_state_error(
                "Каталог изменился. Откройте действие заново.",
                409,
            )

        except CatalogConflictError:
            return provider_state_error(
                "Переход запрещен. Проверьте состояние "
                "провайдера, связанные модели "
                "и резервные ссылки.",
                409,
            )

        except Exception:
            return provider_state_error(
                "Не удалось подтвердить результат операции. "
                "Проверьте актуальное состояние каталога "
                "перед повторной попыткой.",
                503,
            )

        owner.set_flash(
            token,
            "provider_" + result["action"],
        )

        return RedirectResponse(
            "/providers",
            status_code=303,
        )

    @app.get("/providers/backup")
    async def provider_backup_page(request: Request):
        session = owner.get_session(request.cookies.get(COOKIE_NAME))
        if session is None:
            return RedirectResponse("/login", status_code=303)
        ids = request.query_params.getlist("provider_id")
        if len(ids) != 1:
            return provider_state_error("Некорректный идентификатор.", 400)
        try:
            view = await run_in_threadpool(
                app.state.catalog_management.get_provider_backup, ids[0]
            )
        except CatalogValidationError:
            return provider_state_error("Некорректный идентификатор.", 400)
        except CatalogNotFoundError:
            return provider_state_error("Провайдер не найден.", 404)
        except Exception:
            return provider_state_error("Каталог недоступен.", 503)
        return HTMLResponse(templates.get_template("provider_backup.html").render(
            **view, csrf_token=session.csrf_token
        ))

    @app.post("/providers/backup")
    async def provider_backup_submit(request: Request):
        token = request.cookies.get(COOKIE_NAME)
        if owner.get_session(token) is None:
            return HTMLResponse("Access denied", status_code=403)
        try:
            form = await read_catalog_form(request, frozenset({
                "csrf_token", "provider_id", "backup_id", "catalog_revision", "confirmed",
            }))
            if not owner.verify_csrf(token, form["csrf_token"]):
                return HTMLResponse("Invalid CSRF token", status_code=403)
            if form["confirmed"] != "1":
                raise CatalogValidationError("Confirmation required")
            selected = form["backup_id"]
            if not selected:
                raise CatalogValidationError("Backup action required")
            backup_id = None if selected == "!remove" else selected
            revision = parse_integer(form["catalog_revision"], 0, MAX_SQLITE_INTEGER)
            await run_in_threadpool(
                app.state.catalog_management.update_provider_backup,
                form["provider_id"], backup_id, revision,
            )
        except FormSizeError:
            return provider_state_error("Превышен допустимый размер запроса.", 413)
        except CatalogValidationError:
            return provider_state_error("Некорректные параметры операции.", 400)
        except CatalogNotFoundError:
            return provider_state_error("Провайдер не найден.", 404)
        except CatalogStaleError:
            return provider_state_error("Каталог изменился. Откройте действие заново.", 409)
        except CatalogConflictError:
            return provider_state_error(
                "Связь не изменена. Проверьте архивные состояния и циклы в цепочке.", 409
            )
        except Exception:
            return provider_state_error(
                "Проверьте состояние связи перед повторной попыткой.", 503
            )
        owner.set_flash(token, "provider_backup_removed" if backup_id is None else "provider_backup_updated")
        return RedirectResponse("/providers", status_code=303)

    tariff_fields = ("input", "output", "cache_read", "cache_write", "reasoning")

    @app.get("/models/tariff")
    async def model_tariff_page(request: Request):
        session = owner.get_session(request.cookies.get(COOKIE_NAME))
        if session is None:
            return RedirectResponse("/login", status_code=303)
        ids = request.query_params.getlist("model_id")
        if len(ids) != 1:
            return provider_state_error("Некорректный идентификатор.", 400)
        try:
            model = await run_in_threadpool(app.state.catalog_management.get_tariff_form, ids[0])
        except CatalogValidationError:
            return provider_state_error("Некорректный идентификатор.", 400)
        except CatalogNotFoundError:
            return provider_state_error("Модель не найдена.", 404)
        except Exception:
            return provider_state_error("Каталог недоступен.", 503)
        return HTMLResponse(templates.get_template("model_tariff.html").render(
            model=model, csrf_token=session.csrf_token
        ))

    @app.post("/models/tariff")
    async def model_tariff_submit(request: Request):
        token = request.cookies.get(COOKIE_NAME)
        if owner.get_session(token) is None:
            return HTMLResponse("Access denied", status_code=403)
        try:
            form = await read_catalog_form(request, frozenset({
                "csrf_token", "model_id", "catalog_revision", "multiplier", *tariff_fields,
            }))
            if not owner.verify_csrf(token, form["csrf_token"]):
                return HTMLResponse("Invalid CSRF token", status_code=403)
            rates = tuple(parse_integer(form[field], 0, MAX_SQLITE_INTEGER) for field in tariff_fields)
            revision = parse_integer(form["catalog_revision"], 0, MAX_SQLITE_INTEGER)
            await run_in_threadpool(
                app.state.catalog_management.save_tariff,
                form["model_id"], rates, form["multiplier"], revision,
            )
        except FormSizeError:
            return provider_state_error("Превышен допустимый размер запроса.", 413)
        except CatalogValidationError:
            return provider_state_error("Некорректные параметры тарифа.", 400)
        except CatalogNotFoundError:
            return provider_state_error("Модель не найдена.", 404)
        except CatalogStaleError:
            return provider_state_error("Каталог изменился. Откройте форму заново.", 409)
        except CatalogConflictError:
            return provider_state_error("Тариф не сохранён. Проверьте ставки и состояние модели.", 409)
        except Exception:
            return provider_state_error("Проверьте тариф перед повторной попыткой.", 503)
        return RedirectResponse("/models", status_code=303)

    @app.get("/models/configuration")
    async def model_configuration_page(request: Request):
        session = owner.get_session(request.cookies.get(COOKIE_NAME))
        if session is None:
            return RedirectResponse("/login", status_code=303)
        ids = request.query_params.getlist("model_id")
        if len(ids) > 1:
            return provider_state_error("Некорректный идентификатор.", 400)
        try:
            view = await run_in_threadpool(
                app.state.catalog_management.get_model_form, ids[0] if ids else None
            )
        except CatalogValidationError:
            return provider_state_error("Некорректный идентификатор.", 400)
        except CatalogNotFoundError:
            return provider_state_error("Модель не найдена.", 404)
        except CatalogConflictError:
            return provider_state_error("Архивную конфигурацию нельзя редактировать.", 409)
        except Exception:
            return provider_state_error("Каталог недоступен.", 503)
        return HTMLResponse(templates.get_template("model_configuration.html").render(
            **view, csrf_token=session.csrf_token
        ))

    @app.post("/models/configuration")
    async def model_configuration_submit(request: Request):
        token = request.cookies.get(COOKIE_NAME)
        if owner.get_session(token) is None:
            return HTMLResponse("Access denied", status_code=403)
        try:
            form = await read_catalog_form(request, frozenset({
                "csrf_token", "model_id", "provider_id", "name", "api_model_id",
                "complexity_level", "context_window_tokens", "max_output_tokens",
                "capabilities", "priority", "catalog_revision",
            }))
            if not owner.verify_csrf(token, form["csrf_token"]):
                return HTMLResponse("Invalid CSRF token", status_code=403)
            await run_in_threadpool(
                app.state.catalog_management.save_model,
                model_id=form["model_id"],
                provider_id=form["provider_id"] or None,
                name=form["name"],
                api_model_id=form["api_model_id"],
                complexity_level=form["complexity_level"],
                context_window_tokens=parse_integer(form["context_window_tokens"], 0, MAX_SQLITE_INTEGER),
                max_output_tokens=parse_integer(form["max_output_tokens"], 0, MAX_SQLITE_INTEGER),
                capabilities=tuple(value.strip() for value in form["capabilities"].splitlines() if value.strip()),
                priority=parse_integer(form["priority"], 0, 1000000),
                expected_revision=parse_integer(form["catalog_revision"], 0, MAX_SQLITE_INTEGER),
            )
        except FormSizeError:
            return provider_state_error("Превышен допустимый размер запроса.", 413)
        except CatalogValidationError:
            return provider_state_error("Некорректные параметры модели.", 400)
        except CatalogNotFoundError:
            return provider_state_error("Модель или провайдер не найдены.", 404)
        except CatalogStaleError:
            return provider_state_error("Каталог изменился. Откройте форму заново.", 409)
        except CatalogConflictError:
            return provider_state_error("Конфигурация модели не сохранена.", 409)
        except Exception:
            return provider_state_error("Проверьте конфигурацию перед повторной попыткой.", 503)
        return RedirectResponse("/models", status_code=303)

    @app.get("/models/state")
    async def model_state_page(request: Request):
        session = owner.get_session(request.cookies.get(COOKIE_NAME))
        if session is None:
            return RedirectResponse("/login", status_code=303)
        ids = request.query_params.getlist("model_id")
        if len(ids) != 1:
            return provider_state_error("Некорректный идентификатор.", 400)
        try:
            model, actions = await run_in_threadpool(
                app.state.catalog_management.get_model_state, ids[0]
            )
        except CatalogValidationError:
            return provider_state_error("Некорректный идентификатор.", 400)
        except CatalogNotFoundError:
            return provider_state_error("Модель не найдена.", 404)
        except Exception:
            return provider_state_error("Каталог недоступен.", 503)
        return HTMLResponse(templates.get_template("model_state.html").render(
            model=model, actions=actions, csrf_token=session.csrf_token
        ))

    @app.post("/models/state")
    async def model_state_submit(request: Request):
        token = request.cookies.get(COOKIE_NAME)
        if owner.get_session(token) is None:
            return HTMLResponse("Access denied", status_code=403)
        try:
            form = await read_catalog_form(request, frozenset({
                "csrf_token", "model_id", "action", "catalog_revision", "confirmed",
            }))
            if not owner.verify_csrf(token, form["csrf_token"]):
                return HTMLResponse("Invalid CSRF token", status_code=403)
            if form["confirmed"] != "1":
                raise CatalogValidationError("Confirmation required")
            revision = parse_integer(form["catalog_revision"], 0, MAX_SQLITE_INTEGER)
            await run_in_threadpool(
                app.state.catalog_management.transition_model,
                form["model_id"], form["action"], revision,
            )
        except FormSizeError:
            return provider_state_error("Превышен допустимый размер запроса.", 413)
        except CatalogValidationError:
            return provider_state_error("Некорректные параметры операции.", 400)
        except CatalogNotFoundError:
            return provider_state_error("Модель не найдена.", 404)
        except CatalogStaleError:
            return provider_state_error("Каталог изменился. Откройте действие заново.", 409)
        except CatalogConflictError:
            return provider_state_error("Переход состояния недоступен.", 409)
        except Exception:
            return provider_state_error("Проверьте состояние модели перед повторной попыткой.", 503)
        return RedirectResponse("/models", status_code=303)

    @app.get("/providers/key")
    async def provider_key_page(request: Request):
        session = owner.get_session(request.cookies.get(COOKIE_NAME))
        if session is None:
            return RedirectResponse("/login", status_code=303)
        ids = request.query_params.getlist("provider_id")
        try:
            if len(ids) != 1:
                raise CatalogValidationError("Invalid ID")
            provider_id = CatalogManagementService.validate_id(ids[0])
            status = await run_in_threadpool(keys.provider_key_status, provider_id)
            storage = await run_in_threadpool(keys.key_storage_status)
        except CatalogValidationError:
            return provider_state_error("Некорректный идентификатор.", 400)
        except KeyError:
            return provider_state_error("Провайдер не найден.", 404)
        except Exception:
            storage = {"backend": "недоступен", "dpapi_available": False,
                       "dpapi_selftest": False, "vault_exists": False,
                       "vault_writable": False, "vault_path": "недоступен"}
        return HTMLResponse(templates.get_template("provider_key.html").render(
            provider=status, storage=storage, csrf_token=session.csrf_token))

    @app.post("/providers/key")
    async def provider_key_save(request: Request):
        token = request.cookies.get(COOKIE_NAME)
        session = owner.get_session(token)
        if session is None:
            return HTMLResponse("Access denied", status_code=403)
        provider_id = ""
        try:
            form = await read_catalog_form(request, frozenset({
                "csrf_token","provider_id","key","replace","confirmed",
            }), max_bytes=65536, optional={"replace"})
            if not owner.verify_csrf(token, form["csrf_token"]):
                return panel_error("Сессия формы устарела. Вернитесь и откройте форму заново.",
                                   status_code=403)
            if form["confirmed"] != "1":
                return panel_error("Подтвердите запись ключа.", status_code=400)
            provider_id = CatalogManagementService.validate_id(form["provider_id"])
            replace = form.get("replace", "0") in {"1", "on", "true"}
            await run_in_threadpool(keys.import_key, provider_id, form["key"], replace)
        except FormSizeError:
            return panel_error("Превышен допустимый размер запроса.", status_code=413)
        except KeyImportError as error:
            message = describe_key_error(error)
            status_code = 503 if ("DPAPI" in message or "хранилище" in message) else 400
            back = ("/providers/key?provider_id=" + provider_id if provider_id
                    else "/providers")
            return panel_error(message, status_code=status_code,
                               title="Ключ не сохранён", back_url=back,
                               back_label="К форме ключа")
        except (CatalogValidationError, ValueError, KeyError):
            return panel_error(
                "Форма отправлена неполностью. Проверьте провайдера, ключ и подтверждение.",
                status_code=400, title="Ключ не сохранён", back_url="/providers")
        except Exception:
            return panel_error(
                "Защищённое хранилище ключей недоступно. Откройте форму ключа и проверьте диагностику защищённого хранилища.",
                status_code=503, title="Ключ не сохранён", back_url="/providers")
        return RedirectResponse("/providers/key?provider_id=" + provider_id, status_code=303)

    @app.post("/providers/key/delete")
    async def provider_key_delete(request: Request):
        token = request.cookies.get(COOKIE_NAME)
        if owner.get_session(token) is None:
            return HTMLResponse("Access denied", status_code=403)
        provider_id = ""
        try:
            form = await read_catalog_form(request, frozenset({
                "csrf_token","provider_id","confirmed",
            }))
            if not owner.verify_csrf(token, form["csrf_token"]):
                return panel_error("Сессия формы устарела. Вернитесь и откройте форму заново.",
                                   status_code=403)
            if form["confirmed"] != "1":
                return panel_error("Подтвердите удаление ключа.", status_code=400)
            provider_id = CatalogManagementService.validate_id(form["provider_id"])
            await run_in_threadpool(keys.delete_key, provider_id)
        except FormSizeError:
            return panel_error("Превышен допустимый размер запроса.", status_code=413)
        except KeyImportError as error:
            message = describe_key_error(error)
            back = ("/providers/key?provider_id=" + provider_id if provider_id
                    else "/providers")
            return panel_error(message, status_code=400,
                               title="Ключ не удалён", back_url=back,
                               back_label="К форме ключа")
        except (CatalogValidationError, ValueError, KeyError):
            return panel_error("Некорректные параметры удаления ключа.",
                               status_code=400, title="Ключ не удалён",
                               back_url="/providers")
        except Exception:
            return panel_error("Защищённое хранилище ключей недоступно.",
                               status_code=503, title="Ключ не удалён",
                               back_url="/providers")
        return RedirectResponse("/providers/key?provider_id=" + provider_id,
                                status_code=303)

    @app.get("/activity/finance/operation")
    async def financial_operation(request: Request):
        if owner.get_session(request.cookies.get(COOKIE_NAME)) is None:
            return RedirectResponse("/login", status_code=303)
        ids = request.query_params.getlist("operation_id")
        if len(ids) != 1:
            return provider_state_error("Некорректный идентификатор.", 400)
        try:
            return JSONResponse(await run_in_threadpool(finance.operation_status, ids[0]))
        except KeyError:
            return provider_state_error("Операция не найдена.", 404)
        except (ValueError, TypeError):
            return provider_state_error("Некорректный идентификатор.", 400)

    @app.post("/activity/settings/limit")
    async def update_daily_limit(request: Request):
        token = request.cookies.get(COOKIE_NAME)
        if owner.get_session(token) is None:
            return HTMLResponse("Access denied", status_code=403)
        try:
            form = await read_catalog_form(request, frozenset({
                "csrf_token", "financial_date", "expected_limit", "new_limit", "confirmed",
            }))
            if not owner.verify_csrf(token, form["csrf_token"]):
                return HTMLResponse("Invalid CSRF token", status_code=403)
            if form["confirmed"] != "1":
                raise CatalogValidationError("Confirmation required")
            expected = parse_integer(form["expected_limit"], 0, MAX_SQLITE_INTEGER)
            new = parse_integer(form["new_limit"], 0, 110000)
            await run_in_threadpool(finance.set_daily_limit, form["financial_date"], expected, new)
        except FormSizeError:
            return provider_state_error("Превышен допустимый размер запроса.", 413)
        except CatalogConflictError:
            return provider_state_error("Лимит изменился или операция заблокирована.", 409)
        except ValueError:
            return provider_state_error("Некорректный лимит.", 400)
        return RedirectResponse("/activity/settings", status_code=303)

    @app.post("/activity/settings/paid")
    async def update_paid_policy(request: Request):
        token = request.cookies.get(COOKIE_NAME)
        if owner.get_session(token) is None:
            return HTMLResponse("Access denied", status_code=403)
        try:
            form = await read_catalog_form(request, frozenset({
                "csrf_token", "enabled", "expected_revision", "confirmed",
            }))
            if not owner.verify_csrf(token, form["csrf_token"]):
                return HTMLResponse("Invalid CSRF token", status_code=403)
            if form["confirmed"] != "1" or form["enabled"] not in {"0", "1"}:
                raise CatalogValidationError("Confirmation required")
            revision = parse_integer(form["expected_revision"], 0, MAX_SQLITE_INTEGER)
            await run_in_threadpool(
                finance.set_paid_requests,
                form["enabled"] == "1", revision,
            )
        except FormSizeError:
            return HTMLResponse("Превышен допустимый размер запроса.", status_code=413)
        except (CatalogConflictError, PaidPolicyConflict):
            return provider_state_error(
                "Политика изменилась или платные запросы сейчас недоступны.", 409
            )
        except (CatalogValidationError, ValueError):
            return provider_state_error("Некорректные параметры политики.", 400)
        except Exception:
            return provider_state_error("Финансовый контроллер недоступен.", 503)
        return RedirectResponse("/activity/settings", status_code=303)

    @app.post("/activity/security/stop")
    async def emergency_stop_submit(request: Request):
        token = request.cookies.get(COOKIE_NAME)
        if owner.get_session(token) is None:
            return HTMLResponse("Access denied", status_code=403)
        try:
            form = await read_catalog_form(request, frozenset({"csrf_token", "confirmed", "state_revision"}))
            if not owner.verify_csrf(token, form["csrf_token"]):
                return HTMLResponse("Invalid CSRF token", status_code=403)
            if form["confirmed"] != "1":
                raise CatalogValidationError("Confirmation required")
            revision = parse_integer(form["state_revision"], 0, MAX_SQLITE_INTEGER)
            await run_in_threadpool(shutdown.trigger, revision)
        except FormSizeError:
            return provider_state_error("Превышен допустимый размер запроса.", 413)
        except StaleShutdownState:
            return provider_state_error("Состояние изменилось. Откройте форму заново.", 409)
        except CatalogValidationError:
            return provider_state_error("Подтвердите аварийное отключение.", 400)
        except Exception:
            return provider_state_error("Проверьте состояние аварийного отключения.", 503)
        return RedirectResponse("/activity/security", status_code=303)

    @app.post("/activity/security/resume")
    async def emergency_resume_submit(request: Request):
        token = request.cookies.get(COOKIE_NAME)
        if owner.get_session(token) is None:
            return HTMLResponse("Access denied", status_code=403)
        try:
            form = await read_catalog_form(request, frozenset({
                "csrf_token", "confirmation", "state_revision", "password", "confirmed",
            }))
            if not owner.verify_csrf(token, form["csrf_token"]):
                return HTMLResponse("Invalid CSRF token", status_code=403)
            revision = parse_integer(form["state_revision"], 1, MAX_SQLITE_INTEGER)
            if form["confirmed"] != "1":
                raise CatalogValidationError("Confirmation required")
            valid = await run_in_threadpool(
                owner.confirm_resume, token, form["confirmation"], revision, form["password"]
            )
            if not valid:
                return provider_state_error("Подтверждение отклонено. Откройте форму заново.", 403)
            await run_in_threadpool(shutdown.resume, revision)
        except FormSizeError:
            return provider_state_error("Превышен допустимый размер запроса.", 413)
        except StaleShutdownState:
            return provider_state_error("Состояние изменилось. Откройте форму заново.", 409)
        except CatalogValidationError:
            return provider_state_error("Некорректное подтверждение.", 400)
        except Exception:
            return provider_state_error("Проверьте состояние аварийной остановки.", 503)
        return RedirectResponse("/activity/security", status_code=303)

    @app.get("/activity/approvals/detail")
    async def approval_detail(request: Request):
        session = owner.get_session(request.cookies.get(COOKIE_NAME))
        if session is None:
            return RedirectResponse("/login", status_code=303)
        ids = request.query_params.getlist("approval_id")
        if len(ids) != 1:
            return provider_state_error("Некорректный идентификатор заявки.", 400)
        try:
            item = await run_in_threadpool(approvals.get_approval_status, ids[0])
        except KeyError:
            return provider_state_error("Заявка не найдена.", 404)
        except Exception:
            return provider_state_error("Заявка недоступна.", 503)
        return HTMLResponse(templates.get_template("approval_detail.html").render(
            item=item, csrf_token=session.csrf_token, money=format_money
        ))

    @app.post("/activity/approvals/decision")
    async def approval_decision(request: Request):
        token = request.cookies.get(COOKIE_NAME)
        if owner.get_session(token) is None:
            return HTMLResponse("Access denied", status_code=403)
        try:
            form = await read_catalog_form(request, frozenset({
                "csrf_token", "approval_id", "decision", "confirmed",
            }))
            if not owner.verify_csrf(token, form["csrf_token"]):
                return HTMLResponse("Invalid CSRF token", status_code=403)
            if form["confirmed"] != "1":
                raise CatalogValidationError("Confirmation required")
            approval_id = CatalogManagementService.validate_id(form["approval_id"])
            status = await run_in_threadpool(approvals.decide, approval_id, form["decision"])
            if status not in {"approved", "rejected"}:
                return provider_state_error("Заявку нельзя обработать в текущем состоянии.", 409)
        except FormSizeError:
            return provider_state_error("Превышен допустимый размер запроса.", 413)
        except ValueError:
            return provider_state_error("Некорректные параметры заявки.", 400)
        except KeyError:
            return provider_state_error("Заявка не найдена.", 404)
        except Exception:
            return provider_state_error("Проверьте актуальное состояние заявки.", 503)
        return RedirectResponse("/activity/approvals/detail?approval_id=" + approval_id, status_code=303)

    @app.post("/activity/queue/cancel")
    async def queue_cancel(request: Request):
        token = request.cookies.get(COOKIE_NAME)
        session = owner.get_session(token)
        if session is None:
            return HTMLResponse("Access denied", status_code=403)
        try:
            form = await read_catalog_form(request, {"csrf_token", "operation_id"})
            if not owner.verify_csrf(token, form["csrf_token"]):
                return HTMLResponse("Invalid CSRF token", status_code=403)
            operation_id = CatalogManagementService.validate_id(form["operation_id"])
            await run_in_threadpool(app.state.queue.cancel, operation_id)
        except FormSizeError:
            return HTMLResponse("Превышен допустимый размер запроса.", status_code=413)
        except EMPLOYEE_ERRORS as error:
            return employee_failure(error)
        except (CatalogValidationError, ValueError):
            return HTMLResponse("Некорректные параметры операции.", status_code=400)
        return RedirectResponse("/activity/queue", status_code=303)

    @app.post("/activity/queue/priority")
    async def queue_priority(request: Request):
        token = request.cookies.get(COOKIE_NAME)
        session = owner.get_session(token)
        if session is None:
            return HTMLResponse("Access denied", status_code=403)
        try:
            form = await read_catalog_form(request, {"csrf_token", "operation_id", "priority"})
            if not owner.verify_csrf(token, form["csrf_token"]):
                return HTMLResponse("Invalid CSRF token", status_code=403)
            operation_id = CatalogManagementService.validate_id(form["operation_id"])
            priority = parse_integer(form["priority"], 0, 1000000)
            await run_in_threadpool(app.state.queue.set_priority, operation_id, priority)
        except FormSizeError:
            return HTMLResponse("Превышен допустимый размер запроса.", status_code=413)
        except EMPLOYEE_ERRORS as error:
            return employee_failure(error)
        except (CatalogValidationError, ValueError):
            return HTMLResponse("Некорректные параметры операции.", status_code=400)
        return RedirectResponse("/activity/queue", status_code=303)

    def project_lists(value):
        if not isinstance(value, str) or len(value) > 4096:
            raise CatalogValidationError("Invalid list")
        return tuple(item.strip() for item in value.split(",") if item.strip())

    async def projects_page(session, view, new_secret=""):
        return HTMLResponse(templates.get_template("activity.html").render(
            title=panel_sections["projects"], sections=panel_sections,
            current="projects", csrf_token=session.csrf_token, view=view,
            new_secret=new_secret, unavailable=False,
        ))

    @app.post("/activity/projects/create")
    async def project_create(request: Request):
        token = request.cookies.get(COOKIE_NAME)
        session = owner.get_session(token)
        if session is None:
            return HTMLResponse("Access denied", status_code=403)
        try:
            form = await read_catalog_form(request, frozenset({
                "csrf_token", "project_id", "name", "scopes", "tools", "models",
                "agents", "budget", "memory", "confirmed",
            }))
            if not owner.verify_csrf(token, form["csrf_token"]):
                return HTMLResponse("Invalid CSRF token", status_code=403)
            if form["confirmed"] != "1":
                raise CatalogValidationError("Confirmation required")
            result = await run_in_threadpool(
                app.state.projects.create,
                form["project_id"], form["name"],
                scopes=project_lists(form["scopes"]),
                tools=project_lists(form["tools"]),
                models=project_lists(form["models"]),
                agents=project_lists(form["agents"]),
                budget_kopecks=parse_integer(form["budget"], 0, MAX_SQLITE_INTEGER),
                memory_scope=form["memory"],
            )
            owner.set_project_secret(token, result["secret"])
        except FormSizeError:
            return panel_error("Превышен допустимый размер запроса.", status_code=413,
                               title="Проект не создан", back_url="/activity/projects",
                               back_label="К проектам")
        except CatalogValidationError as error:
            return panel_error("Проект не создан: " + str(error)[:200]
                               + ". Проверьте поля и подтверждение.",
                               status_code=400, title="Проект не создан",
                               back_url="/activity/projects", back_label="К проектам")
        except GatewayError as error:
            return panel_error("Проект не создан: " + str(error)[:200],
                               status_code=400, title="Проект не создан",
                               back_url="/activity/projects", back_label="К проектам")
        except ValueError:
            return panel_error("Проект не создан: некорректные параметры (ID, бюджет или scope).",
                               status_code=400, title="Проект не создан",
                               back_url="/activity/projects", back_label="К проектам")
        except Exception:
            return panel_error("Шлюз проектов недоступен: owner-канал не ответил.",
                               status_code=503, title="Проект не создан",
                               back_url="/activity/projects", back_label="К проектам")
        return RedirectResponse("/activity/projects?flash=created", status_code=303)

    @app.post("/activity/projects/rotate")
    async def project_rotate(request: Request):
        token = request.cookies.get(COOKIE_NAME)
        session = owner.get_session(token)
        if session is None:
            return HTMLResponse("Access denied", status_code=403)
        try:
            form = await read_catalog_form(request, frozenset({"csrf_token","project_id","confirmed"}))
            if not owner.verify_csrf(token, form["csrf_token"]):
                return HTMLResponse("Invalid CSRF token", status_code=403)
            if form["confirmed"] != "1":
                raise CatalogValidationError("Confirmation required")
            result = await run_in_threadpool(app.state.projects.rotate, form["project_id"])
            owner.set_project_secret(token, result["secret"])
        except FormSizeError:
            return panel_error("Превышен допустимый размер запроса.", status_code=413,
                               title="Секрет не заменён", back_url="/activity/projects",
                               back_label="К проектам")
        except CatalogValidationError as error:
            return panel_error("Секрет не заменён: " + str(error)[:200]
                               + ". Подтвердите операцию.",
                               status_code=400, title="Секрет не заменён",
                               back_url="/activity/projects", back_label="К проектам")
        except GatewayError as error:
            return panel_error("Секрет не заменён: " + str(error)[:200],
                               status_code=400, title="Секрет не заменён",
                               back_url="/activity/projects", back_label="К проектам")
        except ValueError:
            return panel_error("Секрет не заменён: некорректный ID проекта.",
                               status_code=400, title="Секрет не заменён",
                               back_url="/activity/projects", back_label="К проектам")
        except Exception:
            return panel_error("Шлюз проектов недоступен: owner-канал не ответил.",
                               status_code=503, title="Секрет не заменён",
                               back_url="/activity/projects", back_label="К проектам")
        return RedirectResponse("/activity/projects?flash=rotated", status_code=303)

    @app.post("/activity/projects/state")
    async def project_state(request: Request):
        token = request.cookies.get(COOKIE_NAME)
        if owner.get_session(token) is None:
            return HTMLResponse("Access denied", status_code=403)
        try:
            form = await read_catalog_form(request, frozenset({
                "csrf_token","project_id","action","confirmed",
            }))
            if not owner.verify_csrf(token, form["csrf_token"]):
                return HTMLResponse("Invalid CSRF token", status_code=403)
            if form["confirmed"] != "1":
                raise CatalogValidationError("Confirmation required")
            if form["action"] == "revoke":
                await run_in_threadpool(app.state.projects.revoke, form["project_id"])
            elif form["action"] in {"enable", "disable"}:
                await run_in_threadpool(app.state.projects.set_active,
                                        form["project_id"], form["action"] == "enable")
            else:
                raise CatalogValidationError("Unknown action")
        except FormSizeError:
            return HTMLResponse("Превышен допустимый размер запроса.", status_code=413)
        except (CatalogValidationError, GatewayError, ValueError):
            return HTMLResponse("Некорректные параметры проекта.", status_code=400)
        except Exception:
            return HTMLResponse("Шлюз проектов недоступен.", status_code=503)
        return RedirectResponse("/activity/projects", status_code=303)

    def _diagnostic_id(request, name="project_id"):
        value = request.query_params.get(name, "")
        if not value or len(value) > 128:
            raise CatalogValidationError("Invalid identifier")
        return value

    @app.get("/activity/projects/check")
    async def project_check(request: Request):
        if owner.get_session(request.cookies.get(COOKIE_NAME)) is None:
            return RedirectResponse("/login", status_code=303)
        try:
            project_id = _diagnostic_id(request)
            return JSONResponse(await run_in_threadpool(
                app.state.projects.check, project_id))
        except (CatalogValidationError, ValueError):
            return panel_error("Некорректный ID проекта.", status_code=400,
                               title="Проверка недоступна",
                               back_url="/activity/projects", back_label="К проектам")
        except Exception:
            return panel_error("Проект не найден или owner-канал недоступен.",
                               status_code=404, title="Проверка недоступна",
                               back_url="/activity/projects", back_label="К проектам")

    @app.get("/activity/projects/budget")
    async def project_budget(request: Request):
        if owner.get_session(request.cookies.get(COOKIE_NAME)) is None:
            return RedirectResponse("/login", status_code=303)
        try:
            project_id = _diagnostic_id(request)
            return JSONResponse(await run_in_threadpool(
                app.state.projects.budget, project_id))
        except (CatalogValidationError, ValueError):
            return panel_error("Некорректный ID проекта.", status_code=400,
                               title="Бюджет недоступен",
                               back_url="/activity/projects", back_label="К проектам")
        except Exception:
            return panel_error("Проект не найден или owner-канал недоступен.",
                               status_code=404, title="Бюджет недоступен",
                               back_url="/activity/projects", back_label="К проектам")

    @app.get("/activity/employees/memory/list")
    async def employee_memory_list(request: Request):
        if owner.get_session(request.cookies.get(COOKIE_NAME)) is None:
            return RedirectResponse("/login", status_code=303)
        try:
            project_id = _diagnostic_id(request)
            scope = request.query_params.get("scope", "") or None
            if scope is not None and len(scope) > 128:
                raise CatalogValidationError("Invalid scope")
            return JSONResponse({"memory": await run_in_threadpool(
                app.state.employees.memory_list, project_id, scope)})
        except (CatalogValidationError, ValueError):
            return panel_error("Некорректные параметры памяти.", status_code=400,
                               title="Память недоступна",
                               back_url="/activity/employees", back_label="К сотрудникам")
        except Exception:
            return panel_error("Память сотрудников недоступна: owner-канал не ответил.",
                               status_code=503, title="Память недоступна",
                               back_url="/activity/employees", back_label="К сотрудникам")

    @app.get("/activity/employees/chat")
    async def employee_chat(request: Request):
        if owner.get_session(request.cookies.get(COOKIE_NAME)) is None:
            return RedirectResponse("/login", status_code=303)
        try:
            project_id = _diagnostic_id(request)
            agent_id = request.query_params.get("agent_id", "") or None
            if agent_id is not None and len(agent_id) > 128:
                raise CatalogValidationError("Invalid agent")
            return JSONResponse({"messages": await run_in_threadpool(
                app.state.employees.chat, project_id, agent_id)})
        except (CatalogValidationError, ValueError):
            return panel_error("Некорректные параметры чата.", status_code=400,
                               title="Чат недоступен",
                               back_url="/activity/employees", back_label="К сотрудникам")
        except Exception:
            return panel_error("Сообщения сотрудников недоступны: owner-канал не ответил.",
                               status_code=503, title="Чат недоступен",
                               back_url="/activity/employees", back_label="К сотрудникам")

    def network_targets(value):
        if not isinstance(value, str) or len(value) > 2048:
            raise CatalogValidationError("Invalid targets")
        targets = [item for item in value.split(",") if item]
        if len(targets) > 16:
            raise CatalogValidationError("Too many targets")
        for item in targets:
            if len(item) > 64:
                raise CatalogValidationError("Invalid target")
        return targets

    @app.post("/activity/network/install")
    async def network_install(request: Request):
        token = request.cookies.get(COOKIE_NAME)
        if owner.get_session(token) is None:
            return HTMLResponse("Access denied", status_code=403)
        try:
            form = await read_catalog_form(request, {"csrf_token", "targets", "confirmed"})
            if not owner.verify_csrf(token, form["csrf_token"]):
                return HTMLResponse("Invalid CSRF token", status_code=403)
            if form["confirmed"] != "1":
                raise CatalogValidationError("Confirmation required")
            result = await run_in_threadpool(
                app.state.installer.apply,
                network_targets(form["targets"]), confirmed=True,
            )
            flash = "partial" if result["errors"] else "installed"
        except FormSizeError:
            return HTMLResponse("Превышен допустимый размер запроса.", status_code=413)
        except (CatalogValidationError, InstallerError, ValueError):
            return HTMLResponse("Некорректные параметры установки.", status_code=400)
        except Exception:
            return HTMLResponse("Установка MCP недоступна.", status_code=503)
        return RedirectResponse("/activity/network?flash=" + flash, status_code=303)

    @app.post("/activity/network/remove")
    async def network_remove(request: Request):
        token = request.cookies.get(COOKIE_NAME)
        if owner.get_session(token) is None:
            return HTMLResponse("Access denied", status_code=403)
        try:
            form = await read_catalog_form(request, {"csrf_token", "targets", "confirmed"})
            if not owner.verify_csrf(token, form["csrf_token"]):
                return HTMLResponse("Invalid CSRF token", status_code=403)
            if form["confirmed"] != "1":
                raise CatalogValidationError("Confirmation required")
            result = await run_in_threadpool(
                app.state.installer.remove,
                network_targets(form["targets"]), confirmed=True,
            )
            flash = "partial" if result["errors"] else "removed"
        except FormSizeError:
            return HTMLResponse("Превышен допустимый размер запроса.", status_code=413)
        except (CatalogValidationError, InstallerError, ValueError):
            return HTMLResponse("Некорректные параметры удаления.", status_code=400)
        except Exception:
            return HTMLResponse("Удаление MCP недоступно.", status_code=503)
        return RedirectResponse("/activity/network?flash=" + flash, status_code=303)

    @app.post("/activity/network/assign")
    async def network_assign(request: Request):
        token = request.cookies.get(COOKIE_NAME)
        if owner.get_session(token) is None:
            return HTMLResponse("Access denied", status_code=403)
        try:
            form = await read_catalog_form(
                request, {"csrf_token", "to_agent", "goal", "confirmed"},
                max_bytes=65536,
            )
            if not owner.verify_csrf(token, form["csrf_token"]):
                return HTMLResponse("Invalid CSRF token", status_code=403)
            if form["confirmed"] != "1":
                raise CatalogValidationError("Confirmation required")
            if not form["to_agent"] or len(form["to_agent"]) > 128:
                raise CatalogValidationError("Invalid agent")
            goal = form["goal"].strip()
            if (not goal or len(goal) > 500
                    or len(goal.encode("utf-8")) > 1500):
                raise CatalogValidationError("Invalid goal")
            await run_in_threadpool(app.state.mailbox.assign, form["to_agent"], goal)
        except FormSizeError:
            return HTMLResponse("Превышен допустимый размер запроса.", status_code=413)
        except (CatalogValidationError, MailboxError, ValueError):
            return HTMLResponse("Некорректные параметры задания.", status_code=400)
        except Exception:
            return HTMLResponse("Почтовый ящик агентов недоступен.", status_code=503)
        return RedirectResponse("/activity/network?flash=assigned", status_code=303)

    @app.post("/activity/network/cancel")
    async def network_cancel(request: Request):
        token = request.cookies.get(COOKIE_NAME)
        if owner.get_session(token) is None:
            return HTMLResponse("Access denied", status_code=403)
        try:
            form = await read_catalog_form(request, {"csrf_token", "task_id", "confirmed"})
            if not owner.verify_csrf(token, form["csrf_token"]):
                return HTMLResponse("Invalid CSRF token", status_code=403)
            if form["confirmed"] != "1":
                raise CatalogValidationError("Confirmation required")
            task_id = CatalogManagementService.validate_id(form["task_id"])
            await run_in_threadpool(app.state.mailbox.cancel, task_id)
        except FormSizeError:
            return HTMLResponse("Превышен допустимый размер запроса.", status_code=413)
        except (CatalogValidationError, MailboxError, ValueError):
            return HTMLResponse("Некорректный идентификатор задания.", status_code=400)
        except Exception:
            return HTMLResponse("Почтовый ящик агентов недоступен.", status_code=503)
        return RedirectResponse("/activity/network?flash=cancelled", status_code=303)

    @app.post("/activity/employees/create")
    async def employee_create(request: Request):
        token = request.cookies.get(COOKIE_NAME)
        session = owner.get_session(token)
        if session is None:
            return HTMLResponse("Access denied", status_code=403)
        try:
            form = await read_catalog_form(request, frozenset({
                "csrf_token","project_id","agent_id","role","parent_id","models","tools",
                "budget","temporary","ttl","instructions","confirmed",
            }), max_bytes=32768, optional={"temporary", "instructions"})
            if not owner.verify_csrf(token, form["csrf_token"]):
                return HTMLResponse("Invalid CSRF token", status_code=403)
            if form["confirmed"] != "1":
                raise CatalogValidationError("Confirmation required")
            await run_in_threadpool(
                app.state.employees.create, form["project_id"], form["agent_id"], form["role"],
                parent_id=form["parent_id"] or None,
                models=project_lists(form["models"]), tools=project_lists(form["tools"]),
                budget_kopecks=parse_integer(form["budget"], 0, MAX_SQLITE_INTEGER),
                temporary=form.get("temporary", "0") in {"1", "on", "true"},
                ttl_seconds=int(form["ttl"]) if form["ttl"] else None,
                instructions=form.get("instructions", ""),
            )
        except FormSizeError:
            return HTMLResponse("Превышен допустимый размер запроса.", status_code=413)
        except EMPLOYEE_ERRORS as error:
            return employee_failure(error)
        except (CatalogValidationError, ValueError):
            return HTMLResponse("Некорректные параметры сотрудника.", status_code=400)
        except Exception as error:
            return employee_failure(error)
        return RedirectResponse("/activity/employees?project=" + form["project_id"], status_code=303)

    @app.post("/activity/employees/update")
    async def employee_update(request: Request):
        token = request.cookies.get(COOKIE_NAME)
        if owner.get_session(token) is None:
            return HTMLResponse("Access denied", status_code=403)
        try:
            form = await read_catalog_form(request, frozenset({
                "csrf_token","project_id","agent_id","models","tools","budget",
                "max_steps","max_tool_calls","max_seconds","max_tokens","scopes",
                "instructions","confirmed",
            }), max_bytes=32768, optional={"scopes", "instructions"})
            if not owner.verify_csrf(token, form["csrf_token"]):
                return HTMLResponse("Invalid CSRF token", status_code=403)
            if form["confirmed"] != "1":
                raise CatalogValidationError("Confirmation required")
            await run_in_threadpool(
                app.state.employees.update, form["project_id"], form["agent_id"],
                models=project_lists(form["models"]), tools=project_lists(form["tools"]),
                budget_kopecks=parse_integer(form["budget"], 0, MAX_SQLITE_INTEGER),
                max_steps=parse_integer(form["max_steps"], 1, 32),
                max_tool_calls=parse_integer(form["max_tool_calls"], 0, 128),
                max_seconds=parse_integer(form["max_seconds"], 1, 86400),
                max_tokens=parse_integer(form["max_tokens"], 0, MAX_SQLITE_INTEGER),
                scopes=(project_lists(form["scopes"])
                        if "scopes" in form else None),
                instructions=(form["instructions"] if "instructions" in form else None),
            )
        except FormSizeError:
            return HTMLResponse("Превышен допустимый размер запроса.", status_code=413)
        except EMPLOYEE_ERRORS as error:
            return employee_failure(error)
        except (CatalogValidationError, ValueError):
            return HTMLResponse("Некорректные параметры сотрудника.", status_code=400)
        except Exception as error:
            return employee_failure(error)
        return RedirectResponse("/activity/employees?project=" + form["project_id"], status_code=303)

    @app.post("/activity/employees/state")
    async def employee_state(request: Request):
        token = request.cookies.get(COOKIE_NAME)
        if owner.get_session(token) is None:
            return HTMLResponse("Access denied", status_code=403)
        try:
            form = await read_catalog_form(request, frozenset({
                "csrf_token","project_id","agent_id","action","confirmed",
            }))
            if not owner.verify_csrf(token, form["csrf_token"]):
                return HTMLResponse("Invalid CSRF token", status_code=403)
            if form["confirmed"] != "1":
                raise CatalogValidationError("Confirmation required")
            await run_in_threadpool(app.state.employees.set_active, form["project_id"],
                                    form["agent_id"], form["action"] == "enable")
        except FormSizeError:
            return HTMLResponse("Превышен допустимый размер запроса.", status_code=413)
        except EMPLOYEE_ERRORS as error:
            return employee_failure(error)
        except (CatalogValidationError, ValueError):
            return HTMLResponse("Некорректные параметры.", status_code=400)
        except Exception as error:
            return employee_failure(error)
        return RedirectResponse("/activity/employees?project=" + form["project_id"], status_code=303)

    @app.post("/activity/employees/cancel")
    async def employee_cancel(request: Request):
        token = request.cookies.get(COOKIE_NAME)
        if owner.get_session(token) is None:
            return HTMLResponse("Access denied", status_code=403)
        try:
            form = await read_catalog_form(request, frozenset({
                "csrf_token","project_id","job_id","confirmed",
            }))
            if not owner.verify_csrf(token, form["csrf_token"]):
                return HTMLResponse("Invalid CSRF token", status_code=403)
            if form["confirmed"] != "1":
                raise CatalogValidationError("Confirmation required")
            await run_in_threadpool(app.state.employees.cancel_job, form["project_id"], form["job_id"])
        except FormSizeError:
            return HTMLResponse("Превышен допустимый размер запроса.", status_code=413)
        except EMPLOYEE_ERRORS as error:
            return employee_failure(error)
        except (CatalogValidationError, ValueError):
            return HTMLResponse("Некорректные параметры.", status_code=400)
        except Exception as error:
            return employee_failure(error)
        return RedirectResponse("/activity/employees?project=" + form["project_id"], status_code=303)

    @app.post("/activity/employees/parallel")
    async def employee_parallel(request: Request):
        token = request.cookies.get(COOKIE_NAME)
        if owner.get_session(token) is None:
            return HTMLResponse("Access denied", status_code=403)
        try:
            form = await read_catalog_form(request, frozenset({
                "csrf_token","project_id","value","confirmed",
            }))
            if not owner.verify_csrf(token, form["csrf_token"]):
                return HTMLResponse("Invalid CSRF token", status_code=403)
            if form["confirmed"] != "1":
                raise CatalogValidationError("Confirmation required")
            await run_in_threadpool(app.state.employees.set_parallel, form["project_id"],
                                    parse_integer(form["value"], 1, 64))
        except FormSizeError:
            return HTMLResponse("Превышен допустимый размер запроса.", status_code=413)
        except EMPLOYEE_ERRORS as error:
            return employee_failure(error)
        except (CatalogValidationError, ValueError):
            return HTMLResponse("Некорректная параллельность.", status_code=400)
        except Exception as error:
            return employee_failure(error)
        return RedirectResponse("/activity/employees?project=" + form["project_id"], status_code=303)

    @app.post("/activity/employees/memory/save")
    async def employee_memory_save(request: Request):
        token = request.cookies.get(COOKIE_NAME)
        if owner.get_session(token) is None:
            return HTMLResponse("Access denied", status_code=403)
        try:
            form = await read_catalog_form(request, frozenset({
                "csrf_token","project_id","scope_key","content","confirmed",
            }), max_bytes=65536)
            if not owner.verify_csrf(token, form["csrf_token"]):
                return HTMLResponse("Invalid CSRF token", status_code=403)
            if form["confirmed"] != "1":
                raise CatalogValidationError("Confirmation required")
            await run_in_threadpool(app.state.employees.memory_save, form["project_id"],
                                    form["scope_key"], form["content"])
        except FormSizeError:
            return HTMLResponse("Превышен допустимый размер запроса.", status_code=413)
        except EMPLOYEE_ERRORS as error:
            return employee_failure(error)
        except (CatalogValidationError, ValueError):
            return HTMLResponse("Некорректная запись памяти.", status_code=400)
        except Exception as error:
            return employee_failure(error)
        return RedirectResponse("/activity/employees?project=" + form["project_id"], status_code=303)

    @app.post("/activity/employees/memory/update")
    async def employee_memory_update(request: Request):
        token = request.cookies.get(COOKIE_NAME)
        if owner.get_session(token) is None:
            return HTMLResponse("Access denied", status_code=403)
        try:
            form = await read_catalog_form(request, frozenset({
                "csrf_token","project_id","memory_id","content","confirmed",
            }), max_bytes=65536)
            if not owner.verify_csrf(token, form["csrf_token"]):
                return HTMLResponse("Invalid CSRF token", status_code=403)
            if form["confirmed"] != "1":
                raise CatalogValidationError("Confirmation required")
            await run_in_threadpool(app.state.employees.memory_update, form["project_id"],
                                    parse_integer(form["memory_id"], 1, MAX_SQLITE_INTEGER),
                                    form["content"])
        except FormSizeError:
            return HTMLResponse("Превышен допустимый размер запроса.", status_code=413)
        except EMPLOYEE_ERRORS as error:
            return employee_failure(error)
        except (CatalogValidationError, ValueError):
            return HTMLResponse("Некорректная запись памяти.", status_code=400)
        except Exception as error:
            return employee_failure(error)
        return RedirectResponse("/activity/employees?project=" + form["project_id"], status_code=303)

    @app.post("/activity/employees/memory/delete")
    async def employee_memory_delete(request: Request):
        token = request.cookies.get(COOKIE_NAME)
        if owner.get_session(token) is None:
            return HTMLResponse("Access denied", status_code=403)
        try:
            form = await read_catalog_form(request, frozenset({
                "csrf_token","project_id","memory_id","confirmed",
            }))
            if not owner.verify_csrf(token, form["csrf_token"]):
                return HTMLResponse("Invalid CSRF token", status_code=403)
            if form["confirmed"] != "1":
                raise CatalogValidationError("Confirmation required")
            await run_in_threadpool(app.state.employees.memory_delete, form["project_id"],
                                    parse_integer(form["memory_id"], 1, MAX_SQLITE_INTEGER))
        except FormSizeError:
            return HTMLResponse("Превышен допустимый размер запроса.", status_code=413)
        except EMPLOYEE_ERRORS as error:
            return employee_failure(error)
        except (CatalogValidationError, ValueError):
            return HTMLResponse("Некорректная запись памяти.", status_code=400)
        except Exception as error:
            return employee_failure(error)
        return RedirectResponse("/activity/employees?project=" + form["project_id"], status_code=303)

    @app.post("/activity/employees/message")
    async def employee_message(request: Request):
        token = request.cookies.get(COOKIE_NAME)
        if owner.get_session(token) is None:
            return HTMLResponse("Access denied", status_code=403)
        try:
            form = await read_catalog_form(request, frozenset({
                "csrf_token","project_id","recipient","body","confirmed",
            }), max_bytes=65536)
            if not owner.verify_csrf(token, form["csrf_token"]):
                return HTMLResponse("Invalid CSRF token", status_code=403)
            if form["confirmed"] != "1":
                raise CatalogValidationError("Confirmation required")
            await run_in_threadpool(app.state.employees.send_owner_message,
                                    form["project_id"], form["recipient"], form["body"])
        except FormSizeError:
            return HTMLResponse("Превышен допустимый размер запроса.", status_code=413)
        except EMPLOYEE_ERRORS as error:
            return employee_failure(error)
        except (CatalogValidationError, ValueError):
            return HTMLResponse("Некорректное сообщение.", status_code=400)
        except Exception as error:
            return employee_failure(error)
        return RedirectResponse("/activity/employees?project=" + form["project_id"], status_code=303)

    @app.post("/activity/employees/message/task")
    async def employee_message_task(request: Request):
        token = request.cookies.get(COOKIE_NAME)
        if owner.get_session(token) is None:
            return HTMLResponse("Access denied", status_code=403)
        try:
            form = await read_catalog_form(request, frozenset({
                "csrf_token","project_id","message_id","confirmed",
            }))
            if not owner.verify_csrf(token, form["csrf_token"]):
                return HTMLResponse("Invalid CSRF token", status_code=403)
            if form["confirmed"] != "1":
                raise CatalogValidationError("Confirmation required")
            await run_in_threadpool(app.state.employees.create_task_from_message,
                                    form["project_id"],
                                    parse_integer(form["message_id"], 1, MAX_SQLITE_INTEGER))
        except FormSizeError:
            return HTMLResponse("Превышен допустимый размер запроса.", status_code=413)
        except EMPLOYEE_ERRORS as error:
            return employee_failure(error)
        except (CatalogValidationError, ValueError):
            return HTMLResponse("Некорректное сообщение.", status_code=400)
        except Exception as error:
            return employee_failure(error)
        return RedirectResponse("/activity/employees?project=" + form["project_id"], status_code=303)

    @app.post("/activity/employees/delegate")
    async def employee_delegate(request: Request):
        token = request.cookies.get(COOKIE_NAME)
        if owner.get_session(token) is None:
            return HTMLResponse("Access denied", status_code=403)
        try:
            form = await read_catalog_form(request, frozenset({
                "csrf_token","project_id","from_agent","to_agent","goal",
                "parent_job","confirmed",
            }), max_bytes=65536)
            if not owner.verify_csrf(token, form["csrf_token"]):
                return HTMLResponse("Invalid CSRF token", status_code=403)
            if form["confirmed"] != "1":
                raise CatalogValidationError("Confirmation required")
            await run_in_threadpool(
                app.state.employees.delegate, form["project_id"], form["from_agent"],
                form["to_agent"], form["goal"], parent_job=form["parent_job"] or None,
            )
        except FormSizeError:
            return HTMLResponse("Превышен допустимый размер запроса.", status_code=413)
        except EMPLOYEE_ERRORS as error:
            return employee_failure(error)
        except (CatalogValidationError, ValueError):
            return HTMLResponse("Делегирование отклонено полномочиями.", status_code=400)
        except Exception as error:
            return employee_failure(error)
        return RedirectResponse("/activity/employees?project=" + form["project_id"], status_code=303)

    @app.post("/activity/employees/dispatch")
    async def employee_dispatch(request: Request):
        token = request.cookies.get(COOKIE_NAME)
        if owner.get_session(token) is None:
            return HTMLResponse("Access denied", status_code=403)
        try:
            form = await read_catalog_form(request, frozenset({
                "csrf_token","project_id","confirmed",
            }))
            if not owner.verify_csrf(token, form["csrf_token"]):
                return HTMLResponse("Invalid CSRF token", status_code=403)
            if form["confirmed"] != "1":
                raise CatalogValidationError("Confirmation required")
            await run_in_threadpool(app.state.employees.dispatch_inbox, form["project_id"])
        except FormSizeError:
            return HTMLResponse("Превышен допустимый размер запроса.", status_code=413)
        except EMPLOYEE_ERRORS as error:
            return employee_failure(error)
        except (CatalogValidationError, ValueError):
            return HTMLResponse("Некорректные параметры.", status_code=400)
        except Exception as error:
            return employee_failure(error)
        return RedirectResponse("/activity/employees?project=" + form["project_id"], status_code=303)

    @app.post("/activity/timeweb/check")
    async def timeweb_check(request: Request):
        token = request.cookies.get(COOKIE_NAME)
        if owner.get_session(token) is None:
            return HTMLResponse("Access denied", status_code=403)
        try:
            form = await read_catalog_form(request, frozenset({
                "csrf_token","provider_id","confirmed",
            }))
            if not owner.verify_csrf(token, form["csrf_token"]):
                return HTMLResponse("Invalid CSRF token", status_code=403)
            if form["confirmed"] != "1":
                raise CatalogValidationError("Confirmation required")
            provider_id = CatalogManagementService.validate_id(form["provider_id"])
            await run_in_threadpool(app.state.timeweb.check, provider_id)
        except FormSizeError:
            return HTMLResponse("Превышен допустимый размер запроса.", status_code=413)
        except EMPLOYEE_ERRORS as error:
            return employee_failure(error)
        except (CatalogValidationError, ValueError):
            return HTMLResponse("Проверка подключения не удалась.", status_code=400)
        except Exception:
            return HTMLResponse("Timeweb Gateway недоступен.", status_code=503)
        return RedirectResponse("/activity/timeweb?flash=checked", status_code=303)

    @app.post("/activity/timeweb/import")
    async def timeweb_import(request: Request):
        token = request.cookies.get(COOKIE_NAME)
        if owner.get_session(token) is None:
            return HTMLResponse("Access denied", status_code=403)
        try:
            form = await read_catalog_form(request, frozenset({
                "csrf_token","provider_id","confirmed",
            }))
            if not owner.verify_csrf(token, form["csrf_token"]):
                return HTMLResponse("Invalid CSRF token", status_code=403)
            if form["confirmed"] != "1":
                raise CatalogValidationError("Confirmation required")
            provider_id = CatalogManagementService.validate_id(form["provider_id"])
            await run_in_threadpool(app.state.timeweb.import_models, provider_id)
        except FormSizeError:
            return HTMLResponse("Превышен допустимый размер запроса.", status_code=413)
        except (CatalogValidationError, ValueError, KeyError):
            return HTMLResponse("Каталог моделей недоступен.", status_code=400)
        except Exception:
            return HTMLResponse("Timeweb Gateway недоступен.", status_code=503)
        return RedirectResponse("/activity/timeweb?flash=imported", status_code=303)

    @app.post("/activity/timeweb/tariff")
    async def timeweb_tariff(request: Request):
        token = request.cookies.get(COOKIE_NAME)
        if owner.get_session(token) is None:
            return HTMLResponse("Access denied", status_code=403)
        try:
            form = await read_catalog_form(request, frozenset({
                "csrf_token","model_id","input_per_million","output_per_million","confirmed",
            }))
            if not owner.verify_csrf(token, form["csrf_token"]):
                return HTMLResponse("Invalid CSRF token", status_code=403)
            if form["confirmed"] != "1":
                raise CatalogValidationError("Confirmation required")
            model_id = CatalogManagementService.validate_id(form["model_id"])
            await run_in_threadpool(
                app.state.timeweb.set_tariff, model_id,
                parse_integer(form["input_per_million"], 0, MAX_SQLITE_INTEGER),
                parse_integer(form["output_per_million"], 0, MAX_SQLITE_INTEGER),
            )
        except FormSizeError:
            return HTMLResponse("Превышен допустимый размер запроса.", status_code=413)
        except (CatalogValidationError, ValueError, KeyError):
            return HTMLResponse("Некорректный тариф.", status_code=400)
        except Exception:
            return HTMLResponse("Timeweb Gateway недоступен.", status_code=503)
        return RedirectResponse("/activity/timeweb?flash=tariff", status_code=303)

    @app.post("/activity/timeweb/select")
    async def timeweb_select(request: Request):
        token = request.cookies.get(COOKIE_NAME)
        if owner.get_session(token) is None:
            return HTMLResponse("Access denied", status_code=403)
        try:
            form = await read_catalog_form(request, frozenset({
                "csrf_token","complexity","input_tokens","output_tokens","confirmed",
            }))
            if not owner.verify_csrf(token, form["csrf_token"]):
                return HTMLResponse("Invalid CSRF token", status_code=403)
            if form["confirmed"] != "1":
                raise CatalogValidationError("Confirmation required")
            complexity = form["complexity"]
            if complexity not in {"L1", "L2", "L3", "L4", "L5"}:
                raise CatalogValidationError("invalid complexity")
            await run_in_threadpool(
                app.state.timeweb.select, complexity,
                parse_integer(form["input_tokens"], 0, MAX_SQLITE_INTEGER),
                parse_integer(form["output_tokens"], 0, MAX_SQLITE_INTEGER),
            )
        except FormSizeError:
            return HTMLResponse("Превышен допустимый размер запроса.", status_code=413)
        except EMPLOYEE_ERRORS as error:
            return employee_failure(error)
        except (CatalogValidationError, ValueError):
            return HTMLResponse("Некорректные параметры выбора.", status_code=400)
        except Exception:
            return HTMLResponse("Timeweb Gateway недоступен.", status_code=503)
        return RedirectResponse("/activity/timeweb?flash=selected", status_code=303)

    @app.post("/activity/executor/start")
    async def executor_start(request: Request):
        token = request.cookies.get(COOKIE_NAME)
        if owner.get_session(token) is None:
            return HTMLResponse("Access denied", status_code=403)
        try:
            form = await read_catalog_form(request, frozenset({
                "csrf_token","project_id","auto_recover","mode","confirmed",
            }), optional={"auto_recover"})
            if not owner.verify_csrf(token, form["csrf_token"]):
                return HTMLResponse("Invalid CSRF token", status_code=403)
            if form["confirmed"] != "1":
                raise CatalogValidationError("Confirmation required")
            if form["mode"] not in {"synthetic", "real"}:
                raise CatalogValidationError("Invalid mode")
            await run_in_threadpool(app.state.runner.start, form["project_id"],
                                    auto_recover=form.get("auto_recover", "0") in {"1", "on", "true"},
                                    mode=form["mode"])
        except FormSizeError:
            return panel_error("Превышен допустимый размер запроса.", status_code=413,
                               back_url="/activity/executor", back_label="К исполнителю")
        except RunnerServiceError as error:
            try:
                status = await run_in_threadpool(app.state.runner.status)
            except Exception:
                status = {}
            return runner_error_page(error, status)
        except (CatalogValidationError, ValueError):
            return panel_error("Некорректные параметры запуска исполнителя.",
                               status_code=400, title="Исполнитель не запущен",
                               back_url="/activity/executor", back_label="К исполнителю")
        except Exception:
            return panel_error("Контроллер исполнителя недоступен: owner-канал не ответил. "
                               "Проверьте, что панель запущена тем же пользователем Windows.",
                               status_code=503, title="Исполнитель не запущен",
                               back_url="/activity/executor", back_label="К исполнителю")
        return RedirectResponse("/activity/executor?flash=started", status_code=303)

    @app.post("/activity/executor/stop")
    async def executor_stop(request: Request):
        token = request.cookies.get(COOKIE_NAME)
        if owner.get_session(token) is None:
            return HTMLResponse("Access denied", status_code=403)
        try:
            form = await read_catalog_form(request, frozenset({
                "csrf_token","confirmed",
            }))
            if not owner.verify_csrf(token, form["csrf_token"]):
                return HTMLResponse("Invalid CSRF token", status_code=403)
            if form["confirmed"] != "1":
                raise CatalogValidationError("Confirmation required")
            await run_in_threadpool(app.state.runner.stop)
        except FormSizeError:
            return panel_error("Превышен допустимый размер запроса.", status_code=413,
                               back_url="/activity/executor", back_label="К исполнителю")
        except RunnerServiceError as error:
            return runner_error_page(error)
        except (CatalogValidationError, ValueError):
            return panel_error("Некорректные параметры.", status_code=400,
                               back_url="/activity/executor", back_label="К исполнителю")
        except Exception:
            return panel_error("Контроллер исполнителя недоступен: owner-канал не ответил.",
                               status_code=503, title="Исполнитель не остановлен",
                               back_url="/activity/executor", back_label="К исполнителю")
        return RedirectResponse("/activity/executor?flash=stopped", status_code=303)

    @app.post("/activity/executor/restart")
    async def executor_restart(request: Request):
        token = request.cookies.get(COOKIE_NAME)
        if owner.get_session(token) is None:
            return HTMLResponse("Access denied", status_code=403)
        try:
            form = await read_catalog_form(request, frozenset({
                "csrf_token","project_id","auto_recover","mode","confirmed",
            }), optional={"auto_recover"})
            if not owner.verify_csrf(token, form["csrf_token"]):
                return HTMLResponse("Invalid CSRF token", status_code=403)
            if form["confirmed"] != "1":
                raise CatalogValidationError("Confirmation required")
            if form["mode"] not in {"synthetic", "real"}:
                raise CatalogValidationError("Invalid mode")
            await run_in_threadpool(app.state.runner.restart, form["project_id"],
                                    auto_recover=form.get("auto_recover", "0") in {"1", "on", "true"},
                                    mode=form["mode"])
        except FormSizeError:
            return panel_error("Превышен допустимый размер запроса.", status_code=413,
                               back_url="/activity/executor", back_label="К исполнителю")
        except RunnerServiceError as error:
            try:
                status = await run_in_threadpool(app.state.runner.status)
            except Exception:
                status = {}
            return runner_error_page(error, status)
        except (CatalogValidationError, ValueError):
            return panel_error("Перезапуск не завершён: исполнитель не остановился.",
                               status_code=409, title="Перезапуск не выполнен",
                               back_url="/activity/executor", back_label="К исполнителю")
        except Exception:
            return panel_error("Контроллер исполнителя недоступен: owner-канал не ответил.",
                               status_code=503, title="Перезапуск не выполнен",
                               back_url="/activity/executor", back_label="К исполнителю")
        return RedirectResponse("/activity/executor?flash=restarted", status_code=303)

    @app.post("/activity/executor/auto")
    async def executor_auto(request: Request):
        token = request.cookies.get(COOKIE_NAME)
        if owner.get_session(token) is None:
            return HTMLResponse("Access denied", status_code=403)
        try:
            form = await read_catalog_form(request, frozenset({
                "csrf_token","enabled","confirmed",
            }), optional={"enabled"})
            if not owner.verify_csrf(token, form["csrf_token"]):
                return HTMLResponse("Invalid CSRF token", status_code=403)
            if form["confirmed"] != "1":
                raise CatalogValidationError("Confirmation required")
            await run_in_threadpool(app.state.runner.set_auto_recover,
                                    form.get("enabled", "0") in {"1", "on", "true"})
        except FormSizeError:
            return panel_error("Превышен допустимый размер запроса.", status_code=413,
                               back_url="/activity/executor", back_label="К исполнителю")
        except RunnerServiceError as error:
            return runner_error_page(error)
        except (CatalogValidationError, ValueError):
            return panel_error("Некорректные параметры.", status_code=400,
                               back_url="/activity/executor", back_label="К исполнителю")
        except Exception:
            return panel_error("Контроллер исполнителя недоступен: owner-канал не ответил.",
                               status_code=503, title="Настройка не сохранена",
                               back_url="/activity/executor", back_label="К исполнителю")
        return RedirectResponse("/activity/executor?flash=auto", status_code=303)

    @app.post("/logout")
    async def logout(request: Request):
        body = await request.body()

        if len(body) > 4096:
            return HTMLResponse("Invalid request size", status_code=413)

        form = await request.form()

        token = request.cookies.get(COOKIE_NAME)
        csrf_token = form.get("csrf_token", "")

        if not isinstance(csrf_token, str) or not owner.verify_csrf(
            token, csrf_token
        ):
            return HTMLResponse("Forbidden", status_code=403)

        owner.logout(token)

        response = RedirectResponse("/login", status_code=303)
        response.delete_cookie(COOKIE_NAME, path="/")

        return response

    @app.get("/health")
    async def health():
        try:
            paid = await run_in_threadpool(finance.paid_requests_state)
            paid_allowed = bool(paid["enabled"])
        except Exception:
            paid_allowed = False
        return {
            "panel_status": "running",
            "authentication_enabled": owner.configured(),
            "management_enabled": False,
            "paid_requests_allowed": paid_allowed,
        }

    return app


app = create_app()


def main(*, owner_transport=None):
    uvicorn.run(
        create_app(owner_transport=owner_transport) if owner_transport is not None else app,
        host=HOST,
        port=PORT,
        proxy_headers=False,
        server_header=False,
        access_log=False,
        workers=1,
    )


if __name__ == "__main__":
    main()





