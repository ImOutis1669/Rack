"""Worker jobs: compute embeddings, then rescore every active listing for each active user."""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Collection
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image
from sqlalchemy import BigInteger, and_, exists, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from rack.config import get_settings
from rack.embeddings.clip import Embedder
from rack.embeddings.images import for_embedding
from rack.embeddings.phash import phash
from rack.models import (
    FeedbackRow,
    HiddenRow,
    ListingImageRow,
    ListingRow,
    ListingScoreRow,
    SavedRow,
    TasteItemRow,
)
from rack.pricing.history import first_prices
from rack.ranking.brands import normalize as normalize_name
from rack.ranking.dedupe import clusters
from rack.ranking.explain import explain
from rack.ranking.filters import Hidden
from rack.ranking.llm import adjusted_score
from rack.ranking.scoring import ListingFeatures, TasteContext, score_all
from rack.ranking.vectors import as_matrix, normalize, rocchio
from rack.store import (
    active_users,
    bump_version,
    get_state,
    get_user_state,
    load_designers,
    load_profile,
    mark_listings_changed,
    set_user_state,
)

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 3
Fetch = Callable[[str], Awaitable[bytes]]


async def embed_taste(
    sessions: async_sessionmaker[AsyncSession], embedder: Embedder, uploads_dir: Path
) -> int:
    changed = 0
    async with sessions() as s:
        items = (
            (
                await s.execute(
                    select(TasteItemRow).where(
                        TasteItemRow.embedding.is_(None),
                        TasteItemRow.image_path.is_not(None),
                        TasteItemRow.embed_attempts < MAX_ATTEMPTS,
                    )
                )
            )
            .scalars()
            .all()
        )
        touched: set[int] = set()
        for it in items:
            it.embed_attempts += 1
            try:
                data = (uploads_dir / str(it.image_path)).read_bytes()
                img = for_embedding(data)
                emb = await asyncio.to_thread(embedder.embed_images, [img])
                it.embedding = emb[0].tolist()
                it.estimate_at = None  # new photo: re-estimate its resale value
                it.embed_error = None
                touched.add(it.user_id)
                changed += 1
            except Exception as exc:  # noqa: BLE001 - recorded on the row, shown in the UI
                it.embed_error = f"{type(exc).__name__}: {exc}"[:500]
                log.warning("taste item %s embed failed: %s", it.id, exc)

        texts = (
            (
                await s.execute(
                    select(TasteItemRow).where(
                        TasteItemRow.text.is_not(None), TasteItemRow.text_embedding.is_(None)
                    )
                )
            )
            .scalars()
            .all()
        )
        texts = [t for t in texts if (t.text or "").strip()]
        if texts:
            embs = await asyncio.to_thread(embedder.embed_texts, [str(t.text) for t in texts])
            for t, e in zip(texts, embs, strict=True):
                t.text_embedding = e.tolist()
                touched.add(t.user_id)
            changed += len(texts)
        for uid in touched:  # only their owners' rankings change
            await bump_version(s, uid)
        await s.commit()
    return changed


