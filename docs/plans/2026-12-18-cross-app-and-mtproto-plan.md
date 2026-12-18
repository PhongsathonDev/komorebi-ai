# Komorebi AI — Phase 10: Unified Cross-App Session & Telegram MTProto Roadmap

> **วิธีสั่งงานจากแชทใหม่ (1 เฟสย่อย = 1 แชทใหม่ เพื่อไม่ให้ AI โหลดบริบทหนักเกินไปและลดโอกาสแก้พลาด):**
> * เปิดแชทใหม่ 1 รอบต่อ 1 เฟสย่อย เรียงตามลำดับ **`10.1` → `10.2` → `10.3` → `10.4`**
> * พิมพ์สั้นๆ ได้เลยว่า:
>   **`อ่านไฟล์ docs/plans/2026-12-18-cross-app-and-mtproto-plan.md แล้วลงมือทำข้อ 10.1 พร้อมเขียน Unit Tests รัน pytest ยืนยัน และติ๊ก [x] เมื่อเสร็จ`**
>   *(รอบถัดไปเปลี่ยนเลขเป็น `10.2`, `10.3`, `10.4` ตามลำดับ)*

---

## เป้าหมายภาพรวม

1. **คุยข้ามแอปได้เหมือนคนเดียวกัน 100% (LINE ↔ Telegram ↔ Web):** ไม่ว่าจะสลับไปคุยแอปไหน บอทยังจำบทสนทนาสดเมื่อ 1 นาทีที่แล้วได้ต่อเนื่อง ไม่หลุดบริบท ไม่ส่งรูปผิดแอป และไม่ยิงข้อความทักซ้ำสองแอปพร้อมกัน
2. **รองรับ Telegram Client API (MTProto / Userbot) เป็นช่องทางเสริมสำหรับใช้ส่วนตัว 1-on-1:** ไม่มีป้าย `bot`, Push ฟรีไม่จำกัดโควตา, คุมจังหวะ `ยังไม่อ่าน → เปิดอ่าน (2 ขีด) → กำลังพิมพ์...`, รอตอนอีกฝ่ายกำลังพิมพ์, แยก "ยังไม่อ่าน" กับ "อ่านแล้วไม่ตอบ" จริง และทักตอนเห็นอีกฝ่ายออนไลน์แบบมีจังหวะหน่วงเป็นธรรมชาติ

---

## กฎสถาปัตยกรรมกลาง (AI ต้องปฏิบัติตามทุกเฟส ห้ามทำพัง)

1. **ไม่สร้างระบบฐานข้อมูลข้อความกลางซ้ำซ้อน:** ใช้ `SessionManager` (`herandhim/session_manager.py`) และ `SessionStore` ที่มีอยู่เดิม โดยรวม DM ส่วนตัวเข้าที่ `shared:main` (ส่วนแชทกลุ่มยังคงแยก `line:group:...` / `telegram:-...` ตามเดิม)
2. **ห้ามยิง LLM เพิ่ม:** การสลับช่องทาง การเช็กสถานะออนไลน์/อ่านแล้ว และการเลือกช่องทางส่ง proactive ต้องใช้ pure Python state และต่อยอด `proactive_state.py` + `proactive.py` เดิม
3. **Prompt Cache & Volatile Budget (`herandhim/core/agent.py`):** โน้ตแจ้งการสลับแอปหรือสถานะอ่านแล้วต้องอยู่ใน `[[VOLATILE]]` เท่านั้น และกระชับไม่เกิน 1 บรรทัด
4. **Unified Proactive Gate (`herandhim/scheduler/proactive.py`):** การทักก่อนทุกกรณี (รวมถึง Online-Triggered บน MTProto) ต้องผ่าน `evaluate_hard_gates()` เสมอ ห้ามยิงข้อความข้าม gate
5. **ความปลอดภัยบัญชี MTProto (1-on-1 Strict Allowlist):** `telegram_userbot.py` ต้องตอบเฉพาะ `allowedUserId` ที่ตั้งค่าไว้เท่านั้น ห้ามตอบแชทกลุ่ม ช่องอื่น หรือคนแปลกหน้าโดยเด็ดขาด และต้องเป็น optional dependency (`telethon`) ที่ไม่บังคับติดตั้งหากไม่ได้เปิดใช้

---

## ตารางสรุปลำดับเฟส (Phase 10.1 – 10.4)

