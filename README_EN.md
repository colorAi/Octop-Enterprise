<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/readme-hero-en-dark.png">
  <img src="docs/assets/readme-hero-en.png" alt="Octop Enterprise: AI runs on employee devices, control stays with IT" width="880">
</picture>

<h1>Octop Enterprise</h1>

<p><strong>AI experts work on local project files. IT manages accounts, models and permissions.</strong></p>

<p>
  <a href="https://github.com/colorAi/Octop-Enterprise/releases"><img alt="Version 1.1.0b1" src="https://img.shields.io/badge/version-1.1.0b1-F5453A?style=flat-square"></a>
  <a href="LICENSE"><img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-17996B?style=flat-square"></a>
  <a href="docker/enterprise/README_EN.md"><img alt="Self-hosted" src="https://img.shields.io/badge/self--hosted-121417?style=flat-square"></a>
  <a href="docker/enterprise/README_EN.md"><img alt="Server: Linux + Docker" src="https://img.shields.io/badge/server-Linux%20%2B%20Docker-3B5BDB?style=flat-square"></a>
  <a href="docs/user/enterprise-client_EN.md"><img alt="Client: Windows / macOS" src="https://img.shields.io/badge/client-Windows%20%7C%20macOS-6E7781?style=flat-square"></a>
</p>

<p>
  <a href="docker/enterprise/README_EN.md">Deployment</a> ·
  <a href="docs/user/enterprise-client_EN.md">Employee guide</a> ·
  <a href="docs/user/user-guide_EN.md">Quick start</a> ·
  <a href="CONTRIBUTING_EN.md">Contributing</a> ·
  <a href="README.md">中文</a>
</p>

<sub>Independently maintained and released by the <a href="https://github.com/colorAi/Octop-Enterprise">Octop Enterprise project</a> · Based on <a href="https://github.com/TencentCloud/Octop">TencentCloud/Octop</a> · Not an official Tencent edition</sub>

</div>

Octop Enterprise is an open-source, self-hosted platform for working with AI experts and colleagues. In the Windows or macOS app, employees choose a project folder and an assigned expert to organize a spreadsheet, edit code or process media. They can share the results with colleagues. The browser provides administration, scheduled task management, colleague messaging and notifications; personal expert chats and local tasks run in the desktop app.

## Capabilities

