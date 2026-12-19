"""Tests for the teddyCloud CFW player provider."""

from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.config_entries import PlayerConfig
from music_assistant_models.enums import MediaType, PlaybackState
from music_assistant_models.errors import MediaNotFoundError, PlayerCommandFailed
from music_assistant_models.media_items import Audiobook, PodcastEpisode, ProviderMapping
from music_assistant_models.player import PlayerMedia

from music_assistant.models.music_provider import MusicProvider
from music_assistant.providers.teddycloud_cfw import player as player_module
from music_assistant.providers.teddycloud_cfw.constants import (
    BOXES_PATH,
    EVENTS_PATH,
    REMOTE_PATH,
    SETTING_BITRATE,
    SETTINGS_GET_PATH,
    SOURCE_FIGURE,
    STATUS_PATH,
)
from music_assistant.providers.teddycloud_cfw.player import TonieboxPlayer
from music_assistant.providers.teddycloud_cfw.provider import TeddyCloudCfwProvider
from tests.common import MockProvider, mock_player_mass

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

BOX_ID = "box1"
TONIE_RUID = "8899aabbccddeeff"
TONIE_UID = "FF:EE:DD:CC:BB:AA:99:88"
STREAM_URL = "http://ma.local:8097/single/s1/q1/i1/toniebox_box1.flac"
# the hidden stream tonie teddyCloud names for a play of a url
STREAM_TONIE_RUID = "6a1b2c3d76697274"

Route = tuple[int, str] | Any


class FakeTeddyCloud:
    """The teddyCloud music provider as the player provider uses it, answering by route."""

    instance_id = "teddycloud_test"

    def __init__(self) -> None:
        """Initialize with no routes and no calls."""
        self.routes: dict[tuple[str, str], Route] = {}
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.get_tonie_ruid = AsyncMock(return_value=TONIE_RUID)
        self.get_seconds_per_block = AsyncMock(return_value=0.5)
        self.get_audiobook = AsyncMock(side_effect=MediaNotFoundError("unknown"))
        self.event_lines: list[str] = []

    async def api_request(self, method: str, path: str, **kwargs: Any) -> tuple[int, str]:
        """Answer a request from the routes, a value or a function of the request."""
        self.calls.append((method, path, kwargs))
        route = self.routes.get((method, path), (404, "not found"))
        return route(kwargs) if callable(route) else route

    async def api_event_lines(self, path: str) -> AsyncGenerator[str]:
        """Yield the lines of the event stream, then end it."""
        assert path == EVENTS_PATH
        for line in self.event_lines:
            yield line

    def paths(self, method: str) -> list[str]:
        """Return the paths of the requests sent with a method."""
        return [path for sent_method, path, _kwargs in self.calls if sent_method == method]

    def remote_commands(self) -> list[dict[str, Any]]:
        """Return the bodies of the remote commands sent."""
        return [
            kwargs["json"]
            for method, path, kwargs in self.calls
            if method == "POST" and path == REMOTE_PATH
        ]


class FakeBoxesProvider(MockProvider):
    """The player provider with its real API helpers over a fake teddyCloud provider."""

    api_request = TeddyCloudCfwProvider.api_request
    api_json = TeddyCloudCfwProvider.api_json

    _box_id_of_event = staticmethod(TeddyCloudCfwProvider._box_id_of_event)

    async def discover_players(self) -> None:
        """Discover the boxes with the provider's real discovery."""
        await TeddyCloudCfwProvider.discover_players(cast("TeddyCloudCfwProvider", self))

    def box_events(self) -> AsyncGenerator[tuple[str, str | None]]:
        """Return the provider's real box events over the fake event stream."""
        return TeddyCloudCfwProvider._box_events(cast("TeddyCloudCfwProvider", self))

    async def poll_boxes(self, box_id: str | None) -> None:
        """Poll the boxes with the provider's real dispatch."""
        await TeddyCloudCfwProvider._poll_boxes(cast("TeddyCloudCfwProvider", self), box_id)

    def __init__(self, mass: MagicMock) -> None:
        """Initialize with a fake teddyCloud provider."""
        super().__init__("teddycloud_cfw", instance_id="teddycloud_cfw_test", mass=mass)
        self.teddycloud = FakeTeddyCloud()
        self.registered: list[TonieboxPlayer] = []
        self.boxes: list[TonieboxPlayer] = []

    @property
    def protocols(self) -> list[TonieboxPlayer]:  # type: ignore[override]
        """Return the players of the boxes set by a test."""
        return self.boxes

    def get_protocol(self, protocol_id: str, raise_unavailable: bool = False) -> None:
        """Return no protocol: every box is new."""
        return


