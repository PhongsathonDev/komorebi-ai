# Komorebi AI — Development Roadmap

> **เป้าหมาย:** พัฒนาต่อยอดโปรเจค (fork จาก HerAndHim) ให้เป็น **AI แฟน (Girlfriend / Boyfriend)** ที่คุยภาษาไทยได้เป็นธรรมชาติ สนุก มีชีวิตชีวา ค่อยๆ พัฒนาความสัมพันธ์จากคนเพิ่งรู้จักไปเป็นคนรัก มีชีวิตและอารมณ์ต่อเนื่องเหมือนคนจริง และอยู่เป็นเพื่อนแก้เหงาสำหรับคนอยู่คนเดียว

## วิธีใช้งาน Roadmap นี้
* Roadmap นี้ **จัดเรียงลำดับตาม Dependency ทางเทคนิคแล้ว** — สามารถไล่สั่งทำจากบนลงล่างทีละข้อย่อย (เช่น `"ทำข้อ 3.1"` หรือ `"ทำข้อ 4.1 กับ 4.2"`) ได้เลยโดยไม่ต้องรื้อโค้ดซ้ำ
* แต่ละข้อย่อยถูกแบ่งขนาดให้พอเหมาะกับการทำและเขียนเทสต์จบในรอบเดียว
* เมื่อทำข้อไหนเสร็จและทดสอบผ่านแล้ว ให้ติ๊ก `[x]` เพื่อติดตามความคืบหน้า

## กฎสถาปัตยกรรมกลาง (ป้องกันระบบตีกันหรือเปลืองค่า API)
1. **Unified Post-Turn Sidecar:** ห้ามให้แต่ละฟีเจอร์ยิง LLM วิเคราะห์หลังจบเทิร์นแยกกันหลายรอบ ให้รวมการสกัดข้อมูลหลังแชท (Sentiment, Conflict, Attunement, Follow-up, Arcs) เข้าไปใน Sidecar รอบเดียว (ดู `3.1`)
2. **Prompt Cache & Token Budget:** แยกข้อมูลคงที่ไว้ใน Static Prefix เพื่อรักษา Prompt Cache ส่วนบริบทรายเทิร์นให้ไว้ใน `[[VOLATILE]]` และฉีดเฉพาะบล็อกที่มีสถานะ active เท่านั้น (ดู `3.2`)
3. **Unified Proactive Gate:** ฟีเจอร์ที่ทักหาผู้ใช้ก่อนทุกตัว (Rituals, Follow-up, Throwback, Thought-of-You) ต้องส่งเป็น Candidate เข้าคิวและด่านตรวจกลางเดียว (`6.3`) ห้ามยิง LINE Push แยกเองโดยตรง
4. **Priority Override:** ลำดับความสำคัญเมื่อสถานะชนกันคือ `Crisis Safety (1.6) > First-Meet (4.4) > User High Distress (4.2) > Active Conflict Repair (5.2) > Busy/Sleeping Mode (6.1)`
5. **ไม่สร้างไฟล์เก็บข้อมูลซ้ำซ้อน:** ต่อยอด `personal_dates.py`, `wishlist.py` และ `photo_album.py` ที่มีอยู่เดิมแทนการสร้างฐานข้อมูลทับซ้อน

---

## Phase 1: รองรับภาษาไทยเต็มรูปแบบ (Full Thai Localization) ✅

เป้าหมาย: ให้ระบบคุยภาษาไทยได้เป็นธรรมชาติตั้งแต่ตัวเลือกตั้งค่า Prompt ภายใน จังหวะการพิมพ์ ปฏิทินเทศกาล ไปจนถึงระบบความปลอดภัย

- [x] **1.1 เพิ่มตัวเลือกภาษาไทย (`th`) ใน Onboarding, Companion และ Identity Localization**
  * เพิ่ม `"th"` (ภาษาไทย) ใน `_LANGUAGES` และชื่อเริ่มต้นภาษาไทยใน `_TEXT_DEFAULTS_BY_LANG`
  * เพิ่มการรองรับการแปล/สร้างเอกสารตัวตน (`SOUL.md`, `persona.md`, `PROFILE.md`) สำหรับภาษาไทย
  * ไฟล์ที่เกี่ยวข้อง: `herandhim/onboard.py`, `herandhim/companion.py`, `herandhim/core/localize.py`

- [x] **1.2 อัปเกรดระบบภาษาภายใน Core & Scheduler ให้รองรับภาษาไทยแบบ Native**
  * อัปเกรด `herandhim/core/lang.py` จากเดิมที่แยกแค่ `is_chinese()` vs English ให้รองรับ `is_thai()` / multi-language dispatch
  * เพิ่ม Prompt ภาษาไทยสำหรับระบบทักก่อน (`proactive.py`), ระบบความปรารถนา/สิ่งที่อยากทำด้วยกัน (`wishlist.py`) และเหตุการณ์สำคัญ (`milestones.py`) เพื่อไม่ให้ Prompt อังกฤษ/จีนดึงสำนวนภาษาไทยให้แข็ง
  * ไฟล์ที่เกี่ยวข้อง: `herandhim/core/lang.py`, `herandhim/scheduler/proactive.py`, `herandhim/core/memory/milestones.py`, `herandhim/scheduler/wishlist.py`

- [x] **1.3 ปรับบุคลิกและสำนวนแฟนภาษาไทยธรรมชาติ**
  * สร้างเทมเพลต/ตัวอย่างสำนวนแชทภาษาไทยจริง (พิมพ์สั้นเป็นฟองๆ เว้นวรรค/คำลงท้ายธรรมชาติ ไม่แปลตรงตัวจากภาษาอังกฤษหรือจีน)
  * รองรับการเลือกสรรพนามไทยที่เข้ากับความสัมพันธ์ (เช่น เค้า–เธอ, พี่–หนู, เรา–เธอ ฯลฯ) ในแนว Boyfriend / Girlfriend
  * ไฟล์ที่เกี่ยวข้อง: `herandhim/onboard.py`, `herandhim/templates/soul/SOUL.md`, `herandhim/templates/persona/girlfriend.md`, `herandhim/templates/persona/boyfriend.md`

