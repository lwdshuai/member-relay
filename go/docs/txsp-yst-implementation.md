# 云视听极光 (`com.ktcp.video`) 完整改造与技术实现手册

> 版本基线：`com.ktcp.video` `20.0.0.1008` (`versionCode=1274006`, `armeabi` 32位)  
> 服务端组件：`media-relay-go` (`internal/adapters/txsp.go` + `internal/relay/engine.go`)  
> 真机实测环境：TCL Android 11 电视 (`tcl_mt5879_cn`, 1920x1080)  
> 实测结论：未登录态冷启直入首页（零开屏/零更新弹窗），点击《异影降临：深渊收割》[SVIP] 切换 **4K** 清晰度快进播放至 `00:15:52 / 00:48:11`；点播《多喜一家人》[SVIP] 详情页小窗无 10s 广告、正片播放至 `00:07:55 / 00:47:07` 并顺畅拖动 `00:05:10 / 00:46:15`（突破 5 分钟试看，服务端全部返回 `status=200 hasAcc=true`）。

---

## 一、 整体做了什么

在**不修改客户端官方业务登录态**（客户端保持未登录）的前提下，实现以下 6 大能力闭环：

1. **取流与播控中转解析**：仅将极少数核心取流与播控/DRM 校验接口（`getvinfo`、`batchvinfo`、`getvkey`、`getvbkey`、`playable`、`trial_act`、`jgauth`、`checktime`、`getckc`）接入 Go 中转网关统一业务端口 `:8601`（路径前缀 `/_p/txsp/<tv|app>/<sub>/`）；其余发现页、图片 CDN、详情展示全部直连不走代理。
2. **全链路设备指纹隔离防封与离线 `cKey` 重算**：通过账号级 `DeviceProfile` 统一绑定 `guid`、`qimei36`、`Q-UA` 等指纹。服务端先在鉴权阶段提取客户端真实 `Qimei36`/`guid` 用于授权与并发统计，回源时再全量替换 Header / Cookie / Query / Body（含 `/batchvinfo` 嵌套请求）为账号绑定指纹，并使用内置的纯离线 `cKey` 算法（`internal/adapters/txsp_ckey.go`，`encryptVer=7.1`）自动重算 `cKey`。
3. **画质解锁与跨级兜底**：支持未登录端直接拉取 `4K` / `臻彩MAX` 档位（SVIP 账号时）；若后端账号池当前仅配置普通 `VIP`，服务端会自动将 `uhd`/`dolby`/`hdr10`/`4k` 降档为 `fhd` (1080P)，防止被上游拒流退回 3 分钟试看。
4. **全链路彻底去广告**：结合客户端 Java SDK 开关/视图截断 + `OkHttp` 与底层 `AdCore HttpURLConnection` 双网络引擎劫持 + 服务端空广告 Stub 与 M3U8 SSAI 广告切片清除，消灭开屏广告、前贴片广告及剧集详情页小窗 `10s后关闭` 贴片。
5. **双层签名校验绕过与零损增量打包**：引入 Java+Native 双层 `SigKiller`（Java 层代理 `PackageManager`/`CREATOR` + Native `libsigkiller.so` 挂钩 PLT/GOT 与 Seccomp-BPF 路径重定向），配合只换 DEX/SO 的 `fast_dex_patch.py` 实现 Google test key 签名零崩溃安装。
6. **禁止应用内自更新 + TCL 电视合规本地安装通路**：客户端截断自更新检查逻辑并将升级域名导流至 `/__upd/` 空 Stub；总结出一套不破解系统策略即可合法绕开 TCL `adb install` 策略拦截的本地安装验证路径。

---

## 二、 怎么解析视频地址（取流与鉴权全链路）

### 2.1 客户端精确劫持点（仅改取流与播控，不全局替换域名）

