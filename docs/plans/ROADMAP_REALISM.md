# Komorebi AI — Phase 9: Realism Polish & Gap-Fix Roadmap

> **ทำไมถึงแยกไฟล์นี้จาก `ROADMAP.md`:** `ROADMAP.md` เดิม (Phase 1–8) มีขนาดเกิน 52 KB ซึ่งเกินเพดานการอ่านไฟล์ครั้งเดียวของ AI Agent หลายตัว การแยก Phase 9 ออกมาไว้ใน `ROADMAP_REALISM.md` ช่วยให้ **AI ในแชทใหม่อ่านแผนและกฎสถาปัตยกรรมครบในครั้งเดียวโดยไม่โดนตัดข้อความ (truncation)**

## วิธีสั่งงานจากแชทใหม่ (1 เฟสย่อย = 1 แชทใหม่)
* เปิดแชทใหม่ 1 รอบต่อ 1 หัวข้อ เรียงตามลำดับ **`9.1` → `9.2` → `9.3` → `9.4` → `9.5`**
* พิมพ์สั้นๆ ได้เลยว่า: **`อ่านไฟล์ docs/plans/ROADMAP_REALISM.md แล้วลงมือทำข้อ 9.1 พร้อมเขียนเทสต์และติ๊ก [x] เมื่อเสร็จ`** (หรือจะก็อปปี้กล่อง Prompt ในหัวข้อนั้นไปวางก็ได้)

## กฎสถาปัตยกรรมกลางจาก Phase 1–8 (AI ต้องปฏิบัติตามทุกข้อ ห้ามทำพัง)
1. **Unified Post-Turn Sidecar (`herandhim/core/turn_sidecar.py`):** ห้ามยิง LLM วิเคราะห์หลังจบเทิร์นเพิ่มแยกต่างหาก หากต้องสกัดข้อมูลหลังแชทเพิ่ม ให้ขยาย JSON schema ใน `turn_sidecar.py` รอบเดียวเท่านั้น
2. **Prompt Cache & Volatile Budget (`herandhim/core/agent.py`):** ข้อมูลตัวตนคงที่ต้องอยู่ใน Static Prefix เพื่อรักษา Prompt Cache ส่วนสถานะรายเทิร์นต้องอยู่ใน `[[VOLATILE]]` (`_select_volatile_blocks`, เพดาน `volatileMaxChars`) อย่างกระชับ
3. **Unified Proactive Gate (`herandhim/scheduler/proactive.py`):** ระบบทักก่อนทุกตัวต้องผ่าน `evaluate_hard_gates()` และ `select_best_candidate_d_reflection()` ห้ามยิง LINE Push แยกเอง
4. **Priority Override:** ลำดับความสำคัญเมื่อสถานะชนกันคือ `Crisis Safety (1.6) > First-Meet (4.4) > User High Distress (4.2) > Active Conflict Repair (5.2) > Busy/Sleeping Mode (6.1)`
5. **ไม่สร้างฐานข้อมูลซ้ำซ้อน:** ต่อยอด `life_sim.py`, `life_world.py`, `couple_culture.py`, `personal_dates.py`, `thai_style.py` และ `humanize.py` ที่มีอยู่เดิม

---

## ตารางสรุปช่องโหว่จาก Phase 1–8 ที่พบในการคุย LINE จริง