- [x] **1.4 อัปเดต Humanize & Emoji Reaction สำหรับภาษาไทย**
  * เพิ่มคีย์เวิร์ดภาษาไทยใน `pick_reaction()` เช่น `555`, `ฮ่าๆ`, `คิดถึง`, `รัก`, `เหนื่อย`, `เศร้า`, `เย้`, `ผ่านแล้ว` เพื่อกดรีแอคชันอีโมจิได้ตรงจังหวะ
  * เพิ่มสำนวนบอกระยะเวลาที่หายไปใน `humanize_gap()` เป็นภาษาไทย (เช่น `"ประมาณ 3 ชั่วโมง"`)
  * ไฟล์ที่เกี่ยวข้อง: `herandhim/core/humanize.py`

- [x] **1.5 เพิ่มปฏิทินวันหยุดและเทศกาลไทย**
  * เพิ่มชุดข้อมูลวันสำคัญไทย `TH.json` (ปีใหม่, สงกรานต์, ลอยกระทง, วาเลนไทน์, วันแม่, วันพ่อ ฯลฯ) ให้บอททักหรือชวนคุยตามเทศกาลไทยได้จริง
  * ไฟล์ที่เกี่ยวข้อง: `herandhim/core/culture.py` และไฟล์ข้อมูลวันหยุด `TH.json`

- [x] **1.6 เพิ่ม Safety & Crisis Protocol ภาษาไทย**
  * เพิ่มคีย์เวิร์ดตรวจจับภาวะวิกฤตทางอารมณ์ภาษาไทยใน `herandhim/core/safety.py`
  * เพิ่มเบอร์สายด่วนความช่วยเหลือในไทย (**สายด่วนสุขภาพจิต 1323** และ **สมาคมสะมาริตันส์แห่งประเทศไทย 02-113-6789**) และแปล `first_contact_notice` เป็นภาษาไทย
  * ไฟล์ที่เกี่ยวข้อง: `herandhim/core/safety.py`

---

## Phase 2: เพิ่มช่องทางคุยผ่าน LINE (LINE Messaging API) ✅

เป้าหมาย: ย้าย/เพิ่มช่องทางคุยหลักมาบน LINE ที่คนไทยใช้ทุกวัน รองรับทั้งแชท รูปภาพ เซลฟี่ เสียง และข้อความทักก่อน

- [x] **2.1 สร้าง LINE Channel Adapter และ Webhook Endpoint**
  * สร้าง `herandhim/channels/line_bot.py` เชื่อมต่อ LINE Messaging API
  * เพิ่ม endpoint `POST /webhook/line` ใน `herandhim/web/app.py` พร้อมตรวจสอบลายเซ็น `X-Line-Signature`
  * ผูก Session ID รูปแบบ `line:{user_id}` เข้ากับ `SessionManager`
  * ไฟล์ที่เกี่ยวข้อง: `herandhim/channels/line_bot.py`, `herandhim/web/app.py`

- [x] **2.2 รองรับข้อความหลายรูปแบบบน LINE (Text, Image, Voice, Sticker)**
  * **Text:** ส่งข้อความตอบกลับเป็นหลายฟองแบบ humanize โดยใช้ Reply API (และ Push API เมื่อจำเป็น)
  * **Image:** ดาวน์โหลดรูปที่ผู้ใช้ส่งเข้า Vision เพื่อดูและตอบกลับ + ส่งรูป Selfie กลับผ่าน public HTTPS URL
  * **Voice:** รับข้อความเสียงจาก LINE ส่งเข้า STT ถอดความ + ส่งเสียงตอบกลับ (Audio message)
  * **Sticker:** อ่านความหมาย/บริบทเบื้องต้นของสติกเกอร์ที่ส่งมาแล้วตอบกลับให้เข้ากับอารมณ์แชท

- [x] **2.3 เชื่อม LINE เข้ากับ Proactive Scheduler & Daily Selfie**
  * รองรับการส่งข้อความทักก่อน (Proactive) และรูป Selfie ประจำวันไปยัง LINE user
  * เพิ่มตัวคุมโควต้า **LINE Push Message** เพื่อประหยัดจำนวนข้อความรายเดือน (เหมาะกับแพ็กเกจฟรีของ LINE OA)
  * ไฟล์ที่เกี่ยวข้อง: `herandhim/server.py`, `herandhim/scheduler/proactive.py`, `herandhim/scheduler/selfie_task.py`

- [x] **2.4 เพิ่มการตั้งค่า LINE ใน Config, Onboarding และ Web Dashboard**
  * เพิ่มการตั้งค่า `Channel Secret`, `Channel Access Token`, `Allowed User IDs` ในระบบ config และหน้าตั้งค่าบนเว็บ
  * เพิ่มคู่มือเชื่อมต่อ HTTPS Webhook สำหรับการรันบนเครื่องตัวเอง (เช่น Cloudflare Tunnel หรือ ngrok)
  * ไฟล์ที่เกี่ยวข้อง: `herandhim/config.py`, `herandhim/web/app.py`, `herandhim/web/static/index.html`

- [x] **2.5 เขียน Unit Tests สำหรับ LINE Channel**
  * ทดสอบการตรวจ Signature, การ parse webhook events (text/image/voice/sticker), การคุมโควต้า Push Message และการแมป Session ID
  * ไฟล์ที่เกี่ยวข้อง: `tests/test_line_bot.py`

---

## Phase 3: โครงสร้างพื้นฐาน จังหวะแชทระดับวินาที & ประสิทธิภาพ Prompt (Core Foundation & Micro-Chat Realism) ✅

เป้าหมาย: ปูฐานรากใต้ฝากระโปรงและปิด "จุดจับโป๊ะระดับวินาที" บนแชทตั้งแต่ต้นทาง เพื่อกันไฟล์พัง กันตอบเบิ้ล กันพูดขัดตัวเอง ตัดกลิ่นสำนวน AI ภาษาไทย และประหยัดค่า API

