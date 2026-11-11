"""Watchlist CRUD and the portfolio-style summary. Every query is scoped to the owner."""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.container import Container
from app.core.errors import ConflictError, NotFoundError, UpstreamUnavailable, ValidationFailed
from app.core.logging import get_logger
from app.core.money import normalize_country, normalize_currency
from app.core.timeutil import utcnow
from app.forecasting.policy import probability_within
from app.models import Forecast, Game, Recommendation, RegionalGamePrice, User, WatchlistEntry
from app.models.enums import Channel
from app.providers.pricing.base import (
    ProviderError,
    ProviderGame,
    ProviderGameInfo,
    ProviderRateLimited,
    ProviderUnavailable,
)
from app.providers.steam import SteamProfileNotFound, SteamUnavailable
from app.repositories import forecasts as forecasts_repo
from app.repositories import games as games_repo
from app.repositories import prices as prices_repo
from app.services.catalog import CatalogService, provider_errors
from app.services.prices import PriceService

logger = get_logger(__name__)

SUMMARY_HORIZONS = (7, 30, 90)
LIKELY_SALE_PROBABILITY = 0.6
_UNSET: Any = object()

# Wishlist import: provider lookups in flight at once, and how long everyone pauses
# after a rate limit when the provider does not say (grows with each repeat).
IMPORT_LOOKUP_CONCURRENCY = 3
IMPORT_RATE_LIMIT_PAUSE_SECONDS = 5.0


class _LookupPacer:
    """One pause shared by every concurrent lookup of an import. When any lookup is
    rate limited, all of them wait it out, instead of each retrying into the limit."""

    def __init__(self, deadline: float) -> None:
        self.deadline = deadline
        self._resume_at = 0.0
        self._pauses = 0

    def rate_limited(self, retry_after: float | None) -> None:
        self._pauses += 1
        pause = retry_after or IMPORT_RATE_LIMIT_PAUSE_SECONDS * self._pauses
        self._resume_at = max(self._resume_at, time.monotonic() + pause)

    async def ready(self) -> bool:
        """Wait out any pause. False when the pause or the budget runs past the deadline."""
        delay = self._resume_at - time.monotonic()
        if delay > 0:
            if time.monotonic() + delay >= self.deadline:
                return False
            await asyncio.sleep(delay)
        return time.monotonic() < self.deadline


@dataclass
class EntryView:
    entry: WatchlistEntry
    game: Game
    price: RegionalGamePrice | None = None
    forecast: Forecast | None = None
    recommendation: Recommendation | None = None


@dataclass
class CurrencySummary:
    currency: str
    games_priced: int = 0
    current_total_minor: int = 0
    historical_low_total_minor: int = 0
    games_with_historical_low: int = 0
    expected_total_minor: dict[int, int] = field(default_factory=dict)
    games_with_forecast: int = 0


def _channels(values: list[str] | None) -> list[str]:
    if values is None:
        return [Channel.WEB_PUSH.value, Channel.EMAIL.value]
    try:
        return sorted({Channel(v).value for v in values})
    except ValueError as exc:
        raise ValidationFailed("Unknown notification channel.") from exc


