"""Constants for the teddyCloud CFW player provider."""

from __future__ import annotations

from typing import Final

# The setup value naming the teddyCloud music provider instance whose connection is used.
CONF_TEDDYCLOUD_INSTANCE: Final[str] = "teddycloud_instance"

# The CFW web API of teddyCloud with support for the Toniebox custom firmware
# (https://github.com/Oaradla/teddycloud_cfw).
BOXES_PATH: Final[str] = "/api/cfw/boxes"
STATUS_PATH: Final[str] = "/api/cfw/status"
REMOTE_PATH: Final[str] = "/api/cfw/remote"
SETTINGS_GET_PATH: Final[str] = "/api/settings/get/"

# The capability bit a box reports when its firmware takes remote commands.
CAPABILITY_REMOTE: Final[int] = 1 << 10

# A box sets its volume in steps 0 to 15.
MAX_VOLUME_STEP: Final[int] = 15

# The box reports its position in blocks of the TAF it plays.
TAF_BLOCK_SIZE: Final[int] = 4096

# Seconds after which the player asks a playing box for a new status record: the box sends
# one by itself only when its state, tonie, chapter or volume changes, not for its position.
STATUS_REFRESH_INTERVAL: Final[int] = 60
# seconds after a play command in which the box may still report what it played before
START_GRACE_SECONDS: Final[int] = 20

# The teddyCloud setting of the bitrate a stream is encoded in for the box (per box).
SETTING_BITRATE: Final[str] = "encode.bitrate"
DEFAULT_BITRATE_KBPS: Final[int] = 96

# The source of a box that plays a figure placed on it, rather than what Music Assistant
# started.
SOURCE_FIGURE: Final[str] = "toniebox"

# The box states of the status record.
BOX_STATE_PLAYING: Final[str] = "playing"
BOX_STATE_PAUSED: Final[str] = "paused"
BOX_STATE_PREPARING: Final[str] = "preparing"

# teddyCloud's event stream, and its events for a new status record of a box, for a box that
# connected and for a box that goes off or restarts
EVENTS_PATH: Final[str] = "/api/sse"
EVENT_BOX_STATUS: Final[str] = "cfw-status"
EVENT_BOX_HELLO: Final[str] = "cfw-hello"
EVENT_BOX_GOODBYE: Final[str] = "cfw-goodbye"
# seconds between two polls of a box, while it plays and otherwise: a change on the box comes
# with teddyCloud's events, the polls only catch a box that went offline and keep the position
POLL_INTERVAL_PLAYING: Final[int] = 30
POLL_INTERVAL_IDLE: Final[int] = 60
# seconds before following the event stream again after it broke
EVENTS_RECONNECT_DELAY: Final[int] = 10
