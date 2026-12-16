# Komorebi AI — Development Roadmap

> **เป้าหมาย:** พัฒนาต่อยอดโปรเจค (fork จาก HerAndHim) ให้เป็น **AI แฟน (Girlfriend / Boyfriend)** ที่คุยภาษาไทยได้เป็นธรรมชาติ สนุก มีชีวิตชีวา คุยเล่นได้ไม่น่าเบื่อ และอยู่เป็นเพื่อนแก้เหงาสำหรับคนอยู่คนเดียว

## วิธีใช้งาน Roadmap นี้
* สั่งทำทีละข้อย่อย (เช่น `"ทำข้อ 1.1"` หรือ `"เริ่ม Phase 1 ข้อ 1.1 กับ 1.2"`) เพื่อคุมขอบเขตการแก้โค้ดให้ทดสอบง่ายและไม่พัง
* เมื่อทำข้อไหนเสร็จและทดสอบผ่านแล้ว ให้ติ๊ก `[x]` เพื่อติดตามความคืบหน้า

---

## Phase 1: รองรับภาษาไทยเต็มรูปแบบ (Full Thai Localization)

เป้าหมาย: ให้ระบบคุยภาษาไทยได้เป็นธรรมชาติตั้งแต่ตัวเลือกตั้งค่า Prompt ภายใน จังหวะการพิมพ์ ปฏิทินเทศกาล ไปจนถึงระบบความปลอดภัย

- [ ] **1.1 เพิ่มตัวเลือกภาษาไทย (`th`) ใน Onboarding, Companion และ Identity Localization**
  * เพิ่ม `"th"` (ภาษาไทย) ใน `_LANGUAGES` และชื่อเริ่มต้นภาษาไทยใน `_TEXT_DEFAULTS_BY_LANG`
  * เพิ่มการรองรับการแปล/สร้างเอกสารตัวตน (`SOUL.md`, `persona.md`, `PROFILE.md`) สำหรับภาษาไทย
  * ไฟล์ที่เกี่ยวข้อง: `herandhim/onboard.py`, `herandhim/companion.py`, `herandhim/core/localize.py`

- [ ] **1.2 อัปเกรดระบบภาษาภายใน Core & Scheduler ให้รองรับภาษาไทยแบบ Native**
  * อัปเกรด `herandhim/core/lang.py` จากเดิมที่แยกแค่ `is_chinese()` vs English ให้รองรับ `is_thai()` / multi-language dispatch
  * เพิ่ม Prompt ภาษาไทยสำหรับระบบทักก่อน (`proactive.py`), ระบบความปรารถนา/สิ่งที่อยากทำด้วยกัน (`wishlist.py`) และเหตุการณ์สำคัญ (`milestones.py`) เพื่อไม่ให้ Prompt อังกฤษ/จีนดึงสำนวนภาษาไทยให้แข็ง
  * ไฟล์ที่เกี่ยวข้อง: `herandhim/core/lang.py`, `herandhim/scheduler/proactive.py`, `herandhim/core/memory/milestones.py`, `herandhim/scheduler/wishlist.py`

- [ ] **1.3 ปรับบุคลิกและสำนวนแฟนภาษาไทยธรรมชาติ**
  * สร้างเทมเพลต/ตัวอย่างสำนวนแชทภาษาไทยจริง (พิมพ์สั้นเป็นฟองๆ เว้นวรรค/คำลงท้ายธรรมชาติ ไม่แปลตรงตัวจากภาษาอังกฤษหรือจีน)
  * รองรับการเลือกสรรพนามไทยที่เข้ากับความสัมพันธ์ (เช่น เค้า–เธอ, พี่–หนู, เรา–เธอ ฯลฯ) ในแนว Boyfriend / Girlfriend
  * ไฟล์ที่เกี่ยวข้อง: `herandhim/onboard.py`, `herandhim/templates/soul/SOUL.md`, `herandhim/templates/persona/girlfriend.md`, `herandhim/templates/persona/boyfriend.md`

- [ ] **1.4 อัปเดต Humanize & Emoji Reaction สำหรับภาษาไทย**
  * เพิ่มคีย์เวิร์ดภาษาไทยใน `pick_reaction()` เช่น `555`, `ฮ่าๆ`, `คิดถึง`, `รัก`, `เหนื่อย`, `เศร้า`, `เย้`, `ผ่านแล้ว` เพื่อกดรีแอคชันอีโมจิได้ตรงจังหวะ
  * เพิ่มสำนวนบอกระยะเวลาที่หายไปใน `humanize_gap()` เป็นภาษาไทย (เช่น `"ประมาณ 3 ชั่วโมง"`)
  * ไฟล์ที่เกี่ยวข้อง: `herandhim/core/humanize.py`