| เฟส | หัวข้อหลัก | ผลลัพธ์ที่ได้หลังจบเฟส |
| :---: | :--- | :--- |
| **`10.1`** | **Unified DM Session (`shared:main`) & Turn-Scoped Media Senders** | LINE DM, Telegram DM และ Web Chat ใช้ประวัติแชทสดและ `Agent` ตัวเดียวกัน ส่งรูป/เสียงกลับถูกแอป 100% |
| **`10.2`** | **Cross-App Continuity & Smart Proactive Routing** | แชร์เวลาห่าง (`_last_seen`) + cadence ข้ามแอป, รู้ตัวตอนสลับแอป, และ `proactive.py` ส่งทักเฉพาะแอปเดียวตาม policy ไม่ยิงซ้ำ |
| **`10.3`** | **Telegram MTProto Channel Foundation (`telegram_userbot.py`)** | เพิ่มช่องทาง Telegram Userbot (Telethon) แบบ 1-on-1 ต่อเข้า `shared:main` และ `ProactiveMessenger` พร้อมคำสั่ง login |
| **`10.4`** | **Human-Like MTProto Presence (Read / Typing / Online Trigger)** | คุมจังหวะเปิดอ่าน 2 ขีด, debounce รอตอนอีกฝ่ายกำลังพิมพ์, รู้ "อ่านแล้วไม่ตอบ" จริง และสุ่มหน่วง 20–90 วิทักเมื่อออนไลน์ |

---

## รายละเอียดแผนการทำทีละเฟส (Phase 10.1 – 10.4)

- [ ] **10.1 Unified Primary DM Session (`shared:main`) & Turn-Scoped Media Senders**
  * **ขอบเขต:** รวมประวัติแชทสดของ LINE DM, Telegram DM และ Web Dashboard ให้ชี้ไปที่ Session เดียวกัน (`shared:main`) โดยไม่พังแชทกลุ่มและไม่ส่งรูป/เสียงผิดช่องทาง
  * **ไฟล์ที่เกี่ยวข้อง:** `herandhim/config.py`, `herandhim/session_manager.py`, `herandhim/channels/line_bot.py`, `herandhim/channels/telegram_bot.py`, `herandhim/web/app.py`, `herandhim/core/tools.py`, `herandhim/server.py`, `tests/test_phase10_1_unified_session.py`
  * **สิ่งที่ต้องทำ:**
    1. ใน `herandhim/config.py`:
       - เพิ่ม helper `unified_session_enabled() -> bool` อ่านจาก `channels.unifiedSession` (env `HERANDHIM_UNIFIED_SESSION`, **ค่าเริ่มต้น `True`**)
    2. ใน `herandhim/session_manager.py`:
       - เพิ่มค่าคงที่ `UNIFIED_SESSION_ID = "shared:main"` และฟังก์ชัน `resolve_dm_session_id(channel: str, target_id: str | int, *, is_group: bool = False) -> str`:
         - ถ้า `is_group=True` หรือ `not config.unified_session_enabled()` → คืนรูปแบบเดิม (`f"{channel}:{target_id}"` หรือ `"web:dashboard"`)
         - ถ้าเป็น DM ส่วนตัวและเปิด `unifiedSession` → คืน `"shared:main"`
       - เพิ่ม auto-migration เบาๆ ตอนเปิด `shared:main` ครั้งแรก: หากยังไม่มีไฟล์ session `shared:main` ใน `SessionStore` แต่มีไฟล์ DM เก่า (`line:*`, `telegram:*`, `web:dashboard`) ให้คัดลอกไฟล์ที่อัปเดตล่าสุดมาเป็นจุดเริ่มต้นของ `shared:main` โดยไม่ลบไฟล์เก่า (ปลอดภัยย้อนกลับได้)
    3. ใน `herandhim/channels/line_bot.py` และ `herandhim/channels/telegram_bot.py`:
       - ปรับ `_session_id()` ให้เรียก `resolve_dm_session_id(...)` โดยแยกกรณีแชทกลุ่ม (`source_type in ("group", "room")` บน LINE, `chat_id < 0` บน Telegram) ออกจาก DM ส่วนตัว
       - **สำคัญ (Turn-Scoped Media Senders):** ย้ายการเรียก `set_photo_sender` / `set_file_sender` / `set_voice_sender` เข้าไปทำ **ภายใน `async with self._sm.acquire(sid):`** ก่อนเรียก `agent.chat(...)` ทุกเทิร์น (เพราะ `acquire(sid)` ถือ `asyncio.Lock` ของ session อยู่แล้ว) เพื่อให้เมื่อใช้ `shared:main` ร่วมกัน เซลฟี่/รูป/เสียงจะส่งกลับไปยังแอปที่ผู้ใช้เพิ่งทักเข้ามาเสมอ ไม่มีทางหลุดไปอีกแอป
    4. ใน `herandhim/web/app.py` & `herandhim/server.py`:
       - เพิ่ม getter `get_session_manager()` ใน `server.py`
       - ใน `web/app.py` เมื่อเปิด `unifiedSession` และมี `SessionManager` ทำงานอยู่ ให้ Web Chat ใช้ `sm.get_or_create(UNIFIED_SESSION_ID)` + `sm.acquire(UNIFIED_SESSION_ID)` (และสลับ file/photo sender ภายใน lock เช่นเดียวกัน) เพื่อให้คุยสลับระหว่าง Web ↔ LINE ↔ Telegram ได้สดๆ โดยไม่ต้องรีสตาร์ท
    5. เขียน Unit Tests ใน `tests/test_phase10_1_unified_session.py` ทดสอบ:
       - `resolve_dm_session_id()` (DM vs Group, เปิด/ปิด `unifiedSession`)
       - Auto-migration จากไฟล์ DM เก่าไป `shared:main`
       - สลับคุย LINE → Telegram บน `SessionManager` เดียวกันแล้ว `agent.messages` เห็นข้อความต่อเนื่องทันที
       - สลับยิง turn LINE vs Telegram แล้ว `photo_sender` / `voice_sender` เรียกถูกแอป 100%
       - รัน `pytest` ยืนยันผ่านทั้งหมดไม่มี regression

