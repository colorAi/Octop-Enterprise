package main

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"net/url"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"time"

	"octop.desktop/internal/company"
	"octop.desktop/internal/companyprojects"
)

const workspaceEventPrefix = "desktop:workspace:"

// Wails v3.0.0-beta.13 returns this private CFD error on Windows cancellation;
// other platforms return an empty path. Keep the same no-selection contract.
func directorySelection(path string, err error) (string, error) {
	if err != nil && err.Error() == "cancelled by user" {
		return "", nil
	}
	return path, err
}

// Persist only the native folder choice, scoped to the authenticated server and
// owner. Device credentials and grant IDs are freshly issued for every session.
func workspaceSettingsPath(base string, owner int64, installation string) string {
	sum := sha256.Sum256([]byte(fmt.Sprintf("%s\x00%d\x00%s", base, owner, installation)))
	return filepath.Join(octopHome(), "workspaces", hex.EncodeToString(sum[:])+".json")
}

func readWorkspace(base string, owner int64, installation string) string {
	var saved struct {
		Path string `json:"path"`
	}
	data, err := os.ReadFile(workspaceSettingsPath(base, owner, installation))
	if err != nil || json.Unmarshal(data, &saved) != nil {
		return ""
	}
	return saved.Path
}

func workspaceRuntimeAuthorized(base string, owner int64, installation string) bool {
	var saved struct {
		RuntimeAuthorized bool `json:"runtime_authorized"`
	}
	data, err := os.ReadFile(workspaceSettingsPath(base, owner, installation))
	return err == nil && json.Unmarshal(data, &saved) == nil && saved.RuntimeAuthorized
}

func saveWorkspace(base string, owner int64, installation, path string) error {
	name := workspaceSettingsPath(base, owner, installation)
	if err := os.MkdirAll(filepath.Dir(name), 0o700); err != nil {
		return err
	}
	data, _ := json.Marshal(struct {
		Path              string `json:"path"`
		RuntimeAuthorized bool   `json:"runtime_authorized"`
	}{path, path != ""})
	return os.WriteFile(name, data, 0o600)
}

// Read b5 consent only for this account. New installations choose their first
// project in the native dialog. A migrated grant belongs to the project catalog.
func (a *App) readLegacyWorkspaceLocked(base string, owner int64, installation string) error {
	path := readWorkspace(base, owner, installation)
	if path == "" {
		return nil
	}
	store, err := companyprojects.Open(filepath.Join(companyStateDir(base, owner, installation), "projects.json"))
	if err != nil {
		return err
	}
	if store.Snapshot().LegacyGrantMigrated {
		return nil
	}
	a.workspacePath = path
	if !workspaceRuntimeAuthorized(base, owner, installation) {
		a.workspaceError = "runtime_authorization_required"
	} else if root, err := filepath.EvalSymlinks(path); err != nil {
		a.workspaceError = "directory_unavailable"
	} else if info, err := os.Stat(root); err != nil || !info.IsDir() || validateProjectDestination(root) != nil {
		a.workspaceError = "directory_unavailable"
	} else {
		a.workspacePath = root
	}
	return nil
}

type workspaceState struct {
	State    string         `json:"state"`
	DeviceID string         `json:"device_id"`
	Owner    int64          `json:"owner_user_id"`
	Path     string         `json:"path"`
	Grant    *company.Grant `json:"grant"`
	Error    string         `json:"error,omitempty"`
}

func (a *App) workspaceStateLocked() workspaceState {
	s := a.company.Status()
	return workspaceState{s.State, s.DeviceID, s.OwnerUserID, a.workspacePath, a.workspaceGrant, a.workspaceError}
}

func parseWorkspaceEvent(name, nonce string) (id, action, code string, ok bool) {
	if nonce == "" || len(name) > 512 {
		return
	}
	parts := strings.Split(strings.TrimPrefix(name, workspaceEventPrefix), ":")
	if !strings.HasPrefix(name, workspaceEventPrefix) || len(parts) != 4 || parts[0] != nonce {
		return
	}
	if len(parts[1]) == 0 || len(parts[1]) > 32 || strings.IndexFunc(parts[1], func(r rune) bool { return r < '0' || r > '9' }) >= 0 {
		return
	}
	id, action = parts[1], parts[2]
	switch action {
	case "status", "choose", "clear", "disconnect":
		ok = parts[3] == ""
	case "pair":
		code, _ = url.QueryUnescape(parts[3])
		ok = strings.HasPrefix(code, "octop-pair.") && len(code) <= 128
	}
	return
}

