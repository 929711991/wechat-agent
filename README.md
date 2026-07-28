# wechat-agent

Personal desktop WeChat AI auto-reply system. Runs locally on Windows with Python 3.11, wxauto4, and Ollama.

## Architecture

- **Single Python process** with 3 worker threads (listener, processor, sender)
- **SQLite** for persistence (WAL mode, single file)
- **Ollama** local LLM (`qwen3.5:4b`) for reply decisions
- **wxauto4** for WeChat desktop UI automation
- Zero external dependencies: no Redis, MySQL, Docker, web server, or message queue

## Prerequisites

1. **Windows 11** with **WeChat desktop** installed (PC version, not web)
2. **Python 3.11** installed and in PATH
3. **Ollama** installed and running (`ollama serve`)
4. **qwen3.5:4b** model pulled: `ollama pull qwen3.5:4b`

### WeChat Version Compatibility

This project uses `wxauto4` which depends on WeChat's UI layout. WeChat updates may break UI element detection. If the agent stops responding:
- Check if WeChat received an update
- Check wxauto4 GitHub for compatibility updates
- Pin a working WeChat version if necessary

### Lock Screen and Remote Desktop

UI automation (`wxauto4`) relies on visible UI elements:
- **Lock screen**: WeChat must be unlocked for the agent to work
- **Remote Desktop (RDP)**: UI automation may fail when the session is disconnected
- Consider keeping the machine awake and unlocked when the agent is active

## Installation

```powershell
cd D:\wechat-agent
.\scripts\install.ps1
```

This will:
1. Create a Python virtual environment (`.venv`)
2. Install pinned dependencies
3. Check Ollama availability and model presence

## Configuration

### contacts.yaml

Define which contacts the agent should monitor:

```yaml
contacts:
  张三:
    mode: "draft"         # draft | auto | mention | disabled
    trigger_words: ["帮忙", "请问"]

  李四:
    mode: "auto"

  公司群:
    mode: "mention"
    trigger_words: ["@wechat-agent", "帮忙"]
```

- **draft**: Put the AI reply in the target WeChat input box and wait for the
  user to review/edit and click Send
- **auto**: Auto-send low-risk replies (use with caution)
- **mention**: Only respond in group chats when triggered
- **disabled**: Do not process

### knowledge/profile.md

Edit this file to describe your communication style. The AI reads this as background context.

### knowledge/contacts/*.md

Optional per-contact knowledge files. Name must match the contact name (or sanitized version).

## Running

```powershell
.\scripts\start.ps1
```

The agent will:
1. Start in **draft mode** by default (safe)
2. Monitor whitelisted contacts
3. Generate drafts for all processed messages
4. Auto-reply only when mode is `auto` and all safety checks pass

## Controls

```powershell
# Pause analysis and sending (keep listening)
.\scripts\pause.ps1

# Resume from pause
.\scripts\resume.ps1

# Backup data
.\scripts\backup.ps1
```

### Pause Behavior

- `pause.flag` exists → listener continues, analysis and sending stop
- Messages paused > 10 minutes are marked MANUAL (not auto-processed on resume)
- No batch processing of old messages on resume

## Safety Guarantees

1. **Default draft mode**: Never auto-send on first start
2. **Sensitive content blocked**: Money, legal, medical, personal info → MANUAL only
3. **Human takeover**: A manual reply cancels tasks already waiting at that
   moment; new messages resume automatic handling after 3 idle seconds
4. **Session verification**: Double-checks WeChat chat before sending
5. **Anti-duplicate send**: Verifies sent message in chat tail
6. **Rate limiting**: 5s per contact, 6/min global, 1/min per group
7. **Prompt injection protection**: Model has zero tool access, strict output schema
8. **Context isolation**: Each contact gets their own context, never mixed

## Modes

| Mode | Behavior |
|------|----------|
| `draft` | Fill the target WeChat input box; the user reviews and clicks Send |
| `auto` | Auto-send low-risk, high-confidence replies to whitelisted contacts |

All UI-changing work waits until the desktop has been idle for 3 seconds.
When WeChat is in the foreground, or the foreground window cannot be identified,
the agent does not switch chats, fill drafts, or send. Existing human text in an
input box is never overwritten. Auto-send also uses the requested 3-second
idle threshold; mouse or keyboard input delays UI work until the next idle
window instead of permanently cancelling a future reply.

Switch via `config.yaml` → `application.mode`:

```yaml
application:
  mode: "draft"  # Change to "auto" when ready
```

## Windows Task Scheduler

To run the agent at login:

1. Open Task Scheduler
2. Create Basic Task → Trigger: At log on
3. Action: Start a program
4. Program: `powershell.exe`
5. Arguments: `-ExecutionPolicy Bypass -File "D:\wechat-agent\scripts\start.ps1"`
6. Check "Run with highest privileges"

## Data Locations

| Path | Purpose |
|------|---------|
| `data/wechat_agent.db` | SQLite database |
| `data/instance.lock` | Single-instance lock |
| `data/pause.flag` | Pause indicator |
| `logs/app.log` | Application log |
| `backups/` | Backup archives |

## Backup and Restore

```powershell
# Create backup
.\scripts\backup.ps1

# Restore: copy the backup folder contents back to D:\wechat-agent
#   - Replace data/wechat_agent.db
#   - Replace config.yaml and contacts.yaml if needed
```

## Troubleshooting

### Agent won't start
- Check `logs/app.log` for errors
- Verify Ollama is running: `ollama list`
- Verify WeChat is logged in and the window is visible
- Check for stale lock: `data/instance.lock`

### No messages being processed
- Verify contact is in `contacts.yaml` whitelist
- Check contact mode is not `disabled`
- Check agent mode in `config.yaml`
- Check log for whitelist/dedup messages

### Auto-reply not sending
- Contact mode must be `auto`
- Risk must be `LOW`
- Confidence must be >= 0.85
- Check for human takeover window
- Check pause flag
- Check rate limits

## Upgrade and Rollback

```powershell
# Backup first
.\scripts\backup.ps1

# Update code, then restart
.\scripts\start.ps1

# Rollback: restore from backup
# Replace project files with backup contents
```

## License

Personal use only.
