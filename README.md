<div align="center">

# 🏥 校医务室诊疗管理系统

**面向学校医务室的诊疗、处方、收费、库存与统计一体化系统**

[![Version](https://img.shields.io/badge/version-open0.1.1-red)](VERSION)
[![Python](https://img.shields.io/badge/Python-3.11%2B-blue)](https://python.org)
[![Vue](https://img.shields.io/badge/Vue-3-42b883)](https://vuejs.org)
[![Database](https://img.shields.io/badge/Database-SQLite%20%7C%20MySQL-336791)](docs/部署与维护说明.md)
[![License](https://img.shields.io/badge/License-AGPL--3.0-blue)](LICENSE)

[中文](README.md) · [English](README.en.md)

</div>

## ✨ 项目简介

从患者建档、医生接诊，到护士审核、收费、库存扣减和营收统计，覆盖学校医务室的日常门诊流程：

```text
患者建档 → 医生接诊开方 → 护士审核执行 → 收费/库存流水 → 统计与报表
```

## 👥 角色与功能

| 角色 | 核心功能 |
| --- | --- |
| 🩺 医生 | 患者检索、快速/完整接诊、辅助诊断、开处方、病历模板、历史病历 |
| 💉 护士 | 处方审核与执行、收费与撤销、药品/耗材管理、库存盘点与出库报表 |
| ⚙️ 管理员 | 用户和人员档案、药品与诊疗项目、营收统计、系统设置、操作日志 |
| 💰 财务 | 营收看板、日报/月报/年报、出库报表、药品价格查询 |

平台还提供角色权限、账号停用与令牌失效、敏感操作审计、库存账务流水、健康检查、备份与迁移等能力。

## 🧰 技术栈

- **后端**：Python 3.11+、Flask、SQLAlchemy、JWT、Waitress
- **前端**：Vue 3、Element Plus、Vite、Axios、Pinia
- **数据库**：SQLite（默认）或 MySQL 8.0.21+
- **迁移**：Alembic（生产升级前必须完成备份和预检）

## 📦 获取发布包

`open0.1.1` Linux x86_64 安装包已发布到 [Gitee Release](https://gitee.com/luo-yinhe/new-version-of-medical-room/releases/tag/open0.1.1)，提供：

- `tar.gz`：适合服务器部署和 `run.sh` 管理；
- `AppImage`：适合桌面 Linux，若系统缺少 FUSE 2，可先解压后运行。

macOS 原生 `.app/.dmg` 需要在 macOS 构建机上生成，不能把 Linux 制品直接当作 macOS 安装包使用。

## 🚀 快速开始

### 从源码运行

后端：

```powershell
python -m venv backend\.venv
& backend\.venv\Scripts\python.exe -m pip install -r backend\requirements.txt
& backend\.venv\Scripts\python.exe -m backend.init_db
& backend\.venv\Scripts\python.exe -m backend.run
```

前端：

```powershell
Set-Location frontend
npm ci
npm run dev
```

默认后端地址为 `http://127.0.0.1:5000`，前端开发服务器通常运行在 `http://localhost:5888`。

### 运行测试与构建

```powershell
# 项目根目录
python run_backend_tests.py

# frontend 目录
npm run test
npm run build
```

### 生产部署

生产环境请先阅读：

- [部署与维护说明](docs/部署与维护说明.md)
- [生产上线执行清单](docs/生产上线执行清单-2026-07-15.md)

生产部署应使用 HTTPS 反向代理、受保护的数据库迁移入口、备份恢复演练和启动预检。不要提交真实 `.env`、密钥、数据库或备份文件。

## 🆕 最近更新

- 更换或清空药名时，管理和查价页面回到第一页，旧响应不再覆盖最新价格列表。 [修复记录](docs/开发日志-2026-12-15-分批修复.md)
- 连续修改日期或患者筛选时，医生和护士历史列表只展示最后一次查询的结果。 [修复记录](docs/开发日志-2026-12-15-分批修复.md)
- 护士历史处方、管理端操作日志会拒绝起止日期倒置的查询。 [修复记录](docs/开发日志-2026-12-15-分批修复.md)
- 护士历史处方保留零元支付，按姓名筛选时将百分号和下划线视为普通字符。 [修复记录](docs/开发日志-2026-12-15-分批修复.md)
- 切换历史票据时清除上一张明细，打印窗口被拦截时不再标记已打印。 [修复记录](docs/开发日志-2026-12-15-分批修复.md)
- 管理端和财务端查价、护士端入库联想均按输入的药名原文检索。 [修复记录](docs/开发日志-2026-12-15-分批修复.md)
- 拒绝格式错误的收费和撤销请求，避免误按现金结算或意外改变库存。 [修复记录](docs/开发日志-2026-12-15-分批修复.md)
- 医生开方和护士追加项目时，名称和规格中的百分号、下划线按原文检索。 [修复记录](docs/开发日志-2026-12-15-分批修复.md)
- 库存查询按字面匹配浓度和批号，起止时间填反时提示错误。 [修复记录](docs/开发日志-2026-12-15-分批修复.md)
- 日期筛选按 ISO 结束时间的精度包含最后一个时间单位，纯空白日期返回 400。 [修复记录](docs/开发日志-2026-12-15-分批修复.md)
- 连续选择多次就诊时，修改病历和病例复盘只采用最后选中的就诊记录。 [修复记录](docs/开发日志-2026-12-15-分批修复.md)
- **2026-12-12**：修复前端二级路径刷新/深链白屏（构建基址改为绝对路径）、护士端职工优惠实收金额被静默重置、散装入库整除校验失效。详见 [开发日志：代码审计修复（2026-12-12）](docs/开发日志-2026-12-12-代码审计修复.md)。升级或重新部署前必须重新执行 `npm run build`，旧 `dist/` 仍是相对路径产物。

## 🔭 后续规划

后续版本计划逐步推出 **「就诊数据看板」**，在个人信息自动脱敏和权限控制的前提下，支持：

- 📊 按学院、班级、宿舍等维度统计就诊情况、每日人数和病种趋势；
- 🦠 探索流行病趋势预测、联防联控及特殊疫情防控管理；
- 📝 学生请假申请证明与辅导员自动推送；
- 🚨 实时预警和可视化大屏投放；
- 📅 门诊预约、实时叫号和医疗费延时缴纳；
- 📄 病例、转诊单等材料一键导出；
- 📱 扫码识别人员身份，减少重复录入，加快排队和接诊。

以上功能将根据实际需求逐步开源。欢迎联系作者 **Vincent**：<Vincentluo0597@gmail.com>，申请试用或定制其他功能。

## 📚 文档导航

| 需求 | 文档 |
| --- | --- |
| 系统介绍与使用 | [项目介绍](docs/项目介绍.md) · [系统使用说明书](docs/系统使用说明书.md) |
| 二次开发 | [二次开发快速入门](docs/二次开发快速入门.md) · [代码结构说明](docs/代码结构说明.md) · [架构说明](docs/架构说明.md) |
| 接口与部署 | [接口清单](docs/接口清单.md) · [部署与维护说明](docs/部署与维护说明.md) |

## 📄 许可证

本项目使用 [GNU Affero General Public License v3.0](LICENSE)。修改后对外分发或通过网络提供服务时，请按 AGPL-3.0 提供对应源代码。
