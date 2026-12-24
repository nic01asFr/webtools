"""Cache d'embeddings partage par le croisement et la selection de passages.

La cle est l'empreinte sha256 du contenu ENTIER : deux passages qui ne
different qu'apres leurs 100 premiers caracteres ne se confondent pas, et un
meme passage n'est envoye qu'une fois au service d'embeddings (C37).

Les textes partent par lots bornes, et l'echec du service est memorise pour
le reste de la requete : un service lent coutait jusqu'a ~9 min sur un seul
lot de tous les passages (delai x reprises), puis la selection repayait la
meme chose apres le croisement.

La collecte lance le calcul des vecteurs des passages des qu'ils sont lus
(EmbeddingCache.prefetch_later) : la redaction les trouve prets. Un texte deja
en route n'est jamais renvoye, l'appelant attend sa reponse.
"""

import asyncio
import hashlib
from typing import Any

from app.research.vectors import as_vector

# Longueur de texte transmise au service d'embeddings par passage.
EMBED_CHARS = 2000

# Textes envoyes par appel au service d'embeddings.
EMBED_BATCH_SIZE = 64

# Lots simultanes d'une etape qui attend ses vecteurs, et du calcul d'avance.
# Deux plafonds separes : la redaction ne fait pas la queue derriere l'avance.
EMBED_CONCURRENCY = 3
PREFETCH_CONCURRENCY = 2


class EmbeddingsUnavailableError(Exception):
    """Le service d'embeddings a deja echoue pendant cette requete."""


