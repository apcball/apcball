# AGENTS.md

## Project

~230 Odoo 17 addons for Mogen Co., Thailand. Flat in repo root — each subdirectory is one addon.

Hosted on Contabo VPS. DEV: Dockerized (`odoo:17.0` base). PROD: systemd service (`instance1.service`, user `odoo`, venv `/opt/instance1/odoo17-venv`). Postgres 16.

## Key architecture

- Custom modules: prefix `buz_` (e.g. `buz_commercial_invoice`)
- Thai localization: prefix `l10n_th_` (e.g. `l10n_th_account_tax`)
- OCA/third-party modules: no prefix — verify origin before editing
- Server-wide module: `mcp_db_resolver` (WSGI middleware, listed in `server_wide_modules`)
- MCP stack: `mcp_server` module + `mcp-odoo/mcp_odoo.py` (external client, stdio transport)
- Model namespace: `buz.<model_name>` (e.g. `buz.service.receipt`)
- XML IDs: module-prefixed (e.g. `buz_service_receipt.action_...`)

## Commands

Requires SSH aliases in `~/.ssh/config`:
- `Dev-Server` — DEV server (Docker `odoo:17.0`)

```bash
# Test on live DB (DEV only) — IRREVERSIBLE SIDE EFFECTS. Use isolated test below instead.
ssh -o BatchMode=yes -o ConnectTimeout=15 root@217.216.32.33 "docker exec odoo odoo -d MOG_DEV -u <module> --test-enable --stop-after-init --no-http"

# Isolated test (local docker-compose with fresh Postgres)
docker compose -f docker-compose.test.yml up --abort-on-container-exit

# Lint
pip install pylint pylint-odoo
pylint --load-plugins=pylint_odoo <module>/
```

### Deploy to DEV server

When the user requests a DEV deployment, use the following procedure unless
the user explicitly requests a different target:

```powershell
# Copy the selected module from local to DEV and overwrite files with the same names.
# If the module contains __pycache__/ or *.pyc, upload explicit files instead of the whole tree.
scp -r -i "$env:USERPROFILE\.ssh\id_ed25519_2172163233" `
  -o IdentitiesOnly=yes `
  .\<module> `
  root@217.216.32.33:/srv/docker/odoo/custom-addons/

# Update the selected module in the DEV database
ssh -i "$env:USERPROFILE\.ssh\id_ed25519_2172163233" `
  -o IdentitiesOnly=yes `
  root@217.216.32.33 `
  "docker exec odoo odoo -d MOG_DEV -u <module> --stop-after-init --no-http"
```

If `rsync` is available on the local machine, it may be used as an optional
alternative when exact synchronization and deletion of stale module files are
required:

```bash
# Preview updates and deletions first; inspect every deletion before syncing.
rsync -azn --delete --itemize-changes \
  --exclude='__pycache__/' --exclude='*.pyc' \
  "./<module>/" root@217.216.32.33:/srv/docker/odoo/custom-addons/<module>/

# Run only after the preview contains no unexpected deletions.
rsync -az --delete \
  --exclude='__pycache__/' --exclude='*.pyc' \
  "./<module>/" root@217.216.32.33:/srv/docker/odoo/custom-addons/<module>/

# Update the selected module in the DEV database
ssh -i "$env:USERPROFILE/.ssh/id_ed25519_2172163233" \
  -o IdentitiesOnly=yes \
  root@217.216.32.33 \
  "docker exec odoo odoo -d MOG_DEV -u <module> --stop-after-init --no-http"
```

- This procedure targets DEV only (`MOG_DEV`).
- Use `scp` as the default method because it is available on the local machine.
- `scp` overwrites matching files but does not remove files that were deleted
  from the local module. Use the optional `rsync --delete` procedure only when
  stale-file removal is explicitly required.
- Keep the `rsync` source and destination limited to the selected module. Exclude
  `__pycache__/` and `*.pyc` from every transfer, and never use
  `--delete-excluded`. If the dry run shows unexpected deletions, stop and
  report them instead of running the actual sync.
- Do not deploy to PROD or run `systemctl restart instance1` unless the user
  explicitly requests a PROD deployment.
- Report the upload result and module-update result separately.

## CI flow (GitHub Actions + GitLab CI self-hosted)

`detect → lint → test → deploy`

Module detection (`detect` job):

