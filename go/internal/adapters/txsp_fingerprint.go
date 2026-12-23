package adapters

import (
	"encoding/json"
	"net/http"
	"net/url"
	"strconv"
	"strings"

	"media-relay-go/internal/relay"
	"media-relay-go/internal/store"
)

type txspDeviceProfile struct {
	GUID     string
	Qimei36  string
	QUA      string
	SerialNo string
	PkgName  string
}

func (p txspDeviceProfile) hasAny() bool {
	return p.GUID != "" || p.Qimei36 != "" || p.QUA != ""
}

func resolveTxspDeviceProfile(acc *store.Account, clientType string) txspDeviceProfile {
	if acc == nil {
		return txspDeviceProfile{}
	}
	var p txspDeviceProfile
	if len(acc.DeviceProfile) > 0 {
		p.GUID = firstNonEmpty(
			strings.TrimSpace(acc.DeviceProfile["guid"]),
			strings.TrimSpace(acc.DeviceProfile[clientType+"_guid"]),
			strings.TrimSpace(acc.DeviceProfile["vdevice_guid"]),
		)
		p.Qimei36 = firstNonEmpty(
			strings.TrimSpace(acc.DeviceProfile["qimei36"]),
			strings.TrimSpace(acc.DeviceProfile["qimei"]),
			strings.TrimSpace(acc.DeviceProfile["vdevice_qimei36"]),
		)
		p.QUA = firstNonEmpty(
			strings.TrimSpace(acc.DeviceProfile["q_ua"]),
			strings.TrimSpace(acc.DeviceProfile["qua"]),
			strings.TrimSpace(acc.DeviceProfile["Q-UA"]),
		)
		p.SerialNo = strings.TrimSpace(acc.DeviceProfile["serialno"])
		p.PkgName = strings.TrimSpace(acc.DeviceProfile["pkg_name"])
	}
	if p.Qimei36 == "" && acc.Cookie != "" {
		p.Qimei36 = strings.TrimSpace(extractCookieKV(acc.Cookie, "vdevice_qimei36"))
	}
	if p.GUID == "" && acc.Cookie != "" {
		p.GUID = strings.TrimSpace(extractCookieKV(acc.Cookie, "vdevice_guid"))
	}
	if p.PkgName == "" {
		if clientType == "tv" {
			p.PkgName = "com.ktcp.video"
		} else {
			p.PkgName = "com.tencent.qqlive"
		}
	}
	if p.SerialNo == "" {
		p.SerialNo = "null"
	}
	return p
}

// AccountDefaultDeviceID 返回账号绑定的默认设备指纹（供 /__relay_identity 与面板展示）。
func (t *TxspAdapter) AccountDefaultDeviceID(acc *store.Account) string {
	p := resolveTxspDeviceProfile(acc, "")
	if p.Qimei36 != "" {
		return "qimei36:" + strings.ToLower(p.Qimei36)
	}
	if p.GUID != "" {
		return "guid:" + p.GUID
	}
	return ""
}

func applyTxspProfileToHeaders(h http.Header, ctx *relay.RequestContext) {
	if ctx == nil || ctx.NoAccount || ctx.Account == nil {
		return
	}
	prof := resolveTxspDeviceProfile(ctx.Account, ctx.ClientType)
	if !prof.hasAny() {
		return
	}
	if prof.Qimei36 != "" {
		for _, hk := range []string{"Qimei36", "X-Qimei36", "Qimei", "X-Qimei"} {
			if k, _ := findHeaderCaseInsensitive(h, hk); k != "" {
				h.Set(k, prof.Qimei36)
			}
		}
		if h.Get("Qimei36") == "" {
			h.Set("Qimei36", prof.Qimei36)
		}
		if c := h.Get("Cookie"); c != "" {
			h.Set("Cookie", replaceCookieKV(c, "vdevice_qimei36", prof.Qimei36))
		}
		if k, v := findHeaderCaseInsensitive(h, "tv_cookie"); k != "" && v != "" {
			h[k] = []string{replaceCookieKV(v, "vdevice_qimei36", prof.Qimei36)}
		}
	}
	if prof.GUID != "" {
		if c := h.Get("Cookie"); c != "" {
			h.Set("Cookie", replaceCookieKV(c, "vdevice_guid", prof.GUID))
		}
		if k, v := findHeaderCaseInsensitive(h, "tv_cookie"); k != "" && v != "" {
			h[k] = []string{replaceCookieKV(v, "vdevice_guid", prof.GUID)}
		}
	}
	if prof.QUA != "" {
		for _, hk := range []string{"Q-UA", "Q-UA2", "X-Q-UA"} {
			if k, _ := findHeaderCaseInsensitive(h, hk); k != "" {
				h.Set(k, prof.QUA)
			}
		}
	}
}