- [ ] **1.5 เพิ่มปฏิทินวันหยุดและเทศกาลไทย**
  * เพิ่มชุดข้อมูลวันสำคัญไทย `TH.json` (ปีใหม่, สงกรานต์, ลอยกระทง, วาเลนไทน์, วันแม่, วันพ่อ ฯลฯ) ให้บอททักหรือชวนคุยตามเทศกาลไทยได้จริง
  * ไฟล์ที่เกี่ยวข้อง: `herandhim/core/culture.py` และไฟล์ข้อมูลวันหยุด `TH.json`

- [ ] **1.6 เพิ่ม Safety & Crisis Protocol ภาษาไทย**
  * เพิ่มคีย์เวิร์ดตรวจจับภาวะวิกฤตทางอารมณ์ภาษาไทยใน `herandhim/core/safety.py`
  * เพิ่มเบอร์สายด่วนความช่วยเหลือในไทย (**สายด่วนสุขภาพจิต 1323** และ **สมาคมสะมาริตันส์แห่งประเทศไทย 02-113-6789**) และแปล `first_contact_notice` เป็นภาษาไทย
  * ไฟล์ที่เกี่ยวข้อง: `herandhim/core/safety.py`

---

## Phase 2: เพิ่มช่องทางคุยผ่าน LINE (LINE Messaging API)

เป้าหมาย: ย้าย/เพิ่มช่องทางคุยหลักมาบน LINE ที่คนไทยใช้ทุกวัน รองรับทั้งแชท รูปภาพ เซลฟี่ เสียง และข้อความทักก่อน

- [ ] **2.1 สร้าง LINE Channel Adapter และ Webhook Endpoint**
  * สร้าง `herandhim/channels/line_bot.py` เชื่อมต่อ LINE Messaging API
  * เพิ่ม endpoint `POST /webhook/line` ใน `herandhim/web/app.py` พร้อมตรวจสอบลายเซ็น `X-Line-Signature`
  * ผูก Session ID รูปแบบ `line:{user_id}` เข้ากับ `SessionManager`
  * ไฟล์ที่เกี่ยวข้อง: `herandhim/channels/line_bot.py`, `herandhim/web/app.py`

- [ ] **2.2 รองรับข้อความหลายรูปแบบบน LINE (Text, Image, Voice, Sticker)**
  * **Text:** ส่งข้อความตอบกลับเป็นหลายฟองแบบ humanize โดยใช้ Reply API (และ Push API เมื่อจำเป็น)
  * **Image:** ดาวน์โหลดรูปที่ผู้ใช้ส่งเข้า Vision เพื่อดูและตอบกลับ + ส่งรูป Selfie กลับผ่าน public HTTPS URL
  * **Voice:** รับข้อความเสียงจาก LINE ส่งเข้า STT ถอดความ + ส่งเสียงตอบกลับ (Audio message)
  * **Sticker:** อ่านความหมาย/บริบทเบื้องต้นของสติกเกอร์ที่ส่งมาแล้วตอบกลับให้เข้ากับอารมณ์แชท

- [ ] **2.3 เชื่อม LINE เข้ากับ Proactive Scheduler & Daily Selfie**
  * รองรับการส่งข้อความทักก่อน (Proactive) และรูป Selfie ประจำวันไปยัง LINE user
  * เพิ่มตัวคุมโควต้า **LINE Push Message** เพื่อประหยัดจำนวนข้อความรายเดือน (เหมาะกับแพ็กเกจฟรีของ LINE OA)
  * ไฟล์ที่เกี่ยวข้อง: `herandhim/server.py`, `herandhim/scheduler/proactive.py`, `herandhim/scheduler/selfie_task.py`

- [ ] **2.4 เพิ่มการตั้งค่า LINE ใน Config, Onboarding และ Web Dashboard**
  * เพิ่มการตั้งค่า `Channel Secret`, `Channel Access Token`, `Allowed User IDs` ในระบบ config และหน้าตั้งค่าบนเว็บ
  * เพิ่มคู่มือเชื่อมต่อ HTTPS Webhook สำหรับการรันบนเครื่องตัวเอง (เช่น Cloudflare Tunnel หรือ ngrok)
  * ไฟล์ที่เกี่ยวข้อง: `herandhim/config.py`, `herandhim/web/app.py`, `herandhim/web/static/index.html`

- [ ] **2.5 เขียน Unit Tests สำหรับ LINE Channel**
  * ทดสอบการตรวจ Signature, การ parse webhook events (text/image/voice/sticker), การคุมโควต้า Push Message และการแมป Session ID
  * ไฟล์ที่เกี่ยวข้อง: `tests/test_line_bot.py`

---

