# Octop Enterprise desktop client

[中文](enterprise-client.md)

## Getting started

1. Get the server address, account and a client build that matches the server from your administrator.
   - On Windows, check **System type** under **Settings → System → About**. Run the installer with `windows-amd64` in its name on Intel or AMD PCs, or `windows-arm64` on ARM PCs.
   - On Mac, open the `macos-universal` disk image and drag Octop to **Applications**. The same installer works on Apple silicon and Intel Macs.
2. Expand **Server address** under the sign-in button, enter the company server root URL, then sign in with your account and password. HTTPS is used when the scheme is omitted; use `http://` only when the deployment explicitly uses intranet HTTP.
3. After signing in, open agent chat and add a project folder from the project sidebar using the system folder picker.
4. Click **+** next to the project to start a conversation. If several experts are available and you have no default, choose one. Describe the file or project you need. When the task finishes, open the result card to locate the output.

With **Remember me** selected, the client can restore the session while the login credential is still valid; passwords are not saved. Signing out ends the current device session.

On Windows, opening the client again restores its existing window. If a saved local UI port is unavailable after an upgrade, the client selects an available port. This recovery may require signing in once; account settings and project files are preserved.

## Projects, experts and local tools

Compatible clients save the projects selected on this computer for the company account. A new conversation defaults to the current project; select a saved project or add another folder to change it. Open both new and older local conversations from their projects. Return to a project to continue its conversations.

The sidebar shows **Add project folder** above your projects. Expand a project to see its conversations. Select a conversation to continue with its original expert.

Open **+ → Experts → My experts** in the message composer and select **Set as default** next to the expert you use most. The setting is saved to your account. Click **+** next to a project to start a conversation with that expert. To choose another expert for a single conversation, use the project's **…** menu. You can change or clear the default in **My experts**. When only one expert is available, the project **+** opens it directly. Earlier conversations remain available to read if your administrator withdraws an assignment.

Projects, authorized directories and project conversation lists can load while local tools are still preparing. Message history loads in pages from the company server; starting a new task requires the local tools to be ready.

The folder button after **Upload attachment** in the composer toolbar shows only the folder name; hover to see its full path. For a new conversation, choose a saved project or another local folder here. Existing conversations keep their original folders; selecting another project starts a new conversation there.

Each conversation keeps a fixed project and expert. New tasks use the project's authorized folder on this computer. Conversations in the same project share that folder on this computer and keep their own histories. A running task uses its original directory. Each conversation allows one active turn across devices. On one computer, projects with the same or overlapping directories allow one active task, including tasks awaiting approval or reconciliation. Each computer allows up to four active tasks.

The project menu supports renaming, hiding, revoking access and locating a moved folder. Hiding or revoking a project preserves files and history. Locating a moved folder preserves the project identity and conversations; active or unknown tasks must first be resolved, and historical results retain their original paths. Selecting the same folder again reuses its project.

When connecting to a fresh 1.1.0 company installation, sign in, pair the device and choose a project folder in the sidebar, even if the server URL and username are the same. Existing files stay on the computer. Project grants and pending receipts belong to the specific company installation and account. Reconnecting to the same installation reuses that account’s saved projects.

On the **Project settings** page, select **Check tools** to check the local execution engine; expand **Tool details** to see tool versions.

## Running scheduled tasks on your computer

1. Open Cron Jobs for your expert, create an expert task, enter the schedule and instructions, and save. Schedules use the company's server time zone.
2. Open the task details in the company desktop app on the computer that will run it. Select an authorized project or choose a local folder. Select **Authorize this computer** and confirm the folder, schedule and instructions in the native dialog.
3. Keep the computer awake with the app running and the account online. You can switch projects or pages. The app runs the task in the chosen folder. Operations covered by an approval rule wait for the employee to confirm. The app reports the result.

While the computer is asleep, off or disconnected, only the latest occurrence of each task is eligible to run. It expires after 24 hours. A busy project waits for its current task to finish. Approve the task again after changing its instructions, schedule, model, conversation settings, folder or designated computer. For an unknown outcome, check the project files and task history. The server can deliver fixed-text reminders directly.

## Files, models and history

Project files are stored in the authorized folder on this computer. The company server stores accounts, expert definitions, long-term memory, formal conversations and recovery records. The local computer stores execution checkpoints, operation receipts and pending synchronization records outside the project folder.

The project file panel and `@` file mentions use the local directory bound to the current conversation. Text and images can be previewed, and other files can be located in the system file manager. Arbitrary changes in a shared folder are not automatically attributed to the current reply; files written by file tools or explicitly delivered are recorded as task results.

Before each question, the client recalls relevant memory from the company server. Synchronized user messages and replies are indexed there, and explicit durable facts are saved through server memory tools. Memory is isolated by employee expert instance. The enterprise server stores this memory. The native harness disables personal memory databases and expert bootstrap. Project documents are not automatically loaded as personal memory.

