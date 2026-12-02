package main

import "sync"

type sleepGuard struct {
	mu      sync.Mutex
	stopFn  func()
	startFn func() (func(), error)
}

func (g *sleepGuard) active() bool {
	g.mu.Lock()
	defer g.mu.Unlock()
	return g.stopFn != nil
}

func (g *sleepGuard) set(enabled bool) error {
	g.mu.Lock()
	defer g.mu.Unlock()

	if enabled {
		if g.stopFn != nil {
			return nil
		}
		starter := g.startFn
		if starter == nil {
			starter = startSleepInhibitor
		}
		stop, err := starter()
		if err != nil {
			return err
		}
		g.stopFn = stop
		return nil
	}
	if g.stopFn != nil {
		g.stopFn()
		g.stopFn = nil
	}
	return nil
}

func (g *sleepGuard) stop() {
	_ = g.set(false)
}
