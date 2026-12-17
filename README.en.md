<div align="center">

# 🏥 School Medical Room Management System

**An integrated platform for consultations, prescriptions, payments, inventory, and reporting**

[![Version](https://img.shields.io/badge/version-open0.1.1-red)](VERSION)
[![Python](https://img.shields.io/badge/Python-3.11%2B-blue)](https://python.org)
[![Vue](https://img.shields.io/badge/Vue-3-42b883)](https://vuejs.org)
[![Database](https://img.shields.io/badge/Database-SQLite%20%7C%20MySQL-336791)](docs/部署与维护说明.md)
[![License](https://img.shields.io/badge/License-AGPL--3.0-blue)](LICENSE)

[中文](README.md) · [English](README.en.md)

</div>

## ✨ Overview

The system covers the daily workflow of a school medical room:

```text
Patient registration → Doctor consultation → Nurse review → Payment/inventory → Reports
```

## 👥 Roles and capabilities

| Role | Main capabilities |
| --- | --- |
| 🩺 Doctor | Patient search, consultations, diagnosis assistance, prescriptions, templates, medical history |
| 💉 Nurse | Prescription review and execution, payment/reversal, inventory, stocktake, outbound reports |
| ⚙️ Admin | Users, patient records, drugs and services, revenue, settings, operation logs |
| 💰 Finance | Revenue dashboards and reports, outbound reports, read-only drug pricing |

The platform also provides role-based access, account deactivation and token invalidation, sensitive-operation auditing, inventory ledgers, health checks, backups, and migration gates.

## 🧰 Technology stack

- **Backend**: Python 3.11+, Flask, SQLAlchemy, JWT, Waitress
- **Frontend**: Vue 3, Element Plus, Vite, Axios, Pinia
- **Database**: SQLite by default or MySQL 8.0.21+
- **Migrations**: Alembic, with verified backups required before production upgrades

## 🚀 Quick start

### Run from source

Backend:

```powershell
python -m venv backend\.venv
& backend\.venv\Scripts\python.exe -m pip install -r backend\requirements.txt
& backend\.venv\Scripts\python.exe -m backend.init_db
& backend\.venv\Scripts\python.exe -m backend.run
```

Frontend:

```powershell
Set-Location frontend
npm ci
npm run dev
```

The backend uses `http://127.0.0.1:5000` by default. The frontend development server usually runs at `http://localhost:5888`.

### Test and build

```powershell
# From the repository root
python run_backend_tests.py

# From frontend/
npm run test
npm run build
```

### Production deployment

Read the following before production deployment:

- [Deployment and maintenance guide](docs/部署与维护说明.md)
- [Production launch checklist](docs/生产上线执行清单-2026-07-15.md)

Use an HTTPS reverse proxy, protected database migration entry points, backup/restore drills, and startup preflight checks. Never commit real `.env` files, secrets, databases, or backups.

## 🆕 Recent changes

- [Review stock and audit log changes after daily reports are archived](docs/库存审计与每日差异报告.md)

- [Archive daily stock discrepancies and verify signed reports before export](docs/库存重构开发日志.md)

- [Detect stock losses and repeated cancellations and verify signed audit events](docs/库存重构开发日志.md)

- [Audit prescriptions and stock changes and stabilize log pagination](docs/库存重构开发日志.md)

- [Complete partial daily snapshots and reconcile same-second dispensing](docs/库存重构开发日志.md)

- [Report deferred cancellations and dispensing costs in their actual periods](docs/库存重构开发日志.md)

- [Validate signed refund cents and align payment status defaults](docs/库存重构开发日志.md)

- [Refresh MySQL stock snapshots and truncate fractional timestamps](docs/库存重构开发日志.md)

- [Deduplicate batch warnings and track physical expiry exposure](docs/库存重构开发日志.md)

- [Track internal loans, partial returns and department use](docs/库存重构开发日志.md)

- [Record verified refunds and delegate confirmation to individual nurses](docs/库存重构开发日志.md)

- [Quarantine partial patient returns and record administrator reviews](docs/库存重构开发日志.md)

- [Freeze supplier returns and record physical handover](docs/库存重构开发日志.md)

- [Verify batch identity and confirm expiry-first split pricing](docs/库存重构开发日志.md)

- [Track nonbillable supplies and block repricing](docs/库存重构开发日志.md)

- [Expose count conflicts and protect reserved batches](docs/库存重构开发日志.md)

- [Separate payment and delivery and release unissued orders safely](docs/库存重构开发日志.md)

- [Reserve stock on submission and renew expired holds](docs/库存重构开发日志.md)

- [Guard stock counts and deduplicate replenishment](docs/库存重构开发日志.md)

- [Track physical remainders and reconcile stock movements](docs/库存重构开发日志.md)

- [Validate cumulative consumable demand at addition and quantity edits](docs/库存重构开发日志.md)

- [Search registered batches and show consumable availability before selection](docs/库存重构开发日志.md)

- [Enable retail on pack-only batches and filter by actual sale variants](docs/库存重构开发日志.md)

- [Prevent legacy split flags and inferred conversions in imports](docs/库存重构开发日志.md)

- [Confirm unopened returns and report retail quantities in sale portions](docs/库存重构开发日志.md)

- [Link verified legacy records and preserve historical transactions](docs/库存重构开发日志.md)

- [Unify sale options and show the planned split during review](docs/库存重构开发日志.md)

- [Count physical loose units and replenish matching batches](docs/库存重构开发日志.md)

- [Open only the required packs at checkout and reconcile reversals](docs/库存重构开发日志.md)

- [Validate sealed packs and portions at prescribing and review](docs/库存重构开发日志.md)

- **Inventory development branch** adds the [pack and loose stock design](docs/整散库存与自动拆零设计.md) and a tested calculation module. Legacy batches require a physical count before conversion.

- Changing or clearing a drug search resets both catalog views to page one and discards outdated responses. [Details](docs/开发日志-2026-12-15-分批修复.md)
- Doctor and nurse history lists now ignore outdated search responses. [Details](docs/开发日志-2026-12-15-分批修复.md)
- Nurse history and admin logs now reject reversed date ranges. [Details](docs/开发日志-2026-12-15-分批修复.md)
- Nurse history preserves zero payments and treats patient name filters as literal text. [Details](docs/开发日志-2026-12-15-分批修复.md)
- Receipt previews ignore late responses. Blocked print windows no longer set the printed flag. [Details](docs/开发日志-2026-12-15-分批修复.md)
- Catalog searches and inbound name suggestions now match literal drug names. [Details](docs/开发日志-2026-12-15-分批修复.md)
- Malformed payment and reversal requests now return HTTP 400 without changing charges or stock. [Details](docs/开发日志-2026-12-15-分批修复.md)
- Prescription and add-on searches match literal percent signs and underscores in names and specifications. [Details](docs/开发日志-2026-12-15-分批修复.md)
- Inventory searches treat % and _ literally and reject reversed inbound date ranges. [Details](docs/开发日志-2026-12-15-分批修复.md)
- ISO end times include the full specified unit. Whitespace-only date filters return HTTP 400. [Details](docs/开发日志-2026-12-15-分批修复.md)
- Editing and reviewing medical records now use only the most recently selected visit. [Details](docs/开发日志-2026-12-15-分批修复.md)
## 🔭 Roadmap

Future releases will gradually introduce a **Consultation Data Dashboard**. With privacy protection, automatic personal-data masking, and role-based access, planned capabilities include:

- 📊 Consultation statistics by college, class, dormitory, daily volume, and disease trends;
- 🦠 Epidemic trend analysis, joint prevention, and special-outbreak management;
- 📝 Student leave certificates with automatic counselor delivery;
- 🚨 Real-time alerts and visual dashboards;
- 📅 Appointment booking, live queue calling, and delayed medical-fee payment;
- 📄 One-click export of medical records and referral forms;
- 📱 QR-code identity recognition to reduce repeated data entry and waiting time.

Selected features will be released incrementally according to real-world needs. Contact **Vincent** at <Vincentluo0597@gmail.com> for a trial or custom development.

## 📚 Documentation

| Need | Document |
| --- | --- |
| Product and user guide | [Project introduction](docs/项目介绍.md) · [User manual](docs/系统使用说明书.md) |
| Development | [Developer quick start](docs/二次开发快速入门.md) · [Code structure](docs/代码结构说明.md) · [Architecture](docs/架构说明.md) |
| APIs and deployment | [API list](docs/接口清单.md) · [Deployment guide](docs/部署与维护说明.md) |

## 📄 License

This project is licensed under the [GNU Affero General Public License v3.0](LICENSE). If you distribute modified versions or provide the software as a network service, provide the corresponding source code under AGPL-3.0.