class WatchlistService:
    def __init__(self, session: AsyncSession, container: Container) -> None:
        self.session = session
        self.container = container

    async def _owned(self, user: User, entry_id: uuid.UUID) -> WatchlistEntry:
        entry = await self.session.get(WatchlistEntry, entry_id)
        # Same response whether the entry is missing or owned by someone else.
        if entry is None or entry.user_id != user.id:
            raise NotFoundError("Watchlist entry not found.")
        return entry

    async def _view(self, entries: list[WatchlistEntry], shop_id: int) -> list[EntryView]:
        if not entries:
            return []
        games = {
            g.id: g
            for g in await self.session.scalars(
                select(Game).where(Game.id.in_({e.game_id for e in entries}))
            )
        }
        keys = [(e.game_id, e.country) for e in entries]
        prices = await prices_repo.regional_prices_for(self.session, keys, shop_id)
        forecasts = await forecasts_repo.latest_forecasts_for(self.session, keys, shop_id)
        views: list[EntryView] = []
        for entry in entries:
            key = (entry.game_id, entry.country)
            forecast = forecasts.get(key)
            recommendation = None
            if forecast is not None:
                recommendation = await forecasts_repo.find_recommendation(
                    self.session,
                    forecast.id,
                    entry.max_wait_days or self.container.policy_config.default_max_wait_days,
                    entry.id,
                )
            views.append(
                EntryView(entry, games[entry.game_id], prices.get(key), forecast, recommendation)
            )
        return views

    async def list_entries(self, user: User) -> list[EntryView]:
        shop = await CatalogService(self.session, self.container).steam_shop()
        entries = list(
            await self.session.scalars(
                select(WatchlistEntry)
                .where(WatchlistEntry.user_id == user.id)
                .order_by(WatchlistEntry.created_at.desc())
            )
        )
        return await self._view(entries, shop.id)

    async def get(self, user: User, entry_id: uuid.UUID) -> EntryView:
        shop = await CatalogService(self.session, self.container).steam_shop()
        return (await self._view([await self._owned(user, entry_id)], shop.id))[0]

    async def create(
        self,
        user: User,
        *,
        game_id: uuid.UUID,
        country: str | None,
        currency: str | None,
        target_price_minor: int | None,
        min_discount_pct: int | None,
        max_wait_days: int | None,
        historical_low_only: bool,
        notify_on_buy: bool,
        channels: list[str] | None,
    ) -> EntryView:
        catalog = CatalogService(self.session, self.container)
        game = await catalog.get(game_id)
        shop = await catalog.steam_shop()
        try:
            region = normalize_country(country or user.default_country)
            requested_currency = normalize_currency(currency) if currency else None
        except ValueError as exc:
            raise ValidationFailed(str(exc)) from exc
        # Learn the region's real currency so a target price is never compared across
        # currencies. Best effort: the entry is still created during a provider outage.
        regional = None
        try:
            regional = await PriceService(self.session, self.container).get_current(
                game, shop, region
            )
        except ProviderError as exc:
            logger.warning(
                "price unavailable while adding watchlist entry", extra={"code": exc.code}
            )
        if regional is not None and requested_currency not in (None, regional.currency):
            raise ValidationFailed(
                f"Prices for {region} are quoted in {regional.currency}; the target price "
                f"cannot be given in {requested_currency}.",
                details={"expected_currency": regional.currency},
            )
        entry = WatchlistEntry(
            user_id=user.id,
            game_id=game.id,
            country=region,
            currency=(regional.currency if regional else None)
            or requested_currency
            or user.default_currency,
            target_price_minor=target_price_minor,
            min_discount_pct=min_discount_pct,
            max_wait_days=max_wait_days,
            historical_low_only=historical_low_only,
            notify_on_buy=notify_on_buy,
            channels=_channels(channels),
        )
        self.session.add(entry)
        try:
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise ConflictError("This game is already on your watchlist.") from exc
        self.container.tasks.enqueue("prices.process_series", str(game.id), region)
        return (await self._view([entry], shop.id))[0]

    async def import_steam_wishlist(self, user: User, reference: str) -> dict[str, Any]:
        """Add the games on a public Steam wishlist to the user's watchlist.

        Games already watched are left alone, so importing twice is harmless. Prices,
        forecasts and alerts for the new entries are filled in by the background job.
        """
        steam = self.container.steam
        try:
            steam_id = await steam.resolve_steam_id(reference)
            app_ids = await steam.get_wishlist_app_ids(steam_id)
        except SteamProfileNotFound as exc:
            raise ValidationFailed(
                "No Steam profile was found for that. Paste your profile link, for "
                "example https://steamcommunity.com/id/yourname, or your 17-digit Steam ID."
            ) from exc
        except SteamUnavailable as exc:
            raise UpstreamUnavailable(
                "Steam is not responding right now. Try again shortly."
            ) from exc
        if not app_ids:
            raise ValidationFailed(
                "Steam returned no games for that wishlist. It is either empty or private: "
                "in Steam, open Edit Profile, then Privacy Settings, and set Game details "
                "to Public."
            )

        limit = self.container.settings.wishlist_import_max
        selected = list(dict.fromkeys(app_ids))[:limit]
        known: dict[int, Game] = {
            g.steam_app_id: g
            for g in await self.session.scalars(select(Game).where(Game.steam_app_id.in_(selected)))
            if g.steam_app_id is not None
        }

        provider = self.container.price_provider
        gate = asyncio.Semaphore(IMPORT_LOOKUP_CONCURRENCY)
        pacer = _LookupPacer(
            time.monotonic() + self.container.settings.wishlist_import_budget_seconds
        )

        async def resolve(
            app_id: int,
        ) -> tuple[int, ProviderGame | None, ProviderGameInfo | None, str | None]:
            """The lookup, plus why it has no game: "failed" or "postponed"."""
            async with gate:
                while await pacer.ready():
                    try:
                        found = await provider.lookup_game(steam_app_id=app_id)
                    except ProviderRateLimited as exc:
                        pacer.rate_limited(exc.retry_after)
                        continue
                    except ProviderError:
                        return app_id, None, None, "failed"
                    info = None
                    if found is not None:
                        # Details are optional here: the background job fills them in.
                        try:
                            info = await provider.get_game_info(found.provider_id)
                        except ProviderRateLimited as exc:
                            pacer.rate_limited(exc.retry_after)
                        except ProviderError:
                            pass
                    return app_id, found, info, None
                return app_id, None, None, "postponed"

        resolved = await asyncio.gather(*(resolve(a) for a in selected if a not in known))
        not_found = failed = postponed = 0
        for app_id, found, info, problem in resolved:
            if found is None:
                failed += int(problem == "failed")
                postponed += int(problem == "postponed")
                not_found += int(problem is None)
                continue
            (game,) = await games_repo.upsert_provider_games(self.session, [found])
            if info is not None:
                await games_repo.apply_info(self.session, game, info)
            if game.steam_app_id is None:
                game.steam_app_id = app_id
            known[app_id] = game
        await self.session.commit()

        shop = await CatalogService(self.session, self.container).steam_shop()
        watched = set(
            await self.session.scalars(
                select(WatchlistEntry.game_id).where(WatchlistEntry.user_id == user.id)
            )
        )
        prices = await prices_repo.regional_prices_for(
            self.session, [(g.id, user.default_country) for g in known.values()], shop.id
        )
        added: list[Game] = []
        already = 0
        for app_id in selected:
            candidate = known.get(app_id)
            if candidate is None:
                continue
            if candidate.id in watched:
                already += 1
                continue
            regional = prices.get((candidate.id, user.default_country))
            self.session.add(
                WatchlistEntry(
                    user_id=user.id,
                    game_id=candidate.id,
                    country=user.default_country,
                    currency=regional.currency if regional else user.default_currency,
                    channels=_channels(None),
                )
            )
            watched.add(candidate.id)
            added.append(candidate)
        await self.session.commit()
        if added:
            try:
                await PriceService(self.session, self.container).refresh_current(
                    added, shop, user.default_country
                )
            except ProviderError as exc:
                logger.warning("prices unavailable after import", extra={"code": exc.code})
        for game in added:
            self.container.tasks.enqueue(
                "prices.process_series", str(game.id), user.default_country
            )
        return {
            "steam_id": steam_id,
            "on_wishlist": len(app_ids),
            "added": len(added),
            "added_titles": [g.title for g in added[:20]],
            "already_watching": already,
            "not_found": not_found,
            "failed": failed,
            "postponed": postponed,
            "skipped_over_limit": max(0, len(dict.fromkeys(app_ids)) - limit),
        }

    async def refresh_prices(self, user: User) -> dict[str, Any]:
        """Re-read current prices for everything the user watches, straight from the
        provider (one batched call per region). Games whose price changed are queued
        for a new forecast and an alert check."""
        entries = list(
            await self.session.scalars(
                select(WatchlistEntry).where(
                    WatchlistEntry.user_id == user.id, WatchlistEntry.is_active.is_(True)
                )
            )
        )
        shop = await CatalogService(self.session, self.container).steam_shop()
        prices = PriceService(self.session, self.container)
        by_country: dict[str, list[uuid.UUID]] = {}
        for entry in entries:
            by_country.setdefault(entry.country, []).append(entry.game_id)
        checked = recent = changed = 0
        failed: list[str] = []
        for country, game_ids in by_country.items():
            games = list(await self.session.scalars(select(Game).where(Game.id.in_(game_ids))))
            try:
                result = await prices.refresh_on_request(games, shop, country)
            except ProviderError as exc:
                logger.warning("watchlist refresh failed", extra={"code": exc.code})
                failed.append(country)
                continue
            checked += result["checked"]
            recent += result["recent"]
            changed += len(result["changed"])
            for game_id in result["changed"]:
                self.container.tasks.enqueue("prices.process_series", str(game_id), country)
        if failed and len(failed) == len(by_country):
            async with provider_errors():
                raise ProviderUnavailable("watchlist refresh failed")
        return {
            "entries": len(entries),
            "checked": checked,
            "recently_checked": recent,
            "changed": changed,
            "failed_regions": failed,
            "checked_at": utcnow(),
        }

    async def update(self, user: User, entry_id: uuid.UUID, changes: dict[str, Any]) -> EntryView:
        entry = await self._owned(user, entry_id)
        if "channels" in changes:
            changes["channels"] = _channels(changes["channels"])
        if changes.get("currency") is not None:
            try:
                wanted = normalize_currency(changes.pop("currency"))
            except ValueError as exc:
                raise ValidationFailed(str(exc)) from exc
            if wanted != entry.currency:
                raise ValidationFailed(
                    f"This entry's prices are quoted in {entry.currency}.",
                    details={"expected_currency": entry.currency},
                )
        changes.pop("currency", None)
        for name, value in changes.items():
            setattr(entry, name, value)
        await self.session.commit()
        return await self.get(user, entry_id)

    async def delete(self, user: User, entry_id: uuid.UUID) -> None:
        await self.session.delete(await self._owned(user, entry_id))
        await self.session.commit()

    async def summary(self, user: User) -> dict[str, Any]:
        """Totals are grouped per currency and never summed across currencies. Values
        derived from forecasts are estimates and are labelled as such by the API."""
        views = [v for v in await self.list_entries(user) if v.entry.is_active]
        by_currency: dict[str, CurrencySummary] = {}
        counts = {"BUY": 0, "WAIT": 0, "NEUTRAL": 0, "UNAVAILABLE": 0}
        likely: list[dict[str, Any]] = []
        for view in views:
            action = view.recommendation.action if view.recommendation else "UNAVAILABLE"
            counts[action] += 1
            price, forecast = view.price, view.forecast
            if price is None:
                continue
            bucket = by_currency.setdefault(price.currency, CurrencySummary(price.currency))
            bucket.games_priced += 1
            bucket.current_total_minor += price.price_minor
            if price.historical_low_minor is not None:
                bucket.games_with_historical_low += 1
                bucket.historical_low_total_minor += price.historical_low_minor
            else:
                bucket.historical_low_total_minor += price.price_minor
            usable = (
                forecast is not None
                and forecast.currency == price.currency
                and forecast.regular_price_minor is not None
            )
            if usable:
                assert forecast is not None and forecast.regular_price_minor is not None
                bucket.games_with_forecast += 1
                probs = {
                    7: forecast.new_sale_prob_7d,
                    30: forecast.new_sale_prob_30d,
                    90: forecast.new_sale_prob_90d,
                }
                sale_price = round(
                    forecast.regular_price_minor * (1 - forecast.expected_discount_pct / 100)
                )
                # While a sale is running the buyer can simply take today's price.
                no_sale = price.price_minor
                for horizon in SUMMARY_HORIZONS:
                    p = probability_within(probs, horizon)
                    expected = round(p * min(sale_price, no_sale) + (1 - p) * no_sale)
                    bucket.expected_total_minor[horizon] = (
                        bucket.expected_total_minor.get(horizon, 0) + expected
                    )
                if not forecast.currently_on_sale and probs[30] >= LIKELY_SALE_PROBABILITY:
                    likely.append(
                        {
                            "entry_id": view.entry.id,
                            "game_id": view.game.id,
                            "title": view.game.title,
                            "sale_probability_30d": probs[30],
                            "window_start": forecast.window_start,
                            "window_end": forecast.window_end,
                        }
                    )
            else:
                for horizon in SUMMARY_HORIZONS:
                    bucket.expected_total_minor[horizon] = (
                        bucket.expected_total_minor.get(horizon, 0) + price.price_minor
                    )
        likely.sort(key=lambda item: item["sale_probability_30d"], reverse=True)
        return {
            "entries": len(views),
            "totals": list(by_currency.values()),
            "recommendation_counts": counts,
            "likely_on_sale_within_30d": likely,
        }
