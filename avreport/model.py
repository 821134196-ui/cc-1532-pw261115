"""时间工具与领域常量。

所有时间内部统一使用 timezone-aware UTC datetime；落盘/输出使用 ISO-8601（Z 结尾）。
统计窗口按固定长度对齐到 UTC 整点网格（默认 300 秒，整除一天，因此 W00 恒为 00:00 起）。
"""
from __future__ import annotations

from datetime import datetime, timezone, timedelta

# ---- 统计与归一默认参数 ----
DEFAULT_WINDOW_SECONDS = 300
DEFAULT_DEDUP_TOLERANCE_S = 30.0
DEFAULT_SAMPLE_INTERVAL_S = 60

# 调和目标：v2 的整体截止超时语义
HARMONIZE_SEMANTICS_ID = "v2-deadline-2000ms"
HARMONIZE_DEADLINE_MS = 2000

# ---- 规范结果 ----
OUTCOME_OK = "ok"
OUTCOME_FAIL = "fail"

# ---- 规范故障类别 ----
FC_TIMEOUT_CONNECT = "timeout_connect"      # TCP 建连超时
FC_TIMEOUT_READ = "timeout_read"           # 已建连，等待响应/读超时
FC_TIMEOUT_DEADLINE = "timeout_deadline"    # 按整体截止语义重判的超时
FC_CONN_REFUSED = "conn_refused"
FC_DNS_ERROR = "dns_error"
FC_HTTP_5XX = "http_5xx"
FC_HTTP_4XX = "http_4xx"
FC_UNKNOWN = "unknown"

FAILURE_CLASS_LABELS = {
    FC_TIMEOUT_CONNECT: "建连超时",
    FC_TIMEOUT_READ: "响应超时(读)",
    FC_TIMEOUT_DEADLINE: "整体截止超时(调和重判)",
    FC_CONN_REFUSED: "连接被拒",
    FC_DNS_ERROR: "DNS 解析失败",
    FC_HTTP_5XX: "HTTP 5xx",
    FC_HTTP_4XX: "HTTP 4xx",
    FC_UNKNOWN: "未知故障",
}

# ---- 可比性结论码 ----
CMP_DIRECT = "directly_comparable"          # 合同签名相同，可直接横向比较
CMP_PARTIAL = "partial_common_basis"        # 仅共享某一测量口径，公共口径可比较
CMP_HARMONIZED = "harmonized_required"      # 原生口径不可比，需调和后仅公共检查可比
CMP_NONE = "not_comparable"                 # 无法建立可比口径

CMP_LABELS = {
    CMP_DIRECT: "可直接横向比较",
    CMP_PARTIAL: "仅公共口径可比较",
    CMP_HARMONIZED: "需调和后比较(仅公共检查)",
    CMP_NONE: "不可比较",
}


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def parse_ts(value: str | datetime | None) -> datetime:
    """解析 ISO-8601 时间；裸时间按 UTC 处理。"""
    if value is None:
        raise ValueError("时间戳为空")
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip()
        if text.endswith("Z") or text.endswith("z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def to_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def format_hm(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%H:%M")


def format_hms(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%H:%M:%S")


def floor_window(ts: datetime, window_seconds: int) -> datetime:
    """向下对齐到窗口网格。"""
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    delta = ts - epoch
    seconds = int(delta.total_seconds())
    aligned = seconds - (seconds % window_seconds)
    return epoch + timedelta(seconds=aligned)


def window_label(index: int) -> str:
    return f"W{index:02d}"


def pct(ok: int, total: int) -> float | None:
    if total <= 0:
        return None
    return round(ok / total * 100.0, 2)


def display_width(text: str) -> int:
    """按终端显示宽度计长（中日韩全角字符算 2）。"""
    import unicodedata

    width = 0
    for ch in str(text):
        if unicodedata.east_asian_width(ch) in ("F", "W"):
            width += 2
        elif unicodedata.combining(ch):
            width += 0
        else:
            width += 1
    return width


def pad(text: str, width: int, align: str = "left") -> str:
    """按显示宽度补齐到 width。"""
    text = str(text)
    gap = width - display_width(text)
    if gap <= 0:
        return text
    if align == "right":
        return " " * gap + text
    if align == "center":
        left = gap // 2
        return " " * left + text + " " * (gap - left)
    return text + " " * gap


def bar(ratio: float | None, width: int = 12) -> str:
    """纯文本可用性条。"""
    if ratio is None:
        return " " * width
    filled = int(round(ratio / 100.0 * width))
    return "█" * filled + "░" * (width - filled)