async def embed_listings(
    sessions: async_sessionmaker[AsyncSession],
    embedder: Embedder,
    fetch: Fetch,
    *,
    images_per_listing: int = 1,
    max_images: int = 200,
    batch: int = 16,
) -> int:
    """Embed pending listing images (reusing cached embeddings by URL hash) and titles."""
    changed = 0
    async with sessions() as s:
        pending = (
            (
                await s.execute(
                    select(ListingImageRow)
                    .join(ListingRow, ListingRow.id == ListingImageRow.listing_id)
                    .where(
                        # sold/removed listings someone liked still shape their taste
                        or_(
                            ListingRow.active.is_(True),
                            exists().where(
                                FeedbackRow.listing_id == ListingRow.id, FeedbackRow.value > 0
                            ),
                        ),
                        ListingImageRow.position < images_per_listing,
                        or_(
                            ListingImageRow.embedding.is_(None),
                            # first photos also need a pHash for cross-listing dedupe
                            and_(ListingImageRow.position == 0, ListingImageRow.phash.is_(None)),
                        ),
                        ListingImageRow.embed_attempts < MAX_ATTEMPTS,
                    )
                    .order_by(ListingRow.last_seen_at.desc())
                    .limit(max_images)
                )
            )
            .scalars()
            .all()
        )

        todo: list[tuple[ListingImageRow, Image.Image]] = []
        to_fetch: list[ListingImageRow] = []
        for row in pending:
            row.embed_attempts += 1
            cached = (
                await s.execute(
                    select(ListingImageRow.embedding, ListingImageRow.phash)
                    .where(
                        ListingImageRow.url_hash == row.url_hash,
                        ListingImageRow.embedding.is_not(None),
                        ListingImageRow.phash.is_not(None),
                    )
                    .limit(1)
                )
            ).first()
            if cached is not None and cached[0] is not None:
                row.embedding = [float(x) for x in cached[0]]
                row.phash = cached[1]
                changed += 1
                continue
            to_fetch.append(row)

        # `fetch` keeps one request in flight per image host, so different CDNs run side by side.
        bodies = await asyncio.gather(*(fetch(r.url) for r in to_fetch), return_exceptions=True)
        for row, body in zip(to_fetch, bodies, strict=True):
            try:
                if isinstance(body, BaseException):
                    raise body
                img = for_embedding(body)
                if row.position == 0:
                    row.phash = phash(img)
                if row.embedding is None:
                    todo.append((row, img))
                else:
                    changed += 1
            except Exception as exc:  # noqa: BLE001 - attempts cap stops retry loops
                log.info("image fetch failed %s: %s", row.url, exc)
            if len(todo) >= batch:
                changed += await _flush(embedder, todo)
        changed += await _flush(embedder, todo)

        listings = (
            (
                await s.execute(
                    select(ListingRow)
                    .where(ListingRow.active.is_(True), ListingRow.text_embedding.is_(None))
                    .limit(512)
                )
            )
            .scalars()
            .all()
        )
        for i in range(0, len(listings), 64):
            chunk = listings[i : i + 64]
            texts = [f"{r.brand or ''} {r.title}".strip() for r in chunk]
            embs = await asyncio.to_thread(embedder.embed_texts, texts)
            for r, e in zip(chunk, embs, strict=True):
                r.text_embedding = e.tolist()
            changed += len(chunk)
        if changed:
            await mark_listings_changed(s)
        await s.commit()
    return changed


async def _flush(embedder: Embedder, todo: list[tuple[ListingImageRow, Image.Image]]) -> int:
    if not todo:
        return 0
    embs = await asyncio.to_thread(embedder.embed_images, [img for _, img in todo])
    for (row, _), e in zip(todo, embs, strict=True):
        row.embedding = e.tolist()
    n = len(todo)
    todo.clear()
    return n


# Read big tables this many rows at a time: decoding tens of thousands of embeddings in one go
# froze the worker for seconds, and late jobs (searches) were skipped.
PAGE = 2000
# What the last clustering saw (signature, clustered listings): unchanged data isn't re-clustered.
_clustered: tuple[str, int] | None = None


async def _cluster_signature(s: AsyncSession) -> str:
    """Changes whenever anything clustering reads or writes changes (cheap: no embeddings)."""
    row = (
        await s.execute(
            select(
                func.count(),
                func.sum(
                    func.hashtext(
                        func.concat_ws(
                            "|",
                            ListingRow.id,
                            ListingImageRow.phash,
                            ListingRow.price_gbp,
                            ListingRow.brand,
                            ListingRow.title,
                            ListingRow.cluster_id,
                        )
                    ).cast(BigInteger)
                ),
            )
            .join(ListingImageRow, ListingImageRow.listing_id == ListingRow.id)
            .where(*_CLUSTERABLE)
        )
    ).one()
    left = (
        await s.execute(
            select(func.count()).where(
                ListingRow.cluster_id.is_not(None), ListingRow.active.is_(False)
            )
        )
    ).scalar_one()
    return f"{row[0]}:{row[1]}:{left}"


