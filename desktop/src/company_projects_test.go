package main

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"octop.desktop/internal/companyprojects"
)

func TestImportedProjectStartsSyncAndCanRetryAfterConnectionFailure(t *testing.T) {
	var requests atomic.Int32
	app := startupTestApp(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/api/company-runtime/capabilities":
			_, _ = w.Write([]byte(`{"protocol_version":1,"features":["checkpoint_batches","multi_project_v1","account_projects_v1"]}`))
		case "/api/company-runtime/projects":
			_, _ = w.Write([]byte(`{"project_id":"account-project","name":"Existing project"}`))
		case "/api/company-runtime/projects/account-project/threads/query":
			if requests.Add(1) == 1 {
				w.WriteHeader(http.StatusServiceUnavailable)
				_, _ = w.Write([]byte(`{"detail":"reconnecting"}`))
				return
			}
			_, _ = w.Write([]byte(`{"items":[{"thread_id":"original-chat","project_id":"account-project"}],"has_more":false}`))
		default:
			t.Error("unexpected request while importing project", r.URL.Path)
		}
	}))
	defer func() { app.companyMu.Lock(); app.stopCompanyRuntimeLocked(); app.companyMu.Unlock() }()
	store, err := app.projectStoreLocked(app.companyURL)
	if err != nil {
		t.Fatal(err)
	}
	directory := t.TempDir()
	if err := os.MkdirAll(filepath.Join(directory, "projects", "account-project"), 0700); err != nil {
		t.Fatal(err)
	}
	if err := store.ImportCatalog(directory, companyprojects.ArchiveManifest{
		Projects: []companyprojects.Project{{ID: "account-project", Name: "Existing project"}},
	}); err != nil {
		t.Fatal(err)
	}
	result, err := app.importedProjectResult("nonce", app.companyURL, app.runtimeEpoch, store, directory, []string{"account-project"})
	if err != nil || requests.Load() != 1 || result.(map[string]any)["sync_pending"] != true {
		t.Fatal("automatic sync did not preserve pending import", result, err)
	}
	if project, err := store.ForID("account-project"); err != nil || !project.SyncPending {
		t.Fatal("connection failure lost the local folder", project, err)
	}
	synced, err := app.performProjectAction("nonce", app.companyURL, "project_sync", json.RawMessage(`{"project_ids":["account-project"]}`))
	if err != nil || synced.(projectSyncResult).Count != 1 {
		t.Fatal("manual retry failed", synced, err)
	}
	if project, err := store.ForThread("original-chat"); err != nil || project.SyncPending {
		t.Fatal("original conversation was not linked to the imported directory", project, err)
	}
}

func TestProjectBrowserDiscardsRepliesAfterAccountChange(t *testing.T) {
	entered := make(chan struct{})
	app := startupTestApp(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		close(entered)
		<-r.Context().Done()
	}))
	done := make(chan error, 1)
	go func() {
		_, err := app.performProjectAction("nonce", app.companyURL, "project_status", json.RawMessage(`{}`))
		done <- err
	}()
	<-entered
	app.companyMu.Lock()
	app.stopCompanyRuntimeLocked()
	app.workspaceNonce = "new-account"
	app.companyMu.Unlock()
	select {
	case err := <-done:
		if err == nil || err.Error() != "session_changed" {
			t.Fatal("old capability response survived the account switch", err)
		}
	case <-time.After(time.Second):
		t.Fatal("old project request was not cancelled")
	}
	if app.projectBrowser != nil || app.projectStore != nil || app.projectSupported {
		t.Fatal("old browser state leaked into the new account")
	}
}

