# Employee and expert isolation

This document describes **server-side** expert workspace isolation in Octop Enterprise.
Employee local file and code execution runs inside the **Octop Desktop Client** on the
employee's own computer under that OS account's permissions (see the
[employee guide](enterprise-client_EN.md)).

## Containerless PostgreSQL isolation

Octop Enterprise uses PostgreSQL as its sole server control-plane database and enables
containerless workspace isolation automatically on all PostgreSQL deployments. Employees
cannot override this policy through an expert's backend, workspace path, skill directories,
memory database path, or tool settings.

- **Zero personal containers or Docker socket mounts**: neither `web` nor `worker` mounts
  `/var/run/docker.sock`, and the server creates no `octop_private_*` containers or
  `octop_workspace_*` named volumes.
- **Direct PostgreSQL + immutable object storage**: source expert definitions
  (`SOUL.md`, `IDENTITY.md`, `AGENTS.md`, `manifest.json`), avatars, and workspace skills
  are stored in `agent_workspace_files` (PostgreSQL) and content-addressed blobs under
  `company-runtime-skills/`. Changes to source expert files automatically advance
  `resource_source_heads` so immutable snapshots publish in-process.
- Employees chat with their personal expert and run scheduled expert tasks in the company desktop app. The employee authorizes each schedule on a designated computer and project. The server keeps the schedule, model and resource grants, and completion receipts.
- The browser provides management, colleague messaging and notifications. In distributed deployments, administrators can enable a server-hosted expert for a built-in company group. It uses the group's permitted context and attachments. External IM messages cannot activate personal experts. [Group expert guide](group-experts.md)

## Installing 1.1.0 after 1.0.x

1.1.0 requires a fresh installation. Before switching, stop writers and use the original version to back up the databases, application files, media, secrets, deployment configuration and any workspace volumes. Keep matching images and archive employee projects separately. Restore older backups with their original version in an isolated environment.

Use new databases and directories for 1.1.0. Create users and expert grants, pair each desktop client and authorize its folders. Accounts, files and grants from the old instance are not imported. For a same-version recovery, restore both databases and all deployment files together. [Deployment and recovery guide](../../docker/enterprise/README_EN.md#full-backup-and-recovery)
