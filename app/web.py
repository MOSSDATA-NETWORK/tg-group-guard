from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import secrets
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from fastapi import FastAPI, HTTPException, Request, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from starlette.middleware.base import BaseHTTPMiddleware

from .bot_components.ad_guard import ModelProbeError, list_openai_models
from .bot_components.constants import ADMIN_STATUSES
from .bot_components.linked import sync_unban_to_linked_channel
from .bot_components.verification import (
    announce_group_success,
    ban_and_cleanup,
    delete_prompt_message,
    lift_restrictions,
    notify_verification_success,
)
from .keyword_deletions import (
    get_keyword_deletion_rules,
    save_keyword_deletion_rules,
    validate_keyword_deletion_payload,
)
from .keyword_replies import (
    get_keyword_reply_config,
    save_keyword_rules,
    validate_keyword_rules_payload,
)
from .chat_settings import (
    describe_for_chat,
    resolve_chat,
    set_chat_overrides,
    validate_chat_values,
)
from .config import Settings
from .notify import notify_admins
from .runtime_settings import (
    apply_hot_values,
    describe_for_api,
    merge_into_overrides,
    validate_and_split,
)
from .storage import VerificationRecord, VerificationStore
from .updater import (
    check_latest_release,
    read_update_state,
    run_rollback,
    run_update,
    schedule_restart,
    schedule_shutdown,
)
from .verify_guard import (
    TURNSTILE_ACTION,
    VerifyChallengeManager,
    VerifyIpGuard,
    public_challenge_payload,
    resolve_captcha_mode,
    turnstile_cdata_for_token,
    verify_turnstile_response,
)
from .version import APP_VERSION


logger = logging.getLogger(__name__)

UTC = timezone.utc
TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
ADMIN_COOKIE_NAME = "tgg_admin"
ADMIN_CSRF_COOKIE_NAME = "tgg_admin_csrf"
SESSION_MAX_TOTAL = 5000  # 全局硬上限,防止内存爆炸


async def _run_updater_task(coro, status_info: dict, label: str) -> None:
    """执行更新/回滚协程的兜底包装。

    任何未捕获异常都落入 status_info 并记日志,避免 state 停在
    pulling/installing/rolling_back 导致 409 守卫永久拒绝后续任务。
    """
    try:
        await coro
    except Exception as exc:  # pragma: no cover - 防御性兜底
        logger.exception("%s任务出现未捕获异常", label)
        status_info["state"] = "failed"
        status_info["error"] = f"{label}任务内部错误：{exc}"
        status_info.setdefault("log", []).append(f"❌ 内部错误：{exc!r}")


def _spawn_web_task(app: FastAPI, coro, label: str) -> asyncio.Task:
    """派生后台收尾协程并持有强引用，防止 GC 提前回收，异常统一记日志。"""
    tasks: set[asyncio.Task] = app.state.background_tasks

    async def _runner() -> None:
        try:
            await coro
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # pragma: no cover - 后台兜底
            logger.warning("%s后台任务异常: %r", label, exc, exc_info=True)

    task = asyncio.create_task(_runner())
    tasks.add(task)
    task.add_done_callback(tasks.discard)
    return task


async def _finalize_verification_notifications(
    bot,
    record: VerificationRecord,
    announce_ttl: Optional[int],
) -> None:
    """验证解禁并落库后的异步收尾：删旧提示 + 发欢迎公告，避免阻塞 HTTP 响应。"""
    await delete_prompt_message(bot, record)
    await notify_verification_success(bot, record)
    await announce_group_success(bot, record, announce_ttl)


