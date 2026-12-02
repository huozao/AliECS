"""飞书投递。

上传与卡片结构移植自 deploy/openclaw-bridge/openclaw_bridge.py（feishu_upload_image /
build_feishu_card / _markdown）——两条路径共用 JSON 2.0 语义，避免同一条通知在不同
发送入口出现不同渲染结果；没有理由重写一遍 im/v1/messages。

与 bridge 的差别只有两点：这里发的是主动通知而不是回复（没有 message_id 可 reply），
以及凭据按 profile 取而不是取单一全局 app。
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any

from app.notify.models import Notification

DEFAULT_API_BASE = "https://open.feishu.cn/open-apis"

_token_lock = threading.Lock()
# {(app_id, api_base): (token, expires_at_monotonic)}
_token_cache: dict[tuple[str, str], tuple[str, float]] = {}
logger = logging.getLogger(__name__)


def api_base(profile: str) -> str:
    return (
        os.getenv(f"FEISHU_{profile}_API_BASE")
        or os.getenv("FEISHU_API_BASE")
        or DEFAULT_API_BASE
    ).rstrip("/")


def credentials(profile: str) -> tuple[str, str]:
    """按 profile 取 app 凭据，逐级回退。

    最后一级回退到 VERSION_DIGEST_FEISHU_* 是为了收敛期的连续性：那对凭据是
    backend-api 容器里现存唯一的飞书 app，版本周报和黄金告警都在用它。
    """
    app_id = (
        os.getenv(f"FEISHU_{profile}_APP_ID")
        or os.getenv("FEISHU_APP_ID")
        or os.getenv("VERSION_DIGEST_FEISHU_APP_ID")
        or ""
    ).strip()
    app_secret = (
        os.getenv(f"FEISHU_{profile}_APP_SECRET")
        or os.getenv("FEISHU_APP_SECRET")
        or os.getenv("VERSION_DIGEST_FEISHU_APP_SECRET")
        or ""
    ).strip()
    return app_id, app_secret


def tenant_access_token(profile: str, *, opener=urllib.request.urlopen) -> str:
    app_id, app_secret = credentials(profile)
    if not (app_id and app_secret):
        raise RuntimeError(f"feishu profile {profile} has no credentials")
    base = api_base(profile)
    cache_key = (app_id, base)
    with _token_lock:
        cached = _token_cache.get(cache_key)
        if cached and cached[1] > time.monotonic():
            return cached[0]
    request = urllib.request.Request(
        base + "/auth/v3/tenant_access_token/internal",
        data=json.dumps({"app_id": app_id, "app_secret": app_secret}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with opener(request, timeout=15) as response:
        result = json.loads(response.read().decode("utf-8"))
    token = str(result.get("tenant_access_token") or "")
    if not token:
        raise RuntimeError(f"feishu tenant_access_token failed: code={result.get('code')}")
    try:
        # 与 bridge 同一口径：提前 120 秒过期，避免拿着将死的 token 去发消息。
        ttl = max(60, int(result.get("expire")) - 120)
    except (TypeError, ValueError):
        ttl = 6000
    with _token_lock:
        _token_cache[cache_key] = (token, time.monotonic() + ttl)
    return token


def _post_json(
    profile: str, path: str, payload: dict[str, Any], token: str, *, opener=urllib.request.urlopen, method="POST"
) -> dict[str, Any]:
    request = urllib.request.Request(
        api_base(profile) + path,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "Authorization": "Bearer " + token,
        },
        method=method,
    )
    try:
        with opener(request, timeout=20) as response:
            result = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        # 卡片结构被拒时飞书返回 HTTP 400，响应体里的 ErrPath 会精确指到是哪个元素的
        # 哪个字段（例：`ROOT -> body -> elements -> [4](tag: img); ErrMsg: img size is
        # not allowed`）。urlopen 在读响应体之前就抛 HTTPError，不在这里读出来这行就
        # 整个丢了——而 send 收到异常后会静默降级成纯文本，线上只剩「卡片怎么变成
        # 文字了」这一个现象，无从查起。2026-09-04 定位 img size 互斥就是靠这行。
        detail = exc.read().decode("utf-8", "replace")[:400]
        raise RuntimeError(f"feishu http {exc.code} on {path}: {detail}") from None
    code = result.get("code") if isinstance(result, dict) else None
    if code not in (None, 0):
        raise RuntimeError(f"feishu api error {code}: {str(result)[:200]}")
    return result


def upload_image(profile: str, data: bytes, token: str, *, opener=urllib.request.urlopen) -> str:
    """POST im/v1/images，返回 image_key。multipart 手写，与 bridge 一致（不引 requests）。"""
    boundary = "----aliecsNotify" + uuid.uuid4().hex
    crlf = b"\r\n"
    parts = [
        b"--" + boundary.encode(),
        b'Content-Disposition: form-data; name="image_type"',
        b"",
        b"message",
        b"--" + boundary.encode(),
        b'Content-Disposition: form-data; name="image"; filename="image.png"',
        b"Content-Type: application/octet-stream",
        b"",
    ]
    body = crlf.join(parts) + crlf + data + crlf + b"--" + boundary.encode() + b"--" + crlf
    request = urllib.request.Request(
        api_base(profile) + "/im/v1/images",
        data=body,
        headers={
            "Authorization": "Bearer " + token,
            "Content-Type": "multipart/form-data; boundary=" + boundary,
        },
        method="POST",
    )
    with opener(request, timeout=30) as response:
        result = json.loads(response.read().decode("utf-8"))
    if result.get("code") not in (None, 0):
        raise RuntimeError(f"feishu image upload error: {str(result)[:200]}")
    image_key = (result.get("data") or {}).get("image_key")
    if not image_key:
        raise RuntimeError("feishu image upload returned no image_key")
    return str(image_key)


def _markdown(text: str) -> str:
    """JSON 2.0 markdown component accepts standard Markdown and selected HTML."""
    return text


LEVEL_TEMPLATES = {"info": "blue", "warn": "yellow", "error": "red", "fatal": "red"}

# JSON 2.0 中没有 1.0 的 note/action/div.fields，页脚和错误提示统一用 markdown。
_NOTATION = "notation"
IMAGE_FAILED_MARK = "🖼️ 图片发送失败"


def _section_element(segment: Any) -> dict[str, Any]:
    """日报区块采用 JSON 2.0 加权三列：标题、指标标签、指标值。"""
    heading = " ".join(
        part for part in (segment.section_icon.strip(), segment.section_title.strip()) if part
    )
    left_elements: list[dict[str, Any]] = [
        {
            "tag": "markdown",
            "content": f"**{heading}**",
            "text_size": "normal",
        }
    ]
    if segment.section_subtitle.strip():
        left_elements.append(
            {
                "tag": "markdown",
                "content": f"<font color='grey'>{segment.section_subtitle.strip()}</font>",
                "text_size": _NOTATION,
            }
        )
    label_content = "\n".join(field.name for field in segment.fields)
    value_content = "\n".join(field.value for field in segment.fields)
    return {
        "tag": "column_set",
        "flex_mode": "none",
        "horizontal_spacing": "4px",
        "columns": [
            {
                "tag": "column",
                "width": "weighted",
                "weight": 4,
                "vertical_align": "top",
                "elements": left_elements,
            },
            {
                "tag": "column",
                "width": "weighted",
                "weight": 3,
                "vertical_align": "top",
                "elements": [{"tag": "markdown", "content": label_content, "text_size": _NOTATION}],
            },
            {
                "tag": "column",
                "width": "weighted",
                "weight": 5,
                "vertical_align": "top",
                "elements": [{"tag": "markdown", "content": value_content, "text_size": "normal"}],
            },
        ],
    }


def _notation(content: str) -> dict[str, Any]:
    return {"tag": "markdown", "content": f"<font color='grey'>{content}</font>", "text_size": _NOTATION}


def _fields_columns(fields: list[Any]) -> list[dict[str, Any]]:
    # 单字段不应套用 bisect 双列布局：那会把内容限制在左半屏，右侧留下
    # 大片空白，长合约/持仓 ID 被迫换行。单字段直接使用全宽 markdown；
    # `note` 仍保持 notation 小字号。
    if len(fields) == 1:
        field = fields[0]
        if not field.name and not field.value and field.note:
            return [{"tag": "markdown", "content": field.note, "text_size": _NOTATION}]
        elements: list[dict[str, Any]] = [
            {
                "tag": "markdown",
                "content": f"**{field.name}**\n{field.value}",
                "text_size": "normal",
            }
        ]
        if field.note:
            elements.append({"tag": "markdown", "content": field.note, "text_size": _NOTATION})
        return elements

    rows: list[dict[str, Any]] = []
    for start in range(0, len(fields), 2):
        rows.append(
            {
                "tag": "column_set",
                "flex_mode": "bisect",
                "horizontal_spacing": "8px",
                "columns": [
                    {
                        "tag": "column",
                        "width": "weighted",
                        "weight": 1,
                        # note 单独成一个 element 才能用更小的字号：飞书 markdown 不支持
                        # 行内字号，同一个 markdown 元素里的字只能一样大。窄屏下把倒计时
                        # 这类补充信息放小一号，正是它一行放不下的那点宽度。
                        "elements": [
                            {
                                "tag": "markdown",
                                "content": f"**{field.name}**\n{field.value}",
                                "text_size": "normal",
                            }
                        ]
                        + (
                            [{"tag": "markdown", "content": field.note, "text_size": _NOTATION}]
                            if field.note
                            else []
                        ),
                    }
                    for field in fields[start : start + 2]
                ],
            }
        )
    return rows


WECHAT_RECOVERY_NATIVE_CARDS_ENV = "NOTIFY_WECHAT_RECOVERY_NATIVE_CARDS"
WECHAT_RECOVERY_COMMAND = "wechat_recovery"
WECHAT_RECOVERY_ALLOWED_OPTIONS = frozenset({"regen", "skip"})
_WECHAT_RECOVERY_DECISION_KEY_RE = re.compile(
    r"^(?:wechat|telegram)-login:(?!test:)([A-Za-z0-9._-]+):([A-Za-z0-9._-]+)$"
)
_DECISION_URL_PATH_RE = re.compile(r"/api/v1/notify/decisions/\d+$")
_TRUTHY_ENV_VALUES = frozenset({"1", "true", "yes", "on"})


def is_wechat_recovery_native_cards_enabled() -> bool:
    """是否显式开启 wechat-digest 恢复原生按钮卡片（默认关闭，回退旧链接）。"""
    return os.getenv(WECHAT_RECOVERY_NATIVE_CARDS_ENV, "").strip().lower() in _TRUTHY_ENV_VALUES


def is_wechat_recovery_decision(notification: Notification) -> bool:
    """仅对 wechat-digest 的真实 QR 恢复决策（regen/skip）放行原生回调卡。"""
    if notification.source != "wechat-digest" or notification.decision is None:
        return False
    if not _WECHAT_RECOVERY_DECISION_KEY_RE.match(notification.decision.key):
        return False
    options = notification.decision.options
    if not options:
        return False
    option_keys = {opt.key for opt in options}
    return option_keys.issubset(WECHAT_RECOVERY_ALLOWED_OPTIONS)


def build_wechat_recovery_callback_value(decision_key: str, option_key: str) -> dict[str, Any]:
    """构造官方飞书插件的交互命名空间和内置通道的 ocf1 固定命令。

    不写入 chat_id（c.h）或操作者（c.u），仅声明 c.t='group' 避免 OpenClaw 在
    im.chat.get 失败或缺少权限时回退为 p2p 而丢失可信群上下文 chat:<oc_id>。
    """
    if not _WECHAT_RECOVERY_DECISION_KEY_RE.match(decision_key):
        raise ValueError(f"unsupported wechat recovery decision_key: {decision_key!r}")
    if option_key not in WECHAT_RECOVERY_ALLOWED_OPTIONS:
        raise ValueError(f"unsupported wechat recovery option_key: {option_key!r}")
    return {
        "action": f"wechat-recovery:choose {decision_key} {option_key}",
        "oc": "ocf1",
        "k": "quick",
        "a": f"wechat-recovery:{option_key}",
        "q": f"/{WECHAT_RECOVERY_COMMAND} choose {decision_key} {option_key}",
        "c": {"t": "group"},
    }


def _button_element(
    text: str,
    style: str,
    *,
    width: str,
    behavior: dict[str, Any],
) -> dict[str, Any]:
    return {
        "tag": "button",
        "text": {"tag": "plain_text", "content": text},
        "type": style,
        "width": width,
        "behaviors": [behavior],
    }


def _button(text: str, url: str, style: str, *, width: str) -> dict[str, Any]:
    return _button_element(
        text,
        style,
        width=width,
        behavior={"type": "open_url", "default_url": url},
    )


def _callback_button(
    text: str,
    value: dict[str, Any],
    style: str,
    *,
    width: str,
) -> dict[str, Any]:
    return _button_element(
        text,
        style,
        width=width,
        behavior={"type": "callback", "value": value},
    )


def native_decision_button_elements(notification: Notification) -> list[dict[str, Any]] | None:
    """开关开启且命中 wechat-digest 恢复决策时返回原生 callback 按钮元素列表。"""
    if not (is_wechat_recovery_native_cards_enabled() and is_wechat_recovery_decision(notification)):
        return None
    assert notification.decision is not None
    return [
        _callback_button(
            opt.label,
            build_wechat_recovery_callback_value(notification.decision.key, opt.key),
            opt.style,
            width="default",
        )
        for opt in notification.decision.options
    ]


def _extract_decision_fallback_url(url: str, option_keys: set[str]) -> str | None:
    parsed = urllib.parse.urlsplit(url)
    if not _DECISION_URL_PATH_RE.search(parsed.path):
        return None
    query_pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    has_token = any(k == "t" and bool(v.strip()) for k, v in query_pairs)
    opt_values = [v for k, v in query_pairs if k == "opt"]
    if not (has_token and len(opt_values) == 1 and opt_values[0] in option_keys):
        return None
    filtered_query = [(k, v) for k, v in query_pairs if k != "opt"]
    return urllib.parse.urlunsplit(
        (
            parsed.scheme,
            parsed.netloc,
            parsed.path,
            urllib.parse.urlencode(filtered_query),
            parsed.fragment,
        )
    )


def _append_button_specs(
    elements: list[dict[str, Any]],
    specs: list[tuple[str, str, dict[str, Any]]],
) -> None:
    if len(specs) == 1:
        text, style, behavior = specs[0]
        elements.append(_button_element(text, style, width="fill", behavior=behavior))
        return
    if specs:
        elements.append(
            {
                "tag": "column_set",
                "flex_mode": "flow",
                "horizontal_spacing": "8px",
                "columns": [
                    {
                        "tag": "column",
                        "width": "auto",
                        "elements": [_button_element(text, style, width="default", behavior=behavior)],
                    }
                    for text, style, behavior in specs
                ],
            }
        )


def build_card(notification: Notification, image_keys: dict[str, str]) -> dict[str, Any]:
    """把段落渲染成一张交互卡片，文字与图按原顺序交错——一条消息而不是几个气泡。

    使用 JSON 2.0：支持 column_set 加权列和独立字号，适配日报的三列排版。
    """
    compact_wechat_qr = notification.source == "wechat-digest" and notification.event == "wechat.login.qr"
    elements: list[dict[str, Any]] = []
    trend_elements: list[dict[str, Any]] = []
    shot_elements: list[dict[str, Any]] = []
    other_elements: list[dict[str, Any]] = []
    if notification.summary.strip():
        elements.append({"tag": "markdown", "content": _markdown(notification.summary.strip()), "text_size": "normal"})
    for segment in notification.segments:
        if segment.kind == "text":
            if segment.preformatted:
                elements.append(
                    {"tag": "div", "text": {"tag": "plain_text", "content": segment.text.strip(), "text_size": "normal"}}
                )
            else:
                elements.append({"tag": "markdown", "content": _markdown(segment.text.strip()), "text_size": "normal"})
        elif segment.kind == "fields":
            elements.extend(_fields_columns(segment.fields))
        elif segment.kind == "section":
            if elements:
                elements.append({"tag": "hr"})
            elements.append(_section_element(segment))
        elif segment.kind == "image":
            image_key = image_keys.get(segment.image_ref)
            if not image_key:
                # 这张图没传上去：留一行说明，别让卡片里凭空少一块。
                elements.append(_notation(IMAGE_FAILED_MARK))
                continue
            caption = next((image.caption for image in notification.images if image.ref == segment.image_ref), "")
            image_element: dict[str, Any] = {
                "tag": "img",
                "img_key": image_key,
                "alt": {"tag": "plain_text", "content": caption or "图片"},
                "scale_type": "fit_horizontal",
                "preview": True,
            }
            if caption:
                image_element["title"] = {"tag": "plain_text", "content": caption}

            if notification.event == "quota.daily_report":
                if "周限额趋势" in caption or "trend" in segment.image_ref:
                    trend_elements.append(image_element)
                elif "截图" in caption or "screen" in segment.image_ref:
                    shot_elements.append(image_element)
                else:
                    other_elements.append(image_element)
            else:
                elements.append(image_element)

    if notification.event == "quota.daily_report":
        if trend_elements:
            elements.append({
                "tag": "collapsible_panel",
                "expanded": False,
                "header": {
                    "title": {"tag": "plain_text", "content": f"📈 点击展开周限额趋势图 ({len(trend_elements)} 张)"},
                    "icon": {"tag": "standard_icon", "token": "trend-up_outlined"},
                },
                "border": {"color": "grey", "corner_radius": "8px"},
                "elements": trend_elements,
            })
        if shot_elements:
            elements.append({
                "tag": "collapsible_panel",
                "expanded": False,
                "header": {
                    "title": {"tag": "plain_text", "content": f"🖥️ 点击展开页面现场截图 ({len(shot_elements)} 张)"},
                    "icon": {"tag": "standard_icon", "token": "image_outlined"},
                },
                "border": {"color": "grey", "corner_radius": "8px"},
                "elements": shot_elements,
            })
        if other_elements:
            elements.extend(other_elements)

    buttons = notification.all_buttons()
    fallback_confirm_url: str | None = None
    if is_wechat_recovery_native_cards_enabled() and is_wechat_recovery_decision(notification):
        assert notification.decision is not None
        option_keys = {opt.key for opt in notification.decision.options}
        button_specs: list[tuple[str, str, dict[str, Any]]] = [
            (
                opt.label,
                opt.style,
                {
                    "type": "callback",
                    "value": build_wechat_recovery_callback_value(
                        notification.decision.key, opt.key
                    ),
                },
            )
            for opt in notification.decision.options
        ]
        for button in buttons:
            extracted = _extract_decision_fallback_url(button.url, option_keys)
            if extracted is not None:
                if fallback_confirm_url is None:
                    fallback_confirm_url = extracted
                continue
            button_specs.append(
                (button.text, button.style, {"type": "open_url", "default_url": button.url})
            )
    else:
        button_specs = [
            (button.text, button.style, {"type": "open_url", "default_url": button.url})
            for button in buttons
        ]

    _append_button_specs(elements, button_specs)
    if fallback_confirm_url:
        elements.append(
            _notation(f"若原生按钮无响应，可使用[网页确认页（旧链接回退）]({fallback_confirm_url})")
        )

    if not compact_wechat_qr:
        elements.append(_notation(f"{notification.source} · {notification.event}"))

    title = notification.title.strip() if compact_wechat_qr else notification.display_title()
    header: dict[str, Any] = {
        "title": {"tag": "plain_text", "content": title},
        "template": notification.theme or LEVEL_TEMPLATES.get(notification.level, "blue"),
    }
    if notification.subtitle.strip():
        header["subtitle"] = {"tag": "plain_text", "content": notification.subtitle.strip()}
    if notification.tags:
        header["text_tag_list"] = [
            {
                "tag": "text_tag",
                "text": {"tag": "plain_text", "content": tag.text},
                "color": tag.color,
            }
            for tag in notification.tags
        ]
    return {
        "schema": "2.0",
        "config": {"width_mode": "fill", "update_multi": True},
        "header": header,
        "body": {"direction": "vertical", "elements": elements},
    }


def update_recovery_card(profile: str, message_id: str, title: str, status: str) -> None:
    token = tenant_access_token(profile)
    card = {
        "schema": "2.0",
        "config": {"update_multi": True},
        "header": {"title": {"tag": "plain_text", "content": title}},
        "body": {"elements": [{"tag": "markdown", "content": status}]},
    }
    _post_json(profile, "/im/v1/messages/" + message_id,
               {"content": json.dumps(card, ensure_ascii=False)}, token, method="PATCH")


def _native_content_json(content: Any) -> str:
    """Encode a validated native content object for ``im/v1/messages``.

    A string is treated as an already-serialized JSON body. This keeps the
    escape hatch genuinely lossless while normal producers can pass a dict/list.
    """
    if isinstance(content, str):
        return content
    return json.dumps(content, ensure_ascii=False, separators=(",", ":"))


def _send_native(
    notification: Notification,
    profile: str,
    path: str,
    receive_id: str,
    token: str,
    *,
    opener=urllib.request.urlopen,
) -> bool:
    """Send the optional channel-native payload; return whether one was supplied."""
    native = notification.channel_payloads.get("feishu")
    if native is None:
        return False
    _post_json(
        profile,
        path,
        {
            "receive_id": receive_id,
            "msg_type": native.msg_type,
            "content": _native_content_json(native.content),
        },
        token,
        opener=opener,
    )
    return True


def send(notification: Notification, target: dict[str, Any], *, opener=urllib.request.urlopen) -> dict[str, Any] | None:
    """投递一条通知。失败抛异常，由 dispatch 记账重试。

    target: {"profile": "COMPANY_A", "receive_id": "oc_xxx", "receive_id_type": "chat_id"}
    """
    profile = str(target.get("profile") or "COMPANY_A").strip() or "COMPANY_A"
    receive_id = str(target.get("receive_id") or "").strip()
    receive_id_type = str(target.get("receive_id_type") or "chat_id").strip() or "chat_id"
    if not receive_id:
        raise RuntimeError("feishu target has no receive_id")

    token = tenant_access_token(profile, opener=opener)

    path = f"/im/v1/messages?receive_id_type={receive_id_type}"
    if notification.channel_payloads.get("feishu") is not None:
        try:
            _send_native(
                notification,
                profile,
                path,
                receive_id,
                token,
                opener=opener,
            )
            return
        except Exception as exc:
            # 原生载荷失败时仍走统一字段卡片/纯文本降级，避免一次渠道格式错误
            # 把通知彻底吞掉；不记录原生正文，避免日志泄露卡片内容。
            logger.warning("feishu native payload rejected; falling back to normalized rendering: %s", exc)
            pass

    image_keys: dict[str, str] = {}
    for image in notification.images:
        try:
            image_keys[image.ref] = upload_image(
                profile, base64.b64decode(image.png_base64, validate=True), token, opener=opener
            )
        except Exception:
            # 单张图传不上去不该让整条消息发不出去——卡片里那一格会写「图片发送失败」。
            continue

    try:
        card = build_card(notification, image_keys)
        result = _post_json(
            profile,
            path,
            {
                "receive_id": receive_id,
                "msg_type": "interactive",
                "content": json.dumps(card, ensure_ascii=False),
            },
            token,
            opener=opener,
        )
        return {"message_id": (result.get("data") or {}).get("message_id"), "qr_attached": "qr" in image_keys}
    except Exception:
        # 卡片被拒（结构、字段长度、权限都可能）时退回纯文本：图丢了但字还在。
        # 与 gold_spread_alerts 现有的降级策略同口径。
        pass

    _post_json(
        profile,
        path,
        {
            "receive_id": receive_id,
            "msg_type": "text",
            "content": json.dumps({"text": notification.plain_text()}, ensure_ascii=False),
        },
        token,
        opener=opener,
    )
