"""Single assembly root for the offline integration candidate."""

from pathlib import Path

from app.character.desktop import DesktopCharacter
from app.character.persona import Persona
from app.config.settings import PROJECT_ROOT, AppConfig, OneBotConfig
from app.core.bot import Bot
from app.core.ledger_guard import LedgerGuard
from app.integrations.onebot.gateway import OneBotGateway
from app.sandbox.persona import build_persona_payload
from app.tools.capability import Authority, CapabilityBroker
from app.tools.harness import Harness


class ReplayAdapter:
    """Local ACK fixture. No process, socket, connector or API credential."""

    connected = True
    self_id = 10000

    def __init__(self):
        self.sent = []

    async def call_api(self, action, params=None, timeout=None):
        if action not in ("send_private_msg", "send_group_msg"):
            return None
        self.sent.append((action, params))
        del self.sent[:-64]
        return {"message_id": len(self.sent)}

    async def start(self) -> None:
        pass

    async def stop(self) -> None:
        pass


class IntegratedCore:
    def __init__(
        self, directory: Path, registry, role_config, *, persona_prompt: str, witness=None
    ):
        from plugins.chat.plugin import CharacterPlugin

        database_path = directory / "desktop-core-v1.sqlite"
        self._fresh = not database_path.exists()
        self.guard = (
            witness if witness is not None else LedgerGuard(directory / "ledger-witness-v1.json")
        )
        self.ledger_open = False
        self.sandbox_open = False
        self.gateway: OneBotGateway | None = None
        self.adapter = ReplayAdapter()
        config = AppConfig.model_validate(
            {
                "database": {"url": f"sqlite:///{database_path}"},
                "ai": {"enabled": True},
                "character": {"identity": {"name": "罐头"}, "system_prompt": persona_prompt},
                "expression": {"enabled": True, "min_speakers": 1, "min_occurrences": 1},
                "memory": {"extraction": {"enabled": False}},
                "conversation": {
                    "d2": role_config,
                    "debounce": {"direct_message_ms": 5, "group_message_ms": 10},
                },
                "behavior": {
                    "reply": {"enabled": False},
                    "group": {"participation_probability": 0},
                },
                "onebot": {"enabled": False},
                "web": {"enabled": False},
                "minecraft": {"enabled": False},
                "tools": {"enabled": False},
                "agent": {"enabled": False},
                "media": {"enabled": False},
                "logging": {"watch_config_enabled": False, "watchdog_enabled": False},
                "sandbox": {
                    "enabled": True,
                    "bible_path": str(
                        PROJECT_ROOT / "personal/character_bible.md"
                        if (PROJECT_ROOT / "personal/character_bible.md").is_file()
                        else PROJECT_ROOT / "tests/fixtures/public_character_bible.md"
                    ),
                },
                "runtime": {"enabled": False},
            }
        )
        self.bot = Bot(
            config,
            self.adapter,
            model_registry=registry,
            receipt_guard=self.guard,
            trusted_plugins=(CharacterPlugin,),
        )
        self.character = DesktopCharacter(self.bot.character)
        self.authority, self._issuers = Authority.provision()
        self.broker = CapabilityBroker(
            self.bot.database, self.authority, memory=self.bot.memory, guard=self.guard
        )
        self.harness = Harness(self.broker)

    def desktop_principal(self, installation, *, os_verified_owner=None):
        return self._issuers.desktop(installation, verified_owner=os_verified_owner)

    def discard_principal(self, principal):
        self._issuers.discard(principal)

    async def open(self):
        await self.bot.database.connect()
        self.ledger_open = await self.guard.open(self.bot.database, fresh_database=self._fresh)
        await self.bot.character.start()
        if self.ledger_open:
            if self.bot.continuity is not None:
                await self.bot.continuity.start()
            if self.bot.sandbox is not None:
                await self.bot.sandbox.start()
                self.sandbox_open = True
                if self._fresh:
                    compiled = build_persona_payload(self.bot.sandbox.bible)
                    await self.bot.personas.save(Persona.model_validate(compiled))
            # This reviewed built-in is the sole in-process plugin. No user-directory discovery.
            await self.bot.plugins.load_all()

    async def recovery_ready(self):
        return self.ledger_open and await self.bot.database.run_in_transaction(self.guard.healthy)

    async def attach_replay_gateway(self, transport):
        if (
            self.gateway is not None
            or not self.sandbox_open
            or not await self.recovery_ready()
            or getattr(transport, "can_dial", None) is not False
        ):
            raise ValueError("offline_gateway_unavailable")
        conversation = self.bot.conversation
        self.gateway = OneBotGateway(
            self.bot.sandbox,
            transport=transport,
            config=OneBotConfig(self_ids=["10000"]),
            context_service=self.bot.qq_context,
            delivery=conversation.delivery,
            group_context=conversation.context_assembler,
            d2_enabled=self.bot.config.conversation.d2.enabled,
            recovery_ready=self.recovery_ready,
            link_reader=getattr(self.bot.media, "links", None),
        )
        await self.gateway.start()
        return self.gateway

    async def replay_qq(self, event):
        if self.gateway is not None or not await self.recovery_ready():
            return False
        await self.bot.handle_event(event)
        return True

    async def close(self):
        if self.gateway is not None:
            await self.gateway.stop()
        await self.bot.plugins.unload_all()
        await self.bot.conversation.shutdown()
        sandbox = self.bot.sandbox
        if self.sandbox_open and sandbox is not None:
            await sandbox.shutdown()
        await self.bot.ai.close()
        await self.bot.database.close()