def create_web_app(settings: Settings, store: VerificationStore, bot) -> FastAPI:
    app = FastAPI(title="Telegram Join Verification")

    if settings.admin_behind_proxy:
        # 安全提示:此模式无条件信任 X-Forwarded-For / X-Forwarded-Proto。
        # 若前面没有反代覆写这些头,客户端可伪造 XFF 绕过 IP 限流、
        # 伪造 XFP 让明文请求被判为安全。启动时显式告警,督促核对部署。
        logger.warning(
            "ADMIN_BEHIND_PROXY=true:将信任 X-Forwarded-For / X-Forwarded-Proto。"
            "请确认上游反代(Nginx/Caddy/CF)会覆写这两个头,"
            "否则限流与 HTTPS 判定可被客户端伪造;直连部署必须关闭此开关"
        )

    app.state.settings = settings
    app.state.store = store
    app.state.bot = bot
    app.state.admin_sessions = {}
    app.state.admin_user_sessions = {}  # user_id -> deque[token]
    app.state.rate_buckets = {}  # ip -> (window_start_ts, count)
    app.state.background_tasks = set()  # 后台收尾任务强引用集合,防 GC 提前回收
    app.state.verify_challenges = VerifyChallengeManager()
    app.state.verify_ip_guard = VerifyIpGuard()
    app.state.turnstile_verifier = verify_turnstile_response

    app.add_middleware(_SecurityHeadersMiddleware)
    app.add_middleware(_AdminRateLimitMiddleware)
    app.add_middleware(_VerifyRateLimitMiddleware)

    # 可选注入的外部状态,启动时由 main.py 设置
    # app.state.redis_client / app.state.metrics / app.state.polling_alive

    @app.get("/admin", response_class=HTMLResponse)
    async def admin_dashboard(request: Request):
        session = await _require_admin_session(request, api=False)
        if isinstance(session, RedirectResponse):
            return session
        return templates.TemplateResponse(
            request,
            "admin_dashboard.html",
            {
                "admin": session,
                "chats": session["admin_chat_ids"],
                "app_version": APP_VERSION,
                "csrf_cookie_name": ADMIN_CSRF_COOKIE_NAME,
            },
        )

    @app.get("/admin/login", response_class=HTMLResponse)
    async def admin_login(request: Request, error: str = "") -> HTMLResponse:
        if not settings.admin_web_enabled:
            return templates.TemplateResponse(
                request,
                "admin_login.html",
                {
                    "bot_username": settings.bot_username,
                    "enabled": False,
                    "error": "Admin WebUI 未启用。",
                },
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        if not settings.allowed_chat_ids:
            return templates.TemplateResponse(
                request,
                "admin_login.html",
                {
                    "bot_username": settings.bot_username,
                    "enabled": False,
                    "error": "未配置 ALLOWED_CHAT_IDS，无法确认群管理员身份。",
                },
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        return templates.TemplateResponse(
            request,
            "admin_login.html",
            {
                "bot_username": settings.bot_username,
                "enabled": True,
                "error": error,
            },
        )

    @app.get("/admin/login/callback")
    async def admin_login_callback(request: Request):
        if not settings.admin_web_enabled:
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE)
        auth_data = dict(request.query_params)
        if not _verify_telegram_login(
            auth_data, settings.bot_token, settings.admin_auth_age_seconds
        ):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="登录签名无效或已过期")

        try:
            user_id = int(auth_data["id"])
        except (KeyError, ValueError) as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="登录数据缺少用户 ID") from exc

        admin_chat_ids = await _admin_chat_ids_for_user(bot, settings.allowed_chat_ids, user_id)
        if not admin_chat_ids:
            return RedirectResponse(
                "/admin/login?error=%E9%9D%9E%E6%8E%88%E6%9D%83%E7%BE%A4%E7%AE%A1%E7%90%86%E5%91%98",
                status_code=status.HTTP_302_FOUND,
            )

        display_name = " ".join(
            part
            for part in (auth_data.get("first_name", ""), auth_data.get("last_name", ""))
            if part
        ).strip() or auth_data.get("username") or str(user_id)
        token = secrets.token_urlsafe(32)
        csrf = secrets.token_urlsafe(24)
        expires_at = int(time.time()) + settings.admin_session_ttl_seconds

        sessions = app.state.admin_sessions
        user_sessions = app.state.admin_user_sessions

        # 单用户配额：超出时挤掉最旧的
        user_deque = user_sessions.setdefault(user_id, deque())
        while len(user_deque) >= settings.admin_max_sessions_per_user:
            old_token = user_deque.popleft()
            sessions.pop(old_token, None)

        # 全局硬上限：满了拒绝登录
        if len(sessions) >= SESSION_MAX_TOTAL:
            logger.warning("admin session 池已满,拒绝登录 user_id=%s", user_id)
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="系统繁忙，请稍后再试",
            )

        sessions[token] = {
            "user_id": user_id,
            "name": display_name,
            "username": auth_data.get("username"),
            "expires_at": expires_at,
            "admin_chat_ids": sorted(admin_chat_ids),
            "csrf": csrf,
        }
        user_deque.append(token)

        use_secure = _is_secure_request(request, settings)
        response = RedirectResponse("/admin", status_code=status.HTTP_302_FOUND)
        response.set_cookie(
            ADMIN_COOKIE_NAME,
            token,
            max_age=settings.admin_session_ttl_seconds,
            httponly=True,
            secure=use_secure,
            samesite="lax",
            path="/admin",
        )
        # CSRF cookie 不能 HttpOnly,前端 JS 需要读取
        response.set_cookie(
            ADMIN_CSRF_COOKIE_NAME,
            csrf,
            max_age=settings.admin_session_ttl_seconds,
            httponly=False,
            secure=use_secure,
            samesite="lax",
            path="/admin",
        )
        return response

    @app.post("/admin/logout")
    async def admin_logout(request: Request):
        token = request.cookies.get(ADMIN_COOKIE_NAME)
        # logout 也要 CSRF: 防止第三方站点 <form action=/admin/logout> 自动登出
        if token:
            sessions = app.state.admin_sessions
            session = sessions.get(token)
            sent_csrf = request.headers.get("x-csrf-token") or ""
            cookie_csrf = request.cookies.get(ADMIN_CSRF_COOKIE_NAME) or ""
            if session and (
                not sent_csrf
                or not hmac.compare_digest(sent_csrf, session.get("csrf", ""))
                or not hmac.compare_digest(cookie_csrf, session.get("csrf", ""))
            ):
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="CSRF 校验失败")
            sessions.pop(token, None)
            user_id = session.get("user_id") if session else None
            if user_id is not None:
                deque_ = app.state.admin_user_sessions.get(user_id)
                if deque_ is not None:
                    try:
                        deque_.remove(token)
                    except ValueError:
                        pass
                    if not deque_:
                        app.state.admin_user_sessions.pop(user_id, None)
        response = RedirectResponse("/admin/login", status_code=status.HTTP_302_FOUND)
        response.delete_cookie(ADMIN_COOKIE_NAME, path="/admin")
        response.delete_cookie(ADMIN_CSRF_COOKIE_NAME, path="/admin")
        return response

    @app.get("/admin/api/metrics")
    async def admin_api_metrics(
        request: Request,
        chat_id: Optional[int] = None,
    ) -> JSONResponse:
        session = await _require_admin_session(request, api=True)
        data = await store.summarize_metrics(
            set(session["admin_chat_ids"]),
            chat_id=chat_id,
        )
        return JSONResponse(data)

    @app.get("/admin/api/ad_decisions")
    async def admin_api_ad_decisions(
        request: Request,
        chat_id: Optional[int] = None,
        flagged: Optional[bool] = None,
        user_id: Optional[int] = None,
        since: Optional[int] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> JSONResponse:
        session = await _require_admin_session(request, api=True)
        rows = await store.recent_ad_decisions(
            set(session["admin_chat_ids"]),
            chat_id=chat_id,
            flagged_only=bool(flagged),
            user_id=user_id,
            since=since,
            limit=limit,
            offset=offset,
        )
        return JSONResponse({"items": rows})

    @app.get("/admin/api/joins")
    async def admin_api_joins(
        request: Request,
        chat_id: Optional[int] = None,
        user_id: Optional[int] = None,
        event: Optional[str] = None,
        since: Optional[int] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> JSONResponse:
        session = await _require_admin_session(request, api=True)
        rows = await store.recent_verification_events(
            set(session["admin_chat_ids"]),
            chat_id=chat_id,
            user_id=user_id,
            event=event,
            since=since,
            limit=limit,
            offset=offset,
        )
        return JSONResponse({"items": rows})

    @app.get("/admin/api/bans")
    async def admin_api_bans(
        request: Request,
        chat_id: Optional[int] = None,
        user_id: Optional[int] = None,
        only_banned: bool = True,
        since: Optional[int] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> JSONResponse:
        session = await _require_admin_session(request, api=True)
        rows = await store.recent_ban_events(
            set(session["admin_chat_ids"]),
            chat_id=chat_id,
            user_id=user_id,
            only_banned=only_banned,
            since=since,
            limit=limit,
            offset=offset,
        )
        return JSONResponse({"items": rows})

    @app.post("/admin/api/unban")
    async def admin_api_unban(request: Request) -> JSONResponse:
        session = await _require_admin_session(request, api=True)
        _require_csrf(request, session)
        try:
            payload = await request.json()
        except ValueError:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="非法 JSON")
        try:
            chat_id = int(payload["chat_id"])
            user_id = int(payload["user_id"])
        except (KeyError, TypeError, ValueError) as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="chat_id/user_id 无效") from exc

        if chat_id not in set(session["admin_chat_ids"]):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="无权管理该群")
        admin_chat_ids = await _admin_chat_ids_for_user(bot, {chat_id}, int(session["user_id"]))
        if chat_id not in admin_chat_ids:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="管理员权限已失效")

        try:
            await bot.unban_chat_member(chat_id, user_id, only_if_banned=False)
        except TelegramBadRequest as exc:
            logger.warning(
                "解封失败 chat_id=%s user_id=%s operator=%s error=%r",
                chat_id,
                user_id,
                session.get("user_id"),
                exc,
            )
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="解封失败，请稍后重试",
            ) from exc
        except TelegramForbiddenError as exc:
            logger.warning(
                "解封被拒 chat_id=%s user_id=%s operator=%s error=%r",
                chat_id,
                user_id,
                session.get("user_id"),
                exc,
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="机器人无相关群权限",
            ) from exc

        # 群组解封成功后同步频道；频道无权限等失败不影响群组结果。
        await sync_unban_to_linked_channel(bot, chat_id, user_id)

        # 到这里 Telegram 已经放人了，后面的记账再失败也不能让接口报错：
        # 否则前端提示"解封失败"，用户会反复点，而人其实早就解开了。
        # 与 /unban 命令的 _record_ban_event_safe 保持同样的处理。
        try:
            await store.mark_unbanned(
                chat_id,
                user_id,
                operator_id=int(session["user_id"]),
                operator_name=session["name"],
                display_name=str(user_id),
                reason="web_unban",
            )
        except Exception as exc:  # pragma: no cover - 记账失败不回滚已生效的解封
            logger.warning(
                "解封后写入封禁日志失败 chat_id=%s user_id=%s error=%r",
                chat_id,
                user_id,
                exc,
                exc_info=True,
            )

        # 解封后清零违规分与合格进度，重新进群按新人再过前 N 次检测。
        score_manager = getattr(app.state, "score_manager", None)
        if score_manager is not None:
            try:
                await score_manager.reset_score(chat_id, user_id)
            except Exception as exc:  # pragma: no cover - 评分服务异常不阻断解封
                logger.warning(
                    "解封后重置评分失败 chat_id=%s user_id=%s error=%r",
                    chat_id,
                    user_id,
                    exc,
                )
        # 这里曾经写成 store = getattr(app.state, "store", None)，
        # 一个赋值就让 store 在整个函数里变成局部变量，上面的 mark_unbanned
        # 直接 UnboundLocalError。store 是 create_web_app 的参数，直接用即可。
        try:
            await store.reset_ad_qualification(chat_id, user_id)
        except Exception as exc:  # pragma: no cover
            logger.warning(
                "解封后重置合格状态失败 chat_id=%s user_id=%s error=%r",
                chat_id,
                user_id,
                exc,
            )
        return JSONResponse({"status": "ok"})

    @app.get("/admin/api/keyword_rules")
    async def admin_api_keyword_rules_get(request: Request) -> JSONResponse:
        await _require_admin_session(request, api=True)
        path = settings.keyword_reply_rules_file
        payload: dict = {}
        if path is not None and path.exists():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                logger.warning("读取关键词规则文件失败 %s: %s", path, exc)
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail="规则文件读取失败，请检查服务器日志",
                ) from exc
            if isinstance(raw, dict):
                payload = raw
        rules = payload.get("rules")
        if not isinstance(rules, list):
            rules = []
        return JSONResponse(
            {
                "enabled": settings.keyword_reply_enabled,
                "file": str(path) if path is not None else None,
                "writable": path is not None,
                "cooldown_seconds": payload.get("cooldown_seconds"),
                "default_cooldown_seconds": settings.keyword_reply_cooldown_seconds,
                "rules": rules,
            }
        )

    @app.put("/admin/api/keyword_rules")
    async def admin_api_keyword_rules_put(request: Request) -> JSONResponse:
        session = await _require_admin_session(request, api=True)
        _require_csrf(request, session)
        path = settings.keyword_reply_rules_file
        if path is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="未配置 KEYWORD_REPLY_RULES_FILE，无法保存规则",
            )
        try:
            payload = await request.json()
        except ValueError:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="非法 JSON")

        normalized, errors = validate_keyword_rules_payload(payload)
        if errors:
            return JSONResponse(
                {"detail": "规则校验失败", "errors": errors},
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        try:
            save_keyword_rules(path, normalized)
        except OSError as exc:
            logger.warning("写入关键词规则文件失败 %s: %s", path, exc)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="规则文件写入失败，请检查服务器日志",
            ) from exc
        # 触发一次读取,让缓存立即热重载,并把生效条数回给前端
        rules, _ = get_keyword_reply_config()
        logger.info(
            "管理员更新关键词规则 operator=%s rules=%s file=%s",
            session.get("user_id"),
            len(rules),
            path,
        )
        return JSONResponse({"status": "ok", "count": len(rules)})

    @app.get("/admin/api/keyword_deletions")
    async def admin_api_keyword_deletions_get(request: Request) -> JSONResponse:
        await _require_admin_session(request, api=True)
        path = settings.keyword_deletion_rules_file
        payload: dict = {}
        if path is not None and path.exists():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                logger.warning("读取关键词删除规则文件失败 %s: %s", path, exc)
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail="规则文件读取失败，请检查服务器日志",
                ) from exc
            if isinstance(raw, dict):
                payload = raw
        rules = payload.get("rules")
        if not isinstance(rules, list):
            rules = []
        return JSONResponse(
            {
                "enabled": settings.keyword_deletion_enabled,
                "file": str(path) if path is not None else None,
                "writable": path is not None,
                "rules": rules,
            }
        )

    @app.put("/admin/api/keyword_deletions")
    async def admin_api_keyword_deletions_put(request: Request) -> JSONResponse:
        session = await _require_admin_session(request, api=True)
        _require_csrf(request, session)
        path = settings.keyword_deletion_rules_file
        if path is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="未配置 KEYWORD_DELETION_RULES_FILE，无法保存规则",
            )
        try:
            payload = await request.json()
        except ValueError:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="非法 JSON")

        normalized, errors = validate_keyword_deletion_payload(payload)
        if errors:
            return JSONResponse(
                {"detail": "规则校验失败", "errors": errors},
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        try:
            save_keyword_deletion_rules(path, normalized)
        except OSError as exc:
            logger.warning("写入关键词删除规则文件失败 %s: %s", path, exc)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="规则文件写入失败，请检查服务器日志",
            ) from exc
        # 触发一次读取,让缓存立即热重载,并把生效条数回给前端
        rules = get_keyword_deletion_rules()
        logger.info(
            "管理员更新关键词删除规则 operator=%s rules=%s file=%s",
            session.get("user_id"),
            len(rules),
            path,
        )
        return JSONResponse({"status": "ok", "count": len(rules)})

    @app.get("/admin/api/settings")
    async def admin_api_settings_get(request: Request) -> JSONResponse:
        await _require_admin_session(request, api=True)
        return JSONResponse(describe_for_api(settings))

    @app.put("/admin/api/settings")
    async def admin_api_settings_put(request: Request) -> JSONResponse:
        session = await _require_admin_session(request, api=True)
        _require_csrf(request, session)
        try:
            payload = await request.json()
        except ValueError:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="非法 JSON")
        values = payload.get("values") if isinstance(payload, dict) else None
        hot, restart, errors, changed = validate_and_split(settings, values or {})
        if errors:
            return JSONResponse(
                {"detail": "配置校验失败", "errors": errors},
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        if not changed:
            return JSONResponse({"status": "ok", "applied": [], "restart_required": []})
        try:
            merge_into_overrides({**hot, **restart})
        except OSError as exc:
            logger.warning("写入配置覆盖文件失败: %s", exc)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="配置保存失败，请检查服务器日志",
            ) from exc
        apply_hot_values(settings, hot)
        if "LOG_LEVEL" in hot:
            level = getattr(logging, settings.log_level.upper(), logging.INFO)
            logging.getLogger().setLevel(level)
        logger.info(
            "管理员更新配置 operator=%s hot=%s restart=%s",
            session.get("user_id"),
            sorted(hot),
            sorted(restart),
        )
        return JSONResponse(
            {
                "status": "ok",
                "applied": sorted(hot),
                "restart_required": sorted(restart),
            }
        )

    @app.post("/admin/api/probe_models")
    async def admin_api_probe_models(request: Request) -> JSONResponse:
        session = await _require_admin_session(request, api=True)
        _require_csrf(request, session)
        try:
            payload = await request.json()
        except ValueError:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="非法 JSON")
        if not isinstance(payload, dict):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="非法请求体")
        # 端点取页面上正在编辑的值，这样能先试通再保存；
        # 密钥前端拿不到明文（从不下发），留空就沿用已存的那把，
        # 与 OPENAI_API_KEY "留空表示保持不变" 的语义一致。
        raw_endpoint = payload.get("endpoint")
        raw_key = payload.get("api_key")
        endpoint = raw_endpoint.strip() if isinstance(raw_endpoint, str) else ""
        api_key = raw_key.strip() if isinstance(raw_key, str) else ""
        try:
            models = await list_openai_models(
                endpoint or settings.openai_endpoint,
                api_key or settings.openai_api_key,
            )
        except ModelProbeError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc
        logger.info(
            "拉取模型列表 operator=%s count=%s", session.get("user_id"), len(models)
        )
        return JSONResponse({"models": models, "count": len(models)})

    @app.get("/admin/api/chat_settings")
    async def admin_api_chat_settings_get(
        request: Request, chat_id: Optional[int] = None
    ) -> JSONResponse:
        session = await _require_admin_session(request, api=True)
        if chat_id is None:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="缺少 chat_id")
        if chat_id not in set(session["admin_chat_ids"]):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="无权管理该群")
        return JSONResponse(
            {"chat_id": chat_id, "fields": describe_for_chat(settings, chat_id)}
        )

    @app.put("/admin/api/chat_settings")
    async def admin_api_chat_settings_put(request: Request) -> JSONResponse:
        session = await _require_admin_session(request, api=True)
        _require_csrf(request, session)
        try:
            payload = await request.json()
        except ValueError:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="非法 JSON")
        try:
            chat_id = int(payload["chat_id"])
        except (KeyError, TypeError, ValueError) as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="chat_id 无效") from exc
        if chat_id not in set(session["admin_chat_ids"]):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="无权管理该群")

        cleaned, errors = validate_chat_values(payload.get("values") or {})
        if errors:
            return JSONResponse(
                {"detail": "配置校验失败", "errors": errors},
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        try:
            set_chat_overrides(chat_id, cleaned)
        except OSError as exc:
            logger.warning("写入按群配置覆盖文件失败: %s", exc)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="配置保存失败，请检查服务器日志",
            ) from exc
        logger.info(
            "管理员更新按群配置 operator=%s chat_id=%s overrides=%s",
            session.get("user_id"),
            chat_id,
            sorted(cleaned),
        )
        return JSONResponse({"status": "ok", "count": len(cleaned)})

    def _version_payload(info: dict) -> dict:
        """GET/POST 版本接口统一返回结构，前端 renderVersion 依赖这些字段。"""
        rollback = read_update_state()
        return {
            **info,
            "check_enabled": settings.update_check_enabled,
            "check_interval_seconds": settings.update_check_interval_seconds,
            "rollback_available": rollback is not None,
            "rollback_info": rollback,
        }

    @app.get("/admin/api/version")
    async def admin_api_version(request: Request) -> JSONResponse:
        await _require_admin_session(request, api=True)
        info = getattr(app.state, "version_info", None)
        if info is None:
            info = await check_latest_release()
            app.state.version_info = info
        return JSONResponse(_version_payload(info))

    @app.post("/admin/api/version/check")
    async def admin_api_version_check(request: Request) -> JSONResponse:
        session = await _require_admin_session(request, api=True)
        _require_csrf(request, session)
        info = await check_latest_release()
        app.state.version_info = info
        return JSONResponse(_version_payload(info))

    @app.get("/admin/api/update/status")
    async def admin_api_update_status(request: Request) -> JSONResponse:
        await _require_admin_session(request, api=True)
        status_info = getattr(app.state, "update_status", None) or {"state": "idle"}
        return JSONResponse(status_info)

    @app.post("/admin/api/update")
    async def admin_api_update(request: Request) -> JSONResponse:
        session = await _require_admin_session(request, api=True)
        _require_csrf(request, session)
        status_info = getattr(app.state, "update_status", None) or {"state": "idle"}
        if status_info.get("state") in {"pulling", "downloading", "installing", "restarting", "rolling_back"}:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail="已有更新/回滚任务在进行中"
            )
        # 先实时校验一次，确实有新版本才允许执行
        info = await check_latest_release()
        app.state.version_info = info
        if not info.get("update_available"):
            detail = info.get("error") or "当前已是最新版本，无需更新"
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=detail)

        status_info = {"state": "pending", "log": [], "error": None, "target": info.get("latest")}
        app.state.update_status = status_info

        async def _do_update() -> None:
            await notify_admins(
                app.state.bot,
                settings,
                f"🔄 开始更新到 {info.get('latest')}\n"
                f"操作人：{session.get('name')} ({session.get('user_id')})",
            )
            ok = await run_update(status_info, info)
            if ok:
                status_info["state"] = "restarting"
                logger.info(
                    "更新完成 operator=%s target=%s，即将自动重启",
                    session.get("user_id"),
                    info.get("latest"),
                )
                await notify_admins(
                    app.state.bot,
                    settings,
                    f"✅ 已更新到 {info.get('latest')}，服务即将自动重启",
                )
                schedule_restart(2.0, port=settings.web_port, host=settings.web_host)
            else:
                await notify_admins(
                    app.state.bot,
                    settings,
                    f"❌ 更新失败：{status_info.get('error') or '请查看后台日志'}",
                )

        task = asyncio.create_task(_run_updater_task(_do_update(), status_info, "更新"))
        app.state.update_task = task  # 持有强引用,防止后台任务被 GC 提前回收
        return JSONResponse({"status": "started", "target": info.get("latest")})

    @app.post("/admin/api/rollback")
    async def admin_api_rollback(request: Request) -> JSONResponse:
        session = await _require_admin_session(request, api=True)
        _require_csrf(request, session)
        state = read_update_state()
        if state is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail="没有可回滚的更新记录"
            )
        status_info = getattr(app.state, "update_status", None) or {"state": "idle"}
        if status_info.get("state") in {"pulling", "downloading", "installing", "restarting", "rolling_back"}:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail="已有更新/回滚任务在进行中"
            )
        status_info = {"state": "rolling_back", "log": [], "error": None}
        app.state.update_status = status_info

        async def _do_rollback() -> None:
            ok = await run_rollback(status_info)
            if ok:
                status_info["state"] = "restarting"
                logger.warning(
                    "已回滚到更新前状态 operator=%s from=%s",
                    session.get("user_id"),
                    state.get("from_version"),
                )
                await notify_admins(
                    app.state.bot,
                    settings,
                    "↩️ 已回滚到更新前状态，服务即将自动重启\n"
                    f"操作人：{session.get('name')} ({session.get('user_id')})",
                )
                schedule_restart(2.0, port=settings.web_port, host=settings.web_host)
            else:
                await notify_admins(
                    app.state.bot,
                    settings,
                    f"❌ 回滚失败：{status_info.get('error') or '请查看后台日志'}",
                )

        task = asyncio.create_task(_run_updater_task(_do_rollback(), status_info, "回滚"))
        app.state.update_task = task  # 持有强引用,防止后台任务被 GC 提前回收
        return JSONResponse({"status": "started"})

    @app.post("/admin/api/restart")
    async def admin_api_restart(request: Request) -> JSONResponse:
        session = await _require_admin_session(request, api=True)
        _require_csrf(request, session)
        logger.warning("管理员手动触发重启 operator=%s", session.get("user_id"))
        await notify_admins(
            app.state.bot,
            settings,
            f"🔁 服务被管理员手动重启\n操作人：{session.get('name')} ({session.get('user_id')})",
        )
        schedule_restart(1.5, port=settings.web_port, host=settings.web_host)
        return JSONResponse({"status": "restarting"})

    @app.post("/admin/api/shutdown")
    async def admin_api_shutdown(request: Request) -> JSONResponse:
        session = await _require_admin_session(request, api=True)
        _require_csrf(request, session)
        logger.warning("管理员请求关停服务 operator=%s", session.get("user_id"))
        await notify_admins(
            app.state.bot,
            settings,
            "⛔ 服务被管理员关停\n"
            f"操作人：{session.get('name')} ({session.get('user_id')})\n"
            "注意：若使用 systemd/pm2 等守护进程，服务可能会被自动拉起。",
        )
        schedule_shutdown(1.5)
        return JSONResponse({"status": "shutting_down"})

    @app.get("/healthz", response_model=None)
    async def health_check() -> Dict[str, Any]:
        """依赖状态检查。

        返回 ok / degraded 两态,degraded 时 HTTP 仍 200,
        但 status 字段标识出问题,方便监控系统告警。
        """
        details: Dict[str, str] = {}

        try:
            if store._db is None:
                details["sqlite"] = "disconnected"
            else:
                # 触发一次轻量读
                async with store._lock:
                    cursor = await store._db.execute("SELECT 1")
                    await cursor.fetchone()
                    await cursor.close()
                details["sqlite"] = "ok"
        except Exception as exc:  # pragma: no cover - 运行时异常
            details["sqlite"] = f"error: {exc.__class__.__name__}"

        redis_client = getattr(app.state, "redis_client", None)
        if redis_client is None:
            details["redis"] = "unknown"
        else:
            try:
                await redis_client.ping()
                details["redis"] = "ok"
            except Exception as exc:  # pragma: no cover
                details["redis"] = f"error: {exc.__class__.__name__}"

        polling_alive = getattr(app.state, "polling_alive", None)
        if polling_alive is None:
            details["polling"] = "unknown"
        else:
            details["polling"] = "ok" if polling_alive else "down"

        overall = "ok"
        for v in details.values():
            if v not in {"ok", "unknown"}:
                overall = "degraded"
                break

        return {"status": overall, "details": details}

    @app.get("/metrics", response_model=None)
    async def prometheus_metrics(request: Request):
        metrics = getattr(request.app.state, "metrics", None)
        if metrics is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="metrics 未启用,设置 ENABLE_METRICS=true 后重启",
            )
        from prometheus_client import CONTENT_TYPE_LATEST

        # PrometheusMetrics 使用自定义 CollectorRegistry,
        # 必须通过其 expose() 导出;全局 generate_latest() 只会拿到空的默认 registry
        if hasattr(metrics, "expose"):
            payload = metrics.expose()
        else:
            from prometheus_client import generate_latest

            payload = generate_latest()
        return JSONResponse(
            content=payload.decode("utf-8"),
            media_type=CONTENT_TYPE_LATEST,
        )

    @app.get("/verify/{token}", response_class=HTMLResponse)
    async def render_verification_page(request: Request, token: str) -> HTMLResponse:
        record = await store.get(token)
        context = _build_template_context(
            request,
            record,
            settings=settings,
            challenges=app.state.verify_challenges,
        )
        return templates.TemplateResponse(request, "verify.html", context)

    @app.post("/verify/{token}/challenge")
    async def refresh_verification_challenge(token: str) -> JSONResponse:
        record = await store.get(token)
        if record is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="验证链接无效")

        challenges: VerifyChallengeManager = app.state.verify_challenges
        max_attempts = max(1, int(getattr(settings, "verify_max_attempts", 5)))
        now = datetime.now(tz=UTC)
        if record.status == "verified":
            return JSONResponse({"status": "already_verified"})
        if challenges.is_locked(token, max_attempts):
            return JSONResponse(
                {
                    "status": "too_many_attempts",
                    "message": "验证失败次数过多，该链接已锁定，请回到 Telegram 重新加入群组获取新链接。",
                },
                status_code=status.HTTP_403_FORBIDDEN,
            )
        if record.status != "pending" or record.expire_at <= now:
            return JSONResponse({"status": "expired"})

        captcha_mode = resolve_captcha_mode(settings)
        if captcha_mode != "builtin":
            return JSONResponse(
                {
                    "status": "mode_mismatch",
                    "captcha_mode": captcha_mode,
                    "message": "当前未启用内置图形验证码，请刷新页面。",
                },
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        pow_difficulty = max(0, int(getattr(settings, "verify_builtin_pow_difficulty", 14)))
        min_submit = max(0.0, float(getattr(settings, "verify_min_submit_seconds", 1.5)))
        challenge = challenges.issue_builtin(token, pow_difficulty=pow_difficulty)
        return JSONResponse(
            {
                "status": "ok",
                "challenge": public_challenge_payload(
                    challenge, min_submit_seconds=min_submit
                ),
            }
        )

    @app.post("/verify/{token}")
    async def complete_verification(token: str, request: Request) -> JSONResponse:
        record = await store.get(token)
        if record is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="验证链接无效")

        challenges: VerifyChallengeManager = app.state.verify_challenges
        max_attempts = max(1, int(getattr(settings, "verify_max_attempts", 5)))
        now = datetime.now(tz=UTC)
        if record.status == "verified":
            return JSONResponse({"status": "already_verified"})
        if challenges.is_locked(token, max_attempts):
            return JSONResponse(
                {
                    "status": "too_many_attempts",
                    "message": "验证失败次数过多，该链接已锁定，请回到 Telegram 重新加入群组获取新链接。",
                },
                status_code=status.HTTP_403_FORBIDDEN,
            )
        if record.status != "pending":
            return JSONResponse({"status": "expired"})

        payload: dict[str, Any] = {}
        try:
            raw_body = await request.body()
            if raw_body:
                parsed_body = json.loads(raw_body.decode("utf-8"))
                if isinstance(parsed_body, dict):
                    payload = parsed_body
        except Exception:
            payload = {}

        client_ip = _client_ip(request, settings)
        ip_guard: VerifyIpGuard = app.state.verify_ip_guard
        redis_client = getattr(app.state, "redis_client", None)
        redis_prefix = getattr(settings, "redis_score_prefix", "")
        ip_max_passes = max(0, int(getattr(settings, "verify_ip_max_passes", 3)))
        ip_pass_window = max(60, int(getattr(settings, "verify_ip_pass_window_seconds", 600)))

        async def _lock_token_in_db(rec: VerificationRecord) -> JSONResponse:
            """达到最大试错上限后，立即将 DB 记录置为 failed 并删旧提示，
            确保用户退群重进时不会复用被锁死的旧 token，而是直接生成全新链接。"""
            failed_now = datetime.now(tz=UTC)
            marked = await store.mark_failed(rec.token, failed_now)
            if marked:
                _record_verification_metric(app, "failed")
                try:
                    await store.record_verification_event(
                        chat_id=rec.chat_id,
                        user_id=rec.user_id,
                        username=rec.username,
                        event="failed",
                        created_at=failed_now,
                    )
                except Exception as exc:  # pragma: no cover - 日志失败不阻断
                    logger.warning(
                        "记录验证锁定失败事件异常 chat_id=%s user_id=%s error=%r",
                        rec.chat_id,
                        rec.user_id,
                        exc,
                        exc_info=True,
                    )
                _spawn_web_task(
                    app,
                    delete_prompt_message(app.state.bot, rec),
                    "锁定验证删旧提示",
                )
            return JSONResponse(
                {
                    "status": "too_many_attempts",
                    "message": "验证失败次数过多，该链接已锁定，请回到 Telegram 重新加入群组获取新链接。",
                },
                status_code=status.HTTP_403_FORBIDDEN,
            )

        # token 级串行化,防止并发请求重复执行 lift_restrictions / announce;
        # 过期处理也在锁内进行(与清理器、admin 回调共用同一把锁),
        # 避免锁外快路径与清理器并发执行 ban_and_cleanup
        token_lock = await store.acquire_token_lock(token)
        try:
            async with token_lock:
                # 二次确认,避免前一个并发请求已处理
                record2 = await store.get(token)
                if record2 is None or record2.status == "verified":
                    return JSONResponse({"status": "already_verified"})
                if challenges.is_locked(token, max_attempts):
                    return await _lock_token_in_db(record2)
                if record2.status != "pending":
                    return JSONResponse({"status": "expired"})
                expired_now = datetime.now(tz=UTC)
                if record2.expire_at <= expired_now:
                    marked = await store.mark_failed(token, expired_now)
                    challenges.clear_token(token)
                    if marked:
                        _record_verification_metric(app, "expired")
                        try:
                            await store.record_verification_event(
                                chat_id=record2.chat_id,
                                user_id=record2.user_id,
                                username=record2.username,
                                event="expired",
                                created_at=expired_now,
                            )
                        except Exception as exc:  # pragma: no cover - 日志失败不阻断
                            logger.warning(
                                "记录过期事件失败 chat_id=%s user_id=%s error=%r",
                                record2.chat_id,
                                record2.user_id,
                                exc,
                                exc_info=True,
                            )
                        _spawn_web_task(
                            app,
                            ban_and_cleanup(
                                app.state.bot, store, record2, reason="expired_via_web"
                            ),
                            "过期验证清理",
                        )
                    return JSONResponse({"status": "expired"})

                # 单 IP 短期通过账号数配额检查（防机房/代理池批量过审）
                ip_allowed, ip_pass_count = await ip_guard.check_pass_quota(
                    ip=client_ip,
                    user_id=record2.user_id,
                    max_passes=ip_max_passes,
                    window_seconds=ip_pass_window,
                    redis_client=redis_client,
                    redis_prefix=redis_prefix,
                )
                if not ip_allowed:
                    logger.warning(
                        "触发单 IP 短期验证通过上限 ip=%s chat_id=%s user_id=%s count=%s limit=%s window=%ss",
                        client_ip,
                        record2.chat_id,
                        record2.user_id,
                        ip_pass_count,
                        ip_max_passes,
                        ip_pass_window,
                    )
                    return JSONResponse(
                        {
                            "status": "ip_quota_exceeded",
                            "message": "当前网络短时间内已完成过多验证，请稍后再试或更换网络。",
                        },
                        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                        headers={"Retry-After": str(min(ip_pass_window, 120))},
                    )

                captcha_mode = resolve_captcha_mode(settings)
                if captcha_mode == "misconfigured":
                    logger.error(
                        "VERIFY_CAPTCHA_MODE=turnstile 但未完整配置 TURNSTILE_SITE_KEY / TURNSTILE_SECRET_KEY"
                    )
                    return JSONResponse(
                        {
                            "status": "captcha_unavailable",
                            "message": "人机验证未完成配置，请联系群管理员检查 Turnstile 密钥。",
                        },
                        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    )

                if captcha_mode == "turnstile":
                    ts_response = str(payload.get("cf_turnstile_response") or "")
                    ts_secret = (getattr(settings, "turnstile_secret_key", None) or "").strip()
                    ts_ok, ts_err = await app.state.turnstile_verifier(
                        secret_key=ts_secret,
                        response_token=ts_response,
                        remote_ip=client_ip,
                        expected_cdata=turnstile_cdata_for_token(token),
                    )
                    if not ts_ok:
                        # 上游服务暂时不可用/连接超时不扣试错次数，避免外部网络抖动误锁正常用户
                        is_upstream_err = ("暂时不可用" in ts_err) or ("连接超时" in ts_err)
                        if not is_upstream_err:
                            failures = challenges.record_failure(token)
                            if failures >= max_attempts:
                                return await _lock_token_in_db(record2)
                            remaining = max(0, max_attempts - failures)
                        else:
                            remaining = max(0, max_attempts - challenges.get_failures(token))
                        return JSONResponse(
                            {
                                "status": "captcha_failed",
                                "message": ts_err or "人机验证未通过，请重试。",
                                "remaining_attempts": remaining,
                            },
                            status_code=status.HTTP_400_BAD_REQUEST,
                        )
                elif captcha_mode == "builtin":
                    min_submit = max(
                        0.0, float(getattr(settings, "verify_min_submit_seconds", 1.5))
                    )
                    pow_difficulty = max(
                        0, int(getattr(settings, "verify_builtin_pow_difficulty", 14))
                    )
                    check = challenges.verify_builtin(
                        token=token,
                        challenge_id=str(payload.get("challenge_id") or ""),
                        answer=str(payload.get("captcha_answer") or ""),
                        pow_nonce=str(payload.get("pow_nonce") or ""),
                        min_submit_seconds=min_submit,
                    )
                    if not check.ok:
                        if check.code == "too_fast":
                            return JSONResponse(
                                {
                                    "status": "too_fast",
                                    "message": check.message,
                                },
                                status_code=status.HTTP_400_BAD_REQUEST,
                            )
                        failures = challenges.record_failure(token)
                        if failures >= max_attempts:
                            return await _lock_token_in_db(record2)
                        next_ch = challenges.issue_builtin(
                            token, pow_difficulty=pow_difficulty
                        )
                        return JSONResponse(
                            {
                                "status": "captcha_failed",
                                "message": check.message,
                                "remaining_attempts": max(0, max_attempts - failures),
                                "next_challenge": public_challenge_payload(
                                    next_ch, min_submit_seconds=min_submit
                                ),
                            },
                            status_code=status.HTTP_400_BAD_REQUEST,
                        )

                # 先解禁、后落库:解禁失败时记录保持 pending,用户可重试;
                # 若先落库再解禁失败,记录停在 verified,用户会被永久禁言且无恢复路径
                success = await lift_restrictions(app.state.bot, record2)
                if not success:
                    # 异步通知管理员,避免 Telegram 抖动时通知循环把 500 响应拖成 504
                    _spawn_web_task(
                        app,
                        notify_admins(
                            app.state.bot,
                            settings,
                            f"⚠️ 用户 {record2.user_id} 完成验证但解除禁言失败"
                            f"(机器人权限不足或网络异常)，请检查机器人权限后让用户重试。",
                        ),
                        "解禁失败管理通知",
                    )
                    err_body: dict[str, Any] = {
                        "status": "bot_error",
                        "message": "机器人暂时无法解除限制，请稍后重试，或联系管理员。",
                    }
                    if captcha_mode == "builtin":
                        min_submit = max(
                            0.0, float(getattr(settings, "verify_min_submit_seconds", 1.5))
                        )
                        pow_difficulty = max(
                            0, int(getattr(settings, "verify_builtin_pow_difficulty", 14))
                        )
                        next_ch = challenges.issue_builtin(
                            token, pow_difficulty=pow_difficulty
                        )
                        err_body["next_challenge"] = public_challenge_payload(
                            next_ch, min_submit_seconds=min_submit
                        )
                    return JSONResponse(
                        err_body,
                        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    )

                updated = await store.mark_verified(token, verified_at=now)
                if not updated:
                    # 并发请求已在等待锁期间完成落库;此时解禁幂等已成功,无副作用
                    challenges.clear_token(token)
                    return JSONResponse({"status": "already_verified"})

                record2.status = "verified"
                record2.verified_at = now
                challenges.clear_token(token)
                await ip_guard.record_pass(
                    ip=client_ip,
                    user_id=record2.user_id,
                    window_seconds=ip_pass_window,
                    redis_client=redis_client,
                    redis_prefix=redis_prefix,
                )

                try:
                    await store.record_verification_event(
                        chat_id=record2.chat_id,
                        user_id=record2.user_id,
                        username=record2.username,
                        event="verified",
                        created_at=now,
                    )
                except Exception as exc:  # pragma: no cover - 日志失败不阻断
                    logger.warning(
                        "记录验证成功事件失败 chat_id=%s user_id=%s error=%r",
                        record2.chat_id,
                        record2.user_id,
                        exc,
                        exc_info=True,
                    )
                await store.delete(token)
                # 删旧提示与群欢迎公告放后台异步执行,解禁并落库后立刻返回响应,
                # 避免连续多次 Telegram API 调用拖死 HTTP 请求触发反代 504 超时
                announce_ttl = resolve_chat(settings, record2.chat_id, "message_ttl_seconds")
                _spawn_web_task(
                    app,
                    _finalize_verification_notifications(
                        app.state.bot, record2, announce_ttl
                    ),
                    "验证成功群通知",
                )
        finally:
            # 异常路径也要释放,避免 _token_locks 常驻残留
            await store.release_token_lock(token)

        _record_verification_metric(app, "verified")
        return JSONResponse({"status": "ok"})

    return app