_CLUSTERABLE = (
    ListingRow.active.is_(True),
    ListingImageRow.position == 0,
    ListingImageRow.phash.is_not(None),
    ListingImageRow.embedding.is_not(None),
)


async def assign_clusters(sessions: async_sessionmaker[AsyncSession]) -> int:
    """Group listings whose first photos show the same item. Returns count of clustered listings."""
    global _clustered
    async with sessions() as s:
        if _clustered is not None and _clustered[0] == await _cluster_signature(s):
            return _clustered[1]
        rows: list[Any] = []
        last = 0
        while True:
            page = (
                await s.execute(
                    select(
                        ListingRow.id,
                        ListingRow.price_gbp,
                        ListingRow.brand,
                        ListingRow.title,
                        ListingRow.cluster_id,
                        ListingImageRow.phash,
                        ListingImageRow.embedding,
                    )
                    .join(ListingImageRow, ListingImageRow.listing_id == ListingRow.id)
                    .where(*_CLUSTERABLE, ListingRow.id > last)
                    .order_by(ListingRow.id)
                    .limit(PAGE)
                )
            ).all()
            rows += page
            if len(page) < PAGE:
                break
            last = page[-1].id

        def group() -> dict[int, int]:
            return clusters(
                [r.id for r in rows],
                [str(r.phash) for r in rows],
                as_matrix([np.asarray(r.embedding, dtype=np.float32) for r in rows]),
                [float(r.price_gbp) if r.price_gbp is not None else None for r in rows],
                [r.brand for r in rows],
                [r.title for r in rows],
            )

        mapping = await asyncio.to_thread(group)
        current = {r.id: r.cluster_id for r in rows}
        changes = {lid: mapping.get(lid) for lid in current if current[lid] != mapping.get(lid)}
        changed = len(changes)
        # Listings that lost their photo/hash data or sold drop out of any cluster. Compared here,
        # not with NOT IN: Postgres takes at most 32,767 values in one statement.
        grouped = await s.execute(select(ListingRow.id).where(ListingRow.cluster_id.is_not(None)))
        changes |= {lid: None for lid in grouped.scalars() if lid not in current}
        # In id order, a few at a time: a search saving the same rows meanwhile waits a moment
        # instead of deadlocking.
        ordered = sorted(changes)
        for i in range(0, len(ordered), 500):
            await s.execute(
                update(ListingRow),
                [{"id": lid, "cluster_id": changes[lid]} for lid in ordered[i : i + 500]],
            )
            await s.commit()
        _clustered = (await _cluster_signature(s), len(mapping))
        if changed:
            log.info("dedupe: %d listings changed cluster (%d clustered)", changed, len(mapping))
        return len(mapping)


async def _listing_features(s: AsyncSession) -> list[ListingFeatures]:
    """Every active listing as the ranker reads it, a page at a time."""
    firsts = {k: float(v) for k, v in (await first_prices(s)).items()}
    feats: list[ListingFeatures] = []
    last = 0
    while True:
        page = (
            await s.execute(
                select(
                    ListingRow.id,
                    ListingRow.title,
                    ListingRow.description,
                    ListingRow.brand,
                    ListingRow.seller_name,
                    ListingRow.price_gbp,
                    ListingRow.size,
                    ListingRow.text_embedding,
                )
                .where(ListingRow.active.is_(True), ListingRow.id > last)
                .order_by(ListingRow.id)
                .limit(PAGE)
            )
        ).all()
        if not page:
            return feats
        photos: dict[int, list[Any]] = {}
        for lid, emb in (
            await s.execute(
                select(ListingImageRow.listing_id, ListingImageRow.embedding)
                .where(
                    ListingImageRow.listing_id > last,
                    ListingImageRow.listing_id <= page[-1].id,
                    ListingImageRow.embedding.is_not(None),
                )
                .order_by(ListingImageRow.listing_id, ListingImageRow.position)
            )
        ).all():
            photos.setdefault(lid, []).append(np.asarray(emb, dtype=np.float32))
        feats += [
            ListingFeatures(
                id=r.id,
                title=r.title,
                description=r.description,
                brand=r.brand,
                seller=r.seller_name,
                price_gbp=float(r.price_gbp) if r.price_gbp is not None else None,
                size=r.size,
                image_embs=as_matrix(photos.get(r.id, [])),
                first_price_gbp=firsts.get(r.id),
                text_emb=(
                    normalize(np.asarray(r.text_embedding, dtype=np.float32))
                    if r.text_embedding is not None
                    else None
                ),
            )
            for r in page
        ]
        last = page[-1].id