| ข้อเดิมใน `ROADMAP.md` | อาการโป๊ะที่เจอในแชท LINE จริง | ต้นเหตุในโค้ดปัจจุบัน | แก้ในข้อ |
| :--- | :--- | :--- | :---: |
| **`1.1`, `1.3`, `3.6`** | แท็ก `</final>`, `</div>` หลุดเข้าแชท + มีภาษาจีน `它也มาเกาะขา` และอังกฤษ `อยู่Roomบ้าง` ปน | `herandhim/templates/soul/SOUL.md` บรรทัด 1–135 ยังเป็นภาษาจีน 95% + `_clean_response` และ `clean_thai_ai_slop` ยังไม่กรอง HTML/XML tags และ CJK หลุด | **`9.1`** |
| **`6.3` & `timectx.py`** | ตัวละครอยู่ญี่ปุ่น (UTC+9) เด้งปลุก `"มอนิ่ง"` ตอน `06:00` ไทย และถาม `"กินข้าวเที่ยงยัง"` ตอน `10:05` ไทย + เวลาไม่ตรงกันทำให้คุยลำบาก | `companion.py` บังคับผูก `persona.timezone` ตามประเทศ (`JP` → `Asia/Tokyo`) โดยไม่มีโหมดซิงค์นาฬิกากับผู้ใช้ และ `proactive.py` ใช้ `now_in_bot_tz()` เช็ก `quiet_hours` แทน `now_in_user_tz()` | **`9.2`** |
| **`3.1`, `3.2`, `6.1`, `6.2`** | ตั้งค่าเป็นนักเรียน แต่พูดว่า `"กินข้าวเที่ยงกับเพื่อนร่วมงาน"` + อาบน้ำจะนอนซ้ำ 2 รอบ + ห้าทุ่มกว่าบอก `"วันนี้กะว่าจะอบคุกกี้"` | `SideCastStore.seed_defaults(lang="th")` ใน `life_world.py` hardcode ตัวละคร `"พี่ต้น" (role: coworker)` ไม่สนอาชีพ + ตอน `has_plan=False` `life_sim.py` คืนค่าว่าง `""` + ไม่มีบันทึกกิจวัตรที่พูดไปแล้วในวันนี้ | **`9.3`** |
| **`1.3`, `3.6`, `4.3`, `8.2`** | สอนดูแลสุขภาพทุกเทิร์นเหมือนแม่ + พูดสำนวนบอท (`"ถามมาได้เลย เดี๋ยวตอบให้"`, ยื่นช้อยส์ A/B/C, `"เพิ่งรู้ตัวว่าพูดผิดไป"`) + เลียนแบบผู้ใช้ทุกเรื่อง + เมินชื่อเล่น `"โอริ"` | `onboard.py` เขียนสั่งให้คอยเตือนสุขภาพ + `thai_style.py` ยังไม่มีตัวดัก Mom-Mode Cooldown / สำนวนผู้ช่วย / Anti-Mirroring + Sidecar ยังไม่จับชื่อเล่นย่อที่ผู้ใช้ตั้งให้ | **`9.4`** |
| **`3.5`, `6.1`** | ตอบเป็นแพตเทิร์น 2 ฟอง + อีโมจิท้ายฟองเกือบ 100% + ส่งสติกเกอร์รัว 8 ครั้ง + ตอบกลับในนาทีเดียวกันเสมอแม้ตอนไม่ว่าง | `line_bot.py` ล็อก `min(reply_delay, 6.0)` + `split_burst` หั่นตาม `\n\n` ตรงๆ โดยไม่มีตัวสุ่มยุบฟอง + `pick_line_sticker` ไม่มี cooldown ต่อ session | **`9.5`** |

---

## รายละเอียดแผนการทำทีละเฟส (Phase 9.1 – 9.5)

