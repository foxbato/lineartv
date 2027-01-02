# lineartv

Run your own retro cable TV channels from a video library: shows, movies, commercials, bumpers and a test card, played out around the clock on a schedule, like real broadcast TV. Raspberry Pis plug into old TVs over composite video and tune in.

## What it does

- **Scheduling.** Channels follow a weekly plan of blocks ("weekdays 06:00–09:00 kids", "Saturday 20:00 prime"). The scheduler fills the blocks with shows, gives each show the next episode, keeps multi-part stories in order, and spreads repeats out; a channel can also keep each show to one airing a day while other shows can fill the slot. Seasons change the plan through the year. Shows can have an opening and closing (OP/ED), and a block can have its own OP, run at the start of the block in front of its first show. A block can also end with a news slot (90 seconds, say): at air time the newest newscast from the channel's news folder (written by a bot, say) plays there, prepared for the channel as soon as it appears; with nothing new enough, the slot's commercials play.
- **Breaks and commercials.** Breaks are found automatically from the black frames in each episode (autogen), with adjustable sensitivity and, per show, how far in the first break may come (for long cold opens). Commercials are picked by ad category: cartoons get toy ads, and a block can exclude categories ("no beer during kids' shows"). A compilation of old commercials can be split into single ads.
- **Picture.** Borders and frame graphics around the picture are cropped automatically. Full-frame 16:9 parts, such as an uploader's intro, can be cut. Pictures wider than 4:3 are letterboxed, centre-cut or squeezed. A channel logo ("bug") can be shown.
- **Music video channels.** Music videos (added from a folder, titled *Artist - Title* from their tags or file names, with categories such as `80s` or `rock`) play in plan blocks with the category `music` (or `music:80s`, only those in 80s). Each half hour is videos back to back with the commercial break at its end; the commercial time is the channel's usual (what its shows' slots leave after the programme) unless the block sets its own. Each day file picks its videos fresh: the ones that have gone longest without airing on the channel first, so every video plays before any repeats, and the guide lists each half hour's videos once its day is built.
- **Mixed blocks.** A plan block with the category `mix:history` picks every slot at random from the episodes of all the shows in category `history` together, each equally likely whatever its show or length, each once before any repeats, with a different line-up each day. Handy for documentaries of assorted lengths kept as shows by slot length ("History 30", "History 60"); a multi-part one airs its parts back to back.
- **Going dark overnight.** A plan block with the category `dark` takes the channel off the air: the block's sign-off clip, then snow and hiss, then its sign-on clip ending just as the next programme starts. `dark:black`, `dark:bars` (colour bars and 1 kHz tone) or `dark:testcard` show something else. No commercials air in it, and the stream keeps running.
- **Two short episodes per slot.** A show's "Episodes per slot" setting (show page, or `addcontent.py show ... --per-slot 2`) airs that many episodes back to back in each of its slots, e.g. two 11-minute cartoons in a 30-minute slot. They're built as one slot with a commercial break between them; the show's OP plays before the first and its ED after the last, and the guide lists each at its share of the slot (:00 and :15).
- **Playlist channels.** A channel can simply play a list of clips over and over, in order or shuffled, with no time slots or commercials: library items, whole shows, or every video in a folder (new files join by themselves). The whole list is built once into one loop file that plays round and round, straight through midnight, and the guide lists every clip. Nothing is built again until the list changes; then only the clips it hasn't got are encoded.
- **Scrambled channels.** A channel can be scrambled like an old premium cable channel seen without its box: the picture tears into rolling diagonal bands with a bright blanking bar, colour mostly gone and flashing back at wrong hues, and the sound is a muffled murmur under a sync buzz.
- **Composite-friendly picture.** An optional composite filter (light or strong), per channel or per show, softens the picture very slightly for CRTs fed by composite or RF: less dot crawl on sharp cartoon outlines and less interlace flicker on thin lines.
- **Sound.** Every file is brought to the same loudness (EBU R128, −24 LUFS by default), and the audio language can be chosen per channel, show or episode.
- **Playout.** Each day is built ahead of time into one file per channel (720×480, 59.94p, H.264), then streamed live over HTTP: channel N is at `http://SERVER:8000+N/`, with its XMLTV guide at `/epg.xml` on the same port.
- **Guides and tuners.** XMLTV for Plex, Jellyfin and the like; HDHomeRun tuner emulation; and an EPG Jr. / Prevue-style guide channel feed.
- **Metadata.** Episode descriptions and titles from TVmaze or TMDB.
- **Web interface** on port 7070 for all of the above, plus command-line tools for everything.

## The pieces

