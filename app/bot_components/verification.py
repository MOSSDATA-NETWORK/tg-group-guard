from __future__ import annotations

import asyncio
import logging
import secrets
from datetime import datetime, timedelta
from html import escape
from typing import Optional

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.types import ChatPermissions, InlineKeyboardButton, InlineKeyboardMarkup, User

from ..config import Settings
from ..storage import VerificationRecord, VerificationStore
from .constants import UTC
from .linked import sync_ban_to_linked_channel
from .messaging import send_message_with_ttl

logger = logging.getLogger(__name__)

# Web 验证关键调用(解除禁言)的限时,避免 Telegram/代理卡顿拖死 HTTP 响应导致 504
_TELEGRAM_VERIFY_CALL_TIMEOUT = 15.0
# 非关键收尾调用(删提示、查昵称)的限时
_TELEGRAM_OPTIONAL_CALL_TIMEOUT = 10.0


def _is_benign_ban_skip(exc: TelegramBadRequest) -> bool:
    """用户从未入群、已离开或 ID 对当前群无效时，封禁会返回此类错误，可安全忽略。"""
    text = str(exc).upper()
    return "PARTICIPANT_ID_INVALID" in text or "USER_NOT_PARTICIPANT" in text


async def ban_and_cleanup(
    bot: Bot,
    store: VerificationStore,
    record: VerificationRecord,
    *,
    reason: str | None = None,
    unban_after: bool = True,
) -> bool:
    try:
        await delete_prompt_message(bot, record)
        await bot.ban_chat_member(
            chat_id=record.chat_id,
            user_id=record.user_id,
            revoke_messages=True,
        )
        if unban_after:
            await bot.unban_chat_member(
                chat_id=record.chat_id,
                user_id=record.user_id,
                only_if_banned=True,
            )
        # 群内封禁成功后,同步到关联频道(无频道/无权限静默跳过)
        await sync_ban_to_linked_channel(
            bot, record.chat_id, record.user_id, unban_after=unban_after
        )
        logger.info(
            "已移除待验证用户 chat_id=%s user_id=%s reason=%s",
            record.chat_id,
            record.user_id,
            reason or "unspecified",
        )
        await store.delete(record.token)
        return True
    except TelegramBadRequest as exc:
        if _is_benign_ban_skip(exc):
            logger.debug(
                "跳过封禁（用户非群成员或 ID 无效，仅清理记录） chat_id=%s user_id=%s reason=%s",
                record.chat_id,
                record.user_id,
                reason or "unspecified",
            )
            await store.delete(record.token)
            return True
        logger.warning(
            "移除待验证用户失败 chat_id=%s user_id=%s error=%s",
            record.chat_id,
            record.user_id,
            exc,
            exc_info=exc,
        )
        await store.delete(record.token)
        return False
    except TelegramForbiddenError as exc:
        logger.warning(
            "无权限移除待验证用户（仅清理记录） chat_id=%s user_id=%s reason=%s error=%s",
            record.chat_id,
            record.user_id,
            reason or "unspecified",
            exc,
        )
        await store.delete(record.token)
        return False
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning(
            "移除待验证用户异常（已清理记录） chat_id=%s user_id=%s reason=%s error=%r",
            record.chat_id,
            record.user_id,
            reason or "unspecified",
            exc,
            exc_info=True,
        )
        await store.delete(record.token)
        return False