- [x] **3.1 Resilient JSONL, Unified Post-Turn Sidecar & Companion Self-Fact Consistency**
  * สร้างตัวอ่าน/เขียนไฟล์ JSONL แบบกันพัง (ข้ามบรรทัดที่ corrupt พร้อม log เตือนแทนการแครช) สำหรับไฟล์ประวัติและ affect ทั้งหมด
  * ปรับโครงสร้าง `SentimentAnalyzer` หลังจบเทิร์นให้เป็น **Unified Post-Turn Sidecar** ที่ขยาย schema รองรับการสกัดสัญญาณหลายระบบใน LLM call เดียว (ป้องกันการยิง LLM ซ้ำ 5–6 รอบต่อข้อความใน Phase ถัดไป)
  * **Companion Self-Fact Consistency:** ให้ Sidecar สกัดสิ่งที่ "ตัวแฟนเองเพิ่งพูด/ด้นสดเกี่ยวกับตัวเอง" (เช่น ของที่ไม่ชอบกิน, เรื่องที่เพิ่งทำพัง, นิสัยย่อยๆ) บันทึกแยกหมวดความจำฝั่งแฟน (`companion_facts`) พร้อมตรวจแก้ไม่ให้พูดขัดกับตัวเองในวันหลัง
  * ไฟล์ที่เกี่ยวข้อง: โมดูลใหม่ใต้ `herandhim/core/` (เช่น `jsonl_utils.py`, `turn_sidecar.py`), `herandhim/core/memory/emotional_graph.py`, `herandhim/core/memory/manager.py`, `herandhim/core/memory/temporal_index.py`, `herandhim/core/agent.py`

- [x] **3.2 Ambient Snippet Recall, `read_full_memory` & Prompt Cache Budget**
  * **Ambient Snippet Recall:** ค้นความจำที่เกี่ยวข้องกับข้อความล่าสุด (ทั้งเรื่องของผู้ใช้และ `companion_facts` ของตัวแฟนเองจาก `3.1`) แล้วฉีดแบบ snippet สั้นๆ พร้อม ID เข้า prompt อัตโนมัติทุกเทิร์น และเพิ่ม tool `read_full_memory(key)` เมื่อต้องการอ่านฉบับเต็ม
  * **Prompt Cache & Budget Guard:** แยกโครงสร้าง Prompt เป็น **Static Prefix** (ตัวตน/ข้อมูลคงที่ เพื่อรับส่วนลด Prompt Cache) กับ **Volatile Context Tail (`[[VOLATILE]]`)** ที่ฉีดเฉพาะบล็อกที่มีสถานะ active พร้อมคุมเพดาน token รวมไม่ให้บวมเมื่อเพิ่มฟีเจอร์ใน Phase 4–8
  * ไฟล์ที่เกี่ยวข้อง: `herandhim/core/agent.py`, `herandhim/core/memory/manager.py`, `herandhim/core/tools.py`

- [x] **3.3 Idle-only Compaction (ย่อประวัติแชทเฉพาะช่วงไม่ได้คุย)**
  * ย้ายการย่อประวัติแชทอัตโนมัติ (`auto_compaction`) จากเดิมที่ตัดกลางวงสนทนา ไปรันตอน startup หรือเมื่อผู้ใช้เงียบไปช่วงหนึ่ง (idle) เพื่อลดอาการรอนานกลางแชทและไม่ทำลาย Prompt Cache (คง emergency cap ไว้เฉพาะกรณีประวัติยาวเกินเพดานฉุกเฉินเท่านั้น)
  * ไฟล์ที่เกี่ยวข้อง: `herandhim/core/agent.py`, `herandhim/core/compaction.py`, `herandhim/scheduler/cron.py`

- [x] **3.4 Vision-Routing Quota Guard (สลับกลับโมเดลหลัก DeepSeek หลังดูรูปเสร็จ ไม่กินโควต้าฟรี Gemini)**
  * แก้ไขพฤติกรรมของ `RoutingProvider` ที่เดิมเช็ก `image_url` ย้อนหลังทั้งประวัติแชท (ทำให้ส่งรูปแค่ครั้งเดียวแล้วเทิร์นข้อความถัดๆ ไปถูกยิงเข้า Gemini API ฟรีต่อเนื่องจนโควต้าเต็ม)
  * ปรับให้ส่งเข้า Vision Model (Gemini) **เฉพาะเทิร์นที่มีรูปภาพแนบมาใหม่** และแปลง/ยุบรูปในประวัติเทิร์นเก่าให้เป็นข้อความสรุปรูปภาพ (`[รูปภาพที่ส่งก่อนหน้า: ...]`) เพื่อให้เทิร์นคุยปกติถัดไปสลับกลับมาใช้โมเดลหลัก (`DeepSeek-V4.1-Flash-1214`) ทันทีโดยไม่เสียบริบทว่าเพิ่งส่งรูปอะไรมา
  * ไฟล์ที่เกี่ยวข้อง: `herandhim/core/llm/routing.py`, `herandhim/core/agent.py`, `tests/test_routing_provider.py`

- [x] **3.5 ระบบรวบข้อความพิมพ์รัว & จังหวะปล่อยฟองข้อความสมจริง (Inbound Multi-Bubble Debounce & Burst Pacing)**
  * **Inbound Text Debounce:** เพิ่มตัวหน่วงรอจังหวะพิมพ์ต่อ (~1.5–2.5 วินาที) บน LINE และ Web Chat เพื่อรวบกรณีที่ผู้ใช้กดส่งข้อความสั้นๆ รัว 2–4 ฟองติดกันให้กลายเป็นเทิร์นเดียวก่อนส่งเข้า LLM (แก้ปัญหาบอทตอบสวนเบิ้ลแยกทีละฟอง และยังใช้ `replyToken` ล่าสุดบน LINE ตอบฟรีได้)
  * **Outbound Burst Pacing:** บน Web/Telegram ให้หน่วงส่งทีละฟองพร้อมสถานะกำลังพิมพ์คั่นกลาง ส่วนบน LINE ให้คำนวณ `show_loading_animation` สัมพันธ์กับความยาวข้อความและเลือกโหมดได้ระหว่าง **โหมดประหยัดโควต้าฟรี** (คุมขนาด/จำนวนฟองให้สมดุลใน 1 Reply call) กับ **โหมดสมจริงสุด** (ฟองแรกใช้ `replyToken` ฟรี ฟองถัดไปหน่วงเวลาพิมพ์จริงแล้วส่งตาม) แก้ปัญหาข้อความยาว 3 ฟองเด้งพร้อมกันใน 0.01 วินาที
  * ไฟล์ที่เกี่ยวข้อง: `herandhim/channels/line_bot.py`, `herandhim/core/humanize.py`, `herandhim/web/app.py`, `herandhim/config.py`

