<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/readme-hero-zh-dark.png">
  <img src="docs/assets/readme-hero-zh.png" alt="Octop Enterprise：AI 在员工电脑上工作，账号、模型与权限留在企业手里" width="880">
</picture>

<h1>Octop Enterprise</h1>

<p><strong>AI 专家在员工电脑上处理项目文件，企业统一管理账号、模型和权限。</strong></p>

<p>
  <a href="https://github.com/colorAi/Octop-Enterprise/releases"><img alt="Version 1.1.0b1" src="https://img.shields.io/badge/version-1.1.0b1-F5453A?style=flat-square"></a>
  <a href="LICENSE"><img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-17996B?style=flat-square"></a>
  <a href="docker/enterprise/README.md"><img alt="Self-hosted" src="https://img.shields.io/badge/self--hosted-121417?style=flat-square"></a>
  <a href="docker/enterprise/README.md"><img alt="Server: Linux + Docker" src="https://img.shields.io/badge/server-Linux%20%2B%20Docker-3B5BDB?style=flat-square"></a>
  <a href="docs/user/enterprise-client.md"><img alt="Client: Windows / macOS" src="https://img.shields.io/badge/client-Windows%20%7C%20macOS-6E7781?style=flat-square"></a>
</p>

<p>
  <a href="docker/enterprise/README.md">企业部署</a> ·
  <a href="docs/user/enterprise-client.md">客户端使用</a> ·
  <a href="docs/user/user-guide.md">员工上手</a> ·
  <a href="CONTRIBUTING.md">参与开发</a> ·
  <a href="README_EN.md">English</a>
</p>

<sub>由 <a href="https://github.com/colorAi/Octop-Enterprise">Octop Enterprise 项目</a>独立维护和发布 · 源自 <a href="https://github.com/TencentCloud/Octop">TencentCloud/Octop</a> · 非腾讯官方版本</sub>

</div>

Octop Enterprise 是开源、自托管的企业 AI 工作与协作平台。员工在 Windows 或 macOS 客户端里选一个项目文件夹，让分配给自己的专家整理表格、修改代码或处理音视频，再把成果发给同事。浏览器提供后台管理、定时任务管理、同事通讯和通知；个人专家对话与本机任务在桌面客户端完成。

## 功能一览

