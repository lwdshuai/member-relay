package adapters

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"html"
	"io"
	"log"
	"net/http"
	"net/url"
	"regexp"
	"strconv"
	"strings"
	"time"

	"media-relay-go/internal/relay"
	"media-relay-go/internal/store"
)

var (
	txspPlayurlRe      = regexp.MustCompile(`(?i)(/getvinfo|/getvi|/gv|/getvkey|/getvbkey|/batchvinfo|/i-tvbin/app/playable|/i-tvbin/pay/trial_act|/boss/(?:bak)?jgauth|/_ckc/|/getckc|drm.*license)`)
	txspNoAccountRe    = regexp.MustCompile(`(?i)(/checktime|/chktime|/getlogo|/i-tvbin/pay/get_pay_panel|/getconf|/GetTabRemoteConfig|/getvmind|/diffvmind|/livemsg|/style_factory|/pre_product/style_factory)`)
	txspXmlAdRe        = regexp.MustCompile(`(?is)<ad>.*?</ad>`)
	txspXmlM3U8Re      = regexp.MustCompile(`(?is)(<m3u8>)(.*?)(</m3u8>)`)
	txspXmlDrmRe       = regexp.MustCompile(`(?i)<drm>\s*[1-9]\d*\s*</drm>`)
	txspJsonDrmRe      = regexp.MustCompile(`(?i)"drm"\s*:\s*[1-9]\d*`)
	txspNonEmptyCkcRe  = regexp.MustCompile(`(?is)(<ckc>\s*[^<\s]+|"ckc"\s*:\s*"[^"\s]+")`)
	txspIdentRe        = regexp.MustCompile(`(?i)(/trpc\.anywhere_door\.account\.Account/|/tv/auth/|/user/refresh_token|/auth/get_auth_code|vip_info|user_info|get_user_info)`)
	txspAuthCookieRe   = regexp.MustCompile(`(?i)^(vqq_access_token|vqq_vusession|vqq_refresh_token|vqq_appid|vqq_openid|vqq_vuserid|v_vusession|v_vurefresh|v_qq_com_session_lapse_time|vqq_login_time_init|main_login|kt_userid|kt_login|kt_nick_name|ph_main_login|ph_vusession|access_token|openid|vusession|vuserid|uin|p_vuserid|old_main_login|old_openid|old_vuserid|tv_skey|uqm|loginv|is_vip)$`)
	txspRedactRe       = regexp.MustCompile(`(?i)(vqq_access_token|vqq_vusession|v_vusession|v_vurefresh|access_token|vusession|cookie)=[^&\s]*`)
	txspXmlCkcRe       = regexp.MustCompile(`(?is)<(ckc|drm_ckc|drmckc|license_url)>\s*(https?://[^<\s]+)\s*</(ckc|drm_ckc|drmckc|license_url)>`)
	txspJsonCkcRe      = regexp.MustCompile(`(?is)"(ckc|drm_ckc|drmckc|license_url|licenseUrl|ckc_url|ckcUrl)"\s*:\s*"(https?:(?:\\/|/)[^"]+)"`)
	txspJsonSecretRe   = regexp.MustCompile(`(?i)"(vqq_vusession|vusession|vqq_access_token|access_token|vqq_refresh_token|vqq_vuserid|vuserid|kt_userid|vqq_openid|openid|nick|login_name|uqm|loginv)"\s*:\s*"[^"]*"`)
	txspXmlSecretRe    = regexp.MustCompile(`(?is)<(vqq_vusession|vusession|vqq_access_token|access_token|vqq_refresh_token|vqq_vuserid|vuserid|kt_userid|vqq_openid|openid|nick|login_name|uqm|loginv)>[^<]*</(vqq_vusession|vusession|vqq_access_token|access_token|vqq_refresh_token|vqq_vuserid|vuserid|kt_userid|vqq_openid|openid|nick|login_name|uqm|loginv)>`)
)

type TxspAdapter struct {
	relay.BaseAdapter
}

func NewTxspAdapter() *TxspAdapter {
	return &TxspAdapter{
		BaseAdapter: relay.NewBaseAdapter(
			"txsp",
			"腾讯视频 (云视听极光/App)",
			map[int]relay.PortMeta{
				8611: {Sub: "vv", ClientType: "tv"},
				8612: {Sub: "tv", ClientType: "tv"},
				8613: {Sub: "ottpauth", ClientType: "tv"},
				8614: {Sub: "i", ClientType: "app"},
				8615: {Sub: "access", ClientType: "app"},
				8616: {Sub: "pbaccess", ClientType: "app"},
				8617: {Sub: "vv", ClientType: "app"},
				8618: {Sub: "ivapi", ClientType: "app"},
			},
			map[string]map[string]string{
				"tv": {
					"vv":       "vv.video.qq.com",
					"vv6":      "vv6.video.qq.com",
					"bkvv":     "bkvv.video.qq.com",
					"bkvv6":    "bkvv6.video.qq.com",
					"tv":       "tv.video.qq.com",
					"tv6":      "tv6.video.qq.com",
					"ott":      "ott.video.qq.com",
					"ottpauth": "ottpauth.yst.aisee.tv",
					"h5vv":     "h5vv.video.qq.com",
					"commdata": "commdata.v.qq.com",
					"appcfg":   "appcfg.v.qq.com",
					"infozb6":  "infozb6.video.qq.com",
				},
				"app": {
					"vv":       "vv.video.qq.com",
					"vv6":      "vv6.video.qq.com",
					"bkvv":     "bkvv.video.qq.com",
					"bkvv6":    "bkvv6.video.qq.com",
					"tv6":      "tv6.video.qq.com",
					"h5vv":     "h5vv.video.qq.com",
					"i":        "i.video.qq.com",
					"access":   "access.video.qq.com",
					"pbaccess": "pbaccess.video.qq.com",
					"ivapi":    "ivapi.video.qq.com",
					"hapi":     "hapi.video.qq.com",
					"commdata": "commdata.v.qq.com",
					"appcfg":   "appcfg.v.qq.com",
					"infozb6":  "infozb6.video.qq.com",
				},
			},
			[]relay.HostPattern{
				{Re: regexp.MustCompile(`(?i)ottpauth\.yst\.aisee\.tv$`), Sub: "ottpauth", ClientType: "tv"},
				{Re: regexp.MustCompile(`(?i)tv6?\.video\.qq\.com$`), Sub: "tv", ClientType: "tv"},
				{Re: regexp.MustCompile(`(?i)tv6\.aiseet\.atianqi\.com$`), Sub: "tv", ClientType: "tv"},
				{Re: regexp.MustCompile(`(?i)ott\.video\.qq\.com$`), Sub: "ott", ClientType: "tv"},
				{Re: regexp.MustCompile(`(?i)h5vv\.video\.qq\.com$`), Sub: "h5vv"},
				{Re: regexp.MustCompile(`(?i)^i\.video\.qq\.com$`), Sub: "i", ClientType: "app"},
				{Re: regexp.MustCompile(`(?i)^access\.video\.qq\.com$`), Sub: "access", ClientType: "app"},
				{Re: regexp.MustCompile(`(?i)^pbaccess\.video\.qq\.com$`), Sub: "pbaccess", ClientType: "app"},
				{Re: regexp.MustCompile(`(?i)^ivapi\.video\.qq\.com$`), Sub: "ivapi", ClientType: "app"},
				{Re: regexp.MustCompile(`(?i)^(vv|vv6|bkvv|bkvv6)\.video\.qq\.com$`), Sub: "vv"},
			},
			txspAuthCookieRe,
		),
	}
}