| 模块 | 文件路径 | 改动内容 | 目标入口（统一端口 `:8601`） |
| :--- | :--- | :--- | :--- |
| TVK 播放器配置常量 | `smali_classes3/com/tencent/qqlive/tvkplayer/tools/config/d.smali` | 将 `getvinfo`/`batchvinfo`/`getvkey`/`getvbkey`/`checktime` URL 及主机名字段 `f`/`g` 指向中转网关 | `:8601/_p/txsp/tv/vv/` |
| VOD 取流主入口 | `smali_classes3/com/tencent/qqlive/tvkplayer/vinfo/vod/b.smali` (`e()`) | 直接返回 `http://<SERVER>:8601/_p/txsp/tv/vv/_rk/<RELAY_KEY>/getvinfo` | `:8601/_p/txsp/tv/vv/` |
| 批量取流与校时 | `smali_classes3/ye/a.smali`、`vc/a.smali` | 指向 `batchvinfo`、`checktime?otype=json` | `:8601/_p/txsp/tv/vv/` |
| 播控试看与付费面板 | `smali_classes3/fc/a.smali` | `trial_act?hv=1`、`get_pay_panel?format=json`、`playable?version=1&format=json` | `:8601/_p/txsp/tv/tv/` |
| 极光播放授权 (`jgauth`) | `smali/com/tencent/qqlivetv/windowplayer/module/business/PlayAuth.smali` | `PlayAuthRequest` 构造中将请求 URL 替换为 `:8601/_p/txsp/tv/ottpauth/_rk/<RELAY_KEY>/boss/jgauth` | `:8601/_p/txsp/tv/ottpauth/` |
| Native `libtvkplayer` 兜底 | `sigkiller/jni/sigkiller.c` (`hook_curl_easy_setopt` + `hook_getaddrinfo`) | AArch64 16 字节 inline hook 住 `curl_easy_setopt(CURLOPT_URL)`，把直连 `vv/vv6/bkvv/bkvv6/testvv.video.qq.com/` 改写至统一中转端口并强制 `CURLOPT_PROTOCOLS \|= 1` 放行 HTTP | `:8601/_p/txsp/app/vv/` / `tv/vv/` |

### 2.2 统一指纹替换与离线 `cKey` 重算（`internal/adapters/txsp_ckey.go` & `txsp_fingerprint.go`）

腾讯 `getvinfo` 接口依赖 `cKey`（内部封包包含 `mode`、`platform`、`tm`、`vid`、`appver`、`'4'+guid`、`BKDRHash(ro.serialno)`、`pkg_name`、`sdtfrom` 等字段，使用 16 轮 QQ TEA + `BKDRHash` 校验 + 自定义 Base64），同时风控侧还会通过 HTTP Header (`Qimei36`、`Q-UA`)、Cookie (`vdevice_qimei36`) 与请求体 (`qimei`/`qimei36`) 采集设备指纹。

- **未配置 `DeviceProfile` 时**：服务端保持客户端 `cKey`/`guid` 原样透传（仅规范化 `/getvi`->`/getvinfo`、`/chktime`->`/checktime`）。
- **配置 `DeviceProfile`（`guid` / `qimei36` / `q_ua` / `serialno`）或 Cookie 内含 `vdevice_qimei36` 时**：
  - `RewriteHeaders` 将 Header 中的 `Qimei36`/`X-Qimei36`/`Qimei`/`X-Qimei`、`Q-UA` 及 Cookie/`tv_cookie` 里的 `vdevice_qimei36`/`vdevice_guid` 统一替换为账号绑定指纹；
  - `RewriteURL` 与 `RewriteBody`（Form 及 `/batchvinfo` JSON）统一替换 `qimei`/`qimei36`/`guid`，并在替换 `guid` 后调用 `GenTxspCKey` 离线重算 `cKey` 并设置 `encryptVer=7.1`。
