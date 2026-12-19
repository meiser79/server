# teddyCloud CFW

A player provider for Tonieboxes (first generation) that run the [custom firmware](https://github.com/Oaradla/Hackiebox1_CFW) and are connected to a [teddyCloud with CFW support](https://github.com/Oaradla/teddycloud_cfw). Each such box that takes remote commands becomes a player.

## Connection

The provider has no server or login of its own. Its setup picks a teddyCloud music provider instance (`depends_on: teddycloud`), and every request goes through that instance's `api_request`, with its server URL and its login (the token is renewed there when teddyCloud asks for it again). When that instance is unloaded, this provider is unloaded with it.

The box itself is never reached directly. teddyCloud keeps a second connection to each box with the custom firmware (the log connection) and offers its web API on top:

| Endpoint | Use |
| --- | --- |
| `GET /api/cfw/boxes` | the boxes; a box with `isCfw` and the remote capability bit (`1 << 10`) becomes a player |
| `GET /api/cfw/status?overlay=<box id>` | the last status record of the box: state, RUID, chapter, block position, volume step, battery |
| `POST /api/cfw/remote?overlay=<box id>` | a command: `pause`, `continue`, `stop`, `next`, `prev`, `volume` (0 to 15), `play` (`ruid`, or `url` of a stream), `status` |
| `GET /api/settings/get/encode.bitrate?overlay=<box id>` | the bitrate teddyCloud encodes a stream in for the box |

A command answered with 200 is queued for the box; teddyCloud refuses it (409) while the box is offline or its remote control is switched off.

## State

The provider follows teddyCloud's event stream (`/api/sse`): for each new status record of a box (`cfw-status`) it polls that box at once, so a change made on the box, such as the volume set with its ears, shows without delay. When a box connects (`cfw-hello`) it is polled too, and a box without a player yet starts a discovery. A firmware that says goodbye before it switches off or restarts (`cfw-goodbye`) gets its box polled as well, and teddyCloud then reports it offline at once. A user who is no admin gets these events without the box id, and then every box is polled. Besides that, the player is polled every 30 seconds while the box plays, otherwise every 60, to catch a box that went offline without a goodbye, such as one with an empty battery or out of Wi-Fi range. The box sends a status record by itself only when its state, tonie, chapter or volume changes, never for its position, so the player asks a playing box for a new record once the last one is a minute old. The record's position counts the 4096-byte TAF blocks the box has read, the header block included; it becomes a playing time with the seconds per block:

- for a tonie of the teddyCloud library, from its TAF header (the start of its last chapter divided by that chapter's block), read once and cached by the music provider,
- for a stream, from the Opus bitrate teddyCloud encodes it in.

The box has 16 volume steps and no mute of its own: muting sets step 0 and unmuting restores the step it had before, and a step above 0 set with the ears ends the mute.

What the box plays without Music Assistant, such as a figure placed on it, shows as the source `toniebox`: pause, continue and the chapter buttons then act on the box. Right after a play command the box can still report the tonie it played before, so until it reports the started one, for at most 20 seconds, another tonie is not taken for a figure.

## Playback

The box cannot play an audio stream of Music Assistant directly; it only plays the content teddyCloud gives it for a tag's RUID. The player plays track by track, so each queue item is checked on its own:

1. **A tonie of the linked teddyCloud library** (an audiobook of that instance, or a library item mapped to it) is played by its RUID. The box plays its own copy, with its own resume and chapters. The box has no playback speed of its own, so a tonie set to another speed goes the second way: Music Assistant delivers its stream at that speed.
2. **Anything else** is played with `play` and the stream URL of the queue item. teddyCloud creates a hidden stream tonie for it, with a new RUID each time (ending in `76697274`, as its virtual tonies of library files) that its answer names, and deletes the one of the box's previous play. The box never holds an older copy under that RUID, so it plays the stream from its start, also after a skip, a seek or a change of the playback speed, which all start the stream anew. teddyCloud encodes the stream with ffmpeg into a TAF while the box loads it.

teddyCloud keeps such a stream in a file (`<content>.stream`) in its content folder, where anyone with access to teddyCloud's data can read it (the box also keeps it on its SD card, which can only be reached by taking the box apart). Music Assistant's usage policy does not allow decoded audio of a streaming service to be written to disk, so the second way takes only items whose every available provider mapping is of a music provider that is no streaming provider (`is_streaming_provider` is false): podcast feeds and the user's own files (filesystem, Plex, Jellyfin, Subsonic, ...). Anything else is refused with an error. Leave this check in place.

A stream needs a teddyCloud admin as the login of the music provider when the web login is on: only an admin may play a URL.

The playback method *Continuous* plays the whole queue as one stream of Music Assistant (flow mode), tonies of the teddyCloud library included, so the box plays from one track into the next without the end of a stream in between. Music Assistant follows from the position the box reports which item plays. Such a stream holds every item of the queue, so `play_media` starts it only when no item of the queue may come from a streaming service, and the provider follows the queue (`QUEUE_ITEMS_UPDATED`): when such an item joins, the queue stops, long before the stream reaches it, as Music Assistant loads the next item only shortly before the current one ends.

The box starts nothing while it plays, so `play_media` stops it first and waits until it reports that it stopped. teddyCloud answers a remote command once it is queued, and the box's own answer comes later in the status (`lastResult`): the box refuses to play while it is still busy, for example with the download of what it played before, so `play_media` waits for that answer and sends a refused play command again, up to four times.