def _status(state: str = "idle", ruid: str = "", **values: Any) -> str:
    """Return a status answer of teddyCloud for the box as JSON text."""
    status = {"state": state, "ruid": ruid, "volume": 7, "position": 1, "time": time.time()}
    status.update(values)
    return json.dumps({"online": True, "remote": True, "status": status})


@pytest.fixture(autouse=True)
def no_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    """Do not wait for the box's answer to a play command unless a test sets it up."""
    monkeypatch.setattr(player_module, "PLAY_RESULT_TIMEOUT", 0)
    monkeypatch.setattr(player_module, "PLAY_RETRY_DELAY", 0)


@pytest.fixture
def mass() -> MagicMock:
    """Return a mocked MusicAssistant for the player."""
    mass = mock_player_mass()
    mass.config.get_base_protocol_config.return_value = PlayerConfig(
        values={}, provider="teddycloud_cfw_test", player_id=f"toniebox_{BOX_ID}"
    )
    mass.streams.resolve_stream_url = AsyncMock(return_value=STREAM_URL)
    mass.metadata.get_image_url = MagicMock(return_value="http://ma.local/image")
    return mass


@pytest.fixture
def provider(mass: MagicMock) -> FakeBoxesProvider:
    """Return the player provider over a fake teddyCloud provider that passes commands on."""
    provider = FakeBoxesProvider(mass)
    provider.teddycloud.routes[("POST", REMOTE_PATH)] = (200, "OK")
    provider.teddycloud.routes[("GET", STATUS_PATH)] = (200, _status())
    return provider


@pytest.fixture
def teddycloud(provider: FakeBoxesProvider) -> FakeTeddyCloud:
    """Return the fake teddyCloud provider of the player provider."""
    return provider.teddycloud


@pytest.fixture
def box(provider: FakeBoxesProvider) -> TonieboxPlayer:
    """Return the player of an online box."""
    entry = {"id": BOX_ID, "boxName": "Kinderzimmer", "online": True, "platform": "esp32"}
    return TonieboxPlayer(provider, f"toniebox_{BOX_ID}", entry)  # type: ignore[arg-type]


def _queue_media(
    mass: MagicMock, media_item: Any, media_type: MediaType, speed: float | None = None
) -> PlayerMedia:
    """Return the media of a queue item holding a media item, at a playback speed."""
    extra_attributes = {"playback_speed": speed} if speed else {}
    queue_item = MagicMock(media_item=media_item, extra_attributes=extra_attributes)
    mass.player_queues.get_item = MagicMock(return_value=queue_item)
    return PlayerMedia(
        uri="ignored", media_type=media_type, title="Item", source_id="q1", queue_item_id="i1"
    )


def _mapping(instance: str, item_id: str = "1") -> ProviderMapping:
    """Return an available provider mapping of an instance."""
    return ProviderMapping(item_id=item_id, provider_domain=instance, provider_instance=instance)


def _music_provider(*, streaming: bool) -> MagicMock:
    """Return a music provider that is, or is not, a streaming provider."""
    music_provider = MagicMock(spec=MusicProvider)
    music_provider.is_streaming_provider = streaming
    return music_provider


def _allow_stream(teddycloud: FakeTeddyCloud) -> None:
    """Answer the bitrate of a stream, and a play of a url with the stream tonie it gets."""
    teddycloud.routes[("GET", f"{SETTINGS_GET_PATH}{SETTING_BITRATE}")] = (200, "64")

    def remote(kwargs: dict[str, Any]) -> tuple[int, str]:
        if "url" in kwargs["json"]:
            return 200, json.dumps({"ok": True, "message": "queued", "ruid": STREAM_TONIE_RUID})
        return 200, json.dumps({"ok": True, "message": "queued"})

    teddycloud.routes[("POST", REMOTE_PATH)] = remote


# --- discovery ------------------------------------------------------------------------ #