- **`TxspAdapter.AccountDefaultDeviceID`**：已实现该接口，`/__relay_identity` 可正常返回账号绑定的默认设备标识。
  - `RewriteHeaders` 通过 `mergeTxspAccountIntoCookie` 剥离客户端自身未登录脏字段后，同时向 `Cookie` 与云视听专用 `tv_cookie` 请求头合并注入账号池 VIP/SVIP 票据（`main_login`, `vqq_appid`, `vqq_openid`, `vqq_vuserid`, `vqq_access_token`, `vqq_vusession`, `v_vusession`, `v_vurefresh`, `uqm`, `loginv`, `kt_userid`, `kt_login`），并向 `tv_cookie` 自动补全短键 `vusession`、`vuserid`、`openid`、`access_token`、`is_vip=1`。
  - `RewriteBody` 对 `/boss/jgauth` 的 JSON body 补齐 `vuid`、`logintype`、`loginname`，对 POST form 清理客户端空 `vusession` 并把 `is_vip=0`/`viptype=0` 修正为 `1`。
  - `ScrubResponse` 针对返回体中的 `<ckc>` / `<license_url>` / `"ckc"` / `"licenseUrl"` 动态重写成中转代理路径 `/_ckc/<scheme>/<host>/...`，确保随后请求 DRM Key 时自动携带 VIP Cookie；同时用 `txspJsonSecretRe` / `txspXmlSecretRe` 擦除回传字段中的敏感凭据，实现 `stealth` 隐身无透传。
  - **账号保活 (`RefreshAccount`)**：同时支持 App Protobuf 网关 `POST https://i.video.qq.com/trpc.anywhere_door.account.Account/Refresh` 与 Web 刷新接口 `POST https://pbaccess.video.qq.com/trpc.video_account_login.web_login_trpc.WebLoginTrpc/NewRefresh?video_appid=3000010&vversion_platform=2`，由主循环定时每 45 分钟自动续期写回 `data.json`。

---

## 三、 怎么切换画质（4K / 臻彩MAX 解锁与普通 VIP 防降级）

1. **清晰度预检接口劫持**：
   - 云视听在播放器清晰度列表与切换选档前，会通过 `smali_classes5/com/tencent/qqlivetv/windowplayer/module/business/defauth/DefAuthRequest.smali`（L340 `makeRequestUrl()`）向 `/i-tvbin/app/playable?` 询问当前设备与账号可播最高清晰度。
   - 客户端已将该请求导向 `:8601/_p/txsp/tv/tv/_rk/<RELAY_KEY>/i-tvbin/app/playable?`，配合 `/boss/jgauth` (`:8601/_p/txsp/tv/ottpauth/`) 与 `/i-tvbin/pay/trial_act` (`:8601/_p/txsp/tv/tv/`) 一起携带池内 SVIP 凭据，未登录状态下 UI 画质条即可直接点亮并选择 **`4K 超高清SDR [SVIP]`** 与 **`臻彩MAX [SVIP]`**。
2. **双档位自动降档保护 (`isTxspSVIP` + `isHighQualityDefn`)**：
   - **踩坑点**：当后端账号池放入的是“普通腾讯 VIP”（非 SVIP）时，若 TV 端请求 `getvinfo` 时带入 `defn=uhd`/`dolby`/`hdr10`/`4k`/`imax`/`8k`/`suhd`，上游不仅不给 4K，还会直接报错并强制退回 **3 分钟试看**。
   - **解法**：在 `internal/adapters/txsp.go` 中通过 `isTxspSVIP(acc)` 检查账号 `Tokens["tier"]`、`Name`/`VIPLabel` 与 `ClientScope`；若当前为普通 VIP 服务 `tv` 客户端，则在 `RewriteURL` 与 `RewriteBody` 中自动将高画质 `defn` 参数平稳降档至 `"fhd"` (1080P)，保留整片完整正片权限；当账号为 SVIP 时放行 `uhd` / 4K 原档。
