# คู่มือติดตั้ง LINE Chatbot ลงใบงานอัตโนมัติ (ฟรี 100%)

บอทนี้จะรับข้อความใบงานที่ส่งต่อ (Forward) เข้ามาใน LINE → อ่านหัวข้อ `Project` และรุ่นเครื่อง → เลือกชุดใบงานให้อัตโนมัติตามเงื่อนไขทั้ง 4 ข้อ (`HPI`, `AGS`, `Mission`, `GSB`) → สร้างไฟล์ PDF A4 (1 หรือ 2 หน้าในไฟล์เดียว) แล้วส่งปุ่ม **เปิด / ดาวน์โหลด PDF** กลับมาในแชททันที

---

## ขั้นที่ 1: สร้าง LINE Official Account และเปิด Messaging API (ฟรี)
1. เข้า [LINE Official Account Manager](https://manager.line.biz/) แล้วกด **สร้างบัญชี** ตั้งชื่อบอท (เช่น `บอทออกใบงาน CSO`)
2. เข้าไปที่เมนู **ตั้งค่า (Settings)** → **Messaging API** → กด **เปิดใช้งาน Messaging API**
3. เข้า [LINE Developers Console](https://developers.line.biz/console/) เลือก Channel ของบอทคุณ:
   - ในแท็บ **Basic settings** → คัดลอกค่า **`Channel secret`** เก็บไว้
   - ในแท็บ **Messaging API** → เลื่อนลงล่างสุด กดปุ่ม **Issue** ที่ `Channel access token (long-lived)` แล้วคัดลอกเก็บไว้
   - ปิดข้อความตอบกลับอัตโนมัติ (Auto-reply messages = Disabled) และเปิด **Use webhook = Enabled**

---

## ขั้นที่ 2: นำโค้ดขึ้นเซิร์ฟเวอร์ฟรีบน Render
1. อัปโหลดโฟลเดอร์ `CSO_LINE_Bot` นี้ขึ้น **GitHub Repository** ของคุณ (ตั้งเป็น Private ได้)
2. เข้า [Render.com](https://render.com/) (ล็อกอินฟรีด้วย GitHub) → กด **New +** → เลือก **Web Service** → เชื่อมต่อ Repository ที่อัปโหลดไว้
3. ตั้งค่าพื้นฐาน:
   - **Runtime:** `Python 3`
   - **Build Command:** `pip install -r requirements.txt`
   - **Start Command:** `uvicorn app:app --host 0.0.0.0 --port $PORT`
   - **Instance Type:** `Free`
4. กด **Environment Variables** แล้วเพิ่ม 3 ค่านี้:
   - `LINE_CHANNEL_SECRET` = (ค่า Channel secret จากขั้นที่ 1)
   - `LINE_CHANNEL_ACCESS_TOKEN` = (ค่า Channel access token จากขั้นที่ 1)
   - `PUBLIC_BASE_URL` = (URL เว็บของคุณจาก Render เช่น `https://cso-line-bot.onrender.com` — ใส่หลังกด Deploy แล้วได้ลิงก์)
5. กด **Create Web Service** รอประมาณ 2 นาทีจนขึ้นสถานะ **Live**

---

## ขั้นที่ 3: เชื่อม Webhook เข้ากับ LINE
1. นำ URL จาก Render มาเติม `/webhook` ต่อท้าย เช่น:
   `https://cso-line-bot.onrender.com/webhook`
2. กลับไปที่ [LINE Developers Console](https://developers.line.biz/console/) → แท็บ **Messaging API** → วางในช่อง **Webhook URL** แล้วกด **Verify** (ต้องขึ้น `Success`)
3. แอดเพื่อนบอท (หรือเชิญบอทเข้ากลุ่มงาน LINE ของทีม) แล้วลอง **ส่งข้อความใบงาน** ได้เลย!

> **หมายเหตุ:** บอทจะตอบเฉพาะข้อความที่มีรูปแบบใบงานเท่านั้น (จะไม่รบกวนการคุยเล่นในกลุ่ม) และไฟล์ PDF บนลิงก์จะเก็บไว้ให้ดาวน์โหลดนาน 24 ชั่วโมงครับ
