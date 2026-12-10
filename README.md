# Google Home Notification Center

Reads your Windows notifications (Discord, Teams, Outlook, anything) out loud on your Google Home.

## App (.exe)

- `build_exe.bat`: builds `dist\GoogleHomeNotify.exe` (one file, no console)
- Double-click the .exe: Start/Stop, pick a speaker ("Find speakers"), "Test", and a
  **"Start automatically when I sign in to Windows"** checkbox
- `config.json` and `notify_home.log` are created next to the .exe
- Auto-start opens it minimized and starts watching right away. If you move the .exe, open it once and the auto-start path updates itself.

## Run it from source

- `start.bat`: runs it in a window (close the window to stop)
- `start.bat --list`: shows the Google Home names on your network
- `start.bat --test "hello"`: speaks a test message
- `install_autostart.bat`: starts it hidden every time you log in (old method; the .exe checkbox replaces it)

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
| `address_as` | Added to the end of every spoken message ("Discord. Bob. Hi there, Sir."). `""` turns it off. Thai messages use `address_as_thai` |

Restart the app after editing.

## Notes

- Text is converted to speech by Google (gTTS), so message text is sent to Google.
- Speaking interrupts music playing on that speaker.
- Logs go to `notify_home.log`.
- First-time setup on another PC: `py -3.13 -m venv .venv` then `.venv\Scripts\pip install -r requirements.txt`.

## Answer Claude by voice

When Claude Code asks you a question, the Google Home reads it out with the options, and your **PC microphone** listens for the answer.

- Say an option ("two", "option one", "green"), or say your own answer.
- Say "keyboard" or stay silent, and the question appears in the terminal as usual.
- Hook: `PreToolUse` on `AskUserQuestion` in `~/.claude/settings.json`, running `claude_voice_hook.py`.
- Settings: `"claude_voice"` in `config.json`. Set `"enabled": false` to turn it off. `mic_index` picks a different mic.
- Test without Claude: `.venv\Scripts\python.exe claude_voice_hook.py --demo`
- Log: `claude_voice.log`
- In the terminal, the answer shows up as a "denied" question with your voice answer attached. That's expected: it's how the answer reaches Claude.

### Thai (ภาษาไทย)

- Pick **Answer language** in the app: English, Thai, or Thai + English. "Thai + English" checks each answer in both languages.
- Thai answers work: "สีฟ้า", "ข้อสอง", "หนึ่งกับสาม", "ใช่", "ไม่", or "พิมพ์เอง" to switch to the keyboard.
- Questions and notifications written in Thai are read in a Thai voice (set `"auto_thai": false` in config.json to turn this off).
- Config: `"speech_languages": ["th-TH", "en-US"]` under `"claude_voice"`.