3. **试看提示与假 DRM 保护 (`ScrubResponse`)**：
   - `scrubTxspPreviewMeta`：在校验到实际正片已全长出流（`em == 0 && exem == 0 && st == 2 && ch >= 1 && td > 600` 且 M3U8/clips 总时长达到 `td * 0.8` 以上）时，将 JSON 顶层误标的 `preview` 数值替换为 `"-8"`，消除播放器“可试看5分钟”条。
   - **假 DRM 标记清理**：对实际无任何加密特征（无 `#EXT-X-KEY`、`enc=0` 且无 `ckc`/`license_url`）却被标为 `<drm>1</drm>` 或 `"drm":1` 的清流，强行置 `0`，防止部分设备 Widevine HAL 触发硬件初始化故障导致高清流回退到 480P。
   - 另在 `smali_classes6/com/tencent/thumbplayer/core/drm/TPDirectMediaDrm.smali` (`isWidevineHalUnavailable()`) 与 `TPDrmCapabilityImpl.smali` (`getDrmCapAttributes()`) 中增加了读取系统属性 `sys.init.updatable_crashing_process_name` 对 Widevine HAL 崩溃的容错保护。

---

## 四、 怎么去的广告（四层协同立体拦截）

早期仅替换配置类广告域名后，虽去掉了全屏开屏，但剧集详情页小窗仍残留 **`10s后关闭` 贴片广告**。排查证实系腾讯广告 SDK 底层 `com.tencent.adcore.network.d` 自建 `HttpURLConnection` 直连 `livep.l.qq.com` / `aiseet.atianqi.com` 逃逸所致。最终形成如下四层完整拦截网：

1. **Java 广告 SDK 开关置假 (`AdToggle.smali`)**：
   - 在 `smali_classes6/com/tencent/tads/main/AdToggle.smali` 中将 `isWholeAdEnable()`、`isIvbAdEnable()`、`isPauseAdEnable()`、`isCornerSignAdEnable()`、`isSuperCornerAdEnable()`、`isBarcodeAdEnable()`、`isClickBuyEnable()` 全部短路返回 `0x0` (`false`)。
2. **广告视图与框架加载截断 (`PlayerAdView.smali` & `QAdFrameAdManager.smali`)**：
   - 将 `smali_classes3/com/tencent/ads/v2/PlayerAdView.smali` 关键方法（`F()`, `G()`, `cancelSplashAdCountdown()`, `handlerAdResponse()`, `loadAd()`, `openCanvasAd()`, `seekVideo()`, `o()`, `g_()`, `isFullScreen()` 等）直接 `return-void` 或返回 `null`/`0`；
   - 将 `smali_classes3/com/tencent/ads/tvkbridge/videoad/QAdFrameAdManager.smali` 的 `reloadAnchorAd()V` 首行短路 `return-void`。
3. **Java 全网络出口拦截（新增 `TxspTvAdHelper` 彻底清零 10s 小窗广告）**：
   - 使用 `javac --release 8` + `d8` + 自写 `Dex2Smali` 工具编译生成 `smali_classes7/com/ktcp/relay/TxspTvAdHelper.smali`，挂载至两处核心网络出口：
     1. **OkHttp 出口**：`smali/okhttp3/m$a.smali` (`a()Lokhttp3/m;`，L145) 调用 `TxspTvAdHelper.rewriteOkHttpUrl(Lokhttp3/i;)Lokhttp3/i;`；
     2. **AdCore HttpURLConnection 出口**：`smali_classes3/com/tencent/adcore/network/d.smali`（L817 `new URL(url)` 前）调用 `TxspTvAdHelper.rewriteAdSdkUrl(String)String`。
   - **导流规则**：针对 `*.l.qq.com`、`l.qq.com`、`*.gdt.qq.com`、`dp3.qq.com`、`*adsmind*`、`news-l.play.*`、`p-l.play.*`、`c-l.play.*`（以及走 `rewriteAdSdkUrl` 的全部 AdCore SDK 域名，如 `dp3.play.aiseet.atianqi.com`、`news-l.play.aiseet.atianqi.com`、`livep.l.qq.com`）与路径含 `/getvmind`、`/diffvmind`、`/livemsg` 的请求，统一切向 `http://<SERVER>:8601/_p/txsp/tv/tv/_rk/<RELAY_KEY>/__ad/<host><path>`。
   - 原静态常量类 `AdConfig.smali`、`VidInfo.smali`、`tads/service/a.smali` 中的 `/livemsg`、`/getvmind`、`/diffvmind` 也已同步导至 `:8601/_p/txsp/tv/vv/`。
