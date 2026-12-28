from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Any, Generic, Protocol, TypeVar

from app.providers.base import ProviderAttempt, ProviderError, ProviderNotConfiguredError, QuotaExceededError

T = TypeVar("T")

EventCallback = Callable[[str, str, str | None], Awaitable[None]]


class RoutableAdapter(Protocol):
    name: str
    label: str
    model: str
    is_mock: bool
    is_configured: bool


class CapabilityRouter(Generic[T]):
    """Routes a capability call across ordered adapters with Failover or concurrent Race mode."""

    def __init__(self, capability: str, adapters: list[Any]) -> None:
        self.capability = capability
        self.adapters = adapters

    def active_adapters(self, provider_override: str | None = None) -> list[Any]:
        if provider_override:
            matched = [a for a in self.adapters if a.name == provider_override and a.is_configured]
            if not matched:
                raise ProviderNotConfiguredError(
                    f"指定的 {self.capability} 渠道 '{provider_override}' 未启用或未配置 Key",
                    provider_name=provider_override,
                )
            return matched

        configured = [a for a in self.adapters if a.is_configured]
        real = [a for a in configured if not a.is_mock]
        mocks = [a for a in configured if a.is_mock]
        # Always prioritize real configured providers; fall back to mock tail only when needed or all real fail.
        return real + mocks

    async def execute(
        self,
        call_fn: Callable[[Any, int], Awaitable[T]],
        *,
        routing_mode: str = "failover",
        provider_override: str | None = None,
        on_event: EventCallback | None = None,
        race_slots: int = 2,
    ) -> tuple[list[T], list[ProviderAttempt]]:
        candidates = self.active_adapters(provider_override=provider_override)
        if not candidates:
            raise ProviderNotConfiguredError(f"没有可用的 {self.capability} 渠道，请检查 providers.yaml 或 .env")

        if routing_mode == "race" and not provider_override:
            return await self._execute_race(candidates, call_fn, on_event=on_event, race_slots=race_slots)
        return await self._execute_failover(candidates, call_fn, on_event=on_event)

    async def _emit(
        self,
        on_event: EventCallback | None,
        level: str,
        message: str,
        provider_name: str | None = None,
    ) -> None:
        if on_event is not None:
            await on_event(level, message, provider_name)

    async def _execute_failover(
        self,
        candidates: list[Any],
        call_fn: Callable[[Any, int], Awaitable[T]],
        *,
        on_event: EventCallback | None = None,
    ) -> tuple[list[T], list[ProviderAttempt]]:
        attempts: list[ProviderAttempt] = []
        last_exc: Exception | None = None

        for idx, adapter in enumerate(candidates):
            t0 = time.perf_counter()
            try:
                res = await call_fn(adapter, 0)
                latency_ms = int((time.perf_counter() - t0) * 1000)
                if hasattr(res, "latency_ms"):
                    setattr(res, "latency_ms", latency_ms)
                attempts.append(
                    ProviderAttempt(
                        provider_name=adapter.name,
                        model_name=adapter.model,
                        success=True,
                        latency_ms=latency_ms,
                    )
                )
                return [res], attempts
            except QuotaExceededError as exc:
                latency_ms = int((time.perf_counter() - t0) * 1000)
                last_exc = exc
                attempts.append(
                    ProviderAttempt(adapter.name, adapter.model, False, latency_ms, str(exc))
                )
                if idx + 1 < len(candidates):
                    nxt = candidates[idx + 1]
                    await self._emit(
                        on_event,
                        "warning",
                        f"渠道 {adapter.name} 触发额度/限流，自动切换至 {nxt.name} ({exc})",
                        adapter.name,
                    )
                else:
                    await self._emit(
                        on_event,
                        "error",
                        f"渠道 {adapter.name} 额度耗尽且无备用渠道: {exc}",
                        adapter.name,
                    )
            except ProviderError as exc:
                latency_ms = int((time.perf_counter() - t0) * 1000)
                last_exc = exc
                attempts.append(
                    ProviderAttempt(adapter.name, adapter.model, False, latency_ms, str(exc))
                )
                if idx + 1 < len(candidates):
                    nxt = candidates[idx + 1]
                    await self._emit(
                        on_event,
                        "warning",
                        f"渠道 {adapter.name} 调用失败，自动切换至 {nxt.name} ({exc})",
                        adapter.name,
                    )
                else:
                    await self._emit(
                        on_event,
                        "error",
                        f"渠道 {adapter.name} 调用失败且无备用渠道: {exc}",
                        adapter.name,
                    )

        raise last_exc or ProviderError(f"{self.capability} 全部渠道均执行失败")

    async def _execute_race(
        self,
        candidates: list[Any],
        call_fn: Callable[[Any, int], Awaitable[T]],
        *,
        on_event: EventCallback | None = None,
        race_slots: int = 2,
    ) -> tuple[list[T], list[ProviderAttempt]]:
        real = [a for a in candidates if not a.is_mock]
        if len(real) >= race_slots:
            racers: list[tuple[Any, int]] = [(real[i], i) for i in range(race_slots)]
        elif len(real) == 1:
            # 1 real provider: run 2 variants of the same real provider only if no secondary real exists?
            # Prefer running real provider + fallback variant for clean A/B comparison.
            racers = [(real[0], 0), (real[0], 1)]
        else:
            # Only mock configured: race two distinct seeded variants of the mock adapter so A/B UI works.
            mock = candidates[0]
            racers = [(mock, 0), (mock, 1)]

        names = ", ".join(f"{a.name}#v{v + 1}" if len({x.name for x, _ in racers}) == 1 else a.name for a, v in racers)
        await self._emit(on_event, "info", f"并发赛跑启动 ({self.capability}): [{names}]", None)

        async def _run_one(adapter: Any, variant: int) -> tuple[T | None, ProviderAttempt]:
            t0 = time.perf_counter()
            try:
                res = await call_fn(adapter, variant)
                latency_ms = int((time.perf_counter() - t0) * 1000)
                if hasattr(res, "latency_ms"):
                    setattr(res, "latency_ms", latency_ms)
                return res, ProviderAttempt(adapter.name, adapter.model, True, latency_ms)
            except Exception as exc:
                latency_ms = int((time.perf_counter() - t0) * 1000)
                return None, ProviderAttempt(adapter.name, adapter.model, False, latency_ms, str(exc))

        pairs = await asyncio.gather(*(_run_one(a, v) for a, v in racers))
        successes: list[tuple[T, ProviderAttempt]] = []
        attempts: list[ProviderAttempt] = []
        for res, attempt in pairs:
            attempts.append(attempt)
            if res is not None:
                successes.append((res, attempt))

        if not successes:
            # Fallback to sequential failover through remaining candidates (e.g., mock tail).
            remaining = [a for a in candidates if a not in {r[0] for r in racers}]
            if remaining:
                await self._emit(
                    on_event,
                    "warning",
                    f"赛跑渠道全部失败，降级至备用链 {[a.name for a in remaining]}",
                    None,
                )
                return await self._execute_failover(remaining, call_fn, on_event=on_event)
            errors = "; ".join(f"{a.provider_name}: {a.error}" for a in attempts)
            raise ProviderError(f"赛跑模式下所有 {self.capability} 渠道均失败: {errors}")

        successes.sort(key=lambda pair: pair[1].latency_ms)
        summary = " | ".join(
            f"{att.provider_name}({att.latency_ms}ms)" for _, att in successes
        )
        await self._emit(
            on_event,
            "success",
            f"赛跑完成 ({self.capability})，共产出 {len(successes)} 个候选: {summary}",
            successes[0][1].provider_name,
        )
        return [res for res, _ in successes], attempts
