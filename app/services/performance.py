"""Forecast accountability: outcome evaluation and aggregate performance reporting.

Outcomes are computed purely from stored observations and each forecast's own cutoff,
so re-running evaluation always produces the same result. Only the outcome columns of
a forecast are written; the prediction itself is never touched.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Any

import numpy as np
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.container import Container
from app.core.logging import get_logger
from app.core.timeutil import utcnow
from app.forecasting.buckets import BUCKET_NAMES, bucket_for
from app.forecasting.evaluation.metrics import (
    binary_report,
    calibration_bins,
    policy_report,
    tier_report,
)
from app.forecasting.types import HORIZONS
from app.models import (
    Forecast,
    Game,
    IngestionWatermark,
    ModelVersion,
    PriceObservation,
    Recommendation,
    Shop,
)
from app.models.enums import ModelStatus
from app.providers.pricing.base import ProviderError

logger = get_logger(__name__)

MAX_EVALUATION_ROWS = 50_000
# Provider calls one scoring run may spend re-reading history for uncovered series.
MAX_HISTORY_REFRESHES = 50
OUTCOME_COLUMNS = (
    "actual_sale_7d", "actual_sale_30d", "actual_sale_90d", "actual_min_price_30d_minor",
    "actual_max_discount_pct", "actual_min_price_minor", "evaluated_at",
)  # fmt: skip


def json_safe(value: Any) -> Any:
    """Replace NaN/inf and numpy scalars so the value is valid JSON for the database."""
    if isinstance(value, dict):
        return {str(k): json_safe(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [json_safe(v) for v in value]
    if isinstance(value, np.generic):
        value = value.item()
    if isinstance(value, float) and (value != value or value in (float("inf"), float("-inf"))):
        return None
    return value


class PerformanceService:
    def __init__(self, session: AsyncSession, container: Container) -> None:
        self.session = session
        self.container = container

    # --- outcome evaluation ---------------------------------------------------

    async def evaluate_matured(
        self,
        *,
        now: datetime | None = None,
        limit: int = 2000,
        refresh_history: bool = True,
        max_refreshes: int = MAX_HISTORY_REFRESHES,
    ) -> int:
        """Fill outcome fields for forecasts whose horizons have expired.

        A window is only scored once the series' price history is known to be complete
        past its end. Without that, "no discounted observation" would mean "we did not
        look", and every gap in collection would be scored as a missed sale. When
        ``refresh_history`` is set, uncovered series are re-read from the provider first.
        """
        now = now or utcnow()
        shortest = now - timedelta(days=min(HORIZONS))
        forecasts = list(
            await self.session.scalars(
                select(Forecast)
                .where(Forecast.evaluation_complete.is_(False), Forecast.cutoff_at <= shortest)
                .order_by(Forecast.cutoff_at)
                .limit(limit)
            )
        )
        coverage = await self._coverage(forecasts)
        if refresh_history:
            stale = self._uncovered_series(forecasts, coverage, now)
            if stale:
                await self._refresh_history(stale[:max_refreshes])
                coverage = await self._coverage(forecasts)
        updated = 0
        for forecast in forecasts:
            key = (forecast.game_id, forecast.shop_id, forecast.country)
            if await self._evaluate(forecast, now, coverage.get(key)):
                updated += 1
        await self.session.commit()
        return updated

    async def reset_outcomes(self) -> int:
        """Clear every stored outcome so they can be recomputed under the current rules.
        Predictions are untouched; outcomes are a pure function of stored observations."""
        rows = list(await self.session.scalars(select(Forecast)))
        for f in rows:
            for column in OUTCOME_COLUMNS:
                setattr(f, column, None)
            f.evaluation_complete = False
        await self.session.commit()
        return len(rows)

    async def _coverage(
        self, forecasts: list[Forecast]
    ) -> dict[tuple[uuid.UUID, int, str], datetime | None]:
        keys = {(f.game_id, f.shop_id, f.country) for f in forecasts}
        if not keys:
            return {}
        rows = await self.session.scalars(
            select(IngestionWatermark).where(IngestionWatermark.game_id.in_({k[0] for k in keys}))
        )
        found = {(w.game_id, w.shop_id, w.country): w.covered_until for w in rows}
        return {k: found.get(k) for k in keys}

    @staticmethod
    def _uncovered_series(
        forecasts: list[Forecast],
        coverage: dict[tuple[uuid.UUID, int, str], datetime | None],
        now: datetime,
    ) -> list[tuple[uuid.UUID, int, str]]:
        """Series with a closed, unscored window that stored history does not reach."""
        stale: dict[tuple[uuid.UUID, int, str], None] = {}
        for f in forecasts:
            if f.currently_on_sale:
                continue
            key = (f.game_id, f.shop_id, f.country)
            covered = coverage.get(key)
            for horizon in HORIZONS:
                end = f.cutoff_at + timedelta(days=horizon)
                if (
                    end <= now
                    and getattr(f, f"actual_sale_{horizon}d") is None
                    and (covered is None or covered < end)
                ):
                    stale[key] = None
                    break
        return list(stale)

    async def _refresh_history(self, series: list[tuple[uuid.UUID, int, str]]) -> None:
        """Best effort: one failing series never blocks scoring of the rest."""
        from app.services.prices import PriceService

        prices = PriceService(self.session, self.container)
        for game_id, shop_id, country in series:
            game = await self.session.get(Game, game_id)
            shop = await self.session.get(Shop, shop_id)
            if game is None or shop is None:
                continue
            try:
                await prices.ingest_history(game, shop, country)
            except ProviderError as exc:
                await self.session.rollback()
                logger.warning(
                    "history refresh for scoring failed",
                    extra={"code": exc.code, "country": country},
                )

    async def _evaluate(
        self, forecast: Forecast, now: datetime, covered_until: datetime | None
    ) -> bool:
        end = forecast.cutoff_at + timedelta(days=max(HORIZONS))
        rows = (
            await self.session.execute(
                select(
                    PriceObservation.observed_at,
                    PriceObservation.price_minor,
                    PriceObservation.discount_pct,
                )
                .where(
                    PriceObservation.game_id == forecast.game_id,
                    PriceObservation.shop_id == forecast.shop_id,
                    PriceObservation.country == forecast.country,
                    PriceObservation.currency == forecast.currency,
                    PriceObservation.observed_at > forecast.cutoff_at,
                    PriceObservation.observed_at <= end,
                )
                .order_by(PriceObservation.observed_at)
            )
        ).all()
        changed = False
        scored_all = True
        for horizon in HORIZONS:
            column = f"actual_sale_{horizon}d"
            horizon_end = forecast.cutoff_at + timedelta(days=horizon)
            if getattr(forecast, column) is not None:
                continue
            if horizon_end > now:
                scored_all = False
                continue
            # A running sale makes the outcome certain; otherwise the history must be
            # known to be complete past the window, or the window waits.
            if not forecast.currently_on_sale and (
                covered_until is None or covered_until < horizon_end
            ):
                scored_all = False
                continue
            # "Discounted at any point inside the horizon": a sale already running at
            # the cutoff counts, as does any discounted observation inside the window.
            discounted = forecast.currently_on_sale or any(
                r.discount_pct > 0 and r.observed_at <= horizon_end for r in rows
            )
            setattr(forecast, column, bool(discounted))
            changed = True
            if horizon == 30:
                inside = [r.price_minor for r in rows if r.observed_at <= horizon_end]
                if forecast.current_price_minor is not None:
                    inside.append(forecast.current_price_minor)
                forecast.actual_min_price_30d_minor = min(inside) if inside else None
        if end <= now and scored_all and not forecast.evaluation_complete:
            new_sales = [r for r in rows if r.discount_pct > 0]
            forecast.actual_max_discount_pct = (
                max(r.discount_pct for r in new_sales) if new_sales else None
            )
            prices = [r.price_minor for r in rows]
            if forecast.current_price_minor is not None:
                prices.append(forecast.current_price_minor)
            forecast.actual_min_price_minor = min(prices) if prices else None
            forecast.evaluation_complete = True
            changed = True
        if changed:
            forecast.evaluated_at = now
        return changed

    # --- reporting ------------------------------------------------------------

    async def _evaluated(self, model_version: str | None) -> tuple[list[Forecast], int]:
        """Scored forecasts, one per series per day, and how many repeats were dropped.

        A game's page can be forecast several times a day. Those forecasts share almost
        all their information and their outcome, so counting each one would inflate the
        sample and weight busy games over quiet ones. The first forecast of the day is kept.
        """
        stmt = select(Forecast).where(Forecast.actual_sale_7d.is_not(None))
        if model_version:
            stmt = stmt.where(Forecast.model_version == model_version)
        stmt = stmt.order_by(Forecast.cutoff_at).limit(MAX_EVALUATION_ROWS)
        kept: dict[tuple[Any, ...], Forecast] = {}
        repeats = 0
        for f in await self.session.scalars(stmt):
            key = (f.game_id, f.shop_id, f.country, f.cutoff_at.date())
            if key in kept:
                repeats += 1
            else:
                kept[key] = f
        return list(kept.values()), repeats

    @staticmethod
    def _pairs(forecasts: list[Forecast], horizon: int) -> tuple[list[float], list[float]]:
        """(outcome, stated probability) pairs for the sale-probability metrics.

        Forecasts made while a sale was already running are left out: their "chance of a
        discount" is 1.0 by construction and always comes true, which would pad every
        score with free hits. The trained model never sees those rows either.
        """
        y: list[float] = []
        p: list[float] = []
        for f in forecasts:
            if f.currently_on_sale:
                continue
            actual = getattr(f, f"actual_sale_{horizon}d")
            if actual is not None:
                y.append(float(actual))
                p.append(float(getattr(f, f"sale_prob_{horizon}d")))
        return y, p

    async def by_horizon(self, model_version: str | None = None) -> dict[str, Any]:
        forecasts, _ = await self._evaluated(model_version)
        threshold = self.container.policy_config.wait_min_probability
        return json_safe(
            {
                "model_version": model_version,
                "horizons": [
                    {"horizon_days": h, **binary_report(*self._pairs(forecasts, h), threshold)}
                    for h in HORIZONS
                ],
            }
        )

    async def calibration(
        self, horizon: int, model_version: str | None = None, bins: int = 10
    ) -> dict[str, Any]:
        forecasts, _ = await self._evaluated(model_version)
        y, p = self._pairs(forecasts, horizon)
        return json_safe(
            {
                "model_version": model_version,
                "horizon_days": horizon,
                "n": len(y),
                "bins": calibration_bins(y, p, bins) if y else [],
            }
        )

    async def summary(
        self, model_version: str | None = None, *, now: datetime | None = None
    ) -> dict[str, Any]:
        now = now or utcnow()
        everything, all_repeats = await self._evaluated(None)
        forecasts, repeats = (
            await self._evaluated(model_version) if model_version else (everything, all_repeats)
        )

        def count(*conditions: Any) -> Any:
            stmt = select(func.count()).select_from(Forecast).where(*conditions)
            if model_version:
                stmt = stmt.where(Forecast.model_version == model_version)
            return stmt

        total = int(await self.session.scalar(count()) or 0)
        awaiting = int(
            await self.session.scalar(
                count(
                    Forecast.actual_sale_7d.is_(None),
                    Forecast.cutoff_at <= now - timedelta(days=min(HORIZONS)),
                )
            )
            or 0
        )
        on_sale = sum(1 for f in forecasts if f.currently_on_sale)
        versions: dict[tuple[str, str], int] = {}
        for f in everything:
            if not f.currently_on_sale:
                key = (f.model_version, f.method)
                versions[key] = versions.get(key, 0) + 1
        threshold = self.container.policy_config.wait_min_probability
        by_method: dict[str, Any] = {}
        for method in sorted({f.method for f in forecasts}):
            subset = [f for f in forecasts if f.method == method]
            by_method[method] = {
                str(h): binary_report(*self._pairs(subset, h), threshold) for h in HORIZONS
            }

        # Discount-tier accuracy: complete forecasts where a new sale actually happened.
        tiers = [
            f
            for f in forecasts
            if f.evaluation_complete
            and f.actual_max_discount_pct is not None
            and not f.currently_on_sale
        ]
        tier_metrics: dict[str, Any] = {"n": 0}
        if tiers:
            matrix = np.array(
                [[f.discount_class_probs.get(name, 0.0) for name in BUCKET_NAMES] for f in tiers]
            )
            tier_metrics = tier_report(
                [bucket_for(f.actual_max_discount_pct or 0) for f in tiers],
                [float(f.actual_max_discount_pct or 0) for f in tiers],
                matrix,
            )
            covered = [
                f.price_lower_minor <= f.actual_min_price_minor <= f.price_upper_minor
                for f in tiers
                if f.price_lower_minor is not None
                and f.price_upper_minor is not None
                and f.actual_min_price_minor is not None
            ]
            tier_metrics["price_interval_coverage"] = (
                sum(covered) / len(covered) if covered else None
            )

        return json_safe(
            {
                "model_version": model_version,
                "forecasts_total": total,
                "forecasts_evaluated": len(forecasts) - on_sale,
                "scoring": {
                    "scored": len(forecasts) - on_sale,
                    "excluded_on_sale": on_sale,
                    "excluded_repeats": repeats,
                    "awaiting_price_data": awaiting,
                },
                "versions": [
                    {"model_version": v, "method": m, "scored": n}
                    for (v, m), n in sorted(versions.items(), key=lambda item: -item[1])
                ],
                "sale_probability": {
                    str(h): binary_report(*self._pairs(forecasts, h), threshold) for h in HORIZONS
                },
                "by_method": by_method,
                "discount_tier": tier_metrics,
                "recommendation_policy": await self._policy(forecasts),
                "disclaimer": (
                    "Metrics describe past forecasts and do not guarantee future accuracy."
                ),
            }
        )

    async def _policy(self, forecasts: list[Forecast]) -> dict[str, Any]:
        """Realised outcomes of the generic 30-day recommendations."""
        usable = {
            f.id: f
            for f in forecasts
            if f.actual_min_price_30d_minor is not None and f.current_price_minor
        }
        if not usable:
            return {"n": 0}
        ids: list[uuid.UUID] = list(usable)
        recs: list[Recommendation] = []
        for start in range(0, len(ids), 500):
            recs.extend(
                await self.session.scalars(
                    select(Recommendation).where(
                        Recommendation.forecast_id.in_(ids[start : start + 500]),
                        Recommendation.max_wait_days == 30,
                    )
                )
            )
        seen: set[uuid.UUID] = set()
        actions, ratios, confidence, n_sales = [], [], [], []
        for rec in recs:
            if rec.forecast_id in seen:
                continue
            seen.add(rec.forecast_id)
            f = usable[rec.forecast_id]
            assert f.actual_min_price_30d_minor is not None and f.current_price_minor
            actions.append(rec.action)
            ratios.append(f.actual_min_price_30d_minor / f.current_price_minor)
            confidence.append(f.confidence_score)
            n_sales.append((f.feature_snapshot.get("features") or {}).get("n_sales_total") or 0)
        if not actions:
            return {"n": 0}
        return policy_report(actions, ratios, confidence, n_sales, 30)

    async def active_model(self) -> ModelVersion | None:
        stmt = (
            select(ModelVersion)
            .where(ModelVersion.status == ModelStatus.ACTIVE.value)
            .order_by(ModelVersion.activated_at.desc())
        )
        return (await self.session.scalars(stmt)).first()
