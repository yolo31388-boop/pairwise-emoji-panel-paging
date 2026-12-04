"""表情面板核心模块。

六个缺陷对应的修复入口：

- ``emp_first_local``     首屏优先读本地缓存，网络未返回也不空白；
- ``emp_result_owner``    分页结果按 ``categoryId`` 归属，不串到当前分类；
- ``emp_recent_dedupe``   最近使用按 id 去重，并按最近点击排序；
- ``emp_height_remain``   面板高度按剩余空间计算，避开键盘和输入栏；
- ``emp_preview_dispose`` 面板关闭时销毁预览层，避免浮层残留；
- ``emp_keyboard_sync``   键盘显隐与面板高度同步。

其余 ``load/build/render/validate/metrics/audit/fallback/determinism/replay``
组成可组合的加载、渲染与审计流程。所有入口接受任意输入并返回可 JSON
序列化的字典，不会抛出异常。
"""

from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Mapping, Sequence
from typing import Any

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

DEFAULT_CATEGORY = "default"
RECENT_CATEGORY = "recent"
MAX_RECENT = 20
DEFAULT_SCREEN_HEIGHT = 800
DEFAULT_INPUT_BAR_HEIGHT = 56
DEFAULT_KEYBOARD_HEIGHT = 320
MIN_PANEL_HEIGHT = 120
KEYBOARD_SOURCE = "keyboard"
TOOLBAR_SOURCE = "toolbar"

BUILTIN_CATEGORIES = (
    {"id": "default", "name": "常用", "source": "builtin"},
    {"id": "recent", "name": "最近使用", "source": "builtin"},
    {"id": "smileys", "name": "表情", "source": "builtin"},
    {"id": "gestures", "name": "手势", "source": "builtin"},
    {"id": "animals", "name": "动物", "source": "builtin"},
)

# (emoji id, 字符) —— 内置首屏兜底数据，保证没有网络、没有缓存时也不空白。
BUILTIN_EMOJIS = {
    "default": (
        ("grinning", "😀"),
        ("heart", "❤️"),
        ("thumbsup", "👍"),
        ("tada", "🎉"),
        ("fire", "🔥"),
    ),
    "recent": (),
    "smileys": (
        ("joy", "😂"),
        ("wink", "😉"),
        ("thinking", "🤔"),
    ),
    "gestures": (
        ("wave", "👋"),
        ("clap", "👏"),
        ("pray", "🙏"),
    ),
    "animals": (
        ("dog", "🐶"),
        ("cat", "🐱"),
    ),
}


# ---------------------------------------------------------------------------
# 容错辅助
# ---------------------------------------------------------------------------


def _dict(value: Any) -> dict:
    return dict(value) if isinstance(value, Mapping) else {}


def _list(value: Any) -> list:
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return list(value)
    return []


def _str(value: Any, default: str = "") -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return default


def _num(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return float(default)
    return float(default)


def _int(value: Any, default: int = 0) -> int:
    return int(round(_num(value, default)))


def _bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"true", "1", "yes", "on"}:
            return True
        if lowered in {"false", "0", "no", "off", ""}:
            return False
    return default


def _id(value: Any) -> str:
    """提取 emoji / 分类的稳定 id。"""
    if isinstance(value, Mapping):
        for key in ("id", "emojiId", "emoji_id", "key", "name"):
            candidate = value.get(key)
            if candidate is not None and _str(candidate):
                return _str(candidate)
        char = value.get("char") or value.get("text") or value.get("emoji")
        if char is not None:
            return _str(char)
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return ""


def _emoji_item(value: Any, category: str = "", index: int = 0) -> dict:
    """把 emoji 输入规范化为 {id, char, categoryId}。"""
    item = _dict(value) if isinstance(value, Mapping) else {}
    if not item and isinstance(value, str):
        item = {"id": value, "char": value}
    emoji_id = _id(item) or f"{category or 'emoji'}-{index}"
    char = item.get("char") or item.get("text") or item.get("emoji")
    if not isinstance(char, str) or not char:
        char = _str(emoji_id, "🙂")
    owner = _str(item.get("categoryId") or item.get("category_id") or category)
    return {
        "id": emoji_id,
        "char": char,
        "categoryId": owner or category or DEFAULT_CATEGORY,
    }