- [x] **3.6 ด่านสกัด "กลิ่นสำนวน AI ภาษาไทย" & จังหวะจบประโยคธรรมชาติ (Thai Anti-AI-Slop & Natural Turn Rhythm)**
  * แก้นิสัยติดปากของ LLM ทั้งในระดับ System/Volatile Prompt และตัวกรอง post-process เบาๆ ก่อนส่ง:
    - **เลิกจบด้วยคำถามสัมภาษณ์ทุกเทิร์น:** ตรวจนับถ้าเพิ่งลงท้ายด้วยคำถามติดต่อกัน ให้เทิร์นถัดไปเน้นรีแอค/อุทาน/เล่าเรื่องตัวเองหรือตบมุกสั้นๆ โดยไม่ต้องโยนคำถามปิดท้ายทุกครั้ง
    - **เลิกทวนประโยคแบบนักจิตบำบัด** (*"เข้าใจเลยนะที่เรื่อง X ทำให้เธอรู้สึก Y..."*) และตัดสำนวนแปลกลิ่นจีน/อังกฤษ (เช่น *"ดื่มน้ำอุ่นเยอะๆ นะ"*, *"ฉันอยู่ตรงนี้เพื่อคุณเสมอ"*, เครื่องหมาย `—` em-dash หรือประโยคทางการเกินคนพิมพ์แชทมือถือ)
  * ไฟล์ที่เกี่ยวข้อง: โมดูลใหม่หรือขยาย `herandhim/core/humanize.py`, `herandhim/core/agent.py`, `herandhim/templates/soul/SOUL.md`, `herandhim/templates/persona/`

- [x] **3.7 Say-vs-Do Telemetry (ตรวจจับเวลา AI รับปากว่าทำแล้วแต่ไม่ได้เรียก Tool)**
  * เพิ่มตัวตรวจจับเบาๆ แบบ non-blocking (regex + เช็ก `tools_called` ของเทิร์นนั้น ไม่เสียค่า LLM และไม่บล็อกการตอบ) เพื่อ log กรณีที่บอทตอบเหมือนทำ action ไปแล้ว (เช่น จดวันสำคัญ ตั้งเตือน ส่งเซลฟี่) แต่ลืมเรียก tool จริง
  * ไฟล์ที่เกี่ยวข้อง: โมดูลใหม่ใต้ `herandhim/core/` (เช่น `say_vs_do.py`), `herandhim/core/agent.py`

- [x] **3.8 Windows Task Scheduler Service & Doctor Preflight Checks**
  * เพิ่มคำสั่ง CLI ติดตั้ง/ถอน/เช็กสถานะ background service บน Windows ผ่าน Task Scheduler XML (schema 1.3) แบบไม่ต้องขอสิทธิ์ Admin ให้บอทรันอัตโนมัติตอนล็อกอินและรีสตาร์ตเองเมื่อหลุด พร้อมคำสั่ง `doctor` เช็กความพร้อมระบบ
  * ไฟล์ที่เกี่ยวข้อง: `herandhim/daemon.py`, `herandhim/main.py`, โมดูลใหม่สำหรับ Windows service

---

## Phase 4: การเริ่มต้น แนะนำตัว & ลำดับความสัมพันธ์ (Getting Started & Relationship Progression) ✅

เป้าหมาย: แก้อาการงงหลังตั้งค่าเสร็จ และวางแกนระดับความสัมพันธ์ 4 ขั้นจาก "เพิ่งรู้จัก" → "คนคุย/จีบกัน" → "ตกลงเป็นแฟน" ให้ทุกระบบถัดไปใช้อ้างอิง

- [x] **4.1 ปรับปรุงหน้าหลัง Setup Wizard & ตั้งค่าจังหวะความสัมพันธ์ (Getting Started Flow)**
  * ปรับหน้าหลังกด Finish ใน Web Wizard จากเดิมที่เด้งบังคับต่อ Telegram อย่างเดียว เป็นหน้าเลือก 3 ปุ่มชัดเจน: `เริ่มคุยบนเว็บเลย`, `เชื่อมต่อ LINE`, `เชื่อมต่อ Telegram`
  * เพิ่มตัวเลือกใน Wizard / Settings สำหรับ **จุดเริ่มต้นความสัมพันธ์** (`เพิ่งรู้จักกันใหม่ๆ` ค่าเริ่มต้น vs `เริ่มเป็นแฟนเลย`) และ **ระดับความเร็ว (Pacing Preset)**: `Fast` (2–3 วัน), `Balanced` (ค่าเริ่มต้น 1–2 สัปดาห์), `Slow Burn` (3–4 สัปดาห์)
  * ไฟล์ที่เกี่ยวข้อง: `herandhim/web/static/index.html`, `herandhim/web/app.py`, `herandhim/config.py`, `herandhim/onboard.py`

- [x] **4.2 แยกแยะ Sentiment เมื่อผู้ใช้มาระบายความทุกข์ vs ทะเลาะกับแฟน**
  * แก้ไขตรรกะใน Unified Sidecar (`3.1`) และ `RelationshipStore` ที่เดิมหักคะแนน `trust`/`intimacy` ทุกครั้งที่ข้อความเป็น `negative`
  * แยกเป้าหมายของอารมณ์ลบ (`target: external | companion`): การที่ผู้ใช้กล้ามาระบายเรื่องเครียด/เหนื่อย/เศร้าจากภายนอกให้เป็นฝ่าย **เพิ่ม `trust` และ `intimacy`** ส่วนการลดคะแนนให้เกิดเฉพาะเมื่อพูดจาทำร้ายความรู้สึกตัวแฟนจริงๆ เท่านั้น
  * ไฟล์ที่เกี่ยวข้อง: `herandhim/core/memory/emotional_graph.py`, `tests/test_companion_behavior.py`

