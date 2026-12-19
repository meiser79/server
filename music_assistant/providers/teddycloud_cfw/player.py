"""A Toniebox with the custom firmware as a Music Assistant player."""

from __future__ import annotations

import asyncio
import json
import time
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

from music_assistant_models.enums import MediaType, PlaybackState, PlayerFeature
from music_assistant_models.errors import MediaNotFoundError, PlayerCommandFailed
from music_assistant_models.player import DeviceInfo, PlayerMedia, PlayerSource

from music_assistant.constants import PlaybackMethod
from music_assistant.controllers.player_queues.helpers import get_playback_speed
from music_assistant.models.music_provider import MusicProvider
from music_assistant.models.player_protocol import PlayerProtocol
from music_assistant.providers.teddycloud.provider import ruid_to_uid

from .constants import (
    BOX_STATE_PAUSED,
    BOX_STATE_PLAYING,
    BOX_STATE_PREPARING,
    DEFAULT_BITRATE_KBPS,
    MAX_VOLUME_STEP,
    POLL_INTERVAL_IDLE,
    POLL_INTERVAL_PLAYING,
    REMOTE_PATH,
    SETTING_BITRATE,
    SETTINGS_GET_PATH,
    SOURCE_FIGURE,
    START_GRACE_SECONDS,
    STATUS_PATH,
    STATUS_REFRESH_INTERVAL,
    TAF_BLOCK_SIZE,
)
from .errors import TeddyCloudApiError

if TYPE_CHECKING:
    from music_assistant_models.media_items import MediaItemType
    from music_assistant_models.queue_item import QueueItem

    from .provider import TeddyCloudCfwProvider

# How long to wait for a box to stop what it plays before it can start something else.
STOP_TIMEOUT = 10.0
STOP_POLL_INTERVAL = 0.5
# The box refuses a play command while it is still busy, for example with the download of
# what it played before: how long to wait for its answer, and how often to try again.
PLAY_RESULT_TIMEOUT = 5.0
PLAY_ATTEMPTS = 4
PLAY_RETRY_DELAY = 1.5
# The command number of play, and the answer of a box that cannot start now, in its result.
CFW_COMMAND_PLAY = 71
PLAY_RESULT_REFUSED = 1
# the queue items read at once when checking a whole queue
QUEUE_PAGE_SIZE = 200