async def test_discover_registers_boxes_with_remote_control(provider: FakeBoxesProvider) -> None:
    """Only boxes with the custom firmware that take remote commands become players."""
    boxes = [
        {"id": "cfw", "isCfw": True, "capabilities": 1 << 10, "boxName": "With remote"},
        {"id": "old", "isCfw": True, "capabilities": 1 << 3},
        {"id": "orig", "isCfw": False, "capabilities": 1 << 10},
    ]
    provider.teddycloud.routes[("GET", BOXES_PATH)] = (200, json.dumps({"boxes": boxes}))
    provider.mass.players.register = AsyncMock()

    await provider.discover_players()

    registered = [call.args[0] for call in provider.mass.players.register.await_args_list]
    assert [player.box_id for player in registered] == ["cfw"]
    assert registered[0].display_name == "With remote"


async def test_discover_without_cfw_support_registers_nothing(provider: FakeBoxesProvider) -> None:
    """With the CFW support switched off in teddyCloud, discovery logs and registers nothing."""
    provider.teddycloud.routes[("GET", BOXES_PATH)] = (403, "CFW support is switched off")
    provider.mass.players.register = AsyncMock()

    await provider.discover_players()

    provider.mass.players.register.assert_not_awaited()


# --- status events ------------------------------------------------------------------ #


async def test_box_events_name_the_box_of_each_status_record_hello_and_goodbye(
    provider: FakeBoxesProvider,
) -> None:
    """Status, hello and goodbye events yield their box; others are skipped, empty ones none."""
    provider.teddycloud.event_lines = [
        "event: keep-alive",
        'data: { "type":"keep-alive", "data":"" }',
        "",
        "event: cfw-status",
        'data: { "type":"cfw-status", "data":{"box":"box1","state":3} }',
        "",
        "event: cfw-hello",
        'data: { "type":"cfw-hello", "data":{"box":"box2","version":7,"capabilities":1024} }',
        "",
        "event: cfw-goodbye",
        'data: { "type":"cfw-goodbye", "data":{"box":"box1","reason":1} }',
        "",
        "event: cfw-status",
        'data: { "type":"cfw-status", "data":null }',
        "",
    ]

    events = [event async for event in provider.box_events()]

    assert events == [
        ("cfw-status", "box1"),
        ("cfw-hello", "box2"),
        ("cfw-goodbye", "box1"),
        ("cfw-status", None),
    ]


async def test_a_status_event_polls_only_its_box(provider: FakeBoxesProvider) -> None:
    """The player of the box named by the event is polled, and every player without a name."""
    first = TonieboxPlayer(provider, "toniebox_box1", {"id": "box1"})  # type: ignore[arg-type]
    second = TonieboxPlayer(provider, "toniebox_box2", {"id": "box2"})  # type: ignore[arg-type]
    first.poll = AsyncMock()  # type: ignore[method-assign]
    second.poll = AsyncMock()  # type: ignore[method-assign]
    provider.boxes = [first, second]

    await provider.poll_boxes("box2")

    first.poll.assert_not_awaited()
    second.poll.assert_awaited_once()

    await provider.poll_boxes(None)

    first.poll.assert_awaited_once()
    assert second.poll.await_count == 2


# --- state -------------------------------------------------------------------------- #


async def test_poll_reports_what_music_assistant_started(
    box: TonieboxPlayer, teddycloud: FakeTeddyCloud, mass: MagicMock
) -> None:
    """A box playing the tonie Music Assistant started shows its media and playing time."""
    media = _queue_media(mass, None, MediaType.AUDIOBOOK)
    box._started_ruid = TONIE_RUID
    box._started_media = media
    box._block_seconds[TONIE_RUID] = 0.5
    teddycloud.routes[("GET", STATUS_PATH)] = (
        200,
        _status("playing", TONIE_RUID.upper(), position=21, volume=15),
    )

    await box.poll()

    assert box.playback_state == PlaybackState.PLAYING
    assert box._attr_current_media is media
    assert box._attr_active_source is None
    assert box._attr_elapsed_time == 10.0
    assert box._attr_volume_level == 100