func (t *TxspAdapter) MatchHost(host string) bool {
	h := strings.ToLower(strings.TrimSpace(strings.Split(host, ":")[0]))
	return strings.HasSuffix(h, ".video.qq.com") ||
		strings.HasSuffix(h, ".v.qq.com") ||
		strings.HasSuffix(h, ".yst.aisee.tv") ||
		strings.HasSuffix(h, ".aiseet.atianqi.com") ||
		h == "l.qq.com" ||
		strings.HasSuffix(h, ".l.qq.com") ||
		strings.HasSuffix(h, ".gdt.qq.com")
}

func (t *TxspAdapter) IsPlayurl(r *http.Request, barePath, clientType string) bool {
	return txspPlayurlRe.MatchString(barePath)
}

func (t *TxspAdapter) IsNoAccountPath(r *http.Request, pathStr, sub, clientType, shareMode string) bool {
	if t.BaseAdapter.IsNoAccountPath(r, pathStr, sub, clientType, shareMode) {
		return true
	}
	if sub == "ivapi" || txspNoAccountRe.MatchString(pathStr) {
		return true
	}
	// /boss/(bak)?jgauth、/i-tvbin/app/playable、/i-tvbin/pay/trial_act、/_ckc/ 为播控/DRM校验接口，需注入池内 VIP 凭据
	if txspPlayurlRe.MatchString(pathStr) {
		return false
	}
	if shareMode == "stealth" && txspIdentRe.MatchString(pathStr) {
		return true
	}
	return false
}

// isTxspSVIP 判断池内账号是否为 SVIP（云视听专用），普通 App/Web VIP 看 TV SVIP 剧集需限 1080P (fhd) 避免退回试看。
func isTxspSVIP(acc *store.Account) bool {
	if acc == nil {
		return false
	}
	if tier := strings.ToLower(strings.TrimSpace(acc.Tokens["tier"])); tier == "svip" {
		return true
	} else if tier == "vip" {
		return false
	}
	meta := strings.ToLower(acc.Name + " " + acc.VIPLabel)
	if strings.Contains(meta, "svip") {
		return true
	}
	scope := strings.ToLower(strings.TrimSpace(acc.ClientScope))
	if scope == "app" || scope == "web" || strings.Contains(acc.Cookie, "v_vusession=") {
		return false
	}
	return scope == "tv" || scope == "both" || scope == ""
}

func isHighQualityDefn(defn string) bool {
	switch strings.ToLower(strings.TrimSpace(defn)) {
	case "uhd", "dolby", "hdr10", "imax", "4k", "fhd_4k", "8k", "suhd":
		return true
	}
	return false
}

// RewriteURL 规范化 libtvkplayer.so 短路径别名；当账号绑定了固定设备指纹时统一替换 Query 中的 qimei36/guid 并离线重算 cKey；
// 当以普通 VIP / Web VIP 账号服务云视听 TV 时，将超出 1080P 的清晰度降档至 fhd。
func (t *TxspAdapter) RewriteURL(rawURL string, ctx *relay.RequestContext) string {
	idx := strings.IndexByte(rawURL, '?')
	bare, qs := rawURL, ""
	if idx >= 0 {
		bare, qs = rawURL[:idx], rawURL[idx+1:]
	}
	changed := false
	switch bare {
	case "/getvi", "/gv":
		bare = "/getvinfo"
		changed = true
	case "/chktime":
		bare = "/checktime"
		changed = true
	}
	if ctx != nil && !ctx.NoAccount && ctx.Account != nil && ctx.ClientType == "tv" && !isTxspSVIP(ctx.Account) && qs != "" {
		lowBare := strings.ToLower(bare)
		if strings.Contains(lowBare, "getvinfo") || strings.Contains(lowBare, "batchvinfo") {
			if q, err := url.ParseQuery(qs); err == nil && isHighQualityDefn(q.Get("defn")) {
				q.Set("defn", "fhd")
				qs = q.Encode()
				changed = true
			}
		}
	}
	if qs != "" {
		if newQS, ok := applyTxspProfileToQueryString(qs, ctx); ok {
			qs = newQS
			changed = true
		}
	}
	if !changed {
		return rawURL
	}
	if qs == "" {
		return bare
	}
	return bare + "?" + qs
}

// RewriteHeaders 合并账号池 VIP Cookie、清洗/注入 tv_cookie 头，并在账号绑定固定设备指纹时统一替换 Qimei36/Q-UA/vdevice_qimei36。
func (t *TxspAdapter) RewriteHeaders(h http.Header, ctx *relay.RequestContext) {
	t.BaseAdapter.RewriteHeaders(h, ctx)
	tvCookieKey, tvCookieVal := findHeaderCaseInsensitive(h, "tv_cookie")

	if ctx.NoAccount || ctx.Account == nil {
		if tvCookieKey != "" {
			cleaned := t.StripAuthCookies(tvCookieVal)
			h.Del(tvCookieKey)
			if cleaned != "" {
				// 仅保留非账号的硬件能力参数（如 kt_from_apk_func / kt_license_account），确保上游格式完整且零凭据
				h["tv_cookie"] = []string{cleaned}
			}
		}
		return
	}

	cookie := mergeTxspAccountIntoCookie(h.Get("Cookie"), ctx.Account, false)
	if cookie != "" {
		h.Set("Cookie", cookie)
	}
	if tvCookieKey != "" {
		h.Del(tvCookieKey)
		mergedTV := mergeTxspAccountIntoCookie(t.StripAuthCookies(tvCookieVal), ctx.Account, true)
		if mergedTV != "" {
			h["tv_cookie"] = []string{mergedTV}
		}
	}
	applyTxspProfileToHeaders(h, ctx)
}

func findHeaderCaseInsensitive(h http.Header, target string) (string, string) {
	for k, vals := range h {
		if strings.EqualFold(k, target) && len(vals) > 0 {
			return k, vals[0]
		}
	}
	return "", ""
}

