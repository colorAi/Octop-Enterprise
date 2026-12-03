# Octop Enterprise deployment and recovery

[中文](README.md)

This guide targets Linux with Docker Engine and Compose v2. Base single-host mode uses `docker/docker-compose.yml`. Enterprise mode includes the Octop control plane, the Go communication service, and two PostgreSQL databases; server-side expert definitions and skill packages live directly in PostgreSQL and immutable content-addressed object storage without mounting `/var/run/docker.sock` or spawning personal sandbox containers. Employees chat with their experts in the desktop app and run scheduled expert tasks on the designated computer in an authorized project. The browser provides management and colleague messaging. Built-in group experts can be enabled in distributed deployments.

This guide covers Octop Enterprise **1.1.0b2**, built-in client engine **octop.engine 1.1.0** (server compatible with **octop-harness >=1.0.3**), main PostgreSQL database schema **37**, Go communication database schema **21**, device protocol **2**, and company runtime protocol **1**. Build the server images and client tool environments from the same release source.

Group experts require a [role-based PostgreSQL deployment](ROLES.md#群专家启用) with all workers reporting group expert protocol **2**. The feature starts disabled in each group. Enterprise administrators enable it in **Company Structure → Manage groups**. The `compose.yml` commands below apply to the monolithic deployment, where group experts stay disabled.

**Switching from 1.0.x requires a fresh installation. Back up with the old version before starting and keep the original images and data directories.** [Switching versions and accessing old data](#upgrade-and-rollback)

## Before you deploy

This is a **source deployment for enterprise IT**: Compose manages the application, communication and PostgreSQL services, and scripts generate private configuration. Administrators prepare Docker, build images, complete initialization, configure the access address and distribute clients. Follow this guide for installation, backup and recovery; offline environments must prepare images and dependencies separately.

Validate one employee's sign-in, model call, local task, messaging and attachments on the company intranet before expanding. Determine hardware and seat quotas through real workload tests, and reserve resources for image builds, databases, media storage and concurrent requests.

### Server prerequisites

| Item | Requirement |
| --- | --- |
| OS and permissions | Linux Docker host; administrator has sudo and Docker operation permissions |
| Container tooling | [Docker Engine](https://docs.docker.com/engine/install/) and the [Docker Compose plugin](https://docs.docker.com/compose/install/linux/); this guide uses commands that support `up --wait` |
| Host tools | Python 3.11+ (configuration and backup scripts), curl; Node, uv and Go are used during image builds and do not need to be installed on the host |
| Build network | Access to base images, system packages and npm, Python and Go dependencies referenced by the Dockerfile; fully offline servers need these build materials prepared separately |
| Access and models | Decide the intranet address employees use; prepare a working model service and credentials. Production entry points may use a company domain and a trusted HTTPS certificate |
| Data and backup | A dedicated persistent directory and a backup location outside it; back up employee-computer projects separately |

Verify the tools first; the following commands only read the environment:

```sh
sudo docker info
sudo docker compose version
python3 --version
```

If the Docker daemon is unreachable, fix host Docker startup or administrator permissions for running `docker` / `docker compose`. Application and worker containers never mount `/var/run/docker.sock`.

## First installation

Use this project's source archive or a specific release commit and run the steps from the repository root. For a source archive, record `PUBLIC_SOURCE.json` and the archive checksum; for Git, record the commit and local changes. The `enterprise-1.1.0b2` tags below are local image tags used by this guide; each deployment should use unique tags traceable to its source.

### 1. Generate a new private configuration

```sh
sudo python3 docker/enterprise/prepare.py --data /srv/octop --env /etc/octop.env
```

`prepare.py` accepts only a new data directory and a new environment file. It generates three independent database passwords and two communication keys, and sets private directory and file permissions. When run with sudo, it sets UID/GID 1000 for the application, media and secret directories; `postgres-entrypoint.sh` verifies the installation ID and assigns the top-level PostgreSQL directory to the container `postgres` user automatically (keeping `0700` permissions and the marker file). Deployments without sudo still need to correct ownership for `app/`, `media/` and `secrets/` as prompted by the script.

This script must not be used to upgrade or repair an existing instance; existing keys must be preserved.

### 2. Set images and the employee entry point

Edit `/etc/octop.env` with the administrator's editor, keep the generated passwords and keys, and change the three image values in place:

```dotenv
OCTOP_BASE_IMAGE="octop:enterprise-1.1.0b2"
OCTOP_APP_IMAGE="octop-enterprise:enterprise-1.1.0b2"
OCTOP_IM_IMAGE="octop-im:enterprise-1.1.0b2"
```

The default `OCTOP_BIND_ADDRESS="127.0.0.1"` means port 8088 is reachable only from the server itself or a local reverse proxy; employee computers cannot connect directly. Choose according to the deployment scenario:

| Scenario | Configuration and address employees enter |
| --- | --- |
| Company HTTPS entry point | Keep the loopback binding and configure the domain and a system-trusted certificate according to `nginx.conf.example`; employees enter `https://company-domain` |
| Trusted intranet HTTP testing | Change the binding to the server's actual intranet NIC address and allow employee access per company network policy; employees explicitly enter `http://server-intranet-ip:8088` |

When the client omits the scheme it uses HTTPS and does not fall back to HTTP. Changing the bind address does not configure a reverse proxy, certificate or firewall. PostgreSQL and the communication service do not publish host ports; employees only need the application entry point.

### 3. Build, initialize and start

```sh
sudo docker build -f docker/Dockerfile -t octop:enterprise-1.1.0b2 .
sudo docker compose --env-file /etc/octop.env -f docker/enterprise/compose.yml config -q
sudo docker compose --env-file /etc/octop.env -f docker/enterprise/compose.yml build
sudo docker compose --env-file /etc/octop.env -f docker/enterprise/compose.yml up -d --wait postgres
sudo docker compose --env-file /etc/octop.env -f docker/enterprise/compose.yml run --rm --no-deps communication --migrate
sudo docker compose --env-file /etc/octop.env -f docker/enterprise/compose.yml run --rm --no-deps octop octop init
sudo docker compose --env-file /etc/octop.env -f docker/enterprise/compose.yml up -d --wait
```

Confirm each step succeeds before continuing. `config -q` only validates the configuration and does not print parsed values containing passwords; [Compose `--wait`](https://docs.docker.com/reference/cli/docker/compose/up/) waits for services to become running or healthy. Communication migration and administrator initialization do not start the other application services first.

`octop init` prompts for the administrator username and password in the terminal and does not put the password on the command line. Run it only on first install; upgrades must not initialize again and must not use `--force`. PostgreSQL runs `init-databases.sh` only when the data directory is first created, creating `octop_app/octop` and `im_app/octop_im`; application roles are not allowed to access each other's database.

The first build downloads and compiles dependencies; later builds can reuse the cache. A successful container start does not mean employees can work yet; complete the next step.

The base application image preinstalls the locked local embedding runtime (`local-embedding`). The enterprise image build checks that these dependencies can be imported as UID 1000. Model weights are downloaded when an administrator requests them and are stored under `embedding_models/` in the persistent application directory. If an older image reports missing prerequisites or a non-writable Python environment, follow the upgrade procedure to rebuild both application images and replace the application container. Updating source files or restarting the old container does not install the missing image dependencies.

Downloading only stores model files; model tests, knowledge indexing and retrieval load inference sessions on demand. Budget large-model memory separately for each worker's container limit and the host as a whole. A successful download does not establish that the runtime memory limit is sufficient. If `OOMKilled` is followed by `executor_fenced`, check the memory limits and follow the [role recovery procedure](ROLES.md#任务补读与故障核对) instead of directly restarting the old worker.

When using the web wizard, read the one-time setup password from this installation’s `app/octop-login.txt`. The setup page displays the server path.

### 4. Check services and complete the first employee flow

```sh
sudo docker compose --env-file /etc/octop.env -f docker/enterprise/compose.yml ps
curl -sS http://127.0.0.1:8088/api/health/ready
```

With the default loopback binding, readiness should return `{"ok":true,"checks":{"database":true,"communication":true}}`; when the bind address changed, use the corresponding intranet IP. The checks are inside the `checks` object.

1. Open the configured employee access address in a browser and sign in with the administrator account just created.
2. Under **Admin → Model Management**, configure at least one working model service; under **Admin → Users**, create a test employee with the required permissions and prepare experts employees can use.
3. Distribute Mac/Windows enterprise clients matching the server. Deploying only the server does not automatically produce a complete employee installer; the build entry point is in [Desktop builds](../../desktop/README.md).
4. After the employee signs in to the desktop client, choose **Add project folder** in the chat sidebar, select an expert and create a conversation. Have the expert read a sample file in that project and produce a summary, then confirm the result and history are viewable. For older single-folder clients, use the guide for that release.
5. Check colleague messages, attachments and the groups actually needed, then change the test employee's permissions and verify the configuration notice. The manual notice entry point is **Admin → Application Settings → Client configuration**. A complete enterprise backup and recovery drill is still required.

Before distributing clients, verify the installer's platform, signing, notarization and device validation records.

### Common issues

| Symptom | Check first |
| --- | --- |
| The server reaches the site but employee computers cannot connect | Whether it is still bound to 127.0.0.1, the intranet address and port, the reverse proxy and company network policy |
| Certificate or connection errors with an intranet HTTP address | Whether the client omitted `http://`; whether the HTTPS certificate is trusted by the client OS |
| `/api/health/ready` returns 503 | The checks that are false in the response; main database connectivity, communication migration and execution lease state |
| Application startup reports directory or key permission errors | Whether data and key directories belong to UID/GID 1000 |
| First build hangs or fails | Base-image and dependency downloads, build host memory and disk; handle the specific failing build stage |
| Employees cannot see an authorized menu | Account permissions, configuration refresh, whether the menu was previously hidden manually; whether the client includes the feature code |
| The web app is updated but the client still shows the old interface | Client assets are bundled in the installer; configuration notices do not download a new interface, and a matching new installer is required |

View recent service logs:

```sh
sudo docker compose --env-file /etc/octop.env -f docker/enterprise/compose.yml logs --tail 100 octop communication postgres
```

### Deployment boundaries

Key files must not be regenerated during a rebuild; changing the communication identity or cursor signing key breaks existing identity and synchronization state. Enterprise containers run as UID/GID 1000 with all capabilities dropped and `no-new-privileges`, without mounting `/var/run/docker.sock` or creating personal workspace containers/volumes.

This directory provides a single-host Compose operations entry point and does not include an HA cluster, autoscaling or one-click disaster-recovery failover. Public access requires HTTPS and access policy, plus testing of history messages, image loading and actual concurrency.

## Configuration

The table lists both Compose inputs and in-container process configuration. The current `compose.yml` fixes process settings such as the device channel, local runtime and PostgreSQL database connections. Parameters substituted directly from the environment file include the data directory, images, bind address and port, optional external sandbox MCP URL, HTTP media origin and timezone; other changes require matching Compose or override adjustments.

| Configuration | Meaning |
| --- | --- |
| `OCTOP_DATA_ROOT` | May be overridden by the environment file; absolute directory on the target Docker host containing app/media/secrets/postgres |
| `OCTOP_DATABASE_URL` | Constructed by Compose and cannot be overridden by the same environment variable; Octop main database connection (PostgreSQL only), built from the independent password |
| `OCTOP_IM_DATABASE_URL` | Constructed by Compose and cannot be overridden; communication-only main database; must not use the Octop role |
| `OCTOP_IM_URL` | Fixed by Compose; fixed internal origin from Octop to the communication service; communication is disabled when unset |
| `OCTOP_IM_IDENTITY_KEY_FILE` / `OCTOP_IM_CURSOR_KEY_FILE` | Fixed Compose paths; stable private key files; the first is shared by both services, the second is used only by communication |
| `OCTOP_DEVICE_CHANNEL_ENABLED` | Fixed to true by Compose; enables the native device channel |
| `OCTOP_COMPANY_RUNTIME_ENABLED` | Fixed to true by Compose; enables enterprise local execution and depends on the device channel |
| `OCTOP_MEDIA_HTTP_ORIGINS` | May be overridden; administrator-approved HTTP image-generation origins, comma-separated, empty by default; exact domain and port match, no wildcards. For example `http://image-service.example.internal:3001` |
| `OCTOP_DEFAULT_TIMEZONE` | May be overridden; defaults to Asia/Shanghai; user dates and scheduled tasks follow the server setting |
| `OCTOP_ENABLE_PUBLIC_SKILLHUB` | An empty value uses `enable_public_skillhub` from `config.json`. The default is off. Set `true` to enable the public registries for administrators or `false` to disable them. Employees can only use company-assigned resources. |
| `OCTOP_PROXY_NET_PREFIX` | First three octets of the proxy bridge subnet. For example, `10.73.114` selects `10.73.114.0/24`. `prepare.py` generates a value per installation. Choose a private range that does not overlap host routes, the office LAN or other Docker networks. Existing env files without this setting use `172.30.240`. |
| `OCTOP_INGRESS_PROXY_IP` | Source IP of the TLS proxy as seen by the published listener. A loopback-only binding trusts the host bridge gateway by default. A LAN binding uses the direct peer address by default. Set the exact proxy IP when terminating HTTPS on another machine. |
| `OCTOP_FORWARDED_ALLOW_IPS` | Optional comma-separated addresses of proxies connecting directly to the application. This overrides the default list for the monolith. In role deployments, Web always trusts the built-in edge and workers accept forwarding headers only from the fixed Web nodes and loopback. |
| `GOPROXY` | Optional build argument passed to `services/communication/Dockerfile` to download Go modules through a corporate or regional proxy |

Each installation needs its own environment file, databases and data root. `prepare.py` generates an `OCTOP_INSTALLATION_ID` shared by the configuration and directories, and a unique `COMPOSE_PROJECT_NAME`. Set a free `OCTOP_PORT` when running side by side.

## Upgrade and rollback

**1.1.0 is incompatible with 1.0.x. Back up the old installation with its original tools before switching.** Stop writers and retain the old images, environment, both databases, app files, media, secrets and personal workspace volumes. For an old SQLite server, keep the entire data directory. Employees should back up local projects separately. To read old data, restore that backup in an isolated environment with the matching old release.

To list the tables and row counts in an old SQLite backup, run `python3 tools/migrate_control_plane.py --source /path/to/backup.sqlite` from the source root. The command opens the backup read-only and prints a JSON inventory.

Follow the first-install steps above, recreate accounts, experts and grants, then pair the matching desktop client and select project folders again. This release provides no cross-version restore or import. Verify TLS, employee sign-in and attachments before switching the public address. To switch back, use the original installation and separately retain data created on the new one.

The base enterprise image (`docker/enterprise/Dockerfile`) stays lightweight without Chromium and imports and verifies the knowledge embedding dependencies offline as UID 1000. When browser automation is needed, layer `docker/enterprise/Dockerfile.browser` on top of the enterprise image (installs Chromium under `/opt/octop-browser` and verifies launch and screenshot capture with `VERIFY_BROWSER=1`). Service readiness does not replace this check. To verify a browser-enabled candidate image:

```sh
docker run --rm --network none --read-only --cap-drop ALL --tmpfs /tmp --tmpfs /data:uid=1000,gid=1000 \
  -e VERIFY_BROWSER=1 --entrypoint python octop-enterprise:enterprise-1.1.0b2-browser /usr/local/libexec/octop/verify_runtime.py
```

Use `Dockerfile.runtime-reuse` for offline assembly from existing local images. `APP_IMAGE` must contain the complete current application, dashboard and Python environment; `RUNTIME_IMAGE` must contain the verified OS runtime libraries (when reusing a browser add-on image, ensure `APP_IMAGE` also includes the `browser` extra and pass `--build-arg VERIFY_BROWSER=1`). Both must have matching OS base layers and Python ABIs. Do not select a runtime based only on application readiness. Supply both local images explicitly with `--pull=false --network=none`:

```sh
docker build --pull=false --network=none -f docker/enterprise/Dockerfile.runtime-reuse \
  --build-arg APP_IMAGE=octop:current-application --build-arg RUNTIME_IMAGE=octop-enterprise:verified-runtime \
  -t octop-enterprise:next-candidate .
```

## Full backup and recovery

In-product system backup covers the application database and selected app files for the same release and installation. `include_config` includes `config.json` and `env` by default. They can contain credentials. Communication data, media, deployment settings, external keys and employee projects require separate backups. Use the operations backup for complete deployment recovery.

Operations backup entry point (server workspaces and source experts live in PostgreSQL + `app/` object storage):

```sh
sudo python3 docker/enterprise/backup.py --env /etc/octop.env --output /srv/backups/octop-20261127
```

The script verifies the installation identity, stops this deployment’s writers, dumps both databases and archives `app/`, `media/`, `secrets/`, the PostgreSQL directory marker and the deployment environment. A monolith restarts its previously running components. For role deployments use `--roles --profile <profile>` (for example, `4g`). After stopping the workers, the script waits for their last leases to expire, typically within 30 seconds. It checks each worker’s recorded process identity before taking the backup. A renewed lease or a changed identity stops the backup. Follow the [role recovery procedure](ROLES.md#分角色备份与回退) to restart. Use a new destination outside the data root and store the backup encrypted. Back up external services and employee projects separately.

Recovery runs only on another clean host or an explicitly prepared empty instance:

1. Build matching images from the selected release commit; verify the SHA-256 of every file in the manifest. Do not use a `complete=false` archive.
2. Restore `deployment.env` privately. Set `OCTOP_DATA_ROOT` to a new empty directory. Retain the installation ID, passwords, signing keys and matching image versions. For a same-host rehearsal choose another Compose project name and port and isolate external connections. Extract `files.tar.gz` there preserving ownership. Match `enterprise-installation-id` in `app/`, `media/` and `postgres/` to `installation_id` in the manifest.
3. Start empty PostgreSQL so the initialization script creates both databases and roles. Stop the application and communication service. Run:

   ```sh
   sudo docker compose --env-file /etc/octop.env -f docker/enterprise/compose.yml exec -T postgres \
     pg_restore -U octop_bootstrap -d octop --single-transaction --exit-on-error < /srv/backups/SNAPSHOT/octop.dump
   sudo docker compose --env-file /etc/octop.env -f docker/enterprise/compose.yml exec -T postgres \
     pg_restore -U octop_bootstrap -d octop_im --single-transaction --exit-on-error < /srv/backups/SNAPSHOT/octop_im.dump
   ```

4. Finish both restores while application and communication writers are stopped. For roles use the matching resource profile and new worker boot identifiers.
5. Start the application and communication service, check readiness and both database migration states, then verify real attachments, history messages, skill downloads and device signature authentication. Record recovery duration, data-loss window and verification results, and confirm they meet the company's recovery requirements.

## Operations and capacity

- `/api/health` remains a compatible liveness probe; `/api/health/ready` checks the main database query, execution lease state and enabled communication `/healthz`, returning 503 on failure.
- Administrators can use `/api/health/storage` to view task/event/checkpoint/write/receipt counts, serialized content character counts (not physical database bytes), task states, skill cache files and bytes, device counts, identity delivery backlog and maximum attempts. The endpoint is read-only and returns no messages, paths or credentials. Scanning a large database can be slow and should not be a per-second probe.
- Retention: tasks, checkpoints, receipts and skill hashes are referenced by history recovery; nothing currently expires or is deleted by time. Tasks that are still running, being cancelled, or have unknown results must not be cleaned up. Deleting employees/experts/threads follows cascading cleanup. To reclaim capacity, first confirm references, complete backup and recovery acceptance, then design a dedicated administrative process; never delete skill caches by mtime.
- Set cleanup policy from business retention and employee count; observe database growth, PostgreSQL lock waits, message/file/AI concurrency latency and memory before using load tests to set quotas.
- Readiness 503: check the main database, communication migration and execution node lease state first; skill read failures should check the host data path and package directory permissions. Desktop process exits show the security exception type and exit code; raw stderr is not logged, to avoid leaking prompts, paths or credentials.

## Targeted acceptance and four-architecture delivery

```sh
make check-enterprise ARGS='--section backend'
make check-enterprise ARGS='--section frontend'
make check-enterprise ARGS='--section desktop'
make check-enterprise ARGS='--section communication'
make check-enterprise ARGS='--section packaging'
```

Real database tests use `OCTOP_IM_TEST_DATABASE_URL` and `OCTOP_IM_TEST_OWNER` pointing to a **dedicated temporary PostgreSQL**; tests create and drop databases with a test prefix. Do not use production addresses. When not configured, some tests are skipped and do not count as real PostgreSQL acceptance.

Prepare portable Python and base dependencies from the same source with `desktop/portable/bootstrap-runtime.sh` and `desktop/portable/package.sh`, then supply same-architecture ffmpeg/ffprobe and all required office packages, including pandas. A base portable package alone is not a complete enterprise payload; see [Desktop builds](../../desktop/README.md#employee-installer-prerequisites). On the target machine, run `verify_company_runtime.py` with the bundled interpreter. `package-company.py` checks the Octop METADATA version against the SHA-256 of all Python and rule YAML files in the current source, records shell/Octop/engine/two protocols/commit/dirty/source SHA-256, and rejects old payloads even when the version number happens to match. Login asset generation runs in the shared Wails build, and Go embed also requires both JS and CSS.

After unpacking the four architectures, use `make check-enterprise ARGS='--section packaging --manifest-dir /path/to/unpacked'` to check the version matrix. Supported build targets are macOS arm64/amd64 and Windows amd64/arm64. Each release should record build and manifest results, native tool smoke tests, install/upgrade/uninstall, signing/notarization, and sign-in/disconnect/revocation, with dates. Matrix checks and in-package target smoke tests are not real installation or signing acceptance; actual status follows the corresponding release record.

For employee operations and feature scope, see the [employee guide](../../docs/user/enterprise-client_EN.md).


The separate `compose.roles.yml` entry provides `init`, `web` and `worker` roles. The `4g`, `8g` and `16g` profiles configure 2 web + 1 worker, 2 web + 2 workers, and 3 web + 3 workers respectively. Topology changes require a maintenance window, confirmed stops for the old workers, and new worker boot identifiers; duplicating a worker with `--scale` is not supported. Use `backup.py --roles --profile <profile>` with the matching profile; it leaves writers stopped, including on failure. See [role deployment and recovery (Chinese)](ROLES.md). These resource budgets do not establish workload capacity or native-client fault acceptance.
