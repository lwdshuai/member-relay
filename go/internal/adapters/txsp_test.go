package adapters_test

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"testing"

	"media-relay-go/internal/adapters"
	"media-relay-go/internal/cache"
	"media-relay-go/internal/device"
	"media-relay-go/internal/metrics"
	"media-relay-go/internal/proxy"
	"media-relay-go/internal/relay"
	"media-relay-go/internal/store"
)

func setupTxspTestEngine(t *testing.T) (*relay.Engine, *store.Store, string) {
	t.Helper()
	st, err := store.New(filepath.Join(t.TempDir(), "data.json"))
	if err != nil {
		t.Fatal(err)
	}
	rg := relay.NewRegistry()
	rg.Register(adapters.NewTxspAdapter())
	eng := relay.NewEngine(st, rg, device.NewManager(), proxy.NewManager(), metrics.New(), cache.New(1024*1024))
	var key string
	st.Read(func(db *store.DB) { key = db.RelayAPIKey })
	return eng, st, key
}

func reqWithLocalPort(r *http.Request, port int) *http.Request {
	addr := &net.TCPAddr{IP: net.ParseIP("127.0.0.1"), Port: port}
	return r.WithContext(context.WithValue(r.Context(), http.LocalAddrContextKey, addr))
}

func TestTxspShortAliasesAndFormBodyRewrite(t *testing.T) {
	tx := adapters.NewTxspAdapter()
	vip := &store.Account{
		Platform:    "txsp",
		ClientScope: "app",
		Cookie:      "v_vusession=web_vip_sess; vqq_vuserid=998877",
		Tokens:      map[string]string{"tier": "vip", "main_login": "qq", "vqq_openid": "OPEN123"},
	}
	svip := &store.Account{
		Platform:    "txsp",
		ClientScope: "tv",
		Cookie:      "vqq_vusession=svip_sess",
		Tokens:      map[string]string{"tier": "svip"},
	}

	if got := tx.RewriteURL("/getvi?vid=o4103hfck0u&cKey=--013A", nil); got != "/getvinfo?vid=o4103hfck0u&cKey=--013A" {
		t.Fatalf("expected /getvi normalized to /getvinfo, got %s", got)
	}
	if got := tx.RewriteURL("/chktime?otype=json", nil); got != "/checktime?otype=json" {
		t.Fatalf("expected /chktime normalized to /checktime, got %s", got)
	}

	// 验证 POST /getvinfo 表单改写：普通 VIP 走 TV 时将 defn=uhd 降为 fhd，同时逐字节保留 cKey 和 adpass；剔除客户端未登录态字段
	origBody := `adpass=%257B%2522k%2522%253A1%257D&vid=o4103hfck0u&defn=uhd&is_vip=0&vusession=client_bad&cKey=--013A_RAW_CKEY&guid=CLIENT_GUID_1`
	ctxTVVip := &relay.RequestContext{
		ClientType: "tv",
		BarePath:   "/getvinfo",
		ShareMode:  "stealth",
		Account:    vip,
	}
	rewritten := string(tx.RewriteBody([]byte(origBody), "application/x-www-form-urlencoded; charset=UTF-8", ctxTVVip))
	if !strings.Contains(rewritten, "defn=fhd") {
		t.Fatalf("expected defn downgraded to fhd for non-SVIP TV account, got %s", rewritten)
	}
	if !strings.Contains(rewritten, "cKey=--013A_RAW_CKEY") || !strings.Contains(rewritten, "adpass=%257B%2522k%2522%253A1%257D") || !strings.Contains(rewritten, "guid=CLIENT_GUID_1") {
		t.Fatalf("cKey/adpass/guid altered unexpectedly: %s", rewritten)
	}
	if strings.Contains(rewritten, "vusession=client_bad") || strings.Contains(rewritten, "is_vip=0") {
		t.Fatalf("expected client dirty auth fields stripped/fixed, got %s", rewritten)
	}

	// 验证 SVIP 账号走 TV 时保持 defn=uhd 不降档
	ctxTVSvip := &relay.RequestContext{
		ClientType: "tv",
		BarePath:   "/getvinfo",
		ShareMode:  "stealth",
		Account:    svip,
	}
	rewrittenSvip := string(tx.RewriteBody([]byte(`vid=o4103hfck0u&defn=uhd&cKey=--013A`), "application/x-www-form-urlencoded", ctxTVSvip))
	if !strings.Contains(rewrittenSvip, "defn=uhd") {
		t.Fatalf("expected SVIP TV to keep uhd, got %s", rewrittenSvip)
	}
}