After your administrator switches to managed assignments, open the earlier expert's conversation in its original project and select **Continue conversation**. The client selects the current instance of the same expert when it finds a match. If the expert has changed, search for and select a currently assigned expert. Continuation copies the complete transcript and retains the original conversation without resuming its pending operations. An unambiguous earlier expert belonging to the same employee and template contributes its server memory and personal profile to the new instance. Ambiguous matches are not combined, and another employee's or administrator's personal data is never inherited.

Administrators configure rules for server-hosted experts under **Admin → Security**. Employees approve desktop tasks on their own computers.

Local commands flagged by the tool guard, including removal and moves, display an approval card. Each protected operation requires its own decision by default. You can allow specific tools or all tools for this conversation on this computer. A different computer or account starts with fresh approvals. Pending approvals return when you revisit the page.

A temporary synchronization failure does not change completed local work into an execution failure. **Project settings** reports pending synchronization; the client retries when the connection returns, including reconciliation after signing in again. A conversation must finish its previous synchronization before starting another turn. Uploading receipts never repeats completed tool operations.

In Craft mode, open the connector picker in the composer and select the company HTTP MCP connectors for this turn. Approval cards show the tool and its arguments. The company server checks the employee’s current access and calls the connector with server-held credentials. Revoking access prevents subsequent calls.

Local commands default to fifteen minutes per call, with a ceiling of one hour. Output is visible while the command runs. If Wi-Fi or VPN drops while the app stays open, the client tries for up to ten minutes to resume the same model response from the last complete frame. The next local tool waits for its permission check. Completed operations retain their original results. If the desktop app exits, the service generating the response restarts, or the model provider fails mid-response, check the task history and project files before continuing. Each turn uses the selected reasoning effort and Ask, Plan or Craft mode. Plan may write only plan files.

Model inference runs on company-configured services, and task execution requires a connection to the company server and model services. File names, excerpts needed to complete a task and tool results may be sent to those services; the whole project is not synchronized automatically. Images and files uploaded or forwarded through chat go to the company server; clients that support attachment import copy the selected attachments into the current local task folder before processing. The terminal and Python use the current OS account's permissions; choosing a folder does not restrict what other processes can access.

On first use, add a project folder from the sidebar to start a project. To open an existing conversation, expand its project folder and select the conversation name. If the folder is authorized on this computer and the expert is available, you can send messages in the original conversation. When moving to another computer, follow the steps below to restore the project and its synced conversations.

## Moving projects to another computer

On the old computer, open **Project settings → Project migration**, select projects, and choose **Export migration archive**. Finish running tasks, approvals, and reconciliation before exporting. The archive saves project files and project IDs. Separate folders stay separate. The server supplies uploaded history, and the old computer sends any pending conversation records when it reconnects.

On the new computer, sign in to the same account on the same company server. Choose **Project settings → Project migration → Import migration archive**, then select the ZIP and a destination. The client extracts the files to a separate directory, grants local access, and automatically syncs the original project's current conversations. Each computer uses its own authorized directory. Running tasks stay on the computer that started them. If you copied the files separately, choose **Link local folder**.

Old project roots map to the new locations for historical results and subsequent tasks. External files, installed software, environment variables, and external service credentials need separate setup. Check scripts and configuration for absolute paths. Symbolic links with targets inside a project are copied as files or directories. Links outside a project stop export and identify the path.

The archive contains project files, including hidden files. Keep it private if it contains secrets or personal data. The desktop client checks the archive's account, destination, and file integrity locally. Project files are copied separately between computers.

If the device is reconnecting during import, the client can restore the files and mark conversations pending. When connected, use **Sync conversations** in the project menu or **Project settings** to retry or refresh the list. Conversations created after export appear once the old computer uploads them and the new one syncs. To update project files on another computer, copy them to that computer's authorized folder.

## Forwarding messages and results

In a group chat, type `@` or click **Mention a colleague** to select a current member. Search by name, group nickname or job title, or right-click a colleague’s message avatar and choose `@Name`. Mentioned members see **Mentioned you** on the message. Administrators can invite authorized experts, and members can call them from the `@` menu. Department groups require the department’s available experts to be configured before an invitation. Group experts use their own tool settings for search, image generation and video generation; generated results are attached to the reply. They receive only the current question and directly quoted text.

For an employee question, an agent reply or a generated result, **Forward** lets you choose company employees, groups you have joined and may post to, or agents you have enabled. Colleague chats and group messages use the same entry point, and you can select multiple targets. Forwarding to an agent starts a new conversation and begins processing; successful results can be opened directly, partial failures can be retried in the same dialog, and successful targets are not sent twice.