func mergeTxspAccountIntoCookie(baseCookie string, acc *store.Account, forTVHeader bool) string {
	var parts []string
	seen := make(map[string]bool)
	appendRaw := func(seg string) {
		seg = strings.TrimSpace(seg)
		if seg == "" {
			return
		}
		k, v, ok := strings.Cut(seg, "=")
		if !ok {
			return // 过滤 HttpOnly 等孤立标记片段
		}
		k = strings.TrimSpace(k)
		if k == "" || seen[k] {
			return
		}
		seen[k] = true
		parts = append(parts, k+"="+strings.TrimSpace(v))
	}
	for _, s := range strings.Split(baseCookie, ";") {
		appendRaw(s)
	}
	if acc.Cookie != "" {
		for _, s := range strings.Split(acc.Cookie, ";") {
			appendRaw(s)
		}
	}
	if len(acc.Tokens) > 0 {
		for _, k := range []string{"main_login", "vqq_appid", "vqq_openid", "vqq_vuserid", "vqq_access_token", "vqq_vusession", "v_vusession", "v_vurefresh", "v_qq_com_session_lapse_time", "uqm", "loginv", "kt_userid", "kt_login"} {
			if v := strings.TrimSpace(acc.Tokens[k]); v != "" {
				appendRaw(k + "=" + v)
			}
		}
	}
	allJoined := strings.Join(parts, "; ")
	if !seen["vqq_vusession"] {
		if v := extractCookieKV(allJoined, "v_vusession"); v != "" {
			appendRaw("vqq_vusession=" + v)
		}
	}
	if forTVHeader {
		// 云视听 tv_cookie 同时读取短键 vusession / vuserid / openid / access_token / is_vip
		if !seen["vusession"] {
			if v := firstNonEmpty(extractCookieKV(allJoined, "vqq_vusession"), extractCookieKV(allJoined, "v_vusession")); v != "" {
				appendRaw("vusession=" + v)
			}
		}
		if !seen["vuserid"] {
			if v := firstNonEmpty(extractCookieKV(allJoined, "vqq_vuserid"), acc.UID); v != "" {
				appendRaw("vuserid=" + v)
			}
		}
		if !seen["openid"] {
			if v := extractCookieKV(allJoined, "vqq_openid"); v != "" {
				appendRaw("openid=" + v)
			}
		}
		if !seen["access_token"] {
			if v := extractCookieKV(allJoined, "vqq_access_token"); v != "" {
				appendRaw("access_token=" + v)
			}
		}
		appendRaw("is_vip=1")
	}
	return strings.Join(parts, "; ")
}

func firstNonEmpty(vals ...string) string {
	for _, v := range vals {
		if s := strings.TrimSpace(v); s != "" {
			return s
		}
	}
	return ""
}

// RewriteBody 针对 POST /getvinfo 表单与 /boss/jgauth JSON 进行清晰度降档和登录态对齐，且保持 cKey/guid 原字节不变。
func (t *TxspAdapter) RewriteBody(body []byte, contentType string, ctx *relay.RequestContext) []byte {
	if len(body) == 0 || ctx == nil {
		return body
	}
	trim := strings.TrimSpace(string(body))
	ct := strings.ToLower(contentType)
	isTVNormalVIP := !ctx.NoAccount && ctx.Account != nil && ctx.ClientType == "tv" && !isTxspSVIP(ctx.Account)

	if strings.Contains(ct, "json") || strings.HasPrefix(trim, "{") {
		var payload map[string]any
		if json.Unmarshal([]byte(trim), &payload) != nil {
			return body
		}
		modified := false
		if isTVNormalVIP {
			if defn, ok := payload["defn"].(string); ok && isHighQualityDefn(defn) {
				payload["defn"] = "fhd"
				modified = true
			}
		}
		lowPath := strings.ToLower(ctx.BarePath)
		if strings.Contains(lowPath, "jgauth") {
			if ctx.Account != nil && !ctx.NoAccount {
				cookieJoin := mergeTxspAccountIntoCookie("", ctx.Account, true)
				if v, _ := payload["vuid"].(string); v == "" {
					if uid := firstNonEmpty(extractCookieKV(cookieJoin, "vuserid"), ctx.Account.UID); uid != "" {
						payload["vuid"] = uid
						modified = true
					}
				}
				if v, _ := payload["logintype"].(string); v == "" {
					if lt := firstNonEmpty(extractCookieKV(cookieJoin, "main_login"), extractCookieKV(cookieJoin, "kt_login"), "qq"); lt != "" {
						payload["logintype"] = lt
						modified = true
					}
				}
				if v, _ := payload["loginname"].(string); v == "" {
					if ln := firstNonEmpty(extractCookieKV(cookieJoin, "openid"), extractCookieKV(cookieJoin, "vuserid"), ctx.Account.UID); ln != "" {
						payload["loginname"] = ln
						modified = true
					}
				}
			}
		}
		if ctx.NoAccount || ctx.ShareMode == "stealth" {
			for _, sk := range []string{"vusession", "vqq_vusession", "access_token", "vqq_access_token"} {
				if _, exists := payload[sk]; exists {
					delete(payload, sk)
					modified = true
				}
			}
		}
		if applyTxspProfileToJSON(payload, ctx) {
			modified = true
		}
		if !modified {
			return body
		}
		out, err := json.Marshal(payload)
		if err != nil {
			return body
		}
		return out
	}

	if strings.Contains(ct, "x-www-form-urlencoded") || (!strings.HasPrefix(trim, "<") && strings.Contains(trim, "=")) {
		segs := strings.Split(string(body), "&")
		outSegs := make([]string, 0, len(segs))
		modified := false
		for _, seg := range segs {
			k, v, ok := strings.Cut(seg, "=")
			if !ok {
				outSegs = append(outSegs, seg)
				continue
			}
			lk := strings.ToLower(k)
			if isTVNormalVIP && lk == "defn" && isHighQualityDefn(v) {
				outSegs = append(outSegs, k+"=fhd")
				modified = true
				continue
			}
			// 部分模拟器/未通过 4K 硬件解码校验的设备仅上报 hevclv<=26 (1080P 上限)，导致上游不返回 uhd/suhd；
			// cKey 不校验 hevclv，App 带账号取流时提升至 33 (PLAYER_LEVEL_UHD) 可恢复 4K/臻彩MAX 选项。
			if ctx.ClientType == "app" && !ctx.NoAccount && ctx.Account != nil && lk == "hevclv" && isLowHevcLevel(v) {
				lowPath := strings.ToLower(ctx.BarePath)
				if lowPath == "" || strings.Contains(lowPath, "getvinfo") || strings.Contains(lowPath, "batchvinfo") {
					outSegs = append(outSegs, k+"=33")
					modified = true
					continue
				}
			}
			if (lk == "is_vip" || lk == "viptype") && !ctx.NoAccount && ctx.Account != nil && v == "0" {
				outSegs = append(outSegs, k+"=1")
				modified = true
				continue
			}
			if lk == "vusession" || lk == "vqq_vusession" || lk == "vuserid" || lk == "vqq_vuserid" || lk == "vqq_access_token" {
				modified = true
				continue
			}
			outSegs = append(outSegs, seg)
		}
		formBody := strings.Join(outSegs, "&")
		if newFormBody, ok := applyTxspProfileToQueryString(formBody, ctx); ok {
			return []byte(newFormBody)
		}
		if !modified {
			return body
		}
		return []byte(formBody)
	}
	return body
}

// ScrubResponse 将响应中的腾讯 DRM License (<ckc>/license_url) URL 重写走中转（以携带 VIP Cookie 请求 Key），并对敏感账号信息脱敏。
func txspAsFloat64(v any) (float64, bool) {
	switch n := v.(type) {
	case float64:
		return n, true
	case int:
		return float64(n), true
	case int64:
		return float64(n), true
	case string:
		var f float64
		err := json.Unmarshal([]byte(strings.TrimSpace(n)), &f)
		return f, err == nil
	default:
		return 0, false
	}
}

func txspMeasureM3U8Duration(m3u8 string) float64 {
	var total float64
	for _, line := range strings.Split(m3u8, "\n") {
		line = strings.TrimSpace(line)
		if !strings.HasPrefix(line, "#EXTINF:") {
			continue
		}
		rest := strings.TrimPrefix(line, "#EXTINF:")
		if comma := strings.IndexByte(rest, ','); comma >= 0 {
			rest = rest[:comma]
		}
		var sec float64
		if err := json.Unmarshal([]byte(strings.TrimSpace(rest)), &sec); err == nil && sec > 0 {
			total += sec
		}
	}
	return total
}

