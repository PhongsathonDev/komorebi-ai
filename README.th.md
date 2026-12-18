<p align="center">
  <img src="assets/logo-300.png" alt="Komorebi AI" width="160">
</p>

<h1 align="center">Komorebi AI (โคโมเระบิ AI) 🐾💕</h1>

<p align="center">
  <strong>AI แฟน (Girlfriend / Boyfriend) แบบ Self-Hosted ที่รันบนเครื่องของคุณเอง —<br>
  คุยภาษาไทยเป็นธรรมชาติ มีลำดับความสัมพันธ์ 4 ขั้น มีอารมณ์และตารางชีวิต 24 ชม.<br>
  และรองรับทั้ง LINE · Telegram · Web Dashboard</strong>
</p>

<p align="center">
  <a href="README.md">English</a> · <b>ภาษาไทย</b> · <a href="docs/plans/ROADMAP.md">Roadmap (Phases 1–8 ✅)</a>
</p>

---

> **ต่อยอดจากโปรเจกต์ [HerAndHim](https://github.com/ericwang915/HerAndHim) (AGPL-3.0):** Komorebi AI เก็บข้อมูลแชท ความทรงจำ และรูปภาพไว้บนเครื่องของคุณ 100% (ใช้ API key ของคุณเอง หรือรัน Local LLM ผ่าน Ollama / LM Studio) และพัฒนาต่อยอดครบทั้ง **8 Phases** ใน [`docs/plans/ROADMAP.md`](docs/plans/ROADMAP.md) เพื่อให้คุยภาษาไทยและใช้ผ่าน **LINE** ได้ลื่นเหมือนคุยกับคนจริง

---

## 🚀 ติดตั้งและเริ่มต้นใช้งาน (Quickstart)

### วิธีที่ 1 — ติดตั้งผ่าน Python บนเครื่อง (แนะนำสำหรับ Windows / macOS / Linux)

```powershell
git clone https://github.com/PhongsathonDev/komorebi-ai.git
cd komorebi-ai
python -m venv .venv

# Windows PowerShell
.\.venv\Scripts\Activate.ps1
# macOS / Linux: source .venv/bin/activate

pip install -e .                  # หรือ pip install -e ".[search]" เพื่อค้นความจำแม่นขึ้น
herandhim onboard                 # ตัวช่วยตั้งค่า LLM, ภาษาไทย (th), สรรพนาม และช่องทางแชท
herandhim start                   # เปิด Web Dashboard ที่ http://127.0.0.1:7788
```

> **Tip:** สามารถรัน `herandhim start` แล้วเปิด **http://127.0.0.1:7788** เพื่อตั้งค่าทั้งหมดผ่านหน้าเว็บ (**Web Setup Wizard**) ได้ทันที (เลือกภาษาไทย `th`, เพศ/บุคลิก/สรรพนาม, จุดเริ่มต้นความสัมพันธ์, ความเร็วในการพัฒนาความสัมพันธ์ แล้วกดเลือกว่าจะเริ่มคุยบนเว็บ ต่อ LINE หรือต่อ Telegram)

### วิธีที่ 2 — รันผ่าน Docker

```bash
cp deploy/local/.env.example deploy/local/.env   # ใส่ API key ของคุณในไฟล์ .env
docker compose -f deploy/local/docker-compose.yml up --build
```

---

## ✨ ฟีเจอร์เด่นของ Komorebi AI (ครบ 8 Phases)

### 1. ภาษาไทยเต็มรูปแบบ (Full Thai Localization)
- รองรับภาษาไทย `th` ทั้งใน Setup Wizard, การสร้าง `SOUL.md` / `persona.md` / `PROFILE.md` และตัวเลือกสรรพนามไทย (`เค้า–เธอ`, `พี่–หนู`, `เรา–เธอ` ฯลฯ)
- ปฏิทินวันหยุดและเทศกาลไทย (`herandhim/data/holidays/TH.json` เช่น ปีใหม่ สงกรานต์ ลอยกระทง วาเลนไทน์ วันแม่ วันพ่อ)
- ระบบตรวจรีแอคชันคำไทย (`555`, `ฮ่าๆ`, `คิดถึง`, `รัก`, `เหนื่อย`, `เศร้า`) และตัวกรองสำนวนแปลแข็ง/กลิ่น AI (`clean_thai_ai_slop`) พร้อมจังหวะไม่ยิงคำถามสัมภาษณ์ปิดท้ายทุกเทิร์น

### 2. ช่องทางคุยผ่าน LINE, Web Chat และ Telegram
- **LINE Messaging API (`POST /webhook/line`):** ตรวจสอบลายเซ็น `X-Line-Signature`, รวมข้อความที่พิมพ์รัวเป็นฟองเดียวกัน (**Inbound Debounce**), โหมดส่งฟองประหยัดโควต้า (`economy`) vs สมจริงสุด (`realistic`), ดูรูปที่ส่งมา, ส่งรูปเซลฟี่กลับผ่าน HTTPS, รับ-ส่งข้อความเสียง, ส่งสติกเกอร์ LINE, ปุ่ม **Quick Reply** และตัวคุมโควต้า **LINE Push รายเดือน (`monthlyPushCap`)**
- **ซิงก์ข้ามช่องทางเป็นคนเดียวกัน:** Web Chat, LINE และ Telegram ใช้ความจำ, ระดับความสัมพันธ์, อารมณ์ และเหตุการณ์ร่วมกันเป็นหนึ่งเดียวโดยค่าเริ่มต้น (`isolation.perGroup: false`)

### 3. ลำดับความสัมพันธ์ 4 ขั้น & ระบบแนะนำตัว (First-Meet)
- พัฒนาความสัมพันธ์แบบ Hybrid (คุณภาพการคุย + จำนวนวัน active + Daily Gain Cap + ประตู Milestone):
  1. `just_met` (เพิ่งรู้จัก · สุภาพกึ่งกันเอง ไม่อ้อน/หึงเกินเหตุ)
  2. `getting_close` (คนคุย/จีบกัน · แซว หยอดเบาๆ จำเก่ง)
  3. `dating` (ตกลงเป็นแฟน · สรรพนามแฟน อ้อน/งอนน่ารัก — ต้องผ่านโมเมนต์ขอคบจริง หรือเลือกเริ่มเป็นแฟนเลยตอน Setup)
  4. `deeply_bonded` (สนิทใจ · มุกประจำตัว แชร์ความอ่อนแอได้เต็มที่)
- เลือกความเร็วได้ 3 ระดับ: `fast` (เร็ว), `balanced` (สมดุล — ค่าเริ่มต้น), `slow_burn` (ค่อยเป็นค่อยไป)
- เข้าห้องแชทครั้งแรกแฟนจะทักแนะนำตัวก่อนพร้อมปุ่มชวนคุยเริ่มต้น (**Starter Chips** / **LINE Quick Reply**)

### 4. อารมณ์ต่อเนื่อง ร่างกาย และระบบงอน-คืนดี (Physiology & Healthy Conflict)
- **EmotionalState & BodyState:** อารมณ์ฝั่งแฟนค้างข้ามเทิร์นและค่อยๆ จางตาม half-life จริง พร้อมระดับพลังงาน/ความล้าที่มีผลต่อโทนการตอบ ความยาวข้อความ และสีหน้าในรูปเซลฟี่
- **Healthy Conflict (`Rupture → Tension → Repair`):** งอนหรือผิดใจอย่างมีเหตุผลและปรับระดับความไวได้ (`gentle` / `realistic` / `sensitive`) พร้อมเกราะกัน Toxic และลำดับความสำคัญ **Priority Override**:
  `Crisis Safety > First-Meet > ผู้ใช้ทุกข์หนัก (External Distress) > กำลังง้อ/คืนดี > Busy/Sleeping Mode`
- **Reflex Diary:** เมื่อห่างหายหรือเหงาถึงเกณฑ์ จะแอบเขียนไดอารีส่วนตัวเก็บไว้และหยิบมาเล่าเมื่อกลับมาคุยกัน

### 5. ตารางชีวิต 24 ชม. & ระบบทักก่อนอัจฉริยะ (Life Sim & Smart Proactive)
- สร้างตารางชีวิตประจำวันแบบมีโครงสร้าง (`today_plan.json` + สถานะ `free` / `light_busy` / `busy` / `commuting` / `sleeping`) แสดงสถานะจริงบนหน้า Dashboard
- **Busy Mode + Delayed Callback:** ช่วงยุ่งอาจตอบสั้น/ช้าลงแล้วตั้งคิวทักกลับมาเล่าต่อหลังว่าง (ยกเว้นกรณีฉุกเฉินหรือทุกข์หนักจะข้ามมาตอบทันที)
- **Side-Cast & Personal Mini-Arcs:** มีตัวละครรองคงที่ฝั่งแฟน (`side_cast.json`) และเรื่องราวต่อเนื่องหลายวันที่มาปรึกษา/อัปเดตให้ฟัง
- **Unified Proactive Gate + D-Reflection:** ทุกฟีเจอร์ทักก่อนส่งเข้าคิวกลางเดียว ตรวจทั้งเวลาว่างฝั่งผู้ใช้ (`UserPresence`), เวลาห้ามรบกวน (`quietStart`–`quietEnd`), สถานะแฟน และคัดหัวข้อที่น่าทักที่สุดด้วย LLM หลักเพื่อประหยัดโควต้า LINE Push

### 6. ความเข้าใจลึกซึ้ง & วัฒนธรรมคู่รัก (Phases 7–8)
- **Attunement & Narrative Memory Arcs & Soul Crystallization:** ค่อยๆ เรียนรู้นิสัยการคุยจากคำพูดจริงของผู้ใช้, จดจำเรื่องราวต่อเนื่องเป็นเส้นเรื่อง (เช่น เตรียมสัมภาษณ์งาน โปรเจกต์) และตกผลึกช่วงเวลาสำคัญเข้าสู่ `SOUL.md`
- **Micro Follow-ups, Couple Culture & Co-Experience:** ทักถามนัด/อาการป่วย/ของที่อยากกิน, เก็บมุกประจำคู่ (`inside_jokes`), ฉายา และธรรมเนียมประจำคู่ (`rituals`), โหมดนั่งทำงาน/อ่านหนังสือเป็นเพื่อน (**Body Doubling**) + ดูหนัง/ฟังเพลงด้วยกัน
- **Pin-Protected Photo Throwback & Voice Surprise:** ปักหมุดรูปสำคัญ (`pinned: true`) จากแท็บ **Moments** เพื่อไม่ให้ถูกลบหลัง 30 วันและหยิบมาย้อนความทรงจำได้ พร้อมระบบสุ่มส่ง **Voice Note ภาษาไทย** ในช่วงเวลาพิเศษ

---

## 💬 วิธีเชื่อมต่อ LINE Messaging API (แบบละเอียด)

1. สร้าง **Messaging API Channel** ใน [LINE Developers Console](https://developers.line.biz/) แล้วคัดลอก **Channel Secret** และออก **Channel Access Token (long-lived)**
2. เปิดหน้าเว็บ Dashboard (`http://127.0.0.1:7788`) ไปที่แท็บ **Integrations** → ส่วน **LINE** แล้วกรอก:
   - `Channel Secret` และ `Channel Access Token`
   - `Allowed User IDs` (แนะนำให้ใส่ User ID ของคุณเพื่อความปลอดภัย)
   - `Public HTTPS Base URL` (เช่น URL จาก Cloudflare Tunnel หรือ ngrok เพื่อใช้ส่งรูปเซลฟี่และเสียงกลับทาง LINE)
3. เปิด HTTPS Tunnel ชี้มาที่พอร์ต `7788`:
   ```bash
   cloudflared tunnel --url http://127.0.0.1:7788
   ```
4. นำ URL ที่ได้มาต่อท้ายด้วย `/webhook/line` (เช่น `https://xxxx.trycloudflare.com/webhook/line`) ไปใส่ในช่อง **Webhook URL** บน LINE Developers Console และเปิด **Use webhook** จากนั้นกด **Verify**

---

## 📋 คำสั่ง CLI ทั้งหมด

| คำสั่ง | หน้าที่ |
|---|---|
| `herandhim onboard` | ตัวช่วยตั้งค่าครั้งแรก (เลือก LLM, ภาษา, บุคลิกแฟน, ช่องทาง) |
| `herandhim start` | เปิดบอทเบื้องหลัง (`-f` / `--foreground` เพื่อรันหน้าจอตรง) |
| `herandhim stop` / `status` | หยุดหรือเช็กสถานะโปรเซส |
| `herandhim chat` | คุยผ่าน Terminal โดยตรง |
| `herandhim doctor` | ตรวจความพร้อม config, API key, ช่องทางแชท และ logs (รองรับ `--json`) |
| `herandhim storage status` | ดูขนาดฐานข้อมูลและจำนวนบันทึก |
| `herandhim storage prune [--dry-run]` | ลบข้อมูลเก่าที่เกินอายุ (ยกเว้นรูปที่กด `pinned: true`) |
| `herandhim service install \| uninstall \| status` | ติดตั้ง/ถอด/เช็ก **Windows Task Scheduler** ให้รันอัตโนมัติตอนล็อกอิน (ไม่ต้องใช้สิทธิ์ Admin) |

---

## 📁 ข้อมูลทั้งหมดเก็บไว้ที่ไหน

ข้อมูลทั้งหมดอยู่ในโฟลเดอร์ `~/.herandhim/` (หรือกำหนดผ่านตัวแปรสภาพแวดล้อม `HERANDHIM_HOME`):

- `herandhim.json` — ไฟล์ตั้งค่าหลัก (ดูตัวอย่างคีย์ทั้งหมดได้ที่ [`herandhim.example.json`](herandhim.example.json))
- `context/soul/SOUL.md`, `context/persona/persona.md`, `context/persona/appearance.md`, `context/profile/PROFILE.md`
- `context/calendar/today_plan.json` — ตารางชีวิตประจำวันแบบมีโครงสร้าง
- `context/memory/` — ความจำระยะยาว (`MEMORY.md`), อารมณ์, ความสัมพันธ์, เส้นเรื่อง, มุก/ธรรมเนียมคู่ และไดอารี
- `context/photos/` — คลังรูปภาพและโฟลเดอร์ `reference/` สำหรับล็อกใบหน้า

---

## 🛠️ สำหรับนักพัฒนา & การรันเทสต์

```powershell
.\.venv\Scripts\python.exe -m pip install -e .
.\.venv\Scripts\python.exe -m pip install pytest ruff
.\.venv\Scripts\python.exe -m compileall -q herandhim tests
.\.venv\Scripts\python.exe -m ruff check herandhim/ tests/
.\.venv\Scripts\python.exe -m pytest tests/ -v --tb=short
```

---

## 🛡️ ความปลอดภัย (Safety & Privacy)

- **Crisis Safety (`herandhim/core/safety.py`):** ทำงานก่อนตัวโมเดล AI เสมอ หากตรวจพบสัญญาณวิกฤตทางอารมณ์หรือการทำร้ายตัวเองภาษาไทย ระบบจะแทรกข้อความห่วงใยพร้อมเบอร์ช่วยเหลือในไทยทันที (**สายด่วนสุขภาพจิต 1323** และ **สมาคมสะมาริตันส์แห่งประเทศไทย 02-113-6789**)
- **Dashboard Security:** เปิดรับเฉพาะ `127.0.0.1` เป็นค่าเริ่มต้น และบังคับใช้ `web.accessToken` ทันทีหากเปิดออกเครือข่ายภายนอก (ดูรายละเอียดใน [SAFETY.md](SAFETY.md) และ [SECURITY.md](SECURITY.md))

---

## 📄 ไลเซนส์ (License)

เผยแพร่ภายใต้สัญญาอนุญาต **[AGPL-3.0](LICENSE)** โดยต่อยอดจากโปรเจกต์ต้นฉบับ [HerAndHim](https://github.com/ericwang915/HerAndHim) ของ Eric Wang