| File | What it is |
|---|---|
| `lineartv.py` | Shared code: database (SQLite or MariaDB), settings, helpers |
| `addcontent.py` | Adding to the library: shows, episodes, movies, commercials, bumpers, test card, infomercials, music videos; autocrop, break finding, loudness |
| `schedule.py` | The plan, seasons and schedule generation |
| `playlist.py` | Playlist channels: the list, and the timeline its clips run on |
| `channels.py` | Channels: name, call sign, logo, audio language, loudness, composite filter, scrambling, playlists |
| `playout.py` | Builds each day's file and streams the channels |
| `guide.py` | XMLTV guide and the EPG Jr. feed |
| `tuner.py` | HDHomeRun tuner emulation (Plex, Jellyfin, Channels) |
| `metadata.py` | Descriptions and titles from TVmaze / TMDB |
| `adsplit.py` | Splits commercial compilations into single ads |
| `web.py` | The web interface |
| `widecheck.py` | Diagnostic: shows how full-frame 16:9 parts are detected |
| `migrate-sqlite.py` | Copies a MariaDB database to SQLite |
| `schema-changes.sql` | Column additions for MariaDB (SQLite adds them itself) |
| `pi/` | systemd units for the server, and the Raspberry Pi client (`setup.sh`, `tvchannel.sh`, `tvremote.py` for an IR remote, `tvdisplay.py` for a 7-segment display) |

## Requirements

- Linux, Python 3.11 or newer
- ffmpeg and ffprobe (an NVIDIA GPU with `h264_nvenc` is used if present; set `VIDEO_ENCODER = "libx264"` in `playout.py` otherwise)
- Python packages: `guessit`, `pymediainfo` (and `mysql-connector-python` only for MariaDB)
- For the clients: a Raspberry Pi with composite output: a Pi 2B, 3B/3B+, 4B or Zero 2 W

## Setting up the server

1. Copy the files to `/opt/lineartv`.
2. Create `/etc/lineartv.env` (plain `KEY=VALUE` lines, readable only by the account that runs the services):

   ```
   LINEARTV_SQLITE=/var/lib/lineartv/lineartv.db
   LINEARTV_WEB_PASS=choose-a-password
   # optional
   LINEARTV_TMDB_KEY=your-tmdb-api-key
   LINEARTV_BUILD_JOBS=2      # channels whose day files are built at the same time
   ```

   For MariaDB instead of SQLite, set `LINEARTV_DB_HOST`, `LINEARTV_DB_NAME`, `LINEARTV_DB_USER` and `LINEARTV_DB_PASS`.
3. Check the paths at the top of `lineartv.py` (`MEDIA_ROOT`, where day files are built) and in the service files. The file picker in the web interface shows `/tank/media` unless you add `--browse-root`.
4. Install the services from `pi/` (`linear-web`, `linear-playout`, `linear-build` with its timer, and optionally `linear-tuner` and `linear-guide`). Set `User=` in each to the account that runs them. Every unit file has the install commands at the top.
5. Open `http://SERVER:7070/`, add a channel, add shows and commercials, set up the plan, and generate the schedule.

## Setting up a Raspberry Pi client

On Raspberry Pi OS Lite, copy the `pi/` folder over and run:

```
sudo ./setup.sh CHANNEL SERVER        # e.g. sudo ./setup.sh 3 10.0.10.5
```

The Pi then plays `http://SERVER:8000+CHANNEL/` on its composite output from boot, and shows colour bars whenever the channel isn't playing. Options:

- `--readonly` makes the SD card read-only, so pulling the power can't corrupt it.
- `--no-console` keeps the Linux text console off the screen altogether (on every output, HDMI too); `--console` brings it back. SSH works either way.

- `--ir` turns on an IR receiver (e.g. a TSOP38238) on GPIO 17 (`--ir=GPIO` for another pin): OUT to pin 11, VCC to pin 1 (3.3 V), GND to pin 6. Then teach it your remote once with `sudo tvremote.py --learn`.

With a remote (or a keyboard, or a USB receiver like a FLIRC) the box changes channels like an old TV: type a number, CH+ / CH−, LAST for the previous channel, INFO to show the number, which appears top-right in green. CH+ / CH− step through the channels on the air at the server, or the ones listed in `CHANNELS`, and the box comes back on the last channel after a power cut (unless `--readonly`).

A channel can also play from somewhere other than the server: add `CH_50="http://..."` (any address mpv plays) to `tvchannel.conf`.

A box reconnects to its stream once a day, at midnight by default (about a second of black). The stream's timestamps wrap every 26.5 hours, and a connection older than that freezes for a moment at whatever time it reaches that age. Set `RECONNECT=HH:MM` (or `off`) and `TIMEZONE=America/New_York` in `tvchannel.conf`: the Pi's clock is usually on UTC.

