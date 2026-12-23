package main

import (
	"context"
	"net"
	"net/http"
	"testing"
	"time"

	"media-relay-go/internal/adapters"
	"media-relay-go/internal/cache"
	"media-relay-go/internal/device"
	"media-relay-go/internal/metrics"
	"media-relay-go/internal/proxy"
	"media-relay-go/internal/relay"
	"media-relay-go/internal/store"
)

func TestDualPortUnifiedHTTP(t *testing.T) {
	st, err := store.New(t.TempDir() + "/data.json")
	if err != nil {
		t.Fatal(err)
	}
	const apiKey = "rk_dual_main_test"
	st.Write(func(db *store.DB) {
		db.RequireAPIKey = true
		db.RelayAPIKey = apiKey
		db.AutoApprove = true
		db.ShareMode = "direct"
	})

	rg := relay.NewRegistry()
	rg.Register(adapters.NewTxspAdapter())

	dm := device.NewManager()
	pm := proxy.NewManager()
	mt := metrics.New()
	cc := cache.New(1024 * 1024)

	adminLn, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer adminLn.Close()
	adminPort := adminLn.Addr().(*net.TCPAddr).Port

	relayLn, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer relayLn.Close()
	relayPort := relayLn.Addr().(*net.TCPAddr).Port

	eng := relay.NewEngine(st, rg, dm, pm, mt, cc)
	eng.AdminH = relay.NewAdminHandler(st, rg, pm, mt, cc)
	eng.AdminPort = adminPort
	eng.RelayPort = relayPort

	adminSrv := &http.Server{Handler: eng, ReadHeaderTimeout: 5 * time.Second}
	protos := new(http.Protocols)
	protos.SetHTTP1(true)
	protos.SetUnencryptedHTTP2(true)
	relaySrv := &http.Server{Handler: eng, Protocols: protos, ReadHeaderTimeout: 5 * time.Second}

	go adminSrv.Serve(adminLn)
	go relaySrv.Serve(relayLn)
	defer adminSrv.Shutdown(context.Background())
	defer relaySrv.Shutdown(context.Background())

	c1 := &http.Client{Timeout: 5 * time.Second}
	// 1. Admin 端口可访问 /panel 与 /relay-api/state，但禁止访问业务路由
	resp, err := c1.Get("http://" + adminLn.Addr().String() + "/panel")
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("admin /panel status=%d", resp.StatusCode)
	}

	resp, err = c1.Get("http://" + adminLn.Addr().String() + "/_rk/" + apiKey + "/_p/txsp/app/vv/getvinfo")
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusForbidden {
		t.Fatalf("admin port relay path want 403, got %d", resp.StatusCode)
	}

	// 2. Relay 端口禁止管理路由
	resp, err = c1.Get("http://" + relayLn.Addr().String() + "/panel")
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusForbidden {
		t.Fatalf("relay port /panel want 403, got %d", resp.StatusCode)
	}

	// 3. Relay 端口通过 HTTP/1.1 + /_p/ 访问拦截升级（无需真实上游连接）
	resp, err = c1.Get("http://" + relayLn.Addr().String() + "/_rk/" + apiKey + "/_p/txsp/app/access/__upd/version.tgpa.qq.com/check")
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("relay /_p/txsp/app/access/__upd want 200, got %d", resp.StatusCode)
	}
}
