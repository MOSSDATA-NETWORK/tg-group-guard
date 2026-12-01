"""Web 入群验证人机校验与 IP 防批量模块。

提供两层防护：
1. 人机校验（CAPTCHA）：
   - 优先 Cloudflare Turnstile（配置 Site Key + Secret Key 后自动启用）
   - 未配置 Turnstile 时自动降级为内置零依赖挑战：
     纯矢量路径 SVG 图形验证码（不含 <text>，笔画随机抖动并乱序）
     + 轻量 SHA-256 工作量证明（PoW）
     + 最短操作耗时检测 + 单次消费令牌 + 试错上限锁定
2. IP 级防批量：
   - /verify/* 请求频率限制
   - 单 IP 滑动时间窗内允许通过验证的不同账号数上限（支持 Redis + 内存降级）
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import math
import secrets
import time
from collections import OrderedDict, deque
from dataclasses import dataclass
from typing import Any, Callable, Optional

import aiohttp

logger = logging.getLogger(__name__)

TURNSTILE_SITEVERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
TURNSTILE_ACTION = "tg_verify"

# 剔除易混淆字符（0/O/1/I/L/5/S/B/Z），真人一眼可辨
_CAPTCHA_ALPHABET = "2346789ACDEFGHJKMNPQRTUVWXY"
_CAPTCHA_LENGTH = 4
_CHALLENGE_TTL_SECONDS = 300
_MAX_CHALLENGES = 10000
_MAX_TOKEN_FAILURES = 10000
_MAX_IP_BUCKETS = 10000

# 归一化 [0..1, 0..1] 坐标系下的矢量笔画字库；渲染时逐段转为带随机抖动的贝塞尔 <path>，
# SVG 源码中完全不含 <text> 节点，且渲染时会打乱笔画顺序并混入干扰线。
_GLYPH_STROKES: dict[str, list[list[tuple[float, float]]]] = {
    "2": [
        [(0.15, 0.25), (0.30, 0.08), (0.72, 0.08), (0.86, 0.24), (0.82, 0.44), (0.14, 0.90), (0.88, 0.90)],
    ],
    "3": [
        [(0.18, 0.20), (0.45, 0.08), (0.82, 0.20), (0.76, 0.44), (0.44, 0.49)],
        [(0.44, 0.49), (0.80, 0.56), (0.85, 0.78), (0.52, 0.92), (0.16, 0.80)],
    ],
    "4": [
        [(0.70, 0.92), (0.70, 0.10), (0.14, 0.64), (0.90, 0.64)],
    ],
    "6": [
        [(0.78, 0.16), (0.46, 0.08), (0.18, 0.34), (0.16, 0.74), (0.48, 0.92), (0.84, 0.74), (0.80, 0.50), (0.48, 0.44), (0.18, 0.58)],
    ],
    "7": [
        [(0.14, 0.12), (0.88, 0.12), (0.42, 0.92)],
    ],
    "8": [
        [(0.50, 0.48), (0.22, 0.36), (0.24, 0.16), (0.50, 0.08), (0.78, 0.16), (0.80, 0.36), (0.50, 0.48)],
        [(0.50, 0.48), (0.18, 0.62), (0.20, 0.84), (0.50, 0.92), (0.82, 0.84), (0.84, 0.62), (0.50, 0.48)],
    ],
    "9": [
        [(0.82, 0.42), (0.52, 0.54), (0.18, 0.40), (0.20, 0.18), (0.52, 0.08), (0.84, 0.24), (0.82, 0.68), (0.50, 0.92), (0.22, 0.84)],
    ],
    "A": [
        [(0.12, 0.92), (0.50, 0.10), (0.88, 0.92)],
        [(0.26, 0.64), (0.74, 0.64)],
    ],
    "C": [
        [(0.84, 0.24), (0.58, 0.08), (0.24, 0.22), (0.14, 0.52), (0.24, 0.82), (0.58, 0.92), (0.84, 0.76)],
    ],
    "D": [
        [(0.18, 0.10), (0.18, 0.90)],
        [(0.18, 0.10), (0.62, 0.12), (0.86, 0.34), (0.86, 0.66), (0.62, 0.88), (0.18, 0.90)],
    ],
    "E": [
        [(0.84, 0.12), (0.18, 0.12), (0.18, 0.90), (0.86, 0.90)],
        [(0.18, 0.50), (0.72, 0.50)],
    ],
    "F": [
        [(0.84, 0.12), (0.18, 0.12), (0.18, 0.92)],
        [(0.18, 0.50), (0.72, 0.50)],
    ],
    "G": [
        [(0.84, 0.24), (0.58, 0.08), (0.22, 0.22), (0.14, 0.54), (0.24, 0.84), (0.60, 0.92), (0.86, 0.76), (0.86, 0.54), (0.54, 0.54)],
    ],
    "H": [
        [(0.18, 0.10), (0.18, 0.92)],
        [(0.82, 0.10), (0.82, 0.92)],
        [(0.18, 0.50), (0.82, 0.50)],
    ],
    "J": [
        [(0.34, 0.12), (0.84, 0.12)],
        [(0.68, 0.12), (0.68, 0.72), (0.50, 0.92), (0.22, 0.86), (0.14, 0.70)],
    ],
    "K": [
        [(0.18, 0.10), (0.18, 0.92)],
        [(0.84, 0.12), (0.20, 0.52), (0.86, 0.92)],
    ],
    "M": [
        [(0.12, 0.92), (0.16, 0.12), (0.50, 0.60), (0.84, 0.12), (0.88, 0.92)],
    ],
    "N": [
        [(0.16, 0.92), (0.16, 0.12), (0.84, 0.90), (0.84, 0.10)],
    ],
    "P": [
        [(0.18, 0.92), (0.18, 0.10), (0.64, 0.10), (0.86, 0.24), (0.84, 0.44), (0.62, 0.56), (0.18, 0.56)],
    ],
    "Q": [
        [(0.50, 0.08), (0.20, 0.22), (0.14, 0.52), (0.24, 0.82), (0.54, 0.90), (0.82, 0.76), (0.86, 0.46), (0.76, 0.18), (0.50, 0.08)],
        [(0.56, 0.66), (0.90, 0.94)],
    ],
    "R": [
        [(0.18, 0.92), (0.18, 0.10), (0.64, 0.10), (0.84, 0.24), (0.82, 0.44), (0.60, 0.54), (0.18, 0.54)],
        [(0.52, 0.54), (0.86, 0.92)],
    ],
    "T": [
        [(0.12, 0.12), (0.88, 0.12)],
        [(0.50, 0.12), (0.50, 0.92)],
    ],
    "U": [
        [(0.16, 0.10), (0.18, 0.68), (0.34, 0.88), (0.66, 0.88), (0.82, 0.68), (0.84, 0.10)],
    ],
    "V": [
        [(0.14, 0.12), (0.50, 0.92), (0.86, 0.12)],
    ],
    "W": [
        [(0.08, 0.12), (0.28, 0.90), (0.50, 0.42), (0.72, 0.90), (0.92, 0.12)],
    ],
    "X": [
        [(0.16, 0.12), (0.84, 0.90)],
        [(0.84, 0.12), (0.16, 0.90)],
    ],
    "Y": [
        [(0.14, 0.12), (0.50, 0.50), (0.86, 0.12)],
        [(0.50, 0.50), (0.50, 0.92)],
    ],
}

_GLYPH_PALETTE = (
    "#0f3d34",
    "#1d3557",
    "#3d2c5e",
    "#5c2b29",
    "#264653",
    "#2b2d42",
)
_NOISE_PALETTE = (
    "#8ea8a1",
    "#9aa9b8",
    "#b0a3b5",
    "#b8a098",
    "#92a69c",
)


def _rand_uniform(low: float, high: float) -> float:
    return low + (secrets.randbelow(10001) / 10000.0) * (high - low)


def _rand_choice(seq):
    return seq[secrets.randbelow(len(seq))]


def _shuffle_inplace(items: list) -> None:
    for i in range(len(items) - 1, 0, -1):
        j = secrets.randbelow(i + 1)
        items[i], items[j] = items[j], items[i]


def resolve_captcha_mode(settings: Any) -> str:
    """解析当前生效的人机验证模式。

    返回值：
    - "turnstile": 使用 Cloudflare Turnstile
    - "builtin": 使用内置零依赖图形验证码 + PoW 挑战
    - "off": 关闭人机验证（仅调试或显式关闭）
    - "misconfigured": 管理员强制要求 turnstile，但缺少密钥
    """
    raw_mode = (getattr(settings, "verify_captcha_mode", "auto") or "auto").strip().lower()
    site_key = (getattr(settings, "turnstile_site_key", None) or "").strip()
    secret_key = (getattr(settings, "turnstile_secret_key", None) or "").strip()
    has_turnstile = bool(site_key and secret_key)

    if raw_mode == "off":
        return "off"
    if raw_mode == "builtin":
        return "builtin"
    if raw_mode == "turnstile":
        return "turnstile" if has_turnstile else "misconfigured"
    # 默认 auto：配齐 Turnstile 走 Turnstile，否则自动降级 builtin，绝不裸奔
    return "turnstile" if has_turnstile else "builtin"


def turnstile_cdata_for_token(token: str) -> str:
    """将验证 token 映射为短摘要绑定到 Turnstile cdata，防止跨 token 复用响应。"""
    return hashlib.sha256(f"tgg-ts:{token}".encode("utf-8")).hexdigest()[:24]


def _leading_zero_bits(digest: bytes) -> int:
    bits = 0
    for byte in digest:
        if byte == 0:
            bits += 8
        else:
            bits += 8 - byte.bit_length()
            break
    return bits


def verify_pow_solution(
    challenge_id: str,
    pow_salt: str,
    pow_nonce: str,
    difficulty: int,
) -> bool:
    """校验 SHA-256 工作量证明。"""
    if difficulty <= 0:
        return True
    nonce_clean = (pow_nonce or "").strip()
    if not nonce_clean or len(nonce_clean) > 64:
        return False
    digest = hashlib.sha256(
        f"{challenge_id}:{pow_salt}:{nonce_clean}".encode("utf-8")
    ).digest()
    return _leading_zero_bits(digest) >= difficulty


def render_captcha_svg(code: str) -> str:
    """将验证码渲染为纯 <path> 矢量 SVG（无 <text> 节点），返回原始 SVG 文本。"""
    width = 232
    height = 78
    slot_w = 46.0
    start_x = 18.0
    char_w = 32.0
    char_h = 46.0

    bg_elements: list[str] = []
    # 浅色柔和网格线（随机轻微偏移）
    for gx in range(16, width, 24):
        ox = gx + _rand_uniform(-3.0, 3.0)
        bg_elements.append(
            f'<path d="M{ox:.1f},0 L{ox + _rand_uniform(-4, 4):.1f},{height}" '
            f'stroke="#d9e0dd" stroke-width="0.9" fill="none" opacity="0.65"/>'
        )
    for gy in range(16, height, 22):
        oy = gy + _rand_uniform(-2.5, 2.5)
        bg_elements.append(
            f'<path d="M0,{oy:.1f} L{width},{oy + _rand_uniform(-3, 3):.1f}" '
            f'stroke="#d9e0dd" stroke-width="0.9" fill="none" opacity="0.65"/>'
        )

    # 背景弧线干扰
    for _ in range(5):
        x1 = _rand_uniform(0, width * 0.35)
        y1 = _rand_uniform(6, height - 6)
        cx = _rand_uniform(width * 0.25, width * 0.75)
        cy = _rand_uniform(-8, height + 8)
        x2 = _rand_uniform(width * 0.65, width)
        y2 = _rand_uniform(6, height - 6)
        col = _rand_choice(_NOISE_PALETTE)
        sw = _rand_uniform(1.1, 2.0)
        bg_elements.append(
            f'<path d="M{x1:.1f},{y1:.1f} Q{cx:.1f},{cy:.1f} {x2:.1f},{y2:.1f}" '
            f'stroke="{col}" stroke-width="{sw:.1f}" fill="none" opacity="0.58" stroke-linecap="round"/>'
        )

    stroke_paths: list[str] = []

    for idx, ch in enumerate(code):
        strokes = _GLYPH_STROKES.get(ch)
        if not strokes:
            continue
        angle_rad = math.radians(_rand_uniform(-16.0, 16.0))
        cos_a = math.cos(angle_rad)
        sin_a = math.sin(angle_rad)
        shear = _rand_uniform(-0.14, 0.14)
        scale_x = _rand_uniform(0.90, 1.08)
        scale_y = _rand_uniform(0.90, 1.08)
        cx0 = start_x + idx * slot_w + char_w * 0.5 + _rand_uniform(-3.0, 3.0)
        cy0 = height * 0.5 + _rand_uniform(-4.5, 4.5)
        color = _rand_choice(_GLYPH_PALETTE)
        stroke_w = _rand_uniform(3.1, 4.0)

        def _transform(nx: float, ny: float) -> tuple[float, float]:
            lx = (nx - 0.5) * char_w * scale_x
            ly = (ny - 0.5) * char_h * scale_y
            lx += ly * shear
            rx = lx * cos_a - ly * sin_a + cx0 + _rand_uniform(-1.1, 1.1)
            ry = lx * sin_a + ly * cos_a + cy0 + _rand_uniform(-1.1, 1.1)
            return (rx, ry)

        for pts in strokes:
            tpts = [_transform(px, py) for px, py in pts]
            if len(tpts) < 2:
                continue
            # 拆分为若干带轻微弯曲的二次贝塞尔段，增加静态解析难度
            for seg_i in range(len(tpts) - 1):
                x0, y0 = tpts[seg_i]
                x1, y1 = tpts[seg_i + 1]
                mx = (x0 + x1) * 0.5 + _rand_uniform(-1.4, 1.4)
                my = (y0 + y1) * 0.5 + _rand_uniform(-1.4, 1.4)
                stroke_paths.append(
                    f'<path d="M{x0:.1f},{y0:.1f} Q{mx:.1f},{my:.1f} {x1:.1f},{y1:.1f}" '
                    f'stroke="{color}" stroke-width="{stroke_w:.1f}" fill="none" '
                    f'stroke-linecap="round" stroke-linejoin="round"/>'
                )

    # 混入若干前景轻度干扰短线（细于字形笔画，不影响真人辨认）
    for _ in range(4):
        x0 = _rand_uniform(8, width - 30)
        y0 = _rand_uniform(10, height - 10)
        x1 = x0 + _rand_uniform(14, 34)
        y1 = y0 + _rand_uniform(-16, 16)
        mx = (x0 + x1) * 0.5 + _rand_uniform(-6, 6)
        my = (y0 + y1) * 0.5 + _rand_uniform(-6, 6)
        col = _rand_choice(_NOISE_PALETTE)
        stroke_paths.append(
            f'<path d="M{x0:.1f},{y0:.1f} Q{mx:.1f},{my:.1f} {x1:.1f},{y1:.1f}" '
            f'stroke="{col}" stroke-width="{_rand_uniform(1.0, 1.5):.1f}" fill="none" '
            f'opacity="0.55" stroke-linecap="round"/>'
        )

    # 打乱所有路径节点顺序，防止按 DOM 顺序按字符切分
    _shuffle_inplace(stroke_paths)

    dots: list[str] = []
    for _ in range(28):
        dx = _rand_uniform(4, width - 4)
        dy = _rand_uniform(4, height - 4)
        r = _rand_uniform(0.9, 2.0)
        col = _rand_choice(_NOISE_PALETTE)
        dots.append(f'<circle cx="{dx:.1f}" cy="{dy:.1f}" r="{r:.1f}" fill="{col}" opacity="0.55"/>')

    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" '
        f'width="{width}" height="{height}" role="img" aria-label="图形验证码">'
        f'<rect width="{width}" height="{height}" rx="6" fill="#f6f8f7"/>'
        + "".join(bg_elements)
        + "".join(stroke_paths)
        + "".join(dots)
        + "</svg>"
    )
    return svg


def render_captcha_data_uri(code: str) -> str:
    svg_bytes = render_captcha_svg(code).encode("utf-8")
    b64 = base64.b64encode(svg_bytes).decode("ascii")
    return f"data:image/svg+xml;base64,{b64}"


@dataclass(slots=True)
class BuiltInChallenge:
    challenge_id: str
    token: str
    answer: str
    pow_salt: str
    pow_difficulty: int
    issued_at: float
    expires_at: float
    image_data_uri: str


@dataclass(slots=True)
class ChallengeVerifyResult:
    ok: bool
    code: str  # ok / too_fast / invalid / expired / locked
    message: str


class VerifyChallengeManager:
    """内置挑战签发与一次性校验，以及按 token 的试错次数管理。"""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        challenge_ttl_seconds: int = _CHALLENGE_TTL_SECONDS,
    ) -> None:
        self._clock = clock
        self._challenge_ttl_seconds = challenge_ttl_seconds
        self._challenges: OrderedDict[str, BuiltInChallenge] = OrderedDict()
        # token -> (failure_count, last_touch_ts)
        self._failures: OrderedDict[str, list[Any]] = OrderedDict()

    def _prune(self, now: float) -> None:
        expired_ids = [
            cid for cid, ch in self._challenges.items() if ch.expires_at <= now
        ]
        for cid in expired_ids:
            self._challenges.pop(cid, None)
        while len(self._challenges) > _MAX_CHALLENGES:
            self._challenges.popitem(last=False)

        stale_tokens = [
            tok for tok, entry in self._failures.items() if now - entry[1] > 3600
        ]
        for tok in stale_tokens:
            self._failures.pop(tok, None)
        while len(self._failures) > _MAX_TOKEN_FAILURES:
            self._failures.popitem(last=False)

    def issue_builtin(
        self,
        token: str,
        *,
        pow_difficulty: int = 14,
    ) -> BuiltInChallenge:
        now = self._clock()
        self._prune(now)
        code = "".join(_rand_choice(_CAPTCHA_ALPHABET) for _ in range(_CAPTCHA_LENGTH))
        challenge_id = secrets.token_urlsafe(24)
        pow_salt = secrets.token_hex(12)
        difficulty = max(0, min(int(pow_difficulty), 22))
        image_data_uri = render_captcha_data_uri(code)
        challenge = BuiltInChallenge(
            challenge_id=challenge_id,
            token=token,
            answer=code,
            pow_salt=pow_salt,
            pow_difficulty=difficulty,
            issued_at=now,
            expires_at=now + self._challenge_ttl_seconds,
            image_data_uri=image_data_uri,
        )
        self._challenges[challenge_id] = challenge
        self._challenges.move_to_end(challenge_id)
        return challenge

    def verify_builtin(
        self,
        *,
        token: str,
        challenge_id: str,
        answer: str,
        pow_nonce: str,
        min_submit_seconds: float,
    ) -> ChallengeVerifyResult:
        now = self._clock()
        self._prune(now)

        cid = (challenge_id or "").strip()
        if not cid:
            return ChallengeVerifyResult(
                ok=False,
                code="invalid",
                message="缺少验证挑战信息，请刷新验证码后重试。",
            )

        challenge = self._challenges.get(cid)
        if challenge is None:
            return ChallengeVerifyResult(
                ok=False,
                code="expired",
                message="验证码已失效或已使用，请重新输入新的验证码。",
            )

        if not hmac.compare_digest(challenge.token, token):
            # 防止拿其他 token 的挑战冒充
            return ChallengeVerifyResult(
                ok=False,
                code="invalid",
                message="验证挑战与当前链接不匹配，请刷新页面后重试。",
            )

        if challenge.expires_at <= now:
            self._challenges.pop(cid, None)
            return ChallengeVerifyResult(
                ok=False,
                code="expired",
                message="验证码已过期，请重新输入新的验证码。",
            )

        elapsed = now - challenge.issued_at
        if min_submit_seconds > 0 and elapsed < min_submit_seconds:
            # 提交过快不消耗挑战，提示稍候再点，避免误伤手速很快的真人
            return ChallengeVerifyResult(
                ok=False,
                code="too_fast",
                message="操作过快，请确认验证码后稍候再提交。",
            )

        # 单次消费：校验答案/PoW 前先取出，无论成败该 challenge 都不再允许重放
        self._challenges.pop(cid, None)

        if not verify_pow_solution(
            challenge.challenge_id,
            challenge.pow_salt,
            pow_nonce,
            challenge.pow_difficulty,
        ):
            return ChallengeVerifyResult(
                ok=False,
                code="invalid",
                message="安全校验未通过，请等待页面计算完成后重试。",
            )

        normalized_answer = "".join((answer or "").upper().split())
        if not normalized_answer or not hmac.compare_digest(normalized_answer, challenge.answer):
            return ChallengeVerifyResult(
                ok=False,
                code="invalid",
                message="验证码输入错误，请重新输入。",
            )

        return ChallengeVerifyResult(ok=True, code="ok", message="")

    def get_failures(self, token: str) -> int:
        entry = self._failures.get(token)
        return int(entry[0]) if entry else 0

    def is_locked(self, token: str, max_attempts: int) -> bool:
        if max_attempts <= 0:
            return False
        return self.get_failures(token) >= max_attempts

    def record_failure(self, token: str) -> int:
        now = self._clock()
        self._prune(now)
        entry = self._failures.get(token)
        if entry is None:
            entry = [1, now]
            self._failures[token] = entry
        else:
            entry[0] += 1
            entry[1] = now
            self._failures.move_to_end(token)
        return int(entry[0])

    def clear_token(self, token: str) -> None:
        self._failures.pop(token, None)
        stale_ids = [cid for cid, ch in self._challenges.items() if ch.token == token]
        for cid in stale_ids:
            self._challenges.pop(cid, None)


def public_challenge_payload(
    challenge: BuiltInChallenge,
    *,
    min_submit_seconds: float,
) -> dict[str, Any]:
    return {
        "challenge_id": challenge.challenge_id,
        "captcha_image": challenge.image_data_uri,
        "pow_salt": challenge.pow_salt,
        "pow_difficulty": challenge.pow_difficulty,
        "min_submit_seconds": max(0.0, float(min_submit_seconds)),
    }


async def verify_turnstile_response(
    *,
    secret_key: str,
    response_token: str,
    remote_ip: str,
    expected_cdata: str,
    timeout_seconds: float = 10.0,
) -> tuple[bool, str]:
    """调用 Cloudflare Turnstile siteverify 校验前端令牌。"""
    token_clean = (response_token or "").strip()
    if not token_clean:
        return False, "请先完成人机验证后再点击提交。"

    form = {
        "secret": secret_key,
        "response": token_clean,
        "idempotency_key": secrets.token_hex(16),
    }
    if remote_ip and remote_ip != "-":
        form["remoteip"] = remote_ip

    timeout = aiohttp.ClientTimeout(total=timeout_seconds)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(TURNSTILE_SITEVERIFY_URL, data=form) as resp:
                if resp.status != 200:
                    logger.warning("Turnstile siteverify HTTP 异常 status=%s", resp.status)
                    return False, "人机验证服务暂时不可用，请稍后重试。"
                payload = await resp.json(content_type=None)
    except Exception as exc:
        logger.warning("Turnstile siteverify 请求异常 error=%r", exc)
        return False, "人机验证连接超时或失败，请稍后重试。"

    if not isinstance(payload, dict) or not payload.get("success"):
        error_codes = payload.get("error-codes") if isinstance(payload, dict) else None
        logger.info(
            "Turnstile 校验未通过 remote_ip=%s error_codes=%s",
            remote_ip,
            error_codes,
        )
        return False, "人机验证未通过或已过期，请重新完成验证。"

    action = payload.get("action")
    if action and action != TURNSTILE_ACTION:
        logger.warning(
            "Turnstile action 不匹配 expected=%s got=%s remote_ip=%s",
            TURNSTILE_ACTION,
            action,
            remote_ip,
        )
        return False, "人机验证上下文不匹配，请刷新页面后重试。"

    cdata = payload.get("cdata")
    if expected_cdata and cdata != expected_cdata:
        logger.warning(
            "Turnstile cdata 不匹配(疑似跨 token 复用) expected=%s got=%r remote_ip=%s",
            expected_cdata,
            cdata,
            remote_ip,
        )
        return False, "人机验证令牌与当前验证链接不匹配，请刷新页面后重试。"

    return True, ""


class VerifyIpGuard:
    """保护 /verify/* 的按 IP 请求频控 + 单 IP 短期通过账号数配额。"""

    def __init__(self, *, wall_clock: Callable[[], float] = time.time) -> None:
        self._wall_clock = wall_clock
        # key = f"{ip}:{minute_window}" -> count
        self._rate_buckets: dict[str, int] = {}
        # 进程内兜底: ip -> {user_id: last_pass_ts}
        self._mem_passes: OrderedDict[str, dict[int, float]] = OrderedDict()

    def check_request_rate(self, ip: str, limit_per_min: int) -> tuple[bool, int]:
        """按 IP 每分钟限流。返回 (allowed, count)。"""
        if limit_per_min <= 0:
            return True, 0
        now = int(self._wall_clock())
        window = now // 60
        key = f"{ip}:{window}"

        if len(self._rate_buckets) > _MAX_IP_BUCKETS:
            stale = [k for k in self._rate_buckets if not k.endswith(f":{window}")]
            for k in stale[: _MAX_IP_BUCKETS // 2]:
                self._rate_buckets.pop(k, None)

        count = self._rate_buckets.get(key, 0) + 1
        self._rate_buckets[key] = count
        return count <= limit_per_min, count

    @staticmethod
    def _redis_key(ip: str, prefix: str) -> str:
        ip_hash = hashlib.sha256(ip.encode("utf-8")).hexdigest()[:24]
        clean_prefix = (prefix or "telegram_group_guard_bot:adscore").rstrip(":")
        return f"{clean_prefix}:verify_ip_pass:{ip_hash}"

    def _prune_mem_passes(self, ip: str, cutoff: float) -> dict[int, float]:
        entries = self._mem_passes.get(ip)
        if not entries:
            return {}
        stale_users = [uid for uid, ts in entries.items() if ts <= cutoff]
        for uid in stale_users:
            entries.pop(uid, None)
        if not entries:
            self._mem_passes.pop(ip, None)
            return {}
        self._mem_passes.move_to_end(ip)
        return entries

    async def check_pass_quota(
        self,
        *,
        ip: str,
        user_id: int,
        max_passes: int,
        window_seconds: int,
        redis_client: Any = None,
        redis_prefix: str = "",
    ) -> tuple[bool, int]:
        """检查该 IP 在时间窗内是否还能放行新的账号。返回 (allowed, current_distinct_users)。"""
        if max_passes <= 0 or not ip or ip == "-":
            return True, 0
        window = max(60, int(window_seconds))
        now = self._wall_clock()
        cutoff = now - window

        if redis_client is not None:
            rkey = self._redis_key(ip, redis_prefix)
            try:
                await redis_client.zremrangebyscore(rkey, "-inf", cutoff)
                existing = await redis_client.zscore(rkey, str(user_id))
                count = int(await redis_client.zcard(rkey))
                if existing is not None:
                    return True, count
                return count < max_passes, count
            except Exception as exc:
                logger.warning("Redis 检查验证 IP 配额失败，降级内存计数 error=%r", exc)

        entries = self._prune_mem_passes(ip, cutoff)
        if user_id in entries:
            return True, len(entries)
        return len(entries) < max_passes, len(entries)

    async def record_pass(
        self,
        *,
        ip: str,
        user_id: int,
        window_seconds: int,
        redis_client: Any = None,
        redis_prefix: str = "",
    ) -> None:
        """记录该 IP 成功放行一个 user_id（仅在真正解禁成功后调用）。"""
        if not ip or ip == "-":
            return
        window = max(60, int(window_seconds))
        now = self._wall_clock()
        cutoff = now - window

        if redis_client is not None:
            rkey = self._redis_key(ip, redis_prefix)
            try:
                await redis_client.zadd(rkey, {str(user_id): now})
                await redis_client.zremrangebyscore(rkey, "-inf", cutoff)
                await redis_client.expire(rkey, window + 60)
            except Exception as exc:
                logger.warning("Redis 记录验证 IP 配额失败，同步写入内存 error=%r", exc)

        entries = self._prune_mem_passes(ip, cutoff)
        if ip not in self._mem_passes:
            entries = {}
            self._mem_passes[ip] = entries
        entries[user_id] = now
        self._mem_passes.move_to_end(ip)
        while len(self._mem_passes) > _MAX_IP_BUCKETS:
            self._mem_passes.popitem(last=False)


__all__ = [
    "BuiltInChallenge",
    "ChallengeVerifyResult",
    "TURNSTILE_ACTION",
    "TURNSTILE_SITEVERIFY_URL",
    "VerifyChallengeManager",
    "VerifyIpGuard",
    "public_challenge_payload",
    "render_captcha_data_uri",
    "render_captcha_svg",
    "resolve_captcha_mode",
    "turnstile_cdata_for_token",
    "verify_pow_solution",
    "verify_turnstile_response",
]