func TestTxspHeaderTVCookieAndJgauthBody(t *testing.T) {
	tx := adapters.NewTxspAdapter()
	acc := &store.Account{
		Platform:    "txsp",
		UID:         "88001122",
		ClientScope: "both",
		Cookie:      "vqq_vusession=pool_tv_sess; vqq_vuserid=88001122; vqq_openid=OID88",
		Tokens:      map[string]string{"main_login": "wx"},
	}
	req := httptest.NewRequest(http.MethodPost, "/getvinfo", nil)
	req.Header.Set("Cookie", "vqq_vusession=client_unauth; custom=keep")
	req.Header["tv_cookie"] = []string{"kt_login=;vuserid=;vusession=;is_vip=0; HttpOnly;kt_from_apk_func=4k%3D1"}

	ctx := &relay.RequestContext{
		Req:        req,
		ClientType: "tv",
		Target:     "vv.video.qq.com",
		BarePath:   "/getvinfo",
		ShareMode:  "stealth",
		Account:    acc,
	}
	hdr := req.Header.Clone()
	tx.RewriteHeaders(hdr, ctx)

	tvVals := hdr["tv_cookie"]
	if len(tvVals) != 1 {
		t.Fatalf("expected canonical/exact tv_cookie header preserved, got %v", hdr)
	}
	tv := tvVals[0]
	if strings.Contains(tv, "is_vip=0") || strings.Contains(tv, "vusession=;") || !strings.Contains(tv, "vusession=pool_tv_sess") || !strings.Contains(tv, "kt_from_apk_func=4k%3D1") {
		t.Fatalf("unexpected rewritten tv_cookie: %s", tv)
	}

	// 测试 /boss/jgauth JSON 请求体保留客户端 guid，补齐池内 vuid/logintype
	jgIn := `{"vuid":"","loginname":"","logintype":"","guid":"CLIENT_TV_GUID","snmaccount":"SNM_123","vid":"v1","feetype":"1"}`
	jgCtx := &relay.RequestContext{
		ClientType: "tv",
		BarePath:   "/boss/jgauth",
		ShareMode:  "stealth",
		Account:    acc,
	}
	jgOut := string(tx.RewriteBody([]byte(jgIn), "application/json; charset=utf-8", jgCtx))
	if !strings.Contains(jgOut, `"guid":"CLIENT_TV_GUID"`) || !strings.Contains(jgOut, `"vuid":"88001122"`) || !strings.Contains(jgOut, `"logintype":"wx"`) {
		t.Fatalf("unexpected jgauth rewritten body: %s", jgOut)
	}
}