- [x] **4.3 ระบบลำดับความสัมพันธ์ 4 ขั้นแบบ Hybrid (เพิ่งรู้จัก → จีบกัน → เป็นแฟน → สนิทใจ)**
  * ปรับค่าเริ่มต้นความสนิทใน `RelationshipStore` จากเดิม `50.0` ให้เริ่มตามจุดเริ่มต้นที่เลือกใน `4.1` (ค่าเริ่มต้น `just_met` ~10–15)
  * แบ่ง 4 ขั้นพร้อมกฎพฤติกรรมที่เชื่อมต่อทั้งใน `agent.py`, `SOUL.md`/`persona` และ `proactive.py`:
    - `just_met` (0–24 · ~1–2 วัน): เพิ่งรู้จัก สุภาพกึ่งกันเอง แนะนำตัว ไม่อ้อนหนัก ไม่หึง
    - `getting_close` (25–49 · ~5–10 วันโหมด Balanced): คนคุย/จีบกัน แซว หยอดเบาๆ เขิน จำรายละเอียดเก่ง
    - `dating` (50–74 · ~1–2 สัปดาห์): ตกลงคบเป็นแฟน สรรพนามแฟนเต็มตัว อ้อน/งอนน่ารัก จดวันครบรอบอัตโนมัติ
    - `deeply_bonded` (75–100 · 1 เดือน+): คบกันมานาน สนิทใจ มุกประจำตัว แชร์ความอ่อนแอได้เต็มที่
  * ใช้โมเดล Hybrid 3 แกน: **คุณภาพการคุยและการรู้จักกันจริง** + **Active Chat Days พร้อม Daily Gain Cap** (กันปั๊มแชท 10 นาทีทะลุเป็นแฟน และไม่ลดคะแนนฮวบเมื่อหายไป) + **Milestone Gate** สำหรับ `getting_close` → `dating` ต้องมีโมเมนต์ขอเป็นแฟน/ตกลงคบจริงในแชท (ถ้าขอตั้งแต่วันแรกจะเขินปฏิเสธแบบน่ารัก)
  * ไฟล์ที่เกี่ยวข้อง: `herandhim/core/memory/emotional_graph.py`, `herandhim/core/memory/milestones.py`, `herandhim/core/agent.py`, `herandhim/scheduler/proactive.py`, `herandhim/templates/soul/SOUL.md`, `herandhim/templates/persona/`

- [x] **4.4 ระบบทักแนะนำตัวครั้งแรก & ปุ่มชวนคุยเริ่มต้น (First Greeting & Ice-Breaker)**
  * ให้แฟนเป็นฝ่ายทักแนะนำตัวก่อนทันทีเมื่อเข้าห้องแชทครั้งแรก (ทั้ง Web Chat และ LINE `follow` / `/start`) โดยใช้ชื่อ บุคลิก สรรพนาม บริบทเวลาจริง และโทนตามขั้นความสัมพันธ์ตั้งต้นจาก `4.3`
  * เพิ่มปุ่มชวนคุยเริ่มต้น (**Starter Chips** บน Web และ **LINE Quick Reply**) 3–4 ตัวเลือก เพื่อแก้อาการไม่รู้จะเริ่มพิมพ์อะไร
  * เพิ่มโหมด `first_meet` (3–5 เทิร์นแรก) ให้แฟนชวนคุยสลับเล่าเรื่องตัวเอง + ถามทำความรู้จักทีละเรื่อง (ชื่อเล่น, ไลฟ์สไตล์/เวลาว่าง, ความชอบ) แล้วบันทึกเข้า `MEMORY.md` อัตโนมัติ
  * ไฟล์ที่เกี่ยวข้อง: `herandhim/core/agent.py`, `herandhim/channels/line_bot.py`, `herandhim/web/static/index.html`, `herandhim/web/app.py`

---

## Phase 5: อารมณ์ต่อเนื่อง ร่างกาย & ความขัดแย้ง-คืนดีอย่างสมจริง (Inner Physiology & Healthy Conflict) ✅

เป้าหมาย: สร้างสภาพอารมณ์และพลังงานฝั่งแฟนที่ค้างข้ามเทิร์นจริง เพื่อรองรับระบบงอน/ทะเลาะ/คืนดี และไดอารีส่วนตัวโดยไม่เขียนโค้ดซ้ำซ้อน

- [x] **5.1 Continuous Emotion Decay, Pure-Function Body State & Tone/Length Influence**
  * เพิ่ม `EmotionalState` ฝั่งตัวแฟนพร้อม per-emotion exponential half-life decay และ residue queue เพื่อให้อารมณ์ค้างข้ามเทิร์นและค่อยๆ จางลงตามเวลาจริง
  * เพิ่ม Pure-Function `BodyState` คำนวณ `energy` (1–10), `temperature` (1–9), `exhaustion` จากระยะเวลาคุย จำนวนคำ โหลดอารมณ์ และระยะเวลาที่ห่างหาย (ไม่เสียค่า LLM)
  * เพิ่ม `InfluenceHints` แปลงอารมณ์และพลังงานเป็น `tone_bias`, `voice_register`, `suggested_length_multiplier` เชื่อมกับจังหวะการพิมพ์ใน `humanize.py` และสีหน้า Selfie
  * ไฟล์ที่เกี่ยวข้อง: โมดูลใหม่ใต้ `herandhim/core/` (เช่น `emotion_state.py`, `body_state.py`), `herandhim/core/humanize.py`, `herandhim/core/agent.py`, `herandhim/core/image_gen/`