4. **Go 服务端响应端清洗 (`engine.go` & `txsp.go`)**：
   - `internal/relay/engine.go` 的 `adStubResponse` 对 `/__ad/` 与匹配广告特征的路径**绝不回源上游**，直接按媒体类型秒返空 XML / 空 VAST / 空 JSON (`{}` 或 `{"code":0,"ret":0,"data":{}}`)。
   - `txsp.go` `ScrubResponse` 正则抹除 `<ad>...</ad>` 与顶层 JSON `"ad":{...}` 对象，并对 M3U8 列表或嵌入 JSON 字符串的 M3U8（`stripTxspJsonEmbeddedM3U8Ads` / `stripTxspM3U8Ads`）识别 `segmenttype=2` 广告 TS 分片，连带清除其前导 `#EXTINF`、`#EXT-X-BYTERANGE` 与广告前后 `#EXT-X-DISCONTINUITY` 标版块。
   - **真机 logcat 实证**：重启后 TV 端发起 `news-l.play.aiseet.atianqi.com/app`、`/reward/.../GetOTTRewardAdPermission`、`/reward/reward_ott/get_reward_ad`、`dp3.play.aiseet.atianqi.com/qqvideo/` 等请求全部命中 `TxspAdRelay: AD ...`，小窗及正片均已 **0 广告**。

---

## 五、 怎么改的代码与工具链

### 5.1 客户端工具链

1. **反编译**：`apktool d -r` 保留原始资源二进制 (`AndroidManifest.xml` / `resources.arsc` 不做资源重编，彻底规避 macOS APFS 大小写不敏感引发的混淆资源同名覆盖问题)。
2. **Java Helper 编译进 Smali**：
   - 编写轻量纯 Java 工具类（如 `TxspTvAdHelper.java`），使用 `javac --release 8 -cp ...` 编译出 `.class`；
   - 使用 Android Build-Tools `35.0.0/d8` 将 `.class` 转 DEX；
   - 使用 `Dex2Smali`（调用 `apktool_2.12.1.jar` 内置 `org.jf.baksmali`）反汇编输出标准 `.smali`，放入解包目录对应 `smali_classes*`（如 `smali_classes7/com/ktcp/relay/TxspTvAdHelper.smali`）。
3. **无损增量重打包 ([`scripts/fast_dex_patch.py`](../scripts/fast_dex_patch.py))**：
   - 先运行 `apktool b` 仅获取最新编译生成的 `classes*.dex`；
   - `fast_dex_patch.py` 以原始未修改官方 APK 为 ZIP 骨架，剔除旧 `META-INF/*.SF|RSA|DSA|EC|MANIFEST.MF` 后，仅替换 `classes*.dex`、写入 `assets/origin_sig.apk` 与 `lib/<abi>/libsigkiller.so`；
   - 严格保证原包 `resources.arsc`、`res/` 保持原压缩格式不变，**所有 `.so` 与 `assets/origin_sig.apk` 强制以 `ZIP_STORED`（零压缩）写入**，满足 Android 11+ 内存页直接映射要求。

---

## 六、 怎么做的签名与双层绕过

