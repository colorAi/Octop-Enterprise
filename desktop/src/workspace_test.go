package main

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"runtime"
	"testing"
	"time"

	"github.com/coder/websocket"
	"github.com/coder/websocket/wsjson"
	"octop.desktop/internal/company"
	"octop.desktop/internal/companyprojects"
)

func TestDirectorySelectionTreatsNativeCancellationAsNoSelection(t *testing.T) {
	selected := t.TempDir()
	for _, tc := range []struct {
		name string
		path string
		err  error
		want string
	}{
		{name: "Windows cancel", err: errors.New("cancelled by user")},
		{name: "empty selection"},
		{name: "selected folder", path: selected, want: selected},
	} {
		t.Run(tc.name, func(t *testing.T) {
			path, err := directorySelection(tc.path, tc.err)
			if err != nil || path != tc.want {
				t.Fatalf("selection = %q, %v; want %q without an error", path, err, tc.want)
			}
		})
	}
}

func TestDirectorySelectionPreservesRealDialogFailures(t *testing.T) {
	for _, failure := range []error{os.ErrPermission, errors.New("dialog unavailable"), context.Canceled} {
		_, err := directorySelection("", failure)
		if !errors.Is(err, failure) {
			t.Fatalf("dialog failure was treated as a user cancellation: %v", failure)
		}
	}
}

func TestWorkspaceSettingsScopedToCompanyAndOwner(t *testing.T) {
	t.Setenv("OCTOP_HOME", t.TempDir())
	folder := filepath.Join(t.TempDir(), "工作资料")
	if err := saveWorkspace("http://company.test", 7, "test-installation", folder); err != nil {
		t.Fatal(err)
	}
	if readWorkspace("http://company.test", 7, "test-installation") != folder {
		t.Fatal("saved folder was lost")
	}
	if readWorkspace("http://company.test", 8, "test-installation") != "" || readWorkspace("http://other.test", 7, "test-installation") != "" {
		t.Fatal("folder leaked across accounts or servers")
	}
	if err := saveWorkspace("http://company.test", 7, "test-installation", ""); err != nil {
		t.Fatal(err)
	}
	if readWorkspace("http://company.test", 7, "test-installation") != "" {
		t.Fatal("removed folder was restored")
	}
}

func TestClearedOrMigratedWorkspaceStaysClearedOnLogin(t *testing.T) {
	t.Setenv("OCTOP_HOME", t.TempDir())
	base := "https://company.test"
	app := &App{}
	if err := saveWorkspace(base, 7, "test-installation", ""); err != nil {
		t.Fatal(err)
	}
	if err := app.readLegacyWorkspaceLocked(base, 7, "test-installation"); err != nil || app.workspacePath != "" {
		t.Fatal("cleared workspace restored", err)
	}
	root := t.TempDir()
	if err := saveWorkspace(base, 7, "test-installation", root); err != nil {
		t.Fatal(err)
	}
	store, err := companyprojects.Open(filepath.Join(companyStateDir(base, 7, "test-installation"), "projects.json"))
	if err != nil {
		t.Fatal(err)
	}
	if err := store.MigrateLegacyReceipts(nil, root); err != nil {
		t.Fatal(err)
	}
	if err := app.readLegacyWorkspaceLocked(base, 7, "test-installation"); err != nil || app.workspacePath != "" {
		t.Fatal("migrated grant restored on login", err)
	}
}

func TestWorkspaceBridgeRejectsWrongNonceAndArbitraryPaths(t *testing.T) {
	for _, name := range []string{
		"desktop:workspace:wrong:1:status:",
		"desktop:workspace:nonce:1:choose:/tmp",
		"desktop:workspace:nonce:1:execute:whoami",
		"desktop:workspace:nonce:1:pair:account-token",
		"desktop:workspace:nonce:1:clear:folder",
	} {
		if _, _, _, ok := parseWorkspaceEvent(name, "nonce"); ok {
			t.Fatalf("accepted %q", name)
		}
	}
	if _, action, code, ok := parseWorkspaceEvent("desktop:workspace:nonce:1:pair:octop-pair.test", "nonce"); !ok || action != "pair" || code != "octop-pair.test" {
		t.Fatal("valid pairing code rejected")
	}
}

