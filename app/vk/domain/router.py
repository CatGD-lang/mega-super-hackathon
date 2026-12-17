"""Route normalized deliveries without trusting user payloads as authority."""

from __future__ import annotations

from app.commands import Access
from app.db.vk_storage.ingress import InboxClaim
from app.db.vk_storage.moderation import ModerationRecords
from app.db.vk_storage.scoped import ChatRef, ScopedStore, UserRef
from app.services.branding import DEFAULT_NAME
from app.vk.domain.branding import Branding
from app.vk.domain.buttons import ButtonRegistry
from app.vk.domain.cases import CaseDelivery
from app.vk.domain.chat_rules import ChatRules
from app.vk.domain.commands import (
    LINK_CHAT,
    ExportArgs,
    MessageArgs,
    ParsedCommand,
    RatingSetting,
    SanctionArgs,
    TargetArgs,
    dispatch_command,
    match_command,
    render_check,
)
from app.vk.domain.delivery import LogProbe, MenuReply, ReviewNotice
from app.vk.domain.exports import EXPORT_UNAVAILABLE, ExportDelivery
from app.vk.domain.history import History
from app.vk.domain.local_modes import COMMANDS as MODE_COMMANDS
from app.vk.domain.local_modes import LocalModes
from app.vk.domain.logs import NO_LOG_ROUTE, LogRoutes
from app.vk.domain.membership import ChatConnection, Directory
from app.vk.domain.moderation import Moderator
from app.vk.domain.pin_state import ACTIONS as PIN_ACTIONS
from app.vk.domain.pin_state import PinState
from app.vk.domain.portal import PortalReply, PortalStore
from app.vk.domain.rating import ChatRating
from app.vk.domain.relief import COMMANDS as RELIEF_COMMANDS
from app.vk.domain.relief import Relief
from app.vk.domain.reports import Reports
from app.vk.domain.review import Reviews
from app.vk.domain.roster import Roster
from app.vk.domain.sanctions import COMMANDS as SANCTION_COMMANDS
from app.vk.domain.sanctions import ManualSanctions
from app.vk.domain.settings import ChatSettings, SettingsChange, StopwordArgs
from app.vk.domain.warnings import Warnings
from app.vk.transport.events import ButtonPress, IncomingMessage, MemberChange, ServiceAction

Response = (
    tuple[str | MenuReply, ...] | PortalReply | ReviewNotice | LogProbe
    | CaseDelivery | ExportDelivery
)