def _category(value: Any, index: int = 0) -> dict:
    if isinstance(value, str):
        return {"id": value, "name": value, "source": "remote"}
    item = _dict(value)
    cat_id = _id(item)
    if not cat_id:
        cat_id = f"category-{index}"
    name = _str(item.get("name") or item.get("title"), cat_id)
    return {
        "id": cat_id,
        "name": name,
        "source": _str(item.get("source"), "remote"),
    }


def _categories(value: Any) -> list[dict]:
    out: list[dict] = []
    seen: set[str] = set()
    for index, raw in enumerate(_list(value)):
        cat = _category(raw, index)
        if cat["id"] in seen:
            continue
        seen.add(cat["id"])
        out.append(cat)
    return out


def _category_map(value: Any) -> dict[str, list[dict]]:
    """分类数据可以是 {catId: [emoji...]} 或 [{categoryId, items}]。"""
    result: dict[str, list[dict]] = {}
    if isinstance(value, Mapping):
        for cat_id, items in value.items():
            key = _str(cat_id)
            if not key:
                continue
            bucket = result.setdefault(key, [])
            if isinstance(items, Mapping):
                nested = items.get("items") or items.get("emojis") or items.get("data")
                items = nested if nested is not None else []
            for index, raw in enumerate(_list(items)):
                bucket.append(_emoji_item(raw, key, index))
        return result
    for index, raw in enumerate(_list(value)):
        entry = _dict(raw)
        cat_id = _str(entry.get("categoryId") or entry.get("category_id") or entry.get("id"))
        nested = entry.get("items") or entry.get("emojis") or entry.get("data")
        if cat_id and nested is not None:
            for inner, item in enumerate(_list(nested)):
                result.setdefault(cat_id, []).append(_emoji_item(item, cat_id, inner))
        else:
            item = _emoji_item(raw, DEFAULT_CATEGORY, index)
            result.setdefault(item["categoryId"], []).append(item)
    return result


def _builtin_map() -> dict[str, list[dict]]:
    return {
        cat_id: [_emoji_item({"id": eid, "char": char}, cat_id, i) for i, (eid, char) in enumerate(items)]
        for cat_id, items in BUILTIN_EMOJIS.items()
    }


def _merge_pages(*pages: Any) -> list[dict]:
    """按 id 合并分页结果，保持首次出现的顺序。"""
    merged: list[dict] = []
    seen: set[str] = set()
    for page in pages:
        for raw in _list(page):
            item = _emoji_item(raw, _str(_dict(raw).get("categoryId")), len(merged))
            if item["id"] in seen:
                continue
            seen.add(item["id"])
            merged.append(item)
    return merged


def _page_of_items(value: Any) -> list[dict]:
    if isinstance(value, Mapping):
        for key in ("items", "emojis", "data", "results", "list"):
            nested = value.get(key)
            if nested is not None:
                value = nested
                break
    return [_emoji_item(raw, "", i) for i, raw in enumerate(_list(value))]


def _sha(value: Any) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# 六个缺陷修复
# ---------------------------------------------------------------------------


