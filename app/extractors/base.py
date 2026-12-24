"""
Interface de base pour les extractors de contenu web.
"""

from abc import ABC, abstractmethod
from typing import Dict, Any, Optional
from app.api.models import WebResult


class BaseExtractor(ABC):
    """Interface abstraite pour tous les extractors."""

    @abstractmethod
    async def extract(
        self,
        url: str,
        options: Optional[Dict[str, Any]] = None
    ) -> WebResult:
        """
        Extrait le contenu d'une URL.

        Args:
            url: URL à extraire
            options: Options additionnelles pour l'extraction

        Returns:
            WebResult avec le contenu extrait
        """
        pass