async def test_poll_keeps_the_started_media_while_the_box_reports_its_previous_tonie(
    box: TonieboxPlayer, teddycloud: FakeTeddyCloud, mass: MagicMock
) -> None:
    """A record of the tonie played before the play command is no figure on the box."""
    media = _queue_media(mass, None, MediaType.AUDIOBOOK)
    box._started_ruid = STREAM_TONIE_RUID
    box._started_media = media
    box._started_at = time.time()
    box._attr_current_media = media
    teddycloud.get_audiobook = AsyncMock()
    teddycloud.routes[("GET", STATUS_PATH)] = (200, _status("playing", TONIE_RUID.upper()))

    await box.poll()

    teddycloud.get_audiobook.assert_not_awaited()
    assert box._attr_active_source is None
    assert box._attr_current_media is media

    teddycloud.routes[("GET", STATUS_PATH)] = (200, _status("playing", STREAM_TONIE_RUID.upper()))
    await box.poll()

    assert box._started_ruid == STREAM_TONIE_RUID
    assert not box._reports_before_start()
    assert box._attr_active_source is None
    assert box._attr_current_media is media


async def test_poll_shows_a_figure_placed_on_the_box(
    box: TonieboxPlayer, teddycloud: FakeTeddyCloud
) -> None:
    """A tonie Music Assistant did not start shows as the box's own source."""
    audiobook = Audiobook(
        item_id=TONIE_UID,
        provider="teddycloud_test",
        name="The Copper Lantern",
        provider_mappings=set(),
    )
    audiobook.publisher = "Willow Hollow Tales"
    teddycloud.get_audiobook = AsyncMock(return_value=audiobook)
    teddycloud.routes[("GET", STATUS_PATH)] = (200, _status("playing", TONIE_RUID.upper()))

    await box.poll()

    teddycloud.get_audiobook.assert_awaited_once_with(TONIE_UID)
    assert box._attr_active_source == SOURCE_FIGURE
    assert box._attr_current_media is not None
    assert box._attr_current_media.title == "The Copper Lantern"
    assert box._attr_current_media.artist == "Willow Hollow Tales"


async def test_poll_marks_an_offline_box_unavailable(
    box: TonieboxPlayer, teddycloud: FakeTeddyCloud
) -> None:
    """A box teddyCloud has no log connection to is unavailable."""
    teddycloud.routes[("GET", STATUS_PATH)] = (200, '{"online": false, "remote": true}')

    await box.poll()

    assert box._attr_available is False


async def test_poll_asks_a_playing_box_for_a_new_status_when_the_last_is_old(
    box: TonieboxPlayer, teddycloud: FakeTeddyCloud
) -> None:
    """The box sends no status for its position, so an old one is asked for again."""
    teddycloud.routes[("GET", STATUS_PATH)] = (
        200,
        _status("playing", TONIE_RUID, time=time.time() - 120),
    )

    await box.poll()
    await box.poll()

    assert teddycloud.remote_commands() == [{"command": "status"}]


# --- commands ----------------------------------------------------------------------- #


async def test_volume_maps_to_the_sixteen_steps_of_the_box(
    box: TonieboxPlayer, teddycloud: FakeTeddyCloud
) -> None:
    """Music Assistant's volume 0 to 100 becomes a step 0 to 15."""
    await box.volume_set(50)

    assert teddycloud.remote_commands() == [{"command": "volume", "volume": 8}]
    assert box._attr_volume_level == 53


def _is_muted(box: TonieboxPlayer) -> bool | None:
    """Return whether the player shows the box as muted."""
    return box._attr_volume_muted


async def test_mute_sets_step_zero_and_unmute_restores_the_step(
    box: TonieboxPlayer, teddycloud: FakeTeddyCloud
) -> None:
    """The box has no mute: muting sets step 0, unmuting the step it had before."""
    await box.volume_set(60)

    await box.volume_mute(True)

    assert _is_muted(box) is True
    assert box._attr_volume_level == 0

    await box.volume_mute(False)

    assert teddycloud.remote_commands() == [
        {"command": "volume", "volume": 9},
        {"command": "volume", "volume": 0},
        {"command": "volume", "volume": 9},
    ]
    assert _is_muted(box) is False
    assert box._attr_volume_level == 60


async def test_an_ear_press_on_a_muted_box_ends_the_mute(
    box: TonieboxPlayer, teddycloud: FakeTeddyCloud
) -> None:
    """A step above 0 reported by the box, set with its ears, ends the mute."""
    await box.volume_set(60)
    await box.volume_mute(True)
    teddycloud.routes[("GET", STATUS_PATH)] = (200, _status("idle", volume=0))

    await box.poll()

    assert _is_muted(box) is True

    teddycloud.routes[("GET", STATUS_PATH)] = (200, _status("idle", volume=1))
    await box.poll()

    assert _is_muted(box) is False
    assert box._attr_volume_level == 7


