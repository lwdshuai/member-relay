package main

import (
	"context"
	"fmt"
	"log"
	"net"
	"net/http"
	"os"
	"os/signal"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"

	"media-relay-go/internal/adapters"
	"media-relay-go/internal/cache"
	"media-relay-go/internal/device"
	"media-relay-go/internal/metrics"
	"media-relay-go/internal/proxy"
	"media-relay-go/internal/relay"
	"media-relay-go/internal/store"
)

func envOr(k, def string) string {
	if v := os.Getenv(k); v != "" {
		return v
	}
	return def
}

func main() {
	bind := envOr("BIND", "0.0.0.0")
	dataFile := envOr("DATA_FILE", filepath.Join(".", "data.json"))
	adminPort, _ := strconv.Atoi(envOr("ADMIN_PORT", "8600"))
	relayPort, _ := strconv.Atoi(envOr("RELAY_PORT", "8601"))
	if adminPort <= 0 {
		adminPort = 8600
	}
	if relayPort <= 0 || relayPort == adminPort {
		log.Fatalf("invalid dual-port config: adminPort=%d relayPort=%d (must be distinct positive ports)", adminPort, relayPort)
	}

	st, err := store.New(dataFile)
	if err != nil {
		log.Fatalf("init store failed: %v", err)
	}

	rg := relay.NewRegistry()
	rg.Register(adapters.NewTxspAdapter())

	dm := device.NewManager()
	pm := proxy.NewManager()
	mt := metrics.New()
	cc := cache.New(32 * 1024 * 1024)

	eng := relay.NewEngine(st, rg, dm, pm, mt, cc)
	eng.AdminH = relay.NewAdminHandler(st, rg, pm, mt, cc)
	eng.AdminPort = adminPort
	eng.RelayPort = relayPort

	// 统一单业务端口 (:8601) 同时支持 HTTP/1.1 与 h2c
	relayHandler := eng

	var servers []*http.Server
	var wg sync.WaitGroup

	// 1. Web 管理与控制台端口 (:8600)
	adminAddr := fmt.Sprintf("%s:%d", bind, adminPort)
	adminLn, err := net.Listen("tcp", adminAddr)
	if err != nil {
		log.Fatalf("listen admin %s failed: %v", adminAddr, err)
	}
	adminSrv := &http.Server{
		Handler:           eng,
		ReadHeaderTimeout: 10 * time.Second,
		IdleTimeout:       60 * time.Second,
	}
	servers = append(servers, adminSrv)
	wg.Add(1)
	go func() {
		defer wg.Done()
		if err := adminSrv.Serve(adminLn); err != nil && err != http.ErrServerClosed {
			log.Printf("[err] serve admin %s: %v", adminLn.Addr(), err)
		}
	}()

	// 2. 全平台 App/TV 统一业务端口 (:8601，同时支持 HTTP/1.1 与 h2c)
	relayAddr := fmt.Sprintf("%s:%d", bind, relayPort)
	relayLn, err := net.Listen("tcp", relayAddr)
	if err != nil {
		log.Fatalf("listen relay %s failed: %v", relayAddr, err)
	}
	protos := new(http.Protocols)
	protos.SetHTTP1(true)
	protos.SetUnencryptedHTTP2(true)
	relaySrv := &http.Server{
		Handler:           relayHandler,
		Protocols:         protos,
		ReadHeaderTimeout: 10 * time.Second,
		IdleTimeout:       60 * time.Second,
	}
	servers = append(servers, relaySrv)
	wg.Add(1)
	go func() {
		defer wg.Done()
		if err := relaySrv.Serve(relayLn); err != nil && err != http.ErrServerClosed {
			log.Printf("[err] serve relay %s: %v", relayLn.Addr(), err)
		}
	}()

	log.Printf("Media Relay (Go) started: admin=http://%s:%d/panel, relay=http+h2c://%s:%d/_p/<platform>/<app|tv>/<sub>/, activePorts=%d", bind, adminPort, bind, relayPort, len(servers))

	// 定时落盘与账号保活（每 5 分钟检查一次，对已配置刷新凭证且距上次刷新 >= 45 分钟的有效账号自动续期）
	stopTick := make(chan struct{})
	refreshInterval := 45 * time.Minute
	refreshOnce := func() {
		snapshot := st.SnapshotConfig()
		var candidates []*store.Account
		nowMs := time.Now().UnixMilli()
		st.Read(func(db *store.DB) {
			for _, acc := range db.Accounts {
				if acc == nil || !acc.Valid || acc.Disabled {
					continue
				}
				if acc.LastRefresh > 0 && time.Duration(nowMs-acc.LastRefresh)*time.Millisecond < refreshInterval {
					continue
				}
				if acc.Cookie != "" || len(acc.Tokens) > 0 || acc.UID != "" {
					candidates = append(candidates, store.CloneAccount(acc))
				}
			}
		})
		if len(candidates) == 0 {
			return
		}
		client, _ := pm.ClientFor(&snapshot, "default")
		changed := false
		for _, acc := range candidates {
			ad := rg.Get(acc.Platform)
			if ad == nil {
				continue
			}
			rctx, rcancel := context.WithTimeout(context.Background(), 15*time.Second)
			ok, msg := ad.RefreshAccount(rctx, client, acc)
			rcancel()
			if ok {
				acc.FailCount = 0
				acc.Valid = true
				st.UpsertAccount(acc)
				changed = true
				log.Printf("[KEEPALIVE] platform=%s id=%s refresh OK: %s", acc.Platform, acc.ID, msg)
			} else {
				acc.FailCount++
				acc.LastRefresh = nowMs - refreshInterval.Milliseconds() + (15 * time.Minute).Milliseconds()
				isRevoked := strings.Contains(msg, "1110003") || strings.Contains(msg, "已被主设备移除")
				if (isRevoked && acc.FailCount >= 2) || acc.FailCount >= 6 {
					acc.Valid = false
				}
				st.UpsertAccount(acc)
				changed = true
				log.Printf("[KEEPALIVE] platform=%s id=%s refresh failed (fails=%d valid=%v): %s", acc.Platform, acc.ID, acc.FailCount, acc.Valid, msg)
			}
		}
		if changed {
			_ = st.Save()
		}
	}
	go func() {
		tk := time.NewTicker(10 * time.Second)
		keepAliveTk := time.NewTicker(5 * time.Minute)
		defer tk.Stop()
		defer keepAliveTk.Stop()
		// 启动 15s 后做首次过期检查
		initTimer := time.NewTimer(15 * time.Second)
		defer initTimer.Stop()
		for {
			select {
			case <-tk.C:
				st.FlushIfDirty()
			case <-initTimer.C:
				refreshOnce()
			case <-keepAliveTk.C:
				refreshOnce()
			case <-stopTick:
				return
			}
		}
	}()

	sigCh := make(chan os.Signal, 1)
	signal.Notify(sigCh, syscall.SIGINT, syscall.SIGTERM)
	<-sigCh
	close(stopTick)
	_ = st.Save()

	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	for _, s := range servers {
		_ = s.Shutdown(ctx)
	}
	wg.Wait()
}