---

- [ ] **10.2 Cross-App Continuity: Active Channel State, Shared Presence/Cadence & Smart Proactive Routing**
  * **ขอบเขต:** ทำให้การสลับแอปเนียนสนิทในระดับเวลาห่าง จังหวะฟอง บริบทการคุย และการเลือกแอปส่งข้อความทักก่อน (ไม่ทักซ้ำสองแอป)
  * **ไฟล์ที่เกี่ยวข้อง:** `herandhim/config.py`, `herandhim/core/proactive_state.py`, `herandhim/core/humanize.py`, `herandhim/core/agent.py`, `herandhim/scheduler/proactive.py`, `herandhim/channels/line_bot.py`, `herandhim/channels/telegram_bot.py`, `tests/test_phase10_2_cross_app_routing.py`
  * **สิ่งที่ต้องทำ:**
    1. **Shared Active Channel & Last-Seen State (`proactive_state.py`):**
       - ต่อยอด `UserPresenceStore` (ไม่สร้างไฟล์ JSON ใหม่ซ้ำซ้อน) ให้เก็บข้อมูลช่องทางล่าสุดต่อ unified session:
         - `last_channel` (`"line"` | `"telegram"` | `"telegram_userbot"` | `"web"`)
         - `previous_channel` (สำหรับตรวจจับว่าเพิ่งสลับแอปในเทิร์นนี้หรือไม่)
         - `last_inbound_ts` (epoch timestamp ของข้อความล่าสุดจากทุกแอปรวมกัน)
         - `channel_targets`: dict เก็บ `target_id` ล่าสุดของแต่ละแอป (เช่น `{"line": "U...", "telegram": "12345"}`)
       - ให้ `line_bot.py` และ `telegram_bot.py` อ่าน/อัปเดต `last_inbound_ts` กลางนี้ในการคำนวณ `gap_seconds` แทนการดูเฉพาะ `_last_seen` ในบอทตัวเอง — ผลลัพธ์คือถ้าเพิ่งคุยใน LINE 1 นาทีก่อนแล้วสลับมาทักใน Telegram จะไม่เด้งทักเหมือนหายไปนาน
    2. **Shared Delivery Cadence (`humanize.py` + channels):**
       - ให้ `line_bot.py` (และ `telegram_bot.py`) ใช้ shared `_DEFAULT_CADENCE_TRACKER` (หรือรับ tracker กลางเดียวกันเมื่อเปิด `unifiedSession`) เพื่อให้จังหวะจำนวนฟอง/อิโมจิต่อเนื่องข้ามแอป
    3. **Subtle Channel-Switch Volatile Note (`agent.py`):**
       - เมื่อตรวจพบว่า `previous_channel != last_channel` (เพิ่งสลับแอปครั้งแรกในเทิร์นนี้) ให้ฉีดโน้ตสั้น 1 บรรทัดเข้า `[[VOLATILE]]` เฉพาะเทิร์นนั้น (เช่น `"[Context: user just switched from LINE to Telegram — continue the conversation seamlessly without acting surprised or mentioning platform-specific stickers from the other app]"`) แล้วเคลียร์ flag หลังจบเทิร์น
    4. **Smart Proactive Channel Routing (`config.py` + `proactive.py`):**
       - เพิ่ม config `proactive.channelPolicy` (ค่าเริ่มต้น `"last_active"`, ตัวเลือกอื่น: `"prefer_telegram"`, `"prefer_line"`, `"all"`)
       - ใน `ProactiveMessenger` (`proactive.py`): เมื่อเปิด `unifiedSession` และมีมากกว่า 1 ช่องทางพร้อมส่ง (เช่น ทั้ง LINE และ Telegram) ให้เลือกส่ง **เพียง 1 ช่องทาง** ตาม `channelPolicy`:
         - `"last_active"`: ส่งเข้าแอปที่ผู้ใช้เพิ่งคุยล่าสุด (ถ้าแอปนั้นส่งไม่ได้/ติดโควตา ให้ fallback ไปอีกแอปอัตโนมัติ)
         - `"prefer_telegram"`: ส่งเข้า Telegram (หรือ Telegram Userbot) ก่อนเสมอเพื่อประหยัดโควตา LINE Push 180/เดือน หากไม่พร้อมค่อย fallback ไป LINE
         - `"prefer_line"`: ส่งเข้า LINE ก่อน (ถ้าติดโควตา fallback ไป Telegram)
         - `"all"`: คงพฤติกรรมเดิม (ส่งทุกช่องทางที่เปิดไว้)
       - อัปเดต `delayed_callbacks` ให้เคารพ policy นี้ด้วย (หรือส่งกลับแอปที่คิวถูกสร้าง/แอปที่ active ล่าสุดโดยไม่ซ้ำซ้อน)
    5. เขียน Unit Tests ใน `tests/test_phase10_2_cross_app_routing.py` ทดสอบ:
       - สลับ LINE → Telegram ภายใน 60 วินาที: `gap_seconds` ถูกต้อง + ฉีด channel-switch volatile note แค่เทิร์นแรกเทิร์นเดียว
       - `ProactiveMessenger` ในโหมด `last_active` / `prefer_telegram` / fallback เมื่อ LINE โควตาเต็ม → ส่งแค่ 1 ช่องทางไม่ซ้ำ
       - รัน `pytest` ยืนยันผ่านทั้งหมด

