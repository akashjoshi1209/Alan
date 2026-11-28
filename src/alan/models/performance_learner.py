"""PerformanceLearner — moving-average performance learning for model routing.

After each model request, records measured latency (and other available
metrics) and updates running moving averages per provider. These measured
values are used in routing decisions and persisted to ``ami_state.json``.

Measured values are initial benchmarks, not permanent guarantees. Moving
averages adapt over time as more observations are collected.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class PerformanceObservation:
    """One observed performance measurement for a provider."""

    provider_id: str
    latency_ms: float  # end-to-end latency for the request
    retry_count: int
    fallback: bool


@dataclass(frozen=True)
class MovingAverage:
    """Running moving average for one metric."""

    count: int = 0
    mean: float = 0.0

    def update(self, value: float) -> "MovingAverage":
        """Return a new MovingAverage with the value incorporated."""
        new_count = self.count + 1
        new_mean = self.mean + (value - self.mean) / new_count
        return MovingAverage(count=new_count, mean=new_mean)


@dataclass
class PerformanceLearner:
    """Tracks per-provider performance moving averages.

    Not thread-safe by design: updates happen on the orchestrator's call
    thread, which is single-threaded per request.
    """

    def __init__(self) -> None:
        # provider_id -> metric_name -> MovingAverage
        self._averages: dict[str, dict[str, MovingAverage]] = {}

    # ------------------------------------------------------------------ observations

    def observe(self, observation: PerformanceObservation) -> None:
        """Record one performance observation and update moving averages."""
        provider_averages = self._averages.setdefault(
            observation.provider_id, {}
        )
        # Latency moving average
        lat_avg = provider_averages.get("latency_ms", MovingAverage())
        provider_averages["latency_ms"] = lat_avg.update(
            observation.latency_ms
        )
        # Retry rate (as a fraction: 0.0 = never retries, 1.0 = always retries)
        retry_value = 1.0 if observation.retry_count > 0 else 0.0
        retry_avg = provider_averages.get("retry_rate", MovingAverage())
        provider_averages["retry_rate"] = retry_avg.update(retry_value)
        # Fallback rate
        fallback_value = 1.0 if observation.fallback else 0.0
        fallback_avg = provider_averages.get("fallback_rate", MovingAverage())
        provider_averages["fallback_rate"] = fallback_avg.update(fallback_value)

    # ------------------------------------------------------------------ queries

    def get_latency_ms(self, provider_id: str) -> float | None:
        """Return the moving-average latency for a provider, or None."""
        avgs = self._averages.get(provider_id)
        if avgs is None:
            return None
        lat = avgs.get("latency_ms")
        return lat.mean if lat and lat.count > 0 else None

    def get_retry_rate(self, provider_id: str) -> float | None:
        """Return the moving-average retry rate for a provider, or None."""
        avgs = self._averages.get(provider_id)
        if avgs is None:
            return None
        rt = avgs.get("retry_rate")
        return rt.mean if rt and rt.count > 0 else None

    def get_fallback_rate(self, provider_id: str) -> float | None:
        """Return the moving-average fallback rate for a provider, or None."""
        avgs = self._averages.get(provider_id)
        if avgs is None:
            return None
        fr = avgs.get("fallback_rate")
        return fr.mean if fr and fr.count > 0 else None

    def get_all(self, provider_id: str) -> dict[str, float | None]:
        """Return all measured metrics for a provider."""
        return {
            "latency_ms": self.get_latency_ms(provider_id),
            "retry_rate": self.get_retry_rate(provider_id),
            "fallback_rate": self.get_fallback_rate(provider_id),
        }

    # ------------------------------------------------------------------ persistence

    def to_dict(self) -> dict[str, dict[str, float]]:
        """Serialize to a dict suitable for ``ami_state.performance``.

        Only providers with at least one observation are included.
        """
        result: dict[str, dict[str, float]] = {}
        for provider_id, avgs in self._averages.items():
            entry: dict[str, float] = {}
            for metric_name, avg in avgs.items():
                if avg.count > 0:
                    entry[metric_name] = round(avg.mean, 4)
            if entry:
                result[provider_id] = entry
        return result

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PerformanceLearner":
        """Deserialize from ``ami_state.performance`` dict."""
        learner = cls()
        if not isinstance(data, dict):
            return learner
        for provider_id, metrics in data.items():
            if not isinstance(metrics, dict):
                continue
            provider_averages: dict[str, MovingAverage] = {}
            for metric_name, mean_value in metrics.items():
                if not isinstance(mean_value, (int, float)):
                    continue
                # Reconstruct a MovingAverage with count=1 (we only store the mean;
                # count is approximate but sufficient for continued averaging).
                provider_averages[metric_name] = MovingAverage(
                    count=1, mean=float(mean_value)
                )
            if provider_averages:
                learner._averages[provider_id] = provider_averages
        return learner