def _build_template_context(
    request: Request,
    record: VerificationRecord | None,
    *,
    settings: Any = None,
    challenges: Optional[VerifyChallengeManager] = None,
) -> Dict[str, Any]:
    captcha_mode = "off"
    turnstile_site_key = ""
    turnstile_cdata = ""
    builtin_challenge: Optional[dict[str, Any]] = None

    if record is None:
        message = "验证链接无效或已被使用。"
        show_button = False
    else:
        now = datetime.now(tz=UTC)
        max_attempts = max(1, int(getattr(settings, "verify_max_attempts", 5)))
        if record.status == "verified":
            message = "该链接已验证成功，可返回 Telegram。"
            show_button = False
        elif challenges is not None and challenges.is_locked(record.token, max_attempts):
            message = "验证失败次数过多，该链接已锁定，请回到 Telegram 重新加入群组获取新链接。"
            show_button = False
        elif record.status != "pending" or record.expire_at <= now:
            message = "验证链接已过期，请回到 Telegram 重新加入群组获取。"
            show_button = False
        else:
            captcha_mode = (
                resolve_captcha_mode(settings) if settings is not None else "off"
            )
            if captcha_mode == "misconfigured":
                message = "人机验证配置不完整（缺少 Turnstile 密钥），请联系群管理员。"
                show_button = False
            elif captcha_mode == "turnstile":
                message = "请先完成下方人机验证，再点击「完成验证」解锁群内发言权限。"
                show_button = True
                turnstile_site_key = (
                    getattr(settings, "turnstile_site_key", None) or ""
                ).strip()
                turnstile_cdata = turnstile_cdata_for_token(record.token)
            elif captcha_mode == "builtin":
                message = "请输入下方图片中的 4 位字符，完成后点击「完成验证」。"
                show_button = True
                pow_difficulty = max(
                    0, int(getattr(settings, "verify_builtin_pow_difficulty", 14))
                )
                min_submit = max(
                    0.0, float(getattr(settings, "verify_min_submit_seconds", 1.5))
                )
                if challenges is not None:
                    ch = challenges.issue_builtin(
                        record.token, pow_difficulty=pow_difficulty
                    )
                    builtin_challenge = public_challenge_payload(
                        ch, min_submit_seconds=min_submit
                    )
            else:
                message = "请点击下方按钮完成验证。\n"
                show_button = True

    return {
        "request": request,
        "message": message,
        "show_button": show_button,
        "captcha_mode": captcha_mode,
        "turnstile_site_key": turnstile_site_key,
        "turnstile_action": TURNSTILE_ACTION,
        "turnstile_cdata": turnstile_cdata,
        "builtin_challenge": builtin_challenge,
    }