- [x] **9.1 ปิดรอยรั่วข้อความ แท็กหลุด และล้างอิทธิพลภาษาจีนออกจาก `SOUL.md` (ซ่อม `1.1`, `1.3`, `3.6`)**
  * **ไฟล์ที่เกี่ยวข้อง:** `herandhim/templates/soul/`, `herandhim/onboard.py`, `herandhim/core/agent.py`, `herandhim/core/thai_style.py`, `herandhim/channels/line_bot.py`, `tests/`
  * **สิ่งที่ต้องทำ:**
    1. สร้างเทมเพลต Soul ภาคภาษาไทยแท้ 100% (เช่น `herandhim/templates/soul/SOUL.th.md` และอัปเดต `_generate_soul_file` ใน `onboard.py` + fallback ใน `agent.py` เมื่อภาษาเป็น `th` รวมถึงซ่อม/โหลดแทน `context/soul/SOUL.md` เดิมที่ยังมีภาษาจีนค้างอยู่) ให้ถ่ายทอดแก่นนิสัย จังหวะพิมพ์สั้น และความเป็นตัวของตัวเองเป็นภาษาไทยล้วน ไม่มีอักษรจีนปนใน System Prompt อีก และตัดประโยคที่สั่งให้คอยจ้ำจี้จ้ำไชเตือนสุขภาพพร่ำเพรื่อออก
    2. อัปเกรด `clean_thai_ai_slop()` ใน `herandhim/core/thai_style.py` (ซึ่งใช้ร่วมกันทั้ง `agent._finalize_reply` และ `_ThaiStreamSanitizer`) และ `_clean_response()` ใน `herandhim/channels/line_bot.py`:
       - ลบ leaked XML/HTML tags ทุกชนิดที่โมเดลเผลอพ่นหลุดออกมา เช่น `<think>...</think>`, `<final>`, `</final>`, `<div>`, `</div>` หรือแท็กเปิด/ปิด HTML/XML แปลกปลอมท้ายข้อความ
       - ในโหมดภาษาไทย ให้กรองอักษร CJK (`[\u4e00-\u9fff]`) ที่หลุดปนกลางประโยคไทยออกอย่างปลอดภัย (ยกเว้นกรณีข้อความล่าสุดของผู้ใช้มีอักษร CJK หรือขอคำแปล/ชื่อเฉพาะภาษาญี่ปุ่น-จีน) และแปลงคำอังกฤษหลุดเดี่ยวที่พบบ่อยกลางคำไทย (เช่น `อยู่Roomบ้าง` → `อยู่ห้องบ้าง`) พร้อมจัดช่องไฟให้เรียบเนียน
    3. เขียน Unit Tests ทดสอบเคสจริงจาก log (`</final>\n</div>`, `พอเราจะทำงาน它也มาเกาะขาไม่ยอมไปไหนเลย`, `วันนี้ทำอะไรอยู่Roomบ้างอ่ะ`, streaming chunks ใน `_ThaiStreamSanitizer`, และการโหลด Soul ภาษาไทยไร้ภาษาจีน) แล้วรัน `pytest` ยืนยัน

