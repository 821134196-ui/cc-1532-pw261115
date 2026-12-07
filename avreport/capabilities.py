"""探针能力登记。

每个探针版本对应一份不可变的 ``CapabilityProfile``，声明三件决定报表口径的事：

1. ``checks``：检查范围（规范 check_id -> 该版本使用的原始检查名别名）；
2. ``timeout``：超时语义（``connect_only`` 仅约束 TCP 建连，还是 ``deadline``
   覆盖 DNS/建连/TLS/请求/读响应的整体截止时间）；
3. ``adapter``：原始结果词表 -> 规范结果/故障类别的解释器。

报表的可比性本质上就是比较这些合同字段是否一致。注册中心同时内置 v1/v2 两代
画像，并允许通过事件/HTTP API 登记自定义画像（adapter 必须是已注册解释器）。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from . import model


class CapabilityError(ValueError):
    """能力登记/画像校验失败。"""


@dataclass(frozen=True)
class CheckSpec:
    check_id: str
    label: str
    target: str
    kind: str  # "http" | "tcp"
    raw_names: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "check_id": self.check_id,
            "label": self.label,
            "target": self.target,
            "kind": self.kind,
            "raw_names": list(self.raw_names),
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "CheckSpec":
        return cls(
            check_id=str(d["check_id"]),
            label=str(d.get("label", d["check_id"])),
            target=str(d.get("target", "")),
            kind=str(d.get("kind", "http")),
            raw_names=tuple(str(x) for x in d.get("raw_names", ())),
        )


@dataclass(frozen=True)
class TimeoutSpec:
    mode: str  # "connect_only" | "deadline"
    timeout_ms: int
    covers: tuple[str, ...]
    semantics_id: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "timeout_ms": self.timeout_ms,
            "covers": list(self.covers),
            "semantics_id": self.semantics_id,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "TimeoutSpec":
        mode = str(d.get("mode", "deadline"))
        timeout_ms = int(d["timeout_ms"])
        sid = str(d.get("semantics_id") or f"{mode}-{timeout_ms}ms")
        return cls(
            mode=mode,
            timeout_ms=timeout_ms,
            covers=tuple(str(x) for x in d.get("covers", ())),
            semantics_id=sid,
        )


@dataclass(frozen=True)
class CapabilityProfile:
    version: str
    generation: int
    display_name: str
    adapter: str  # normalize.ADAPTERS 的键
    timeout: TimeoutSpec
    checks: dict[str, CheckSpec] = field(default_factory=dict)
    sample_interval_s: int = model.DEFAULT_SAMPLE_INTERVAL_S
    notes: str = ""

    # ---- 派生视图 ----
    def scope_ids(self) -> list[str]:
        """声明的检查范围（有序）。"""
        return list(self.checks.keys())

    def map_check(self, raw_name: str | None) -> str | None:
        """把该版本的原始检查名归一到规范 check_id；无法识别返回 None。"""
        if raw_name is None:
            return None
        key = str(raw_name).strip().lower()
        for cid, spec in self.checks.items():
            candidates = [cid.lower()] + [n.lower() for n in spec.raw_names]
            if key in candidates:
                return cid
        return None

    def contract_fragment(self) -> str:
        """合同签名片段：版本 + 范围 + 超时语义。"""
        scope = ",".join(self.scope_ids())
        return f"{self.version}[{scope}|{self.timeout.semantics_id}|adapter={self.adapter}]"

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "generation": self.generation,
            "display_name": self.display_name,
            "adapter": self.adapter,
            "sample_interval_s": self.sample_interval_s,
            "notes": self.notes,
            "timeout": self.timeout.to_dict(),
            "checks": [c.to_dict() for c in self.checks.values()],
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "CapabilityProfile":
        checks = {}
        for cd in d.get("checks", []):
            spec = CheckSpec.from_dict(cd)
            checks[spec.check_id] = spec
        return cls(
            version=str(d["version"]),
            generation=int(d.get("generation", 1)),
            display_name=str(d.get("display_name", d["version"])),
            adapter=str(d.get("adapter", "v2_rich")),
            timeout=TimeoutSpec.from_dict(d["timeout"]),
            checks=checks,
            sample_interval_s=int(d.get("sample_interval_s", model.DEFAULT_SAMPLE_INTERVAL_S)),
            notes=str(d.get("notes", "")),
        )


VERSION_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
KNOWN_ADAPTERS = ("v1_up_down", "v2_rich")


def build_builtin_profiles() -> dict[str, CapabilityProfile]:
    """内置两代探针能力画像（场景与服务的默认合同）。"""
    v1 = CapabilityProfile(
        version="probe-v1",
        generation=1,
        display_name="旧探针 v1：单检查 + 建连超时",
        adapter="v1_up_down",
        timeout=TimeoutSpec(
            mode="connect_only",
            timeout_ms=1500,
            covers=("tcp_connect",),
            semantics_id="v1-connect-timeout-1500ms",
        ),
        checks={
            "api.health": CheckSpec(
                check_id="api.health",
                label="API 浅健康检查 GET /health（进程存活）",
                target="http://api.internal/health",
                kind="http",
                raw_names=("health", "api_health", "api.health"),
            ),
        },
        sample_interval_s=60,
        notes=(
            "超时阈值只约束 TCP 三次握手；建连成功后等待响应没有截止时间，"
            "因此慢响应（如 2.6s）仍记 UP。检查范围只有 api.health，"
            "不覆盖 /ready、门户与数据库。"
        ),
    )
    v2 = CapabilityProfile(
        version="probe-v2",
        generation=2,
        display_name="新探针 v2：四检查深覆盖 + 整体截止超时",
        adapter="v2_rich",
        timeout=TimeoutSpec(
            mode="deadline",
            timeout_ms=2000,
            covers=("dns", "tcp_connect", "tls", "http_request", "response_read"),
            semantics_id="v2-deadline-2000ms",
        ),
        checks={
            "api.health": CheckSpec(
                check_id="api.health",
                label="API 浅健康检查 GET /health",
                target="http://api.internal/health",
                kind="http",
                raw_names=("api_health", "health", "api.health"),
            ),
            "api.ready": CheckSpec(
                check_id="api.ready",
                label="API 就绪检查 GET /ready（含 DB/缓存依赖）",
                target="http://api.internal/ready",
                kind="http",
                raw_names=("api_ready", "ready", "api.ready"),
            ),
            "web.home": CheckSpec(
                check_id="web.home",
                label="门户首页 GET /",
                target="http://web.internal/",
                kind="http",
                raw_names=("web_home", "home", "web.home", "web"),
            ),
            "db.tcp": CheckSpec(
                check_id="db.tcp",
                label="数据库 TCP 连通性 postgres.internal:5432",
                target="tcp://postgres.internal:5432",
                kind="tcp",
                raw_names=("db_tcp", "db", "db.tcp", "postgres"),
            ),
        },
        sample_interval_s=60,
        notes=(
            "超时为覆盖 DNS 到响应读取全过程的整体截止时间（2000ms），"
            "慢响应会记 read_timeout；检查范围扩展为 api.health/api.ready/"
            "web.home/db.tcp 四项。"
        ),
    )
    return {v1.version: v1, v2.version: v2}


class CapabilityRegistry:
    """能力登记中心：版本 -> 画像，支持运行时注册与校验。"""

    def __init__(self, profiles: dict[str, CapabilityProfile] | None = None) -> None:
        self._profiles: dict[str, CapabilityProfile] = {}
        for p in build_builtin_profiles().values():
            self._profiles[p.version] = p
        if profiles:
            for p in profiles.values():
                self.register(p)

    def register(self, profile: CapabilityProfile, *, source: str = "register") -> None:
        self.validate(profile)
        self._profiles[profile.version] = profile

    def register_dict(self, data: dict[str, Any], *, source: str = "register") -> CapabilityProfile:
        profile = CapabilityProfile.from_dict(data)
        self.register(profile, source=source)
        return profile

    @staticmethod
    def validate(p: CapabilityProfile) -> None:
        if not VERSION_RE.match(p.version):
            raise CapabilityError(f"非法探针版本号: {p.version!r}")
        if p.adapter not in KNOWN_ADAPTERS:
            raise CapabilityError(
                f"版本 {p.version}: 未知结果解释器 adapter={p.adapter!r}，"
                f"支持 {KNOWN_ADAPTERS}"
            )
        if p.generation < 1:
            raise CapabilityError(f"版本 {p.version}: generation 必须 >= 1")
        if p.timeout.timeout_ms <= 0:
            raise CapabilityError(f"版本 {p.version}: timeout_ms 必须为正数")
        if p.timeout.mode not in ("connect_only", "deadline"):
            raise CapabilityError(f"版本 {p.version}: 未知超时模式 {p.timeout.mode!r}")
        if not p.checks:
            raise CapabilityError(f"版本 {p.version}: 至少登记一个检查")
        alias_owner: dict[str, str] = {}
        for cid, spec in p.checks.items():
            if spec.check_id != cid:
                raise CapabilityError(f"版本 {p.version}: checks 键与 check_id 不一致: {cid}")
            names = [cid.lower()] + [n.lower() for n in spec.raw_names]
            for name in names:
                if name in alias_owner and alias_owner[name] != cid:
                    raise CapabilityError(
                        f"版本 {p.version}: 原始检查名 {name!r} 同时映射到 "
                        f"{alias_owner[name]} 与 {cid}"
                    )
                alias_owner[name] = cid

    def get(self, version: str | None) -> CapabilityProfile | None:
        if version is None:
            return None
        return self._profiles.get(str(version))

    def require(self, version: str) -> CapabilityProfile:
        p = self.get(version)
        if p is None:
            raise CapabilityError(f"未登记的探针版本: {version!r}")
        return p

    def versions(self) -> list[str]:
        return sorted(self._profiles, key=lambda v: (self._profiles[v].generation, v))

    def all(self) -> list[CapabilityProfile]:
        return [self._profiles[v] for v in self.versions()]

    def to_list(self) -> list[dict[str, Any]]:
        return [p.to_dict() for p in self.all()]