async def rescore(
    sessions: async_sessionmaker[AsyncSession],
    embedder: Embedder | None,
    *,
    force: bool = False,
    unthrottled: Collection[int] = (),
) -> int | None:
    """Score all active listings for every active user whose ranking may have changed.

    A user is due at once when their own profile version moved (taste, votes, saves, hides).
    When only listings changed (new results, photos, prices), the owner is rescored at once as
    before and friends at most every `rack_friend_rescore_minutes` (a full pass is ~17 s per
    user on 15k listings), except those in `unthrottled` (they just pressed Refresh). Listing
    features are built once and shared. Returns rows written, or None if nobody was due."""
    started = datetime.now(UTC)
    friend_every = timedelta(minutes=get_settings().rack_friend_rescore_minutes)
    async with sessions() as s:
        state = await get_state(s, "scoring")
        changed_at = _ts(state.get("changed_at"))
        todo: list[tuple[int, int]] = []  # (user id, profile version)
        for uid, role in await active_users(s):
            _, version = await load_profile(s, uid)
            mine = await get_user_state(s, uid, "scoring")
            last = _ts(mine.get("at"))
            unscored = (
                await s.execute(
                    select(
                        exists().where(
                            ListingRow.active.is_(True),
                            ~exists().where(
                                ListingScoreRow.user_id == uid,
                                ListingScoreRow.listing_id == ListingRow.id,
                            ),
                        )
                    )
                )
            ).scalar()
            stale = bool(unscored) or (
                changed_at is not None and (last is None or changed_at > last)
            )
            throttled = (
                role != "owner"
                and uid not in unthrottled
                and last is not None
                and started - last < friend_every
            )
            if force or mine.get("version") != version or (stale and not throttled):
                todo.append((uid, version))
        if not todo:
            return None

        feats = await _listing_features(s)
        total = 0
        for uid, version in todo:
            total += await _score_user(s, uid, version, feats, embedder, started)
        return total


