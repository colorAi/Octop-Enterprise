package main

import (
	"os"
	"path/filepath"
	"testing"
)

func TestMediaRequiresMatchingInstallation(t *testing.T) {
	root := t.TempDir()
	sample := filepath.Join(root, "attachment")
	if err := os.WriteFile(sample, []byte("original"), 0600); err != nil {
		t.Fatal(err)
	}
	if _, err := checkMedia(root, "new"); err == nil {
		t.Fatal("accepted existing media without an installation marker")
	}
	if data, err := os.ReadFile(sample); err != nil || string(data) != "original" {
		t.Fatal("existing attachment changed")
	}

	fresh := filepath.Join(t.TempDir(), "media")
	if claimed, err := checkMedia(fresh, "first"); err != nil || claimed {
		t.Fatalf("fresh media: claimed=%v err=%v", claimed, err)
	}
	for i := 0; i < 2; i++ {
		if err := claimMedia(fresh, "first"); err != nil {
			t.Fatal(err)
		}
	}
	if _, err := checkMedia(fresh, "second"); err == nil {
		t.Fatal("accepted media from a different installation")
	}
	if err := claimMedia(fresh, "second"); err == nil {
		t.Fatal("replaced the original installation marker")
	}
	if claimed, err := checkMedia(fresh, "first"); err != nil || !claimed {
		t.Fatalf("original media: claimed=%v err=%v", claimed, err)
	}
}