func TestTxspDRMScrubAndDynamicLicenseProxy(t *testing.T) {
	tx := adapters.NewTxspAdapter()
	req := httptest.NewRequest(http.MethodPost, "/_rk/rk_test/getvinfo", nil)
	req.Host = "192.168.5.93:8617"
	ctx := &relay.RequestContext{
		Req:       req,
		PathKey:   "rk_test",
		ShareMode: "stealth",
	}

	xmlIn := `<?xml version="1.0"?><root><vqq_vusession>leak</vqq_vusession><ckc>https://vdrm.video.qq.com/getckc?vid=v1&amp;platform=10901</ckc><url>http://cdn.qq.com/1.ts</url></root>`
	xmlOut := string(tx.ScrubResponse([]byte(xmlIn), "text/xml", ctx))
	if strings.Contains(xmlOut, "leak") {
		t.Fatalf("expected secret scrubbed from xml: %s", xmlOut)
	}
	if !strings.Contains(xmlOut, `<ckc>http://192.168.5.93:8617/_rk/rk_test/_ckc/https/vdrm.video.qq.com/getckc?vid=v1&amp;platform=10901</ckc>`) {
		t.Fatalf("expected rewritten xml <ckc>, got %s", xmlOut)
	}

	jsonIn := `{"vqq_vusession":"leak2","ckc":"https:\/\/drm.video.qq.com\/license?a=1\u0026b=2","evil":"https://evil.com/x"}`
	jsonOut := string(tx.ScrubResponse([]byte(jsonIn), "application/json", ctx))
	if strings.Contains(jsonOut, "leak2") {
		t.Fatalf("expected secret scrubbed from json: %s", jsonOut)
	}
	if !strings.Contains(jsonOut, `"ckc":"http://192.168.5.93:8617/_rk/rk_test/_ckc/https/drm.video.qq.com/license?a=1\u0026b=2"`) &&
		!strings.Contains(jsonOut, `"ckc":"http://192.168.5.93:8617/_rk/rk_test/_ckc/https/drm.video.qq.com/license?a=1&b=2"`) {
		t.Fatalf("expected rewritten json ckc, got %s", jsonOut)
	}

	// 验证统一单业务端口 (:8601) 模式下，CKC 回写地址携带 /_p/txsp/<clientType>/_ 前缀
	reqDual := httptest.NewRequest(http.MethodPost, "/getvinfo", nil)
	reqDual.Host = "192.168.5.93:8601"
	ctxDual := &relay.RequestContext{
		Req:             reqDual,
		ClientType:      "tv",
		PathKey:         "rk_test",
		PathRoutePrefix: "/_p/txsp/tv/_",
		ShareMode:       "stealth",
	}
	xmlDualOut := string(tx.ScrubResponse([]byte(xmlIn), "text/xml", ctxDual))
	if !strings.Contains(xmlDualOut, `<ckc>http://192.168.5.93:8601/_rk/rk_test/_p/txsp/tv/_/_ckc/https/vdrm.video.qq.com/getckc?vid=v1&amp;platform=10901</ckc>`) {
		t.Fatalf("expected dual-port rewritten xml <ckc>, got %s", xmlDualOut)
	}

	// 端到端验证 Engine 动态 /_ckc/ 路由的 SSRF 防护与设备表单 guid 鉴权
	eng, st, apiKey := setupTxspTestEngine(t)
	st.Write(func(db *store.DB) {
		db.AutoApprove = false
		db.RequireAPIKey = true
		db.Devices = append(db.Devices, &store.Device{
			ID:     "guid:KMM_DEVICE_999",
			Status: "ok",
		})
	})

	// 1) 未带 APIKey 的 /_ckc/ 请求，若携带恶意非腾讯域名必须 400 拒绝（即使带合法 APIKey 也一样拦截 SSRF）
	badCkc := reqWithLocalPort(httptest.NewRequest(http.MethodPost, "/_rk/"+apiKey+"/_ckc/https/evil.internal/steal", bytes.NewBufferString("abc")), 8617)
	wBad := httptest.NewRecorder()
	eng.ServeHTTP(wBad, badCkc)
	if wBad.Code != http.StatusBadRequest {
		t.Fatalf("expected 400 for untrusted dynamic host, got %d (%s)", wBad.Code, wBad.Body.String())
	}

	// 2) KMM 设备在无长 APIKey、且关闭 autoApprove 时，凭 POST 表单内 guid=KMM_DEVICE_999 仍通过已授权设备鉴权（命中 /getvi -> /getvinfo 而非 401）
	noKeyGoodDev := reqWithLocalPort(httptest.NewRequest(http.MethodPost, "/getvi", bytes.NewBufferString("vid=v1&guid=KMM_DEVICE_999&cKey=abc")), 8617)
	noKeyGoodDev.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	noKeyGoodDev.RemoteAddr = "192.168.5.98:55111"
	wAuth := httptest.NewRecorder()
	eng.ServeHTTP(wAuth, noKeyGoodDev)
	if wAuth.Code == http.StatusUnauthorized || wAuth.Code == http.StatusForbidden {
		t.Fatalf("expected pre-approved POST-body guid device to pass auth without relay key, got %d (%s)", wAuth.Code, wAuth.Body.String())
	}

	// 3) 未知未授权设备不带 APIKey 请求 /getvi 必须 401
	noKeyUnknown := reqWithLocalPort(httptest.NewRequest(http.MethodPost, "/getvi", bytes.NewBufferString("vid=v1&guid=UNKNOWN_DEV&cKey=abc")), 8617)
	noKeyUnknown.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	noKeyUnknown.RemoteAddr = "192.168.5.200:55111"
	wDeny := httptest.NewRecorder()
	eng.ServeHTTP(wDeny, noKeyUnknown)
	if wDeny.Code != http.StatusUnauthorized {
		t.Fatalf("expected 401 for unapproved device without key, got %d (%s)", wDeny.Code, wDeny.Body.String())
	}
}

