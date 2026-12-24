"""
Client LLM pour Albert API.
Adapté depuis Colaig pour être autonome et réutilisable.
"""

import asyncio
from typing import Any

import httpx

from .base import BaseLLMClient, LLMClientError, LLMEmptyContentError, LLMTimeoutError


class AlbertLLMClient(BaseLLMClient):
    """
    Client pour l'API Albert.
    Albert est le LLM gouvernemental français développé par Etalab.
    """

    supports_structured = False
    supports_embeddings = False
    supports_vision = True

    def __init__(
        self,
        api_key: str,
        base_url: str = "https://albert.api.etalab.gouv.fr",
        model: str = "AgentPublic/llama3-instruct-8b",
        transport: httpx.AsyncBaseTransport | None = None
    ):
        """
        Initialise le client Albert.

        Args:
            api_key: Clé API Albert
            base_url: URL de base de l'API Albert
            model: Nom du modèle Albert à utiliser
            transport: transport httpx injecte (tests sans reseau)
        """
        super().__init__(api_key=api_key, base_url=base_url, model=model)

        # Normaliser l'URL de base
        self.base_url = base_url.rstrip('/').replace('/v1', '')

        # Client HTTP pour les requetes. keepalive_expiry explicite pour
        # eviter la reutilisation de connexions perimees sur les sessions
        # longues (memes symptomes et meme cause que sur le client OpenAI -
        # voir app/core/llm/openai.py).
        http_kwargs = {"transport": transport} if transport is not None else {}
        self.http_client = httpx.AsyncClient(
            **http_kwargs,
            timeout=120.0,
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json"
            },
            limits=httpx.Limits(
                max_keepalive_connections=5,
                max_connections=10,
                keepalive_expiry=15.0
            ),
            http2=True
        )

    async def _with_deadline(self, awaitable: Any, total_timeout: float | None) -> Any:
        """
        Applique l'echeance totale (tentatives comprises), comme le client OpenAI.
        asyncio.timeout et non wait_for : wait_for execute l'appel dans une
        tache a part, et la raison d'arret (ContextVar) y serait perdue.
        """
        if not total_timeout:
            return await awaitable
        try:
            async with asyncio.timeout(total_timeout):
                return await awaitable
        except TimeoutError:
            raise LLMTimeoutError(
                f"Echeance totale de {total_timeout:g}s depassee (modele {self.model})"
            )

    async def generate(
        self,
        messages: list[dict[str, Any]],
        **kwargs
    ) -> str:
        """
        Génère une réponse avec Albert, dans l'echeance totale
        (kwarg `total_timeout`, sinon self.total_timeout ; None = sans limite).

        Args:
            messages: Liste de messages au format {"role": "...", "content": "..."}
                     Le content peut être un string ou une liste pour la vision
            **kwargs: Paramètres additionnels

        Returns:
            Contenu de la réponse générée
        """
        total_timeout = kwargs.pop("total_timeout", self.total_timeout)
        return await self._with_deadline(
            self._generate_with_retries(messages, **kwargs), total_timeout
        )

    async def _generate_with_retries(
        self,
        messages: list[dict[str, Any]],
        **kwargs
    ) -> str:
        """Appel HTTP avec retry ; l'echeance totale est appliquee par generate."""
        url = f"{self.base_url}/v1/chat/completions"

        data = {
            "model": self.model,
            "messages": messages,
            **kwargs
        }

        # Retry manuel avec backoff : httpx.AsyncClient n'a pas de retry
        # integre (contrairement au SDK OpenAI utilise ailleurs) - on aligne
        # le niveau de resilience entre les deux clients.
        self._record_finish_reason(None)
        for attempt in range(3):
            try:
                response = await self.http_client.post(url, json=data)
                response.raise_for_status()
                result = response.json()

                if "choices" in result and len(result["choices"]) > 0:
                    choice = result["choices"][0]
                    content = (choice.get("message") or {}).get("content")
                    finish_reason = choice.get("finish_reason")
                    self._record_finish_reason(finish_reason)
                    if content is None or not str(content).strip():
                        raise LLMEmptyContentError(
                            f"Contenu vide rendu par Albert (finish_reason={finish_reason})"
                        )
                    return content
                else:
                    raise LLMClientError("Réponse inattendue de l'API Albert")

            except LLMClientError:
                raise
            except httpx.HTTPStatusError as e:
                raise LLMClientError(
                    f"Erreur HTTP {e.response.status_code}: {e.response.text}"
                )
            except (httpx.ConnectError, httpx.ReadTimeout, httpx.RemoteProtocolError) as e:
                if attempt < 2:
                    await asyncio.sleep(1.5 * (attempt + 1))
                    continue
                raise LLMClientError(f"Erreur de connexion après {attempt + 1} tentatives: {e!s}")
            except Exception as e:
                raise LLMClientError(f"Erreur lors de la génération: {e!s}")

    async def generate_with_vision(
        self,
        text: str,
        image_url: str,
        system_prompt: str | None = None,
        **kwargs
    ) -> str:
        """
        Génère une réponse avec Albert en analysant une image.
        Nécessite le modèle albert-large pour la vision.

        Args:
            text: Question ou instruction concernant l'image
            image_url: URL de l'image à analyser
            system_prompt: Prompt système optionnel
            **kwargs: Paramètres additionnels (temperature, max_tokens, etc.)

        Returns:
            Analyse de l'image par Albert

        Raises:
            LLMClientError: Si le modèle ne supporte pas la vision
        """
        # Vérifier que le modèle supporte la vision
        if "large" not in self.model.lower():
            raise LLMClientError(
                f"Le modèle {self.model} ne supporte pas l'analyse d'images. "
                "Utilisez 'albert-large' pour la vision."
            )

        # Construire les messages avec vision
        messages = []

        if system_prompt:
            messages.append({
                "role": "system",
                "content": system_prompt
            })

        messages.append({
            "role": "user",
            "content": [
                {
                    "type": "text",
                    "text": text
                },
                {
                    "type": "image_url",
                    "image_url": {
                        "url": image_url
                    }
                }
            ]
        })

        # Utiliser la méthode generate standard
        return await self.generate(messages, **kwargs)

    async def _aclose(self) -> None:
        """Ferme le client HTTP."""
        await self.http_client.aclose()