func txspFindMaxM3U8DurAny(v any) float64 {
	var best float64
	switch val := v.(type) {
	case string:
		if strings.Contains(val, "#EXTINF:") {
			if d := txspMeasureM3U8Duration(val); d > best {
				best = d
			}
		}
	case map[string]any:
		for _, child := range val {
			if d := txspFindMaxM3U8DurAny(child); d > best {
				best = d
			}
		}
	case []any:
		for _, child := range val {
			if d := txspFindMaxM3U8DurAny(child); d > best {
				best = d
			}
		}
	}
	return best
}

func txspMeasureStreamDuration(vi0 map[string]any) float64 {
	if maxM3U8 := txspFindMaxM3U8DurAny(vi0); maxM3U8 > 0 {
		return maxM3U8
	}
	var clips float64
	if cl, ok := vi0["cl"].(map[string]any); ok {
		if ci, ok := cl["ci"].([]any); ok {
			for _, item := range ci {
				m, ok := item.(map[string]any)
				if !ok {
					continue
				}
				if cd, ok := txspAsFloat64(m["cd"]); ok && cd > 0 {
					clips += cd
				}
			}
		}
	}
	return clips
}

func replaceTopLevelJsonNumberField(s, key, newVal string) string {
	depth := 0
	inStr := false
	escaped := false
	for i := 0; i < len(s); i++ {
		c := s[i]
		if inStr {
			if escaped {
				escaped = false
			} else if c == '\\' {
				escaped = true
			} else if c == '"' {
				inStr = false
			}
			continue
		}
		switch c {
		case '{', '[':
			depth++
		case '}', ']':
			depth--
		case '"':
			if depth != 1 {
				inStr = true
				continue
			}
			end := i + 1
			esc := false
			for end < len(s) {
				ch := s[end]
				if esc {
					esc = false
				} else if ch == '\\' {
					esc = true
				} else if ch == '"' {
					break
				}
				end++
			}
			if end >= len(s) {
				return s
			}
			var k string
			if err := json.Unmarshal([]byte(s[i:end+1]), &k); err == nil && k == key {
				j := end + 1
				for j < len(s) && (s[j] == ' ' || s[j] == '\t' || s[j] == '\r' || s[j] == '\n') {
					j++
				}
				if j < len(s) && s[j] == ':' {
					j++
					for j < len(s) && (s[j] == ' ' || s[j] == '\t' || s[j] == '\r' || s[j] == '\n') {
						j++
					}
					valStart := j
					for j < len(s) && ((s[j] >= '0' && s[j] <= '9') || s[j] == '-' || s[j] == '+' || s[j] == '.' || s[j] == 'e' || s[j] == 'E') {
						j++
					}
					if j > valStart {
						return s[:valStart] + newVal + s[j:]
					}
				}
			}
			i = end
		}
	}
	return s
}

// scrubTxspPreviewMeta 仅在已确认上游返回完整全片正片（ch>=1 && st==2 && td>600 且实际流时长远超 preview）时，
// 将误标的顶层 preview（如 300/510）置为 -8，消除 App 端起播初期的“可试看5分钟”提示条。
func scrubTxspPreviewMeta(s string) string {
	trim := strings.TrimSpace(s)
	if !strings.HasPrefix(trim, "{") || !strings.Contains(s, `"preview"`) {
		return s
	}
	var root map[string]any
	if err := json.Unmarshal([]byte(s), &root); err != nil {
		return s
	}
	previewVal, ok := txspAsFloat64(root["preview"])
	if !ok || previewVal <= 0 {
		return s
	}
	if em, ok := txspAsFloat64(root["em"]); !ok || em != 0 {
		return s
	}
	if exem, ok := txspAsFloat64(root["exem"]); ok && exem != 0 {
		return s
	}
	vl, ok := root["vl"].(map[string]any)
	if !ok {
		return s
	}
	viList, ok := vl["vi"].([]any)
	if !ok || len(viList) == 0 {
		return s
	}
	vi0, ok := viList[0].(map[string]any)
	if !ok {
		return s
	}
	ch, _ := txspAsFloat64(vi0["ch"])
	st, _ := txspAsFloat64(vi0["st"])
	td, _ := txspAsFloat64(vi0["td"])
	if st != 2 || ch < 1 || td <= 600 || previewVal >= td*0.9 {
		return s
	}
	actualDur := txspMeasureStreamDuration(vi0)
	if actualDur <= previewVal+60 || actualDur < td*0.8 {
		return s
	}
	return replaceTopLevelJsonNumberField(s, "preview", "-8")
}

// stripTxspJsonEmbeddedM3U8Ads 从 otype=ojson 等 JSON 响应的字符串字面量中提取内嵌 M3U8，
// 解码后调用 stripTxspM3U8Ads 剥除剧场标版/SSAI 广告切片，再保留原始字面量风格无损写回 JSON。
func stripTxspJsonEmbeddedM3U8Ads(s string) string {
	var b strings.Builder
	lastWrite := 0
	pos := 0
	for pos < len(s) {
		idx := strings.Index(s[pos:], `"#EXTM3U`)
		if idx < 0 {
			break
		}
		quoteStart := pos + idx
		bs := 0
		for j := quoteStart - 1; j >= 0 && s[j] == '\\'; j-- {
			bs++
		}
		if bs%2 == 1 {
			pos = quoteStart + 1
			continue
		}
		end := quoteStart + 1
		escaped := false
		for end < len(s) {
			c := s[end]
			if escaped {
				escaped = false
			} else if c == '\\' {
				escaped = true
			} else if c == '"' {
				break
			}
			end++
		}
		if end >= len(s) {
			break
		}
		rawLit := s[quoteStart : end+1]
		var decoded string
		if err := json.Unmarshal([]byte(rawLit), &decoded); err == nil && strings.HasPrefix(decoded, "#EXTM3U") {
			if cleaned := stripTxspM3U8Ads(decoded); cleaned != decoded {
				var buf bytes.Buffer
				enc := json.NewEncoder(&buf)
				enc.SetEscapeHTML(false)
				if err := enc.Encode(cleaned); err == nil {
					encodedLit := strings.TrimSuffix(buf.String(), "\n")
					b.WriteString(s[lastWrite:quoteStart])
					b.WriteString(encodedLit)
					lastWrite = end + 1
				}
			}
		}
		pos = end + 1
	}
	if lastWrite == 0 {
		return s
	}
	b.WriteString(s[lastWrite:])
	return b.String()
}

