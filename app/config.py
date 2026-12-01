from __future__ import annotations

import importlib
import importlib.util
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional


def _maybe_load_dotenv() -> None:
    if importlib.util.find_spec("dotenv") is None:
        return
    dotenv = importlib.import_module("dotenv")
    dotenv.load_dotenv()  # type: ignore[attr-defined]


_maybe_load_dotenv()


@dataclass(slots=True)
class Settings:
    """应用运行时配置。"""

    bot_token: str
    bot_username: str
    verify_base_url: str
    web_host: str
    web_port: int
    database_path: Path
    verification_timeout_seconds: int
    cleanup_interval_seconds: int
    allowed_chat_ids: set[int]
    ssl_cert_file: Optional[Path]
    ssl_key_file: Optional[Path]
    ssl_ca_file: Optional[Path]
    message_ttl_seconds: Optional[int]
    ai_enabled: bool
    ad_guard_enabled: bool
    # 管理员意图（是否希望开启广告守卫）。ad_guard_enabled 是"有效值"，
    # 由意图 + ai_enabled + 端点/密钥是否齐备共同决定；两者可能不一致。
    ad_guard_enabled_intent: bool
    ad_guard_rules_file: Optional[Path]
    ad_guard_provider: str
    ad_guard_threshold: float
    ollama_endpoint: Optional[str]
    ollama_model: str
    ollama_timeout_seconds: int
    ad_guard_ban: bool
    # 是否对其他 bot 账号的消息也执行广告检测/关键词删除(广告号常用 bot 发广告绕过)
    ad_guard_include_bots: bool
    # 是否禁止以频道身份(频道马甲)在群内发言
    ad_guard_block_sender_chat: bool
    # 频道身份发言除了删除外,是否同时 ban_sender_chat 封禁该频道在本群发言
    ad_guard_ban_sender_chat: bool
    # 群内封禁/踢出/手动解封成功后是否同步到关联频道
    sync_ban_to_linked_channel: bool
    # 图片多模态检测与消息行为风控
    ad_guard_image_enabled: bool
    ad_guard_message_rate_limit: int
    ad_guard_message_rate_window_seconds: int
    # 特殊消息类型策略: off / new_member / all
    contact_message_policy: str
    story_message_policy: str
    voice_message_policy: str
    openai_endpoint: Optional[str]
    openai_model: str
    openai_api_key: Optional[str]
    openai_timeout_seconds: int
    ad_guard_min_length: int
    log_level: str
    redis_url: str
    redis_score_prefix: str
    ad_guard_score_skip_threshold: int
    ad_guard_score_ban_threshold: int
    warn_limit: int
    ad_vote_duration_seconds: int
    telegram_proxy: Optional[str]
    enable_metrics: bool
    ad_guard_llm_concurrency: int
    admin_web_enabled: bool
    admin_session_ttl_seconds: int
    admin_max_sessions_per_user: int
    admin_rate_limit_per_min: int
    admin_behind_proxy: bool
    admin_auth_age_seconds: int
    keyword_reply_enabled: bool
    keyword_reply_rules_file: Optional[Path]
    keyword_reply_cooldown_seconds: int
    keyword_deletion_enabled: bool
    keyword_deletion_rules_file: Optional[Path]
    update_check_enabled: bool
    update_check_interval_seconds: int
    # Web 入群验证人机校验与 IP 防批量
    verify_captcha_mode: str = "auto"
    turnstile_site_key: Optional[str] = None
    turnstile_secret_key: Optional[str] = None
    verify_builtin_pow_difficulty: int = 14
    verify_min_submit_seconds: float = 1.5
    verify_max_attempts: int = 5
    verify_rate_limit_per_min: int = 20
    verify_ip_max_passes: int = 3
    verify_ip_pass_window_seconds: int = 600


def _mask_secret(value: Optional[str]) -> str:
    if not value:
        return "<unset>"
    if len(value) <= 8:
        return "***"
    return f"{value[:4]}***{value[-4:]}"


