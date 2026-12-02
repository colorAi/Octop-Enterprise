package main

import (
	"archive/zip"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"octop.desktop/internal/companyruntime"
)

func TestRuntimeIPCRejectsStaleAndUnsupportedRequests(t *testing.T) {
	valid := "desktop:runtime:session:2:start:" + url.QueryEscape(`{"thread_id":"t","text":"你好: test"}`)
	id, method, params, ok := parseRuntimeEvent(valid, "session")
	if !ok || id != "2" || method != "start" || !json.Valid(params) {
		t.Fatal("valid request rejected")
	}
	for _, bad := range []string{strings.Replace(valid, "session", "old", 1), "desktop:runtime:session:2:initialize:%7B%7D", "desktop:runtime:session:2:execute:%7B%7D", "desktop:runtime:session:2:start:[]", "desktop:runtime:session:abc:status:%7B%7D"} {
		if _, _, _, ok := parseRuntimeEvent(bad, "session"); ok {
			t.Fatalf("accepted %s", bad)
		}
	}
	if _, _, _, ok := parseRuntimeEvent(valid, ""); ok {
		t.Fatal("uninitialized nonce accepted")
	}
	for _, action := range []string{"steer", "steer_remove"} {
		request := "desktop:runtime:session:3:" + action + ":" + url.QueryEscape(`{"thread_id":"t","expected_turn_id":"turn"}`)
		if _, got, _, ok := parseRuntimeEvent(request, "session"); !ok || got != action {
			t.Fatalf("steer request rejected: %s", action)
		}
		if _, _, _, ok := parseRuntimeEvent(request, "old-session"); ok {
			t.Fatal("steer request accepted after account change")
		}
	}
}
func TestCompanyRuntimeAccountDirectoriesAreIsolated(t *testing.T) {
	t.Setenv("OCTOP_HOME", t.TempDir())
	a := companyStateDir("https://one", 1, "test-installation")
	if a == companyStateDir("https://one", 1, "different-installation") || a == companyStateDir("https://one", 2, "test-installation") || a == companyStateDir("https://two", 1, "test-installation") || strings.Contains(a, filepath.Join(".octop", "portable")) {
		t.Fatal("runtime state crossed account/company scope")
	}
}
func TestOldFolderPermissionDoesNotGrantTerminalExecution(t *testing.T) {
	t.Setenv("OCTOP_HOME", t.TempDir())
	name := workspaceSettingsPath("https://one", 1, "test-installation")
	_ = os.MkdirAll(filepath.Dir(name), 0700)
	_ = os.WriteFile(name, []byte(`{"path":"/old"}`), 0600)
	if readWorkspace("https://one", 1, "test-installation") != "/old" || workspaceRuntimeAuthorized("https://one", 1, "test-installation") {
		t.Fatal("legacy folder consent was expanded")
	}
	if err := saveWorkspace("https://one", 1, "test-installation", "/new"); err != nil {
		t.Fatal(err)
	}
	if !workspaceRuntimeAuthorized("https://one", 1, "test-installation") {
		t.Fatal("explicit new authorization not saved")
	}
}
func TestCompanyPayloadFailsClosedWithoutManifestOrWithArchiveLinks(t *testing.T) {
	if validateCompanyRuntime(t.TempDir()) == nil {
		t.Fatal("missing manifest accepted")
	}
	name := filepath.Join(t.TempDir(), "payload.zip")
	out, _ := os.Create(name)
	z := zip.NewWriter(out)
	header := &zip.FileHeader{Name: "root/runtime/python"}
	header.SetMode(os.ModeSymlink | 0755)
	f, _ := z.CreateHeader(header)
	_, _ = f.Write([]byte("/outside"))
	_ = z.Close()
	_ = out.Close()
	if verifyCompanyZip(name) == nil {
		t.Fatal("archive symlink accepted")
	}
}

func TestHistoryArtifactRequiresAuthorizedDirectoryAndMatchingBytes(t *testing.T) {
	root := t.TempDir()
	file := filepath.Join(root, "result.txt")
	_ = os.WriteFile(file, []byte("result"), 0600)
	hash := sha256.Sum256([]byte("result"))
	digest := hex.EncodeToString(hash[:])
	if _, err := checkedRuntimeArtifact(root, file, digest, false); err != nil {
		t.Fatal(err)
	}
	if _, err := checkedRuntimeArtifact(root, file, "", false); err == nil {
		t.Fatal("unverified history file accepted")
	}
	outside := filepath.Join(t.TempDir(), "private.txt")
	_ = os.WriteFile(outside, []byte("result"), 0600)
	if _, err := checkedRuntimeArtifact(root, outside, digest, false); err == nil {
		t.Fatal("file outside current account grant accepted")
	}
	_ = os.WriteFile(file, []byte("changed"), 0600)
	if _, err := checkedRuntimeArtifact(root, file, digest, false); err == nil {
		t.Fatal("changed history artifact accepted")
	}
}