| 功能 | 使用方式 |
| --- | --- |
| **个人专家与本机工具** | 选择已分配的专家。Ask（问答）模式只读查阅资料，Plan（计划）模式把计划写入项目的 `plans/` 目录，Craft（执行）模式可使用专家技能、读写文件并运行 Python 和终端命令。受保护的操作按员工的审批设置执行。 |
| **个人定时任务** | 在指定电脑上确认项目、时间和指令。保持电脑唤醒、客户端运行且账号在线，任务到点在选定目录执行，结果回传到任务记录。[设置定时任务](docs/user/enterprise-client.md#在自己的电脑上运行定时任务) |
| **企业知识库与专家记忆** | 在对话中选择已授权或全员共享的知识库，检索由企业服务器完成。个人专家也可以从服务器召回与当前任务相关的记忆。 |
| **企业连接器** | 在 Craft（执行）模式勾选本轮需要的公司 HTTP MCP 连接器。工具调用在员工电脑上审批，由企业服务器核对授权并执行，连接凭据保存在服务器。 |
| **图像、音视频与联网搜索** | 按企业授权生成或编辑图片、生成视频、识别或合成语音、搜索网页，也可用本机工具继续处理媒体文件。 |
| **同事与群组** | 通过通讯录查找同事，在私聊、群聊和专家对话之间转发文字、图片与文件。采用 Web/Worker 分角色部署时，管理员还可按群启用群专家，成员用 `@` 提问。[群聊专家指南](docs/user/group-experts.md) |
| **任务记录与项目迁移** | 重新联网后，客户端补传已完成任务的记录。换电脑时，先在旧电脑导出迁移包，再在新电脑登录同一公司账号导入以恢复项目文件并同步已保存的对话。[换电脑迁移项目](docs/user/enterprise-client.md#换电脑迁移项目) |
| **组织与权限** | 管理员设置部门可用的专家与技能，按员工分配模型、知识库和媒体能力。员工可在客户端收到配置更新通知。 |

## 工作方式

| 位置 | 职责 |
| --- | --- |
| **员工电脑** | 企业客户端内置执行引擎 `octop.engine`，在选定的项目目录处理文件并保存成果。 |
| **企业服务器** | 使用 PostgreSQL 管理账号、授权与会话记录，提供知识检索和专家记忆。Go 通信服务处理私聊、群聊和附件。 |
| **模型服务** | 企业选择的内网或外部服务负责模型推理，并按配置提供图像、视频或语音能力。 |

> [!NOTE]
> 所选项目目录是任务的工作目录，终端和 Python 实际可访问的文件由员工的操作系统权限决定。任务所需的文件摘录和工具结果可能发往企业服务器和模型服务。上传到聊天或转发到私聊、群聊的附件保存在企业服务器上。[数据边界与使用限制](docs/user/enterprise-client.md#文件模型与历史)

## 快速开始

**本页对应 1.1.0b1 预览版。** 1.1 与 1.0.x 数据和部署不兼容，不支持就地升级或跨版本导入，需要全新安装。先用旧版工具备份并保留旧版镜像与配置，再为 1.1 准备独立的数据库、配置和数据目录；同机并行部署时使用不同端口。旧资料可用原版本恢复。[安装、备份与回退](docker/enterprise/README.md#升级与回退)

已有 1.0.x 环境请使用对应版本的代码和部署指南。[1.0.x 维护分支](https://github.com/colorAi/Octop-Enterprise/tree/maintenance/1.0.x)

1. **部署企业服务器。** 管理员准备 Linux、Docker Engine 和 Compose v2，获取 1.1 对应分支、发行标签或源码包并构建服务，初始化应用库和通信库，再配置模型服务。[企业部署指南](docker/enterprise/README.md)
2. **分配员工资源。** 创建账号和部门，分配专家、技能及所需知识库。员工首次聊天前，管理员须为其分配至少一个可用的对话模型。[管理员开始使用](docs/user/user-guide.md#管理员开始使用) · [专家与技能分配](docs/user/expert-assignments.md)
3. **准备匹配的客户端。** 管理员可用与服务器同一版本的源码打包 Windows 或 macOS 客户端。如果对应版本的发行页提供安装包，可按平台和架构下载。GitHub 下载较慢时，可在夸克镜像中查找同一文件。[客户端构建指南](docs/developer/client-build.md) · [本项目发行与下载](https://github.com/colorAi/Octop-Enterprise/releases) · [夸克镜像](https://pan.quark.cn/s/6da75d82a576)
4. **开始第一个项目。** 员工安装客户端，填写管理员提供的服务器地址并登录。点击“添加项目文件夹”，选择专家，描述要处理的文件或任务。[员工快速上手](docs/user/user-guide.md)

企业版的功能和修复按本项目的版本发布。管理员按对应发行说明手动升级服务器和客户端。客户端里的“更新配置”用于刷新已安装版本支持的权限、模型授权和功能设置。[软件更新说明](docs/user/updates.md)

## 文档

| 文档                                                                                            | 内容                                     |
| :---------------------------------------------------------------------------------------------- | :--------------------------------------- |
| [文档导航](docs/README.md) | 按员工、管理员、开发者与维护者查找文档 |
| [企业部署与恢复](docker/enterprise/README.md)                                                   | 服务准备、首次安装、升级、备份和恢复     |
| [员工快速上手](docs/user/user-guide.md)                                                              | 首次登录、专家和日常操作                 |
| [企业客户端指南](docs/user/enterprise-client.md)                                                     | 员工使用、任务与成果、支持范围和数据边界 |
| [群聊专家指南](docs/user/group-experts.md) | 部署条件、开启、邀请和故障排查 |
| [参与开发](CONTRIBUTING.md) / [客户端构建](docs/developer/client-build.md) / [桌面说明](desktop/README.md)（English） | 开发环境、源码构建和客户端打包           |
| [架构](docs/developer/architecture.md)（English）/ [API](docs/developer/api.md)（English）/ [通信服务](services/communication/README.md)（English） | 系统结构、接口与企业通信                 |
| [更新说明](docs/user/updates.md)                                                                     | 配置变更、服务器升级与客户端更新         |

## 交流群

**Octop 企业版交流群**已满 200 人。需要进群的朋友，请扫码添加微信好友，联系邀请入群。

<div align="center">

<img src="docs/assets/community/octop-wechat-contact-20261130.png" alt="添加微信好友并申请加入 Octop 企业版交流群的二维码" width="300">

</div>

## 开源与致谢

主项目和自有通信模块采用 [MIT License](LICENSE)，保留 Octop 的原始版权和许可声明。第三方依赖、素材与模板遵循各自许可证；公开源码的分发范围见 [NOTICE](NOTICE.md)。

感谢 [Octop](https://github.com/TencentCloud/Octop) 及其贡献者，以及 Octop Harness、Gateway、Memory 等项目和开源社区。问题与建议请提交到[本仓库 Issues](https://github.com/colorAi/Octop-Enterprise/issues)；安全问题请按 [SECURITY.md](SECURITY.md) 私密报告。
