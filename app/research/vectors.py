"""Similarites cosinus entre vecteurs d'embedding, calculees par numpy.

En Python pur, comparer les 900 passages d'une section aux precedents prenait
jusqu'a deux minutes et figeait le service entier (mesure du 24/12/2026).
"""

import os
from typing import Any, Iterator, Sequence

# Un seul coeur suffit a ces volumes. Sans cette borne, la bibliotheque de
# calcul reserve un fil et ses tampons par coeur de l'hote (128 sur le pod).
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
# Des 4 Mo, numpy demande au noyau des grandes pages. Sur un hote a la memoire
# fragmentee, le noyau la reorganise d'abord : 1 a 8 s par tableau sur le pod,
# contre 4 ms sans cette demande (mesure du 24/12/2026).
os.environ.setdefault("NUMPY_MADVISE_HUGEPAGE", "0")

import numpy as np  # noqa: E402

# Vecteurs compares d'un coup : borne la memoire des tableaux intermediaires.
BLOCK = 512


def as_vector(values: Sequence[float]) -> np.ndarray:
    """Vecteur compact (double precision) : quatre fois moins de memoire qu'une liste."""
    return np.asarray(values, dtype=np.float64)


def unit(vector: Sequence[float]) -> np.ndarray:
    """Vecteur ramene a la norme 1 ; un vecteur nul reste nul (similarite 0)."""
    array = as_vector(vector)
    norm = float(np.linalg.norm(array))
    return array / norm if norm else array


def cosine_to(query: Sequence[float], vectors: Sequence[Any]) -> list[float]:
    """Similarite cosinus (0-1) entre `query` et chaque vecteur."""
    reference = unit(query)
    return [max(0.0, float(unit(v) @ reference)) for v in vectors]


def pairs_within(
    units: Sequence[np.ndarray], groups: Sequence[int], start: int, low: float, high: float
) -> Iterator[tuple[int, int, float]]:
    """Paires (i, j, similarite) : i >= start, j < i, groupes differents,
    similarite dans [low, high]. Rendues par i croissant, puis j croissant.
    """
    group_ids = np.asarray(groups)
    for top in range(start, len(units), BLOCK):
        rows = np.stack(units[top : top + BLOCK])
        row_ids = np.arange(top, top + len(rows))[:, None]
        found = []
        for left in range(0, top + len(rows), BLOCK):
            columns = np.stack(units[left : left + BLOCK])
            column_ids = np.arange(left, left + len(columns))[None, :]
            sims = np.maximum(rows @ columns.T, 0.0)
            keep = (sims >= low) & (sims <= high) & (column_ids < row_ids)
            keep &= group_ids[row_ids] != group_ids[column_ids]
            i, j = np.nonzero(keep)
            found.append((i + top, j + left, sims[i, j]))
        i, j, sim = (np.concatenate(part) for part in zip(*found))
        # Tri stable : les colonnes restent croissantes pour une meme ligne.
        order = np.argsort(i, kind="stable")
        yield from zip(i[order].tolist(), j[order].tolist(), sim[order].tolist())