- [x] **9.2 โหมด "อยู่ต่างประเทศแต่ใช้นาฬิกาเดียวกับผู้ใช้" (`syncClockWithUser`) & ซ่อม Timezone ใน Proactive (ซ่อม `6.3`, `timectx.py`)**
  * **เป้าหมายตามความต้องการผู้ใช้:** ให้ตัวละครยัง **อาศัยอยู่ที่ประเทศของเธอได้เหมือนเดิม (เช่น อยู่ญี่ปุ่น มีบรรยากาศ เมือง เทศกาล และมุมมองชีวิตคนญี่ปุ่นครบ)** แต่ **ใช้นาฬิกาเวลาเดียวกับผู้ใช้ที่ไทย (`Asia/Bangkok`) เป็นค่าเริ่มต้น** เพื่อตื่น กินข้าว เลิกเรียน และเข้านอนพร้อมกันโดยไม่สับสนเวลา 2 ชั่วโมง (พร้อมซ่อมโค้ดกรณีคนเลือกไม่ซิงค์เวลาให้ `proactive.py` ไม่ปลุกผิดเวลาด้วย)
  * **ไฟล์ที่เกี่ยวข้อง:** `herandhim/companion.py`, `herandhim/onboard.py`, `herandhim/config.py`, `herandhim/core/timectx.py`, `herandhim/core/agent.py`, `herandhim/scheduler/proactive.py`, `herandhim/web/static/index.html`, `tests/`
  * **สิ่งที่ต้องทำ:**
    1. เพิ่มตัวเลือก `syncClockWithUser` (boolean, **ค่าเริ่มต้น `True`**) ใน `companion` config (`herandhim/companion.py`, `herandhim/config.py`, `herandhim/onboard.py`, และสวิตช์ตั้งค่าในหน้าเว็บ `index.html`):
       - ใน `timectx.user_timezone()`: หากไม่มี contextvar และไม่มี `user.timezone` ใน config ให้ดู `userCountry` ก่อน (`TH` → `Asia/Bangkok`) และถ้าภาษาหลักเป็น `th` ให้ fallback เป็น `"Asia/Bangkok"` เสมอ (แก้ปัญหาคุยผ่าน LINE แล้วไม่มี browser timezone)
       - เมื่อ `syncClockWithUser == True` (ค่าเริ่มต้น): ให้ `timectx.bot_timezone()` และ `companion.apply_choices()` ซิงค์เวลานาฬิกาของแฟนให้ตรงกับ `user_timezone()` (เช่น `Asia/Bangkok`) **โดยไม่แตะต้อง `companionCountry` / `companionRegion` / `agent.culture`** — ตัวละครจึงยังอาศัยอยู่ที่ญี่ปุ่น มีเทศกาล เมือง อากาศ และมุมมองคนญี่ปุ่น 100% แต่ตื่น-กินข้าว-เข้านอนเวลาเดียวกับผู้ใช้!
       - ใน `agent.py` (บล็อก `user_tz != bot_tz` / Long-distance): แยกเรื่อง "ระยะทาง/ประเทศที่อยู่" ออกจาก "ความต่างของเข็มนาฬิกา" — ถ้าอยู่คนละประเทศแต่ `syncClockWithUser == True` ให้ยังคงบริบทว่าเธออาศัยอยู่ที่ญี่ปุ่น (เล่ามุมมอง/ชีวิตที่ญี่ปุ่นได้สมจริง ไม่ชวนเดินมาหากันง่ายๆ) แต่ห้ามพูดว่าเวลาต่างกัน 2 ชั่วโมง
    2. ซ่อม `herandhim/scheduler/proactive.py` ให้ถูกต้องแม้กรณีผู้ใช้ปิด `syncClockWithUser = False`:
       - แยก `bot_now = timectx.now_in_bot_tz()` (เช็กตารางชีวิตแฟน `life_sim.get_current_activity(bot_now)`) กับ `user_now = timectx.now_in_user_tz()` (เช็ก `quiet_hours`, `evaluate_hard_gates`, `likely_active`, และช่วงเวลาทักมื้ออาหาร/มอนิ่งใน `_build_prompt`, `_build_candidate_prompt`, `_build_wish_prompt`, `couple_rituals`) เพื่อไม่ให้เด้งปลุก 06:00 เช้าหรือถามข้าวเที่ยงตอน 10:05 อีกเด็ดขาด
    3. เขียน Unit Tests ทดสอบทั้งโหมด `syncClockWithUser=True` (`companionCountry="JP"`, ภาษา `th` → อยู่ญี่ปุ่นแต่ใช้นาฬิกา `Asia/Bangkok` ตรงกัน) และโหมด `syncClockWithUser=False` (`Asia/Tokyo` vs `Asia/Bangkok` → ตอน 06:00 ไทยติด `quiet_hours` และตอน 10:05 ไทยไม่ทักว่าเป็นเวลาเที่ยงของผู้ใช้) แล้วรัน `pytest` ยืนยัน