class EmbeddingCache(dict):
    """Cache {empreinte: vecteur} d'une requete, avec memoire de l'echec.

    `failure` : message du premier echec du service, None tant qu'il repond.
    `diagnostics` : journal des degradations de la requete (optionnel).
    `inflight` : {empreinte: evenement leve a la fin de l'envoi}.
    `tasks` : calculs d'avance en cours, arretes par close().
    """

    def __init__(self, *args: Any, diagnostics: Any = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.failure: str | None = None
        self.diagnostics = diagnostics
        self.inflight: dict[str, asyncio.Event] = {}
        self.tasks: set[asyncio.Task] = set()
        self.prefetch_failed = False
        self.prefetch_slots = asyncio.Semaphore(PREFETCH_CONCURRENCY)

    def prefetch_later(self, llm_client: Any, texts: list[str]) -> None:
        """Lance le calcul des vecteurs de `texts` sans attendre."""
        if not texts or not llm_client.supports_embeddings:
            return
        task = asyncio.create_task(prefetch(llm_client, self, texts))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def close(self) -> None:
        """Arrete les calculs d'avance (fin, echec ou annulation de la requete)."""
        tasks = list(self.tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.tasks.difference_update(tasks)


def content_key(content: str) -> str:
    """Empreinte sha256 du contenu entier (cle du cache)."""
    return hashlib.sha256(content.encode("utf-8", errors="replace")).hexdigest()


def _note(cache: dict, event: str, **details: Any) -> None:
    diagnostics = getattr(cache, "diagnostics", None)
    if diagnostics is not None:
        diagnostics.note(event, **details)


def _next_batch(cache: dict, inflight: dict, pending: dict[str, str]) -> dict[str, str]:
    """Retire de `pending` le prochain lot : ni en cache, ni deja en route."""
    batch: dict[str, str] = {}
    while pending and len(batch) < EMBED_BATCH_SIZE:
        key = next(iter(pending))
        text = pending.pop(key)
        if key not in cache and key not in inflight:
            batch[key] = text
    return batch


async def _send(llm_client: Any, cache: dict, inflight: dict, batch: dict[str, str]) -> None:
    """Envoie un lot et range ses vecteurs ; previent ceux qui l'attendent."""
    done = asyncio.Event()
    inflight.update(dict.fromkeys(batch, done))
    try:
        vectors = await llm_client.embed(list(batch.values()))
        if len(vectors) != len(batch):
            raise ValueError(f"{len(vectors)} vecteur(s) recu(s) pour {len(batch)} texte(s)")
        for key, vector in zip(batch, vectors):
            cache[key] = as_vector(vector)
    finally:
        for key in batch:
            inflight.pop(key, None)
        done.set()


def _pending(cache: dict, keys: list[str], texts: list[str]) -> dict[str, str]:
    return {k: t[:EMBED_CHARS] for k, t in zip(keys, texts) if k not in cache}


async def prefetch(llm_client: Any, cache: EmbeddingCache, texts: list[str]) -> None:
    """Calcule d'avance les vecteurs de `texts`.

    Un echec est note et arrete l'avance, sans condamner la requete : l'etape
    qui a besoin des vecteurs les redemande et decide elle-meme du repli.
    """
    pending = _pending(cache, [content_key(t) for t in texts], texts)

    async def worker() -> None:
        while pending:
            async with cache.prefetch_slots:
                if cache.prefetch_failed or cache.failure is not None:
                    return
                batch = _next_batch(cache, cache.inflight, pending)
                if not batch:
                    return
                try:
                    await _send(llm_client, cache, cache.inflight, batch)
                except Exception as exc:  # noqa: BLE001 - note, puis repris par la redaction
                    if not cache.prefetch_failed:
                        cache.prefetch_failed = True
                        _note(
                            cache,
                            "selection.embeddings_avance_echec",
                            error=str(exc) or type(exc).__name__,
                        )
                    return

    await asyncio.gather(*[worker() for _ in range(PREFETCH_CONCURRENCY)])


async def embed_with_cache(llm_client: Any, cache: dict[str, Any], texts: list[str]) -> list[Any]:
    """Vecteurs de `texts`, dans l'ordre ; seuls les textes absents du cache
    sont envoyes (une fois chacun) a llm_client.embed, par lots de
    EMBED_BATCH_SIZE au plus, EMBED_CONCURRENCY lots a la fois.

    Leve l'exception du client si l'appel echoue : l'appelant decide du repli.
    Avec un EmbeddingCache, l'echec est memorise : les appels suivants de la
    meme requete levent EmbeddingsUnavailableError sans solliciter le service.
    """
    keys = [content_key(t) for t in texts]
    inflight = getattr(cache, "inflight", {})
    while missing := _pending(cache, keys, texts):
        failure = getattr(cache, "failure", None)
        if failure is not None:
            _note(cache, "selection.embeddings_echec_memorise", textes=len(missing))
            raise EmbeddingsUnavailableError(
                f"service d'embeddings en echec plus tot dans la requete : {failure}"
            )
        # Releve avant l'envoi : un lot d'avance perdu en route est redemande
        # au tour suivant.
        awaited = {id(e): e for k, e in inflight.items() if k in missing}
        await _send_all(llm_client, cache, inflight, missing)
        for event in awaited.values():
            await event.wait()
    return [cache[key] for key in keys]


async def _send_all(llm_client: Any, cache: dict, inflight: dict, pending: dict[str, str]) -> None:
    """Envoie tout ce qui n'est pas deja en route ; au premier echec, arrete tout."""
    total = -(-len(pending) // EMBED_BATCH_SIZE)
    sent = 0

    async def worker() -> None:
        nonlocal sent
        while batch := _next_batch(cache, inflight, pending):
            sent += 1
            number = sent
            try:
                await _send(llm_client, cache, inflight, batch)
            except Exception as exc:
                if isinstance(cache, EmbeddingCache) and cache.failure is None:
                    cache.failure = str(exc) or type(exc).__name__
                    _note(
                        cache,
                        "selection.embeddings_echec",
                        lot=number,
                        lots=total,
                        error=cache.failure,
                    )
                raise

    workers = [asyncio.create_task(worker()) for _ in range(min(EMBED_CONCURRENCY, total))]
    try:
        await asyncio.gather(*workers)
    finally:
        for task in workers:
            task.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