type txspTestRT func(*http.Request) (*http.Response, error)

func (f txspTestRT) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

func TestTxspScrubFakeDRM_SSAIAds_And_NewRefreshErrCode(t *testing.T) {
	tx := adapters.NewTxspAdapter()
	req := httptest.NewRequest(http.MethodPost, "/_rk/rk_test/getvinfo", nil)
	req.Host = "192.168.5.93:8611"
	ctx := &relay.RequestContext{Req: req, PathKey: "rk_test", ShareMode: "stealth"}

	// 1. 纯明文流 (<enc>0</enc> 且无 ckc/EXT-X-KEY)：误标 <drm>1</drm> 必须被归 0，且 <ad> 与 segmenttype=2 SSAI 广告切片必须剔除
	xmlPlain := `<root><em >0</em><ad><adinfo>duxiaoman</adinfo></ad><vi><drm>1</drm><enc>0</enc><m3u8>#EXTM3U
#EXTINF:5.0,
https://cdn.qq.com/ad1.ts?segmenttype=2&amp;foo=1
#EXT-X-DISCONTINUITY
#EXTINF:10.0,
https://cdn.qq.com/main1.ts?segmenttype=1
#EXT-X-DISCONTINUITY
#EXTINF:5.0,
https://cdn.qq.com/ad2.ts?segmenttype=2
#EXT-X-DISCONTINUITY
#EXTINF:10.0,
https://cdn.qq.com/main2.ts?segmenttype=1
#EXT-X-ENDLIST</m3u8></vi></root>`
	outPlain := string(tx.ScrubResponse([]byte(xmlPlain), "text/xml", ctx))
	if strings.Contains(outPlain, "duxiaoman") || strings.Contains(outPlain, "segmenttype=2") {
		t.Fatalf("expected <ad> and segmenttype=2 SSAI segments removed, got:\n%s", outPlain)
	}
	if strings.Contains(outPlain, "<drm>1</drm>") || !strings.Contains(outPlain, "<drm>0</drm>") {
		t.Fatalf("expected fake <drm>1</drm> cleared to <drm>0</drm> on plaintext stream, got:\n%s", outPlain)
	}
	if strings.Contains(outPlain, "#EXT-X-DISCONTINUITY") || !strings.Contains(outPlain, "main1.ts") || !strings.Contains(outPlain, "main2.ts") {
		t.Fatalf("expected clean main segments without redundant discontinuity, got:\n%s", outPlain)
	}

	// 2. 真加密流 (<enc>1</enc> / #EXT-X-KEY / 非空 <ckc>) 必须完整保留 <drm>1</drm>
	xmlRealDrm := `<root><vi><drm>1</drm><enc>1</enc><ckc>https://vdrm.video.qq.com/getckc?a=1</ckc></vi></root>`
	outRealDrm := string(tx.ScrubResponse([]byte(xmlRealDrm), "text/xml", ctx))
	if !strings.Contains(outRealDrm, "<drm>1</drm>") {
		t.Fatalf("must preserve <drm>1</drm> when real encryption <enc>1</enc> / <ckc> exists, got:\n%s", outRealDrm)
	}

	// 3. JSON 场景：清除嵌套 "ad":{...}，并在 "enc":0 时将 "drm":1 归 0
	jsonIn := `{"ad":{"slots":[{"id":1,"obj":{"k":"v"}}]},"vl":{"vi":[{"drm":1,"enc":0,"ckc":""}]}}`
	jsonOut := string(tx.ScrubResponse([]byte(jsonIn), "application/json", ctx))
	if strings.Contains(jsonOut, "slots") || !strings.Contains(jsonOut, `"ad":{}`) || !strings.Contains(jsonOut, `"drm":0`) {
		t.Fatalf("unexpected json scrub output: %s", jsonOut)
	}

	// 4. 腾讯广告桩测试（XML / JSON / JSONP）与 MatchHost 拓展测试
	if !tx.MatchHost("lives.l.qq.com") || !tx.MatchHost("news-l.play.aiseet.atianqi.com") || !tx.MatchHost("ttc.gdt.qq.com") {
		t.Fatalf("expected MatchHost to accept tencent ad domains")
	}
	eng, _, apiKey := setupTxspTestEngine(t)
	rJsonp := reqWithLocalPort(httptest.NewRequest(http.MethodGet, "/_rk/"+apiKey+"/livemsg?otype=json&callback=qad_cb", nil), 8617)
	wJsonp := httptest.NewRecorder()
	eng.ServeHTTP(wJsonp, rJsonp)
	if wJsonp.Code != 200 || !strings.HasPrefix(wJsonp.Body.String(), "qad_cb(") {
		t.Fatalf("expected jsonp stub response, got %d %s", wJsonp.Code, wJsonp.Body.String())
	}
	rXml := reqWithLocalPort(httptest.NewRequest(http.MethodGet, "/_rk/"+apiKey+"/getvmind?otype=xml", nil), 8611)
	wXml := httptest.NewRecorder()
	eng.ServeHTTP(wXml, rXml)
	if wXml.Code != 200 || !strings.Contains(wXml.Body.String(), "<adlist/>") {
		t.Fatalf("expected xml ad stub, got %d %s", wXml.Code, wXml.Body.String())
	}

	// 5. Web NewRefresh 返回外层 ret=0 但内层 data.errcode=1110001 时必须判定刷新失败
	mockFail := &http.Client{
		Transport: txspTestRT(func(r *http.Request) (*http.Response, error) {
			return &http.Response{
				StatusCode: 200,
				Status:     "200 OK",
				Header:     http.Header{"Content-Type": []string{"application/json"}},
				Body:       io.NopCloser(strings.NewReader(`{"data":{"errcode":1110001,"err_msg":"登录态异常，请重新登录"},"ret":0,"msg":""}`)),
			}, nil
		}),
	}
	accFail := &store.Account{
		Platform: "txsp",
		Cookie:   "v_vusession=expired_s; v_vurefresh=expired_r",
	}
	ok, msg := tx.RefreshAccount(context.Background(), mockFail, accFail)
	if ok || !strings.Contains(msg, "1110001") {
		t.Fatalf("expected NewRefresh inner errcode=1110001 to return false, got ok=%v msg=%s", ok, msg)
	}

	// 6. Web NewRefresh 返回 JSON data 新票据（不含 Set-Cookie）时必须同步更新 Cookies 与 Tokens
	var gotSentCookie string
	mockOK := &http.Client{
		Transport: txspTestRT(func(r *http.Request) (*http.Response, error) {
			gotSentCookie = r.Header.Get("Cookie")
			return &http.Response{
				StatusCode: 200,
				Status:     "200 OK",
				Header:     http.Header{"Content-Type": []string{"application/json"}},
				Body: io.NopCloser(strings.NewReader(
					`{"ret":0,"msg":"","data":{"errcode":0,"err_msg":"","vusession":"fresh_vuss_999","vurefresh":"fresh_vuref_999","access_token":"fresh_at_999","openid":"fresh_oid","appid":"101483052","vuserid":"100000001"}}`,
				)),
			}, nil
		}),
	}
	accOK := &store.Account{
		Platform: "txsp",
		Cookie:   "v_vusession=stale_s; v_vurefresh=cur_r; video_appid=1000005",
		Tokens: map[string]string{
			"v_vusession":  "cur_s",
			"v_vurefresh":  "cur_r",
			"v_t_appid":    "101483052",
			"v_t_openid":   "old_oid",
			"v_vuserid":    "100000001",
			"vdevice_guid": "dev_guid_1",
			"video_appid":  "1000005",
		},
	}
	ok2, msg2 := tx.RefreshAccount(context.Background(), mockOK, accOK)
	if !ok2 {
		t.Fatalf("expected NewRefresh JSON body update to succeed, got false: %s", msg2)
	}
	if !strings.Contains(gotSentCookie, "v_vusession=cur_s") || !strings.Contains(gotSentCookie, "video_appid=1000005") ||
		!strings.Contains(gotSentCookie, "vdevice_guid=dev_guid_1") || !strings.Contains(gotSentCookie, "v_t_appid=101483052") {
		t.Fatalf("expected updated tokens & required web refresh cookies in request, got: %s", gotSentCookie)
	}
	if accOK.Tokens["vqq_vusession"] != "fresh_vuss_999" || accOK.Tokens["v_vurefresh"] != "fresh_vuref_999" ||
		accOK.Tokens["vqq_access_token"] != "fresh_at_999" || !strings.Contains(accOK.Cookie, "vqq_vusession=fresh_vuss_999") {
		t.Fatalf("expected fresh JSON tokens & cookie merged, got tokens=%v cookie=%s", accOK.Tokens, accOK.Cookie)
	}

	// 7. Android App 原生票据应优先走 pbaccess Account/Refresh JSON 接口，而非 PC Web NewRefresh（防止 1110001 与设备管理器显示 Web 在线）
	var gotAppEndpoint, gotAppUA, gotAppBody string
	mockAppOK := &http.Client{
		Transport: txspTestRT(func(r *http.Request) (*http.Response, error) {
			gotAppEndpoint = r.URL.String()
			gotAppUA = r.Header.Get("User-Agent")
			b, _ := io.ReadAll(r.Body)
			gotAppBody = string(b)
			return &http.Response{
				StatusCode: 200,
				Status:     "200 OK",
				Header:     http.Header{"Content-Type": []string{"application/json"}},
				Body: io.NopCloser(strings.NewReader(
					`{"vuid":"100000001","vusession":"app_new_vuss","vusession_expire_timestamp":"1797175605","vurefresh":"app_new_vuref","third_info":{"app_id":"101795054","open_id":"OID123","access_token":"AT_NEW","refresh_token":"RT_NEW"}}`,
				)),
			}, nil
		}),
	}
	accApp := &store.Account{
		Platform:    "txsp",
		ClientScope: "both",
		UID:         "100000001",
		Cookie:      "main_login=qq; video_appid=1000005; vqq_vusession=old_vuss; v_vurefresh=old_vuref",
		Tokens: map[string]string{
			"loginType":         "qq",
			"video_appid":       "1000005",
			"vqq_appid":         "101795054",
			"vqq_openid":        "OID123",
			"vqq_access_token":  "AT_OLD",
			"vqq_refresh_token": "RT_OLD",
			"vqq_vusession":     "old_vuss",
			"v_vusession":       "old_vuss",
			"v_vurefresh":       "old_vuref",
		},
	}
	okApp, msgApp := tx.RefreshAccount(context.Background(), mockAppOK, accApp)
	if !okApp {
		t.Fatalf("expected App Account/Refresh JSON to succeed, got false: %s", msgApp)
	}
	if !strings.Contains(gotAppEndpoint, "pbaccess.video.qq.com/trpc.anywhere_door.account.Account/Refresh") || gotAppUA != "qqlive" ||
		!strings.Contains(gotAppBody, `"vurefresh":"old_vuref"`) || !strings.Contains(gotAppBody, `"third_type":1`) {
		t.Fatalf("unexpected App Account/Refresh request: url=%s ua=%s body=%s", gotAppEndpoint, gotAppUA, gotAppBody)
	}
	if accApp.Tokens["vqq_vusession"] != "app_new_vuss" || accApp.Tokens["v_vurefresh"] != "app_new_vuref" ||
		accApp.Tokens["vqq_access_token"] != "AT_NEW" || !strings.Contains(accApp.Cookie, "v_vusession=app_new_vuss") {
		t.Fatalf("expected App Account/Refresh tokens & cookie updated, got tokens=%v cookie=%s", accApp.Tokens, accApp.Cookie)
	}

	mockAppFail := &http.Client{
		Transport: txspTestRT(func(r *http.Request) (*http.Response, error) {
			return &http.Response{
				StatusCode: 200,
				Status:     "200 OK",
				Header:     http.Header{"Content-Type": []string{"application/json"}},
				Body:       io.NopCloser(strings.NewReader(`{"ret":20607,"msg":"unknow error."}`)),
			}, nil
		}),
	}
	okAppFail, msgAppFail := tx.RefreshAccount(context.Background(), mockAppFail, accApp)
	if okAppFail || !strings.Contains(msgAppFail, "20607") {
		t.Fatalf("expected App Account/Refresh ret=20607 to return false, got ok=%v msg=%s", okAppFail, msgAppFail)
	}
}