async def test_a_refused_command_fails_with_teddyclouds_reason(
    box: TonieboxPlayer, teddycloud: FakeTeddyCloud
) -> None:
    """TeddyCloud's reason for not passing a command on reaches the user."""
    teddycloud.routes[("POST", REMOTE_PATH)] = (409, "the box is not online")

    with pytest.raises(PlayerCommandFailed, match="the box is not online"):
        await box.pause()


# --- play_media --------------------------------------------------------------------- #


async def test_play_media_plays_a_teddycloud_tonie_by_its_ruid(
    box: TonieboxPlayer, teddycloud: FakeTeddyCloud, mass: MagicMock
) -> None:
    """A tonie of the linked teddyCloud library plays from the box's own copy."""
    audiobook = Audiobook(
        item_id="5",
        provider="library",
        name="The Copper Lantern",
        provider_mappings={_mapping("teddycloud_test", TONIE_UID)},
    )
    media = _queue_media(mass, audiobook, MediaType.AUDIOBOOK)

    await box.play_media(media)

    teddycloud.get_tonie_ruid.assert_awaited_once_with(TONIE_UID)
    assert teddycloud.remote_commands() == [{"command": "play", "ruid": TONIE_RUID}]
    mass.streams.resolve_stream_url.assert_not_awaited()
    assert box.playback_state == PlaybackState.PLAYING
    assert box._attr_current_media is media


def _answer_plays(teddycloud: FakeTeddyCloud, results: list[int]) -> None:
    """Let the box answer each play command with the next result, the last one for good."""
    plays: list[int] = []

    def remote(kwargs: dict[str, Any]) -> tuple[int, str]:
        if kwargs["json"]["command"] == "play":
            plays.append(results[min(len(plays), len(results) - 1)])
        return 200, "OK"

    def status(_kwargs: dict[str, Any]) -> tuple[int, str]:
        payload = json.loads(_status())
        if plays:
            payload["lastResult"] = {"command": 71, "result": plays[-1], "time": len(plays)}
        return 200, json.dumps(payload)

    teddycloud.routes[("POST", REMOTE_PATH)] = remote
    teddycloud.routes[("GET", STATUS_PATH)] = status