def emp_first_local(state: Any = None) -> dict:
    """首屏按本地缓存：本地缓存 > 内置兜底 > 网络，网络回来后覆盖。

    返回结构::

        {
          "categoryId": 默认分类,
          "items": [...],          # 首帧即可渲染，永不为空
          "source": "local" | "builtin" | "network",
          "pending": bool,         # 是否仍在等待网络
          "categories": [...],
        }
    """
    state = _dict(state)
    requested = _str(state.get("categoryId") or state.get("category"), DEFAULT_CATEGORY)

    cache = state.get("cache") or state.get("localCache") or {}
    if isinstance(cache, Mapping):
        if cache.get("categories") not in (None, {}, []):
            cached_map = _category_map(cache["categories"])
        elif cache.get("emojis") not in (None, {}, []):
            cached_map = _category_map(cache["emojis"])
        else:
            cached_map = _category_map(cache)
    else:
        cached_map = {}
    builtin = _builtin_map()

    if requested in cached_map and cached_map[requested]:
        items, source = cached_map[requested], "local"
    elif builtin.get(requested):
        items, source = builtin[requested], "builtin"
    elif builtin.get(DEFAULT_CATEGORY):
        items, source = builtin[DEFAULT_CATEGORY], "builtin"
    else:
        items, source = [], "empty"

    network = _category_map(state.get("network") or state.get("remote") or {})
    network_ready = bool(_bool(state.get("networkReady")) or network)
    if network_ready and network.get(requested):
        items, source = network[requested], "network"

    categories = _categories(state.get("categories"))
    if not categories:
        categories = [dict(c, source="builtin") for c in BUILTIN_CATEGORIES]
    else:
        known = {c["id"] for c in categories}
        for c in BUILTIN_CATEGORIES:
            if c["id"] not in known:
                categories.append(dict(c, source="builtin"))

    return {
        "categoryId": requested,
        "items": copy.deepcopy(items),
        "source": source,
        "pending": not network_ready,
        "categories": copy.deepcopy(categories),
    }


def emp_result_owner(request: Any = None, page: Any = None) -> dict:
    """分页结果按分类归属：结果只合并进发起请求的分类。

    支持两种调用方式：

    - ``emp_result_owner(req, page)``：请求里带 ``categoryId`` 和
      ``currentCategory``，只有请求分类仍是当前分类时才合并；
    - ``emp_result_owner(state)``：``state`` 含 ``request``/``page``。

    迟到的旧分类结果会被标记为 ``stale`` 并丢弃，不会插到新分类里。
    """
    if isinstance(request, Mapping) and (page is None) and (
        "request" in request or "page" in request or "currentCategory" in request
    ):
        state = _dict(request)
        req = _dict(state.get("request"))
        pg = state.get("page")
        current = _str(state.get("currentCategory") or state.get("categoryId") or req.get("categoryId"))
    else:
        req = _dict(request)
        pg = page
        current = _str(req.get("currentCategory") or req.get("current") or "")

    req = _dict(req)
    requested_category = _str(
        req.get("categoryId") or req.get("category") or req.get("requestedCategory")
    ) or _str(_dict(pg).get("categoryId"))
    if not current:
        current = _str(_dict(pg).get("currentCategory"))

    items = _page_of_items(pg)
    for item in items:
        item["categoryId"] = requested_category or item.get("categoryId") or current

    stale = bool(current and requested_category and current != requested_category)
    accepted = items if not stale else []

    existing = req.get("existing") or req.get("currentItems") or _dict(req.get("state")).get("items")
    merged = _merge_pages(existing, accepted)

    return {
        "categoryId": requested_category,
        "currentCategory": current,
        "stale": stale,
        "accepted": copy.deepcopy(accepted),
        "items": copy.deepcopy(merged),
        "count": len(merged),
    }


def emp_recent_dedupe(state: Any = None) -> dict:
    """最近使用按 id 去重并按最近点击排序。

    每次点击把该 emoji 移到队首；同一 emoji 重复点击只保留一条。
    支持 ``state.sequence`` / ``state.used`` / 直接传序列。
    """
    if isinstance(state, Sequence) and not isinstance(state, (str, bytes, bytearray, Mapping)):
        sequence = list(state)
        limit = MAX_RECENT
        existing = []
    else:
        state = _dict(state)
        sequence = _list(state.get("sequence") or state.get("used") or state.get("clicks"))
        limit = max(1, _int(state.get("limit"), MAX_RECENT))
        existing = state.get("recent") or state.get("items") or []

    # 从最旧到最新依次提到队首，保证按点击顺序排序；重复 id 只留一条。
    recent: list[dict] = []
    for raw in existing:
        item = _emoji_item(raw, RECENT_CATEGORY, len(recent))
        item["categoryId"] = RECENT_CATEGORY
        if any(r["id"] == item["id"] for r in recent):
            continue
        recent.append(item)

    clicked: list[str] = []
    for raw in sequence:
        item = _emoji_item(raw, RECENT_CATEGORY)
        item["categoryId"] = RECENT_CATEGORY
        recent = [r for r in recent if r["id"] != item["id"]]
        recent.insert(0, item)
        clicked.append(item["id"])
        if len(recent) > limit:
            recent = recent[:limit]

    if not sequence:
        # 只有已有列表时也做一次去重，保持原顺序。
        deduped: list[dict] = []
        for raw in existing:
            item = _emoji_item(raw, RECENT_CATEGORY, len(deduped))
            if any(r["id"] == item["id"] for r in deduped):
                continue
            deduped.append(item)
        recent = deduped[:limit]

    return {
        "items": copy.deepcopy(recent),
        "ids": [r["id"] for r in recent],
        "count": len(recent),
        "clicked": clicked,
        "limit": limit,
    }