func TestProjectBrowsingDoesNotWaitForToolStartup(t *testing.T) {
	var projectID, installation string
	app := startupTestApp(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("X-Octop-Device-Credential") != "octop-device.test" {
			t.Error("missing device credential")
		}
		if r.URL.Path == "/api/company-runtime/capabilities" {
			_, _ = w.Write([]byte(`{"protocol_version":1,"features":["checkpoint_batches","multi_project_v1","history_continuation_v1"]}`))
			return
		}
		var body map[string]any
		_ = json.NewDecoder(r.Body).Decode(&body)
		if body["installation_token"] != installation {
			t.Error("project browser did not reuse the worker's account identity")
		}
		switch r.URL.Path {
		case "/api/company-runtime/projects":
			_, _ = w.Write([]byte(`{}`))
		case "/api/company-runtime/projects/" + projectID + "/threads/query":
			_ = json.NewEncoder(w).Encode(map[string]any{"items": []map[string]string{{"thread_id": "old-chat", "project_id": projectID, "agent_id": "writer"}}, "has_more": false})
		case "/api/company-runtime/projects/" + projectID + "/continue":
			if body["source_thread_id"] != "server-chat" || body["agent_id"] != "writer" {
				t.Error("continuation lost source or expert", body)
			}
			_ = json.NewEncoder(w).Encode(map[string]any{"thread_id": "continued", "agent_id": "writer", "project_id": projectID, "copied_messages": 42})
		default:
			t.Error("unexpected request", r.URL.Path)
		}
	}))
	defer func() { app.companyMu.Lock(); app.stopCompanyRuntimeLocked(); app.companyMu.Unlock() }()
	store, err := app.projectStoreLocked(app.companyURL)
	if err != nil {
		t.Fatal(err)
	}
	project, err := store.Register(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	projectID = project.ID
	if err := os.WriteFile(filepath.Join(project.Path, "notes.txt"), []byte("existing work"), 0600); err != nil {
		t.Fatal(err)
	}
	installation, err = companyprojects.InstallationToken(companyStateDir(app.companyURL, 7, "test-installation"))
	if err != nil {
		t.Fatal(err)
	}
	entered, release, stopped := make(chan struct{}), make(chan struct{}), make(chan struct{})
	go func() {
		defer close(stopped)
		_, _ = app.ensureRuntimeProcess("nonce", app.companyURL, "status", func() (string, error) {
			close(entered)
			<-release
			return "", errors.New("tools are still preparing")
		})
	}()
	<-entered
	defer func() { close(release); <-stopped }()
	for _, method := range []string{"project_status", "project_files", "project_read", "project_threads", "project_select", "project_continue"} {
		params, _ := json.Marshal(map[string]any{"project_id": projectID, "path": "notes.txt"})
		if method == "project_files" {
			params, _ = json.Marshal(map[string]any{"project_id": projectID})
		}
		if method == "project_continue" {
			params, _ = json.Marshal(map[string]string{"project_id": projectID, "source_thread_id": "server-chat", "thread_id": "continued", "agent_id": "writer"})
		}
		read := make(chan error, 1)
		go func() {
			_, err := app.performProjectAction("nonce", app.companyURL, method, params)
			read <- err
		}()
		select {
		case err := <-read:
			if err != nil {
				t.Fatalf("%s failed while tools were blocked: %v", method, err)
			}
		case <-time.After(2 * time.Second):
			t.Fatalf("%s waited for Python initialization", method)
		}
	}
	if store.Snapshot().Threads["old-chat"] != projectID || store.Snapshot().Threads["continued"] != projectID || app.companyRuntime != nil {
		t.Fatal("lost conversation binding or started a worker for browsing")
	}
	if err := store.Update(projectID, "", false, true); err != nil {
		t.Fatal(err)
	}
	params, _ := json.Marshal(map[string]string{"project_id": projectID})
	if _, err := app.performProjectAction("nonce", app.companyURL, "project_files", params); err == nil {
		t.Fatal("fast browsing bypassed revoked directory authorization")
	}
	params, _ = json.Marshal(map[string]string{"project_id": projectID, "source_thread_id": "server-chat", "thread_id": "denied", "agent_id": "writer"})
	if _, err := app.performProjectAction("nonce", app.companyURL, "project_continue", params); err == nil {
		t.Fatal("continuation bypassed revoked directory authorization")
	}
	if _, err := app.performProjectAction("other", app.companyURL, "project_status", json.RawMessage(`{}`)); err == nil {
		t.Fatal("fast browsing accepted another login's nonce")
	}
}