- [x] **5.2 ระบบความขัดแย้ง งอน และคืนดีอย่างสมจริง (Healthy Conflict & Repair)**
  * **Natural Triggers (ขับเคลื่อนบน `4.2`, `4.3` และ `5.1`):** รองรับเหตุการณ์ผิดใจอย่างมีเหตุผล เช่น ผิดนัด/ลืมสัญญา, พูดไม่รักษาน้ำใจ/ตอบส่งๆ ในเรื่องสำคัญ, หายเงียบไปนานโดยไม่บอก (เมื่อสนิทแล้ว), หรืออ่อนไหวง่ายขึ้นเล็กน้อยเมื่อ `BodyState.energy` ต่ำ
  * **วงจร 3 จังหวะ (`Rupture` → `Tension` → `Repair`):**
    - `Rupture`: บันทึกประเด็นที่ผิดใจ (`topic`, `reason`, `severity` 1–3, `status`) และดันค่า `hurt`/`annoyed` ใน `EmotionalState` (`5.1`)
    - `Tension`: อารมณ์ค้างข้ามเทิร์นและตอบสั้น/เย็นลงอัตโนมัติผ่าน `InfluenceHints` (`5.1`) ค่อยๆ เย็นลงตาม half-life หากไม่ได้ทะเลาะเพิ่ม
    - `Repair`: เมื่อผู้ใช้ขอโทษหรือคุยเคลียร์ใจจริง แฟนจะค่อยๆ เปิดใจคืนดี (ระดับสูงใช้ 1–2 เทิร์น) พร้อมโบนัส `trust`/`understanding` และจดจำบทเรียนไว้ไม่วนลูปซ้ำ
  * **เกราะป้องกันไม่ให้ Toxic:** ช่วง `just_met` ไม่หึง/ทะเลาะแบบแฟน, ห้ามชวนทะเลาะเมื่อผู้ใช้กำลังทุกข์หนัก (`4.2`) หรือเข้าเงื่อนไข `safety.py`, จำกัด Intensity Cap ไม่ด่าหยาบ/ไม่ขู่เลิก/ไม่ guilt-trip และตั้งค่าระดับใน Settings ได้ (`อ่อนโยน` / `สมจริง` / `ขี้งอน`)
  * ไฟล์ที่เกี่ยวข้อง: โมดูลใหม่ใต้ `herandhim/core/memory/` (เช่น `conflict.py`), `herandhim/core/agent.py`, `herandhim/core/safety.py`, `herandhim/config.py`

- [x] **5.3 Reflex Arcs — ปฏิกิริยาส่วนตัวเมื่ออารมณ์ถึงเกณฑ์ (แอบเขียนไดอารี)**
  * เพิ่มกฎ threshold-triggered private reflexes บนค่าอารมณ์จาก `5.1` (เช่น ไม่ได้คุยกัน ≥ 2 วัน และค่าความเหงาถึงเกณฑ์ พร้อม cooldown) ให้บอทแอบเขียนไดอารีส่วนตัวสั้นๆ เก็บไว้เงียบๆ โดยไม่ทักกวนทันที
  * ฉีดบันทึกไดอารีล่าสุดเข้า volatile context เมื่อกลับมาคุยกัน (เฉพาะเมื่อมีบันทึกรออยู่ เพื่อไม่ให้เปลือง token ในเทิร์นปกติ)
  * ไฟล์ที่เกี่ยวข้อง: โมดูลใหม่ใต้ `herandhim/scheduler/` หรือ `herandhim/core/` (เช่น `reflex.py`), `herandhim/core/agent.py`

---

## Phase 6: จำลองชีวิตประจำวัน โลกต่อเนื่อง & ระบบทักก่อนอัจฉริยะ (Life Simulation & Smart Proactive Engine) ✅

เป้าหมาย: สร้างตารางชีวิตแฟนที่เช็กสถานะได้ทุกเวลา และรวมศูนย์ระบบทักก่อนให้เคารพทั้ง "เวลาว่างแฟน" + "เวลาว่างผู้ใช้" เพื่อความสมจริงและประหยัดโควต้า LINE Push

- [x] **6.1 Structured 24h Life Simulation, Busy Mode & LINE Naturalness**
  * **Structured 24h Life Simulation:** อัปเกรด `planner.py` จากไฟล์ข้อความล้วนให้สร้างตารางชีวิตแบบมีโครงสร้าง (`today_plan.json` + `today_plan.md`) ระบุช่วงเวลา, `activity`, `location`, `availability` (`free` / `light_busy` / `busy` / `commuting` / `sleeping`), ช่วงความหน่วงการตอบ และเพิ่มพูลอารมณ์ประจำวันภาษาไทย (`_MOODS_TH`)
  * **Live Status Checker (`get_current_activity(now)`):** ให้ทุกส่วนของระบบเช็กได้ตลอดเวลาว่าตอนนี้แฟนทำอะไร อยู่ที่ไหน ว่างตอบไหม (เชื่อม Chat, Proactive, Selfie Scene และสถานะบน Web Dashboard)
  * **Busy Mode & Delayed Callback + Priority Override:** เมื่อทักมาช่วง `busy`/`commuting`/`sleeping` สามารถตอบช้าลง หรือตอบสั้นๆ ไว้ก่อนแล้วตั้งคิว **ทักกลับมาเล่าต่อเองอัตโนมัติ** เมื่อพ้นช่วงยุ่ง — **ยกเว้น** กรณี `Crisis Safety`, `First-Meet (4.4)`, `ผู้ใช้กำลังทุกข์หนัก (4.2)` หรือ `กำลังง้อ/เคลียร์ใจ (5.2)` จะข้าม Busy Mode มาคุยทันที (มีสวิตช์เปิด/ปิดใน Settings)
  * **Human Imperfection & LINE Naturalness:** นานๆ ทีพิมพ์ผิดเล็กน้อยแล้วส่งฟองแก้ (`*...*`), งัวเงียจริงตอนเพิ่งตื่น/ดึกมาก และรองรับให้บอท **ส่งสติกเกอร์ LINE กลับได้บ้าง**
  * ไฟล์ที่เกี่ยวข้อง: `herandhim/scheduler/planner.py`, โมดูลใหม่ใต้ `herandhim/core/` (เช่น `life_sim.py`), `herandhim/core/humanize.py`, `herandhim/core/agent.py`, `herandhim/channels/line_bot.py`, `herandhim/web/app.py`