func replaceCookieKV(cookieStr, key, newVal string) string {
	if cookieStr == "" || key == "" || newVal == "" {
		return cookieStr
	}
	segs := strings.Split(cookieStr, ";")
	out := make([]string, 0, len(segs))
	found := false
	for _, seg := range segs {
		seg = strings.TrimSpace(seg)
		if seg == "" {
			continue
		}
		k, _, ok := strings.Cut(seg, "=")
		if ok && strings.EqualFold(strings.TrimSpace(k), key) {
			if !found {
				out = append(out, strings.TrimSpace(k)+"="+newVal)
				found = true
			}
			continue
		}
		out = append(out, seg)
	}
	if !found {
		out = append(out, key+"="+newVal)
	}
	return strings.Join(out, "; ")
}

func parseUint32Default(s string, def uint32) uint32 {
	v, err := strconv.ParseUint(strings.TrimSpace(s), 10, 32)
	if err != nil || v == 0 {
		return def
	}
	return uint32(v)
}

func recomputeCKeyFromValues(q url.Values, prof txspDeviceProfile, clientType string) bool {
	if prof.GUID == "" {
		return false
	}
	hasCKey := q.Has("cKey") || q.Has("ckey")
	vid := firstNonEmpty(q.Get("vid"), q.Get("clip_vid"))
	if !hasCKey && vid == "" {
		return false
	}
	defPlatform := uint32(10901)
	defAppVer := "8.9.10.27885"
	defSdtFrom := "v1010"
	if clientType == "tv" {
		defPlatform = 10201
		defAppVer = "10.0.0.1000"
		defSdtFrom = "v5010"
	}
	tm := parseUint32Default(q.Get("tm"), 0)
	platform := parseUint32Default(q.Get("platform"), defPlatform)
	appver := firstNonEmpty(q.Get("appver"), q.Get("appVer"), defAppVer)
	sdtfrom := firstNonEmpty(q.Get("sdtfrom"), defSdtFrom)

	ck := GenTxspCKey(TxspCKeyOptions{
		VID:      vid,
		TM:       tm,
		AppVer:   appver,
		Platform: platform,
		GUID:     prof.GUID,
		Mode:     20737,
		SdtFrom:  sdtfrom,
		PkgName:  prof.PkgName,
		SerialNo: prof.SerialNo,
	})
	if q.Has("ckey") && !q.Has("cKey") {
		q.Set("ckey", ck)
	} else {
		q.Set("cKey", ck)
	}
	q.Set("encryptVer", "7.1")
	return true
}

func applyTxspProfileToQueryString(qs string, ctx *relay.RequestContext) (string, bool) {
	if qs == "" || ctx == nil || ctx.NoAccount || ctx.Account == nil {
		return qs, false
	}
	prof := resolveTxspDeviceProfile(ctx.Account, ctx.ClientType)
	if !prof.hasAny() {
		return qs, false
	}
	q, err := url.ParseQuery(qs)
	if err != nil {
		return qs, false
	}
	changed := false
	if prof.Qimei36 != "" {
		for _, qk := range []string{"qimei36", "qimei", "vdevice_qimei36"} {
			if q.Has(qk) {
				q.Set(qk, prof.Qimei36)
				changed = true
			}
		}
	}
	if prof.GUID != "" {
		if q.Has("guid") {
			q.Set("guid", prof.GUID)
			changed = true
		}
		if q.Has("vdevice_guid") {
			q.Set("vdevice_guid", prof.GUID)
			changed = true
		}
		if recomputeCKeyFromValues(q, prof, ctx.ClientType) {
			changed = true
		}
	}
	if !changed {
		return qs, false
	}
	return q.Encode(), true
}

func applyTxspProfileToJSONMap(m map[string]any, prof txspDeviceProfile, ctx *relay.RequestContext) bool {
	changed := false
	for k, v := range m {
		lk := strings.ToLower(k)
		switch val := v.(type) {
		case string:
			if prof.Qimei36 != "" && (lk == "qimei36" || lk == "qimei" || lk == "vdevice_qimei36") && val != prof.Qimei36 {
				m[k] = prof.Qimei36
				changed = true
			} else if prof.GUID != "" && (lk == "guid" || lk == "vdevice_guid") && val != prof.GUID {
				m[k] = prof.GUID
				changed = true
			} else if strings.Contains(val, "=") && (strings.Contains(val, "qimei") || strings.Contains(val, "guid") || strings.Contains(val, "cKey")) {
				if subQS, ok := applyTxspProfileToQueryString(val, ctx); ok {
					m[k] = subQS
					changed = true
				}
			}
		case map[string]any:
			if applyTxspProfileToJSONMap(val, prof, ctx) {
				changed = true
			}
		}
	}
	return changed
}

func applyTxspProfileToJSON(payload map[string]any, ctx *relay.RequestContext) bool {
	if ctx == nil || ctx.NoAccount || ctx.Account == nil {
		return false
	}
	prof := resolveTxspDeviceProfile(ctx.Account, ctx.ClientType)
	if !prof.hasAny() {
		return false
	}
	// 处理 JSON 顶层及嵌套 comm/requests 中的 qimei36/guid/内嵌表单
	changed := applyTxspProfileToJSONMap(payload, prof, ctx)
	// 确保 JSON 序列化可正常进行
	if changed {
		_, _ = json.Marshal(payload)
	}
	return changed
}