1. **提取与伪造证书 (`scripts/inject_sig_killer.py`)**：
   - 自动解析原版 `com.ktcp.video` APK 内 `META-INF/*.RSA`（支持 X.509 V1 或纯 V2/V3 `APK Sig Block 42`）得到原证书 DER Base64，写入 `SigKiller.ORIG_CERT_B64`，包名写入 `SigKiller.TARGET_PKG`；
   - 调用 `build_origin_sig_apk` 提取原包 `META-INF/`（以及无 V1 签名时的 `AndroidManifest.xml` 与 `APK Sig Block 42`），构造精简壳文件放入 `assets/origin_sig.apk`（仅 ~453 KB）。
2. **Java 层签名拦截 (`SigKiller.java`)**：
   - 于 `smali/com/ktcp/video/QQLiveApplication.smali` 的 `attachBaseContext(Context)` 首行（L76）注入 `invoke-static {p1}, Lcom/relay/sig/SigKiller;->install(Landroid/content/Context;)V`。
   - 依次完成：调用 `PackageManager.disablePackageInfoCache()`、动态代理 `ActivityThread.sPackageManager` 与 `ApplicationPackageManager.mPM`、反射去除 `final` 后代理 `PackageInfo.CREATOR`，在返回 `PackageInfo` 时将 `signatures` 与 Android P+ `signingInfo.mSigningDetails` 统一替换为原版证书 `sFakeSig`。
3. **Native 层 IO 重定向与内核保护 (`sigkiller/jni/sigkiller.c` -> `libsigkiller.so`)**：
   - 将原包直读路径重定向为应用私有目录释放出的 `origin_sig.apk`，包含 **PLT/GOT Hook**（`open`/`open64`/`openat`/`__open_2`/`fopen`/`stat`/`lstat`/`access` 等，含 `dlopen`/`android_dlopen_ext` 挂载与 `watcher_thread` 定时补扫后加载 `.so`）以及 **Seccomp-BPF 内核级系统调用陷入**（捕获跳过 libc 直连内核内联 `svc #0` 的 `openat`/`stat`/`access` 等读包请求，在 `SIGSYS` 信号处理器内切换路径，并通过白名单 `raw_syscall6` 放行合法调用并拦截第三方 CrashSDK 抢占 `SIGSYS`）。
   - 另有独立免 Java 栈帧的 `pthread` (`bypass_pm_cache_thread`) 调用 `VMRuntime.setHiddenApiExemptions(["L"])` 与 `disablePackageInfoCache()` 绕过高版本 Hidden API 限制。
   - **注记**：需用 Android NDK 编译 `sigkiller/jni/sigkiller.c` 与 `sigkiller/jni/txspcurl.c` 产出对应 ABI 的 `.so`（32 位 TV 端放 `lib/armeabi/libsigkiller.so`，64 位手机端放 `lib/arm64-v8a/libtxspcurl.so` 与 `libsigkiller.so`）。
4. **最终重签名 (`apksigner`)**：
   - 使用 Android SDK `build-tools/35.0.0/zipalign -f -p 4` 对齐后，自动探测原包签名模式并调用 `apksigner sign` 使用调试密钥库 `~/.android/debug.keystore` 输出 `dist/txsp_tv_final.apk`（V1+V2+V3 校验全过）。

---

## 七、 还有其他重要操作与真电视避坑实录

1. **禁止应用内更新弹窗**：
   - 在 `smali_classes2/com/ktcp/video/upgrade/self/UpgradeManager.smali`（L4726 `.method public L(ZZ)V`）直接写入 `return-void` 阻断升级检测触发；
   - `TxspTvAdHelper` 同步拦截 `version.tgpa.qq.com`、`rconfig.qq.com` 及路径含 `/i-tvbin/upgrade`、`nativeloadpatch` 的升级请求，统一导流至 `http://<SERVER>:8601/_p/txsp/tv/access/_rk/<RELAY_KEY>/__upd/`，服务端 `updateStubResponse` 返回无新版本空 JSON，实测冷启全程无升级提示。