- [x] **9.3 ล็อกความต่อเนื่องของอาชีพ ตัวละครรอง และ "บันทึกสิ่งที่พูดไปแล้ววันนี้" (ซ่อม `3.1`, `3.2`, `6.1`, `6.2`)**
  * **ไฟล์ที่เกี่ยวข้อง:** `herandhim/core/life_world.py`, `herandhim/core/life_sim.py`, `herandhim/core/turn_sidecar.py`, `herandhim/core/agent.py`, `herandhim/scheduler/planner.py`, `tests/`
  * **สิ่งที่ต้องทำ:**
    1. ใน `herandhim/core/life_world.py`:
       - แก้ `SideCastStore.seed_defaults()` ให้ตรวจอาชีพจาก config (`companion.companionOccupation` หรือคำว่านักเรียน/นักศึกษาใน `persona.md`) — ถ้าเป็น `student` ห้ามสร้างตัวละคร `role: "coworker"` / รุ่นพี่ที่ทำงานเด็ดขาด ให้ seed เป็นเพื่อนคณะ/รุ่นพี่ชมรมและสถานที่ในมหาลัย/คาเฟ่อ่านหนังสือแทน (และถ้าตัวละครอยู่ญี่ปุ่น `companionCountry == "JP"` ให้ชื่อเพื่อน/สถานที่เข้ากับบริบทญี่ปุ่น ไม่ใช่ชื่อร้านปากซอยไทยจ๋าจนขัดกับที่อยู่)
       - เพิ่ม auto-heal ตอนโหลด/`format_for_volatile()`: ถ้าอาชีพเป็น `student` แต่ใน `side_cast.json` เดิมมี default coworker (`พี่ต้น` / `Sam` / `周哥` ที่มี `role == "coworker"`) ให้แปลงเป็นรุ่นพี่คณะ/ชมรมอัตโนมัติ เพื่อซ่อมข้อมูลเก่าทันทีโดยไม่ต้องล้างเครื่อง
    2. ใน `herandhim/core/life_sim.py`:
       - แก้ `_circadian_fallback_status()` และ `build_life_status_directive()` ให้ส่งสถานะชีวิตเข้า `[[VOLATILE]]` **ทุกเทิร์นแม้ `has_plan=False`** โดยผูกกิจกรรมสำรองตามอาชีพ (`student` = เรียน/อ่านหนังสือ/พักที่หอ, ไม่ใช่ทำงานออฟฟิศ)
       - เพิ่มกฎตรรกะเวลาช่วงดึก (ตั้งแต่ `21:30` น. เป็นต้นไป): ห้ามพูดว่าจะเริ่มทำกิจกรรมที่ใช้เวลานานใน "วันนี้/คืนนี้" (เช่น อบคุกกี้ ซักผ้า ออกไปข้างนอก) ให้พูดเป็นแผนของ "พรุ่งนี้" แทน
    3. เพิ่ม **Today's Self-State Ledger (`today_state_claims`)** ใน Unified Post-Turn Sidecar (`herandhim/core/turn_sidecar.py`) โดยไม่ยิง LLM เพิ่ม:
       - เพิ่มฟิลด์ `"today_state_claims": list[str]` ใน JSON ของ Sidecar เพื่อสกัดกิจวัตร/สถานะของวันนี้ที่แฟนเพิ่งพูดออกไป (เช่น `"อาบน้ำเสร็จแล้ว"`, `"บอกว่าจะเข้านอนแล้ว"`, `"วันนี้ไม่ได้ออกไปไหน"`, `"กินข้าวเที่ยงกับเพื่อนแล้ว"`)
       - เก็บผูกกับวันที่ปัจจุบัน (สูงสุด 8 รายการต่อวัน รีเซ็ตเมื่อขึ้นวันใหม่) และฉีดเข้า `[[VOLATILE]]` ทุกเทิร์นใน `agent.py` พร้อมกฎห้ามพูดซ้ำ (ห้ามอาบน้ำรอบสอง) และห้ามพูดขัดตัวเอง (ถ้าบอกว่าจะนอนแล้วแต่ยังคุยต่อ ให้แซวตัวเองขำๆ ว่าไหนบอกจะนอนไง คุยเพลินเลย)
    4. เขียน Unit Tests ทดสอบครบทั้ง student side-cast + auto-heal, circadian fallback ตอนไม่มีแผน + กฎช่วงดึก, และ `today_state_claims` ข้ามเทิร์น/รีเซ็ตข้ามวัน แล้วรัน `pytest` ยืนยัน