class Router:
    def __init__(
        self, store: ScopedStore, directory: Directory, moderator: Moderator,
        portal: PortalStore, buttons: ButtonRegistry, *, shortname: str | None = None,
        records: ModerationRecords | None = None, reviews: Reviews | None = None,
        rules: ChatRules | None = None, rating: ChatRating | None = None,
        warnings: Warnings | None = None,
        chat_settings: ChatSettings | None = None,
        roster: Roster | None = None,
        reports: Reports | None = None,
        logs: LogRoutes | None = None,
        branding: Branding | None = None,
        relief: Relief | None = None,
        history: History | None = None,
        local_modes: LocalModes | None = None,
        manual_sanctions: ManualSanctions | None = None,
        pins: PinState | None = None,
    ) -> None:
        self._store = store
        self._directory = directory
        self._moderator = moderator
        self._portal = portal
        self._buttons = buttons
        self._shortname = shortname
        self._records = records
        self._reviews = reviews
        self._rules = rules
        self._rating = rating
        self._warnings = warnings
        self._chat_settings = chat_settings
        self._roster = roster
        self._reports = reports
        self._logs = logs
        self._branding = branding
        self._relief = relief
        self._history = history
        self._local_modes = local_modes
        self._manual_sanctions = manual_sanctions
        self._pins = pins

    def _prompt(self, event: IncomingMessage | ButtonPress, reply: PortalReply) -> Response:
        if reply.peer_id != event.native_peer_id:
            return ()
        if reply.sensitive:
            return reply
        if not reply.choices:
            return (reply.text,)
        menu = self._buttons.prepare(event, reply.choices)
        return (MenuReply(reply.text + menu.text_suffix, menu.bind, menu.keyboard_json),)

    async def _preview(
        self, parsed: ParsedCommand, event: IncomingMessage, chat: ChatRef,
    ) -> tuple[str, ...] | None:
        if parsed.name == "check" and isinstance(parsed.args, str):
            return render_check(await self._moderator.preview(parsed.args, chat=chat))
        return None

    async def __call__(self, claim: InboxClaim, chat: ChatRef) -> Response:
        event = claim.event
        if isinstance(event, ServiceAction):
            if self._pins is not None and event.action in PIN_ACTIONS:
                await self._pins.observe(claim, chat, event)
            elif self._records is not None:
                await self._service(claim, chat, event)
            return ()
        if not isinstance(event, (IncomingMessage, ButtonPress)):
            return ()
        settings = await self._store.get_chat(chat)
        if settings is None or not settings.enabled:
            return ()
        selection = await self._buttons.resolve(event)
        if selection is not None:
            if selection.review is not None:
                if self._reviews is not None:
                    await self._reviews.apply(claim, chat, selection)
                return ()
            reply = await self._portal.apply(event, chat, selection, claim=claim)
            return self._prompt(event, reply) if reply is not None else ()
        if isinstance(event, ButtonPress):
            return ()
        match = match_command(event.text, self._shortname)
        if match is None:
            if chat.peer_kind == "conversation":
                result = await self._moderator.handle(
                    event, chat, delivery_key=claim.delivery_key, claim=claim,
                )
                if self._records is not None and result.event_id is None:
                    await self._records.observe(claim, chat, complete=True)
                if self._reviews is not None and result.event_id is not None:
                    if result.plan is not None and result.plan.help_notice:
                        return await self._reviews.help_notice(event, chat, result.event_id) or ()
                    if result.review_event_id is not None:
                        return await self._reviews.notice(
                            event, chat, result.review_event_id, automatic=True,
                        ) or ()
            return ()

        if (match.spec is not LINK_CHAT and self._records is not None and chat.peer_kind == "conversation"
                and not await self._records.observe(claim, chat, complete=False)):
            return ()

        # For public commands, do not spend VK quota fetching a role they do not use.
        access = Access.ALL
        if match.spec.name == "help" or match.spec.access > Access.ALL:
            access = await self._directory.access(event, chat)
        portal_reply = None
        report_id = None
        probe = None
        private_case_id = None
        export = None

        async def portal_start(message: IncomingMessage, source: ChatRef) -> tuple[str, ...]:
            nonlocal portal_reply
            name = DEFAULT_NAME if self._branding is None else await self._branding.name()
            portal_reply = await self._portal.start(message, source, project_name=name)
            return ()

        async def resolve_nickname(source: ChatRef, username: str) -> UserRef | None:
            target = await self._directory.resolve_nickname(source, username)
            current = await self._store.get_chat(source) if target is not None else None
            return target if current is not None and current.org_id == settings.org_id else None

        async def command_effect(
            parsed: ParsedCommand, message: IncomingMessage, source: ChatRef,
        ) -> tuple[str, ...] | None:
            nonlocal report_id, probe, private_case_id, export
            if parsed.spec is LINK_CHAT:
                assert isinstance(parsed.args, int)
                status, title = await self._directory.connection_authority(message, source)
                if status is ChatConnection.BOT_ABSENT:
                    return ("VK API сообщает, что сообщество бота вышло из беседы или удалено. "
                            "Проверьте список участников беседы.",)
                if status is ChatConnection.VK_ACCESS_DENIED:
                    return ("VK запретил боту читать список участников этой беседы (код 917). "
                            "Проверьте, что сообщество бота добавлено как администратор беседы, "
                            "и повторите команду. Привязка не выполнена.",)
                if status is ChatConnection.VK_UNVERIFIED:
                    return ("Команда получена, но VK API не вернул достаточно данных для "
                            "проверки участников беседы. Привязка не выполнена.",)
                if status is ChatConnection.ROLE_UNCONFIRMED:
                    return ("VK не подтвердил, что вы владелец или администратор этой беседы. "
                            "Проверьте свою роль в настройках беседы VK.",)
                return await self._portal.connect_conversation(
                    claim, source, parsed.args, title=title,
                )
            if parsed.name == "case":
                assert isinstance(parsed.args, int)
                private_case_id = parsed.args
                return ()
            if parsed.name == "export":
                assert isinstance(parsed.args, ExportArgs)
                if settings.org_id is None:
                    return (EXPORT_UNAVAILABLE,)
                export = ExportDelivery(source, settings.org_id, parsed.args)
                return ()
            if self._branding is not None and parsed.name == "change_name":
                assert isinstance(parsed.args, str)
                await self._branding.rename(claim, source, parsed.args)
                return ()
            if self._logs is not None:
                if parsed.name == "setlog":
                    assert isinstance(parsed.args, int)
                    return await self._logs.set(
                        claim, source, parsed.args, org_id=settings.org_id, access=access,
                    )
                if parsed.name == "testlog":
                    probe = await self._logs.probe(
                        claim, source, org_id=settings.org_id, access=access,
                    )
                    return (NO_LOG_ROUTE,) if probe is None else ()
            if self._reports is not None and parsed.name == "report":
                assert isinstance(parsed.args, MessageArgs)
                report_id, response = await self._reports.submit(
                    claim, source, parsed.args, expected_org=settings.org_id,
                )
                return response
            if self._rules is not None:
                if parsed.name == "rules":
                    return await self._rules.get(source, claim.group_id)
                if parsed.name == "setrules":
                    assert parsed.args is None or isinstance(parsed.args, str)
                    if parsed.args == "":
                        return await self._rules.get(source, claim.group_id, status_only=True)
                    await self._rules.change(
                        claim, source, parsed.args, expected_org=settings.org_id,
                    )
                    return ()
            if self._rating is not None:
                if parsed.name == "rating" and isinstance(parsed.args, TargetArgs):
                    return await self._rating.lookup(
                        message, source, parsed.args, directory=self._directory,
                        expected_org=settings.org_id,
                    )
                if parsed.name == "ratingsettings" and isinstance(parsed.args, RatingSetting):
                    return await self._rating.configure(
                        claim, source, parsed.args, expected_org=settings.org_id,
                    )
            if self._warnings is not None and (
                parsed.name == "warn" and isinstance(parsed.args, SanctionArgs)
                or parsed.name == "unwarn" and isinstance(parsed.args, TargetArgs)
            ):
                return await self._warnings.apply(
                    claim, source, parsed.args, expected_org=settings.org_id,
                )
            if self._relief is not None and parsed.name in RELIEF_COMMANDS:
                return await self._relief.apply(
                    claim, source, parsed.name, parsed.args, expected_org=settings.org_id,
                )
            if self._manual_sanctions is not None and parsed.name in SANCTION_COMMANDS:
                return await self._manual_sanctions.apply(
                    claim, source, parsed.name, parsed.args, expected_org=settings.org_id,
                )
            if self._local_modes is not None and parsed.name in MODE_COMMANDS:
                return await self._local_modes.apply(
                    claim, source, parsed.name, parsed.args, expected_org=settings.org_id,
                )
            return await self._preview(parsed, message, source)

        async def local_write(
            parsed: ParsedCommand, message: IncomingMessage, source: ChatRef,
        ) -> tuple[str, ...] | None:
            if self._history is not None:
                reply = await self._history.apply(
                    claim, source, parsed, expected_org=settings.org_id, access=access,
                )
                if reply is not None:
                    return reply
            if self._roster is not None and isinstance(parsed.args, TargetArgs) and (
                parsed.name in {"staffadd", "staffdel"}
                or parsed.name == "wl" and parsed.args.operation != "list"
            ):
                return await self._roster.change(
                    claim, source, parsed.name, parsed.args,
                    expected_org=settings.org_id, access=access,
                )
            if self._chat_settings is not None and isinstance(parsed.args, SettingsChange):
                if await self._chat_settings.change(
                    claim, source, parsed.name, parsed.args, expected_org=settings.org_id,
                ):
                    return ()
            if self._chat_settings is not None and isinstance(parsed.args, StopwordArgs):
                if await self._chat_settings.stopword(
                    claim, source, parsed.args, expected_org=settings.org_id,
                ):
                    return ()
            return None

        result = await dispatch_command(
            event, chat, self._store, access=access, shortname=self._shortname,
            portal_start=portal_start, command_effect=command_effect,
            rating_lookup=self._rating.lookup_enabled if self._rating is not None else None,
            authorize_owner=self._branding.authorize_owner if self._branding is not None else None,
            resolve_nickname=resolve_nickname,
            local_write=local_write,
        )
        if portal_reply is not None:
            return self._prompt(event, portal_reply)
        if probe is not None:
            return probe
        if report_id is not None and self._reviews is not None:
            return await self._reviews.notice(event, chat, report_id) or ()
        if private_case_id is not None and settings.org_id is not None and result:
            review = None if self._reviews is None else await self._reviews.notice(
                event, chat, private_case_id, recover=True,
            )
            return CaseDelivery(chat, private_case_id, settings.org_id, result, review)
        if export is not None:
            return export
        return result or ()

    async def _service(self, claim: InboxClaim, chat: ChatRef, event: ServiceAction) -> None:
        assert self._records is not None
        is_bot_hint = isinstance(event, MemberChange) and event.member_id == -chat.bot_id
        if (isinstance(event, MemberChange)
                and event.action in {"chat_invite_user", "chat_invite_user_by_link"}
                and not is_bot_hint):
            if self._manual_sanctions is not None and await self._manual_sanctions.rejoin(
                claim, chat, event,
            ):
                return
            if self._local_modes is not None and await self._local_modes.raid_join(
                claim, chat, event,
            ):
                return
            if self._rating is not None:
                await self._rating.observe_join(claim, chat, event)
            return
        if isinstance(event, MemberChange) and not is_bot_hint and event.action == "chat_kick_user":
            if await self._directory.verify_departure(event, chat):
                # Provider roles are never cached or persisted. Preserve history and local
                # staff assignments; subsequent authorization requires current membership.
                await self._records.reconcile_chat(claim, chat, enabled=None, title=None)
            return
        if not is_bot_hint and event.action != "chat_title_update":
            return  # Do not infer human joins, permissions or sanctions from service text.
        current = await self._directory.conversation(event, chat)
        if current is None:
            return
        enabled = None
        if is_bot_hint:
            if event.action == "chat_kick_user" and current.state in {"left", "kicked"}:
                enabled = False
            elif event.action in {"chat_invite_user", "chat_invite_user_by_link"}:
                if current.state == "in":
                    enabled = True
        await self._records.reconcile_chat(
            claim, chat, enabled=enabled, title=current.title,
        )
