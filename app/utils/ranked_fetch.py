"""Lecture simultanee d'une liste ordonnee, ou un echec laisse sa place au suivant."""

import asyncio
import time
from collections.abc import Awaitable, Callable, MutableMapping, Sequence
from typing import TypeVar

T = TypeVar("T")
R = TypeVar("R")


async def fetch_ranked(
    candidates: Sequence[T],
    fetch: Callable[[T], Awaitable[R]],
    succeeded: Callable[[R], bool],
    outcomes: MutableMapping[int, R],
    *,
    wanted: int,
    parallel: int,
    budget_s: float | None = None,
) -> int:
    """Lit les candidats dans l'ordre jusqu'a `wanted` succes ; rend le nombre tente.

    Au plus `parallel` lectures simultanees, et jamais plus que les succes
    encore attendus : la reserve n'est entamee que par un echec. `outcomes`
    (rang -> resultat) appartient a l'appelant et se remplit au fil de l'eau :
    ce qui est lu reste acquis si la lecture est annulee ou depasse
    `budget_s`. Un rang tente et absent de `outcomes` a ete interrompu.
    `fetch` traite ses propres erreurs.
    """
    running: dict[asyncio.Task[R], int] = {}
    deadline = None if budget_s is None else time.monotonic() + budget_s
    started = 0
    successes = 0
    try:
        while True:
            while (
                started < len(candidates)
                and successes + len(running) < wanted
                and len(running) < max(1, parallel)
            ):
                running[asyncio.ensure_future(fetch(candidates[started]))] = started
                started += 1
            remaining = None if deadline is None else deadline - time.monotonic()
            if not running or (remaining is not None and remaining <= 0):
                return started
            done, _ = await asyncio.wait(
                running, timeout=remaining, return_when=asyncio.FIRST_COMPLETED
            )
            for task in done:
                rank = running.pop(task)
                outcomes[rank] = task.result()
                successes += succeeded(outcomes[rank])
    finally:
        for task in running:
            task.cancel()
        await asyncio.gather(*running, return_exceptions=True)