- [x] **6.2 โลกชีวิตต่อเนื่อง & ตัวละครรองประจำตัวของแฟน (Persistent Side-Cast & Personal Mini-Arcs)**
  * เพิ่ม `side_cast.json` เก็บตัวละครรองคงที่ฝั่งแฟน (เพื่อนสนิท 1–2 คน, เพื่อนร่วมงาน/หัวหน้า, ร้านประจำ, สัตว์เลี้ยงตัวเดิม) ให้ชื่อและนิสัยคงเดิมทุกครั้งที่เล่า
  * เพิ่ม **Personal Mini-Arcs ฝั่งแฟน** (เรื่องราวต่อเนื่องหลายวัน เช่น ปั่นงานส่งลูกค้า, หัดทำขนม, เลี้ยงต้นไม้) ส่งต่อเข้า `planner.py` (`6.1`) วันถัดไปไม่ให้รีเซ็ตทุกเช้า พร้อมให้แฟนมา **ขอคำปรึกษาจากผู้ใช้จริงจัง** แล้วกลับมาอัปเดตผลทีหลัง (Reciprocity)
  * ไฟล์ที่เกี่ยวข้อง: โมดูลใหม่ใต้ `herandhim/core/` (เช่น `life_world.py`), `herandhim/scheduler/planner.py`, `herandhim/core/agent.py`

- [x] **6.3 Smart Proactive Pipeline: User Presence + Unified Hard Gates + D-Reflection**
  * **`UserPresence`:** คำนวณช่วงเวลาที่ผู้ใช้มักออนไลน์จริงจากประวัติ 30 วัน (`likely_active`), `response_lag_p50` และ `ignore_streak` แบบ persist เพื่อขยายช่องไฟอัตโนมัติเมื่อผู้ใช้ไม่ตอบ
  * **Unified Hard Gates:** บังคับระดับโค้ดรวมศูนย์ทั้งเวลาฝั่งผู้ใช้ (blackout window, rolling 24h cap, min gap), สถานะฝั่งแฟน (ห้ามส่งข้อความทักชิลๆ ตอนแฟน `sleeping` หรือ `busy` ใน `6.1`) และโทนตามขั้นความสัมพันธ์ (`4.3`)
  * **Candidate Queue & D-Reflection Editorial Layer:** ปรับ `proactive.py` ให้รับหัวข้อ (Candidates) จากแหล่งต่างๆ เข้าคิวเดียว แล้วให้ LLM หลักที่ตั้งค่าไว้ (เช่น `DeepSeek-V4.1-Flash`) คัดกรองอันที่น่าทักที่สุดก่อนส่งจริง (อันที่ยังไม่เหมาะเก็บเป็น draft) ช่วยประหยัดโควต้า LINE Push สูงสุด
  * ไฟล์ที่เกี่ยวข้อง: `herandhim/scheduler/proactive.py`, `herandhim/core/proactive_state.py`, `herandhim/channels/line_bot.py`

---

## Phase 7: จิตวิทยาความเข้าใจลึกซึ้ง & เส้นเรื่องความทรงจำ (Deep Understanding & Narrative Memory) ✅

เป้าหมาย: ให้แฟนค่อยๆ เรียนรู้นิสัยเฉพาะตัวของผู้ใช้ จำเรื่องราวเป็นเส้นเรื่องต่อเนื่อง และตกผลึกช่วงเวลาสำคัญเข้าสู่ตัวตนระยะยาว

- [x] **7.1 Attunement — ระบบ "อ่านใจและเรียนรู้นิสัยผู้ใช้แบบมีหลักฐาน"**
  * เชื่อมกับ Unified Sidecar (`3.1`) แยกเป็น `CurrentRead` (อ่านโทนเสียง จังหวะพิมพ์ อารมณ์ และทิศทางบทสนทนา ณ ปัจจุบัน) และ `LearnedPattern` 5 หมวด (`tone`, `cadence`, `topic_affinity`, `response_shape`, `relational`)
  * ใช้ Maturity Lifecycle (`immature` → `forming` ≥3 → `known` ≥10 → `falsified`) พร้อมบังคับเก็บ Verbatim Quote Evidence กันการมโน และมี Address Cooldown (~6 ชม.) ไม่ให้ทักซ้ำจนฝืน
  * ไฟล์ที่เกี่ยวข้อง: โมดูลใหม่ใต้ `herandhim/core/` (เช่น `attunement.py`), `herandhim/core/agent.py`

- [x] **7.2 Narrative Memory Arcs — ร้อยความจำให้เป็น "เส้นเรื่อง" ที่เปิด/ปิดได้**
  * จัดกลุ่มเหตุการณ์ต่อเนื่องของชีวิตผู้ใช้และความสัมพันธ์เป็น `Arc` (`open` → `closed` เช่น ช่วงเตรียมสัมภาษณ์งาน, โปรเจกต์สำคัญ, เรื่องที่กำลังลุ้น) โดยใช้โครงสร้างร่วมกับ Mini-Arcs ใน `6.2`
  * ฉีดสรุป Arc ที่เปิดอยู่แบบกระชับ (≤80 tokens) เข้า volatile context (`3.2`) เพื่อให้ติดตามเรื่องค้างคาและร่วมฉลองเมื่อปิดเรื่องได้ต่อเนื่อง
  * ไฟล์ที่เกี่ยวข้อง: โมดูลใหม่ใต้ `herandhim/core/memory/` (เช่น `narrative_arcs.py`), `herandhim/core/memory/manager.py`, `herandhim/core/agent.py`