2. **TCL Android 11 电视 ADB 装包两大深坑（实测亲历）**：
   - **坑 1（禁止默认增量安装）**：直接执行 `adb install <apk>` 会触发 ADB incremental delivery，导致电视 `PackageInstallerSession.validateApkInstallLocked` 异常崩溃并使 **电视系统服务软重启 (`Zygote restart`)**；ADB 必须强制附带 `--no-incremental`。
   - **坑 2（`INSTALL_FAILED_VERIFICATION_FAILURE` 策略拦截与合规装机法）**：在系统服务软重启并唤醒预装校验服务后，来自 `shell` (UID 2000) 的 `adb install --no-incremental` 均被系统内置安装器 `com.android.packageinstaller/.verifier.VerifierReciver` 及 `OverseasAppConfig` 策略拦截拒绝。**无需也不能修改或关闭电视安全机制**，合规安装方法为：
     ```bash
     adb -s <TV_IP>:5555 push dist/txsp_tv_final.apk /sdcard/Download/00_txsp_tv.apk
     ```
     随后在电视桌面打开已授安装权限的本地工具（如 **MT 管理器**），点击该 APK 触发标准系统本地 `PackageInstaller` 安装确认框点击「安装」，即可一次通过合法安装并在测试后删除 `/sdcard/Download/` 临时安装包。
3. **Android 15 手机端 (`marble`) 跑 32 位 TV 端对比结论**：
   - 此版本在 Redmi (`marble`, Android 15) 会触发 32 位 Widevine/Dolby HIDL (`vendor.dolby.hardware.dms@2.0-service` / `android.hardware.drm@1.4-service.widevine`) 在 `libhidlbase.so` 崩溃；而在原生 `armeabi-v7a` 真电视 (`tcl_mt5879_cn`, Android 11) 上 4K / 臻彩MAX 与多集播放完全流畅无崩溃。故所有 TV 端仅在真电视测试，不再在手机混测。

---

## 八、 腾讯视频手机 App 端 (`com.tencent.qqlive`) 无 `SigKiller` 纯 `curl` 与 4K 修复补充

1. **彻底移除 `SigKiller` 与资源闪退修复**：
   - `txsp_app_final.apk` 彻底删除了 `libsigkiller.so`、`assets/origin_sig.apk` 与 `seccomp-bpf`，直接使用 Google debug 签名安装；同时使用 `scripts/fast_dex_patch.py --replace-file` 补齐原本缺失引起冷启崩溃的 `assets/loading.json`，并将纯 curl 钩子 `lib/arm64-v8a/libtxspcurl.so` 以 `ZIP_STORED` 写入。
2. **独立极简 Native Hook (`sigkiller/jni/txspcurl.c` -> `libtxspcurl.so`)**：
   - 在 `QQLiveApplication.attachBaseContext()` 仅加载 `"txspcurl"`；通过 `dlopen`/`android_dlopen_ext` GOT 与 `watcher_fn` 捕捉 `libtvkplayer.so` 加载后对内置 `curl_easy_setopt` 执行 AArch64 inline trampoline hook，将 Native `/checktime`、`/getvinfo` 重写进 `:8601/_p/txsp/app/vv/`，消除无 hook 导致的切清晰度报错 `70101.1300091`。
3. **App 票据保活修复 (`Account/Refresh`) 与 `hevclv=33` 恢复 4K**：
   - 识别含 `vqq_vusession` 的 App 凭据（`vqq_appid=101795054`），通过 `POST https://pbaccess.video.qq.com/trpc.anywhere_door.account.Account/Refresh` 续期而非错用 PC Web `NewRefresh` (`video_appid=3000010`)，解决 `errcode=1110001` 与设备管理误显“Web 在线”。
   - 针对 MuMu (`PHT110` / `linuxdummy-virt`) 客户端因未过 `3840x2160` 检测而上报 `hevclv=26` 隐藏 4K 的问题，[`internal/adapters/txsp.go`](../internal/adapters/txsp.go) 在 `RewriteBody` 对带账号 App `/getvinfo`/`/batchvinfo` 请求将低档 `hevclv` 提升至 `33`（保 `cKey` 原值），在 MuMu `127.0.0.1:16480` 实测恢复《欢迎来龙餐馆》`4K` 全片播放（`preview=-8`）与冷/热启动无崩溃、切换清晰度不弹登录。