func (t *TxspAdapter) ScrubResponse(body []byte, contentType string, ctx *relay.RequestContext) []byte {
	if len(body) == 0 {
		return body
	}
	s := string(body)

	// 仅在 stealth 或有效请求上下文时脱敏账号凭据，绝不改动流 URL/fvkey/nonce
	if ctx == nil || ctx.ShareMode == "" || ctx.ShareMode == "stealth" {
		s = txspJsonSecretRe.ReplaceAllString(s, `"$1":""`)
		s = txspXmlSecretRe.ReplaceAllString(s, `<$1></$1>`)
	}

	if ctx != nil && ctx.Req != nil && ctx.Req.Host != "" {
		prefix := "http://" + ctx.Req.Host
		if ctx.PathKey != "" {
			prefix += "/_rk/" + ctx.PathKey
		}
		if ctx.PathRoutePrefix != "" {
			prefix += ctx.PathRoutePrefix
		}
		rewriteLicense := func(rawLic string) (string, bool) {
			u, err := url.Parse(strings.TrimSpace(rawLic))
			if err != nil || (u.Scheme != "http" && u.Scheme != "https") {
				return "", false
			}
			host := u.Hostname()
			if host == "" || !t.MatchHost(host) || strings.ContainsAny(host, "/@:\\ \t\r\n") {
				return "", false
			}
			return prefix + "/_ckc/" + u.Scheme + "/" + host + u.RequestURI(), true
		}

		s = txspXmlCkcRe.ReplaceAllStringFunc(s, func(m string) string {
			sub := txspXmlCkcRe.FindStringSubmatch(m)
			if len(sub) != 4 || !strings.EqualFold(sub[1], sub[3]) {
				return m
			}
			decoded := html.UnescapeString(sub[2])
			rewritten, ok := rewriteLicense(decoded)
			if !ok {
				return m
			}
			escaped := strings.ReplaceAll(rewritten, "&", "&amp;")
			return "<" + sub[1] + ">" + escaped + "</" + sub[3] + ">"
		})

		s = txspJsonCkcRe.ReplaceAllStringFunc(s, func(m string) string {
			sub := txspJsonCkcRe.FindStringSubmatch(m)
			if len(sub) != 3 {
				return m
			}
			decoded := strings.ReplaceAll(sub[2], `\/`, `/`)
			decoded = strings.ReplaceAll(decoded, `\u0026`, `&`)
			rewritten, ok := rewriteLicense(decoded)
			if !ok {
				return m
			}
			escapedJSON, _ := json.Marshal(rewritten)
			return `"` + sub[1] + `":` + string(escapedJSON)
		})
	}

	// 清除服务端内嵌贴片广告节点及 SSAI segmenttype=2 广告切片
	s = txspXmlAdRe.ReplaceAllString(s, `<ad></ad>`)
	s = stripTxspJsonAdObject(s)
	if strings.Contains(strings.ToLower(s), "<m3u8>") {
		s = txspXmlM3U8Re.ReplaceAllStringFunc(s, func(m string) string {
			sub := txspXmlM3U8Re.FindStringSubmatch(m)
			if len(sub) != 4 {
				return m
			}
			return sub[1] + stripTxspM3U8Ads(sub[2]) + sub[3]
		})
	} else if strings.HasPrefix(strings.TrimSpace(s), "#EXTM3U") || strings.Contains(strings.ToLower(contentType), "mpegurl") {
		s = stripTxspM3U8Ads(s)
	} else if (strings.HasPrefix(strings.TrimSpace(s), "{") || strings.HasPrefix(strings.TrimSpace(s), "[")) && strings.Contains(s, `"#EXTM3U`) {
		s = stripTxspJsonEmbeddedM3U8Ads(s)
	}
	s = scrubTxspPreviewMeta(s)

	// 仅在确定无任何真实加密特征时（<enc>0</enc> 且无 ckc/license_url/#EXT-X-KEY）将误标的 drm 置 0，
	// 避免 Widevine HAL 故障设备在纯明文 1080P/4K 流上卡死并降级至 480P。
	if !txspHasRealEncryption(s) && (strings.Contains(s, "<vi>") || strings.Contains(s, `"vl"`) || strings.Contains(strings.ToLower(s), "<enc>0</enc>") || strings.Contains(strings.ToLower(s), `"enc":0`)) {
		s = txspXmlDrmRe.ReplaceAllString(s, `<drm>0</drm>`)
		s = txspJsonDrmRe.ReplaceAllString(s, `"drm":0`)
	}
	if ctx != nil && strings.Contains(strings.ToLower(ctx.BarePath), "getvinfo") {
		logTxspVinfoSummary(ctx, s)
	}

	return []byte(s)
}

func isLowHevcLevel(v string) bool {
	switch strings.TrimSpace(v) {
	case "1", "6", "11", "16", "21", "26":
		return true
	}
	return false
}

func logTxspVinfoSummary(ctx *relay.RequestContext, s string) {
	keys := []string{"defn", "hevclv", "drm", "spsfrhdr", "spvideo"}
	vals := make(map[string]string, len(keys))
	if ctx != nil && ctx.Req != nil && ctx.Req.URL != nil {
		q := ctx.Req.URL.Query()
		for _, k := range keys {
			vals[k] = q.Get(k)
		}
	}
	if ctx != nil && len(ctx.ReqBody) > 0 {
		bodyStr := strings.TrimSpace(string(ctx.ReqBody))
		if strings.HasPrefix(bodyStr, "{") {
			var jb map[string]any
			if json.Unmarshal([]byte(bodyStr), &jb) == nil {
				for _, k := range keys {
					if vals[k] == "" && jb[k] != nil {
						vals[k] = fmt.Sprintf("%v", jb[k])
					}
				}
			}
		} else if q, err := url.ParseQuery(bodyStr); err == nil {
			for _, k := range keys {
				vals[k] = firstNonEmpty(vals[k], q.Get(k))
			}
		}
	}
	var m map[string]any
	if err := json.Unmarshal([]byte(strings.TrimSpace(s)), &m); err != nil {
		return
	}
	var fl []string
	if flMap, ok := m["fl"].(map[string]any); ok {
		if fiList, ok := flMap["fi"].([]any); ok {
			for _, item := range fiList {
				if fi, ok := item.(map[string]any); ok {
					fl = append(fl, fmt.Sprintf("%v(%v,vip=%v,drm=%v,sl=%v)", fi["name"], fi["cname"], fi["vip"], fi["drm"], fi["sl"]))
				}
			}
		}
	}
	log.Printf("[TXSP-VINFO] client=%s req_defn=%s hevclv=%s drm=%s spsfrhdr=%s spvideo=%s em=%v exem=%v preview=%v td=%v dltype=%v formats=[%s]",
		ctx.ClientType, vals["defn"], vals["hevclv"], vals["drm"], vals["spsfrhdr"], vals["spvideo"], m["em"], m["exem"], m["preview"], m["td"], m["dltype"], strings.Join(fl, ", "))
}

func txspHasRealEncryption(s string) bool {
	low := strings.ToLower(s)
	if strings.Contains(low, "#ext-x-key") || strings.Contains(low, "#ext-x-session-key") {
		return true
	}
	if strings.Contains(low, "<enc>1</enc>") || strings.Contains(low, `"enc":1`) || strings.Contains(low, `"enc": 1`) {
		return true
	}
	if strings.Contains(low, "license_url") || strings.Contains(low, "getckc") || strings.Contains(low, "/_ckc/") {
		return true
	}
	return txspNonEmptyCkcRe.MatchString(s)
}

func stripTxspJsonAdObject(s string) string {
	idx := strings.Index(s, `"ad":{`)
	if idx < 0 {
		return s
	}
	startBrace := idx + len(`"ad":{`) - 1
	depth := 0
	inStr := false
	escaped := false
	for i := startBrace; i < len(s); i++ {
		c := s[i]
		if escaped {
			escaped = false
			continue
		}
		if inStr {
			if c == '\\' {
				escaped = true
			} else if c == '"' {
				inStr = false
			}
			continue
		}
		if c == '"' {
			inStr = true
			continue
		}
		if c == '{' {
			depth++
		} else if c == '}' {
			depth--
			if depth == 0 {
				return s[:startBrace] + `{}` + s[i+1:]
			}
		}
	}
	return s
}

