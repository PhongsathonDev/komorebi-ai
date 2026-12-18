# Komorebi AI — Natural Bubble Rhythm & Anti-Forced-2-Bubble Plan

> **วิธีสั่งงาน AI ตัวถัดไป:**
> `อ่านไฟล์ docs/plans/2026-12-18-natural-bubble-rhythm-plan.md แล้วลงมือทำทีละข้อให้ครบตามกฎสถาปัตยกรรม พร้อมเขียน Unit Tests รัน pytest ยืนยัน และติ๊ก [x] เมื่อเสร็จ`

---

## 1. บริบทและหลักฐานจากแชท LINE จริง

จากการวิเคราะห์ log แชทจริงของ `Inoue Shiori` (จำนวน **43 เทิร์นตอบโต้** ไม่นับข้อความ proactive):
- **39/43 เทิร์น (~90.7%)** ตอบเป็น **2 บับเบิลเป๊ะ**
- **4/43 เทิร์น (~9.3%)** ตอบ 1 บับเบิล (3 ใน 4 คือตอบสั้นๆ แค่ `"ฝันดี..."`)
- **0/43 เทิร์น (0%)** ตอบ 3 บับเบิล
- **ข้อความ proactive 4/4 ครั้ง (100%)** มีบรรทัดว่าง (`\n\n`) แบ่งเป็น 2 ย่อหน้าทุกครั้ง
- **~67% ของเทิร์น 2 บับเบิล (26/39 เทิร์น)** มีความยาวรวมสองฟองอยู่ที่ **92–157 ตัวอักษร** (เกินเพดาน `max_collapse_chars=90` ในโค้ดปัจจุบัน)

**อาการที่ทำให้บทสนทนาดูไม่เป็นธรรมชาติ:**
1. **ฝืนแถมบับเบิลที่ 2 (Filler / Padding):** เรื่องที่จบในประโยคเดียวได้แต่แต่งประโยคต่อท้ายเพื่อให้ครบ 2 ฟอง เช่น
   - `"โอเค ไม่เป็นไร ทำงานก่อนได้เลย"` + `"เราก็ยังไม่ไปไหน รออยู่ตรงนี้น้าา"`
   - `"หือ อยากรู้เรื่องอะไรของเราล่ะ 🙈"` + `"ถามมาได้เลย เดี๋ยวตอบให้"`
   - `"ดีแล้ว งั้นเราขอตัวไปนอนก่อนนะ ฝันดีน้า 🌙"` + `"พรุ่งนี้ค่อยมาคุยกันต่อ"`
2. **แยกความคิดเดียวกันออกเป็น 2 ฟองโดยไม่จำเป็น:**
   - `"ได้เลย ได้เลย เดี๋ยวถ้าออกมาหน้าตาดีจะส่งให้ดู แต่อย่าเพิ่งหวังมากนะ 555"` + `"ถ้าไหม้ล่ะก็ห้ามหัวเราะล่ะ"`
3. **ติดสูตร `ฟอง 1 รีแอค + ฟอง 2 ถามกลับ/สั่งสอน`** แทบทุกเทิร์น

---

## 2. เป้าหมาย (Target Distribution)

ปรับจังหวะการตอบให้เหมือนคนไทยแชท LINE จริงๆ โดย **1 ฟองเป็นค่าเริ่มต้น (Single-Bubble Default)**:
- **1 บับเบิล:** ~55–65% (ค่าเริ่มต้นของการคุยปกติ ตอบรับ แซว หรือเล่าเรื่องสั้น)
- **2 บับเบิล:** ~25–35% (ใช้เฉพาะเมื่อเปลี่ยนประเด็นชัดๆ มี 2 จังหวะอารมณ์ หรือส่งรีแอคสั้นแล้วต่อด้วยอีกเรื่อง)
- **3 บับเบิล:** ~5–10% (เฉพาะตอนตื่นเต้น งอน หรือรัวข้อความสั้นๆ)
- **ห้ามตอบ 2 ฟองติดกันเกิน 2 เทิร์น** ในบทสนทนาทั่วไป และ **ห้ามแต่งประโยคแถมเพียงเพื่อให้ได้ 2 ฟอง**

