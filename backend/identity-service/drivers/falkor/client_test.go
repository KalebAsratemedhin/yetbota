package falkor

import (
	"context"
	"errors"
	"net"
	"strings"
	"testing"
	"time"
)

func TestBreakerOpensProbesOnceAndRecovers(t *testing.T) {
	now := time.Unix(0, 0)
	b := breaker{threshold: 2, cooldown: time.Minute, now: func() time.Time { return now }}
	b.failure()
	if !b.allow() {
		t.Fatal("opened below threshold")
	}
	b.failure()
	if b.allow() {
		t.Fatal("expected open")
	}
	now = now.Add(time.Minute)
	if !b.allow() || b.allow() {
		t.Fatal("expected exactly one trial")
	}
	b.release()
	if !b.allow() {
		t.Fatal("a cancelled trial must not wedge the breaker")
	}
	b.success()
	if !b.allow() || !b.allow() {
		t.Fatal("expected closed")
	}
}

func TestDownServerIsUnavailableThenSkipped(t *testing.T) {
	l, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	addr := l.Addr().String()
	_ = l.Close()
	c, err := New("redis://"+addr, "g")
	if err != nil {
		t.Fatal(err)
	}
	defer c.Close()
	for i := 0; i < failureThreshold; i++ {
		if _, err := c.Read(context.Background(), "RETURN 1", nil); !errors.Is(err, ErrUnavailable) {
			t.Fatalf("got %v", err)
		}
	}
	start := time.Now()
	_, err = c.Read(context.Background(), "RETURN 1", nil)
	if !errors.Is(err, ErrUnavailable) || !strings.Contains(err.Error(), "circuit open") {
		t.Fatalf("got %v", err)
	}
	if time.Since(start) > 50*time.Millisecond {
		t.Fatal("open circuit should answer immediately")
	}
}

func TestUnconfiguredAndBadURL(t *testing.T) {
	c, err := New("", "g")
	if err != nil {
		t.Fatal(err)
	}
	if err := c.Ping(context.Background()); !errors.Is(err, ErrUnavailable) {
		t.Fatalf("got %v", err)
	}
	_, err = New("http://u:hunter2@h", "g")
	if err == nil || strings.Contains(err.Error(), "hunter2") {
		t.Fatalf("got %v", err)
	}
}

func TestParamsAreEscaped(t *testing.T) {
	got, err := withParams("RETURN $a", map[string]any{"a": `x' \ y`})
	if err != nil || got != `CYPHER a='x\' \\ y' RETURN $a` {
		t.Fatalf("%q %v", got, err)
	}
}
