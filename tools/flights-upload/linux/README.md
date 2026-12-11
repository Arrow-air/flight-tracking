# Uploading from a companion computer (systemd)

A timer runs `tools/arrow_flights.py upload` every 5 minutes on the folder the
companion computer writes its `.bin` logs into. Each new log goes to the
aircraft linked to its flight controller; logs still being written (changed
within `FLIGHTS_MIN_AGE` seconds) wait for a later run, and logs already on the
app are skipped. Python 3.9 or newer (Debian 13 has 3.13), standard library
only. The service runs as the user who owns the logs and the key: `pi` below.
The key needs Upload logs ticked (docs/keys.md has the rest).

```sh
# from a checkout of this repo on the companion computer (or copy these files over)
sudo install -D -m 755 tools/arrow_flights.py /usr/local/lib/arrow-flights/arrow_flights.py
sudo rm -f /usr/local/lib/arrow-flights/flights_upload.py   # the name before v2.9, if it's there
sudo install -m 644 tools/flights-upload/linux/arrow-flights-upload@.service \
  tools/flights-upload/linux/arrow-flights-upload@.timer /etc/systemd/system/
sudo install -D -m 644 tools/flights-upload/linux/upload.env /etc/arrow-flights/upload.env
sudoedit /etc/arrow-flights/upload.env   # FLIGHTS_LOG_DIR, and FLIGHTS_ARGS if you want --aircraft

# the key (make one on your profile page), readable by pi only:
# paste it, Enter, Ctrl-D
sudo -u pi sh -c 'umask 077; mkdir -p ~/.config/arrow-flights; cat > ~/.config/arrow-flights/key'
sudo -u pi python3 -I /usr/local/lib/arrow-flights/arrow_flights.py whoami   # owner, scopes, aircraft

sudo systemctl daemon-reload
sudo systemctl enable --now arrow-flights-upload@pi.timer
```

Updating from v2.8 (flights_upload.py): the same lines again. They put
`arrow_flights.py` in place, take the old file out and install the unit that
runs `arrow_flights.py upload`; `systemctl daemon-reload` picks it up.

Check on it:

```sh
systemctl list-timers 'arrow-flights-upload@*'
journalctl -u arrow-flights-upload@pi -n 50     # one line per log, then a summary
sudo -u pi python3 -I /usr/local/lib/arrow-flights/arrow_flights.py upload --dry-run \
  --state /var/cache/arrow-flights/pi/upload-state.json /home/pi/logs
```

A run that uploads nothing new exits 0; one where a log failed exits 1 (the
unit shows failed until the next good run, and the next run picks the log up
again); a key or config problem exits 2. Without a network the run fails and
the next one tries again. To stop: `sudo systemctl disable --now
arrow-flights-upload@pi.timer`, and revoke the key on the profile page.
