"""
teddyCloud CFW player provider.

Each Toniebox with the custom firmware (https://github.com/Oaradla/Hackiebox1_CFW) that
takes remote commands becomes a player. Everything goes through the CFW web API of the
teddyCloud the box is connected to, with the connection and login of a teddyCloud music
provider instance. See README.md for how playback works.
"""

from __future__ import annotations

import asyncio
import json
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

import aiohttp
from music_assistant_models.enums import EventType
from music_assistant_models.errors import (
    MusicAssistantError,
    PlayerUnavailableError,
    SetupFailedError,
)

from music_assistant.models.player_provider import PlayerProvider
from music_assistant.providers.teddycloud.provider import TeddyCloudProvider

from .constants import (
    BOXES_PATH,
    CAPABILITY_REMOTE,
    CONF_TEDDYCLOUD_INSTANCE,
    EVENT_BOX_GOODBYE,
    EVENT_BOX_HELLO,
    EVENT_BOX_STATUS,
    EVENTS_PATH,
    EVENTS_RECONNECT_DELAY,
)
from .errors import TeddyCloudApiError
from .player import TonieboxPlayer

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable

    from music_assistant_models.config_entries import ConfigEntry
    from music_assistant_models.event import MassEvent


class TeddyCloudCfwProvider(PlayerProvider):
    """Player provider for Tonieboxes with the custom firmware, controlled through teddyCloud."""

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Return the (options) config entries of this provider: it has none."""
        return ()

    async def handle_async_init(self) -> None:
        """Check that the linked teddyCloud music provider is loaded."""
        self.teddycloud_instance_id = str(self.get_setup_value(CONF_TEDDYCLOUD_INSTANCE) or "")
        self._events_task: asyncio.Task[None] | None = None
        self._stop_following_queues: Callable[[], None] | None = None
        try:
            self.teddycloud  # noqa: B018
        except PlayerUnavailableError as err:
            raise SetupFailedError(str(err)) from err

    async def loaded_in_mass(self) -> None:
        """
        Follow the status records of the boxes, so a change on a box shows at once.

        Also follow the queues, so a box stops a continuous stream that an item of a
        streaming service joined.
        """
        self._events_task = self.mass.create_task(self._follow_box_events())
        self._stop_following_queues = self.mass.subscribe(
            self._on_queue_items_updated, EventType.QUEUE_ITEMS_UPDATED
        )

    async def unload(self, is_removed: bool = False) -> None:
        """
        Stop following the status records of the boxes.

        :param is_removed: Whether the provider is removed from the configuration.
        """
        if self._events_task:
            self._events_task.cancel()
            self._events_task = None
        if self._stop_following_queues:
            self._stop_following_queues()
            self._stop_following_queues = None
        await super().unload(is_removed)

    @property
    def teddycloud(self) -> TeddyCloudProvider:
        """Return the teddyCloud music provider whose connection this provider uses."""
        provider = self.mass.get_provider(self.teddycloud_instance_id, return_unavailable=True)
        if (
            not isinstance(provider, TeddyCloudProvider)
            or provider.instance_id != self.teddycloud_instance_id
            or not provider.available
        ):
            raise PlayerUnavailableError(
                f"The teddyCloud provider {self.teddycloud_instance_id} is not available",
                translation_key="teddycloud_unavailable",
                translation_owner=self.translation_owner,
            )
        return provider

    async def api_request(self, method: str, path: str, **kwargs: Any) -> str:
        """
        Send a request to the teddyCloud API and return the text of its answer.

        :param method: The HTTP method, GET or POST.
        :param path: The path of the endpoint.
        :param kwargs: The params, json or data of the request.
        :raises TeddyCloudApiError: When teddyCloud answers with an error status.
        """
        status, text = await self.teddycloud.api_request(method, path, **kwargs)
        if status != HTTPStatus.OK:
            raise TeddyCloudApiError(status, text.strip())
        return text

    async def api_json(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        """
        Send a request to the teddyCloud API and return its answer, a JSON object.

        :param method: The HTTP method, GET or POST.
        :param path: The path of the endpoint.
        :param kwargs: The params, json or data of the request.
        :raises TeddyCloudApiError: When teddyCloud answers with an error status or no object.
        """
        text = await self.api_request(method, path, **kwargs)
        try:
            payload = json.loads(text)
        except ValueError as err:
            raise TeddyCloudApiError(HTTPStatus.OK, "the answer is no JSON") from err
        if not isinstance(payload, dict):
            raise TeddyCloudApiError(HTTPStatus.OK, "the answer is no JSON object")
        return payload

    async def discover_players(self) -> None:
        """Register every box with the custom firmware that takes remote commands."""
        try:
            payload = await self.api_json("GET", BOXES_PATH)
        except TeddyCloudApiError as err:
            self.logger.warning(
                "Could not list the Tonieboxes; is the CFW support of teddyCloud switched on? %s",
                err,
            )
            return
        boxes = payload.get("boxes")
        for box in boxes if isinstance(boxes, list) else []:
            if not isinstance(box, dict) or not box.get("isCfw") or not box.get("id"):
                continue
            if not int(box.get("capabilities") or 0) & CAPABILITY_REMOTE:
                continue
            protocol_id = f"toniebox_{box['id']}"
            if self.get_protocol(protocol_id):
                continue
            self.logger.debug("Found Toniebox %s", box.get("boxName") or box["id"])
            await self.mass.players.register(TonieboxPlayer(self, protocol_id, box))

    async def _follow_box_events(self) -> None:
        """Poll a box as soon as teddyCloud has news of it, for good."""
        while True:
            try:
                async for event_name, box_id in self._box_events():
                    if event_name == EVENT_BOX_HELLO and box_id and not self._player_of(box_id):
                        self.schedule_discovery()
                    else:
                        await self._poll_boxes(box_id)
            except (aiohttp.ClientError, TimeoutError, ValueError, MusicAssistantError) as err:
                self.logger.debug("The event stream of teddyCloud broke: %s", err)
            await asyncio.sleep(EVENTS_RECONNECT_DELAY)

    async def _box_events(self) -> AsyncGenerator[tuple[str, str | None]]:
        """
        Yield each new status record and each box that connected or goes off, with its box id.

        The box id is None when teddyCloud leaves it out.
        """
        event_name = ""
        data = ""
        async for line in self.teddycloud.api_event_lines(EVENTS_PATH):
            if line.startswith("event:"):
                event_name = line[6:].strip()
            elif line.startswith("data:"):
                data += line[5:].strip()
            elif not line:
                if event_name in (EVENT_BOX_STATUS, EVENT_BOX_HELLO, EVENT_BOX_GOODBYE):
                    yield event_name, self._box_id_of_event(data)
                event_name = ""
                data = ""

    @staticmethod
    def _box_id_of_event(data: str) -> str | None:
        """
        Return the box id of a status event, None when it does not name one.

        :param data: The data of the event; a user who is no admin gets it without its content.
        """
        try:
            event = json.loads(data)
        except ValueError:
            return None
        content = event.get("data") if isinstance(event, dict) else None
        if isinstance(content, dict) and content.get("box"):
            return str(content["box"])
        return None

    def _player_of(self, box_id: str) -> TonieboxPlayer | None:
        """
        Return the player of a box, None when the box has none.

        :param box_id: The id of the box.
        """
        for protocol in self.protocols:
            if isinstance(protocol, TonieboxPlayer) and protocol.box_id == box_id:
                return protocol
        return None

    async def _on_queue_items_updated(self, event: MassEvent) -> None:
        """
        Let a box that plays the continuous stream of the queue check its items again.

        :param event: The event of the queue whose items changed.
        """
        for protocol in self.protocols:
            if isinstance(protocol, TonieboxPlayer) and protocol.flow_queue_id == event.object_id:
                await protocol.check_flow_queue()

    async def _poll_boxes(self, box_id: str | None) -> None:
        """
        Poll the player of a box, or of every box when the box is not known.

        :param box_id: The id of the box with news.
        """
        for protocol in self.protocols:
            if isinstance(protocol, TonieboxPlayer) and box_id in (None, protocol.box_id):
                await protocol.poll()
