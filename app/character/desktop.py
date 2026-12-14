"""Bridge adapter for the CharacterRuntime also used by QQ."""

from app.ai.models import AIResponse, ChatMessage
from app.character.role_context import DesktopAudience
from app.character.runtime import CharacterRuntime


class DesktopCharacter:
    def __init__(self, runtime: CharacterRuntime, *, owns_runtime: bool = False) -> None:
        self.runtime = runtime
        self._owns_runtime = owns_runtime

    async def open(self) -> None:
        if self._owns_runtime:
            await self.runtime.start()

    def persona_preview(self) -> str:
        persona = self.runtime.personas.persona
        return persona.system_prompt or persona.identity.name or persona.name

    async def respond(
        self, audience: DesktopAudience, text: str, history: list[ChatMessage]
    ) -> AIResponse:
        return await self.runtime.respond_desktop(audience, text, history)