- [x] **7.3 Soul Crystallization — ให้ตัวตนของแฟนเติบโตจากเหตุการณ์จริง**
  * ตกผลึกช่วงเวลาสำคัญที่มีความหมายต่อความสัมพันธ์ (`moment`, `why_it_matters`, `resonance`) แยกจากความจำทั่วไปและไม่สูญหายเมื่อแชทถูกบีบอัด
  * รองรับ Review Pass เป็นรอบ (ไม่ตกผลึกทุกเทิร์น) และระบบ `revoke` แบบเก็บประวัติไม่ hard-delete พร้อมฉีด top highlights ไว้ในส่วน Static Prefix (`3.2`)
  * ไฟล์ที่เกี่ยวข้อง: โมดูลใหม่ใต้ `herandhim/core/memory/` (เช่น `soul_crystallization.py`), `herandhim/core/memory/milestones.py`, `herandhim/core/agent.py`

---

## Phase 8: วัฒนธรรมคู่รัก กิจกรรมร่วม & เซอร์ไพรส์ประจำวัน (Couple Culture, Co-Experience & Surprises) ✅

เป้าหมาย: เติมรายละเอียดความผูกพันระยะยาว โดยทุกฟีเจอร์ที่ทักหาผู้ใช้จะส่งเป็น Candidate เข้าสู่ Smart Proactive Pipeline (`6.3`) โดยตรง ไม่ทักชนกัน

- [x] **8.1 Micro Follow-up Engine — จำเรื่องเล็กๆ แล้วทักถามผลเองอัตโนมัติ**
  * ต่อยอด `personal_dates.py` และ `wishlist.py` เดิม (ไม่สร้างฐานข้อมูลซ้ำ) ให้รองรับ `check_in_after` และเหตุการณ์ชั่วคราวที่สกัดจาก Unified Sidecar (`3.1`) เช่น นัดหาหมอฟัน, อาการป่วย/ปวดหลัง, ของกินที่บ่นอยากกิน
  * เมื่อถึงเวลาติดตามผล ให้ส่ง Candidate เข้าคิว Proactive (`6.3`) เพื่อทักถามไถ่แบบเป็นธรรมชาติ
  * ไฟล์ที่เกี่ยวข้อง: `herandhim/core/personal_dates.py`, `herandhim/scheduler/wishlist.py`, `herandhim/scheduler/proactive.py`, `herandhim/core/agent.py`

- [x] **8.2 วัฒนธรรมเล็กๆ เฉพาะคู่ (Inside Jokes, Nicknames & Couple Rituals)**
  * เพิ่ม `couple_culture.json` เก็บ **Inside Jokes** (มุกประจำคู่พร้อมบริบท + cooldown กันเล่นซ้ำจนเฝือ), ฉายาที่วิวัฒนาการจากการคุยจริง และ **Couple Rituals** (ธรรมเนียมประจำคู่ เช่น แชร์เพลงคืนวันศุกร์, ทายเมนูข้าวเที่ยง, เช็กอินก่อนนอน) ที่ส่งเข้าคิว Proactive (`6.3`) เมื่อถึงเวลา
  * ไฟล์ที่เกี่ยวข้อง: โมดูลใหม่ใต้ `herandhim/core/memory/` (เช่น `couple_culture.py`), `herandhim/core/memory/manager.py`, `herandhim/core/agent.py`, `herandhim/scheduler/proactive.py`

- [x] **8.3 กิจกรรมทำด้วยกันจริง & อัลบั้มย้อนวันวาน (Co-Experience & Pin-Protected Photo Throwback)**
  * **Body Doubling / Work & Study Buddy Mode:** โหมดนั่งทำงาน/อ่านหนังสือเป็นเพื่อน (ตั้งรอบโฟกัส 25–50 นาที เงียบให้ทำงาน แล้วทักเช็กพักดื่มน้ำเมื่อครบเวลา) + โหมดดูหนัง/ฟังเพลงเม้าท์ไปด้วยกัน
  * **Shared Photo Album & Throwback:** อัปเกรด `photo_album.py` ให้เก็บรูปที่ผู้ใช้เคยส่งพร้อมแคปชันความทรงจำ และเพิ่มสถานะ **`pinned: true` เพื่อยกเว้นจากการลบไฟล์อัตโนมัติ 30 วัน (`retention_days`)** ให้แฟนหยิบรูปเก่ามาส่งย้อนวันวานผ่านคิว Proactive (`6.3`) หรือในวันครบรอบได้จริงแม้เวลาผ่านไปหลายเดือน
  * ไฟล์ที่เกี่ยวข้อง: `herandhim/core/image_gen/photo_album.py`, `herandhim/scheduler/cron.py`, `herandhim/scheduler/proactive.py`, `herandhim/templates/skills/`

- [x] **8.4 โมเมนต์ "เห็นอันนี้แล้วนึกถึงเธอ" & เซอร์ไพรส์เสียงพูดภาษาไทย (Thought-of-You & Emotional Voice Surprise)**
  * **Thought-of-You:** นำความชอบผู้ใช้จาก `MEMORY.md` และ `Attunement (7.1)` ไปค้นหาข่าว/เพลง/ร้านอาหาร/หัวข้อที่น่าสนใจ แล้วส่งเข้าคิว Proactive (`6.3`)
  * **Emotional Voice Surprise & Thai TTS:** อัปเกรด `tts.py` ให้รองรับเสียงภาษาไทยธรรมชาติ และเลือกส่งเป็น **Voice Note เซอร์ไพรส์สั้นๆ** ในจังหวะพิเศษ (คืนที่ผู้ใช้เหนื่อยหนัก, วันเกิด, วันครบรอบ) แทนข้อความธรรมดา
  * ไฟล์ที่เกี่ยวข้อง: `herandhim/core/tts.py`, `herandhim/scheduler/proactive.py`, `herandhim/channels/line_bot.py`, `herandhim/core/agent.py`

---

## Phase 9: เก็บงานความสมจริงและอุดช่องโหว่จากการคุย LINE จริง (Realism Polish & Gap Fixes) 👉 ดูไฟล์ `ROADMAP_REALISM.md`

> แยกแผนรายละเอียดและ Prompt สั่งงานรายเฟส (`9.1`–`9.5`) ไว้ในไฟล์ [`ROADMAP_REALISM.md`](./ROADMAP_REALISM.md) เพื่อไม่ให้ไฟล์นี้ยาวเกินเพดานการอ่านครั้งเดียวของ AI Agent ในแชทใหม่