func stripTxspM3U8Ads(raw string) string {
	if !strings.Contains(strings.ToLower(raw), "segmenttype=2") {
		return raw
	}
	normalized := strings.ReplaceAll(raw, "\r\n", "\n")
	lines := strings.Split(normalized, "\n")
	out := make([]string, 0, len(lines))
	inAd := false
	for _, line := range lines {
		trim := strings.TrimSpace(line)
		low := strings.ToLower(trim)
		if strings.Contains(low, "segmenttype=2") {
			// 回溯清除属于此广告切片的紧邻前导标签（#EXTINF、#EXT-X-BYTERANGE、前置 #EXT-X-DISCONTINUITY/#EXT-X-CUE-OUT）
			for len(out) > 0 {
				prev := strings.ToLower(strings.TrimSpace(out[len(out)-1]))
				if prev == "" ||
					strings.HasPrefix(prev, "#extinf:") ||
					strings.HasPrefix(prev, "#ext-x-byterange:") ||
					strings.HasPrefix(prev, "#ext-x-discontinuity") ||
					strings.HasPrefix(prev, "#ext-x-cue-out") {
					out = out[:len(out)-1]
					if strings.HasPrefix(prev, "#ext-x-discontinuity") || strings.HasPrefix(prev, "#ext-x-cue-out") {
						break
					}
					continue
				}
				break
			}
			inAd = true
			continue
		}
		if inAd && (strings.HasPrefix(low, "#ext-x-discontinuity") || strings.HasPrefix(low, "#ext-x-cue-in")) {
			inAd = false
			continue
		}
		out = append(out, line)
	}
	return strings.Join(out, "\n")
}

func extractCookieKV(cookieStr, key string) string {
	for _, seg := range strings.Split(cookieStr, ";") {
		seg = strings.TrimSpace(seg)
		if k, v, ok := strings.Cut(seg, "="); ok && strings.TrimSpace(k) == key {
			return strings.TrimSpace(v)
		}
	}
	return ""
}

func mergeCookieUpdates(oldCookie string, setCookies []string) (string, map[string]string) {
	order := make([]string, 0, 16)
	kv := make(map[string]string)
	addPair := func(k, v string) {
		k = strings.TrimSpace(k)
		v = strings.TrimSpace(v)
		if k == "" {
			return
		}
		if _, exists := kv[k]; !exists {
			order = append(order, k)
		}
		kv[k] = v
	}
	for _, seg := range strings.Split(oldCookie, ";") {
		if k, v, ok := strings.Cut(strings.TrimSpace(seg), "="); ok {
			addPair(k, v)
		}
	}
	updated := make(map[string]string)
	for _, line := range setCookies {
		seg := strings.TrimSpace(strings.Split(line, ";")[0])
		if k, v, ok := strings.Cut(seg, "="); ok {
			k = strings.TrimSpace(k)
			v = strings.TrimSpace(v)
			addPair(k, v)
			updated[k] = v
		}
	}
	out := make([]string, 0, len(order))
	for _, k := range order {
		out = append(out, k+"="+kv[k])
	}
	return strings.Join(out, "; "), updated
}

func (t *TxspAdapter) RedactURL(rawURL string) string {
	return txspRedactRe.ReplaceAllString(rawURL, "$1=***")
}

// RefreshAccount 支持三条刷新路径：
// 1) App 端显式抓包 protobuf: POST https://i.video.qq.com/trpc.anywhere_door.account.Account/Refresh
// 2) App 端原生票据 JSON 网关: POST https://pbaccess.video.qq.com/trpc.anywhere_door.account.Account/Refresh
// 3) Web 端 QQ/微信票据刷新: POST https://pbaccess.video.qq.com/trpc.video_account_login.web_login_trpc.WebLoginTrpc/NewRefresh?video_appid=3000010&vversion_platform=2
func (t *TxspAdapter) RefreshAccount(ctx context.Context, client *http.Client, acc *store.Account) (bool, string) {
	if acc == nil {
		return false, "missing account"
	}
	rawBody := ""
	if acc.Tokens != nil {
		rawBody = strings.TrimSpace(acc.Tokens["refreshBody"])
	}
	if rawBody != "" {
		return t.refreshAppProtobuf(ctx, client, acc, rawBody)
	}
	if hasTxspAppRefreshCreds(acc) {
		return t.refreshAppAccountJSON(ctx, client, acc)
	}
	hasWebRefresh := strings.Contains(acc.Cookie, "v_vurefresh=") || strings.Contains(acc.Cookie, "v_vusession=") ||
		(acc.Tokens != nil && (acc.Tokens["v_vurefresh"] != "" || acc.Tokens["v_vusession"] != "" || acc.Tokens["webRefresh"] != ""))
	if hasWebRefresh {
		return t.refreshWebNewRefresh(ctx, client, acc)
	}
	return false, "missing tokens.refreshBody (App protobuf) or v_vurefresh/v_vusession"
}

func hasTxspAppRefreshCreds(acc *store.Account) bool {
	if acc == nil || acc.Tokens == nil {
		return false
	}
	if strings.ToLower(strings.TrimSpace(acc.ClientScope)) == "web" {
		return false
	}
	if strings.TrimSpace(firstNonEmpty(acc.Tokens["video_appid"], extractCookieKV(acc.Cookie, "video_appid"))) == "3000010" {
		return false
	}
	hasRefresh := firstNonEmpty(acc.Tokens["v_vurefresh"], acc.Tokens["vurefresh"], extractCookieKV(acc.Cookie, "v_vurefresh")) != ""
	if !hasRefresh {
		return false
	}
	hasAppOAuth := (firstNonEmpty(acc.Tokens["vqq_openid"], extractCookieKV(acc.Cookie, "vqq_openid")) != "" &&
		firstNonEmpty(acc.Tokens["vqq_access_token"], extractCookieKV(acc.Cookie, "vqq_access_token")) != "") ||
		firstNonEmpty(acc.Tokens["vqq_vusession"], extractCookieKV(acc.Cookie, "vqq_vusession")) != ""
	return hasAppOAuth
}

func txspJSONRetNonZero(v any) (int, bool) {
	if v == nil {
		return 0, false
	}
	switch n := v.(type) {
	case float64:
		return int(n), int(n) != 0
	case int:
		return n, n != 0
	case int64:
		return int(n), n != 0
	case string:
		iv, err := strconv.Atoi(strings.TrimSpace(n))
		return iv, err == nil && iv != 0
	default:
		return 0, false
	}
}