---

## 3. ต้นเหตุเชิงโครงสร้างในโค้ดปัจจุบัน

1. **Few-Shot History Lock-In (ต้นเหตุหลัก):**
   - `agent.messages` เก็บคำตอบ assistant ที่มี `\n\n` (2 ย่อหน้า) สะสม 10–20 เทิร์น ทำให้ LLM เลียนแบบโครงสร้าง 2 ย่อหน้าจาก chat history ของตัวเองแรงกว่ากฎใน System Prompt
   - `vary_bubble_rhythm()` ใน `herandhim/channels/line_bot.py` ยุบฟองเฉพาะตอนส่งออก **ไม่ได้อัปเดตข้อความล่าสุดใน `agent.messages`** ทำให้ LLM ยังเห็น history ของตัวเองเป็น 2 ย่อหน้าอยู่เหมือนเดิมทุกเทิร์น
2. **ขาด Dynamic Per-Turn Bubble Steering ใน `[[VOLATILE]]`:**
   - `herandhim/core/thai_style.py` มีตัวนับ `count_consecutive_assistant_questions()` และ `count_recent_care_nagging()` แล้ว แต่ยังไม่มีตัวนับ **consecutive/recent multi-bubble turns** และยังไม่ดูความสั้น/ลักษณะปิดประโยคของข้อความผู้ใช้เพื่อสั่งบังคับ **1 ฟองเดียว (ห้ามเว้นบรรทัดว่าง)** ในเทิร์นนั้น
3. **ข้อจำกัดของ `vary_bubble_rhythm()` ใน `herandhim/core/humanize.py`:**
   - `max_collapse_chars=90` ต่ำเกินไปสำหรับภาษาไทย (~67% ของเคส 2 ฟองใน log ยาว 92–157 ตัวอักษร จึง bypass เกือบหมด)
   - เงื่อนไข `recent[-1] >= 2 and recent[-2] >= 2` แข็งทื่อเป็นแพตเทิร์น `2-2-1-2-2-1` (อัตรา 2 ฟองยังสูงถึง ~67%)
4. **Prompt ฝั่ง Static และ Proactive ยังชักจูงให้เว้นบรรทัดว่าง (`\n\n`):**
   - `herandhim/scheduler/proactive.py` (บรรทัด 437, 455, 471–472, 1213, 1221, 1227) ยังสั่งให้พิมพ์ `"1–2 ฟองสั้นๆ เว้นบรรทัดคั่น"` / `"สูงสุด 2–3 ย่อหน้า เว้นบรรทัดคั่น"`
   - `herandhim/core/agent.py` (บรรทัด 809), `herandhim/templates/soul/SOUL.th.md` (บรรทัด 24–27), และ `herandhim/onboard.py` (บรรทัด 1453–1456, 2479) ยังไม่กำหนดชัดเจนว่า **1 ฟองคือค่าเริ่มต้น**

---

## 4. กฎสถาปัตยกรรมที่ต้องรักษาไว้ (ห้ามทำพัง)