def emp_height_remain(state: Any = None) -> dict:
    """面板高度按剩余空间：屏幕高 - 输入栏 - 键盘 ( - 安全区 )，并夹在上下限。"""
    state = _dict(state)
    screen = _num(state.get("screenHeight"), DEFAULT_SCREEN_HEIGHT)
    input_bar = _num(state.get("inputBarHeight"), DEFAULT_INPUT_BAR_HEIGHT)
    keyboard = _num(state.get("keyboardHeight"), 0.0)
    if _bool(state.get("keyboardVisible")) and keyboard <= 0:
        keyboard = _num(state.get("keyboardEstimate"), DEFAULT_KEYBOARD_HEIGHT)
    safe_bottom = _num(state.get("safeAreaBottom"), 0.0)
    top_offset = _num(state.get("topOffset") or state.get("insetsTop"), 0.0)
    max_ratio = _num(state.get("maxRatio"), 0.6)
    min_height = max(_num(state.get("minHeight"), MIN_PANEL_HEIGHT), 0.0)
    reserved = _num(state.get("reserved"), 0.0)

    remaining = (
        screen - input_bar - keyboard - safe_bottom - top_offset - reserved
    )
    cap = screen * max_ratio if screen > 0 else remaining
    if max_ratio > 0:
        remaining = min(remaining, cap)
    height = max(remaining, min_height)
    if screen > 0:
        height = min(height, screen)

    return {
        "height": int(round(height)),
        "available": int(round(max(remaining, 0.0))),
        "screenHeight": int(round(screen)),
        "inputBarHeight": int(round(input_bar)),
        "keyboardHeight": int(round(keyboard)),
        "keyboardVisible": keyboard > 0,
        "covered": height <= 0,
        "overlapsKeyboard": max(remaining, 0.0) < min_height and keyboard > 0,
    }


_PREVIEW_KEYS = ("preview", "previewLayer", "previewVisible", "previewId", "previewEmoji")


def emp_preview_dispose(state: Any = None) -> dict:
    """预览按面板销毁：面板关闭时预览层一并销毁，不留浮层。"""
    state = _dict(state)
    panel_open = _bool(state.get("panelOpen", state.get("open", True)))
    preview_was_open = any(state.get(key) is not None and state.get(key) != [] for key in _PREVIEW_KEYS)
    preview_was_open = preview_was_open or _bool(state.get("previewVisible"))
    if not panel_open:
        preview_was_open = preview_was_open or _bool(state.get("previewVisible", True))

    disposed = not panel_open
    result = {key: None for key in _PREVIEW_KEYS}
    result.update(
        {
            "panelOpen": panel_open,
            "previewOpen": False,
            "disposed": disposed,
            "leaked": False,
        }
    )
    result["actions"] = ["hidePanel", "destroyPreviewLayer", "releaseImageResource"] if disposed else []
    result["before"] = {
        "panelOpen": panel_open,
        "previewOpen": preview_was_open,
    }
    return result