func TestProjectMigrationUsesLatestReceiptAndOriginalConsent(t *testing.T) {
	state := t.TempDir()
	original := t.TempDir()
	outside := t.TempDir()
	first := filepath.Join(original, "old")
	latest := filepath.Join(original, "latest")
	for _, p := range []string{first, latest} {
		if err := os.Mkdir(p, 0700); err != nil {
			t.Fatal(err)
		}
	}
	store, err := companyprojects.Open(filepath.Join(state, "projects.json"))
	if err != nil {
		t.Fatal(err)
	}
	write := func(task, thread, path string, started int) {
		dir := filepath.Join(state, "tasks", task)
		_ = os.MkdirAll(dir, 0700)
		data, _ := json.Marshal(map[string]any{"thread_id": thread, "project_path": path, "started_at_ns": started})
		if err := os.WriteFile(filepath.Join(dir, "task.json"), data, 0600); err != nil {
			t.Fatal(err)
		}
	}
	write("z-old", "chat", first, 1)
	write("a-new", "chat", latest, 2)
	write("other", "outside", outside, 3)
	for i := 0; i < 2; i++ {
		if err := migrateProjectReceipts(store, state, original, true); err != nil {
			t.Fatal(err)
		}
	}
	p, err := store.ForThread("chat")
	if err != nil || p.Path != func() string { value, _ := filepath.EvalSymlinks(latest); return value }() {
		t.Fatal(p, err)
	}
	if _, err := store.ForThread("outside"); err == nil {
		t.Fatal("migration expanded old consent")
	}
	catalog := store.Snapshot()
	root, err := filepath.EvalSymlinks(original)
	if err != nil || catalog.Projects[catalog.Current].Path != root {
		t.Fatal("authorized legacy root was not selected as the default project")
	}
	if len(catalog.Projects) != 3 {
		t.Fatal("duplicate migration")
	}
	if err := store.Update(p.ID, "", false, true); err != nil {
		t.Fatal(err)
	}
	if err := migrateProjectReceipts(store, state, original, true); err != nil {
		t.Fatal(err)
	}
	if _, err := store.ForThread("chat"); err == nil {
		t.Fatal("migration restored an explicitly revoked grant")
	}
}