def _verify_telegram_login(
    auth_data: dict[str, str],
    bot_token: str,
    max_age_seconds: int = 300,
) -> bool:
    received_hash = auth_data.get("hash")
    auth_date_raw = auth_data.get("auth_date")
    if not received_hash or not auth_date_raw:
        return False
    try:
        auth_date = int(auth_date_raw)
    except ValueError:
        return False
    now = int(time.time())
    # 拒绝过老的签名 (防重放) + 拒绝来自未来的签名 (防系统时钟欺骗)
    if now - auth_date > max_age_seconds or auth_date - now > 60:
        return False

    data_check_string = "\n".join(
        f"{key}={value}"
        for key, value in sorted(auth_data.items())
        if key != "hash"
    )
    secret_key = hashlib.sha256(bot_token.encode("utf-8")).digest()
    calculated_hash = hmac.new(
        secret_key,
        data_check_string.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(calculated_hash, received_hash)


async def _admin_chat_ids_for_user(bot, chat_ids: set[int], user_id: int) -> set[int]:
    allowed: set[int] = set()
    for chat_id in chat_ids:
        try:
            member = await bot.get_chat_member(chat_id, user_id)
        except (TelegramBadRequest, TelegramForbiddenError):
            continue
        if member.status in ADMIN_STATUSES:
            allowed.add(chat_id)
    return allowed


async def _require_admin_session(request: Request, *, api: bool) -> dict | RedirectResponse:
    settings: Settings = request.app.state.settings
    if not settings.admin_web_enabled:
        if api:
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE)
        return RedirectResponse("/admin/login", status_code=status.HTTP_302_FOUND)

    token = request.cookies.get(ADMIN_COOKIE_NAME)
    sessions = request.app.state.admin_sessions
    session = sessions.get(token) if token else None
    if not session or int(session.get("expires_at", 0)) <= int(time.time()):
        if token:
            sessions.pop(token, None)
        if api:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="未登录")
        return RedirectResponse("/admin/login", status_code=status.HTTP_302_FOUND)
    return session


