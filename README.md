# Google Home Notification Center

Reads your Windows notifications (Discord, Teams, Outlook, anything) out loud on your Google Home.

## Run it

- `start.bat`: runs it in a window (close the window to stop)
- `start.bat --list`: shows the Google Home names on your network
- `start.bat --test "hello"`: speaks a test message
- `install_autostart.bat`: starts it hidden every time you log in

## Requirements

1. **Windows notifications ON**: Settings > System > Notifications. Turn on Do Not Disturb if you don't want pop-ups. Notifications still get logged, and the speaker still talks.
2. **Notification access ON**: Settings > Privacy & security > Notifications.
3. PC and speaker on the same network.
4. In Discord: User Settings > Notifications > "Enable Desktop Notifications".

## Settings (`config.json`)

| Key | What it does |
|---|---|
| `device_name` | Exact speaker name (from `--list`) |
| `allowed_apps` | e.g. `["Discord"]`. Empty means all apps |
| `blocked_apps` | Apps to never read |
| `read_body` | `false` says only the app and sender, not the message |
| `volume` | `0.0`–`1.0` while speaking, or `null` to leave it alone |
| `per_app_cooldown_seconds` | Stops spam from busy chats |
| `quiet_hours` | No speaking between `start` and `end` |
| `message_template` | Default `"{app}. {title}. {body}"` |

Restart the app after editing.

## Notes

- Text is converted to speech by Google (gTTS), so message text is sent to Google.
- Speaking interrupts music playing on that speaker.
- Logs go to `notify_home.log`.
- First-time setup on another PC: `py -3.13 -m venv .venv` then `.venv\Scripts\pip install -r requirements.txt`.