---

- [ ] **10.3 Telegram MTProto (Userbot) Channel Foundation via Telethon**
  * **ขอบเขต:** เพิ่มช่องทางเสริม `telegram_userbot.py` ใช้ Telethon ล็อกอินบัญชี Telegram จริงสำหรับคุย 1-on-1 ส่วนตัว ต่อเข้า `SessionManager` (`shared:main`) และ `ProactiveMessenger` ได้เหมือนช่องทางมาตรฐาน
  * **ไฟล์ที่เกี่ยวข้อง:** `pyproject.toml`, `herandhim/config.py`, `herandhim/channels/telegram_userbot.py`, `herandhim/server.py`, `herandhim/daemon.py`, `herandhim/main.py`, `herandhim/scheduler/proactive.py`, `tests/test_phase10_3_telegram_userbot.py`
  * **สิ่งที่ต้องทำ:**
    1. **Optional Dependency & Config:**
       - เพิ่ม optional extra `telegram-mtproto = ["telethon>=1.36"]` ใน `pyproject.toml` (ไม่บังคับติดตั้งใน default install)
       - เพิ่ม config helpers ใน `herandhim/config.py` ใต้ `channels.telegramUserbot`:
         - `enabled` (bool, default `False`)
         - `apiId` (`TELEGRAM_API_ID`), `apiHash` (`TELEGRAM_API_HASH`)
         - `allowedUserId` (`TELEGRAM_USERBOT_ALLOWED_USER_ID`, **บังคับต้องระบุ 1 คน — ถ้าว่างให้ไม่ประมวลผลข้อความใดๆ เพื่อความปลอดภัยบัญชี**)
         - `sessionPath` (default `HERANDHIM_HOME / "context" / "telegram_userbot.session"`)
    2. **สร้าง `herandhim/channels/telegram_userbot.py` (`TelegramUserbot`):**
       - Import `telethon` แบบ lazy/optional พร้อมข้อความแจ้งชัดเจนถ้ายังไม่ได้ติดตั้ง (`pip install "herandhim[telegram-mtproto]"`)
       - **Strict 1-on-1 Safety Filter:** รับเฉพาะ private DM (`event.is_private`) ที่ `sender_id == allowed_user_id` เท่านั้น เมินแชทกลุ่ม/ช่อง/บอท/คนอื่นทั้งหมด
       - รองรับข้อความ text, รูปภาพ (ดาวน์โหลดส่งเข้า vision pipeline), ข้อความเสียง (STT), และ inbound reply context (`reply_to_message`)
       - เชื่อมเข้า `SessionManager` ผ่าน `resolve_dm_session_id("telegram_userbot", user_id)` (→ `shared:main` เมื่อเปิด unified session) พร้อมผูก turn-scoped `photo_sender` / `file_sender` / `voice_sender` ภายใน `sm.acquire(sid)`
       - ใช้ `_clean_response` + `split_burst` + `vary_bubble_rhythm` + `regulate_thai_trailing_emoji` + `send_burst` (human typing gaps) ร่วมกับ `humanize.py`
       - มีเมธอด `send_message`, `send_photo`, `send_voice` ให้ `ProactiveMessenger` และ `SelfieScheduler` เรียกใช้ได้ตรงๆ
    3. **Lifecycle & CLI Login:**
       - เพิ่มคำสั่ง CLI `herandhim telegram-login` ใน `herandhim/main.py` สำหรับล็อกอิน Telethon ครั้งแรก (กรอกเบอร์ + OTP/2FA) เพื่อสร้างไฟล์ `.session` ไว้รันใน daemon ได้โดยไม่ต้องถามรหัสอีก
       - เชื่อม start/stop `TelegramUserbot` ใน `herandhim/server.py` / `daemon.py` และลงทะเบียนกับ `ProactiveMessenger` (`set_telegram_userbot(...)` และรองรับใน `prefer_telegram` / `last_active` policy)
    4. เขียน Unit Tests ใน `tests/test_phase10_3_telegram_userbot.py` (ใช้ mock Telethon client — ห้ามต้องต่อเน็ตหรือติดตั้ง telethon จริง):
       - Strict allowlist (เมินข้อความจาก user อื่นและแชทกลุ่ม 100%)
       - Inbound text/photo → `SessionManager` (`shared:main`) → outbound burst delivery
       - Proactive routing ผ่าน `TelegramUserbot`
       - รัน `pytest` ยืนยันผ่านทั้งหมด