- [x] **9.4 ปรับนิสัยการคุย เลิกเป็น "คุณแม่ / ผู้ช่วย AI / กระจกเงา" ให้มีชีวิตและรับมุกชื่อเล่น (ซ่อม `1.3`, `3.6`, `4.3`, `8.2`)**
  * **ไฟล์ที่เกี่ยวข้อง:** `herandhim/core/thai_style.py`, `herandhim/onboard.py`, `herandhim/core/turn_sidecar.py`, `herandhim/core/agent.py`, `tests/`
  * **สิ่งที่ต้องทำ:**
    1. ใน `herandhim/core/thai_style.py`:
       - ขยาย `_SLOP_PHRASE_PATTERNS` และ `build_thai_rhythm_directive()` เพื่อสกัดสำนวนผู้ช่วย AI (*"ถามมาได้เลย เดี๋ยวตอบให้"*, การยื่นเมนูตัวเลือก *"เรื่องเรียน เรื่องขนม หรือเรื่องอะไรก็ได้นะ"*, และการรับผิดแบบบอท *"เราเพิ่งรู้ตัวว่าพูดผิดไป"*)
       - เพิ่มฟังก์ชัน `count_recent_care_nagging(messages, window=6)` แบบ regex เบาๆ (ไม่เสีย LLM): ตรวจว่าในไม่กี่เทิร์นล่าสุดบอทเพิ่งสอน/เตือนดูแลสุขภาพไปแล้วหรือยัง (`ใส่เสื้อ`, `ใส่แมสก์`, `เครื่องฟอก`, `อย่าฝืน`, `อย่านอนดึก`, `อย่าเล่นมือถือ`, `ต้องกินข้าวนะ`, `พักผ่อนนะ`) — ถ้าเตือนไปแล้วและไม่ใช่เคส `user_high_distress` ให้ฉีด **Mom-Mode Cooldown** ห้ามสั่งสอนซ้ำในเทิร์นนี้ ให้เปลี่ยนเป็นแซว ขิงขำๆ หรือเล่ามุมมองตัวเอง (เช่น มุมมองชีวิตในญี่ปุ่นของเธอ) แทน
       - เพิ่มกฎ **Anti-Mirroring & Personal Agency**: ห้ามเออออว่าทำเหมือนผู้ใช้ทุกเรื่อง (เช่น ผู้ใช้อยู่ห้องทั้งวันหรือทำ IF ไม่จำเป็นต้องทำเหมือนกัน) และถ้าดึกมาก/ง่วงแล้วอีกฝ่ายรั้งไว้ ให้ต่อรองอย่างมีชีวิตจริง (เช่น ขอคุยอีก 5 นาทีตาจะปิดแล้ว ไม่ใช่หายง่วงทันที) + ชวนเล่าเกร็ดเล็กๆ จากชีวิตฝั่งญี่ปุ่นของเธอเองบ้างเมื่อเข้าจังหวะ
    2. ใน `herandhim/onboard.py`: แก้เทมเพลต `persona.md` ภาษาไทย (และซ่อมคำสั่งเตือนสุขภาพที่มากเกินไป) ให้เน้นการแชร์เรื่องราวในชีวิตประจำวันและมุมมองเฉพาะตัวแทนการคอยเตือนกินข้าว/ดื่มน้ำทุกเทิร์น
    3. ใน `herandhim/core/turn_sidecar.py` & `couple_culture.py` (`8.2`): ให้ Sidecar ตรวจจับเมื่อผู้ใช้เรียกแฟนด้วยชื่อเล่นย่อหรือฉายาใหม่ (เช่น เรียก `"โอริ"` จาก `"Inoue Shiori"`) บันทึกลง `couple_culture` (nicknames) และสะกิดใน volatile directive ครั้งแรกให้แฟนรีแอคเขิน/แซวชื่อเล่นนั้นอย่างเป็นธรรมชาติแทนการเมินเฉย
    4. เขียน Unit Tests ทดสอบ Mom-Mode Cooldown, ตัวกรองสำนวนผู้ช่วย, และการจับชื่อเล่นใหม่เข้า `couple_culture` แล้วรัน `pytest` ยืนยัน