class TonieboxPlayer(PlayerProtocol):
    """
    A Toniebox with the custom firmware, controlled through teddyCloud.

    The box plays a tonie of the teddyCloud library itself, by its RUID. Anything else it
    plays through a hidden tonie of its own whose source teddyCloud streams from Music
    Assistant, as long as it does not come from a streaming service.
    """

    _attr_needs_poll = True

    def __init__(
        self, provider: TeddyCloudCfwProvider, protocol_id: str, box: dict[str, Any]
    ) -> None:
        """
        Initialize the player of one box.

        :param provider: The provider of the box.
        :param protocol_id: The id of the player's protocol object.
        :param box: The entry of the box in teddyCloud's list of boxes.
        """
        super().__init__(provider, protocol_id)
        self.boxes_provider = provider
        self.box_id = str(box["id"])
        self._attr_name = str(box.get("boxName") or box.get("commonName") or self.box_id)
        platform = str(box.get("platform") or "").upper()
        self._attr_device_info = DeviceInfo(
            model=f"Toniebox ({platform})" if platform else "Toniebox",
            manufacturer="tonies",
            software_version=str(box.get("version") or "") or None,
        )
        self._attr_supported_features = {
            PlayerFeature.PLAY_MEDIA,
            PlayerFeature.PAUSE,
            PlayerFeature.VOLUME_SET,
            PlayerFeature.VOLUME_MUTE,
            PlayerFeature.NEXT_PREVIOUS,
        }
        self._attr_source_list = [
            PlayerSource(
                id=SOURCE_FIGURE,
                name="Toniebox",
                passive=True,
                can_play_pause=True,
                can_next_previous=True,
                can_seek=False,
            )
        ]
        self._attr_available = bool(box.get("online"))
        # the RUID and media of what Music Assistant started on the box
        self._started_ruid: str | None = None
        self._started_media: PlayerMedia | None = None
        # when the play command was sent, until the box reported the started RUID
        self._started_at: float | None = None
        # the seconds of audio per TAF block of what the box plays, by RUID
        self._block_seconds: dict[str, float | None] = {}
        self._figure_media: PlayerMedia | None = None
        # the queue whose continuous stream Music Assistant started on the box
        self._flow_queue_id: str | None = None
        # the box has no mute: muting sets its volume to step 0, this is the step to restore
        self._step_before_mute: int | None = None
        self._attr_volume_muted = False
        self._status_requested_at = 0.0

    @property
    def poll_interval(self) -> int:
        """Return the seconds between two polls of the box's status."""
        if self._attr_playback_state == PlaybackState.PLAYING:
            return POLL_INTERVAL_PLAYING
        return POLL_INTERVAL_IDLE

    @property
    def playback_methods(self) -> set[PlaybackMethod]:
        """
        Return the playback methods the box can play a queue with.

        Track by track checks each item before the box plays it. A continuous stream holds
        every item of the queue, so it starts only when none of them comes from a streaming
        service, and stops when one is added.
        """
        return {PlaybackMethod.TRACK_BY_TRACK, PlaybackMethod.CONTINUOUS}

    @property
    def default_playback_method(self) -> PlaybackMethod:
        """Return the playback method to use when the user picked none."""
        return PlaybackMethod.TRACK_BY_TRACK

    async def poll(self) -> None:
        """Read the box's status from teddyCloud."""
        try:
            payload = await self.boxes_provider.api_json(
                "GET", STATUS_PATH, params={"overlay": self.box_id}
            )
        except TeddyCloudApiError as err:
            self.logger.debug("Could not read the status of %s: %s", self.display_name, err)
            self._attr_available = False
            self.update_state()
            return
        await self._apply_status(payload)
        self.update_state()
        await self._refresh_status_if_old(payload)

    async def play(self) -> None:
        """Continue the paused box."""
        await self._send_command("continue")

    async def pause(self) -> None:
        """Pause the box."""
        await self._send_command("pause")

    @property
    def flow_queue_id(self) -> str | None:
        """Return the queue whose continuous stream the box plays, None outside one."""
        return self._flow_queue_id

    async def stop(self) -> None:
        """Stop the box."""
        await self._send_command("stop")
        self._started_ruid = None
        self._flow_queue_id = None
        self._attr_playback_state = PlaybackState.IDLE
        self.update_state()

    async def next_track(self) -> None:
        """Go to the next chapter of what the box plays."""
        await self._send_command("next")

    async def previous_track(self) -> None:
        """Go to the previous chapter of what the box plays."""
        await self._send_command("prev")

    async def volume_set(self, volume_level: int) -> None:
        """
        Set the volume of the box.

        :param volume_level: The volume from 0 to 100; the box has 16 steps.
        """
        step = round(volume_level * MAX_VOLUME_STEP / 100)
        await self._send_command("volume", volume=step)
        self._apply_volume_step(step)
        self.update_state()

    async def volume_mute(self, muted: bool) -> None:
        """
        Mute or unmute the box.

        :param muted: Whether the box should be muted.
        """
        if muted == self._attr_volume_muted:
            return
        if muted:
            step_before_mute = round((self._attr_volume_level or 0) * MAX_VOLUME_STEP / 100)
            await self._send_command("volume", volume=0)
            self._step_before_mute = step_before_mute
            self._apply_volume_step(0)
        else:
            step = self._step_before_mute or 1
            await self._send_command("volume", volume=step)
            self._apply_volume_step(step)
        self.update_state()

    async def play_media(self, media: PlayerMedia) -> None:
        """
        Play a queue item on the box.

        :param media: The item to play.
        """
        teddycloud = self.boxes_provider.teddycloud
        queue_item = self._queue_item_of(media)
        media_item = queue_item.media_item if queue_item else None
        tonie_id = self._tonie_of(media_item, teddycloud.instance_id)
        block_seconds: float | None
        if self.flow_mode:
            # one stream of the whole queue, tonies included
            await self._check_queue_streamable(media)
            target = {"url": await self.mass.streams.resolve_stream_url(self.protocol_id, media)}
            block_seconds = await self._stream_block_seconds()
        elif tonie_id and get_playback_speed(queue_item) == 1.0:
            # the box plays its own copy of the tonie at normal speed: a tonie at another
            # speed goes through the stream tonie, which Music Assistant delivers at that speed
            target = {"ruid": await teddycloud.get_tonie_ruid(tonie_id)}
            block_seconds = await teddycloud.get_seconds_per_block(tonie_id)
        else:
            self._check_streamable(media, media_item)
            # teddyCloud plays the stream through a new hidden stream tonie of its own each time
            target = {"url": await self.mass.streams.resolve_stream_url(self.protocol_id, media)}
            block_seconds = await self._stream_block_seconds()
        await self._wait_until_stopped()
        ruid = await self._play_on_box(target)
        self._block_seconds[ruid] = block_seconds
        self._started_ruid = ruid
        self._started_media = media
        self._flow_queue_id = media.source_id if self.flow_mode else None
        self._started_at = time.time()
        self._attr_current_media = media
        self._attr_active_source = None
        self._attr_playback_state = PlaybackState.PLAYING
        self._attr_elapsed_time = 0
        self._attr_elapsed_time_last_updated = time.time()
        self.update_state()

    async def check_flow_queue(self) -> None:
        """Stop the continuous stream of the queue when an item of a streaming service joined it."""
        queue_id = self._flow_queue_id
        if queue_id is None:
            return
        name = await self._streaming_item_in_queue(queue_id)
        if name is None:
            return
        self.logger.warning(
            "%s stops its continuous stream: %s comes from a streaming service",
            self.display_name,
            name,
        )
        self._flow_queue_id = None
        await self.mass.player_queues.stop(queue_id)

    async def _apply_status(self, payload: dict[str, Any]) -> None:
        """
        Take over the state the box reported to teddyCloud.

        :param payload: The answer of teddyCloud's status endpoint for the box.
        """
        self._attr_available = bool(payload.get("online") and payload.get("remote"))
        status = payload.get("status")
        if not isinstance(status, dict):
            return
        state = status.get("state")
        if state in (BOX_STATE_PLAYING, BOX_STATE_PREPARING):
            self._attr_playback_state = PlaybackState.PLAYING
        elif state == BOX_STATE_PAUSED:
            self._attr_playback_state = PlaybackState.PAUSED
        else:
            self._attr_playback_state = PlaybackState.IDLE
        if isinstance(status.get("volume"), int):
            self._apply_volume_step(status["volume"])
        if self._attr_playback_state == PlaybackState.IDLE:
            if self._attr_active_source == SOURCE_FIGURE:
                self._attr_active_source = None
                self._attr_current_media = None
            return
        ruid = str(status.get("ruid") or "").lower()
        if ruid and ruid == self._started_ruid:
            self._started_at = None
            self._attr_active_source = None
            self._attr_current_media = self._started_media
        elif ruid and self._reports_before_start():
            # the box reported what it played before the play command, not a figure
            return
        elif ruid:
            # a figure on the box, or something started outside Music Assistant
            self._started_ruid = None
            self._started_at = None
            self._attr_active_source = SOURCE_FIGURE
            self._attr_current_media = await self._media_of_figure(ruid)
        self._apply_position(status, ruid)

    def _apply_volume_step(self, step: int) -> None:
        """
        Take over the volume step of the box; any step above 0 ends a mute.

        :param step: The volume step of the box, 0 to 15.
        """
        self._attr_volume_level = round(step * 100 / MAX_VOLUME_STEP)
        if step > 0:
            self._step_before_mute = None
        self._attr_volume_muted = self._step_before_mute is not None

    def _reports_before_start(self) -> bool:
        """Return whether the box may still report what it played before the last play command."""
        return self._started_at is not None and time.time() - self._started_at < START_GRACE_SECONDS

    def _apply_position(self, status: dict[str, Any], ruid: str) -> None:
        """
        Turn the block position the box reported into the elapsed time.

        :param status: The status record of the box.
        :param ruid: The RUID of what the box plays.
        """
        block_seconds = self._block_seconds.get(ruid)
        position = status.get("position")
        if not block_seconds or not isinstance(position, int):
            return
        # the position counts the blocks read, the header block of the TAF included
        self._attr_elapsed_time = max(0, position - 1) * block_seconds
        reported_at = status.get("time")
        if self._attr_playback_state == PlaybackState.PLAYING and isinstance(
            reported_at, int | float
        ):
            self._attr_elapsed_time_last_updated = float(reported_at)
        else:
            self._attr_elapsed_time_last_updated = time.time()

    async def _refresh_status_if_old(self, payload: dict[str, Any]) -> None:
        """
        Ask a playing box for a new status record when the last one is old.

        :param payload: The answer of teddyCloud's status endpoint for the box.
        """
        if self._attr_playback_state != PlaybackState.PLAYING or not self._attr_available:
            return
        status = payload.get("status")
        reported_at = status.get("time") if isinstance(status, dict) else None
        now = time.time()
        if isinstance(reported_at, int | float) and now - reported_at < STATUS_REFRESH_INTERVAL:
            return
        if now - self._status_requested_at < STATUS_REFRESH_INTERVAL:
            return
        self._status_requested_at = now
        try:
            await self.boxes_provider.api_request(
                "POST", REMOTE_PATH, params={"overlay": self.box_id}, json={"command": "status"}
            )
        except TeddyCloudApiError as err:
            self.logger.debug("Could not ask %s for its status: %s", self.display_name, err)

    async def _media_of_figure(self, ruid: str) -> PlayerMedia:
        """
        Return the media of a tonie the box plays without Music Assistant.

        :param ruid: The RUID of the tonie.
        """
        if self._figure_media is not None and self._figure_media.uri.endswith(ruid):
            return self._figure_media
        uid = ruid_to_uid(ruid)
        media = PlayerMedia(uri=f"teddycloud://{ruid}", media_type=MediaType.AUDIOBOOK, title=uid)
        teddycloud = self.boxes_provider.teddycloud
        try:
            audiobook = await teddycloud.get_audiobook(uid)
        except MediaNotFoundError:
            self._block_seconds[ruid] = None
        else:
            media.title = audiobook.name
            media.artist = audiobook.publisher
            media.duration = audiobook.duration
            if audiobook.image:
                media.image_url = self.mass.metadata.get_image_url(audiobook.image)
            self._block_seconds[ruid] = await teddycloud.get_seconds_per_block(uid)
        self._figure_media = media
        return media

    def _queue_item_of(self, media: PlayerMedia) -> QueueItem | None:
        """
        Return the queue item to play.

        :param media: The item to play.
        """
        if not media.source_id or not media.queue_item_id:
            return None
        return self.mass.player_queues.get_item(media.source_id, media.queue_item_id)

    @staticmethod
    def _tonie_of(media_item: MediaItemType | None, teddycloud_instance_id: str) -> str | None:
        """
        Return the item id of the tonie a media item is in the teddyCloud library, if it is one.

        :param media_item: The media item to play.
        :param teddycloud_instance_id: The instance id of the linked teddyCloud provider.
        """
        if media_item is None or media_item.media_type != MediaType.AUDIOBOOK:
            return None
        if media_item.provider == teddycloud_instance_id:
            return media_item.item_id
        for mapping in media_item.provider_mappings:
            if mapping.provider_instance == teddycloud_instance_id and mapping.available:
                return mapping.item_id
        return None

    def _check_streamable(self, media: PlayerMedia, media_item: MediaItemType | None) -> None:
        """
        Refuse an item that comes, or may come, from a streaming service.

        teddyCloud keeps what it streams to a box in a file, so only audio that is no
        streaming service's goes that way: podcast feeds and the user's own files.

        :param media: The item to play.
        :param media_item: Its media item.
        :raises PlayerCommandFailed: When the item may come from a streaming service.
        """
        if media.media_type == MediaType.ANNOUNCEMENT or self._is_streamable(media_item):
            return
        name = media.title or (media_item.name if media_item else media.uri)
        raise self._not_streamable(name)

    def _is_streamable(self, media_item: MediaItemType | None) -> bool:
        """
        Return whether a media item comes from no streaming service, on any of its mappings.

        :param media_item: The media item, None when it is not known.
        """
        mappings = [m for m in media_item.provider_mappings if m.available] if media_item else []
        providers = [self.mass.get_provider(m.provider_instance) for m in mappings]
        return bool(providers) and all(
            isinstance(p, MusicProvider) and not p.is_streaming_provider for p in providers
        )

    async def _check_queue_streamable(self, media: PlayerMedia) -> None:
        """
        Refuse a continuous stream of a queue that holds an item of a streaming service.

        :param media: The start of the continuous stream.
        :raises PlayerCommandFailed: When an item of the queue may come from a streaming service.
        """
        if media.source_id is None:
            raise self._not_streamable(media.title or media.uri)
        name = await self._streaming_item_in_queue(media.source_id)
        if name is not None:
            raise self._not_streamable(name)

    async def _streaming_item_in_queue(self, queue_id: str) -> str | None:
        """
        Return the name of an item of the queue that may come from a streaming service.

        :param queue_id: The id of the queue.
        """
        offset = 0
        while items := self.mass.player_queues.items(
            queue_id, limit=QUEUE_PAGE_SIZE, offset=offset
        ):
            for item in items:
                if item.media_type != MediaType.ANNOUNCEMENT and not self._is_streamable(
                    item.media_item
                ):
                    return item.name
            offset += len(items)
            await asyncio.sleep(0)
        return None

    def _not_streamable(self, name: str) -> PlayerCommandFailed:
        """
        Return the error for an item the box does not stream.

        :param name: The name of the item.
        """
        return PlayerCommandFailed(
            f"{self.display_name} only streams podcast feeds and your own files: {name}",
            translation_key="not_streamable",
            translation_owner=self.boxes_provider.translation_owner,
            translation_args=[self.display_name, name],
        )

    async def _stream_block_seconds(self) -> float:
        """Return the seconds of audio per TAF block of a stream teddyCloud encodes for the box."""
        try:
            bitrate = int(
                await self.boxes_provider.api_request(
                    "GET", f"{SETTINGS_GET_PATH}{SETTING_BITRATE}", params={"overlay": self.box_id}
                )
            )
        except TeddyCloudApiError, ValueError:
            bitrate = DEFAULT_BITRATE_KBPS
        return TAF_BLOCK_SIZE * 8 / ((bitrate or DEFAULT_BITRATE_KBPS) * 1000)

    async def _wait_until_stopped(self) -> None:
        """Stop what the box plays: it starts nothing else while it plays."""
        if self._attr_playback_state == PlaybackState.IDLE:
            return
        await self._send_command("stop")
        deadline = time.monotonic() + STOP_TIMEOUT
        while time.monotonic() < deadline:
            await asyncio.sleep(STOP_POLL_INTERVAL)
            payload = await self.boxes_provider.api_json(
                "GET", STATUS_PATH, params={"overlay": self.box_id}
            )
            status = payload.get("status")
            state = status.get("state") if isinstance(status, dict) else None
            if state not in (BOX_STATE_PLAYING, BOX_STATE_PAUSED, BOX_STATE_PREPARING):
                return
        raise self._command_failed("box_busy", "The box did not stop what it plays")

    async def _play_on_box(self, target: dict[str, str]) -> str:
        """
        Start a tonie or a stream on the box, again when the box refuses because it is busy.

        :param target: The ruid of a tonie, or the url of a stream.
        :return: The RUID the box plays; teddyCloud names the stream tonie of a url.
        :raises PlayerCommandFailed: When the box keeps refusing to play, or teddyCloud does
            not let this login stream to it.
        """
        for attempt in range(PLAY_ATTEMPTS):
            last_result = await self._last_result()
            try:
                answer = await self._send_command("play", **target)
            except PlayerCommandFailed as err:
                if "url" in target and isinstance(err.__cause__, TeddyCloudApiError):
                    if err.__cause__.status == HTTPStatus.FORBIDDEN:
                        raise self._command_failed(
                            "stream_forbidden", "Only a teddyCloud admin may stream to a box"
                        ) from err
                raise
            ruid = target.get("ruid") or str(json.loads(answer)["ruid"]).lower()
            result = await self._wait_for_play_result(last_result)
            if result != PLAY_RESULT_REFUSED:
                return ruid
            self.logger.debug(
                "%s refused to play (attempt %s), trying again", self.display_name, attempt + 1
            )
            await asyncio.sleep(PLAY_RETRY_DELAY)
        raise self._command_failed("play_refused", "The box refused to play")

    async def _last_result(self) -> dict[str, Any] | None:
        """Return the result of the last command the box answered, as teddyCloud holds it."""
        payload = await self.boxes_provider.api_json(
            "GET", STATUS_PATH, params={"overlay": self.box_id}
        )
        last_result = payload.get("lastResult")
        return last_result if isinstance(last_result, dict) else None

    async def _wait_for_play_result(self, previous: dict[str, Any] | None) -> int | None:
        """
        Return the box's answer to the play command just sent, None when it does not come.

        :param previous: The result teddyCloud held before the command was sent.
        """
        deadline = time.monotonic() + PLAY_RESULT_TIMEOUT
        while time.monotonic() < deadline:
            await asyncio.sleep(STOP_POLL_INTERVAL)
            last_result = await self._last_result()
            if (
                last_result is not None
                and last_result != previous
                and last_result.get("command") == CFW_COMMAND_PLAY
                and isinstance(last_result.get("result"), int)
            ):
                return int(last_result["result"])
        return None

    async def _send_command(self, command: str, **args: Any) -> str:
        """
        Send a remote command to the box.

        :param command: The command: pause, continue, stop, next, prev, volume or play.
        :param args: Its arguments, such as volume, ruid or url.
        :return: The text of teddyCloud's answer.
        :raises PlayerCommandFailed: When teddyCloud does not pass the command on.
        """
        try:
            return await self.boxes_provider.api_request(
                "POST",
                REMOTE_PATH,
                params={"overlay": self.box_id},
                json={"command": command, **args},
            )
        except TeddyCloudApiError as err:
            raise PlayerCommandFailed(
                f"{self.display_name}: {err.message}",
                translation_key="command_failed",
                translation_owner=self.boxes_provider.translation_owner,
                translation_args=[self.display_name, err.message],
            ) from err

    def _command_failed(self, translation_key: str, message: str) -> PlayerCommandFailed:
        """
        Return a translatable error for a command the box cannot carry out.

        :param translation_key: The key of the error in the provider's strings.
        :param message: The error in English.
        """
        return PlayerCommandFailed(
            f"{self.display_name}: {message}",
            translation_key=translation_key,
            translation_owner=self.boxes_provider.translation_owner,
            translation_args=[self.display_name],
        )