async def cleanup_expired_records(bot: Bot, store: VerificationStore, metrics=None) -> None:
    expired_records = await store.fetch_expired()
    if not expired_records:
        return
    logger.info("检测到 %d 条过期验证，执行封禁", len(expired_records))
    for record in expired_records:
        # token 级串行化:与 web /verify 端点、管理员回调共用同一把锁,
        # 防止清理器与管理员操作并发出现"管理员放行、清理器却封禁"的冲突
        token_lock = await store.acquire_token_lock(record.token)
        try:
            async with token_lock:
                now = datetime.now(tz=UTC)
                updated = await store.mark_failed(record.token, now)
                if not updated:
                    continue
                if metrics is not None:
                    metrics.record_verification(result="expired")
                try:
                    await store.record_verification_event(
                        chat_id=record.chat_id,
                        user_id=record.user_id,
                        username=record.username,
                        event="expired",
                        created_at=now,
                    )
                except Exception as exc:
                    logger.warning(
                        "记录过期事件失败 chat_id=%s user_id=%s error=%r",
                        record.chat_id,
                        record.user_id,
                        exc,
                        exc_info=True,
                    )
                await delete_prompt_message(bot, record)
                await ban_and_cleanup(bot, store, record, reason="expired")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # 单条记录异常不影响同批次其余过期记录的清理
            logger.exception(
                "处理单条过期验证记录异常 chat_id=%s user_id=%s token=%s error=%r",
                record.chat_id,
                record.user_id,
                record.token,
                exc,
            )
        finally:
            # 异常路径也要释放,避免 _token_locks 常驻残留
            await store.release_token_lock(record.token)


async def run_cleanup_scheduler(
    bot: Bot,
    store: VerificationStore,
    interval_seconds: int,
    metrics=None,
) -> None:
    while True:
        try:
            await cleanup_expired_records(bot, store, metrics=metrics)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # 异常必须在循环内消化,否则一次瞬时网络/DB 异常会让清理任务永久停摆,
            # 过期记录长期滞留为 pending
            logger.exception("清理任务异常，将在下个周期重试", exc_info=exc)
        await asyncio.sleep(interval_seconds)


# 同一用户进群事件串行化 + 提示重发抑制窗口。
# Telegram 对一次真实入群会同时推送 new_chat_members 服务消息和 chat_member 更新,
# 两个 handler 都会触发 process_new_member;没有抑制时用户会看到两条验证提示。
_JOIN_LOCKS: dict[tuple[int, int], asyncio.Lock] = {}
_JOIN_LOCKS_GUARD = asyncio.Lock()
# 刚创建的 pending 记录在该窗口内不触发"重发提示",用于吞掉双事件;
# 窗口外的重进场景(用户退群后再次加入)仍会正常重发
_PROMPT_RESEND_SUPPRESS_SECONDS = 30


async def _acquire_join_lock(chat_id: int, user_id: int) -> asyncio.Lock:
    async with _JOIN_LOCKS_GUARD:
        lock = _JOIN_LOCKS.get((chat_id, user_id))
        if lock is None:
            lock = asyncio.Lock()
            _JOIN_LOCKS[(chat_id, user_id)] = lock
            # 兜底清理,防字典无限增长;只踢空闲锁,
            # 在用锁(可能正卡在网络 IO)若被踢掉会导致同一用户双 handler 并发
            if len(_JOIN_LOCKS) > 10000:
                for key in list(_JOIN_LOCKS)[:5000]:
                    candidate = _JOIN_LOCKS.get(key)
                    if candidate is not None and not candidate.locked():
                        _JOIN_LOCKS.pop(key, None)
        return lock


async def process_new_member(
    bot: Bot,
    store: VerificationStore,
    settings: Settings,
    *,
    chat_id: int,
    chat_title: Optional[str],
    member: User,
) -> None:
    # 串行化同一用户的进群处理,避免双事件并发时各自创建记录/发提示
    lock = await _acquire_join_lock(chat_id, member.id)
    async with lock:
        await _process_new_member_inner(
            bot,
            store,
            settings,
            chat_id=chat_id,
            chat_title=chat_title,
            member=member,
        )