```bash
git diff --name-only HEAD~1 HEAD | grep -oP '^[a-z][a-z0-9_]+(?=/)' | sort -u
```

For PRs: diff against base branch instead of `HEAD~1`.

- Lint uses `pylint-odoo` with `allow_failure: true`
- Tests run via `--test-enable` against the DEV Docker DB container. Each module copy + update is one `docker exec` call.
- Deploy only on `main` / `Docker_Ball` branches, push events. rsync then `sudo systemctl restart instance1`.
- GitLab CI deploy step is `manual` + `Docker_Ball` only.

## Module layout

Standard Odoo 17: `models/`, `views/`, `security/`, `data/`, `wizard/`, `report/`, `static/`. `__manifest__.py` defines deps and data.

## Conventions

- Multi-company: `company_id` with `_check_company=True`, `default=lambda self: self.env.company`
- Odoo 17 API only: `fields.Command` not `(0, 0, {...})` tuple syntax
- Security: `security/ir.model.access.csv` + `security/security.xml`
- DB names: `^MOG` pattern (MOG_DEV, MOG_TEST)
- Use `mail.thread` / `mail.activity.mixin` for models needing chatter

## XML/Form Change Review

- เมื่อแก้ไขไฟล์ `.xml` ที่เกี่ยวข้องกับฟอร์ม วิว รายงาน เมนู หรือโครงสร้างหน้าจอ ต้องตรวจสอบไฟล์ XML อื่นที่เกี่ยวข้องใน local repository ก่อนทุกครั้ง
- เปรียบเทียบโครงสร้างของไฟล์เป้าหมายกับไฟล์ตัวอย่างที่มีรูปแบบใกล้เคียงกัน เช่น การสืบทอดวิว (`inherit_id`), XPath, ตำแหน่ง field, หน่วยแสดงผล, QWeb template และลำดับการโหลดไฟล์
- วิเคราะห์ความแตกต่างระหว่างโครงสร้างเดิมกับโครงสร้างของไฟล์อ้างอิงก่อนแก้ไข เพื่อให้การเปลี่ยนแปลงแก้เฉพาะจุดและสอดคล้องกับมาตรฐานที่มีอยู่ใน local repository
- ห้ามเดาโครงสร้าง XML หรือเพิ่มรูปแบบใหม่โดยไม่ตรวจสอบตัวอย่างที่มีอยู่ก่อน หากไม่พบรูปแบบที่เกี่ยวข้อง ให้ระบุข้อจำกัดและตรวจสอบโครงสร้างของโมดูลหรือไฟล์ต้นทางเพิ่มเติมก่อนดำเนินการ
- หลังแก้ไขต้องตรวจสอบ XML syntax, XML ID, XPath target, ลำดับการโหลดใน manifest และความเข้ากันได้กับโครงสร้างเดิม

## Testing quirks

- Odoo `--test-enable` runs tests against the **actual DB** — side effects are irreversible
- Module must have `tests/` with `__init__.py` importing test classes
- No pytest, no unittest discover — Odoo test runner only
- `docker-compose.test.yml` creates isolated Postgres — **prefer this over live-DB testing**
  - Currently hardcoded to test `buz_commercial_invoice` — edit `command` for other modules
- Most modules do NOT have tests. Check for `tests/` before running.

## Never edit

`__pycache__/`, `*.pyc`, `uploads/`, `*.tar.gz`, `.env`, `.venv/`, lockfiles from other tools (`.thclaws/`, `.codewhale/`, `.deepseek/`). Module `README.*` files are Odoo app store descriptions only.

## Clean Production

When the user requests “เตรียมไฟล์ `<module>` แบบ Clean Production”, check this section before preparing the module.

- Confirm that `<module>` exists and contains `__manifest__.py`. If the module is missing or ambiguous, ask the user before proceeding.
- Review the manifest and referenced files so files required to install or run the module are preserved.
- Clean the specified module directory in place. Do not create a separate staging copy.
- For this explicit Clean Production request, remove generated cache and development artifacts that are not needed at runtime, including `__pycache__/`, `*.pyc`, logs, temporary files, and build output.
- Remove `.env`, `.venv/`, and credential or local configuration files found inside the module directory.
- Do not modify the contents of module `README.*` files.
- Do not delete `uploads/`, `*.tar.gz`, tests, or any file whose role is uncertain without first checking whether the module needs it. If its necessity cannot be verified, stop and report the file for user review.
- After cleanup, verify that `__manifest__.py` and its referenced files remain present. Report what was removed and what was kept.
- This request authorizes local file cleanup only. It does not authorize uploading, installing, upgrading, or deploying to DEV or PROD.