func TestTxspScrubResponse_JsonEmbeddedM3U8(t *testing.T) {
	tx := adapters.NewTxspAdapter()
	m3u8 := strings.Join([]string{
		"#EXTM3U",
		"#EXT-X-VERSION:3",
		"#EXT-X-TARGETDURATION:10",
		"#EXT-X-DISCONTINUITY",
		"#EXTINF:15.0,",
		"https://ad.cdn.qq.com/ad_001.ts?segmenttype=2&foo=1",
		"#EXT-X-DISCONTINUITY",
		"#EXTINF:10.0,",
		"https://video.cdn.qq.com/main_001.ts?segmenttype=1",
		"#EXT-X-ENDLIST",
	}, "\n")
	rawJSON, _ := json.Marshal(map[string]any{
		"em": 0,
		"vl": map[string]any{
			"vi": []any{
				map[string]any{
					"ul": map[string]any{
						"ui": []any{
							map[string]any{
								"url": "https://video.cdn.qq.com/play.m3u8",
								"hls": map[string]any{"pt": m3u8},
							},
						},
					},
				},
			},
		},
	})

	ctx := &relay.RequestContext{
		ClientType: "app",
		BarePath:   "/getvinfo",
		ShareMode:  "stealth",
	}
	out := tx.ScrubResponse(rawJSON, "application/json; charset=utf-8", ctx)

	var parsed map[string]any
	if err := json.Unmarshal(out, &parsed); err != nil {
		t.Fatalf("expected valid JSON after embedded m3u8 scrub, got err=%v raw=%s", err, string(out))
	}
	cleaned := string(out)
	if strings.Contains(cleaned, "segmenttype=2") || strings.Contains(cleaned, "ad_001.ts") {
		t.Fatalf("expected ad segment stripped from embedded JSON m3u8, got: %s", cleaned)
	}
	if !strings.Contains(cleaned, "main_001.ts") || !strings.Contains(cleaned, "#EXTM3U") {
		t.Fatalf("expected main video segment preserved in embedded JSON m3u8, got: %s", cleaned)
	}
}