async def test_play_media_tries_again_when_the_box_is_still_busy(
    box: TonieboxPlayer,
    teddycloud: FakeTeddyCloud,
    mass: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A box that refuses the play command while it is busy gets it once more."""
    monkeypatch.setattr(player_module, "PLAY_RESULT_TIMEOUT", 5)
    monkeypatch.setattr(player_module, "STOP_POLL_INTERVAL", 0)
    _answer_plays(teddycloud, [1, 0])
    audiobook = Audiobook(
        item_id=TONIE_UID,
        provider="teddycloud_test",
        name="The Copper Lantern",
        provider_mappings={_mapping("teddycloud_test", TONIE_UID)},
    )

    await box.play_media(_queue_media(mass, audiobook, MediaType.AUDIOBOOK))

    assert teddycloud.remote_commands() == [{"command": "play", "ruid": TONIE_RUID}] * 2
    assert box.playback_state == PlaybackState.PLAYING


async def test_play_media_fails_when_the_box_keeps_refusing(
    box: TonieboxPlayer,
    teddycloud: FakeTeddyCloud,
    mass: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A box that refuses every attempt, such as one with a figure on it, fails the play."""
    monkeypatch.setattr(player_module, "PLAY_RESULT_TIMEOUT", 5)
    monkeypatch.setattr(player_module, "STOP_POLL_INTERVAL", 0)
    _answer_plays(teddycloud, [1])
    audiobook = Audiobook(
        item_id=TONIE_UID,
        provider="teddycloud_test",
        name="The Copper Lantern",
        provider_mappings={_mapping("teddycloud_test", TONIE_UID)},
    )

    with pytest.raises(PlayerCommandFailed) as err:
        await box.play_media(_queue_media(mass, audiobook, MediaType.AUDIOBOOK))

    assert err.value.translation_key == "play_refused"
    assert len(teddycloud.remote_commands()) == player_module.PLAY_ATTEMPTS


async def test_play_media_streams_a_tonie_at_another_speed(
    box: TonieboxPlayer, teddycloud: FakeTeddyCloud, mass: MagicMock
) -> None:
    """The box has no speed of its own, so a faster tonie comes as Music Assistant's stream."""
    _allow_stream(teddycloud)
    audiobook = Audiobook(
        item_id=TONIE_UID,
        provider="teddycloud_test",
        name="The Copper Lantern",
        provider_mappings={_mapping("teddycloud_test", TONIE_UID)},
    )
    mass.get_provider = MagicMock(return_value=_music_provider(streaming=False))
    media = _queue_media(mass, audiobook, MediaType.AUDIOBOOK, speed=1.5)

    await box.play_media(media)

    teddycloud.get_tonie_ruid.assert_not_awaited()
    mass.streams.resolve_stream_url.assert_awaited_once()
    assert teddycloud.remote_commands() == [{"command": "play", "url": STREAM_URL}]


async def test_play_media_streams_a_podcast_feed_through_a_stream_tonie(
    box: TonieboxPlayer, teddycloud: FakeTeddyCloud, mass: MagicMock
) -> None:
    """An item of no streaming service plays as a url, through the stream tonie teddyCloud names."""
    _allow_stream(teddycloud)
    episode = PodcastEpisode(
        item_id="ep1",
        provider="podcastfeed_1",
        name="Episode",
        provider_mappings={_mapping("podcastfeed_1", "ep1")},
        position=1,
        podcast=MagicMock(),
    )
    mass.get_provider = MagicMock(return_value=_music_provider(streaming=False))
    media = _queue_media(mass, episode, MediaType.PODCAST_EPISODE)

    await box.play_media(media)

    assert teddycloud.remote_commands() == [{"command": "play", "url": STREAM_URL}]
    assert box._started_ruid == STREAM_TONIE_RUID
    # 64 kbit/s: a block of 4096 bytes holds 0.512 seconds
    assert box._block_seconds[STREAM_TONIE_RUID] == pytest.approx(0.512)


async def test_play_media_refuses_an_item_of_a_streaming_service(
    box: TonieboxPlayer, teddycloud: FakeTeddyCloud, mass: MagicMock
) -> None:
    """TeddyCloud keeps a stream in a file, so nothing of a streaming service goes that way."""
    _allow_stream(teddycloud)
    episode = PodcastEpisode(
        item_id="ep1",
        provider="library",
        name="Episode",
        provider_mappings={_mapping("podcastfeed_1", "ep1"), _mapping("spotify_1", "sp1")},
        position=1,
        podcast=MagicMock(),
    )
    mass.get_provider = MagicMock(
        side_effect=lambda instance: _music_provider(streaming=instance == "spotify_1")
    )
    media = _queue_media(mass, episode, MediaType.PODCAST_EPISODE)

    with pytest.raises(PlayerCommandFailed, match="only streams podcast feeds"):
        await box.play_media(media)

    assert teddycloud.calls == []
    mass.streams.resolve_stream_url.assert_not_awaited()


async def test_play_media_refuses_an_item_without_a_media_item(
    box: TonieboxPlayer, teddycloud: FakeTeddyCloud
) -> None:
    """An item whose origin is unknown is not streamed."""
    media = PlayerMedia(uri="http://somewhere/stream.mp3", media_type=MediaType.TRACK)

    with pytest.raises(PlayerCommandFailed):
        await box.play_media(media)

    assert teddycloud.remote_commands() == []


async def test_play_media_needs_an_admin_to_stream(
    box: TonieboxPlayer, teddycloud: FakeTeddyCloud, mass: MagicMock
) -> None:
    """Only a teddyCloud admin may play a url on a box."""
    _allow_stream(teddycloud)
    teddycloud.routes[("POST", REMOTE_PATH)] = (403, "only an admin may play a URL")
    mass.get_provider = MagicMock(return_value=_music_provider(streaming=False))
    track = MagicMock(provider_mappings={_mapping("filesystem_1")}, media_type=MediaType.TRACK)

    with pytest.raises(PlayerCommandFailed) as err:
        await box.play_media(_queue_media(mass, track, MediaType.TRACK))

    assert err.value.translation_key == "stream_forbidden"


def _flow_queue(mass: MagicMock, *instances: str) -> None:
    """Hold one queue item per music provider instance in the queue, and play it continuously."""
    items = [
        MagicMock(media_type=MediaType.TRACK, media_item=MagicMock(provider_mappings={_mapping(i)}))
        for i in instances
    ]
    for item, instance in zip(items, instances, strict=True):
        item.name = f"Track of {instance}"
    mass.player_queues.items = MagicMock(
        side_effect=lambda _queue_id, limit=500, offset=0: items[offset : offset + limit]
    )
    mass.player_queues.stop = AsyncMock()
    mass.get_provider = MagicMock(
        side_effect=lambda instance: _music_provider(streaming=instance == "spotify_1")
    )


@pytest.fixture
def flow_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let the box play a queue as one continuous stream."""
    monkeypatch.setattr(TonieboxPlayer, "flow_mode", property(lambda _self: True))


@pytest.mark.usefixtures("flow_mode")
async def test_continuous_stream_plays_the_whole_queue_as_a_url(
    box: TonieboxPlayer, teddycloud: FakeTeddyCloud, mass: MagicMock
) -> None:
    """A continuous stream holds tonies too, so it never plays one by its RUID."""
    _allow_stream(teddycloud)
    _flow_queue(mass, "teddycloud_test", "filesystem_1", "podcastfeed_1")
    audiobook = Audiobook(
        item_id=TONIE_UID,
        provider="teddycloud_test",
        name="The Copper Lantern",
        provider_mappings={_mapping("teddycloud_test", TONIE_UID)},
    )

    await box.play_media(_queue_media(mass, audiobook, MediaType.AUDIOBOOK))

    teddycloud.get_tonie_ruid.assert_not_awaited()
    assert teddycloud.remote_commands() == [{"command": "play", "url": STREAM_URL}]
    assert box.flow_queue_id == "q1"


@pytest.mark.usefixtures("flow_mode")
async def test_continuous_stream_refuses_a_queue_with_an_item_of_a_streaming_service(
    box: TonieboxPlayer, teddycloud: FakeTeddyCloud, mass: MagicMock
) -> None:
    """Every item of the queue goes into the stream, so every item is checked first."""
    _allow_stream(teddycloud)
    _flow_queue(mass, "filesystem_1", "spotify_1")
    track = MagicMock(provider_mappings={_mapping("filesystem_1")}, media_type=MediaType.TRACK)

    with pytest.raises(PlayerCommandFailed, match="Track of spotify_1"):
        await box.play_media(_queue_media(mass, track, MediaType.TRACK))

    assert teddycloud.remote_commands() == []
    mass.streams.resolve_stream_url.assert_not_awaited()


@pytest.mark.usefixtures("flow_mode")
async def test_continuous_stream_stops_when_an_item_of_a_streaming_service_joins(
    box: TonieboxPlayer, teddycloud: FakeTeddyCloud, mass: MagicMock
) -> None:
    """The queue stops before the stream reaches an item of a streaming service added later."""
    _allow_stream(teddycloud)
    _flow_queue(mass, "filesystem_1")
    track = MagicMock(provider_mappings={_mapping("filesystem_1")}, media_type=MediaType.TRACK)
    await box.play_media(_queue_media(mass, track, MediaType.TRACK))

    await box.check_flow_queue()
    mass.player_queues.stop.assert_not_awaited()

    _flow_queue(mass, "filesystem_1", "spotify_1")
    await box.check_flow_queue()

    mass.player_queues.stop.assert_awaited_once_with("q1")
    assert box.flow_queue_id is None


async def test_play_media_stops_a_playing_box_first(
    box: TonieboxPlayer,
    teddycloud: FakeTeddyCloud,
    mass: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The box starts nothing while it plays, so it is stopped and awaited first."""
    monkeypatch.setattr(player_module, "STOP_POLL_INTERVAL", 0)
    box._attr_playback_state = PlaybackState.PLAYING
    answers = [_status("playing", TONIE_RUID), _status("idle")]
    teddycloud.routes[("GET", STATUS_PATH)] = lambda _kwargs: (
        200,
        answers.pop(0) if len(answers) > 1 else answers[0],
    )
    audiobook = Audiobook(
        item_id=TONIE_UID, provider="teddycloud_test", name="Tonie", provider_mappings=set()
    )
    media = _queue_media(mass, audiobook, MediaType.AUDIOBOOK)

    await box.play_media(media)

    assert teddycloud.remote_commands() == [
        {"command": "stop"},
        {"command": "play", "ruid": TONIE_RUID},
    ]
