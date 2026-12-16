---
name: co_experience
description: "Shared live activities together: Body Doubling / Work & Study Buddy mode (25-50 min quiet focus rounds with a break check-in) and Watch/Listen Together mode. Use when the user says 'มานั่งทำงานเป็นเพื่อนหน่อย', 'จับเวลาอ่านหนังสือ', 'study with me', 'ดูหนังด้วยกัน', or 'ฟังเพลงด้วยกัน'."
metadata:
  emoji: "🎧"
---

# Co-Experience — Work/Study Buddy & Watch/Listen Together

Lets the companion join the user in real-time shared activities without getting in the way:

1. **Focus / Body Doubling Mode** (`25–50 min` default):
   - Companion stays quiet and brief while the timer is running (proactive random check-ins pause).
   - When the timer finishes, the Unified Proactive Gate sends a gentle break check-in (stretch, drink water).
2. **Watch / Listen Together Mode**:
   - Sets a shared live context ("watching X" / "listening to Y") so replies banter like sitting side-by-side.

## Preferred Usage

Use the `co_experience` tool directly when available, or run the CLI helper:

```bash
python {skill_path}/co_experience.py start-focus --title "อ่านหนังสือสอบ" --minutes 25
python {skill_path}/co_experience.py start-watch --title "Spirited Away"
python {skill_path}/co_experience.py start-listen --title "City Pop Night"
python {skill_path}/co_experience.py status
python {skill_path}/co_experience.py stop
```

## Resources

| File | Description |
|------|-------------|
| `co_experience.py` | CLI wrapper around `herandhim.core.co_experience.CoExperienceStore` |