__all__ = ["create_web_app"]


def _record_verification_metric(app, result: str) -> None:
    """安全记录验证结果指标；指标未启用或异常时不影响主流程。"""
    metrics = getattr(app.state, "metrics", None)
    if metrics is None:
        return
    try:
        metrics.record_verification(result=result)
    except Exception:  # pragma: no cover - 指标异常不阻断
        pass


# 保留 Optional 占位,兼容历史导入
_unused: Optional[VerificationStore] = None


def _is_secure_request(request: Request, settings: Settings) -> bool:
    if request.url.scheme == "https":
        return True
    if settings.admin_behind_proxy:
        forwarded = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
        if forwarded == "https":
            return True
    return False


def _client_ip(request: Request, settings: Settings) -> str:
    if settings.admin_behind_proxy:
        xff = request.headers.get("x-forwarded-for")
        if xff:
            return xff.split(",")[0].strip()
        real = request.headers.get("x-real-ip")
        if real:
            return real.strip()
    if request.client:
        return request.client.host or "-"
    return "-"


def _require_csrf(request: Request, session: dict) -> None:
    sent = request.headers.get("x-csrf-token") or ""
    cookie = request.cookies.get(ADMIN_CSRF_COOKIE_NAME) or ""
    expected = session.get("csrf", "")
    if not sent or not expected:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="CSRF 校验失败")
    if not hmac.compare_digest(sent, expected) or not hmac.compare_digest(cookie, expected):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="CSRF 校验失败")