func TestTxspScrubResponse_PreviewMetaFullVsShort(t *testing.T) {
	tx := adapters.NewTxspAdapter()
	ctx := &relay.RequestContext{
		ClientType: "app",
		BarePath:   "/getvinfo",
		ShareMode:  "stealth",
	}

	fullResp := `{"em":0,"exem":0,"preview":300,"vl":{"vi":[{"st":2,"ch":2,"td":3600,"cl":{"ci":[{"cd":1800},{"cd":1800}]}}]}}`
	outFull := string(tx.ScrubResponse([]byte(fullResp), "application/json", ctx))
	var parsedFull map[string]any
	if err := json.Unmarshal([]byte(outFull), &parsedFull); err != nil {
		t.Fatalf("invalid json from full preview scrub: %v", err)
	}
	if got, ok := parsedFull["preview"].(float64); !ok || got != -8 {
		t.Fatalf("expected mislabeled full video preview=300 rewritten to -8, got %v (%s)", parsedFull["preview"], outFull)
	}

	shortResp := `{"em":0,"exem":0,"preview":300,"vl":{"vi":[{"st":2,"ch":2,"td":3600,"cl":{"ci":[{"cd":300}]}}]}}`
	outShort := string(tx.ScrubResponse([]byte(shortResp), "application/json", ctx))
	var parsedShort map[string]any
	if err := json.Unmarshal([]byte(outShort), &parsedShort); err != nil {
		t.Fatalf("invalid json from short preview scrub: %v", err)
	}
	if got, ok := parsedShort["preview"].(float64); !ok || got != 300 {
		t.Fatalf("expected real 300s trial preview preserved at 300, got %v (%s)", parsedShort["preview"], outShort)
	}
}