async def _process_new_member_inner(
    bot: Bot,
    store: VerificationStore,
    settings: Settings,
    *,
    chat_id: int,
    chat_title: Optional[str],
    member: User,
) -> None:
    prompt_ttl = settings.verification_timeout_seconds
    now = datetime.now(tz=UTC)
    existing = await store.get_pending(chat_id, member.id)
    if existing is not None:
        age_seconds = (now - existing.created_at).total_seconds()
        suppress_seconds = (
            min(_PROMPT_RESEND_SUPPRESS_SECONDS, prompt_ttl)
            if prompt_ttl > 0
            else _PROMPT_RESEND_SUPPRESS_SECONDS
        )
        if age_seconds < suppress_seconds:
            logger.info(
                "待验证记录刚创建(%.1fs),判定为入群双事件重复触发,跳过重发提示 chat_id=%s user_id=%s token=%s",
                age_seconds,
                chat_id,
                member.id,
                existing.token,
            )
            return

        # 与清理器/Web/管理员操作共用 token 锁,防止刚重进时清理器把旧 token 当成过期踢人
        expired_to_cleanup: Optional[VerificationRecord] = None
        refreshed_record: Optional[VerificationRecord] = None
        token_lock = await store.acquire_token_lock(existing.token)
        try:
            async with token_lock:
                current = await store.get(existing.token)
                if current is not None and current.status == "pending":
                    if current.expire_at <= now:
                        # 旧记录已过期(例如清理任务尚未运行):销毁旧 token 并走下方重建新 token,
                        # 绝不能把已过期 token 再发给重进群用户
                        await store.delete(current.token)
                        expired_to_cleanup = current
                    else:
                        # 未过期重进群:续期 expire_at 并刷新 created_at(避免重进双事件发两条提示,
                        # 同时确保剩余有效期与新提示文案一致)
                        new_expire_at = now + timedelta(
                            seconds=settings.verification_timeout_seconds
                        )
                        if await store.refresh_pending(
                            current.token,
                            created_at=now,
                            expire_at=new_expire_at,
                        ):
                            current.created_at = now
                            current.expire_at = new_expire_at
                            refreshed_record = current
        finally:
            await store.release_token_lock(existing.token)

        if expired_to_cleanup is not None:
            logger.info(
                "检测到已过期的待验证记录，销毁并重建新 token chat_id=%s user_id=%s old_token=%s",
                chat_id,
                member.id,
                expired_to_cleanup.token,
            )
            await delete_prompt_message(bot, expired_to_cleanup)
        elif refreshed_record is not None:
            logger.info(
                "检测到已有待验证记录，已续期并重发提示 chat_id=%s user_id=%s token=%s",
                chat_id,
                member.id,
                refreshed_record.token,
            )
            await delete_prompt_message(bot, refreshed_record)
            await restrict_pending_member(bot, chat_id, member.id)
            prompt_message_id = await send_group_prompt(
                bot=bot,
                chat_id=chat_id,
                chat_title=chat_title,
                member=member,
                settings=settings,
                token=refreshed_record.token,
                ttl=prompt_ttl,
                store=store,
            )
            if prompt_message_id:
                refreshed_record.prompt_message_id = prompt_message_id
            return

    if await store.delete_if_exists(chat_id, member.id):
        logger.info("清理旧验证记录 chat_id=%s user_id=%s，重新创建", chat_id, member.id)

    token = secrets.token_urlsafe(32)
    now = datetime.now(tz=UTC)
    expire_at = now + timedelta(seconds=settings.verification_timeout_seconds)
    record = VerificationRecord(
        token=token,
        chat_id=chat_id,
        user_id=member.id,
        username=member.username,
        status="pending",
        created_at=now,
        expire_at=expire_at,
        verified_at=None,
        prompt_message_id=None,
    )
    await store.create(record)
    try:
        await store.record_verification_event(
            chat_id=chat_id,
            user_id=member.id,
            username=member.username,
            event="joined",
            created_at=now,
        )
    except Exception as exc:
        logger.warning(
            "记录入群事件失败 chat_id=%s user_id=%s error=%r",
            chat_id,
            member.id,
            exc,
            exc_info=True,
        )
    logger.info("创建验证记录 chat_id=%s user_id=%s token=%s", chat_id, member.id, token)
    await restrict_pending_member(bot, chat_id, member.id)
    prompt_message_id = await send_group_prompt(
        bot=bot,
        chat_id=chat_id,
        chat_title=chat_title,
        member=member,
        settings=settings,
        token=token,
        ttl=prompt_ttl,
        store=store,
    )
    if prompt_message_id:
        record.prompt_message_id = prompt_message_id