## MCP Tools (Odoo Query)

Connect to live Odoo DB via MCP. Available tools:

| Tool | Use | Example |
|------|-----|---------|
| `odoo_search(model, domain, fields?, limit?)` | ค้นหาหลาย record | `odoo_search('sale_order', [['state','=','sale']], ['name','amount_total'], 20)` |
| `odoo_read(model, id, fields?)` | อ่าน record เดียว | `odoo_read('sale_order', 16375)` |
| `odoo_create(model, values)` | สร้าง record ใหม่ | `odoo_create('partner', {name:'New Co', is_company:true})` |
| `odoo_query(endpoint, payload?)` | เรียก endpoint ใดๆ | `odoo_query('account_move_search', {domain:[['id','=',40322]]})` |
| `odoo_report(type, filters)` | รายงานยอดขาย/บัญชี | `odoo_report('sale_report', {date_from:'2026-06-01'})` |
| `odoo_company_list(fields?)` | รายชื่อบริษัททั้งหมด | `odoo_company_list()` |

### Models ที่รองรับ

`partner`, `product`, `sale_order`, `account_move`, `purchase_order`, `company`

### Tip

- ใช้ `odoo_query('sale_order_search', ...)` ตอนต้องการ fields ที่ `odoo_search` ไม่มี (เช่น `delivery_status`, `invoice_status`)
- ใช้ `odoo_query('account_move_search', ...)` เช็คสถานะการชำเงินของ invoice (`payment_state`, `amount_residual`)

## Server paths

| Server | Host | Addons root | Config | Service |
| ------ | ---- | ----------- | ------ | ------- |
| DEV | `root@217.216.32.33` | `(Docker)/srv/docker/odoo/custom-addons/` | `%DOCKER_ROOT%/config/odoo.conf` | Docker (`odoo:17.0`) |
| PROD | `mogenit@160.187.249.148` | `/opt/instance1/odoo17/custom-addons/` | `/etc/instance1.conf` | systemd (`instance1.service`, user `odoo`, venv `/opt/instance1/odoo17-venv`) |

### PROD Addons Read-only Inspection

- The additional addons path `/srv/docker/odoo_mogen/custom-addon` is on PROD and is accessible through the SSH alias `Prod-Server` (`mogenit@160.187.249.148`), as configured in the local SSH config.
- Access this path for inspection only. Read-only examples include listing files (`ls`, `find`), searching text (`grep`), and displaying file contents (`cat`, `sed`).
- Never create, edit, delete, rename, move, upload, or copy files in this path. Do not run module installs or upgrades, database changes, service commands, or scripts from this path. Do not use `scp`, `rsync`, editors, or any other write-capable command against it.
- Do not add credentials or private key contents to this file. Use the configured SSH alias.

### PROD Database Read-only Inspection

- Any request to inspect or read the actual PROD Odoo database must leave documents, accounting entries, other business records, schema, and files unchanged. The only permitted database write is the automatic MCP API-key usage tracking described below.
- For MCP inspection of documents or user activity, use only tools whose requested operation is read-only. The existing API-key verification may update only `last_used` and `usage_count` on the authenticated `mcp.api.key` record. This exception does not authorize any other write or an explicit call to change API-key records.
- Before calling an MCP read tool, verify that its access path has no side effects beyond those two usage fields. If this cannot be established, stop and report the limitation. Do not run actions to reproduce user behavior on PROD when they could change data.
- Outside that narrow MCP usage-tracking exception, use read-only ORM operations such as `search`, `read`, and `search_count`, or SQL `SELECT` inside a read-only transaction. Never use `create`, `write`, `unlink`, imports, SQL DML/DDL, module install/upgrade, migrations, tests, service commands, or scripts with side effects on PROD.
- PROD filesystem access is inspection-only: listing, searching, and displaying files are allowed. Never create, edit, delete, rename, move, upload, or copy files. Do not use `scp`, `rsync`, editors, or write-capable commands against PROD.
- If the available access method cannot guarantee that no data changes occur beyond the permitted MCP usage tracking, stop and report the limitation instead of querying through that method.
- Never print or expose database credentials, passwords, tokens, or private keys.