func TestSleepGuardTracksActiveLocalTasksAndManualSetting(t *testing.T) {
	t.Setenv("OCTOP_HOME", t.TempDir())
	stopped := 0
	started := 0
	guard := &sleepGuard{
		startFn: func() (func(), error) {
			started++
			return func() { stopped++ }, nil
		},
	}
	store := &settingsStore{cur: Settings{PreventSleep: false}}
	app := &App{
		store:          store,
		sleep:          guard,
		workspaceNonce: "nonce",
		companyURL:     "https://company.example.com",
	}

	app.companyMu.Lock()
	app.markRuntimeThreadActiveLocked("thread-1")
	app.markRuntimeThreadActiveLocked("thread-2")
	app.companyMu.Unlock()
	if !guard.active() || started != 1 {
		t.Fatalf("expected sleepGuard active for threads (active=%v started=%d)", guard.active(), started)
	}
	app.deliverRuntimeEvent(app.companyRuntime, "nonce", "https://company.example.com", 0, companyRuntimeMessageForTest("done", "thread-1"))
	if !guard.active() {
		t.Fatal("sleepGuard should stay active while thread-2 is still running")
	}

	app.deliverRuntimeEvent(app.companyRuntime, "nonce", "https://company.example.com", 0, companyRuntimeMessageForTest("done", "thread-2"))
	if guard.active() || stopped != 1 {
		t.Fatalf("expected sleepGuard released after all tasks done (active=%v stopped=%d)", guard.active(), stopped)
	}

	app.companyMu.Lock()
	app.markRuntimeThreadActiveLocked("thread-3")
	store.cur.PreventSleep = false
	app.syncSleepGuardLocked()
	if !guard.active() {
		app.companyMu.Unlock()
		t.Fatal("expected sleepGuard to stay active while task thread-3 runs even when PreventSleep=false")
	}
	app.stopCompanyRuntimeLocked()
	app.companyMu.Unlock()
	if guard.active() {
		t.Fatal("expected stopCompanyRuntimeLocked to release task sleepGuard")
	}

	app.companyMu.Lock()
	store.cur.PreventSleep = true
	app.markRuntimeThreadActiveLocked("thread-4")
	app.markRuntimeThreadDoneLocked("thread-4")
	app.companyMu.Unlock()
	if !guard.active() {
		t.Fatal("expected manual PreventSleep=true to remain active after tasks finish")
	}
}

func TestSleepGuardDoesNotResurrectFastFinishingTask(t *testing.T) {
	t.Setenv("OCTOP_HOME", t.TempDir())
	stopped := 0
	started := 0
	guard := &sleepGuard{
		startFn: func() (func(), error) {
			started++
			return func() { stopped++ }, nil
		},
	}
	store := &settingsStore{cur: Settings{PreventSleep: false}}
	app := &App{
		store:          store,
		sleep:          guard,
		workspaceNonce: "nonce",
		companyURL:     "https://company.example.com",
	}

	// Simulate fast completion: done event arrives BEFORE start RPC confirmation runs.
	worker := &companyruntime.Process{}
	app.companyRuntime = worker
	app.deliverRuntimeEvent(worker, "nonce", app.companyURL, 0, companyruntime.Message{
		Event:    "done",
		ThreadID: "thread-fast",
		TaskID:   "task-fast",
	})
	app.confirmRuntimeStart(worker, "task-fast", "thread-fast")
	if guard.active() || started != 0 {
		t.Fatalf("late start confirmation resurrected finished task (active=%v started=%d)", guard.active(), started)
	}

	// steer turn.ended must not activate sleepGuard either.
	app.deliverRuntimeEvent(worker, "nonce", app.companyURL, 0, companyruntime.Message{
		Event:    "steer",
		ThreadID: "thread-fast",
		TaskID:   "task-fast-2",
		Frame:    json.RawMessage(`{"type":"turn.ended","failed":false}`),
	})
	if guard.active() {
		t.Fatal("steer turn.ended unexpectedly activated sleepGuard")
	}

	exit := companyruntime.Message{Event: "runtime_exit"}
	app.deliverRuntimeEvent(worker, "nonce", app.companyURL, 0, exit)
	app.confirmRuntimeStart(worker, "task-fast", "thread-fast")
	if guard.active() || started != 0 {
		t.Fatal("an acknowledgement from an exited worker reacquired the sleep guard")
	}

	// A replacement may reuse the same account, thread and account epoch.
	next := &companyruntime.Process{}
	app.companyRuntime = next
	app.confirmRuntimeStart(next, "task-next", "thread-fast")
	app.deliverRuntimeEvent(worker, "nonce", app.companyURL, 0, exit)
	if !guard.active() || started != 1 {
		t.Fatalf("expected sleepGuard active for task-next (active=%v started=%d)", guard.active(), started)
	}
	app.deliverRuntimeEvent(next, "nonce", app.companyURL, 0, companyruntime.Message{
		Event:    "done",
		ThreadID: "thread-fast",
		TaskID:   "task-next",
	})
	if guard.active() || stopped != 1 {
		t.Fatalf("expected sleepGuard released after task-next done (active=%v stopped=%d)", guard.active(), stopped)
	}
}

func companyRuntimeMessageForTest(event, threadID string) companyruntime.Message {
	return companyruntime.Message{Event: event, ThreadID: threadID}
}