async def restrict_pending_member(bot: Bot, chat_id: int, user_id: int) -> None:
    permissions = ChatPermissions(
        can_send_messages=False,
        can_send_media_messages=False,
        can_send_other_messages=False,
        can_add_web_page_previews=False,
    )
    try:
        await bot.restrict_chat_member(
            chat_id=chat_id,
            user_id=user_id,
            permissions=permissions,
            use_independent_chat_permissions=True,
        )
        logger.info("已临时限制新成员 chat_id=%s user_id=%s", chat_id, user_id)
    except TelegramBadRequest as exc:
        logger.warning(
            "限制新成员失败 chat_id=%s user_id=%s error=%s",
            chat_id,
            user_id,
            exc,
            exc_info=exc,
        )


async def send_group_prompt(
    *,
    bot: Bot,
    chat_id: int,
    chat_title: Optional[str],
    member: User,
    settings: Settings,
    token: str,
    ttl: Optional[int],
    store: VerificationStore,
) -> Optional[int]:
    timeout_seconds = settings.verification_timeout_seconds
    if timeout_seconds >= 60 and timeout_seconds % 60 == 0:
        minutes = timeout_seconds // 60
        timeout_display = f"{minutes}分钟⏱" if minutes > 1 else "60秒⏱"
    else:
        timeout_display = f"{timeout_seconds}秒⏱"

    display_name = escape(member.full_name)
    if chat_title:
        chat_prefix = f"欢迎来到 {escape(chat_title)}！"
    else:
        chat_prefix = "欢迎加入！"

    text = (
        f"{chat_prefix}\n欢迎👋<a href='tg://user?id={member.id}'>{display_name}</a> "
        f"请在 {timeout_display} 内点击下方按钮完成验证 🔐"
    )

    bot_username = getattr(settings, "bot_username", "").strip()
    if not bot_username:
        raise RuntimeError("未配置 TELEGRAM_BOT_USERNAME，无法生成验证链接。")

    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="验证 🚪", callback_data=f"verify:start:{token}")],
            [
                InlineKeyboardButton(
                    text="跳过验证 🔐 (管理员)", callback_data=f"admin:skip:{token}"
                ),
                InlineKeyboardButton(
                    text="临时封禁 1h ⏳ (管理员)", callback_data=f"admin:tempban:{token}"
                ),
            ],
            [
                InlineKeyboardButton(
                    text="永久封禁 🤐 (管理员)", callback_data=f"admin:ban:{token}"
                ),
            ],
        ]
    )

    try:
        message = await send_message_with_ttl(
            bot,
            chat_id=chat_id,
            text=text,
            reply_markup=keyboard,
            disable_web_page_preview=True,
            ttl=ttl,
            store=store,
            token=token,
            delete_mode="record",
        )
        logger.info("已发送群内验证提示 chat_id=%s user_id=%s", chat_id, member.id)
        return message.message_id
    except TelegramBadRequest as exc:
        logger.error(
            "发送群内验证提示失败 chat_id=%s user_id=%s error=%s",
            chat_id,
            member.id,
            exc,
            exc_info=True,
        )
        return None