def describe_effective_config(settings: "Settings") -> dict:
    """返回一份脱敏的 effective config 快照,供启动日志输出。

    所有 token / api_key 字段都会被掩码,不会泄露真实密钥。
    """
    return {
        "bot_username": settings.bot_username or "<unset>",
        "verify_base_url": settings.verify_base_url,
        "web": {"host": settings.web_host, "port": settings.web_port},
        "database_path": str(settings.database_path),
        "verification_timeout_seconds": settings.verification_timeout_seconds,
        "cleanup_interval_seconds": settings.cleanup_interval_seconds,
        "verify_guard": {
            "captcha_mode": settings.verify_captcha_mode,
            "turnstile_site_key": settings.turnstile_site_key or "<unset>",
            "turnstile_secret_key": _mask_secret(settings.turnstile_secret_key),
            "builtin_pow_difficulty": settings.verify_builtin_pow_difficulty,
            "min_submit_seconds": settings.verify_min_submit_seconds,
            "max_attempts": settings.verify_max_attempts,
            "rate_limit_per_min": settings.verify_rate_limit_per_min,
            "ip_max_passes": settings.verify_ip_max_passes,
            "ip_pass_window_seconds": settings.verify_ip_pass_window_seconds,
        },
        "allowed_chat_ids": sorted(settings.allowed_chat_ids),
        "message_ttl_seconds": settings.message_ttl_seconds,
        "ai_enabled": settings.ai_enabled,
        "ad_guard": {
            "enabled": settings.ad_guard_enabled,
            "enabled_intent": settings.ad_guard_enabled_intent,
            "provider": settings.ad_guard_provider,
            "threshold": settings.ad_guard_threshold,
            "min_length": settings.ad_guard_min_length,
            "ban": settings.ad_guard_ban,
            "include_bots": settings.ad_guard_include_bots,
            "score_skip_threshold": settings.ad_guard_score_skip_threshold,
            "score_ban_threshold": settings.ad_guard_score_ban_threshold,
            "vote_duration_seconds": settings.ad_vote_duration_seconds,
            "llm_concurrency": settings.ad_guard_llm_concurrency,
            "rules_file": str(settings.ad_guard_rules_file) if settings.ad_guard_rules_file else None,
        },
        "ollama": {
            "endpoint": settings.ollama_endpoint or "<unset>",
            "model": settings.ollama_model,
            "timeout_seconds": settings.ollama_timeout_seconds,
        },
        "openai": {
            "endpoint": settings.openai_endpoint or "https://api.openai.com(默认)",
            "model": settings.openai_model,
            "api_key": _mask_secret(settings.openai_api_key),
            "timeout_seconds": settings.openai_timeout_seconds,
        },
        "redis": {
            "url": settings.redis_url,
            "score_prefix": settings.redis_score_prefix,
        },
        "telegram_proxy": "set" if settings.telegram_proxy else "<unset>",
        "ssl": {
            "cert_file": str(settings.ssl_cert_file) if settings.ssl_cert_file else None,
            "key_file": str(settings.ssl_key_file) if settings.ssl_key_file else None,
            "ca_file": str(settings.ssl_ca_file) if settings.ssl_ca_file else None,
        },
        "metrics_enabled": settings.enable_metrics,
        "keyword_reply": {
            "enabled": settings.keyword_reply_enabled,
            "rules_file": str(settings.keyword_reply_rules_file)
            if settings.keyword_reply_rules_file
            else None,
            "cooldown_seconds": settings.keyword_reply_cooldown_seconds,
        },
        "keyword_deletion": {
            "enabled": settings.keyword_deletion_enabled,
            "rules_file": str(settings.keyword_deletion_rules_file)
            if settings.keyword_deletion_rules_file
            else None,
        },
        "admin_web": {
            "enabled": settings.admin_web_enabled,
            "session_ttl_seconds": settings.admin_session_ttl_seconds,
            "max_sessions_per_user": settings.admin_max_sessions_per_user,
            "rate_limit_per_min": settings.admin_rate_limit_per_min,
            "behind_proxy": settings.admin_behind_proxy,
            "auth_age_seconds": settings.admin_auth_age_seconds,
        },
        "log_level": settings.log_level,
        "warn_limit": settings.warn_limit,
        "update_check": {
            "enabled": settings.update_check_enabled,
            "interval_seconds": settings.update_check_interval_seconds,
        },
        "bot_token": _mask_secret(settings.bot_token),
    }


