package cache

import (
	"net/http"
	"sync"
	"time"
)

type Entry struct {
	Status    int
	Headers   http.Header
	Body      []byte
	ExpiresAt int64
	Size      int
}

type Cache struct {
	mu       sync.Mutex
	items    map[string]*Entry
	order    []string
	maxBytes int
	curBytes int
}

func New(maxBytes int) *Cache {
	if maxBytes <= 0 {
		maxBytes = 32 * 1024 * 1024
	}
	return &Cache{
		items:    make(map[string]*Entry),
		maxBytes: maxBytes,
	}
}

func (c *Cache) Get(key string) (*Entry, bool) {
	c.mu.Lock()
	defer c.mu.Unlock()
	e, ok := c.items[key]
	if !ok {
		return nil, false
	}
	if time.Now().UnixMilli() > e.ExpiresAt {
		c.deleteLocked(key)
		return nil, false
	}
	return e, true
}

func (c *Cache) Set(key string, status int, headers http.Header, body []byte, ttl time.Duration) {
	if len(body) > 2*1024*1024 {
		return
	}
	if ttl <= 0 {
		ttl = 60 * time.Second
	}
	c.mu.Lock()
	defer c.mu.Unlock()

	if _, exists := c.items[key]; exists {
		c.deleteLocked(key)
	}
	for c.curBytes+len(body) > c.maxBytes && len(c.order) > 0 {
		oldest := c.order[0]
		c.order = c.order[1:]
		if oe, ok := c.items[oldest]; ok {
			c.curBytes -= oe.Size
			delete(c.items, oldest)
		}
	}
	hdr := headers.Clone()
	hdr.Del("Set-Cookie")
	cp := append([]byte(nil), body...)
	e := &Entry{
		Status:    status,
		Headers:   hdr,
		Body:      cp,
		ExpiresAt: time.Now().Add(ttl).UnixMilli(),
		Size:      len(cp),
	}
	c.items[key] = e
	c.order = append(c.order, key)
	c.curBytes += e.Size
}

func (c *Cache) deleteLocked(key string) {
	if e, ok := c.items[key]; ok {
		c.curBytes -= e.Size
		delete(c.items, key)
	}
}

func (c *Cache) Clear() {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.items = make(map[string]*Entry)
	c.order = nil
	c.curBytes = 0
}

func (c *Cache) Stats() map[string]any {
	c.mu.Lock()
	defer c.mu.Unlock()
	return map[string]any{
		"entries":  len(c.items),
		"bytes":    c.curBytes,
		"maxBytes": c.maxBytes,
	}
}
