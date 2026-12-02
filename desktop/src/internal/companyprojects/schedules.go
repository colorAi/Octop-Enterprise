package companyprojects

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"strings"
)

// The employee approves these instructions on this installation. Poll responses
// carry occurrence IDs only; they cannot supply prompts, paths or tool arguments.
type Schedule struct {
	ProjectRevision int    `json:"project_revision,omitempty"`
	CronID          string `json:"cron_id"`
	BindingID       string `json:"binding_id,omitempty"`
	ProjectID       string `json:"project_id"`
	AgentID         string `json:"agent_id"`
	Prompt          string `json:"prompt"`
	Trigger         string `json:"trigger"`
	Model           string `json:"model,omitempty"`
	FreshThread     bool   `json:"fresh_thread"`
	Revoked         bool   `json:"revoked,omitempty"`
}

type DueSchedule struct {
	CronID    string `json:"cron_id"`
	BindingID string `json:"binding_id"`
	TaskID    string `json:"task_id"`
	ThreadID  string `json:"thread_id"`
}

func (s *Store) ApproveSchedule(job Schedule) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if !s.data.Projects[job.ProjectID].Authorized || job.CronID == "" || job.BindingID == "" || job.Prompt == "" || job.Revoked {
		return errors.New("project_authorization_required")
	}
	next := clone(s.data)
	if next.Schedules == nil {
		next.Schedules = make(map[string]Schedule)
	}
	job.ProjectRevision = next.Projects[job.ProjectID].Revision
	next.Schedules[job.CronID] = job
	return s.save(next)
}

func (s *Store) ForgetSchedule(job, binding string) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if current, ok := s.data.Schedules[job]; !ok || current.BindingID != binding {
		return nil
	}
	next := clone(s.data)
	delete(next.Schedules, job)
	return s.save(next)
}

func (s *Store) ScheduledTask(due DueSchedule) (Schedule, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	local, ok := s.data.Schedules[due.CronID]
	if !ok || local.Revoked || local.BindingID != due.BindingID || !s.data.Projects[local.ProjectID].Authorized || s.data.Projects[local.ProjectID].Revision != local.ProjectRevision {
		return Schedule{}, errors.New("schedule_not_approved")
	}
	expected := "timer_" + local.BindingID
	if local.FreshThread {
		expected = "timer_" + strings.TrimPrefix(due.TaskID, "sjob_")
	}
	if !strings.HasPrefix(due.TaskID, "sjob_") || !archiveID.MatchString(due.TaskID) || due.ThreadID != expected {
		return Schedule{}, errors.New("invalid_schedule_occurrence")
	}
	return local, nil
}

func (b *Browser) scheduleRequest(ctx context.Context, method string, args map[string]any, result any) error {
	args["installation_token"] = b.installation
	data, err := json.Marshal(args)
	if err != nil {
		return err
	}
	reply, err := b.request(ctx, "schedules/"+method, data, false)
	if err != nil || result == nil {
		return err
	}
	return json.Unmarshal(reply, result)
}

func (b *Browser) BindSchedule(ctx context.Context, job Schedule) (string, error) {
	var nonce [16]byte
	if _, err := rand.Read(nonce[:]); err != nil {
		return "", err
	}
	args := map[string]any{"approval_id": hex.EncodeToString(nonce[:]), "cron_id": job.CronID, "project_id": job.ProjectID, "agent_id": job.AgentID,
		"prompt": job.Prompt, "trigger": job.Trigger, "fresh_thread": job.FreshThread}
	if job.Model != "" {
		args["model"] = job.Model
	}
	var result struct {
		Binding string `json:"binding_id"`
	}
	err := b.scheduleRequest(ctx, "bind", args, &result)
	return result.Binding, err
}

func (b *Browser) DueSchedules(ctx context.Context) ([]DueSchedule, error) {
	var due []DueSchedule
	err := b.scheduleRequest(ctx, "due", map[string]any{}, &due)
	return due, err
}

func (b *Browser) RevokeSchedule(ctx context.Context, job, binding string) error {
	return b.scheduleRequest(ctx, "revoke", map[string]any{"cron_id": job, "binding_id": binding}, nil)
}

func (b *Browser) ReportSchedule(ctx context.Context, taskID, status string) error {
	return b.scheduleRequest(ctx, "report", map[string]any{"task_id": taskID, "status": status}, nil)
}