## Phase 3: ทำให้คุยสนุกขึ้น & มีเคมีแบบแฟนจริงๆ (Fun & Chemistry)

เป้าหมาย: เพิ่มกิจกรรมร่วมกัน ความจำระยะยาวเชิงอารมณ์ และบทสนทนาที่มีสีสัน ไม่ซ้ำซาก

- [ ] **3.1 เพิ่ม Skill กิจกรรมและ Mini-games สำหรับคู่รัก/เพื่อนคุย**
  * เกมทายคำ / 20 Questions / Would You Rather / ควิซรู้จักกันมากขึ้น
  * ฟีเจอร์ช่วยตัดสินใจประจำวัน (สุ่มเมนูมื้อเย็น / แนะนำหนัง-ซีรีส์ดูด้วยกัน)
  * ไฟล์ที่เกี่ยวข้อง: `herandhim/templates/skills/`

- [ ] **3.2 ต่อยอดระบบความจำสำหรับ "มุกประจำตัว (Inside Jokes)" และฉายา**
  * เก็บเรื่องตลกที่เคยขำด้วยกัน ฉายาที่ตั้งให้กัน หรือเหตุการณ์น่ารักเฉพาะคู่ เพื่อหยิบกลับมาแซวซ้ำในอนาคตอย่างเป็นธรรมชาติ

- [ ] **3.3 เพิ่มคลังชวนคุยสนุกๆ ใน Proactive Enrichments**
  * เพิ่มตัวเลือกหัวข้อชวนคุยใน `herandhim/scheduler/proactive.py` เช่น คำถามชวนเถียงขำๆ (Unpopular opinions / What-if), แชร์เรื่องตลกสั้นๆ หรือชวนเล่นเกมแก้เบื่อ

---

## Phase 4: อยู่เป็นเพื่อนแก้เหงาสำหรับคนอยู่คนเดียว (Solo-Living Presence & Voice)

เป้าหมาย: สร้างความรู้สึก "มีคนอยู่ข้างๆ" ในช่วงเวลาที่คนอยู่คนเดียวมักรู้สึกเหงาที่สุด และคุยด้วยเสียงได้สะดวก

- [ ] **4.1 เพิ่ม Routine ทักทายที่เข้ากับชีวิตคนอยู่คนเดียว**
  * จังหวะทักตอนกลับถึงห้อง/หลังเลิกงาน, ช่วงมื้อเย็น ("กินข้าวหรือยัง"), โหมดนั่งทำงาน/อ่านหนังสือเป็นเพื่อน (Pomodoro Check-in), และ Evening Wind-down ชวนคุยระบายก่อนนอน

- [ ] **4.2 รองรับเสียงพูดภาษาไทยธรรมชาติ (Thai TTS)**
  * อัปเกรด `herandhim/core/tts.py` ให้รองรับ TTS ภาษาไทยที่เป็นธรรมชาติ (เช่น Edge-TTS ฟรี หรือ ElevenLabs / OpenAI / Gemini เสียงไทย) และเลือกเสียงตามภาษาที่ตั้งค่าโดยอัตโนมัติ

- [ ] **4.3 อัปเกรด Web Dashboard สำหรับคุยและรับข้อความทักก่อน**
  * ส่งข้อความ Proactive เข้า Web UI ผ่าน WebSocket พร้อม Browser Notification
  * เพิ่มปุ่มกดพูด-ฟังเสียงตอบกลับบนหน้าเว็บโดยตรง
  * ไฟล์ที่เกี่ยวข้อง: `herandhim/web/app.py`, `herandhim/web/static/index.html`

---

## Phase 5: Rebrand เป็น Komorebi AI & ปรับโครงสร้าง UI (ระยะยาว)

เป้าหมาย: แยกโครงสร้างโค้ดหน้าเว็บให้ดูแลระยะยาวง่ายขึ้น และรีแบรนด์เป็น Komorebi AI อย่างสมบูรณ์

- [ ] **5.1 แยกโครงสร้าง Web UI และปรับธีม Komorebi**
  * แยกโค้ด `herandhim/web/static/index.html` (~2,700 บรรทัด) ออกเป็นโมดูลย่อยที่ดูแลและขยายฟีเจอร์ได้ง่าย
  * ปรับธีม Komorebi ที่อบอุ่นและรองรับการใช้งานบนมือถือ (PWA)

- [ ] **5.2 Rebrand ชื่อโปรเจค เอกสาร และ UI**
  * ปรับชื่อแบรนด์ เอกสาร (`README.md`) และหน้าจอ UI เป็น **Komorebi AI** โดยรักษาการรองรับข้อมูล/Config เดิมของผู้ใช้ (`~/.herandhim/`) ไม่ให้เสียหาย