func (t *TxspAdapter) refreshAppAccountJSON(ctx context.Context, client *http.Client, acc *store.Account) (bool, string) {
	type thirdInfoBody struct {
		ThirdType    int    `json:"third_type"`
		AppID        string `json:"app_id,omitempty"`
		OpenID       string `json:"open_id,omitempty"`
		AccessToken  string `json:"access_token,omitempty"`
		RefreshToken string `json:"refresh_token,omitempty"`
	}
	type appRefreshBody struct {
		Vuid      int64          `json:"vuid,omitempty"`
		Vusession string         `json:"vusession,omitempty"`
		Vurefresh string         `json:"vurefresh,omitempty"`
		ThirdInfo *thirdInfoBody `json:"third_info,omitempty"`
	}

	vuidStr := firstNonEmpty(acc.Tokens["vqq_vuserid"], acc.Tokens["v_vuserid"], acc.Tokens["vuserid"],
		extractCookieKV(acc.Cookie, "vqq_vuserid"), extractCookieKV(acc.Cookie, "vuserid"), acc.UID)
	vuid, _ := strconv.ParseInt(vuidStr, 10, 64)
	vusession := firstNonEmpty(acc.Tokens["vqq_vusession"], acc.Tokens["v_vusession"], acc.Tokens["vusession"],
		extractCookieKV(acc.Cookie, "vqq_vusession"), extractCookieKV(acc.Cookie, "v_vusession"), extractCookieKV(acc.Cookie, "vusession"))
	vurefresh := firstNonEmpty(acc.Tokens["v_vurefresh"], acc.Tokens["vurefresh"], extractCookieKV(acc.Cookie, "v_vurefresh"))

	loginType := strings.ToLower(firstNonEmpty(acc.Tokens["loginType"], acc.Tokens["main_login"], acc.Tokens["v_main_login"],
		extractCookieKV(acc.Cookie, "main_login"), extractCookieKV(acc.Cookie, "v_main_login"), "qq"))
	thirdType := 1
	if strings.Contains(loginType, "wx") || strings.Contains(loginType, "wechat") {
		thirdType = 2
	}
	appID := firstNonEmpty(acc.Tokens["vqq_appid"], acc.Tokens["v_t_appid"], extractCookieKV(acc.Cookie, "vqq_appid"), extractCookieKV(acc.Cookie, "v_t_appid"))
	openID := firstNonEmpty(acc.Tokens["vqq_openid"], acc.Tokens["v_t_openid"], extractCookieKV(acc.Cookie, "vqq_openid"), extractCookieKV(acc.Cookie, "v_t_openid"))
	accessToken := firstNonEmpty(acc.Tokens["vqq_access_token"], acc.Tokens["v_t_access_token"], extractCookieKV(acc.Cookie, "vqq_access_token"), extractCookieKV(acc.Cookie, "v_t_access_token"))
	refreshToken := firstNonEmpty(acc.Tokens["vqq_refresh_token"], acc.Tokens["v_t_refresh_token"], extractCookieKV(acc.Cookie, "vqq_refresh_token"), extractCookieKV(acc.Cookie, "v_t_refresh_token"))

	reqPayload := appRefreshBody{
		Vuid:      vuid,
		Vusession: vusession,
		Vurefresh: vurefresh,
	}
	if openID != "" || accessToken != "" {
		reqPayload.ThirdInfo = &thirdInfoBody{
			ThirdType:    thirdType,
			AppID:        appID,
			OpenID:       openID,
			AccessToken:  accessToken,
			RefreshToken: refreshToken,
		}
	}
	bodyBytes, _ := json.Marshal(reqPayload)
	endpoint := "https://pbaccess.video.qq.com/trpc.anywhere_door.account.Account/Refresh"
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, endpoint, bytes.NewReader(bodyBytes))
	if err != nil {
		return false, err.Error()
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("User-Agent", "qqlive")
	req.Header.Set("Origin", "https://v.qq.com")
	req.Header.Set("Referer", "https://v.qq.com/")

	var tokenPairs []string
	for _, k := range []string{
		"v_vusession", "v_vurefresh", "v_vuserid", "v_t_appid", "v_t_openid",
		"v_t_access_token", "v_t_refresh_token", "v_main_login", "v_login_time_init",
		"vdevice_guid", "video_appid", "vqq_vusession", "vqq_vuserid", "vqq_access_token",
		"vqq_refresh_token", "vqq_openid", "vqq_appid", "vusession", "vuserid",
	} {
		if v := strings.TrimSpace(acc.Tokens[k]); v != "" {
			tokenPairs = append(tokenPairs, k+"="+v)
		}
	}
	if cookieStr, _ := mergeCookieUpdates(acc.Cookie, tokenPairs); cookieStr != "" {
		req.Header.Set("Cookie", cookieStr)
	}

	resp, err := client.Do(req)
	if err != nil {
		return false, err.Error()
	}
	defer resp.Body.Close()
	respBody, _ := io.ReadAll(io.LimitReader(resp.Body, 1<<20))

	if acc.Tokens == nil {
		acc.Tokens = make(map[string]string)
	}
	if sc := resp.Header.Values("Set-Cookie"); len(sc) > 0 {
		var updated map[string]string
		acc.Cookie, updated = mergeCookieUpdates(acc.Cookie, sc)
		for k, v := range updated {
			if k == "v_vusession" || k == "v_vurefresh" || k == "vqq_vusession" || k == "vusession" {
				acc.Tokens[k] = v
			}
		}
	}
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return false, fmt.Sprintf("%s: %s", resp.Status, strings.TrimSpace(string(respBody)))
	}
	var parsed struct {
		Ret       any    `json:"ret"`
		Msg       string `json:"msg"`
		Vuid      any    `json:"vuid"`
		Vusession string `json:"vusession"`
		ExpireTS  any    `json:"vusession_expire_timestamp"`
		Vurefresh string `json:"vurefresh"`
		ThirdInfo *struct {
			AppID        string `json:"app_id"`
			OpenID       string `json:"open_id"`
			AccessToken  string `json:"access_token"`
			RefreshToken string `json:"refresh_token"`
		} `json:"third_info"`
	}
	if err := json.Unmarshal(respBody, &parsed); err != nil {
		return false, fmt.Sprintf("app Account/Refresh invalid json: %s", strings.TrimSpace(string(respBody)))
	}
	if retCode, nonZero := txspJSONRetNonZero(parsed.Ret); nonZero {
		return false, fmt.Sprintf("app refresh ret=%d msg=%s", retCode, parsed.Msg)
	}
	if strings.TrimSpace(parsed.Vusession) == "" {
		return false, fmt.Sprintf("app refresh empty vusession (ret=%v msg=%s)", parsed.Ret, parsed.Msg)
	}

	var bodyUpdates []string
	syncKV := func(keys []string, val string) {
		val = strings.TrimSpace(val)
		if val == "" {
			return
		}
		for _, k := range keys {
			acc.Tokens[k] = val
			bodyUpdates = append(bodyUpdates, k+"="+val)
		}
	}
	syncKV([]string{"vqq_vusession", "v_vusession", "vusession"}, parsed.Vusession)
	syncKV([]string{"v_vurefresh"}, parsed.Vurefresh)
	if parsed.ThirdInfo != nil {
		syncKV([]string{"vqq_access_token", "v_t_access_token"}, parsed.ThirdInfo.AccessToken)
		syncKV([]string{"vqq_refresh_token", "v_t_refresh_token"}, parsed.ThirdInfo.RefreshToken)
		syncKV([]string{"vqq_openid", "v_t_openid"}, parsed.ThirdInfo.OpenID)
		syncKV([]string{"vqq_appid", "v_t_appid"}, parsed.ThirdInfo.AppID)
	}
	if parsed.Vuid != nil {
		if uidStr := strings.TrimSpace(fmt.Sprint(parsed.Vuid)); uidStr != "" && uidStr != "<nil>" && uidStr != "0" {
			syncKV([]string{"vqq_vuserid", "v_vuserid", "vuserid"}, uidStr)
		}
	}
	nowSecStr := strconv.FormatInt(time.Now().Unix(), 10)
	syncKV([]string{"v_login_time_init"}, nowSecStr)
	if len(bodyUpdates) > 0 {
		acc.Cookie, _ = mergeCookieUpdates(acc.Cookie, bodyUpdates)
	}
	acc.LastRefresh = time.Now().UnixMilli()
	acc.FailCount = 0
	acc.Valid = true
	return true, "app Account/Refresh OK (" + resp.Status + ")"
}