---

## 九、 云视听极光极速版 (`com.ktcp.svideo`) 改造补充

> 版本基线：`com.ktcp.svideo` `14.2.2.30005` (`versionCode=1216046`，32 位 `armeabi`，V1+V2 签名，4 个 `classes*.dex`，约 `20M`)  
> 输出产物：`dist/yst_lite_final.apk`（复用 `internal/adapters/txsp.go` `:8601/_p/txsp/tv/` 统一入口）

1. **取流、播控与固定指纹**：
   - `patch_work/yst_lite/smali_classes2/com/tencent/qqlive/tvkplayer/tools/baseinfo/TVKCommParams.smali` (`getStaGuid()`)：固定返回池内绑定 `guid`（`"<ACCOUNT_BIND_GUID>"`）。
   - `patch_work/yst_lite/smali_classes2/com/tencent/qqlive/tvkplayer/tools/config/d.smali` 与 `com/tencent/qqlive/a/a.smali`：将 `vv.video.qq.com`/`bkvv.video.qq.com` 取流与校时常量指向 `:8601/_p/txsp/tv/vv/`。
   - `patch_work/yst_lite/smali_classes2/com/tencent/qqlive/tvkplayer/vinfo/vod/b.smali`（`e()` 出口）与 `e.smali`：跳过远程配置域名覆盖及 `replaceFirst("http", "https")`，直接返回 `http://<SERVER>:8601/_p/txsp/tv/vv/_rk/<RELAY_KEY>/getvinfo` 与 `getvbkey`。
   - `PlayAuth.smali`（`boss/jgauth` → `:8601/_p/txsp/tv/ottpauth/`）、`DefAuthRequest.smali` 与 `com/tencent/qqlive/constants/a$a.smali`（`trial_act`、`get_pay_panel`、`playable` → `:8601/_p/txsp/tv/tv/`）。
2. **解锁 1080P 高清 SDR 切换登录限制**：
   - `patch_work/yst_lite/smali/com/tencent/qqlivetv/tvplayer/i.smali` (`a(Lcom/tencent/qqlivetv/media/data/base/a;Ljava/lang/String;)Z`，L3188)：对非 VIP 档位（如“登录即享 1080P”）的本地 `UserAccountInfoServer` 登录态检查短路返回 `0x0` (`false`)，消除切 `高清SDR 1080P` 触发 `pay_def_need_login` 弹窗的问题。
3. **去广告与禁止自更新**：
   - `AdToggle.smali` 7 项广告开关返回 `0x0`；`PlayerAdView.smali` 与 `QAdFrameAdManager.smali` 关键方法短路 `return-void`；
   - `com/tencent/adcore/network/d.smali` 挂载精简版 `TxspTvAdHelper.rewriteAdSdkUrl`（剥离 `OkHttp` 依赖，仅保留 `AdCore` 导流至 `:8601/_p/txsp/tv/tv/__ad/`）；
   - `UpgradeManager.smali` (`a(ZZ)V`) 短路 `return-void` 禁止自更新。
4. **实机验证（TCL 电视 `<TV_IP>:5555`）**：
   - 经由 `MT 管理器` 安装后实测，`relay.log` 显示 `/getvinfo`、`/i-tvbin/pay/trial_act`、`/i-tvbin/app/playable`、`/boss/jgauth` 全部 `status=200 hasAcc=true`，`1080P` 与 `4K` 清晰度切换均免登录正常播放。