The forward dialog lets you select the original message text, each image and each file separately, or choose **Only images** / **Only files**. Images have thumbnails, and you can forward only selected images from a multi-image message. After choosing targets, add optional instructions, for example "organize this file and list action items"; the selected attachments and instructions are sent in the same agent request. Sending fixes the content and instructions for that attempt; retries do not resend successful deliveries, and changing the content requires closing and forwarding again.

Local results sent to an employee or group are verified against the original file's SHA-256 from the message, then uploaded as company chat attachments; recipients view or download them according to company chat permissions. Forwarding to a local agent creates a conversation in the current project and saves attachments under that project's `inbound` directory. Forwarding results between local agents copies the files and keeps the originals. The per-file limit is 50 MiB; long text and multiple attachments are split according to chat limits.

Local file transfer requires a client shell that includes the feature, the computer that holds the result and an authorized working folder. If only the web app has been updated but the client shell has not, local file forwarding reports that the feature is missing; plain text forwarding still works. Forwarding does not automatically enable group bots or synchronize the entire working folder.

## Company knowledge bases

Administrators create knowledge bases, configure retrieval models and maintain documents on the Knowledge Base page. Edit an employee under Management → User Management and select their Knowledge base access, or use the Knowledge tab in Company structure → Employee settings. Only administrator accounts can assign knowledge bases; expert and skill assignments do not grant access automatically.

Employees can browse assigned documents and select a knowledge base in chat, without creating their own. Grants permit reading and retrieval, not editing administrator-maintained documents. Revoking a grant prevents further reads and searches. Existing personal material is preserved.

Shared knowledge bases remain available to everyone. For access limited to selected employees, turn off sharing and assign the base in employee settings. Saving access sends a configuration notification; clients also detect changes after reconnecting. The server checks access on each read and search.

## Employee model access

Administrators select available chat models under Company structure → Employee settings → Models. The employee editor under Management → User Management edits the same assignments. Only administrator accounts can change them.

New employees and existing employees with no model assignments cannot use models. Newly configured models require an explicit assignment, and the same model on different providers is assigned separately. Automatic selection, vision fallback and company local tasks use only assigned models. Administrators retain access to all available models.

After an assignment is removed, the server rejects subsequent model calls, including the next call in a running task. Requests already sent are not rolled back. Saving assignments notifies the employee to update their configuration.

## Permissions, configuration and software updates

When an administrator changes an employee's role, permissions or policy, the affected employee is notified automatically. After saving model access or other feature settings, an administrator can also publish a configuration notice under **Admin → Application Settings**, on the **Client configuration** tab. When **Company configuration update** appears, select **Update settings** after any task execution/preparation, tool approval, local message editing, attachment upload, unsent attachment or queued message, recording/transcription, or browser recording/playback has finished; you do not need to restart the client, and the signed-in state and saved drafts are kept.

Newly authorized menu entries are added to their default groups; entries you hid manually and your custom order are preserved. Revoked permissions are enforced by the server immediately and cannot be kept by choosing **Later**.

**Update settings** only applies permissions and feature settings supported by the current program. A new client interface, program or tool environment requires a new build from your administrator. See [Update procedures](updates_EN.md) for the difference.

## Scope and limitations

- The enterprise client supports single-expert local tasks. Manually forwarding a result to another expert is supported; automatic multi-expert team collaboration is not.
- You can import images and files already uploaded by the current expert before a task starts, and forward attachments from company messages; the client must include attachment import, and arbitrary external links cannot be imported directly. **Insert** during a running task currently supports text only, not attachments.
- Administrators configure and authorize knowledge bases; a local task can search the selected company knowledge base, and retrieval runs on the company server.
- The browser provides management, colleague messaging and notifications. Employees chat with their personal experts in the desktop app. Administrators can separately enable server-hosted experts in built-in company groups. Desktop tasks can use company HTTP MCP connectors selected for the turn.
- Group experts must be enabled by an administrator. Automatic history reading and whole-group summaries are not supported.
- Installation, signing, notarization and real-hardware validation status differ by platform; see the release notes for the corresponding build.
- A completed write or image generation must not be blindly repeated after a disconnect. When a result is unknown, check the original task, files and recovery state first.

## Administrators and builders

The server must enable the device channel and the company local runtime, and provide matching experts, model access and communication configuration; see [Enterprise deployment](../../docker/enterprise/README_EN.md).

The desktop shell and the bundled Python tool environment must be built together. See [Desktop builds](../../desktop/README.md) for offline dependencies, target architecture validation and parameters. Upstream standalone personal-edition clients should not replace this project's enterprise client.

Administrators download a client that matches the server version from [Releases](https://github.com/colorAi/Octop-Enterprise/releases), or build one according to the desktop instructions, and distribute it to employees.