func (t *TxspAdapter) refreshAppProtobuf(ctx context.Context, client *http.Client, acc *store.Account, rawBody string) (bool, string) {
	var payload []byte
	var err error
	if strings.HasPrefix(rawBody, "hex:") {
		payload, err = hex.DecodeString(strings.TrimPrefix(rawBody, "hex:"))
	} else {
		payload, err = base64.StdEncoding.DecodeString(rawBody)
	}
	if err != nil || len(payload) == 0 {
		return false, "invalid refreshBody encoding (expect base64 or hex:...)"
	}

	req, err := http.NewRequestWithContext(ctx, http.MethodPost, "https://i.video.qq.com/trpc.anywhere_door.account.Account/Refresh", bytes.NewReader(payload))
	if err != nil {
		return false, err.Error()
	}
	req.Header.Set("Content-Type", "application/x-protobuf")
	req.Header.Set("User-Agent", "qqlive")
	if acc.Cookie != "" {
		req.Header.Set("Cookie", acc.Cookie)
	}
	resp, err := client.Do(req)
	if err != nil {
		return false, err.Error()
	}
	defer resp.Body.Close()
	_, _ = io.Copy(io.Discard, resp.Body)

	if sc := resp.Header.Values("Set-Cookie"); len(sc) > 0 {
		acc.Cookie, _ = mergeCookieUpdates(acc.Cookie, sc)
	}
	acc.LastRefresh = time.Now().UnixMilli()
	return resp.StatusCode >= 200 && resp.StatusCode < 300, resp.Status
}

func (t *TxspAdapter) refreshWebNewRefresh(ctx context.Context, client *http.Client, acc *store.Account) (bool, string) {
	loginType := "qq"
	if acc.Tokens != nil && strings.TrimSpace(acc.Tokens["loginType"]) != "" {
		loginType = strings.TrimSpace(acc.Tokens["loginType"])
	}
	bodyBytes, _ := json.Marshal(map[string]string{"type": loginType})
	endpoint := "https://pbaccess.video.qq.com/trpc.video_account_login.web_login_trpc.WebLoginTrpc/NewRefresh?video_appid=3000010&vversion_platform=2"
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, endpoint, bytes.NewReader(bodyBytes))
	if err != nil {
		return false, err.Error()
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("User-Agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120")
	req.Header.Set("Origin", "https://v.qq.com")
	req.Header.Set("Referer", "https://v.qq.com/")

	// 将 Tokens 中较新的 Web/App 鉴权键值覆盖合并进 Cookie 再发起 NewRefresh（含 v_t_* / video_appid / vdevice_guid 等必需字段）
	var tokenPairs []string
	if len(acc.Tokens) > 0 {
		refreshKeys := []string{
			"v_vusession", "v_vurefresh", "v_vuserid", "v_t_appid", "v_t_openid",
			"v_t_access_token", "v_t_refresh_token", "v_main_login", "v_login_time_init",
			"vdevice_guid", "video_appid", "v_qq_com_session_lapse_time",
			"vqq_vusession", "vqq_vuserid", "vqq_access_token", "vqq_openid", "vqq_appid",
		}
		for _, k := range refreshKeys {
			if v := strings.TrimSpace(acc.Tokens[k]); v != "" {
				tokenPairs = append(tokenPairs, k+"="+v)
			}
		}
	}
	cookieStr, _ := mergeCookieUpdates(acc.Cookie, tokenPairs)
	if cookieStr != "" {
		req.Header.Set("Cookie", cookieStr)
	}

	resp, err := client.Do(req)
	if err != nil {
		return false, err.Error()
	}
	defer resp.Body.Close()
	respBody, _ := io.ReadAll(io.LimitReader(resp.Body, 1<<20))

	if acc.Tokens == nil {
		acc.Tokens = make(map[string]string)
	}
	if sc := resp.Header.Values("Set-Cookie"); len(sc) > 0 {
		var updated map[string]string
		acc.Cookie, updated = mergeCookieUpdates(acc.Cookie, sc)
		for k, v := range updated {
			if k == "v_vusession" || k == "v_vurefresh" || k == "v_qq_com_session_lapse_time" || k == "vqq_vusession" || k == "vusession" {
				acc.Tokens[k] = v
			}
		}
	}
	acc.LastRefresh = time.Now().UnixMilli()
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return false, fmt.Sprintf("%s: %s", resp.Status, strings.TrimSpace(string(respBody)))
	}
	var parsed struct {
		Ret  int    `json:"ret"`
		Msg  string `json:"msg"`
		Data struct {
			ErrCode      int    `json:"errcode"`
			ErrMsg       string `json:"err_msg"`
			VuSession    string `json:"vusession"`
			VuRefresh    string `json:"vurefresh"`
			AccessToken  string `json:"access_token"`
			RefreshToken string `json:"refresh_token"`
			OpenID       string `json:"openid"`
			AppID        string `json:"appid"`
			VuUserID     any    `json:"vuserid"`
		} `json:"data"`
	}
	if len(respBody) > 0 && json.Unmarshal(respBody, &parsed) == nil {
		if parsed.Ret != 0 || parsed.Data.ErrCode != 0 {
			errMsg := parsed.Data.ErrMsg
			if errMsg == "" {
				errMsg = parsed.Msg
			}
			return false, fmt.Sprintf("ret=%d errcode=%d msg=%s", parsed.Ret, parsed.Data.ErrCode, errMsg)
		}
		var bodyUpdates []string
		syncKV := func(keys []string, val string) {
			val = strings.TrimSpace(val)
			if val == "" {
				return
			}
			for _, k := range keys {
				acc.Tokens[k] = val
				bodyUpdates = append(bodyUpdates, k+"="+val)
			}
		}
		syncKV([]string{"v_vusession", "vqq_vusession", "vusession"}, parsed.Data.VuSession)
		syncKV([]string{"v_vurefresh"}, parsed.Data.VuRefresh)
		syncKV([]string{"v_t_access_token", "vqq_access_token"}, parsed.Data.AccessToken)
		syncKV([]string{"v_t_refresh_token", "vqq_refresh_token"}, parsed.Data.RefreshToken)
		syncKV([]string{"v_t_openid", "vqq_openid"}, parsed.Data.OpenID)
		syncKV([]string{"v_t_appid", "vqq_appid"}, parsed.Data.AppID)
		if parsed.Data.VuUserID != nil {
			if uidStr := strings.TrimSpace(fmt.Sprint(parsed.Data.VuUserID)); uidStr != "" && uidStr != "<nil>" {
				syncKV([]string{"v_vuserid", "vqq_vuserid", "vuserid"}, uidStr)
			}
		}
		if len(bodyUpdates) > 0 {
			acc.Cookie, _ = mergeCookieUpdates(acc.Cookie, bodyUpdates)
		}
	}
	return true, "web NewRefresh OK (" + resp.Status + ")"
}