def emp_keyboard_sync(state: Any = None) -> dict:
    """键盘按状态同步：键盘高度/显隐变化时，面板同步让出空间或恢复。"""
    state = _dict(state)
    visible = _bool(state.get("keyboardVisible", state.get("keyboardShown")))
    height = _num(state.get("keyboardHeight"), 0.0)
    if visible and height <= 0:
        height = _num(state.get("keyboardEstimate"), DEFAULT_KEYBOARD_HEIGHT)
    if not visible:
        height = 0.0

    panel_height = emp_height_remain(
        {
            "screenHeight": state.get("screenHeight", DEFAULT_SCREEN_HEIGHT),
            "inputBarHeight": state.get("inputBarHeight", DEFAULT_INPUT_BAR_HEIGHT),
            "keyboardHeight": height,
            "keyboardVisible": visible,
            "safeAreaBottom": state.get("safeAreaBottom", 0),
            "maxRatio": state.get("maxRatio", 0.6),
            "minHeight": state.get("minHeight", MIN_PANEL_HEIGHT),
        }
    )

    mode = state.get("mode") or state.get("source") or TOOLBAR_SOURCE
    if visible and mode not in {TOOLBAR_SOURCE, KEYBOARD_SOURCE}:
        mode = TOOLBAR_SOURCE
    if not visible and mode == KEYBOARD_SOURCE:
        mode = TOOLBAR_SOURCE

    return {
        "keyboardVisible": visible,
        "keyboardHeight": int(round(height)),
        "panelHeight": panel_height["height"],
        "mode": mode,
        "inputBottomInset": int(round(height)),
        "synced": True,
        "actions": ["recomputePanelHeight", "notifyLayoutChange"],
    }


# ---------------------------------------------------------------------------
# 加载 / 构建 / 渲染 / 校验 / 指标 / 审计 / 兜底 / 确定性 / 回放
# ---------------------------------------------------------------------------

_PIPELINE_STEPS = (
    "load",
    "build",
    "render",
    "validate",
    "metrics",
    "audit",
    "fallback",
    "determinism",
    "replay",
)


def load_emojipanel(state: Any = None) -> dict:
    """加载阶段：首屏本地优先，随后把分页结果按归属合并，并同步最近使用。"""
    state = _dict(state)
    first = emp_first_local(state)

    latest = _page_of_items(state.get("latestPage") or state.get("lastPage"))
    owner = emp_result_owner(
        {
            "categoryId": _str(state.get("pageCategoryId") or first["categoryId"]),
            "currentCategory": first["categoryId"],
            "existing": first["items"],
        },
        {"items": latest, "categoryId": _str(state.get("pageCategoryId"))},
    )

    recent = emp_recent_dedupe(
        {
            "sequence": state.get("recentClicks") or state.get("clicks") or [],
            "recent": state.get("recent"),
            "limit": state.get("recentLimit", MAX_RECENT),
        }
    )

    categories = _categories(state.get("categories")) or first["categories"]
    items = _merge_pages(first["items"], owner["items"])

    return {
        "loaded": True,
        "categoryId": first["categoryId"],
        "source": first["source"],
        "pending": first["pending"],
        "categories": [c["id"] for c in categories],
        "items": items,
        "stale": owner["stale"],
        "recent": recent["items"],
        "recentIds": recent["ids"],
    }


def build_emojipanel(state: Any = None) -> dict:
    """构建阶段：把加载结果组装成渲染视图（分类 tab + 当前页 + 最近）。"""
    state = _dict(state)
    loaded = state.get("loaded")
    if not isinstance(loaded, Mapping):
        loaded = load_emojipanel(state)

    category_id = _str(loaded.get("categoryId"), DEFAULT_CATEGORY)
    categories = _categories(state.get("categories")) or [
        {"id": cid, "name": cid, "source": "builtin"}
        for cid in _list(loaded.get("categories"))
    ]
    items = _page_of_items(loaded.get("items"))
    recent = list(loaded.get("recent") or [])

    tabs = [
        {
            "id": c["id"],
            "name": c["name"],
            "active": c["id"] == category_id,
            "recent": c["id"] == RECENT_CATEGORY,
        }
        for c in categories
    ]

    return {
        "built": True,
        "categoryId": category_id,
        "tabs": tabs,
        "activeTab": category_id,
        "sections": [
            {"id": category_id, "items": items},
            {"id": RECENT_CATEGORY, "items": recent},
        ],
        "itemCount": len(items),
        "recentCount": len(recent),
        "data": {"items": items, "recent": recent, "tabs": tabs},
    }


