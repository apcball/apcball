# แผน Reconcile 215100 เงินมัดจำรับค่าสินค้า (ณ 30.11.69)

Source: `~/Desktop/เงินมัดจำรับล่วงหน้า Reconcide (รบกวนบอล).xlsx` (Sheet1, 122 กลุ่ม / 339 บรรทัด)
Parsed → `excel_lines.csv` (1 แถว = 1 บรรทัดเอกสาร; ตรวจแล้วจำนวนบรรทัดตรงคอลัมน์ E ทุกกลุ่ม)

## ภาพรวม

| ประเภท | กลุ่ม | ยอด Cr | ยอด Dr | คงเหลือ |
|---|---|---|---|---|
| ปิดครบ (R001–R110) | 110 | | | 0 |
| ปิดบางส่วน (P001–P012) | 12 | | | 407,945.24 |
| รวม | 122 | 13,209,748.15 | 12,801,802.91 | 407,945.24 |

## ขั้นตอน (ใช้แนวทางเดียวกับ AR 114200 เมื่อ 2026-12-08)

1. **Map (read-only)** `run_map.sh` → `deposit_mapping.csv`
   - หา aml บัญชี 215100, company 1, posted, ตามเลขเอกสาร + ยอด residual
   - JV/2611062 (28 บรรทัด): กรองด้วย partner ของกลุ่ม + ข้อความในวงเล็บ (MG-xxxx / SMJV / JV/2605047) ถ้าไม่ใช่ "ล้างยอดค้างไม่อยู่ในทะเบียน"
   - ใบเดียวมีหลายบรรทัด: IV261001410 (R047 329,220 / R048 51,580), IV260701355 (R074 359,100 + 12,220) → จับตามยอด, ห้ามใช้ aml ซ้ำ
   - ผล plan ต่อกลุ่ม: `RECONCILE` (รวม 0), `PARTIAL` (เหลือฝั่ง Cr ตรงกับ Excel), `CHECK` (หาไม่เจอ / reconcile แล้ว / หลาย partner / ยอดไม่ตรง), `HOLD`
2. **ทบทวน** CHECK/HOLD กับบัญชี
3. **Dry-run** `run_dry.sh` (rollback ทั้งหมด) — ต้องได้ 0 error, ไม่มี move ใหม่, residual 215100 ลดลงตามคาด
4. **Backup** `pg_dump MOG_LIVE` ก่อน commit (policy)
5. **Commit** `run_commit.sh` → log `/tmp/deposit_reconcile_*.json` → เก็บกลับ repo
6. **ส่งกลับบัญชี**: ใส่ ✓ คอลัมน์ M ใน Excel สำหรับกลุ่มที่ ok + รายการที่ข้าม

## กลุ่มพิเศษ

| กลุ่ม | เรื่อง | การจัดการ |
|---|---|---|
| P003 ดี.พอล | หักมัดจำ 38,120 > รับ 34,520 (เกิน 3,600) | **HOLD** รอบัญชีเช็คกับ Sale Co |
| P004 ดีไซน์ บาย กรู | Excel ให้จับคู่ 542↔623, 543↔624 เหลือคู่ละ 1,250 | แยกเป็น P004a / P004b |
| P001–P012 อื่น | partial — Odoo reconcile ปกติเหลือ residual บนใบรับมัดจำ | PARTIAL |
| R001 MOGEN_OB / R002 ไม่มี partner | ล้างยอดยกมา / JV กลับรายการ | reconcile ได้ตามปกติ (ไม่ต้องมี partner ตรงกัน) |
| R017, R042, R103 | มีบรรทัด JV/2611062 ยอด 0.01 | ตรวจว่าหาเจอ |

## ข้อควรระวัง
- บัญชี reconcile มือทุกวัน → map ใหม่ก่อน dry-run ทุกครั้ง; runner เช็ค residual drift และข้ามกลุ่มที่เปลี่ยน
- 215100 ต้องเปิด `reconcile=True` (เช็คใน map ขั้นแรก)
- reconcile ไม่สร้าง JE ใหม่ (THB) — dry-run ตรวจ `new_moves` ต้องว่าง (ยกเว้น EXCH log ที่ไม่มี move)
- ห้าม cross-partner reconcile — ถ้ากลุ่มไหนหลาย partner ไป CHECK ไม่ทำ

## สถานะ
- [x] Parse Excel → excel_lines.csv
- [x] เขียน map_lines.py / run_reconcile.py / run_*.sh
- [x] Map บน prod 2026-12-09 10:21: RECONCILE 108, PARTIAL 12, HOLD 1 (P003), CHECK 2 (R019, R065); 215100 reconcile=True
- [x] R019: บัญชี (คนธรส) reconcile เองแล้ว 09:16 วันนี้ (full 33091) → ข้าม
- [x] R065 ยูโทเปีย 2026-12-09 10:33: aml 254408 partner 4633 → 475 แล้ว reconcile 3 บรรทัด (full 33318); backup MOG_LIVE_pre_r065_partner_20261209_103231.dump; revert = unreconcile 33318 + partner กลับ 4633
- [x] Dry-run 120 กลุ่ม ok ทั้งหมด, 215100 open 372 → 53, new moves 0 (dryrun_20261209.json)
- [x] COMMIT 2026-12-09 10:23: 120 ok, 331 lines, open 372 → 53, new moves 0; backup mog-prod:/home/mogenit/backups/MOG_LIVE_pre_deposit_reconcile_20261209_102247.dump; log deposit_reconcile_commit_20261209.json; Excel ✓ → Desktop "(ผลทำแล้ว 2026-12-09).xlsx"