From the command line (or a script, or over SSH): `sudo tvtune 12`, `sudo tvtune up`, `sudo tvtune down`. The number shows on screen, the channel is remembered, and a running remote and 7-segment display follow along.

- `--display=TYPE` shows the channel number on a 7-segment display, like a cable box: `tm1637` (any two GPIO pins, CLK on 23 and DIO on 24 by default, `--display=tm1637:CLK,DIO` for others), `ht16k33` (I2C) or `max7219` (SPI, 8 digits). The wiring for each is at the top of `setup.sh`.
- On a box that is already set up, the channel and server can be left out (`sudo ./setup.sh --buttons`): the ones in `tvchannel.conf` stay.
- From outside your network, a box can play the channels through a reverse proxy on the server: `pi/lineartv-apache.conf` puts them at `https://your.domain/tv/NNN/` behind a login (`pi/lineartv-apache-noauth.conf`: the same without one), and `STREAM_URL`, `LINEUP_URL`, `STREAM_USER` and `STREAM_PASS` in `tvchannel.conf` point the box there.
- `--buttons` adds push buttons on the box: CH+ on GPIO 5 (pin 29) and CH- on GPIO 6 (pin 31), each wired from its pin to a GND pin, no resistors. Hold one to keep changing channel. `--buttons=CHUP,CHDOWN` picks other pins, `--buttons=CHUP,CHDOWN,INFO` adds an INFO button, `--buttons=none` takes them out. `--power-button` adds a POWER button on GPIO 26 (pin 37, GND pin 39) that puts the box in standby: the stream stops, the picture goes black and the display goes dark, but the Pi keeps running; press it again to come back on. A remote's POWER button does the same once learned. setup.sh refuses pins the IR receiver or display already use.

Settings are in `tvchannel.conf`, among them `AUDIO` for where the sound goes: `jack` (the 3.5 mm jack, the default), `hdmi`, `usb` for a USB sound card, or a card's name; `tvchannel.sh --list-audio` lists the cards.

## Command-line help

Every tool lists its commands with `--help`, e.g. `python3 addcontent.py --help` or `python3 schedule.py plan --help`.

## Checking files before adding them

`playout.py check` tries files the way a build would cut them, without touching any channel:

```
python3 playout.py check "/path/to/Show/Season 1"           # every video file in the folder
python3 playout.py check --audio eng episode.mkv           # with the audio language the channel will use
python3 playout.py check --samples 5 --secs 30 episode.mkv # more and longer samples
```

For each file it shows the video and audio tracks and what playout will do with them (inverse telecine, deinterlace or neither; GPU or CPU decoding; which audio track airs). Then it cuts a few short samples with the build's own code and checks that each cut works, that the picture changes as often on air as in the source (no lost frames), that the source has no holes, and that the sound isn't silent. Each file gets OK, WARNING or FAIL; the command exits with 1 if any file failed.

## A music video channel

```
python3 addcontent.py musicvideos "/tank/media/music videos/80s" --category 80s --dry-run   # see the titles it finds
python3 addcontent.py musicvideos "/tank/media/music videos/80s" --category 80s
python3 schedule.py plan add 40 daily 06:00-24:00 music:80s                 # commercials: the channel's usual
python3 schedule.py plan add 40 daily 00:00-06:00 music --ad-time 4         # or 4 minutes per half hour
python3 schedule.py generate 40 1 53
```

The same is on the web interface: Library → music videos (with "Add a folder of them"), and the channel's plan page.

## Going off the air overnight

```
python3 addcontent.py signoff "/tank/media/station/wxyz signoff 1985.mpg" --title "WXYZ sign-off"
python3 addcontent.py signon "/tank/media/station/wxyz signon 1985.mpg" --title "WXYZ sign-on"
python3 schedule.py plan add 12 daily 02:00-06:00 dark                     # snow between them
python3 schedule.py plan add 12 sat 01:00-06:00 dark:bars --sign-on none   # bars and tone, no sign-on
python3 schedule.py generate 12 1 53
```

A block uses its own sign-off and sign-on clips (`--sign-off ID`, `--sign-on ID`, or `none`), or the first of each in the library. To go dark across midnight, use two blocks, one to 24:00 and one from 00:00: the sign-off plays before midnight, the sign-on at the end of the second, and neither at midnight. The guide lists the block as "Off the Air". On the web interface: Library → Sign-offs / Sign-ons, and the plan page (category `dark`, with the clips in the block's row).