async def lift_restrictions(
    bot: Bot,
    record: VerificationRecord,
    *,
    timeout: float = _TELEGRAM_VERIFY_CALL_TIMEOUT,
) -> bool:
    permissions = ChatPermissions(
        can_send_messages=True,
        can_send_media_messages=True,
        can_send_other_messages=True,
        can_add_web_page_previews=True,
        can_invite_users=True,
    )
    try:
        await asyncio.wait_for(
            bot.restrict_chat_member(
                chat_id=record.chat_id,
                user_id=record.user_id,
                permissions=permissions,
                use_independent_chat_permissions=True,
            ),
            timeout=timeout,
        )
        return True
    except asyncio.CancelledError:
        raise
    except TelegramBadRequest as exc:
        logger.warning("解除限制失败 chat_id=%s user_id=%s error=%s", record.chat_id, record.user_id, exc)
        return False
    except Exception as exc:
        # 网络/超时/服务端异常同样视为失败:记录保持 pending,用户可重试(解禁幂等)
        logger.warning(
            "解除限制异常 chat_id=%s user_id=%s error=%r",
            record.chat_id, record.user_id, exc, exc_info=exc,
        )
        return False


async def notify_verification_success(bot: Bot, record: VerificationRecord) -> None:
    _ = (bot, record)


async def _mention_html(bot: Bot, chat_id: int, user_id: int, username: Optional[str]) -> str:
    """统一成 tg://user 链接 + 昵称，跟 /ban、/warn 那些消息一致。

    昵称只能现查：verifications 表里只有 username 没有昵称。
    也不拿 username 当链接——对方改名或取消用户名后那种提及就失效了，
    而 user_id 是永久的。
    """
    name: Optional[str] = None
    try:
        member = await asyncio.wait_for(
            bot.get_chat_member(chat_id, user_id),
            timeout=_TELEGRAM_OPTIONAL_CALL_TIMEOUT,
        )
        if member.user is not None:
            name = member.user.full_name or member.user.username
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.debug(
            "取验证通过者昵称失败，回退到入库时的用户名 chat_id=%s user_id=%s error=%r",
            chat_id,
            user_id,
            exc,
        )
    label = name or (username.lstrip("@") if username else None) or str(user_id)
    return f'<a href="tg://user?id={user_id}">{escape(label)}</a>'


async def announce_group_success(
    bot: Bot,
    record: VerificationRecord,
    ttl: Optional[int],
) -> None:
    mention = await _mention_html(bot, record.chat_id, record.user_id, record.username)
    message = f"✅ {mention} 已完成验证，欢迎正式加入！"
    try:
        await send_message_with_ttl(
            bot,
            chat_id=record.chat_id,
            text=message,
            disable_web_page_preview=True,
            ttl=ttl,
        )
    except asyncio.CancelledError:
        raise
    except (TelegramBadRequest, TelegramForbiddenError) as exc:
        logger.warning(
            "群内验证成功提示发送失败 chat_id=%s user_id=%s error=%s",
            record.chat_id,
            record.user_id,
            exc,
            exc_info=exc,
        )
    except Exception as exc:
        logger.warning(
            "群内验证成功提示发送异常 chat_id=%s user_id=%s error=%r",
            record.chat_id,
            record.user_id,
            exc,
            exc_info=True,
        )


async def delete_prompt_message(bot: Bot, record: VerificationRecord) -> None:
    if not record.prompt_message_id:
        return
    if not hasattr(bot, "delete_message"):
        record.prompt_message_id = None
        return
    try:
        await asyncio.wait_for(
            bot.delete_message(record.chat_id, record.prompt_message_id),
            timeout=_TELEGRAM_OPTIONAL_CALL_TIMEOUT,
        )
    except asyncio.CancelledError:
        raise
    except (TelegramBadRequest, TelegramForbiddenError):
        pass
    except Exception as exc:
        logger.debug(
            "删除验证提示消息异常 chat_id=%s msg_id=%s error=%r",
            record.chat_id,
            record.prompt_message_id,
            exc,
        )
    record.prompt_message_id = None


__all__ = [
    "announce_group_success",
    "ban_and_cleanup",
    "cleanup_expired_records",
    "delete_prompt_message",
    "lift_restrictions",
    "notify_verification_success",
    "process_new_member",
    "restrict_pending_member",
    "run_cleanup_scheduler",
    "send_group_prompt",
]