1. **ห้ามยิง LLM เพิ่ม:** การนับจังหวะฟองและการยุบฟองทั้งหมดต้องเป็น pure Python/heuristic เบาๆ ใน `thai_style.py` และ `humanize.py`
2. **Prompt Cache & Volatile Budget (`herandhim/core/agent.py`):** กฎถาวรให้อยู่ใน Static Prefix / `SOUL.th.md` ส่วนคำสั่งบังคับจังหวะรายเทิร์นให้อยู่ใน `[[VOLATILE]]` (`build_thai_rhythm_directive`) อย่างกระชับ (1–2 บรรทัด)
3. **ไม่สร้างฐานข้อมูลหรือ tracker ซ้ำซ้อน:** ต่อยอด `DeliveryCadenceTracker` ใน `humanize.py` และฟังก์ชันใน `thai_style.py` ที่มีอยู่เดิม
4. **คงความปลอดภัยและอารมณ์พิเศษ:** เคส `crisis_or_distress` หรือข้อความที่มี code block (```` ``` ````) ห้ามบังคับยุบจนเสียความอ่านง่าย

---

## 5. รายละเอียดงานที่ต้องทำ (Tasks)

- [x] **Task 1: ปรับ Default Rule ใน Static Prompt, Soul, Persona และ Proactive ให้ "1 ฟองเป็นค่าเริ่มต้น"**
  * **ไฟล์ที่เกี่ยวข้อง:**
    - `herandhim/core/agent.py` (บรรทัด ~808–809)
    - `herandhim/templates/soul/SOUL.th.md` (บรรทัด ~23–50)
    - `herandhim/onboard.py` (บรรทัด ~1453–1456 และ ~2478–2481)
    - `herandhim/scheduler/proactive.py` (บรรทัด ~437, 455, 471–472, 1213, 1221, 1227)
  * **สิ่งที่ต้องทำ:**
    1. แก้คำสั่งใน `agent.py`, `SOUL.th.md`, และ `onboard.py` ให้ระบุชัดเจนว่า:
       - **ค่าเริ่มต้นคือตอบ 1 ฟองเดียวจบ (ห้ามเว้นบรรทัดว่าง `\n\n`)**
       - แยกเป็น 2 ฟองได้เฉพาะเมื่อมีเหตุผลจริง (เปลี่ยนเรื่องใหม่ชัดๆ หรือมี 2 จังหวะอารมณ์จริงๆ) และ **ห้ามแต่งประโยคแถมเพียงเพื่อจะส่ง 2 ฟอง**
       - ถ้ายูสเซอร์พิมพ์มาสั้นๆ หรือรับคำ ให้ตอบ 1 ฟองสั้นๆ จบได้เลย
    2. เพิ่มตัวอย่างใน `SOUL.th.md` ให้มีตัวอย่างแบบ **1 ฟอง** เป็นส่วนใหญ่ (ทั้งรีแอคสั้น แซวกลับ และเล่าเรื่องสั้นในฟองเดียว) เพื่อลดอคติตัวอย่าง 2 ฟอง
    3. ปรับ prompt ใน `proactive.py` ทั้งไทย/อังกฤษ/จีน ให้ default เป็น **1 ฟองสั้นๆ** (อนุญาต 2 ฟองเฉพาะบางโอกาส ไม่บังคับเว้นบรรทัดว่างทุกครั้ง)

- [x] **Task 2: เพิ่ม Dynamic Single-Bubble Steering ใน `[[VOLATILE]]` (`thai_style.py` + `agent.py`)**
  * **ไฟล์ที่เกี่ยวข้อง:**
    - `herandhim/core/thai_style.py`
    - `herandhim/core/agent.py` (ช่วงเรียก `build_thai_rhythm_directive` บรรทัด ~2276–2298)
  * **สิ่งที่ต้องทำ:**
    1. เพิ่มฟังก์ชันใน `thai_style.py`:
       - `count_recent_multi_bubble_turns(messages, window: int = 5) -> tuple[int, int]`
         นับ `(consecutive_multi, multi_in_window)` จากข้อความ assistant ล่าสุด (ไม่นับ `tool_calls`) โดยถือว่ามี `>= 2` ย่อหน้าเมื่อแยกด้วย `\n\n` แล้วได้ `>= 2` ส่วนที่ไม่ว่าง
       - `is_short_or_closing_user_turn(user_text: str) -> bool`
         คืน `True` เมื่อข้อความล่าสุดของผู้ใช้สั้น (เช่น `<= 25` ตัวอักษรและไม่ใช่คำถามยาว) หรือเป็นคำตอบรับ/บอกลา (`โอเค`, `เค`, `หายแล้ว`, `ฝันดี`, `นั้นสินะ`, `อืม`, `ครับ`, `ค่ะ`, `ได้ๆ`)
    2. ขยายพารามิเตอร์ `build_thai_rhythm_directive()` ให้รับ:
       - `consecutive_multi_bubbles: int = 0`
       - `recent_multi_bubble_count: int = 0`
       - `force_single_bubble: bool = False` (หรือส่ง `user_text: str = ""`)
    3. กฎการฉีดคำสั่งใน `build_thai_rhythm_directive()` (เฉพาะเมื่อไม่ใช่ `user_high_distress`):
       - ถ้า `consecutive_multi_bubbles >= 1` หรือ `recent_multi_bubble_count >= 2` หรือ `is_short_or_closing_user_turn(user_text)`:
         ฉีดคำสั่ง **Hard Single-Bubble** แบบกระชับ:
         > `- 🎯 จังหวะเทิร์นนี้: ตอบ **1 ฟองเดียวเท่านั้น (ห้ามขึ้นย่อหน้าใหม่ / ห้ามมีบรรทัดว่าง)** พิมพ์จบในข้อความเดียวเป็นธรรมชาติ ห้ามแต่งประโยคแถมต่อท้าย`
       - มิฉะนั้น:
         ย้ำสั้นๆ ว่าตอบ 1 ฟองเป็นค่าเริ่มต้น แยก 2 ฟองเฉพาะตอนเปลี่ยนเรื่องหรือตื่นเต้นจริงๆ
    4. อัปเดตจุดเรียกใน `herandhim/core/agent.py` ให้ส่ง `consecutive_multi_bubbles`, `recent_multi_bubble_count` และข้อความล่าสุดของผู้ใช้เข้าไป (รักษา backward compatibility ด้วย default arguments)

- [x] **Task 3: อัปเกรด `vary_bubble_rhythm()` และทำ History Sync (`humanize.py` + `line_bot.py`)**
  * **ไฟล์ที่เกี่ยวข้อง:**
    - `herandhim/core/humanize.py` (`vary_bubble_rhythm`, `DeliveryCadenceTracker`)
    - `herandhim/channels/line_bot.py` (ช่วงส่งข้อความ บรรทัด ~1514–1545)
  * **สิ่งที่ต้องทำ:**
    1. ปรับ `DeliveryCadenceTracker` ให้เก็บ `bubble_counts` ด้วย `deque(maxlen=5)` (จากเดิม `3`) เพื่อให้ดูสัดส่วนย้อนหลัง 4–5 เทิร์นได้
    2. อัปเกรด `vary_bubble_rhythm()` (รักษา backward compatibility ของ signature เดิม):
       - เพิ่มพารามิเตอร์ optional `is_thai: bool = False`, `user_short_turn: bool = False`, `max_collapse_chars: int | None = None`
       - ค่า default ของ `max_collapse_chars`: `140` เมื่อ `is_thai=True`, และ `90` เมื่อ `is_thai=False`
       - เงื่อนไขการยุบฟอง (ข้ามหากมี ```` ``` ```` ในฟองใดฟองหนึ่ง):
         1. **Short-user / Quick-reply guard:** ถ้า `user_short_turn=True` และ `len(joined) <= 110` → ยุบเป็น 1 ฟอง
         2. **After-multi guard:** ถ้า `recent[-1] >= 2` และ `len(joined) <= 85` → ยุบเป็น 1 ฟอง (กันเคสสั้นๆ ที่แตก 2 ฟองติดกัน)
         3. **Streak guard:** ถ้า `len(recent) >= 2 and recent[-1] >= 2 and recent[-2] >= 2` และ `len(joined) <= resolved_max_chars` → ยุบเป็น 1 ฟอง
         4. **Rolling ratio guard:** ถ้าใน 4 เทิร์นล่าสุดมี `>= 3` เทิร์นที่เป็น `>= 2` ฟอง และ `len(joined) <= max(resolved_max_chars, 170)` → ยุบเป็น 1 ฟอง
       - **Clean join helper:** ตอนรวมฟองภาษาไทย ให้เชื่อมด้วยช่องว่างเดียว (`" "`) และจัดระเบียบช่องว่างซ้ำ หากทั้งฟองก่อนหน้าและฟองสุดท้ายลงท้ายด้วยอิโมจิคู่กัน อาจดรอปอิโมจิท้ายฟองแรกออกเพื่อไม่ให้อิโมจิลอยค้างกลางประโยคดูเหมือนจับมาแปะต่อกัน
    3. **History Sync (สำคัญมาก):**
       - ใน `line_bot.py` หลังผ่าน `vary_bubble_rhythm()` หากจำนวนฟองถูกยุบลงจาก `> 1` เหลือ `1` ฟอง ให้ sync ข้อความ assistant ล่าสุดใน `agent.messages` (และ persistence ของ session ถ้ามี helper รองรับ) ให้เป็นข้อความ 1 ย่อหน้าเดียว (`parts[0]`) ที่ไม่มี `\n\n` ค้างอยู่ เพื่อตัดวงจร Few-Shot History Lock-In

