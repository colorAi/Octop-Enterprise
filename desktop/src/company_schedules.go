package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"time"

	"octop.desktop/internal/companyprojects"
)

func (a *App) scheduleStore(nonce, base string) (*companyprojects.Store, error) {
	a.companyMu.Lock()
	defer a.companyMu.Unlock()
	if a.workspaceNonce != nonce || a.companyURL != base || a.company == nil || a.company.Status().State != "online" {
		return nil, errors.New("device_offline")
	}
	return a.projectStoreLocked(base)
}

func (a *App) bindDesktopSchedule(nonce, base string, raw json.RawMessage) error {
	var job companyprojects.Schedule
	if json.Unmarshal(raw, &job) != nil || !forwardMediaID.MatchString(job.CronID) || !forwardMediaID.MatchString(job.AgentID) || job.Prompt == "" {
		return errors.New("invalid_schedule")
	}
	store, err := a.scheduleStore(nonce, base)
	if err != nil {
		return err
	}
	project, err := store.ForID(job.ProjectID)
	if err != nil {
		return err
	}
	// Display the actual project and instructions in a native dialog. A web page
	// cannot grant itself recurring background access by invoking the bridge.
	if a.app == nil || a.window == nil {
		return errors.New("schedule_confirmation_required")
	}
	confirmed := make(chan bool, 1)
	title, cancelLabel, approve := "允许这台电脑定时运行任务？", "取消", "授权运行"
	if a.store != nil && a.store.get().Locale == LocaleEN {
		title, cancelLabel, approve = "Allow this computer to run this scheduled task?", "Cancel", "Authorize"
	}
	dialog := a.app.Dialog.Question().AttachToWindow(a.window).SetTitle(title)
	dialog.SetMessage(fmt.Sprintf("%s\n%s\n\n%s\n\n%s", project.Name, project.Path, job.Trigger, job.Prompt))
	dialog.AddButton(cancelLabel).SetAsCancel().SetAsDefault().OnClick(func() { confirmed <- false })
	dialog.AddButton(approve).OnClick(func() { confirmed <- true })
	dialog.Show()
	select {
	case ok := <-confirmed:
		if !ok {
			return errors.New("schedule_authorization_cancelled")
		}
	case <-time.After(4 * time.Minute):
		return errors.New("schedule_confirmation_expired")
	}
	a.projectTaskMu.Lock()
	defer a.projectTaskMu.Unlock()
	current, err := a.scheduleStore(nonce, base)
	if err != nil {
		return err
	}
	if current != store {
		return errors.New("session_changed")
	}
	verified, err := store.ForID(project.ID)
	if err != nil {
		return err
	}
	if verified.Path != project.Path || verified.Revision != project.Revision {
		return errors.New("project_directory_changed")
	}
	browser, err := a.prepareProjectBrowser(nonce, base)
	if err != nil {
		return err
	}
	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()
	if _, err = browser.Project(ctx, "register", project, nil); err != nil {
		return err
	}
	job.BindingID, err = browser.BindSchedule(ctx, job)
	if err != nil {
		return err
	}
	current, err = a.scheduleStore(nonce, base)
	if err == nil && current == store {
		err = store.ApproveSchedule(job)
		if err == nil {
			return nil
		}
	}
	_ = browser.RevokeSchedule(ctx, job.CronID, job.BindingID)
	if err != nil {
		return err
	}
	return errors.New("session_changed")
}

func isDeterministicScheduleStartFailure(err error) bool {
	if err == nil {
		return false
	}
	msg := err.Error()
	switch msg {
	case "schedule_not_approved",
		"project_authorization_required",
		"project_not_found",
		"project_directory_changed",
		"directory_unavailable",
		"runtime_data_must_be_outside_project",
		"invalid_schedule_occurrence",
		"thread_project_conflict",
		"thread_project_missing",
		"EXPERT_NOT_ASSIGNED",
		"AGENT_NOT_FOUND",
		"FORBIDDEN",
		"NOT_FOUND":
		return true
	}
	return strings.HasPrefix(msg, "company_service_4") && msg != "company_service_429"
}

// Poll independently of the visible page. Unpaired desktops and accounts
// without any local timer approvals do not poll the server.
func (a *App) watchDesktopSchedules(nonce, base string) {
	ticker := time.NewTicker(15 * time.Second)
	defer ticker.Stop()
	for range ticker.C {
		if !a.pollDesktopSchedulesOnce(nonce, base) {
			return
		}
	}
}

func (a *App) pollDesktopSchedulesOnce(nonce, base string) bool {
	a.companyMu.Lock()
	current := a.workspaceNonce == nonce && a.companyURL == base
	a.companyMu.Unlock()
	if !current {
		return false
	}
	store, err := a.scheduleStore(nonce, base)
	if err != nil {
		return true
	}
	jobs := store.Snapshot().Schedules
	if len(jobs) == 0 {
		return true
	}
	browser, err := a.prepareProjectBrowser(nonce, base)
	if err != nil {
		return true
	}
	for _, job := range jobs {
		if job.Revoked {
			if err := browser.RevokeSchedule(context.Background(), job.CronID, job.BindingID); err == nil {
				_ = store.ForgetSchedule(job.CronID, job.BindingID)
			}
		}
	}
	due, err := browser.DueSchedules(context.Background())
	if err != nil {
		return true
	}
	for _, occurrence := range due {
		wire, _ := json.Marshal(occurrence)
		_, err := a.performRuntimeAction(nonce, base, "scheduled_start", wire)
		if err == nil {
			continue
		}
		if err.Error() == "schedule_not_approved" || err.Error() == "project_authorization_required" {
			_ = browser.RevokeSchedule(context.Background(), occurrence.CronID, occurrence.BindingID)
		}
		if isDeterministicScheduleStartFailure(err) {
			_ = browser.ReportSchedule(context.Background(), occurrence.TaskID, "error")
		}
	}
	return true
}

// Caller holds projectTaskMu through creation and task acquisition, the same
// lock used by native project revocation. Paths come only from the local store.
func (a *App) scheduledStartParams(nonce, base string, raw json.RawMessage) (json.RawMessage, error) {
	var due companyprojects.DueSchedule
	if json.Unmarshal(raw, &due) != nil {
		return nil, errors.New("invalid_schedule_occurrence")
	}
	store, err := a.scheduleStore(nonce, base)
	if err != nil {
		return nil, err
	}
	job, err := store.ScheduledTask(due)
	if err != nil {
		return nil, err
	}
	project, err := store.ForID(job.ProjectID)
	if err != nil {
		return nil, err
	}
	browser, err := a.prepareProjectBrowser(nonce, base)
	if err != nil {
		return nil, err
	}
	if store.Snapshot().Threads[due.ThreadID] != job.ProjectID {
		ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
		defer cancel()
		_, err = browser.Project(ctx, "create", project, map[string]any{"agent_id": job.AgentID, "thread_id": due.ThreadID, "title": ""})
		if err != nil {
			return nil, err
		}
		if err = store.Bind(due.ThreadID, job.ProjectID); err != nil {
			return nil, err
		}
	}
	params := map[string]any{"task_id": due.TaskID, "thread_id": due.ThreadID, "agent_id": job.AgentID, "text": job.Prompt}
	if job.Model != "" {
		params["model"] = job.Model
	}
	return json.Marshal(params)
}