func TestProjectMigrationWithoutReceiptsPreservesConsentAndSelection(t *testing.T) {
	state, root := t.TempDir(), t.TempDir()
	filename := filepath.Join(state, "projects.json")
	store, err := companyprojects.Open(filename)
	if err != nil {
		t.Fatal(err)
	}
	if err := migrateProjectReceipts(store, state, root, false); err != nil {
		t.Fatal(err)
	}
	if len(store.Snapshot().Projects) != 0 {
		t.Fatal("ungranted folder became a project")
	}
	if err := migrateProjectReceipts(store, state, root, true); err != nil {
		t.Fatal(err)
	}
	first := store.Snapshot().Current
	if _, err := store.ForID(first); err != nil {
		t.Fatal("missing default project", err)
	}
	if err := store.Update(first, "", true, true); err != nil {
		t.Fatal(err)
	}
	other, err := store.Register(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	store, err = companyprojects.Open(filename)
	if err != nil {
		t.Fatal(err)
	}
	if err := migrateProjectReceipts(store, state, root, true); err != nil {
		t.Fatal(err)
	}
	if _, err := store.ForID(first); err == nil || store.Snapshot().Current != other.ID {
		t.Fatal("migration restored revoked consent or replaced the user's selection")
	}
}

func TestProjectModeDoesNotFallBackToOldFileGrant(t *testing.T) {
	app := startupTestApp(t)
	app.projectSupported = true
	store, err := app.projectStoreLocked(app.companyURL)
	if err != nil {
		t.Fatal(err)
	}
	// A stale grant must not authorize a path absent from the project catalog.
	app.workspacePath = t.TempDir()
	if _, err := app.artifactRootLocked(filepath.Join(app.workspacePath, "file")); err == nil {
		t.Fatal("file access used the old single-folder grant")
	}
	if app.runtimePreviewScopeCurrent("nonce", app.companyURL, app.workspacePath, app.runtimeEpoch) {
		t.Fatal("preview used the old single-folder grant")
	}
	if _, err := store.Register(t.TempDir()); err != nil {
		t.Fatal(err)
	}
	app.workspacePath, app.workspaceGrant = "", nil
	preparing := errors.New("preparing project tools")
	_, err = app.ensureRuntimeProcess("nonce", app.companyURL, "start", func() (string, error) { return "", preparing })
	if !errors.Is(err, preparing) {
		t.Fatal("project runtime still needs a single-folder grant", err)
	}
}

func TestUnknownPeerCannotUseLegacyFolderAndProjectModeReleasesGrant(t *testing.T) {
	app := startupTestApp(t)
	app.projectCapabilitiesKnown = false
	path := app.workspacePath
	if _, err := app.artifactRootLocked(filepath.Join(path, "receipt")); err == nil {
		t.Fatal("file access before capability negotiation")
	}
	grant, err := app.company.AddGrant(context.Background(), path, true, true)
	if err != nil {
		t.Fatal(err)
	}
	app.workspaceGrant = &grant
	if err := app.setProjectModeLocked(true); err != nil {
		t.Fatal(err)
	}
	if len(app.company.Grants()) != 0 || app.workspaceGrant != nil || app.workspacePath != "" {
		t.Fatal("single-folder grant survived migration")
	}
	store := app.projectStore
	if current := store.Snapshot().Current; current != "" {
		t.Fatal("new installation inherited a project", current)
	}
	registered, err := store.Register(path)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := store.ForID(registered.ID); err != nil {
		t.Fatal(err)
	}
}

func TestProjectNativeStartAndFilesRemainBoundAfterSelection(t *testing.T) {
	app := startupTestApp(t)
	app.projectSupported = true
	store, err := app.projectStoreLocked(app.companyURL)
	if err != nil {
		t.Fatal(err)
	}
	a, err := store.Register(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	b, err := store.Register(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	if err = store.Bind("thread-a", a.ID); err != nil {
		t.Fatal(err)
	}
	if err = store.Bind("thr_target", b.ID); err != nil {
		t.Fatal(err)
	}
	epoch := app.runtimeEpoch
	data, err := app.projectStartParamsLocked("nonce", app.companyURL, json.RawMessage(`{"thread_id":"thread-a","project_id":"forged","project_root":"/arbitrary"}`))
	if err != nil {
		t.Fatal(err)
	}
	var params map[string]any
	_ = json.Unmarshal(data, &params)
	if params["project_id"] != a.ID || params["project_root"] != a.Path || app.runtimeEpoch != epoch {
		t.Fatal(params)
	}
	if previous, ok := params["project_previous_roots"].([]any); !ok || len(previous) != 0 {
		t.Fatal("new project must send an empty path array to Python", params)
	}
	if _, err = app.projectStartParamsLocked("nonce", app.companyURL, json.RawMessage(`{"thread_id":"missing"}`)); err == nil {
		t.Fatal("unbound thread used current project")
	}
	original := filepath.Join(a.Path, "source.txt")
	_ = os.WriteFile(original, []byte("source"), 0600)
	content, err := companyprojects.ReadFile(a.Path, "source.txt")
	if err != nil {
		t.Fatal(err)
	}
	scope, err := app.artifactRootLocked(original)
	if err != nil || scope != a.Path {
		t.Fatal(scope, err)
	}
	result, err := app.transferRuntimeArtifact("nonce", app.companyURL, "import_attachment", forwardParams(t, map[string]string{"path": original, "sha256": content.SHA256}))
	if err != nil {
		t.Fatal(err)
	}
	file := result.(runtimeForwardFile)
	if !strings.HasPrefix(file.Path, filepath.Join(b.Path, "inbound")+string(os.PathSeparator)) {
		t.Fatal("attachment copied to wrong root", file.Path)
	}
	if _, err = os.Stat(original); err != nil {
		t.Fatal("source file moved", err)
	}
	if err = store.Update(a.ID, "", false, true); err != nil {
		t.Fatal(err)
	}
	if _, err = app.artifactRootLocked(original); err == nil {
		t.Fatal("revoked project readable")
	}
	if app.runtimePreviewScopeCurrent("nonce", app.companyURL, a.Path, epoch) {
		t.Fatal("stale authorization")
	}
	if !app.runtimePreviewScopeCurrent("nonce", app.companyURL, b.Path, epoch) {
		t.Fatal("other project lost authorization")
	}
}

func TestProjectRelocationAndRevocationRejectActiveOverlappingRoots(t *testing.T) {
	root := t.TempDir()
	child := filepath.Join(root, "child")
	if err := os.Mkdir(child, 0700); err != nil {
		t.Fatal(err)
	}
	catalog := companyprojects.Catalog{Projects: map[string]companyprojects.Project{"A": {ID: "A", Path: root}}, Threads: map[string]string{"thread-a": "A"}}
	for _, status := range []string{"running", "cancel_requested", "unknown"} {
		raw, _ := json.Marshal(map[string]any{"active_tasks": []map[string]string{{"thread_id": "thread-a", "status": status}}})
		if err := checkProjectIdle(raw, catalog, child); err == nil {
			t.Fatal("allowed relocation while", status)
		}
	}
	if err := checkProjectIdle(json.RawMessage(`{"active_tasks":[{"thread_id":"thread-a","status":"completed"}]}`), catalog, child); err != nil {
		t.Fatal(err)
	}
}

func TestProjectLocalArtifactAllowsNativeFilename(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("colon is a POSIX filename character")
	}
	app := startupTestApp(t)
	app.projectSupported = true
	store, err := app.projectStoreLocked(app.companyURL)
	if err != nil {
		t.Fatal(err)
	}
	project, err := store.Register(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	if err := store.Bind("thr_target", project.ID); err != nil {
		t.Fatal(err)
	}
	name := "report:final.txt"
	original := filepath.Join(project.Path, name)
	if err := os.WriteFile(original, []byte("source"), 0600); err != nil {
		t.Fatal(err)
	}
	content, err := companyprojects.ReadFile(project.Path, name)
	if err != nil {
		t.Fatal(err)
	}
	resolved, err := app.resolveArtifactPathLocked(original)
	if err != nil || resolved != original {
		t.Fatal(resolved, err)
	}
	if opened, err := checkedRuntimeArtifact(project.Path, resolved, content.SHA256, false); err != nil || opened != original {
		t.Fatal(opened, err)
	}
	result, err := app.transferRuntimeArtifact("nonce", app.companyURL, "import_attachment", forwardParams(t, map[string]string{"path": original, "sha256": content.SHA256}))
	if err != nil {
		t.Fatal(err)
	}
	if data, err := os.ReadFile(result.(runtimeForwardFile).Path); err != nil || string(data) != "source" {
		t.Fatal(string(data), err)
	}
	if err := store.Update(project.ID, "", false, true); err != nil {
		t.Fatal(err)
	}
	if _, err := app.resolveArtifactPathLocked(original); err == nil {
		t.Fatal("revoked directory was still authorized")
	}
}

func TestTimerUsesApprovedProjectWithoutChangingActiveProject(t *testing.T) {
	var selected string
	requests := 0
	app := startupTestApp(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/api/company-runtime/capabilities" {
			_, _ = w.Write([]byte(`{"protocol_version":1,"features":["checkpoint_batches","multi_project_v1","desktop_schedules_v1"]}`))
			return
		}
		if r.URL.Path != "/api/company-runtime/projects/"+selected+"/threads" {
			t.Error("unexpected request", r.URL.Path)
		}
		requests++
		_, _ = w.Write([]byte(`{}`))
	}))
	defer func() { app.companyMu.Lock(); app.stopCompanyRuntimeLocked(); app.companyMu.Unlock() }()
	store, err := app.scheduleStore("nonce", app.companyURL)
	if err != nil {
		t.Fatal(err)
	}
	project, err := store.Register(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	selected = project.ID
	active, err := store.Register(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	job := companyprojects.Schedule{CronID: "report", BindingID: "binding", ProjectID: project.ID, AgentID: "expert", Prompt: "Summarize the approved report"}
	if err := store.ApproveSchedule(job); err != nil {
		t.Fatal(err)
	}
	due := json.RawMessage(`{"cron_id":"report","binding_id":"binding","task_id":"sjob_123","thread_id":"timer_binding","text":"substituted","project_root":"/other"}`)
	prepared, err := app.scheduledStartParams("nonce", app.companyURL, due)
	if err != nil {
		t.Fatal(err)
	}
	params, err := app.projectStartParamsLocked("nonce", app.companyURL, prepared)
	if err != nil {
		t.Fatal(err)
	}
	var decoded map[string]any
	if json.Unmarshal(params, &decoded) != nil || decoded["text"] != job.Prompt || decoded["project_root"] != project.Path || store.Snapshot().Current != active.ID || requests != 1 {
		t.Fatal("incorrect scheduled project", decoded)
	}
	if _, _, _, ok := parseRuntimeEvent("desktop:runtime:nonce:1:scheduled_start:%7B%7D", "nonce"); ok {
		t.Fatal("timer worker exposed to webview")
	}
	if _, err = app.performRuntimeAction("nonce", app.companyURL, "start", prepared); err == nil || err.Error() != "invalid_schedule_occurrence" {
		t.Fatal("reserved timer identity accepted from manual start", err)
	}
	if _, err = store.Relocate(project.ID, t.TempDir()); err != nil {
		t.Fatal(err)
	}
	if _, err = app.scheduledStartParams("nonce", app.companyURL, due); err == nil || err.Error() != "schedule_not_approved" {
		t.Fatal("old timer followed a changed directory", err)
	}
}

func TestTimerPreStartFailureReportsErrorReceipt(t *testing.T) {
	var reported []map[string]string
	var projectID string
	var threadCreateStatus int
	app := startupTestApp(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/api/company-runtime/capabilities":
			_, _ = w.Write([]byte(`{"protocol_version":1,"features":["checkpoint_batches","multi_project_v1","desktop_schedules_v1"]}`))
		case "/api/company-runtime/schedules/due":
			_, _ = w.Write([]byte(`[{"cron_id":"report","binding_id":"binding","task_id":"sjob_prestart","thread_id":"timer_binding"}]`))
		case "/api/company-runtime/schedules/report":
			var body map[string]string
			_ = json.NewDecoder(r.Body).Decode(&body)
			reported = append(reported, body)
			_, _ = w.Write([]byte(`{"ok":true}`))
		case "/api/company-runtime/projects/" + projectID + "/threads":
			w.WriteHeader(threadCreateStatus)
			if threadCreateStatus == http.StatusForbidden {
				_, _ = w.Write([]byte(`{"error":{"code":"EXPERT_NOT_ASSIGNED"}}`))
				return
			}
			_, _ = w.Write([]byte(`{}`))
		default:
			t.Error("unexpected request", r.URL.Path)
		}
	}))
	defer func() { app.companyMu.Lock(); app.stopCompanyRuntimeLocked(); app.companyMu.Unlock() }()

	store, err := app.scheduleStore("nonce", app.companyURL)
	if err != nil {
		t.Fatal(err)
	}
	dir := t.TempDir()
	project, err := store.Register(dir)
	if err != nil {
		t.Fatal(err)
	}
	projectID = project.ID
	if err := store.ApproveSchedule(companyprojects.Schedule{
		CronID:    "report",
		BindingID: "binding",
		ProjectID: project.ID,
		AgentID:   "expert",
		Prompt:    "Run check",
	}); err != nil {
		t.Fatal(err)
	}

	// Deterministic server pre-start rejection: EXPERT_NOT_ASSIGNED -> reports error receipt.
	threadCreateStatus = http.StatusForbidden
	if !app.pollDesktopSchedulesOnce("nonce", app.companyURL) {
		t.Fatal("expected poll loop to stay active")
	}
	if len(reported) != 1 || reported[0]["task_id"] != "sjob_prestart" || reported[0]["status"] != "error" {
		t.Fatalf("expected error receipt on EXPERT_NOT_ASSIGNED, got %+v", reported)
	}

	// Missing local project directory before Python runtime start -> also reports error receipt.
	threadCreateStatus = http.StatusOK
	if err := os.RemoveAll(dir); err != nil {
		t.Fatal(err)
	}
	reported = nil
	if !app.pollDesktopSchedulesOnce("nonce", app.companyURL) {
		t.Fatal("expected poll loop to stay active")
	}
	if len(reported) != 1 || reported[0]["task_id"] != "sjob_prestart" || reported[0]["status"] != "error" {
		t.Fatalf("expected error receipt on directory_unavailable, got %+v", reported)
	}
}
