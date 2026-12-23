package adapters_test

import (
	"encoding/json"
	"net/http"
	"net/url"
	"strings"
	"testing"

	"media-relay-go/internal/adapters"
	"media-relay-go/internal/relay"
	"media-relay-go/internal/store"
)

func TestGenAndDecodeTxspCKey(t *testing.T) {
	ck := adapters.GenTxspCKey(adapters.TxspCKeyOptions{
		VID:      "o4103hfck0u",
		TM:       1797925393,
		AppVer:   "8.9.10.27885",
		Platform: 10901,
		GUID:     "a1b2c3d4e5f60123456789abcdef0123",
		Mode:     20737,
		SdtFrom:  "v1010",
		PkgName:  "com.tencent.qqlive",
		Ints:     []int32{1, -1, 3},
	})
	if ck == "" {
		t.Fatal("expected non-empty cKey")
	}

	dec, err := adapters.DecodeTxspCKey(ck)
	if err != nil {
		t.Fatalf("DecodeTxspCKey failed: %v", err)
	}
	if !dec.HeaderXorOk {
		t.Fatal("expected HeaderXorOk=true")
	}
	if !dec.ChecksumOk {
		t.Fatal("expected ChecksumOk=true")
	}
	if dec.Magic != 0x4db92f9a {
		t.Fatalf("unexpected magic: 0x%x", dec.Magic)
	}
	if dec.Mode != 20737 || dec.Platform != 10901 || dec.TM != 1797925393 {
		t.Fatalf("header mismatch: %+v", dec)
	}
	if dec.VID != "o4103hfck0u" || dec.AppVer != "8.9.10.27885" || dec.SdtFrom != "v1010" {
		t.Fatalf("fields mismatch: %+v", dec)
	}
	if dec.GUIDWith4 != "4a1b2c3d4e5f60123456789abcdef0123" {
		t.Fatalf("unexpected guid4: %s", dec.GUIDWith4)
	}
	if dec.PkgName != "com.tencent.qqlive" {
		t.Fatalf("unexpected pkgName: %s", dec.PkgName)
	}
}

func TestTxspDeviceProfileIsolationAndCKeyRecompute(t *testing.T) {
	tx := adapters.NewTxspAdapter()
	acc := &store.Account{
		Platform:    "txsp",
		ClientScope: "both",
		Cookie:      "vqq_vusession=pool_sess; vqq_vuserid=12345",
		DeviceProfile: map[string]string{
			"guid":     "a1b2c3d4e5f60123456789abcdef0123",
			"qimei36":  "111122223333444455556666777788889999",
			"q_ua":     "QV=3&PL=ADR&PR=VIDEO&VN=8.9.10.27885",
			"serialno": "BOUND_SN_001",
		},
	}

	if got := tx.AccountDefaultDeviceID(acc); got != "qimei36:111122223333444455556666777788889999" {
		t.Fatalf("unexpected AccountDefaultDeviceID: %q", got)
	}

	ctx := &relay.RequestContext{
		ClientType: "app",
		BarePath:   "/getvinfo",
		ShareMode:  "stealth",
		Account:    acc,
	}

	// 1. Header 中的真实 Qimei36 / Q-UA / Cookie vdevice_qimei36 全部统一替换为账号绑定指纹
	h := http.Header{}
	h.Set("Qimei36", "client_real_qimei_aaaa")
	h.Set("X-Qimei36", "client_real_qimei_aaaa")
	h.Set("Q-UA", "QV=3&PL=ADR&PR=CLIENT_REAL")
	h.Set("Cookie", "vdevice_qimei36=client_real_qimei_aaaa; vdevice_guid=client_real_guid_bbbb")
	tx.RewriteHeaders(h, ctx)
	if h.Get("Qimei36") != "111122223333444455556666777788889999" {
		t.Fatalf("Qimei36 not unified: %q", h.Get("Qimei36"))
	}
	if h.Get("X-Qimei36") != "111122223333444455556666777788889999" {
		t.Fatalf("X-Qimei36 not unified: %q", h.Get("X-Qimei36"))
	}
	if h.Get("Q-UA") != "QV=3&PL=ADR&PR=VIDEO&VN=8.9.10.27885" {
		t.Fatalf("Q-UA not unified: %q", h.Get("Q-UA"))
	}
	if !strings.Contains(h.Get("Cookie"), "vdevice_qimei36=111122223333444455556666777788889999") ||
		!strings.Contains(h.Get("Cookie"), "vdevice_guid=a1b2c3d4e5f60123456789abcdef0123") {
		t.Fatalf("Cookie device fingerprints not unified: %q", h.Get("Cookie"))
	}

	// 2. Query 中的 guid / qimei36 替换并重算 cKey
	rawURL := "/getvinfo?vid=o4103hfck0u&guid=client_real_guid&qimei36=client_real_qimei&tm=1797925393&platform=10901&appver=8.9.10.27885&sdtfrom=v1010&cKey=OLD_CLIENT_CKEY"
	rewrittenURL := tx.RewriteURL(rawURL, ctx)
	u, err := url.Parse(rewrittenURL)
	if err != nil {
		t.Fatal(err)
	}
	q := u.Query()
	if q.Get("guid") != "a1b2c3d4e5f60123456789abcdef0123" || q.Get("qimei36") != "111122223333444455556666777788889999" {
		t.Fatalf("query fingerprints not replaced: %s", rewrittenURL)
	}
	if q.Get("encryptVer") != "7.1" || q.Get("cKey") == "OLD_CLIENT_CKEY" {
		t.Fatalf("cKey/encryptVer not recomputed: %s", rewrittenURL)
	}
	dec, err := adapters.DecodeTxspCKey(q.Get("cKey"))
	if err != nil || !dec.HeaderXorOk || !dec.ChecksumOk || dec.GUIDWith4 != "4a1b2c3d4e5f60123456789abcdef0123" {
		t.Fatalf("recomputed query cKey invalid: dec=%+v err=%v", dec, err)
	}

	// 3. JSON batchvinfo 嵌套请求中的 qimei/guid/cKey 替换与重算
	jsonBody := `{"comm":{"qimei36":"client_real_qimei","guid":"client_real_guid"},"requests":{"__k":"vid=o4103hfck0u&qimei=client_real_qimei&guid=client_real_guid&tm=1797925393&cKey=OLD_CKEY"}}`
	rewrittenJSON := tx.RewriteBody([]byte(jsonBody), "application/json", ctx)
	var parsed map[string]any
	if err := json.Unmarshal(rewrittenJSON, &parsed); err != nil {
		t.Fatal(err)
	}
	comm := parsed["comm"].(map[string]any)
	if comm["qimei36"] != "111122223333444455556666777788889999" || comm["guid"] != "a1b2c3d4e5f60123456789abcdef0123" {
		t.Fatalf("JSON comm fingerprints not replaced: %+v", comm)
	}
	reqs := parsed["requests"].(map[string]any)
	subQS := reqs["__k"].(string)
	subVals, _ := url.ParseQuery(subQS)
	if subVals.Get("qimei") != "111122223333444455556666777788889999" || subVals.Get("guid") != "a1b2c3d4e5f60123456789abcdef0123" || subVals.Get("encryptVer") != "7.1" {
		t.Fatalf("nested batchvinfo query not updated: %s", subQS)
	}
}