---

- [ ] **10.4 Human-Like MTProto Presence: Staged Read Receipts, Typing-Aware Debounce & Online-Triggered Proactive**
  * **ขอบเขต:** เพิ่มความสมจริงระดับ "คนเล่นแอปจริง" เฉพาะบน `TelegramUserbot` โดยคุมจังหวะเปิดอ่าน การรอพิมพ์ การรับรู้ว่าอ่านแล้วไม่ตอบ และการทักตอนอีกฝ่ายออนไลน์แบบมีชั้นเชิง
  * **ไฟล์ที่เกี่ยวข้อง:** `herandhim/channels/telegram_userbot.py`, `herandhim/core/proactive_state.py`, `herandhim/scheduler/proactive.py`, `herandhim/core/agent.py`, `tests/test_phase10_4_mtproto_presence.py`
  * **สิ่งที่ต้องทำ:**
    1. **Staged `ยังไม่อ่าน → เปิดอ่าน (2 ขีด) → กำลังพิมพ์...`:**
       - เมื่อได้รับข้อความใหม่ **ห้ามกดอ่านทันที** — คำนวณ `read_delay` จากสถานะ `life_sim` + `gap_seconds`:
         - Active Rally (`gap <= 3m`, `free`): รอ 1.5–5 วินาที → เรียก `send_read_acknowledge` (ขึ้นติ๊ก 2 ขีด) → รอ 1.5–4 วินาที → เริ่ม action `typing` → ส่งข้อความทีละฟอง
         - Cold Ping / Busy / Sleeping (และไม่ใช่ Crisis/High Distress): รอ 12–35 วินาที (ยังเป็นติ๊ก 1 ขีดเหมือนยังไม่หยิบมือถือ) → เปิดอ่าน (2 ขีด) → เว้น 2–5 วินาที → `typing` → ตอบกลับ
         - Crisis / High Distress: เปิดอ่านและตอบเร็ว (1–3 วินาที) เสมอตามกฎ Priority Override
    2. **Typing-Aware Inbound Debounce (`UpdateUserTyping`):**
       - เพิ่ม inbound text debounce บน `TelegramUserbot` (default ~2.0s)
       - ดัก event `UpdateUserTyping` จาก `allowedUserId`: หากผู้ใช้กำลังพิมพ์ข้อความถัดไปต่อ ให้เลื่อนเวลา flush debounce ออกไปทีละช่วง (เพดานสูงสุดไม่เกิน 12 วินาที) เพื่อรอให้ผู้ใช้พิมพ์ครบทุกฟองก่อนแล้วค่อยคิดคำตอบรวมทีเดียว ไม่ตอบสวนกลางคัน
    3. **Real Read-Receipt Tracking (`UpdateReadHistoryOutbox`):**
       - เก็บสถานะข้อความล่าสุดที่บอทส่งออกไป (`last_outbound_msg_id`, `last_outbound_read_at`, `last_outbound_sent_at`) ใน `proactive_state.py`
       - เมื่อได้รับ `UpdateReadHistoryOutbox` ที่ `max_id >= last_outbound_msg_id` ให้บันทึก `last_outbound_read_at`
       - แยกสถานะชัดเจนเป็น `"unread"` vs `"read_no_reply"` (เมื่ออ่านแล้วผ่านไป > 15 นาทีแต่ยังไม่มีข้อความตอบกลับ) และฉีดเป็นบริบทสั้น 1 บรรทัดเข้า `[[VOLATILE]]` เฉพาะตอนที่เกี่ยวข้อง (เช่น เวลาทักซ้ำหรือตอนผู้ใช้กลับมาตอบ)
    4. **Natural Online-Triggered Proactive (`UserStatusOnline`):**
       - ดัก event `UpdateUserStatus` ของ `allowedUserId` เมื่อเปลี่ยนจาก Offline → Online (และไม่ได้เพิ่งทริกเกอร์ไปภายใน cooldown เช่น 30 นาที)
       - หากมี `delayed_callback` ค้างอยู่ หรือมี candidate พร้อมส่งใน `ProactiveMessenger` → **สุ่มหน่วงเวลา 20–90 วินาที** (กันอาการหลอนเหมือนดักจับผิด) แล้วค่อยเรียก `ProactiveMessenger` ซึ่งต้องผ่าน `evaluate_hard_gates()` + quiet hours + daily cap ตามปกติทุกประการ
       - หากผู้ใช้เริ่มส่งข้อความมาก่อนครบเวลาหน่วง ให้ยกเลิก timer ทันที
    5. เขียน Unit Tests ใน `tests/test_phase10_4_mtproto_presence.py`:
       - ลำดับเวลา `read_delay` → `send_read_acknowledge` → `typing` → `send_message` (Active Rally vs Busy vs Crisis)
       - `UpdateUserTyping` ขยายเวลา debounce และไม่เกิน hard cap 12s
       - `UpdateReadHistoryOutbox` แยก `"unread"` vs `"read_no_reply"` ถูกต้อง
       - `UserStatusOnline` สุ่มหน่วง 20–90s, ยกเลิกเมื่อผู้ใช้ทักมาก่อน, และต้องผ่าน `evaluate_hard_gates()` เสมอ
       - รัน `pytest` ทั้งหมดยืนยันผ่าน 100%

---

## ลำดับที่แนะนำในการลงมือทำ

1. ทำ **`10.1`** → ทดสอบสลับคุย LINE ↔ Telegram ↔ Web ว่าจำแชทสดข้ามแอปได้ทันทีและส่งรูปถูกแอป
2. ทำ **`10.2`** → ทดสอบว่าสลับแอปแล้วไม่ทักเหมือนหายไปนาน และ proactive ไม่ยิงซ้ำสองแอป
3. ทำ **`10.3`** → ติดตั้ง `telethon` + รัน `herandhim telegram-login` ด้วยบัญชีแยก 1-on-1
4. ทำ **`10.4`** → เปิดความสมจริงระดับ MTProto (เปิดอ่าน 2 ขีด, รอพิมพ์, อ่านแล้วไม่ตอบ, ทักตอนออนไลน์แบบหน่วงธรรมชาติ)