func TestWorkspaceReconnectRestoresOnlyMatchingInstallationAndOwner(t *testing.T) {
	if runtime.GOOS != "darwin" && runtime.GOOS != "windows" {
		t.Skip("company desktop platforms")
	}
	t.Setenv("OCTOP_HOME", t.TempDir())
	t.Setenv("HOME", t.TempDir())
	t.Setenv("USERPROFILE", t.TempDir())
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		conn, err := websocket.Accept(w, r, nil)
		if err != nil {
			return
		}
		defer conn.CloseNow()
		ctx, cancel := context.WithTimeout(r.Context(), 10*time.Second)
		defer cancel()
		var hello map[string]any
		if wsjson.Read(ctx, conn, &hello) != nil {
			return
		}
		owner := 7
		installation := "test-installation"
		if hello["credential"] == "octop-pair.reinstalled" {
			installation = "replacement-installation"
		}
		if hello["credential"] == "octop-pair.other" {
			owner = 8
		}
		_ = wsjson.Write(ctx, conn, map[string]any{"type": "ready", "installation_id": installation, "device_id": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", "owner_user_id": owner, "protocol_version": 2, "heartbeat_seconds": 15, "expires_at": time.Now().Add(time.Hour).Unix(), "credential": "octop-device.test"})
		for {
			var frame map[string]any
			if wsjson.Read(ctx, conn, &frame) != nil || frame["type"] == "revoke" {
				return
			}
		}
	}))
	defer server.Close()
	folder := t.TempDir()
	if err := saveWorkspace(server.URL, 7, "test-installation", folder); err != nil {
		t.Fatal(err)
	}
	oldScope := companyStateDir(server.URL, 7, "test-installation")
	oldStore, err := companyprojects.Open(filepath.Join(oldScope, "projects.json"))
	if err != nil {
		t.Fatal(err)
	}
	if _, err = oldStore.Register(folder); err != nil {
		t.Fatal(err)
	}
	pending := filepath.Join("tasks", "saved-task", "task.json")
	if err = os.MkdirAll(filepath.Dir(filepath.Join(oldScope, pending)), 0700); err != nil {
		t.Fatal(err)
	}
	if err = os.WriteFile(filepath.Join(oldScope, pending), []byte("{}"), 0600); err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct {
		code     string
		restored bool
	}{{"octop-pair.same", true}, {"octop-pair.other", false}, {"octop-pair.reinstalled", false}} {
		app := &App{company: company.NewClient(), companyURL: server.URL, workspaceNonce: "nonce"}
		if err := app.performWorkspaceAction("nonce", server.URL, "pair", tc.code); err != nil {
			t.Fatal(err)
		}
		if app.workspaceGrant != nil {
			t.Fatal("issued single-folder grant before capability negotiation")
		}
		if err := app.setProjectModeLocked(false); err != nil {
			t.Fatal(err)
		}
		if !tc.restored && (app.workspaceGrant != nil || app.workspacePath != "") {
			t.Fatal("new owner received an unsolicited single-folder grant")
		}
		if tc.restored {
			canonical, err := filepath.EvalSymlinks(folder)
			if err != nil || app.workspaceGrant == nil || app.workspacePath != canonical || !app.workspaceGrant.Writable || !app.workspaceGrant.AllowCompany {
				t.Fatal("work folder permissions missing")
			}
			if err := app.performWorkspaceAction("nonce", server.URL, "clear", ""); err != nil {
				t.Fatal(err)
			}
			if len(app.company.Grants()) != 0 || readWorkspace(server.URL, 7, "test-installation") != "" {
				t.Fatal("remove did not revoke and forget folder")
			}
			_ = saveWorkspace(server.URL, 7, "test-installation", folder)
		}
		if tc.code == "octop-pair.reinstalled" {
			if err := app.setProjectModeLocked(true); err != nil {
				t.Fatal(err)
			}
			newStore, err := app.projectStoreLocked(server.URL)
			if err != nil || len(newStore.Snapshot().Projects) != 0 {
				t.Fatal("new company inherited a project", err)
			}
			if _, err = os.Stat(filepath.Join(app.projectScope, pending)); !os.IsNotExist(err) {
				t.Fatal("new company inherited a pending receipt", err)
			}
			if _, err = os.Stat(filepath.Join(oldScope, pending)); err != nil {
				t.Fatal("original receipt lost", err)
			}
		}
		app.company.Close(true)
	}
	missing := filepath.Join(folder, "removed-folder")
	_ = saveWorkspace(server.URL, 7, "test-installation", missing)
	app := &App{company: company.NewClient(), companyURL: server.URL, workspaceNonce: "nonce"}
	if err := app.performWorkspaceAction("nonce", server.URL, "pair", "octop-pair.same"); err != nil {
		t.Fatal(err)
	}
	defer app.company.Close(true)
	if app.workspaceError != "directory_unavailable" || app.workspaceGrant != nil || app.workspacePath != missing {
		t.Fatal("missing directory was silently accepted or forgotten")
	}
}

func TestCompanyDefaultsToChinese(t *testing.T) {
	if defaultSettings().Locale != LocaleZH {
		t.Fatal("employee install must default to Chinese")
	}
}
