package main

import (
	"context"
	"crypto/sha256"
	"errors"
	"flag"
	"fmt"
	"log/slog"
	"net/http"
	"octop/communication/internal/config"
	"octop/communication/internal/deps"
	"octop/communication/internal/httpx"
	"octop/communication/internal/idgen"
	"octop/communication/internal/serverapp"
	"octop/communication/internal/store"
	"os"
	"os/signal"
	"path/filepath"
	"strings"
	"syscall"
	"time"
)

// Verify existing media before touching the database. New media is claimed only after migration.
func checkMedia(root, identity string) (bool, error) {
	path := filepath.Join(root, "enterprise-installation-id")
	raw, err := os.ReadFile(path)
	if err == nil {
		if strings.TrimSpace(string(raw)) != identity {
			return false, errors.New("media directory belongs to a different installation")
		}
		return true, nil
	}
	if !os.IsNotExist(err) {
		return false, err
	}
	entries, err := os.ReadDir(root)
	if err != nil && !os.IsNotExist(err) {
		return false, err
	}
	if len(entries) != 0 {
		return false, errors.New("use a fresh media directory or a matching backup")
	}
	return false, nil
}

func claimMedia(root, identity string) error {
	if err := os.MkdirAll(root, 0700); err != nil {
		return err
	}
	file, err := os.CreateTemp(root, ".installation-")
	if err != nil {
		return err
	}
	defer os.Remove(file.Name())
	_, writeErr := fmt.Fprintln(file, identity)
	closeErr := file.Close()
	if writeErr != nil {
		return writeErr
	}
	if closeErr != nil {
		return closeErr
	}
	err = os.Link(file.Name(), filepath.Join(root, "enterprise-installation-id"))
	if os.IsExist(err) {
		_, err = checkMedia(root, identity)
	}
	return err
}

func main() {
	migrate := flag.Bool("migrate", false, "apply communication migrations and exit")
	flag.Parse()
	log := slog.New(slog.NewJSONHandler(os.Stdout, nil))
	cfg, e := config.Load()
	if e != nil {
		log.Error("configuration failed", "error", e)
		os.Exit(2)
	}
	ctx, cancel := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer cancel()
	st, e := store.Open(ctx, cfg.DatabaseURL, cfg.Resource.PoolMaxConns)
	if e != nil {
		log.Error("database unavailable", "error", e)
		os.Exit(2)
	}
	defer st.Close()
	st.InstallationID = os.Getenv("OCTOP_INSTALLATION_ID")
	if st.InstallationID == "" {
		st.InstallationID = fmt.Sprintf("%x", sha256.Sum256([]byte("octop-im-installation:"+cfg.IdentityKey)))
	}
	claimed, mediaErr := checkMedia(cfg.MediaRoot, st.InstallationID)
	if mediaErr != nil || (!claimed && !*migrate) {
		log.Error("media installation check failed; use a matching backup or initialize a fresh installation", "error", mediaErr)
		os.Exit(2)
	}
	if *migrate {
		if _, e = st.Migrate(ctx); e != nil {
			log.Error("migration failed", "error", e)
			os.Exit(2)
		}
		if !claimed {
			if err := claimMedia(cfg.MediaRoot, st.InstallationID); err != nil {
				log.Error("could not initialize media", "error", err)
				os.Exit(2)
			}
		}
		return
	}
	if e = st.CheckShape(ctx); e != nil {
		log.Error("schema mismatch", "error", e)
		os.Exit(2)
	}
	d := &deps.Deps{Cfg: cfg, Log: log, Store: st, Cursor: httpx.NewCursor(cfg.CursorKey), InstanceID: idgen.New("im")}
	a := serverapp.New(d)
	if e = a.Start(ctx); e != nil {
		log.Error("workers unavailable", "error", e)
		os.Exit(2)
	}
	defer a.Stop()
	srv := &http.Server{Addr: cfg.Listen, Handler: a.Handler(st), ReadHeaderTimeout: 10 * time.Second, ReadTimeout: 120 * time.Second, IdleTimeout: 120 * time.Second}
	go func() {
		<-ctx.Done()
		c, stop := context.WithTimeout(context.Background(), 15*time.Second)
		defer stop()
		_ = srv.Shutdown(c)
	}()
	if e = srv.ListenAndServe(); e != nil && e != http.ErrServerClosed {
		log.Error("server failed", "error", e)
		os.Exit(2)
	}
}
