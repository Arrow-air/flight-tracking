# Keys: upload, download and describe flights without signing in

A key lets a card reader, a companion computer, a script or an AI agent work
with flight logs on [flights.arrowair.com](https://flights.arrowair.com) as
you, without your password. You choose what each key may do, in any mix:

- **Upload logs**: add `.bin` logs to the aircraft you can write. Each log goes
  to the aircraft its flight controller is linked to.
- **Download logs**: list logs and pull them down, for review or tuning.
- **Edit flight details**: set the title, notes, tags and pilot of flights you
  can edit, so an agent that uploads your logs can also write what you'd
  write on the flight page.

A key never does more than you can do signed in. Everyone gets the
**GPS-stripped** copy of every parsed log. The **raw** log, GPS and all, only
where you could open it in the app: your own flights (made, piloted, or the
log uploaded by you), flights that aren't GPS-private, or any flight if you're
an admin. A key can't sign in, change your account or delete anything. With
Edit flight details it changes a flight's title, notes, tags and pilot, and
nothing else: not GPS-private, the aircraft, times, site, incident or logs.

Scripts and AI agents: [agents.md](agents.md) has the API and the JSON.

- [Make a key](#make-a-key)
- [Get the tool](#get-the-tool)
- [Upload by hand](#upload-by-hand)
- [Mac: upload every card that goes in](#mac-upload-every-card-that-goes-in)
- [Companion computer (Linux)](#companion-computer-linux)
- [Windows](#windows)
- [Pull logs for review](#pull-logs-for-review)
- [Set a flight's details](#set-a-flights-details)
- [Revoke a key](#revoke-a-key)
- [When something goes wrong](#when-something-goes-wrong)

## Make a key

1. Sign in, open your [profile page](https://flights.arrowair.com/profile) and
   find **Keys**.
2. Give it a name that says where it lives ("Barn MacBook card reader",
   "Zeynep's tuning agent"), pick when it expires, and tick what it may do:
   **Upload logs**, **Download logs**, **Edit flight details**, or a mix. An
   agent that logs your flights for you wants Upload logs and Edit flight
   details.
3. **Create key**, then **Copy**. The key is shown once: if you lose it, revoke
   it and make another.

Keep it like a password. Not in a chat, a screenshot, a URL, a shared
document or a git repository. One key per device or agent, so you can revoke
one without the others.

## Get the tool

`arrow_flights.py` is one file, Python 3.9 or newer, nothing to install
besides Python. Macs have it (`/usr/bin/python3`; the first time, macOS may
offer to install the developer tools: say yes); so does Debian and Raspberry Pi
OS. On Windows, see [Windows](#windows).

Mac or Linux, download it and save your key (copy the key first; on Linux
paste it, press Enter, then Ctrl-D):

```sh
mkdir -p ~/arrow-flights
curl -fsSL -o ~/arrow-flights/arrow_flights.py \
  https://raw.githubusercontent.com/Arrow-air/flight-tracking/main/tools/arrow_flights.py

(umask 077; mkdir -p ~/.config/arrow-flights; pbpaste > ~/.config/arrow-flights/key)   # Mac
(umask 077; mkdir -p ~/.config/arrow-flights; cat > ~/.config/arrow-flights/key)       # Linux

python3 -I ~/arrow-flights/arrow_flights.py whoami
```

`whoami` shows the key's name, what it may do, whose it is, and the aircraft it
can upload to with their flight controllers. The key file has to be readable
by you only (`umask 077` does that); the tool refuses one others can read.

## Upload by hand

```sh
python3 -I ~/arrow-flights/arrow_flights.py upload --dry-run ~/Downloads/logs   # what it would do
python3 -I ~/arrow-flights/arrow_flights.py upload ~/Downloads/logs             # files or folders
python3 -I ~/arrow-flights/arrow_flights.py upload --cards                      # every SD card that's in
```

Each log goes to the aircraft its flight controller is linked to (the board
line at the start of the log). It gets a flight the way the upload page makes
one: the file name as title, no pilot, your GPS-private default. Logs already
on the app are skipped, so running it again is safe, and nothing on the card is
changed or deleted. You get a line per file and a summary:

```
uploaded       /Volumes/NO NAME/APM/LOGS/00000209.BIN  -> 223040001 (by its flight controller)
already there  /Volumes/NO NAME/APM/LOGS/00000208.BIN
unmatched      /Volumes/NO NAME/APM/LOGS/00000001.BIN  flight controller Pixhawk6C 00470043 33335105 33313737 isn't linked ...
1 uploaded, 1 already there, 1 unmatched, 0 too new, 0 failed
```

A log from a flight controller that isn't linked to an aircraft is left
**unmatched**: link it on the aircraft's page and run it again, or add
`--aircraft SERIAL` to put such logs on one aircraft.

To give the flights it makes a title, notes, tags or a pilot, add the same
flags `edit` takes (see [Set a flight's details](#set-a-flights-details)):

```sh
python3 -I ~/arrow-flights/arrow_flights.py upload --title "Endurance run 3" \
  --tag auto --tag endurance --pilot me ~/Downloads/logs/00000120.BIN
```

`--title` works with any upload key; the others need Edit flight details too,
and without it the tool stops before uploading anything. A log that was on the
app already keeps its flight as it is: its line says to use `edit`.

## Mac: upload every card that goes in

From a copy of this repository:

```sh
tools/flights-upload/macos/install.sh
```

It copies the tool to `~/Library/Application Support/arrow-flights/`, asks for
the key if it isn't saved yet, and sets up a background job that uploads every
card as it's mounted. A notification says when logs were uploaded, failed or
left unmatched; the log is `~/Library/Logs/arrow-flights/upload.log`. The first
card makes macOS ask whether python3 may read files on a removable volume:
click **Allow**, once (System Settings > Privacy & Security > Files and
Folders, if it was refused). `tools/flights-upload/macos/uninstall.sh` takes
it out.

## Companion computer (Linux)

A systemd timer uploads the folder the companion computer writes its logs
into, every 5 minutes: [tools/flights-upload/linux/README.md](../tools/flights-upload/linux/README.md)
has the lines to paste.

## Windows

1. Install Python 3 from [python.org](https://www.python.org/downloads/windows/)
   (it brings the `py` launcher).
2. Copy your key, then in PowerShell:

   ```powershell
   New-Item -ItemType Directory -Force "$env:APPDATA\arrow-flights" | Out-Null
   Invoke-WebRequest https://raw.githubusercontent.com/Arrow-air/flight-tracking/main/tools/arrow_flights.py `
     -OutFile "$env:APPDATA\arrow-flights\arrow_flights.py"
   Get-Clipboard | Set-Content -NoNewline "$env:APPDATA\arrow-flights\key"
   py -3 -I "$env:APPDATA\arrow-flights\arrow_flights.py" whoami
   ```

The key lives in `%APPDATA%\arrow-flights\key`, in your own profile, which
other accounts on the computer can't open (admins aside). Then the same commands as on a Mac,
with `py -3 -I "$env:APPDATA\arrow-flights\arrow_flights.py"` in front:
`upload --cards` finds the SD cards (removable drives with an `APM\LOGS`
folder), `pull` puts logs under the folder you're in.

To upload cards on their own, a scheduled task that runs it every 5 minutes
while you're signed in (a console window flashes each time):

```powershell
$dir = "$env:APPDATA\arrow-flights"
$run = New-ScheduledTaskAction -Execute "py.exe" `
  -Argument "-3 -I `"$dir\arrow_flights.py`" upload --cards --log `"$dir\upload.log`""
$every5 = New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes 5)
Register-ScheduledTask -TaskName "Arrow flight logs" -Action $run -Trigger $every5
```

`Unregister-ScheduledTask -TaskName "Arrow flight logs"` stops it; what it did
is in `%APPDATA%\arrow-flights\upload.log`.

## Pull logs for review

With a key that has **Download logs**. Say you want every flight of aircraft
223040001 since December 1, GPS-stripped, with the parameters of each:

```sh
python3 -I ~/arrow-flights/arrow_flights.py list --aircraft 223040001 --since 2026-12-01
python3 -I ~/arrow-flights/arrow_flights.py pull --aircraft 223040001 --since 2026-12-01 --params --dry-run
python3 -I ~/arrow-flights/arrow_flights.py pull --aircraft 223040001 --since 2026-12-01 --params
```

`list` shows what matches; `--dry-run` says what `pull` would fetch and how
much. The logs land in `./arrow-flight-logs`, one folder per aircraft and day:

```
arrow-flight-logs/
  manifest.jsonl                       one line per log: flight, aircraft, title, pilot, site,
                                       duration, battery, health score, flight controller, sizes
  223040001/2026-12-03/00000209.bin          the GPS-stripped log
  223040001/2026-12-03/00000209.params.json  its parameters, name -> value
```

Run it again and it fetches only what's new. Other filters, which you can
combine:

| Flag | Logs of |
| --- | --- |
| `--aircraft SERIAL` | that aircraft (repeat for more) |
| `--type Quiver` | that aircraft type |
| `--since 2026-12-01`, `--until 2026-12-07` | flights that started from the 1st through the 7th (your computer's time) |
| `--since 7d` | the last 7 days (`12h`: hours) |
| `--uploaded-since 2026-12-10` | logs uploaded since |
| `--fc '003D004A 33335101 31313837'` | that flight controller |
| `--flight ID` | that flight (the id in the app's address bar) |
| `--limit 20` | only the 20 newest |

`--raw` pulls the logs as uploaded (`<file>.raw.bin`, checked against the
app's checksum), but only where you may have them raw. The others are listed
as **no raw access**, never swapped for the GPS-stripped copy. `--out DIR`
puts them elsewhere; `--json` prints JSON lines for scripts.

## Set a flight's details

With a key that has **Edit flight details**: the title, notes, tags and
pilot of a flight you can edit (one on an aircraft you operate, or any if
you're an admin), the same ones the flight page's **Edit flight** sets. The
flight's id is the end of its address in the app
(`https://flights.arrowair.com/flights/<id>`; the whole address works too):

```sh
F=0cddf652-…   # the flight's id
python3 -I ~/arrow-flights/arrow_flights.py edit --flight $F --title "Endurance run 3"
python3 -I ~/arrow-flights/arrow_flights.py edit --flight $F --notes-file notes.md --tag auto,endurance --pilot me
python3 -I ~/arrow-flights/arrow_flights.py edit --flight $F --append-notes "Landed hard, props fine." --add-tag crash
python3 -I ~/arrow-flights/arrow_flights.py edit --flight $F                    # just show its details
```

| Flag | Does |
| --- | --- |
| `--title TEXT` | the title, 200 characters at most (`''` clears it) |
| `--notes TEXT`, `--notes-file FILE` | the notes, replacing what's there (`-` as the file reads them from stdin) |
| `--append-notes TEXT`, `--append-notes-file FILE` | adds to the notes after a blank line |
| `--tag NAME` | the tags become these (repeat it, or `auto,endurance`); lowercased |
| `--add-tag NAME`, `--remove-tag NAME`, `--no-tags` | adds or takes off tags; takes them all off |
| `--pilot me` | you; or a person's name as their profile has it, their profile id, or `none` |

Only what you give changes. Notes are 20,000 characters at most, a flight 10
tags of up to 40 characters. Through a key, the pilot can be only you, an
admin, or someone who operates that flight's aircraft: a flight's pilot can
open its raw log even when it's GPS-private, so a key can't hand that to
anyone else. Anyone else: set them on the flight page, signed in, which also
sets tags and pilot now. Every change a key makes is recorded for admins.

## Revoke a key

On your profile page, **Revoke** next to the key. It stops at once. A
download link it already got works for up to 10 minutes more; an upload it
started can't be finished. Admins can revoke anyone's key on the admin page.
If a key may have leaked, revoke it, then make a new one.

## When something goes wrong

The tool ends with a summary; exit code 0 means nothing failed, 1 that
something did, 2 a key or setup problem.

- **key not accepted: it may be mistyped, revoked or expired.** Make a new key
  and save it again.
- **key not accepted: This key can't download logs** (or upload, or edit
  flight details). The key doesn't have that box ticked: make one that does.
- **can't be made this flight's pilot with a key.** A key names only you, an
  admin, or an operator of the flight's aircraft. Set anyone else on the
  flight page.
- **that flight isn't one you can edit.** It's on an aircraft you don't
  operate (or the id is wrong).
- **is open to other users.** Run the `chmod 600` it prints.
- **unmatched.** The log's flight controller isn't linked to an aircraft you
  can upload to. Link it on the aircraft's page (the ID is in the line), then
  run it again, or give `--aircraft SERIAL`.
- **too new.** The file changed in the last 2 minutes, so it may still be
  being written. The next run takes it.
- **too big.** Over the app's 400 MB limit for one log; it can't go on the app
  as it is. Keep the file and tell an admin.
- **can't read it: Operation not permitted** (Mac). macOS hasn't let python3
  read the card yet: System Settings > Privacy & Security > Files and Folders.
- **no raw access.** The flight is GPS-private and isn't yours; use the
  GPS-stripped copy (pull without `--raw`).
- **not available.** The log isn't parsed yet, or its upload never finished.
  Try again later.
- **failed.** The line says why; running it again picks up where it stopped.

Something else: `-v` shows each step (the key and links are never printed).