def _read_env(key: str, default: str | None = None, required: bool = False) -> str:
    value = os.getenv(key, default)
    if required and (value is None or value.strip() == ""):
        raise RuntimeError(f"环境变量 {key} 未设置")
    if value is None:
        return ""
    return value


def _read_bool(value: str, default: bool = False) -> bool:
    if value.strip() == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _parse_allowed_chat_ids(raw: str) -> set[int]:
    ids: set[int] = set()
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        try:
            ids.add(int(item))
        except ValueError as exc:  # pragma: no cover - 配置错误时直接报错
            raise RuntimeError(f"ALLOWED_CHAT_IDS 包含无效的数字：{item}") from exc
    return ids


def _resolve_optional_path(raw: str) -> Optional[Path]:
    raw = raw.strip()
    if not raw:
        return None
    path = Path(raw).expanduser()
    return path.resolve(strict=False)


def load_settings() -> Settings:
    bot_token = _read_env("TELEGRAM_BOT_TOKEN", required=True)
    verify_base_url = _read_env("VERIFY_BASE_URL", "http://localhost:8000")
    web_host = _read_env("WEB_HOST", "0.0.0.0")
    web_port = int(_read_env("WEB_PORT", "8000"))
    database_path = Path(_read_env("DATABASE_PATH", "data/verifications.sqlite3")).resolve()
    verification_timeout_seconds = int(
        _read_env("VERIFICATION_TIMEOUT_SECONDS", "600")
    )
    cleanup_interval_seconds = int(
        _read_env("CLEANUP_INTERVAL_SECONDS", "300")
    )
    allowed_chat_ids = _parse_allowed_chat_ids(_read_env("ALLOWED_CHAT_IDS", ""))
    ssl_cert_file = _resolve_optional_path(_read_env("SSL_CERT_FILE", ""))
    ssl_key_file = _resolve_optional_path(_read_env("SSL_KEY_FILE", ""))
    ssl_ca_file = _resolve_optional_path(_read_env("SSL_CA_FILE", ""))
    message_ttl_raw = _read_env("MESSAGE_TTL_SECONDS", "")
    message_ttl_seconds = int(message_ttl_raw) if message_ttl_raw.strip() else None
    ai_enabled = _read_bool(_read_env("AI_ENABLED", "true"))
    ad_guard_enabled_raw = _read_bool(_read_env("AD_GUARD_ENABLED", "false"))
    ad_guard_rules_file_raw = _read_env("AD_GUARD_RULES_FILE", "config/ad_guard_rules.json")
    ad_guard_rules_file = _resolve_optional_path(ad_guard_rules_file_raw)
    ad_guard_provider = _read_env("AD_GUARD_PROVIDER", "ollama").strip().lower() or "ollama"
    # 兼容旧的 "hunyuan" 值,统一归一化为 "openai"
    if ad_guard_provider == "hunyuan":
        ad_guard_provider = "openai"
    if ad_guard_provider not in {"ollama", "openai"}:
        raise RuntimeError("AD_GUARD_PROVIDER 仅支持 'ollama' 或 'openai'")
    ad_guard_threshold = float(_read_env("AD_GUARD_THRESHOLD", "0.8"))
    # 短消息跳过 LLM 检测（0 = 不跳过）；启发式规则不受此限制
    ad_guard_min_length = max(int(_read_env("AD_GUARD_MIN_LENGTH", "0")), 0)
    log_level = _read_env("LOG_LEVEL", "INFO").strip().upper() or "INFO"
    ollama_endpoint = _read_env("OLLAMA_ENDPOINT", "") or None
    ollama_model = _read_env("OLLAMA_MODEL", "qwen3:0.6b")
    ollama_timeout_seconds_raw = int(_read_env("OLLAMA_TIMEOUT_SECONDS", "30"))
    ollama_timeout_seconds = max(ollama_timeout_seconds_raw, 30)
    ad_guard_ban = _read_bool(_read_env("AD_GUARD_BAN", "false"))
    ad_guard_include_bots = _read_bool(_read_env("AD_GUARD_INCLUDE_BOTS", "true"), True)
    ad_guard_block_sender_chat = _read_bool(
        _read_env("AD_GUARD_BLOCK_SENDER_CHAT", "true"), True
    )
    ad_guard_ban_sender_chat = _read_bool(_read_env("AD_GUARD_BAN_SENDER_CHAT", "true"), True)
    sync_ban_to_linked_channel = _read_bool(
        _read_env("SYNC_BAN_TO_LINKED_CHANNEL", "true"), True
    )
    ad_guard_image_enabled = _read_bool(_read_env("AD_GUARD_IMAGE_ENABLED", "true"), True)
    ad_guard_message_rate_limit = max(int(_read_env("AD_GUARD_MESSAGE_RATE_LIMIT", "15")), 0)
    ad_guard_message_rate_window_seconds = max(
        int(_read_env("AD_GUARD_MESSAGE_RATE_WINDOW_SECONDS", "60")), 1
    )
    contact_message_policy = _read_env("CONTACT_MESSAGE_POLICY", "off").strip().lower()
    story_message_policy = _read_env("STORY_MESSAGE_POLICY", "off").strip().lower()
    voice_message_policy = _read_env("VOICE_MESSAGE_POLICY", "off").strip().lower()
    for policy_key, policy_value in (
        ("CONTACT_MESSAGE_POLICY", contact_message_policy),
        ("STORY_MESSAGE_POLICY", story_message_policy),
        ("VOICE_MESSAGE_POLICY", voice_message_policy),
    ):
        if policy_value not in {"off", "new_member", "all"}:
            raise RuntimeError(f"{policy_key} 仅支持 off / new_member / all")
    # OpenAI 兼容端点;旧名 HUNYUAN_* 仍兼容读取,但优先用 OPENAI_*
    openai_endpoint = (
        _read_env("OPENAI_ENDPOINT", "") or _read_env("HUNYUAN_ENDPOINT", "")
    ) or None
    openai_model = (
        _read_env("OPENAI_MODEL", "") or _read_env("HUNYUAN_MODEL", "")
    ) or "gpt-4o-mini"
    openai_api_key = (
        _read_env("OPENAI_API_KEY", "") or _read_env("HUNYUAN_API_KEY", "")
    ) or None
    openai_timeout_seconds_raw_str = (
        _read_env("OPENAI_TIMEOUT_SECONDS", "")
        or _read_env("HUNYUAN_TIMEOUT_SECONDS", "30")
    )
    openai_timeout_seconds = max(int(openai_timeout_seconds_raw_str), 30)
    redis_url = _read_env("REDIS_URL", "redis://localhost:6379/0")
    redis_score_prefix = _read_env("REDIS_SCORE_PREFIX", "telegram_group_guard_bot:adscore") or "telegram_group_guard_bot:adscore"
    ad_guard_score_skip_threshold = int(_read_env("AD_GUARD_SCORE_SKIP_THRESHOLD", "3"))
    ad_guard_score_ban_threshold = int(_read_env("AD_GUARD_SCORE_BAN_THRESHOLD", "-10"))
    warn_limit = max(int(_read_env("WARN_LIMIT", "3")), 1)
    ad_vote_duration_seconds = max(int(_read_env("AD_VOTE_DURATION_SECONDS", "30")), 1)
    telegram_proxy_raw = _read_env("TELEGRAM_PROXY", "").strip()
    telegram_proxy = telegram_proxy_raw or None
    enable_metrics = _read_bool(_read_env("ENABLE_METRICS", "false"))
    ad_guard_llm_concurrency = max(int(_read_env("AD_GUARD_LLM_CONCURRENCY", "4")), 1)
    admin_web_enabled = _read_bool(_read_env("ADMIN_WEB_ENABLED", "true"), True)
    admin_session_ttl_seconds = max(int(_read_env("ADMIN_SESSION_TTL_SECONDS", "28800")), 300)
    admin_max_sessions_per_user = max(int(_read_env("ADMIN_MAX_SESSIONS_PER_USER", "5")), 1)
    admin_rate_limit_per_min = max(int(_read_env("ADMIN_RATE_LIMIT_PER_MIN", "60")), 5)
    admin_behind_proxy = _read_bool(_read_env("ADMIN_BEHIND_PROXY", "false"), False)
    admin_auth_age_seconds = max(int(_read_env("ADMIN_AUTH_AGE_SECONDS", "300")), 60)
    keyword_reply_enabled = _read_bool(_read_env("KEYWORD_REPLY_ENABLED", "false"))
    keyword_reply_rules_file = _resolve_optional_path(
        _read_env("KEYWORD_REPLY_RULES_FILE", "config/keyword_replies.json")
    )
    keyword_reply_cooldown_seconds = max(
        int(_read_env("KEYWORD_REPLY_COOLDOWN_SECONDS", "60")), 0
    )
    keyword_deletion_enabled = _read_bool(_read_env("KEYWORD_DELETION_ENABLED", "false"))
    keyword_deletion_rules_file = _resolve_optional_path(
        _read_env("KEYWORD_DELETION_RULES_FILE", "config/keyword_deletions.json")
    )
    update_check_enabled = _read_bool(_read_env("UPDATE_CHECK_ENABLED", "true"), True)
    update_check_interval_seconds = max(
        int(_read_env("UPDATE_CHECK_INTERVAL_SECONDS", "21600")), 300
    )
    verify_captcha_mode = _read_env("VERIFY_CAPTCHA_MODE", "auto").strip().lower() or "auto"
    if verify_captcha_mode not in {"auto", "turnstile", "builtin", "off"}:
        raise RuntimeError(
            "VERIFY_CAPTCHA_MODE 仅支持 'auto' / 'turnstile' / 'builtin' / 'off'"
        )
    turnstile_site_key = _read_env("TURNSTILE_SITE_KEY", "").strip() or None
    turnstile_secret_key = _read_env("TURNSTILE_SECRET_KEY", "").strip() or None
    verify_builtin_pow_difficulty = max(
        0, min(int(_read_env("VERIFY_BUILTIN_POW_DIFFICULTY", "14")), 22)
    )
    verify_min_submit_seconds = max(
        0.0, min(float(_read_env("VERIFY_MIN_SUBMIT_SECONDS", "1.5")), 30.0)
    )
    verify_max_attempts = max(1, min(int(_read_env("VERIFY_MAX_ATTEMPTS", "5")), 20))
    verify_rate_limit_per_min = max(0, int(_read_env("VERIFY_RATE_LIMIT_PER_MIN", "20")))
    verify_ip_max_passes = max(0, int(_read_env("VERIFY_IP_MAX_PASSES", "3")))
    verify_ip_pass_window_seconds = max(
        60, int(_read_env("VERIFY_IP_PASS_WINDOW_SECONDS", "600"))
    )

    database_path.parent.mkdir(parents=True, exist_ok=True)

    effective_ad_guard_enabled = False
    if ai_enabled and ad_guard_enabled_raw:
        if ad_guard_provider == "ollama":
            effective_ad_guard_enabled = bool(ollama_endpoint)
        else:
            effective_ad_guard_enabled = bool(openai_api_key)

    bot_username = _read_env("TELEGRAM_BOT_USERNAME", required=True).lstrip("@")

    # 显式配置校验:用户配置了 ad_guard_enabled=true 但缺少关键依赖时,
    # 启动阶段就 fail,避免运行时静默跳过让用户误以为在保护
    if ad_guard_enabled_raw and ai_enabled and not effective_ad_guard_enabled:
        missing = (
            "OLLAMA_ENDPOINT" if ad_guard_provider == "ollama" else "OPENAI_API_KEY"
        )
        raise RuntimeError(
            f"AD_GUARD_ENABLED=true 且 AI_ENABLED=true,但未配置 {missing},"
            f"广告守卫不会生效。请补齐配置或将 AD_GUARD_ENABLED 设为 false。"
        )

    return Settings(
        bot_token=bot_token,
        bot_username=bot_username,
        verify_base_url=verify_base_url.rstrip("/"),
        web_host=web_host,
        web_port=web_port,
        database_path=database_path,
        verification_timeout_seconds=verification_timeout_seconds,
        cleanup_interval_seconds=cleanup_interval_seconds,
        allowed_chat_ids=allowed_chat_ids,
        ssl_cert_file=ssl_cert_file,
        ssl_key_file=ssl_key_file,
        ssl_ca_file=ssl_ca_file,
        message_ttl_seconds=message_ttl_seconds,
        ai_enabled=ai_enabled,
        ad_guard_enabled=effective_ad_guard_enabled,
        ad_guard_enabled_intent=ad_guard_enabled_raw,
        ad_guard_rules_file=ad_guard_rules_file,
        ad_guard_provider=ad_guard_provider,
        ad_guard_threshold=ad_guard_threshold,
        ollama_endpoint=ollama_endpoint,
        ollama_model=ollama_model,
        ollama_timeout_seconds=ollama_timeout_seconds,
        ad_guard_ban=ad_guard_ban,
        ad_guard_include_bots=ad_guard_include_bots,
        ad_guard_block_sender_chat=ad_guard_block_sender_chat,
        ad_guard_ban_sender_chat=ad_guard_ban_sender_chat,
        sync_ban_to_linked_channel=sync_ban_to_linked_channel,
        ad_guard_image_enabled=ad_guard_image_enabled,
        ad_guard_message_rate_limit=ad_guard_message_rate_limit,
        ad_guard_message_rate_window_seconds=ad_guard_message_rate_window_seconds,
        contact_message_policy=contact_message_policy,
        story_message_policy=story_message_policy,
        voice_message_policy=voice_message_policy,
        openai_endpoint=openai_endpoint,
        openai_model=openai_model,
        openai_api_key=openai_api_key,
        openai_timeout_seconds=openai_timeout_seconds,
        ad_guard_min_length=ad_guard_min_length,
        log_level=log_level,
        redis_url=redis_url,
        redis_score_prefix=redis_score_prefix,
        ad_guard_score_skip_threshold=ad_guard_score_skip_threshold,
        ad_guard_score_ban_threshold=ad_guard_score_ban_threshold,
        warn_limit=warn_limit,
        ad_vote_duration_seconds=ad_vote_duration_seconds,
        telegram_proxy=telegram_proxy,
        enable_metrics=enable_metrics,
        ad_guard_llm_concurrency=ad_guard_llm_concurrency,
        admin_web_enabled=admin_web_enabled,
        admin_session_ttl_seconds=admin_session_ttl_seconds,
        admin_max_sessions_per_user=admin_max_sessions_per_user,
        admin_rate_limit_per_min=admin_rate_limit_per_min,
        admin_behind_proxy=admin_behind_proxy,
        admin_auth_age_seconds=admin_auth_age_seconds,
        keyword_reply_enabled=keyword_reply_enabled,
        keyword_reply_rules_file=keyword_reply_rules_file,
        keyword_reply_cooldown_seconds=keyword_reply_cooldown_seconds,
        keyword_deletion_enabled=keyword_deletion_enabled,
        keyword_deletion_rules_file=keyword_deletion_rules_file,
        update_check_enabled=update_check_enabled,
        update_check_interval_seconds=update_check_interval_seconds,
        verify_captcha_mode=verify_captcha_mode,
        turnstile_site_key=turnstile_site_key,
        turnstile_secret_key=turnstile_secret_key,
        verify_builtin_pow_difficulty=verify_builtin_pow_difficulty,
        verify_min_submit_seconds=verify_min_submit_seconds,
        verify_max_attempts=verify_max_attempts,
        verify_rate_limit_per_min=verify_rate_limit_per_min,
        verify_ip_max_passes=verify_ip_max_passes,
        verify_ip_pass_window_seconds=verify_ip_pass_window_seconds,
    )