func TestTxspRewriteBody_AppViptype(t *testing.T) {
	tx := adapters.NewTxspAdapter()
	body := []byte("vid=x001&viptype=0&is_vip=0&hevclv=26&cKey=--013A_RAW&vusession=client_leak&vuserid=999")

	ctxVip := &relay.RequestContext{
		ClientType: "app",
		BarePath:   "/getvinfo",
		NoAccount:  false,
		Account:    &store.Account{ID: "acc_vip", Cookie: "vqq_vusession=abc"},
	}
	gotVip := string(tx.RewriteBody(body, "application/x-www-form-urlencoded", ctxVip))
	if !strings.Contains(gotVip, "viptype=1") || !strings.Contains(gotVip, "is_vip=1") {
		t.Fatalf("expected viptype=1 and is_vip=1 for VIP relay account, got: %s", gotVip)
	}
	if !strings.Contains(gotVip, "hevclv=33") || !strings.Contains(gotVip, "cKey=--013A_RAW") {
		t.Fatalf("expected hevclv=26 upgraded to 33 while preserving cKey for app /getvinfo, got: %s", gotVip)
	}
	if strings.Contains(gotVip, "client_leak") || strings.Contains(gotVip, "vuserid=999") {
		t.Fatalf("expected client auth fields stripped in RewriteBody, got: %s", gotVip)
	}

	ctxNoAcc := &relay.RequestContext{
		ClientType: "app",
		BarePath:   "/getvinfo",
		NoAccount:  true,
		Account:    nil,
	}
	gotNoAcc := string(tx.RewriteBody([]byte("vid=x001&viptype=0&is_vip=0&hevclv=26"), "application/x-www-form-urlencoded", ctxNoAcc))
	if !strings.Contains(gotNoAcc, "viptype=0") || !strings.Contains(gotNoAcc, "is_vip=0") || !strings.Contains(gotNoAcc, "hevclv=26") {
		t.Fatalf("expected viptype=0 and hevclv=26 unchanged when NoAccount=true, got: %s", gotNoAcc)
	}

	ctxTV := &relay.RequestContext{
		ClientType: "tv",
		BarePath:   "/getvinfo",
		NoAccount:  false,
		Account:    &store.Account{ID: "acc_vip", Cookie: "vqq_vusession=abc"},
	}
	gotTV := string(tx.RewriteBody([]byte("vid=x001&hevclv=26"), "application/x-www-form-urlencoded", ctxTV))
	if !strings.Contains(gotTV, "hevclv=26") {
		t.Fatalf("expected tv hevclv=26 untouched, got: %s", gotTV)
	}
}

