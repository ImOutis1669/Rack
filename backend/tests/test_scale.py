"""The worker at tens of thousands of listings (outage of 20 November 2026: a NOT IN over every
listing id passed Postgres's 32,767-parameter limit, so nothing was scored, and the failing job
kept the worker so busy that searches were skipped)."""

from typing import Any

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from rack.ingest import upsert_listings
from rack.models import ListingRow
from rack.worker import taste
from rack.worker.taste import assign_clusters, rescore
from tests.conftest import OWNER, make_user
from tests.fakes import FakeEmbedder
from tests.test_multiuser import _listing

N = 33_500  # over the limit


@pytest.mark.db
async def test_more_listings_than_one_statement_can_name(
    sessions: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    await make_user(sessions, OWNER, "owner")
    async with sessions() as s:
        [template] = await upsert_listings(s, [_listing("seed", "seed")])
        await s.execute(
            text(
                """INSERT INTO listings (source, source_id, url, title, price, currency, price_gbp,
                     raw, active, first_seen_at, last_seen_at)
                   SELECT 'vinted', 'n' || g, 'https://www.vinted.co.uk/items/' || g, 'item ' || g,
                     10, 'GBP', 10, '{}', true, now(), now() FROM generate_series(1, :n) g"""
            ),
            {"n": N},
        )
        await s.execute(
            text(
                """INSERT INTO listing_images
                     (listing_id, position, url, url_hash, phash, embedding, embed_attempts)
                   SELECT id, 0, url, md5(url), substr(md5(id::text), 1, 16),
                     array_fill(1.0::real, ARRAY[512])::vector, 1
                   FROM listings WHERE id <> :t"""
            ),
            {"t": template},
        )
        # a listing whose photo data went away leaves its cluster
        await s.execute(update(ListingRow).where(ListingRow.id == template).values(cluster_id=1))
        await s.commit()
    monkeypatch.setattr(taste, "_clustered", None)
    await assign_clusters(sessions)
    async with sessions() as s:
        cluster = await s.scalar(select(ListingRow.cluster_id).where(ListingRow.id == template))
    assert cluster is None

    # features are read in pages, every active listing once, with its photo
    async with sessions() as s:
        feats = await taste._listing_features(s)
    assert len(feats) == len({f.id for f in feats}) == N + 1
    assert all(len(f.image_embs) == 1 for f in feats if f.id != template)


@pytest.mark.db
async def test_unchanged_listings_are_not_clustered_again(
    sessions: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    async with sessions() as s:
        ids = await upsert_listings(s, [_listing("1", "Geobasket"), _listing("2", "Geobasket")])
        await s.execute(
            text(
                """UPDATE listing_images SET phash = 'ffff0000ffff0000',
                     embedding = array_fill(1.0::real, ARRAY[512])::vector"""
            )
        )
        await s.commit()
    runs: list[int] = []
    real = taste.clusters

    def counting(*args: Any) -> dict[int, int]:
        runs.append(1)
        return real(*args)

    monkeypatch.setattr(taste, "clusters", counting)
    monkeypatch.setattr(taste, "_clustered", None)
    assert await assign_clusters(sessions) == 2
    assert await assign_clusters(sessions) == 2
    assert len(runs) == 1
    async with sessions() as s:  # the shown copy sells: the other one must not stay hidden
        await s.execute(update(ListingRow).where(ListingRow.id == ids[0]).values(active=False))
        await s.commit()
    assert await assign_clusters(sessions) == 0
    async with sessions() as s:
        left = (await s.execute(select(ListingRow.cluster_id))).scalars().all()
    assert left == [None, None] and len(runs) == 2


@pytest.mark.db
async def test_a_failing_step_does_not_stop_scoring(
    sessions: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    from rack.worker import main

    await make_user(sessions, OWNER, "owner")
    async with sessions() as s:
        await upsert_listings(s, [_listing("1", "Geobasket")])
        await s.commit()

    async def broken(*_: Any, **__: Any) -> int:
        raise RuntimeError("dedupe is broken")

    async def nothing(*_: Any, **__: Any) -> int:
        return 0

    scored: list[int | None] = []

    async def scoring(*args: Any, **kwargs: Any) -> int | None:
        scored.append(await rescore(*args, **kwargs))
        return scored[-1]

    for name, fake in (
        ("embed_taste", nothing),
        ("embed_listings", nothing),
        ("embed_sold", broken),
        ("assign_clusters", broken),
        ("rescore", scoring),
    ):
        monkeypatch.setattr(main, name, fake)
    monkeypatch.setattr(main, "sessionmaker", lambda: sessions)
    monkeypatch.setattr(main, "ClipEmbedder", lambda *_: FakeEmbedder())
    await main.EmbedAndScore().run()
    assert scored == [1]