| Feature | Overview |
| --- | --- |
| **Personal experts and local tools** | Choose an assigned expert. Ask mode looks up information read-only, Plan mode writes plans under `plans/` in the project, and Craft mode uses expert skills, edits files and runs Python or shell commands. Protected operations follow the employee’s approval settings. |
| **Personal scheduled tasks** | Confirm the project folder, schedule and instructions on the designated computer. Keep the computer awake and online, with the app running and the employee signed in. The app runs the task in that folder and reports the result. [Set up a scheduled task](docs/user/enterprise-client_EN.md#running-scheduled-tasks-on-your-computer) |
| **Company knowledge and expert memory** | Choose an assigned or company-wide knowledge base in chat. The company server searches its documents. A personal expert can also recall relevant memories stored on the server. |
| **Company connectors** | In Craft mode, select the company HTTP MCP connectors for the current request. The employee approves tool calls on the desktop. The company server checks access and makes the calls with credentials stored there. |
| **Images, audio, video and web search** | With the appropriate grants, employees can generate or edit images, generate video, transcribe or synthesize speech, and search the web. Local tools can process the resulting files. |
| **Colleagues and groups** | Find colleagues in the directory and forward text, images and files between direct messages, groups and expert chats. On a deployment with separate web and worker roles, administrators can enable experts per group. Members can then ask an expert a question with an `@` mention. [Group expert guide](docs/user/group-experts_EN.md) |
| **Task records and project transfers** | The desktop app uploads pending records of completed tasks after reconnecting. When switching computers, export a transfer package on the old computer, then sign in to the same company account on the new computer to import the project files and sync saved conversations. [Move a project](docs/user/enterprise-client_EN.md#moving-projects-to-another-computer) |
| **Organization and access** | Administrators set which experts and skills each department can use and grant employees access to models, knowledge bases and media services. The desktop app can notify employees when their configuration changes. |

## How it works

| Location | Responsibility |
| --- | --- |
| **Employee computer** | The desktop app includes the `octop.engine` execution engine. It works on files and saves results in the selected project folder. |
| **Company server** | Uses PostgreSQL for accounts, grants and conversation records. It also provides knowledge search and expert memory. The Go communication service handles direct messages, group chats and attachments. |
| **Model services** | Internal or external services selected by the company run model inference and provide image, video or speech capabilities as configured. |

> [!NOTE]
> The selected project folder is the working directory. The employee’s operating-system permissions determine which files shell commands and Python can access. File excerpts and tool results needed for a task may be sent to the company server and model services. The company server stores attachments uploaded in chat or forwarded to direct messages or groups. [Data boundaries and limitations](docs/user/enterprise-client_EN.md#files-models-and-history)

## Getting started

**This guide covers the 1.1.0b1 preview.** 1.1 is incompatible with 1.0.x data and deployments and requires a fresh installation (in-place upgrades and cross-version imports are not supported). Back up any existing installation with its original tools and retain its images and configuration. Give 1.1 its own databases, configuration and data directory, and use a separate port if both versions run on one host. Restore older data with its matching release. [Installation, backup and rollback](docker/enterprise/README_EN.md#upgrade-and-rollback)

For an existing 1.0.x installation, use the code and deployment guide in the [1.0.x maintenance branch](https://github.com/colorAi/Octop-Enterprise/tree/maintenance/1.0.x).

1. **Deploy the company server.** On Linux with Docker Engine and Compose v2, check out the 1.1 branch or matching release tag/source archive, build the services, initialize the application and communication databases, and configure model access. [Deployment guide](docker/enterprise/README_EN.md)
2. **Assign employee resources.** Create accounts and departments, assign experts and skills, and grant access to the required knowledge bases. Each employee needs at least one available chat model assigned by an administrator before their first conversation. [Administrator quick start](docs/user/user-guide_EN.md#administrator-quick-start)
3. **Prepare a matching desktop app.** Administrators can build the Windows or macOS app from the same source version as the server. If that release includes an installer, choose the matching platform and architecture. The Quark Drive mirror is an alternative download location in mainland China for the same file. [Desktop build guide](desktop/README.md) · [Project releases and downloads](https://github.com/colorAi/Octop-Enterprise/releases) · [Quark Drive mirror](https://pan.quark.cn/s/6da75d82a576)
4. **Open your first project.** Install the app, enter the server address from your administrator and sign in. Select **Add project folder**, choose an expert and describe the task or file you want it to work on. [Employee quick start](docs/user/user-guide_EN.md)

Octop Enterprise publishes features and fixes on its own release schedule. Administrators upgrade the server and desktop app manually using this project’s release instructions. **Update settings** in the desktop app refreshes permissions, model access and feature settings supported by the installed version. [Software update guide](docs/user/updates_EN.md)

## Documentation

| Document                                                                                                              | Contents                                                    |
| :-------------------------------------------------------------------------------------------------------------------- | :---------------------------------------------------------- |
| [Documentation index](docs/README.md) (Chinese) | Guides organized for employees, administrators, developers and maintainers |
| [Deployment and recovery](docker/enterprise/README_EN.md)                                                                | Prerequisites, installation, upgrades, backups and recovery |
| [Employee quick start](docs/user/user-guide_EN.md)                                                                            | First login, experts and everyday tasks                     |
| [Employee guide](docs/user/enterprise-client_EN.md)                                                                           | Tasks, results, supported scope and data boundaries         |
| [Group experts](docs/user/group-experts_EN.md) | Deployment requirements, enabling, invitations and troubleshooting |
| [Contributing](CONTRIBUTING_EN.md) / [Desktop builds](desktop/README.md)                                                 | Development setup, source builds and client packaging       |
| [Architecture](docs/developer/architecture.md) / [API](docs/developer/api.md) / [Communication service](services/communication/README.md) | System structure, interfaces and company messaging          |
| [Update procedures](docs/user/updates_EN.md)                                                                                  | Configuration changes, server upgrades and client updates   |

## Community

The **Octop Enterprise community group** (Chinese-language) has reached 200 members. To join, scan the QR code to add the WeChat contact and request an invitation.

<div align="center">

<img src="docs/assets/community/octop-wechat-contact-20261130.png" alt="WeChat contact QR code for requesting an Octop Enterprise community invitation" width="300">

</div>

## License and acknowledgments

The application and our communication service use the [MIT License](LICENSE), retaining Octop&rsquo;s original copyright and license notices. Third-party dependencies, assets and templates retain their own terms. See [NOTICE](NOTICE_EN.md) for the public source distribution scope.

Thanks to [Octop](https://github.com/TencentCloud/Octop) and its contributors, Octop Harness, Gateway, Memory and the wider open-source community. File ordinary issues in [this repository](https://github.com/colorAi/Octop-Enterprise/issues); report vulnerabilities privately according to [SECURITY.md](SECURITY_EN.md).