func (a *App) dispatchWorkspaceEvent(name string) {
	a.companyMu.Lock()
	nonce, base := a.workspaceNonce, a.companyURL
	id, action, code, ok := parseWorkspaceEvent(name, nonce)
	a.companyMu.Unlock()
	if !ok || base == "" {
		return
	}
	// Native directory dialogs run asynchronously; status remains available while
	// one is open. No script can supply a filesystem path to this bridge.
	go func() {
		var err error
		if action != "status" {
			if !a.workspaceBusy.CompareAndSwap(false, true) {
				err = errors.New("busy")
			} else {
				defer a.workspaceBusy.Store(false)
				err = a.performWorkspaceAction(nonce, base, action, code)
			}
		}
		a.companyMu.Lock()
		defer a.companyMu.Unlock()
		if a.workspaceNonce != nonce || a.companyURL != base {
			return
		}
		payload := map[string]any{"id": id, "state": a.workspaceStateLocked()}
		if err != nil {
			payload["error"] = err.Error()
		}
		data, _ := json.Marshal(payload)
		a.window.ExecJS(`(function(origin,nonce,result){if(location.origin===origin)window.__octopWorkspaceReply?.(nonce,result);})(` + jsonString(a.companyPageOriginLocked()) + `,` + jsonString(nonce) + `,` + string(data) + `)`)
	}()
}

func (a *App) performWorkspaceAction(nonce, base, action, code string) error {
	a.companyMu.Lock()
	if a.workspaceNonce != nonce || a.companyURL != base {
		a.companyMu.Unlock()
		return errors.New("session_changed")
	}
	if (action == "choose" || action == "clear") && (!a.projectCapabilitiesKnown || a.projectSupported) {
		a.companyMu.Unlock()
		return errors.New("project_runtime_required")
	}
	client := a.company
	if action == "disconnect" || action == "pair" {
		a.stopCompanyRuntimeLocked()
		client.Close(true)
		client = company.NewClient()
		a.company = client
		a.workspacePath, a.workspaceError, a.workspaceGrant = "", "", nil
	}
	a.companyMu.Unlock()
	if action == "disconnect" {
		return nil
	}
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	if action == "pair" {
		name, _ := os.Hostname()
		if name == "" || len(name) > 80 {
			name = "Octop desktop"
		}
		if err := client.Pair(ctx, base, code, name, runtime.GOOS); err != nil {
			return errors.New("connection_failed")
		}
		a.companyMu.Lock()
		defer a.companyMu.Unlock()
		if a.company != client || a.workspaceNonce != nonce {
			client.Close(true)
			return errors.New("session_changed")
		}
		return a.readLegacyWorkspaceLocked(base, client.Status().OwnerUserID, client.Status().InstallationID)
	}
	if client.Status().State != "online" {
		return errors.New("device_offline")
	}
	path := ""
	if action == "choose" {
		var err error
		title := "授权本地任务 · 终端使用当前系统用户权限（工作目录非沙箱）"
		if a.store.get().Locale == LocaleEN {
			title = "Authorize local tasks · Terminal uses your OS account permissions (not sandboxed)"
		}
		path, err = directorySelection(a.app.Dialog.OpenFile().SetTitle(title).CanChooseFiles(false).CanChooseDirectories(true).ResolvesAliases(true).AttachToWindow(a.window).PromptForSingleSelection())
		if err != nil {
			return errors.New("directory_unavailable")
		}
		if path == "" {
			return nil
		}
	}
	a.companyMu.Lock()
	defer a.companyMu.Unlock()
	if a.company != client || a.workspaceNonce != nonce {
		return errors.New("session_changed")
	}
	if !a.projectCapabilitiesKnown || a.projectSupported {
		return errors.New("project_runtime_required")
	}
	if client.Status().State != "online" {
		return errors.New("device_offline")
	}
	// Dialogs can remain open longer than network requests.
	ctx, cancel = context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	var grant *company.Grant
	if path != "" {
		g, err := client.AddGrant(ctx, path, true, true)
		if err != nil {
			return errors.New("directory_unavailable")
		}
		grant = &g
	}
	if err := saveWorkspace(base, client.Status().OwnerUserID, client.Status().InstallationID, path); err != nil {
		if grant != nil {
			_ = client.RevokeGrant(ctx, grant.ID)
		}
		return errors.New("save_failed")
	}
	a.stopCompanyRuntimeLocked()
	old := a.workspaceGrant
	a.workspacePath, a.workspaceGrant, a.workspaceError = path, grant, ""
	if old != nil {
		_ = client.RevokeGrant(ctx, old.ID)
	}
	return nil
}