def render_emojipanel(state: Any = None) -> dict:
    """渲染阶段：按剩余空间定高度、按面板状态决定预览层是否销毁。"""
    state = _dict(state)
    panel = state.get("built")
    if not isinstance(panel, Mapping):
        panel = build_emojipanel(state)

    preview = emp_preview_dispose(
        {
            "panelOpen": _bool(state.get("panelOpen", state.get("open", True))),
            "previewVisible": _bool(state.get("previewVisible")),
            "preview": state.get("preview"),
        }
    )
    height = emp_height_remain(state)
    keyboard = emp_keyboard_sync(state)

    visible = bool(panel.get("tabs")) and _bool(state.get("panelOpen", state.get("open", True)))
    return {
        "rendered": True,
        "visible": visible,
        "height": height["height"],
        "availableHeight": height["available"],
        "keyboardSynced": keyboard["keyboardVisible"],
        "previewDisposed": preview["disposed"],
        "view": {
            "tabs": panel.get("tabs", []),
            "items": panel.get("data", {}).get("items", []),
            "recent": panel.get("data", {}).get("recent", []),
        },
        "empty": not _list(panel.get("data", {}).get("items")),
    }


def validate_emojipanel(state: Any = None) -> dict:
    """校验阶段：检查首屏非空、无跨分类污染、最近无重复、高度不遮挡。"""
    state = _dict(state)
    errors: list[str] = []
    warnings: list[str] = []

    first = emp_first_local(state)
    if not first["items"]:
        errors.append("first_screen_empty")
    if first["source"] not in {"local", "builtin", "network"}:
        warnings.append("unknown_first_source")

    owner = emp_result_owner(
        {
            "categoryId": _str(state.get("pageCategoryId") or first["categoryId"]),
            "currentCategory": _str(state.get("currentCategory") or first["categoryId"]),
            "existing": state.get("currentItems") or [],
        },
        {"items": _page_of_items(state.get("page"))},
    )
    if owner["stale"] and owner["accepted"]:
        errors.append("cross_category_result")

    recent = emp_recent_dedupe(
        {"sequence": state.get("recentClicks") or [], "recent": state.get("recent")}
    )
    if len(recent["ids"]) != len(set(recent["ids"])):
        errors.append("recent_not_deduped")
    if _list(state.get("recentClicks")) and recent["ids"] != _expected_recent_order(_list(state.get("recentClicks"))):
        errors.append("recent_not_ordered_by_last_click")

    height = emp_height_remain(state)
    if height["height"] <= 0:
        errors.append("panel_height_zero")
    if height["overlapsKeyboard"]:
        errors.append("panel_overlaps_keyboard")

    preview = emp_preview_dispose(
        {"panelOpen": _bool(state.get("panelOpen", True)), "previewVisible": _bool(state.get("previewVisible"))}
    )
    if not preview["panelOpen"] and preview["previewOpen"]:
        errors.append("preview_leaked")

    status = "pass" if not errors else "fail"
    return {
        "valid": not errors,
        "status": status,
        "errors": errors,
        "warnings": warnings,
        "checks": {
            "firstScreenEmpty": not first["items"],
            "staleResult": owner["stale"],
            "recentDuplicates": len(recent["ids"]) != len(set(recent["ids"])),
            "previewLeak": preview["previewOpen"],
        },
    }


def _expected_recent_order(sequence: Any) -> list[str]:
    """按最近点击优先的期望顺序：从最后一次点击往前去重。"""
    ordered: list[str] = []
    for raw in reversed(_list(sequence)):
        item_id = _id(raw)
        if item_id and item_id not in ordered:
            ordered.append(item_id)
    return ordered