async def _score_user(
    s: AsyncSession,
    uid: int,
    version: int,
    feats: list[ListingFeatures],
    embedder: Embedder | None,
    started: datetime,
) -> int:
    """One user's taste context, scores for every listing, written as (user_id, listing_id)."""
    profile, _ = await load_profile(s, uid)
    designers = await load_designers(s, uid)
    taste = (
        (await s.execute(select(TasteItemRow).where(TasteItemRow.user_id == uid))).scalars().all()
    )
    img_items = [t for t in taste if t.embedding is not None]
    txt_items = [t for t in taste if t.text_embedding is not None]
    taste_images = as_matrix([list(t.embedding) for t in img_items])  # type: ignore[arg-type]
    labels = [t.text or t.note or f"{t.kind} piece" for t in img_items]

    text_vecs = [list(t.text_embedding) for t in txt_items]  # type: ignore[arg-type]
    text_labels = [str(t.text) for t in txt_items]
    if profile.context.strip() and embedder is not None:
        ctx_emb = await asyncio.to_thread(embedder.embed_texts, [profile.context.strip()])
        text_vecs.append(ctx_emb[0].tolist())
        text_labels.append(_short(profile.context))
    text_queries = as_matrix(text_vecs)

    votes = (
        await s.execute(
            select(FeedbackRow.listing_id, FeedbackRow.value, ListingImageRow.embedding)
            .join(ListingImageRow, ListingImageRow.listing_id == FeedbackRow.listing_id)
            .where(
                FeedbackRow.user_id == uid,
                ListingImageRow.position == 0,
                ListingImageRow.embedding.is_not(None),
            )
        )
    ).all()
    # Saving counts as a like, unless that listing has an explicit 👍/👎 (which wins).
    voted = {lid for lid, _, _ in votes}
    saves = (
        await s.execute(
            select(SavedRow.listing_id, ListingImageRow.embedding)
            .join(ListingImageRow, ListingImageRow.listing_id == SavedRow.listing_id)
            .where(
                SavedRow.user_id == uid,
                ListingImageRow.position == 0,
                ListingImageRow.embedding.is_not(None),
            )
        )
    ).all()
    liked = as_matrix(
        [list(e) for _, v, e in votes if v > 0 and e is not None]
        + [list(e) for lid, e in saves if lid not in voted and e is not None]
    )
    disliked = as_matrix([list(e) for _, v, e in votes if v < 0 and e is not None])
    centroid = normalize(taste_images.mean(axis=0)) if len(taste_images) else None
    pref = rocchio(centroid, liked, disliked)

    hidden = Hidden()
    for h in (await s.execute(select(HiddenRow).where(HiddenRow.user_id == uid))).scalars():
        (hidden.sellers if h.kind == "seller" else hidden.brands).add(normalize_name(h.value))

    ctx = TasteContext(
        profile=profile,
        designers=designers,
        taste_images=taste_images,
        taste_labels=labels,
        text_queries=text_queries,
        text_labels=text_labels,
        pref=pref,
        hidden=hidden,
    )
    results = await asyncio.to_thread(score_all, feats, ctx)

    now = datetime.now(UTC)
    settings = get_settings()
    fresh_after = now - timedelta(days=settings.llm_verdict_days)
    verdicts = {
        lid: (llm, why)
        for lid, llm, why, at in (
            await s.execute(
                select(
                    ListingScoreRow.listing_id,
                    ListingScoreRow.llm_score,
                    ListingScoreRow.llm_why,
                    ListingScoreRow.llm_at,
                ).where(ListingScoreRow.user_id == uid, ListingScoreRow.llm_score.is_not(None))
            )
        ).all()
        if at and at > fresh_after
    }

    def build() -> list[dict[str, Any]]:
        return [
            {
                "user_id": uid,
                "listing_id": res.listing_id,
                "score": round(
                    adjusted_score(
                        res.score,
                        verdicts.get(res.listing_id, (None, None))[0],
                        settings.llm_weight,
                    ),
                    5,
                ),
                "components": {**res.components, "base": res.score},
                "why": _why(
                    explain(res.components, res.details, profile.weights),
                    verdicts.get(res.listing_id, (None, None))[1],
                ),
                "category": res.category.value,
                "measurements": res.measurements,
                "filtered_reason": res.filtered_reason,
                "profile_version": version,
                "computed_at": now,
            }
            for res in results
        ]

    values = await asyncio.to_thread(build)
    keys = ("user_id", "listing_id")
    for i in range(0, len(values), 500):
        ins = insert(ListingScoreRow).values(values[i : i + 500])
        await s.execute(
            ins.on_conflict_do_update(
                index_elements=[ListingScoreRow.user_id, ListingScoreRow.listing_id],
                set_={c: ins.excluded[c] for c in values[0] if c not in keys},
            )
        )
    # `at` is when this pass started: listing changes during the pass count as not yet scored
    await set_user_state(s, uid, "scoring", {"version": version, "at": started.isoformat()})
    await s.commit()
    log.info("rescored %d listings for user %d (profile v%d)", len(values), uid, version)
    return len(values)


def _ts(value: object) -> datetime | None:
    return datetime.fromisoformat(value) if isinstance(value, str) else None


def _why(template: str, llm_why: str | None) -> str:
    return f"{llm_why} · {template}" if llm_why else template


def _short(s: str, n: int = 40) -> str:
    s = " ".join(s.split())
    return s if len(s) <= n else s[: n - 1] + "…"