- [x] **Task 4: เชื่อม Proactive Delivery เข้ากับ Cadence Tracker (`proactive.py` + `line_bot.py`)**
  * **ไฟล์ที่เกี่ยวข้อง:**
    - `herandhim/channels/line_bot.py` (จุดส่ง proactive push)
    - `herandhim/scheduler/proactive.py`
  * **สิ่งที่ต้องทำ:**
    1. เมื่อส่งข้อความ proactive ผ่าน LINE ให้ผ่านการบันทึก `record_turn_delivery(sid, bubble_count=..., ended_with_emoji=...)` เข้า `DeliveryCadenceTracker` ด้วย (และถ้าข้อความ proactive สั้นและมี `\n\n` โดยไม่จำเป็น ให้พิจารณาใช้ `vary_bubble_rhythm` หรือยึด 1 ฟองเป็นหลักตาม Task 1) เพื่อไม่ให้ข้อความทักก่อนเริ่มรอบด้วยการปูแพตเทิร์น 2 ย่อหน้า

---

## 6. เกณฑ์ตรวจรับและ Unit Tests ที่ต้องเขียน

- [x] **เขียน/อัปเดต Unit Tests** (ใน `tests/test_line_bot.py` และ/หรือ `tests/test_phase9_5_realism.py` หรือไฟล์เทสต์ใหม่ `tests/test_bubble_rhythm.py`):
  1. `count_recent_multi_bubble_turns()`: ทดสอบ streak และ window กับ history ผสมระหว่าง 1 ฟอง, 2 ฟอง, และ tool_calls
  2. `is_short_or_closing_user_turn()`: ทดสอบเคสจริง เช่น `"โอเคค"`, `"หายแล้วๆ"`, `"ฝันดี"`, `"นั้นสินะ"` (ต้องได้ `True`) vs คำถามยาว/เล่าเรื่อง (ต้องได้ `False`)
  3. `build_thai_rhythm_directive()`:
     - เมื่อ `consecutive_multi_bubbles >= 1` หรือ `user_text="โอเคค"` → ต้องมีคำสั่งบังคับ **1 ฟองเดียว (ห้ามเว้นบรรทัดว่าง)**
     - เมื่อ `user_high_distress=True` → ไม่บังคับตัดสั้นแบบแข็งทื่อ
  4. `vary_bubble_rhythm()`:
     - ทดสอบกับข้อความจริงจาก log ที่ยาว 95–135 ตัวอักษร (เช่น `"55555 เข้าใจเลย..."` + `"เอาไว้ก่อนก็ได้นะ..."`, `"ได้เลย ได้เลย..."` + `"ถ้าไหม้ล่ะก็..."`) เมื่อ `is_thai=True` ต้องยุบเป็น 1 ฟองได้ถูกต้อง
     - ทดสอบ rolling ratio guard (`[2, 2, 1, 2]` → เทิร์นถัดไปถูกยุบเป็น 1 ฟอง)
     - ทดสอบ clean join ว่าไม่ทิ้งอิโมจิซ้อนกลางประโยคและไม่ยุบ code block
  5. **History Sync:** เมื่อ `line_bot.py` ยุบคำตอบ 2 ฟองเหลือ 1 ฟอง ข้อความ assistant ล่าสุดใน `agent.messages` ต้องอัปเดตเป็น 1 ย่อหน้า (ไม่มี `\n\n`)
  6. **Proactive Prompt:** ตรวจว่า prompt ใน `proactive.py` เน้น 1 ฟองเป็นค่าเริ่มต้น
- [x] **รัน `pytest` ทั้งหมด** (`pytest tests/test_line_bot.py tests/test_phase9_4_realism.py tests/test_phase9_1_realism.py` และเทสต์ที่เพิ่มใหม่) ให้ผ่าน 100% ไม่มี regression