class _SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """统一注入安全响应头,所有路由生效。"""

    async def dispatch(self, request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault(
            "Permissions-Policy",
            "camera=(), microphone=(), geolocation=()",
        )
        # /admin 与 /verify 接口不允许缓存,避免敏感数据或一次性验证码挑战落缓存
        if request.url.path.startswith("/admin") or request.url.path.startswith("/verify"):
            response.headers["Cache-Control"] = "no-store"
            response.headers["Pragma"] = "no-cache"
        # 只有当请求确实是 HTTPS 时才发 HSTS,避免开发环境被锁
        settings: Settings = request.app.state.settings
        if _is_secure_request(request, settings):
            response.headers.setdefault(
                "Strict-Transport-Security",
                "max-age=31536000; includeSubDomains",
            )
        return response


class _AdminRateLimitMiddleware(BaseHTTPMiddleware):
    """对 /admin/* 做按 IP 滑窗限流,默认 60 次/分钟,可配置。"""

    async def dispatch(self, request, call_next):
        if not request.url.path.startswith("/admin"):
            return await call_next(request)
        settings: Settings = request.app.state.settings
        limit = settings.admin_rate_limit_per_min
        if limit <= 0:
            return await call_next(request)

        ip = _client_ip(request, settings)
        now = int(time.time())
        window = now // 60
        key = f"{ip}:{window}"
        buckets: dict = request.app.state.rate_buckets

        # 定期清理旧窗口,避免内存膨胀
        if len(buckets) > 10000:
            stale = [k for k in buckets if not k.endswith(f":{window}")]
            for k in stale[:5000]:
                buckets.pop(k, None)

        count = buckets.get(key, 0) + 1
        buckets[key] = count
        if count > limit:
            logger.warning("admin 限流命中 ip=%s path=%s count=%s", ip, request.url.path, count)
            return JSONResponse(
                {"detail": "请求过于频繁，请稍后再试"},
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                headers={"Retry-After": "30"},
            )
        return await call_next(request)


class _VerifyRateLimitMiddleware(BaseHTTPMiddleware):
    """对 /verify/* 做按 IP 每分钟频控，防止机房/代理池批量刷验证接口。"""

    async def dispatch(self, request, call_next):
        if not request.url.path.startswith("/verify/"):
            return await call_next(request)
        settings: Settings = request.app.state.settings
        limit = int(getattr(settings, "verify_rate_limit_per_min", 20))
        if limit <= 0:
            return await call_next(request)

        ip = _client_ip(request, settings)
        ip_guard: VerifyIpGuard = request.app.state.verify_ip_guard
        allowed, count = ip_guard.check_request_rate(ip, limit)
        if not allowed:
            logger.warning(
                "verify 限流命中 ip=%s path=%s count=%s limit=%s",
                ip,
                request.url.path,
                count,
                limit,
            )
            accept = (request.headers.get("accept") or "").lower()
            if request.method != "GET" or "application/json" in accept:
                return JSONResponse(
                    {
                        "status": "rate_limited",
                        "detail": "请求过于频繁，请稍后再试。",
                        "message": "请求过于频繁，请稍后再试。",
                    },
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    headers={"Retry-After": "30"},
                )
            return HTMLResponse(
                "<!DOCTYPE html><html lang='zh-CN'><head><meta charset='UTF-8'/>"
                "<meta name='viewport' content='width=device-width,initial-scale=1'/>"
                "<title>请求过于频繁</title></head>"
                "<body style='font-family:sans-serif;padding:40px 20px;text-align:center'>"
                "<h2>请求过于频繁</h2><p>当前网络访问验证页面过于频繁，请 30 秒后重试。</p>"
                "</body></html>",
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                headers={"Retry-After": "30"},
            )
        return await call_next(request)