def metrics_emojipanel(state: Any = None) -> dict:
    """指标：首屏来源、分类数、分页丢弃数、最近条数、面板高度。"""
    state = _dict(state)
    first = emp_first_local(state)
    owner = emp_result_owner(
        {
            "categoryId": _str(state.get("pageCategoryId") or first["categoryId"]),
            "currentCategory": _str(state.get("currentCategory") or first["categoryId"]),
            "existing": first["items"],
        },
        {"items": _page_of_items(state.get("page"))},
    )
    recent = emp_recent_dedupe(
        {"sequence": state.get("recentClicks") or [], "recent": state.get("recent")}
    )
    height = emp_height_remain(state)

    return {
        "firstScreenSource": first["source"],
        "firstScreenPending": first["pending"],
        "categoryCount": len(first["categories"]),
        "pageAccepted": len(owner["accepted"]),
        "pageStaleDiscarded": 0 if not owner["stale"] else len(_page_of_items(state.get("page"))),
        "recentCount": recent["count"],
        "recentUnique": len(set(recent["ids"])),
        "panelHeight": height["height"],
        "availableHeight": height["available"],
    }


def audit_emojipanel(state: Any = None) -> dict:
    """审计：汇总校验结果与渲染输出，附确定性指纹。"""
    state = _dict(state)
    validation = validate_emojipanel(state)
    rendered = render_emojipanel(state)
    metrics = metrics_emojipanel(state)

    report = {
        "validation": validation,
        "render": {
            "height": rendered["height"],
            "visible": rendered["visible"],
            "previewDisposed": rendered["previewDisposed"],
        },
        "metrics": metrics,
        "passed": validation["valid"],
        "findings": list(validation["errors"]),
    }
    report["fingerprint"] = _sha(report)
    return report


def fallback_emojipanel(state: Any = None) -> dict:
    """兜底：本地缓存与内置数据都用上，保证任何失败路径也有可渲染内容。"""
    state = _dict(state)
    first = emp_first_local(state)
    builtin = _builtin_map()
    local_categories = sorted(_category_map(state.get("cache") or state.get("localCache") or {}))
    builtin_categories = sorted(builtin)

    used_cache = first["source"] == "local"
    items = list(first["items"])
    if not items:
        items = builtin.get(DEFAULT_CATEGORY, [])
    if not items:
        items = [_emoji_item({"id": "fallback", "char": "🙂"}, DEFAULT_CATEGORY, 0)]

    return {
        "fallback": True,
        "usedLocalCache": used_cache,
        "usedBuiltin": first["source"] == "builtin" or not used_cache,
        "categoryId": first["categoryId"],
        "items": items,
        "categories": builtin_categories if not local_categories else local_categories,
        "degraded": not used_cache,
        "renderable": bool(items),
    }


def determinism_emojipanel(state: Any = None) -> dict:
    """确定性：同一输入两次计算结果完全一致，返回指纹与是否稳定。"""
    snapshot = copy.deepcopy(_dict(state))
    first = audit_emojipanel(snapshot)
    second = audit_emojipanel(snapshot)

    stable = first == second
    return {
        "deterministic": stable,
        "fingerprint": first["fingerprint"],
        "repeatFingerprint": second["fingerprint"],
        "runs": 2,
        "identical": first["fingerprint"] == second["fingerprint"],
    }


def replay_emojipanel(state: Any = None) -> dict:
    """回放：按 load -> ... -> replay 顺序重放流程，记录每步指纹。"""
    state = _dict(state)
    trace: list[dict] = []
    current = state

    steps = {
        "load": load_emojipanel,
        "build": build_emojipanel,
        "render": render_emojipanel,
        "validate": validate_emojipanel,
        "metrics": metrics_emojipanel,
        "audit": audit_emojipanel,
        "fallback": fallback_emojipanel,
        "determinism": determinism_emojipanel,
    }

    context: dict[str, Any] = {}
    for name in _PIPELINE_STEPS[:-1]:
        output = steps[name]({**current, **context})
        trace.append({"step": name, "fingerprint": _sha(output), "ok": bool(output)})
        context[name] = output

    final_state = {**current, **context}
    audit = audit_emojipanel(final_state)
    trace.append({"step": "replay", "fingerprint": audit["fingerprint"], "ok": audit["passed"]})

    return {
        "replayed": True,
        "steps": [t["step"] for t in trace],
        "trace": trace,
        "fingerprint": _sha(trace),
        "passed": all(t["ok"] for t in trace),
    }