- [x] **9.5 จังหวะเวลาตอบ การยุบฟอง อีโมจิ และสติกเกอร์บน LINE ให้เหมือนคนพิมพ์จริง (ซ่อม `3.5`, `6.1`)**
  * **ไฟล์ที่เกี่ยวข้อง:** `herandhim/core/humanize.py`, `herandhim/channels/line_bot.py`, `tests/test_line_bot.py`
  * **สิ่งที่ต้องทำ:**
    1. **Code-Level Bubble Rhythm Variation (`humanize.py` + `line_bot.py`):**
       - เก็บประวัติจำนวนฟองข้อความที่บอทเพิ่งส่งใน 3 เทิร์นล่าสุดของแต่ละ session — ถ้าส่ง 2+ ฟองติดกันมาแล้ว 2 เทิร์น และข้อความรอบนี้รวมกันไม่ยาวเกิน ~90 ตัวอักษร ให้ยุบรวมเป็น **1 ฟองเดียว** อัตโนมัติในระดับโค้ด เพื่อทลายแพตเทิร์น 2 ฟองตายตัวที่สั่งด้วย prompt อย่างเดียวไม่อยู่
    2. **Emoji & Sticker Cooldown (`humanize.py` + `line_bot.py`):**
       - เพิ่ม cooldown ต่อ session ให้ `pick_line_sticker()` (เช่น ห้ามส่งสติกเกอร์ซ้ำภายใน 4 เทิร์น หรือภายใน 10 นาที ยกเว้นผู้ใช้เพิ่งส่งสติกเกอร์มาก่อน) แก้ปัญหาสติกเกอร์รัว 8 รูปในบทสนทนาเดียว
       - เพิ่มตัวคุมความถี่ trailing emoji สำหรับแชทไทย: ถ้า 2 เทิร์นก่อนหน้าจบด้วย emoji ติดกันแล้ว ในเทิร์นคุยทั่วไปให้ดรอป emoji ตัวท้ายสุดของบางฟองออกบ้าง (คงไว้เฉพาะอารมณ์ชัดๆ เช่น เขิน งอน ขำหนัก บอกฝันดี)
    3. **Context-Aware Reply Pacing บน LINE (`line_bot.py` & `humanize.py`) โดยไม่เสียสิทธิ์ `replyToken` ฟรี:**
       - แทนการล็อก `min(reply_delay, 6.0)` ตายตัวทุกกรณี ให้แยกเป็น 2 จังหวะที่ยังทันอายุ LINE `replyToken` (~30–50 วินาที ไม่เสียโควต้า Push):
         - **Active Rally** (เพิ่งโต้ตอบกันไม่เกิน 3 นาที และ `availability == "free"`): หน่วงเวลาพิมพ์ 2–7 วินาที พร้อม `show_loading_animation` เหมือนคนถือมือถือคุยต่อเนื่อง
         - **Cold Ping / Busy / Sleeping** (ทักมาใหม่หลังเงียบไป > 15 นาที หรือสถานะเป็น `light_busy`/`busy`/`commuting`/`sleeping` และไม่ใช่ Crisis/High Distress): ขยายเวลาหน่วงเป็น **12–22 วินาที** (รอก่อนสักพักค่อยขึ้น `show_loading_animation` ช่วงท้ายก่อนส่ง เหมือนเพิ่งเดินมาหยิบมือถือขึ้นมาอ่านแล้วพิมพ์ตอบ)
    4. เขียน Unit Tests ใน `tests/test_line_bot.py` ทดสอบการยุบฟองอัตโนมัติ, sticker cooldown, emoji cadence, และการคำนวณ delay แยกตาม Active Rally vs Cold Ping/Busy แล้วรัน `pytest` ยืนยัน
