// WSATreble native Windows host (Win32 + Direct3D 11 + WIC).
//
// Connects to the guest treble-window-bridge over an adb-forwarded TCP port,
// creates one native top-level HWND per Android task, presents each task's
// latest frame through a per-window DXGI swapchain, and forwards mouse,
// touch-drag, keyboard and clipboard input back to Android.
#define WIN32_LEAN_AND_MEAN
#define NOMINMAX
#include <winsock2.h>
#include <ws2tcpip.h>
#include <windows.h>
#include <windowsx.h>
#include <shellapi.h>
#include <d3d11.h>
#include <dxgi1_2.h>
#include <d3dcompiler.h>
#include <wincodec.h>
#include <dwmapi.h>
#include <wrl/client.h>

#include <algorithm>
#include <atomic>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <cstdarg>
#include <map>
#include <mutex>
#include <set>
#include <string>
#include <thread>
#include <vector>

#pragma comment(lib, "d3d11.lib")
#pragma comment(lib, "dxgi.lib")
#pragma comment(lib, "d3dcompiler.lib")
#pragma comment(lib, "windowscodecs.lib")
#pragma comment(lib, "ole32.lib")
#pragma comment(lib, "user32.lib")
#pragma comment(lib, "gdi32.lib")
#pragma comment(lib, "shell32.lib")
#pragma comment(lib, "ws2_32.lib")
#pragma comment(lib, "dwmapi.lib")

using Microsoft::WRL::ComPtr;

static const wchar_t* kWindowClass = L"TrebleAppWindow";
static const wchar_t* kControllerClass = L"TrebleControllerWindow";
static const UINT WM_APP_TRAY = WM_APP + 11;
static const UINT_PTR TIMER_SYNC = 1;

static std::string narrow(const std::wstring& w) {
    if (w.empty()) return {};
    int n = WideCharToMultiByte(CP_UTF8, 0, w.c_str(), (int)w.size(), nullptr, 0, nullptr, nullptr);
    std::string s(n, '\0');
    WideCharToMultiByte(CP_UTF8, 0, w.c_str(), (int)w.size(), s.data(), n, nullptr, nullptr);
    return s;
}

static std::wstring widen(const std::string& s) {
    if (s.empty()) return {};
    int n = MultiByteToWideChar(CP_UTF8, 0, s.c_str(), (int)s.size(), nullptr, 0);
    std::wstring w(n, L'\0');
    MultiByteToWideChar(CP_UTF8, 0, s.c_str(), (int)s.size(), w.data(), n);
    return w;
}

static std::string jsonEscape(const std::string& s) {
    std::string o;
    o.reserve(s.size() + 8);
    for (unsigned char c : s) {
        switch (c) {
            case '"': o += "\\\""; break;
            case '\\': o += "\\\\"; break;
            case '\n': o += "\\n"; break;
            case '\r': o += "\\r"; break;
            case '\t': o += "\\t"; break;
            default:
                if (c < 0x20) {
                    char b[8];
                    snprintf(b, sizeof(b), "\\u%04x", c);
                    o += b;
                } else {
                    o.push_back((char)c);
                }
        }
    }
    return o;
}

struct FrameData {
    int w = 0;
    int h = 0;
    std::vector<uint8_t> bgra;
    uint64_t seq = 0;
    bool dirty = true;
    ComPtr<ID3D11Texture2D> tex;
    ComPtr<ID3D11ShaderResourceView> srv;
    int texW = 0;
    int texH = 0;
};

struct TaskState {
    int id = 0;
    std::string pkg;
    std::string cls;
    std::string label;
    bool visible = true;
    bool focused = false;
    HWND hwnd = nullptr;
    ComPtr<IDXGISwapChain1> swap;
    ComPtr<ID3D11RenderTargetView> rtv;
    FrameData frame;
    bool hasFrame = false;
    int width = 0;
    int height = 0;
    RECT lastRect{};
    bool titleDirty = true;
    bool autoSized = false;
    int cascade = 0;
};

struct PendingFrame {
    int taskId = -1;
    FrameData frame;
    uint64_t seq = 0;
};

static FILE* glog = nullptr;
static LONG WINAPI crashFilter(EXCEPTION_POINTERS* ep) {
    if (glog) {
        fprintf(glog, "[crash] code=0x%08lx addr=%p\n",
                ep->ExceptionRecord->ExceptionCode,
                ep->ExceptionRecord->ExceptionAddress);
        fflush(glog);
    }
    return EXCEPTION_EXECUTE_HANDLER;
}
static void logf(const char* fmt, ...) {
    if (!glog) return;
    va_list ap;
    va_start(ap, fmt);
    vfprintf(glog, fmt, ap);
    va_end(ap);
    fputc('\n', glog);
    fflush(glog);
}

struct App {
    std::recursive_mutex mu;
    std::map<int, TaskState> tasks;
    int activeTask = -1;
    PendingFrame pending;
    bool pendingValid = false;
    uint64_t lastPendingSeq = 0;
    std::map<int, uint64_t> suppressedUntil;
    std::vector<std::pair<std::wstring, std::wstring>> pendingBalloons;
    bool hasPendingClipboard = false;
    std::string pendingClipboard;

    SOCKET sock = INVALID_SOCKET;
    std::recursive_mutex sendMu;
    std::atomic<bool> running{true};
    std::atomic<int> port{0};
    std::atomic<int> vncPort{0};
    std::atomic<bool> vncNeedFrame{false};
    std::atomic<bool> shmActive{false};

    HWND controller = nullptr;
    NOTIFYICONDATAW nid{};
    bool trayAdded = false;
    int devW = 1080;
    int devH = 2400;
    // Boot-time physical display geometry (qemu.skin / lcd_density).  Used to
    // derive logical display overrides from host window size while keeping the
    // same dp layout density as the physical panel.
    int skinW = 1280;
    int skinH = 720;
    int skinDpi = 320;
    std::atomic<int> logicalW{0};
    std::atomic<int> logicalH{0};
    std::wstring instanceTitle;
    std::wstring statusHint;
    std::map<int, int> cascade;
    int cascadeIndex = 0;

    ComPtr<ID3D11Device> device;
    ComPtr<ID3D11DeviceContext> ctx;
    ComPtr<IDXGIFactory2> factory;
    ComPtr<ID3D11VertexShader> vs;
    ComPtr<ID3D11PixelShader> ps;
    ComPtr<ID3D11SamplerState> sampler;
    ComPtr<ID3D11RasterizerState> raster;
    ComPtr<ID3D11Buffer> uvCB;
    bool d3dReady = false;

    uint64_t resizeDirtyTick = 0;
    int resizeTaskId = -1;
    int lastDispTask = -1;
    int lastDispW = 0;
    int lastDispH = 0;
    int lastDispDens = 0;
};

static App g;
static int g_scaleMode = 1;  // 0 = aspect fit (letterbox), 1 = fill window (default)
static POINT g_downPt{};
static DWORD g_downTick = 0;
static HWND g_downHwnd = nullptr;
static DWORD g_lastTouchMove = 0;
static wchar_t g_highSurrogate = 0;
static std::string g_lastClipboardPushed;

// -----------------------------------------------------------------------------
// Minimal JSON helpers for the bridge protocol
// -----------------------------------------------------------------------------
static void skipWs(const std::string& s, size_t& i) {
    while (i < s.size() && (s[i] == ' ' || s[i] == '\n' || s[i] == '\r' || s[i] == '\t')) ++i;
}

static bool parseJsonString(const std::string& s, size_t& i, std::string& out) {
    skipWs(s, i);
    if (i >= s.size() || s[i] != '"') return false;
    ++i;
    out.clear();
    while (i < s.size()) {
        char c = s[i++];
        if (c == '"') return true;
        if (c == '\\' && i < s.size()) {
            char n = s[i++];
            switch (n) {
                case '"': out.push_back('"'); break;
                case '\\': out.push_back('\\'); break;
                case '/': out.push_back('/'); break;
                case 'b': out.push_back('\b'); break;
                case 'f': out.push_back('\f'); break;
                case 'n': out.push_back('\n'); break;
                case 'r': out.push_back('\r'); break;
                case 't': out.push_back('\t'); break;
                case 'u': {
                    if (i + 4 <= s.size()) {
                        unsigned v = 0;
                        for (int k = 0; k < 4; ++k) {
                            char h = s[i + k];
                            v <<= 4;
                            if (h >= '0' && h <= '9') v |= h - '0';
                            else if (h >= 'a' && h <= 'f') v |= h - 'a' + 10;
                            else if (h >= 'A' && h <= 'F') v |= h - 'A' + 10;
                        }
                        i += 4;
                        if (v < 0x800) {
                            if (v < 0x80) out.push_back((char)v);
                            else {
                                out.push_back((char)(0xC0 | (v >> 6)));
                                out.push_back((char)(0x80 | (v & 0x3F)));
                            }
                        } else {
                            out.push_back((char)(0xE0 | (v >> 12)));
                            out.push_back((char)(0x80 | ((v >> 6) & 0x3F)));
                            out.push_back((char)(0x80 | (v & 0x3F)));
                        }
                    }
                    break;
                }
                default: out.push_back(n); break;
            }
        } else {
            out.push_back(c);
        }
    }
    return false;
}

static bool parseJsonInt(const std::string& s, size_t& i, long long& out) {
    skipWs(s, i);
    bool neg = false;
    if (i < s.size() && s[i] == '-') { neg = true; ++i; }
    if (i >= s.size() || s[i] < '0' || s[i] > '9') return false;
    long long v = 0;
    while (i < s.size() && s[i] >= '0' && s[i] <= '9') {
        v = v * 10 + (s[i++] - '0');
    }
    out = neg ? -v : v;
    return true;
}

static bool parseTasksJson(const std::string& json, int& active,
                           std::vector<TaskState>& out) {
    out.clear();
    active = -1;
    size_t i = 0;
    skipWs(json, i);
    if (i >= json.size() || json[i] != '{') return false;
    ++i;
    while (i < json.size()) {
        skipWs(json, i);
        if (i < json.size() && json[i] == '}') break;
        std::string key;
        if (!parseJsonString(json, i, key)) return false;
        skipWs(json, i);
        if (i >= json.size() || json[i] != ':') return false;
        ++i;
        skipWs(json, i);
        if (key == "active") {
            long long v;
            if (!parseJsonInt(json, i, v)) return false;
            active = (int)v;
        } else if (key == "type") {
            std::string v;
            if (!parseJsonString(json, i, v)) return false;
        } else if (key == "tasks") {
            if (i >= json.size() || json[i] != '[') return false;
            ++i;
            while (i < json.size()) {
                skipWs(json, i);
                if (i < json.size() && json[i] == ']') { ++i; break; }
                if (i >= json.size() || json[i] != '{') return false;
                ++i;
                TaskState t;
                while (i < json.size()) {
                    skipWs(json, i);
                    if (i < json.size() && json[i] == '}') { ++i; break; }
                    std::string k;
                    if (!parseJsonString(json, i, k)) return false;
                    skipWs(json, i);
                    if (i >= json.size() || json[i] != ':') return false;
                    ++i;
                    skipWs(json, i);
                    if (k == "id") {
                        long long v;
                        if (!parseJsonInt(json, i, v)) return false;
                        t.id = (int)v;
                    } else if (k == "visible") {
                        if (json.compare(i, 4, "true") == 0) { t.visible = true; i += 4; }
                        else if (json.compare(i, 5, "false") == 0) { t.visible = false; i += 5; }
                        else return false;
                    } else if (k == "pkg" || k == "cls" || k == "label") {
                        std::string v;
                        if (!parseJsonString(json, i, v)) return false;
                        if (k == "pkg") t.pkg = v;
                        else if (k == "cls") t.cls = v;
                        else t.label = v;
                    } else {
                        return false;
                    }
                    skipWs(json, i);
                    if (i < json.size() && json[i] == ',') ++i;
                }
                if (t.id > 0) out.push_back(std::move(t));
                skipWs(json, i);
                if (i < json.size() && json[i] == ',') ++i;
            }
        } else {
            return false;
        }
        skipWs(json, i);
        if (i < json.size() && json[i] == ',') ++i;
    }
    return true;
}

struct NotifItem {
    std::string key;
    std::string pkg;
    std::string title;
    std::string text;
};

static bool parseNotificationsJson(const std::string& json, std::vector<NotifItem>& out) {
    out.clear();
    size_t pos = json.find("\"items\"");
    if (pos == std::string::npos) return false;
    size_t i = json.find('[', pos);
    if (i == std::string::npos) return false;
    ++i;
    while (i < json.size()) {
        skipWs(json, i);
        if (i < json.size() && json[i] == ']') break;
        if (i >= json.size() || json[i] != '{') return false;
        ++i;
        NotifItem it;
        while (i < json.size()) {
            skipWs(json, i);
            if (i < json.size() && json[i] == '}') { ++i; break; }
            std::string k;
            if (!parseJsonString(json, i, k)) return false;
            skipWs(json, i);
            if (i >= json.size() || json[i] != ':') return false;
            ++i;
            skipWs(json, i);
            std::string v;
            if (!parseJsonString(json, i, v)) return false;
            if (k == "key") it.key = v;
            else if (k == "pkg") it.pkg = v;
            else if (k == "title") it.title = v;
            else if (k == "text") it.text = v;
            skipWs(json, i);
            if (i < json.size() && json[i] == ',') ++i;
        }
        out.push_back(std::move(it));
        skipWs(json, i);
        if (i < json.size() && json[i] == ',') ++i;
    }
    return true;
}

static bool parseClipboardJson(const std::string& json, std::string& text) {
    if (json.find("\"type\":\"clipboard\"") == std::string::npos) return false;
    size_t i = json.find("\"text\"");
    if (i == std::string::npos) return false;
    i = json.find(':', i);
    if (i == std::string::npos) return false;
    ++i;
    return parseJsonString(json, i, text);
}

// -----------------------------------------------------------------------------
// Bridge socket
// -----------------------------------------------------------------------------
static bool sendCmdRaw(const std::string& json) {
    logf("[cmd] %s", json.c_str());
    std::lock_guard<std::recursive_mutex> lk(g.sendMu);
    if (g.sock == INVALID_SOCKET) return false;
    uint32_t len = (uint32_t)json.size();
    uint32_t net = htonl(len);
    std::vector<char> buf(4 + len);
    memcpy(buf.data(), &net, 4);
    memcpy(buf.data() + 4, json.data(), len);
    size_t off = 0;
    while (off < buf.size()) {
        int n = send(g.sock, buf.data() + off, (int)(buf.size() - off), 0);
        if (n <= 0) return false;
        off += (size_t)n;
    }
    return true;
}

static void sendTap(int x, int y) {
    char b[160];
    snprintf(b, sizeof(b), "{\"cmd\":\"tap\",\"x\":%d,\"y\":%d}", x, y);
    sendCmdRaw(b);
}

static void sendSwipe(int x1, int y1, int x2, int y2, int ms) {
    char b[220];
    snprintf(b, sizeof(b), "{\"cmd\":\"swipe\",\"x1\":%d,\"y1\":%d,\"x2\":%d,\"y2\":%d,\"ms\":%d}",
             x1, y1, x2, y2, ms);
    sendCmdRaw(b);
}

static void sendKey(int code) {
    char b[128];
    snprintf(b, sizeof(b), "{\"cmd\":\"key\",\"code\":%d}", code);
    sendCmdRaw(b);
}

static void sendText(const std::string& text) {
    sendCmdRaw("{\"cmd\":\"text\",\"text\":\"" + jsonEscape(text) + "\"}");
}

static void sendTouch(int action, int x, int y) {
    char b[160];
    snprintf(b, sizeof(b), "{\"cmd\":\"touch\",\"action\":%d,\"x\":%d,\"y\":%d}",
             action, x, y);
    sendCmdRaw(b);
}

static void sendHotkey(int code, int meta) {
    char b[160];
    snprintf(b, sizeof(b), "{\"cmd\":\"hotkey\",\"code\":%d,\"meta\":%d}", code, meta);
    sendCmdRaw(b);
}

static void sendPaste(const std::string& text) {
    sendCmdRaw("{\"cmd\":\"paste\",\"text\":\"" + jsonEscape(text) + "\"}");
}

static void sendClipboardSet(const std::string& text) {
    sendCmdRaw("{\"cmd\":\"clipboard_set\",\"text\":\"" + jsonEscape(text) + "\"}");
}

static void sendFocus(int taskId) {
    if (taskId <= 0) return;
    char b[128];
    snprintf(b, sizeof(b), "{\"cmd\":\"focus\",\"task\":%d}", taskId);
    sendCmdRaw(b);
}

static void sendRemove(int taskId, const std::string& pkg) {
    if (taskId <= 0) return;
    char b[256];
    if (!pkg.empty()) {
        snprintf(b, sizeof(b), "{\"cmd\":\"remove\",\"task\":%d,\"pkg\":\"%s\"}",
                 taskId, jsonEscape(pkg).c_str());
    } else {
        snprintf(b, sizeof(b), "{\"cmd\":\"remove\",\"task\":%d}", taskId);
    }
    sendCmdRaw(b);
}

static bool sendDisplay(int w, int h, int density) {
    {
        std::lock_guard<std::recursive_mutex> lk(g.sendMu);
        if (g.sock == INVALID_SOCKET) return false;
    }
    char b[160];
    snprintf(b, sizeof(b), "{\"cmd\":\"display\",\"w\":%d,\"h\":%d,\"density\":%d}",
             w, h, density);
    bool ok = sendCmdRaw(b);
    if (ok) {
        g.logicalW.store(w);
        g.logicalH.store(h);
    }
    return ok;
}

// -----------------------------------------------------------------------------
// WIC PNG decode
// -----------------------------------------------------------------------------
static bool decodePng(IWICImagingFactory* factory, const uint8_t* data, size_t len,
                      FrameData& out) {
    if (!factory || !data || len == 0) return false;
    ComPtr<IWICStream> stream;
    ComPtr<IWICBitmapDecoder> dec;
    ComPtr<IWICBitmapFrameDecode> frame;
    ComPtr<IWICFormatConverter> conv;
    if (FAILED(factory->CreateStream(&stream))) return false;
    if (FAILED(stream->InitializeFromMemory((BYTE*)data, (DWORD)len))) return false;
    if (FAILED(factory->CreateDecoderFromStream(stream.Get(), nullptr,
                                                WICDecodeMetadataCacheOnLoad, &dec)))
        return false;
    if (FAILED(dec->GetFrame(0, &frame))) return false;
    if (FAILED(factory->CreateFormatConverter(&conv))) return false;
    if (FAILED(conv->Initialize(frame.Get(), GUID_WICPixelFormat32bppBGRA,
                                WICBitmapDitherTypeNone, nullptr, 0.0,
                                WICBitmapPaletteTypeCustom)))
        return false;
    UINT w = 0, h = 0;
    if (FAILED(conv->GetSize(&w, &h)) || w == 0 || h == 0) return false;
    out.w = (int)w;
    out.h = (int)h;
    out.bgra.resize((size_t)w * h * 4);
    if (FAILED(conv->CopyPixels(nullptr, w * 4, (UINT)out.bgra.size(), out.bgra.data())))
        return false;
    out.dirty = true;
    return true;
}

static void networkThread() {
    CoInitializeEx(nullptr, COINIT_MULTITHREADED);
    IWICImagingFactory* wic = nullptr;
    if (FAILED(CoCreateInstance(CLSID_WICImagingFactory, nullptr, CLSCTX_INPROC_SERVER,
                                IID_PPV_ARGS(&wic)))) {
        wic = nullptr;
    }
    while (g.running.load()) {
        SOCKET s = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
        if (s == INVALID_SOCKET) { Sleep(500); continue; }
        sockaddr_in addr{};
        addr.sin_family = AF_INET;
        addr.sin_port = htons((u_short)g.port.load());
        addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
        if (connect(s, (sockaddr*)&addr, sizeof(addr)) != 0) {
            closesocket(s);
            Sleep(500);
            continue;
        }
        int nodelay = 1;
        setsockopt(s, IPPROTO_TCP, TCP_NODELAY, (const char*)&nodelay, sizeof(nodelay));
        logf("[net] connected");
        {
            std::lock_guard<std::recursive_mutex> lk(g.sendMu);
            g.sock = s;
        }
        {
            std::lock_guard<std::recursive_mutex> lk(g.mu);
            g.lastDispTask = -1;
            g.lastDispW = 0;
            g.lastDispH = 0;
            g.lastDispDens = 0;
            g.resizeDirtyTick = GetTickCount64();
        }
        while (g.running.load()) {
            uint32_t netLen = 0;
            int got = 0;
            while (got < 4) {
                int n = recv(s, (char*)&netLen + got, 4 - got, 0);
                if (n <= 0) goto disconnected;
                got += n;
            }
            uint32_t len = ntohl(netLen);
            if (len == 0 || len > (64u << 20)) goto disconnected;
            {
                std::vector<uint8_t> payload(len);
                size_t off = 0;
                while (off < len) {
                    int n = recv(s, (char*)payload.data() + off, (int)(len - off), 0);
                    if (n <= 0) goto disconnected;
                    off += (size_t)n;
                }
                uint8_t type = payload[0];
                if (type == 'J') {
                    std::string json((const char*)payload.data() + 1, len - 1);
                    logf("[net] json %s", json.substr(0, 180).c_str());
                    if (json.find("\"type\":\"notifications\"") != std::string::npos) {
                        std::vector<NotifItem> items;
                        if (parseNotificationsJson(json, items)) {
                            std::lock_guard<std::recursive_mutex> lk(g.mu);
                            for (auto& n : items) {
                                std::wstring title = widen(n.title.empty() ? n.pkg : n.title);
                                std::wstring body = widen(n.text.empty() ? std::string("Android 通知") : n.text);
                                if (!n.pkg.empty()) body = widen(n.pkg) + L"\\n" + body;
                                g.pendingBalloons.emplace_back(title, body);
                                logf("[notify] %s | %s", n.title.c_str(), n.text.c_str());
                            }
                            while (g.pendingBalloons.size() > 8) g.pendingBalloons.erase(g.pendingBalloons.begin());
                        }
                    } else if (json.find("\"type\":\"clipboard\"") != std::string::npos) {
                        std::string text;
                        if (parseClipboardJson(json, text) && !text.empty()) {
                            std::lock_guard<std::recursive_mutex> lk(g.mu);
                            g.pendingClipboard = text;
                            g.hasPendingClipboard = true;
                            logf("[clip] guest->host %zu chars", text.size());
                        }
                    } else {
                        int active = -1;
                        std::vector<TaskState> parsed;
                        if (parseTasksJson(json, active, parsed)) {
                            logf("[net] parsed active=%d tasks=%zu", active, parsed.size());
                            std::lock_guard<std::recursive_mutex> lk(g.mu);
                            g.activeTask = active;
                            std::set<int> present;
                            for (auto& p : parsed) {
                                present.insert(p.id);
                                auto it = g.tasks.find(p.id);
                                if (it == g.tasks.end()) {
                                    TaskState t;
                                    t.id = p.id;
                                    t.pkg = p.pkg;
                                    t.cls = p.cls;
                                    t.label = p.label;
                                    t.visible = p.visible;
                                    t.focused = (p.id == active);
                                    g.tasks.emplace(p.id, std::move(t));
                                } else {
                                    it->second.pkg = p.pkg;
                                    it->second.cls = p.cls;
                                    it->second.label = p.label;
                                    it->second.visible = p.visible;
                                    it->second.focused = (p.id == active);
                                    it->second.titleDirty = true;
                                }
                            }
                            // Keep windows for tasks omitted only if the list is
                            // unexpectedly empty; otherwise drop removed tasks.
                            if (!parsed.empty()) {
                                for (auto it = g.tasks.begin(); it != g.tasks.end();) {
                                    if (!present.count(it->first)) it = g.tasks.erase(it);
                                    else ++it;
                                }
                                for (auto it = g.suppressedUntil.begin(); it != g.suppressedUntil.end();) {
                                    if (!present.count(it->first)) it = g.suppressedUntil.erase(it);
                                    else ++it;
                                }
                            }
                            g.vncNeedFrame.store(true);
                        }
                    }
                } else if (type == 'R') {
                    if (len >= 21) {
                        int32_t taskId = ntohl(*(const uint32_t*)(payload.data() + 1));
                        int32_t seq = (int32_t)ntohl(*(const uint32_t*)(payload.data() + 5));
                        int32_t fw = (int32_t)ntohl(*(const uint32_t*)(payload.data() + 9));
                        int32_t fh = (int32_t)ntohl(*(const uint32_t*)(payload.data() + 13));
                        int32_t pixLen = (int32_t)ntohl(*(const uint32_t*)(payload.data() + 17));
                        if (taskId > 0 && fw > 0 && fh > 0 && fw <= 8192 && fh <= 8192
                                && pixLen > 0 && (size_t)pixLen == (size_t)fw * (size_t)fh * 4
                                && (size_t)pixLen <= len - 21) {
                            FrameData fd;
                            fd.seq = (uint64_t)(uint32_t)seq;
                            fd.w = fw;
                            fd.h = fh;
                            size_t npx = (size_t)fw * (size_t)fh;
                            fd.bgra.resize(npx * 4);
                            const uint8_t* src = payload.data() + 21;
                            uint8_t* dst = fd.bgra.data();
                            for (size_t i = 0; i < npx; ++i) {
                                dst[0] = src[2];
                                dst[1] = src[1];
                                dst[2] = src[0];
                                dst[3] = src[3];
                                src += 4;
                                dst += 4;
                            }
                            fd.dirty = true;
                            logf("[net] raw task=%d seq=%d %dx%d len=%d", taskId, seq, fw, fh, pixLen);
                            std::lock_guard<std::recursive_mutex> lk(g.mu);
                            g.pending.taskId = taskId;
                            g.pending.frame = std::move(fd);
                            g.pendingValid = true;
                            g.lastPendingSeq = g.pending.frame.seq;
                        }
                    }
                } else if (type == 'I') {
                    if (len >= 13) {
                        int32_t taskId = (int32_t)((payload[1] << 24) | (payload[2] << 16) |
                                                   (payload[3] << 8) | payload[4]);
                        int32_t seq = (int32_t)((payload[5] << 24) | (payload[6] << 16) |
                                                (payload[7] << 8) | payload[8]);
                        int32_t pngLen = (int32_t)((payload[9] << 24) | (payload[10] << 16) |
                                                   (payload[11] << 8) | payload[12]);
                        if (pngLen > 0 && (size_t)pngLen <= len - 13 && taskId > 0) {
                            FrameData fd;
                            fd.seq = (uint64_t)(uint32_t)seq;
                            logf("[net] png task=%d seq=%d len=%d", taskId, seq, pngLen);
                            if (decodePng(wic, payload.data() + 13, (size_t)pngLen, fd)) {
                                std::lock_guard<std::recursive_mutex> lk(g.mu);
                                g.pending.taskId = taskId;
                                g.pending.frame = std::move(fd);
                                g.pendingValid = true;
                                g.lastPendingSeq = g.pending.frame.seq;
                            }
                        }
                    }
                }
            }
        }
    disconnected:
        logf("[net] disconnected");
        {
            std::lock_guard<std::recursive_mutex> lk(g.sendMu);
            if (g.sock == s) {
                g.sock = INVALID_SOCKET;
                shutdown(s, SD_BOTH);
                closesocket(s);
            }
        }
        Sleep(300);
    }
    if (wic) wic->Release();
    CoUninitialize();
}

// -----------------------------------------------------------------------------
// QEMU VNC framebuffer receiver (host-side scanout capture)
// -----------------------------------------------------------------------------
static bool recvExact(SOCKET s, void* buf, size_t n) {
    uint8_t* p = (uint8_t*)buf;
    size_t off = 0;
    while (off < n) {
        int r = recv(s, (char*)p + off, (int)(n - off), 0);
        if (r <= 0) return false;
        off += (size_t)r;
    }
    return true;
}

static bool sendExact(SOCKET s, const void* buf, size_t n) {
    const uint8_t* p = (const uint8_t*)buf;
    size_t off = 0;
    while (off < n) {
        int r = send(s, (const char*)p + off, (int)(n - off), 0);
        if (r <= 0) return false;
        off += (size_t)r;
    }
    return true;
}

static uint32_t rfbBe32(const uint8_t* p) {
    return ((uint32_t)p[0] << 24) | ((uint32_t)p[1] << 16) |
           ((uint32_t)p[2] << 8) | (uint32_t)p[3];
}

static uint32_t rfbLe32(const uint8_t* p) {
    return (uint32_t)p[0] | ((uint32_t)p[1] << 8) |
           ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24);
}

static void rfbCopyRect(std::vector<uint8_t>& fb, int fw, int fh,
                        int sx, int sy, int dx, int dy, int w, int h) {
    if (sx < 0 || sy < 0 || dx < 0 || dy < 0 || w <= 0 || h <= 0 ||
        sx + w > fw || dx + w > fw || sy + h > fh || dy + h > fh) return;
    bool down = dy > sy;
    for (int r = 0; r < h; ++r) {
        int rr = down ? (h - 1 - r) : r;
        uint8_t* dst = fb.data() + ((size_t)(dy + rr) * fw + dx) * 4;
        const uint8_t* src = fb.data() + ((size_t)(sy + rr) * fw + sx) * 4;
        memmove(dst, src, (size_t)w * 4);
    }
}

static void vncPublish(const std::vector<uint8_t>& fb, int w, int h, uint64_t seq) {
    std::lock_guard<std::recursive_mutex> lk(g.mu);
    int task = g.activeTask;
    if (task <= 0) return;
    g.pending.taskId = task;
    g.pending.frame.w = w;
    g.pending.frame.h = h;
    g.pending.frame.bgra = fb;
    g.pending.frame.seq = seq;
    g.pending.frame.dirty = true;
    g.pendingValid = true;
    g.lastPendingSeq = seq;
}

static bool vncSendFbReq(SOCKET s, int fw, int fh, bool incremental) {
    uint8_t req[10]{};
    req[0] = 3;
    req[1] = incremental ? 1 : 0;
    req[6] = (uint8_t)(fw >> 8); req[7] = (uint8_t)(fw & 255);
    req[8] = (uint8_t)(fh >> 8); req[9] = (uint8_t)(fh & 255);
    return sendExact(s, req, 10);
}

struct TrebleShmHeader {
    volatile LONG seq;
    volatile LONG width;
    volatile LONG height;
    volatile LONG stride;
    volatile LONG format;
    volatile LONG reserved;
    volatile ULONGLONG timestamp;
    volatile LONG writerPid;
};

#define TREBLE_SHM_PIXEL_OFFSET 4096u
#define TREBLE_SHM_MAX_BYTES (32u * 1024u * 1024u)

static void shmThread() {
    wchar_t name[256] = L"Local\\WSATrebleScanout";
    GetEnvironmentVariableW(L"TREBLE_SCANOUT_SHM", name, 256);
    wchar_t evtName[256] = L"Local\\WSATrebleScanoutEvt";
    GetEnvironmentVariableW(L"TREBLE_SCANOUT_EVT", evtName, 256);
    HANDLE h = nullptr;
    BYTE* view = nullptr;
    HANDLE ev = nullptr;
    while (g.running.load() && !view) {
        h = OpenFileMappingW(FILE_MAP_READ, FALSE, name);
        if (h) {
            view = (BYTE*)MapViewOfFile(h, FILE_MAP_READ, 0, 0, 0);
            if (!view) { CloseHandle(h); h = nullptr; }
        }
        if (!view) { Sleep(100); continue; }
        ev = OpenEventW(SYNCHRONIZE, FALSE, evtName);
        g.shmActive.store(true);
        logf("[shm] connected to %ls evt=%d", name, ev ? 1 : 0);
    }
    if (!view) return;
    std::vector<uint8_t> fb;
    int fw = 0, fh = 0;
    LONG last = 0;
    uint64_t seq = 1;
    while (g.running.load()) {
        bool need = g.vncNeedFrame.exchange(false);
        TrebleShmHeader* hd = (TrebleShmHeader*)view;
        LONG s1 = hd->seq;
        bool updated = false;
        if ((s1 & 1) == 0 && s1 != 0 && s1 != last) {
            int w = hd->width, ht = hd->height;
            if (w > 0 && ht > 0 && w <= 4096 && ht <= 4096 &&
                (size_t)w * (size_t)ht * 4 <= TREBLE_SHM_MAX_BYTES) {
                std::vector<uint8_t> tmp((size_t)w * (size_t)ht * 4);
                memcpy(tmp.data(), view + TREBLE_SHM_PIXEL_OFFSET, tmp.size());
                MemoryBarrier();
                LONG s2 = hd->seq;
                if (s2 == s1) {
                    fb.swap(tmp);
                    fw = w;
                    fh = ht;
                    last = s1;
                    updated = true;
                }
            }
        }
        if ((updated || need) && !fb.empty() && g.activeTask > 0) {
            vncPublish(fb, fw, fh, seq++);
        }
        if (ev) WaitForSingleObject(ev, 4);
        else Sleep(2);
    }
    if (ev) CloseHandle(ev);
    UnmapViewOfFile(view);
    CloseHandle(h);
}

static void vncThread() {
    int port = g.vncPort.load();
    if (port <= 0) return;
    for (int i = 0; i < 20 && !g.shmActive.load(); i++) Sleep(50);
    if (g.shmActive.load()) {
        logf("[vnc] shm capture active, vnc fallback idle");
        return;
    }
    uint64_t seq = 1;
    while (g.running.load()) {
        SOCKET s = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
        if (s == INVALID_SOCKET) { Sleep(400); continue; }
        sockaddr_in addr{};
        addr.sin_family = AF_INET;
        addr.sin_port = htons((u_short)port);
        addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
        if (connect(s, (sockaddr*)&addr, sizeof(addr)) != 0) {
            closesocket(s);
            Sleep(400);
            continue;
        }
        int nodelay = 1;
        setsockopt(s, IPPROTO_TCP, TCP_NODELAY, (const char*)&nodelay, sizeof(nodelay));
        char ver[12];
        if (!recvExact(s, ver, 12)) goto vnc_disc;
        if (!sendExact(s, "RFB 003.008\n", 12)) goto vnc_disc;
        {
            uint8_t nsec = 0;
            if (!recvExact(s, &nsec, 1)) goto vnc_disc;
            if (nsec == 0) goto vnc_disc;
            std::vector<uint8_t> secs(nsec);
            if (!recvExact(s, secs.data(), nsec)) goto vnc_disc;
            bool hasNone = false;
            for (uint8_t t : secs) if (t == 1) hasNone = true;
            if (!hasNone) { logf("[vnc] no None security type"); goto vnc_disc; }
            uint8_t pick = 1;
            if (!sendExact(s, &pick, 1)) goto vnc_disc;
            uint8_t res[4];
            if (!recvExact(s, res, 4)) goto vnc_disc;
            if (rfbBe32(res) != 0) { logf("[vnc] security failed"); goto vnc_disc; }
        }
        {
            uint8_t shared = 1;
            if (!sendExact(s, &shared, 1)) goto vnc_disc;
        }
        int fw = 0, fh = 0;
        {
            uint8_t si[4];
            if (!recvExact(s, si, 4)) goto vnc_disc;
            fw = (si[0] << 8) | si[1];
            fh = (si[2] << 8) | si[3];
            uint8_t pf[16];
            if (!recvExact(s, pf, 16)) goto vnc_disc;
            uint32_t nl = 0;
            if (!recvExact(s, &nl, 4)) goto vnc_disc;
            nl = rfbBe32((const uint8_t*)&nl);
            if (nl > 65536) goto vnc_disc;
            std::vector<uint8_t> nm(nl);
            if (nl && !recvExact(s, nm.data(), nl)) goto vnc_disc;
        }
        if (fw <= 0 || fh <= 0 || fw > 8192 || fh > 8192) goto vnc_disc;
        // Request 32bpp little-endian BGRX so it maps directly to BGRA.
        {
            uint8_t spf[20]{};
            spf[0] = 0;
            spf[4] = 32; spf[5] = 24; spf[6] = 0; spf[7] = 1;
            spf[8] = 0; spf[9] = 255; spf[10] = 0; spf[11] = 255;
            spf[12] = 0; spf[13] = 255;
            spf[14] = 16; spf[15] = 8; spf[16] = 0;
            if (!sendExact(s, spf, 20)) goto vnc_disc;
        }
        // SetEncodings: Raw, CopyRect and ExtendedDesktopSize.
        {
            uint8_t se[16]{};
            se[0] = 2;
            se[2] = 0; se[3] = 3;
            se[4] = 0; se[5] = 0; se[6] = 0; se[7] = 0;         // Raw
            se[8] = 0; se[9] = 0; se[10] = 0; se[11] = 1;       // CopyRect
            se[12] = 0xFF; se[13] = 0xFF; se[14] = 0xFE; se[15] = 0xCC; // ExtendedDesktopSize (-308)
            if (!sendExact(s, se, 16)) goto vnc_disc;
        }
        if (!vncSendFbReq(s, fw, fh, false)) goto vnc_disc;
        {
            std::vector<uint8_t> fb((size_t)fw * (size_t)fh * 4, 0);
            logf("[vnc] connected %dx%d port=%d", fw, fh, port);
            g.vncNeedFrame.store(false);
            while (g.running.load()) {
                fd_set rfds;
                FD_ZERO(&rfds);
                FD_SET(s, &rfds);
                timeval tv{0, 100000};
                int sel = select(0, &rfds, nullptr, nullptr, &tv);
                if (sel < 0) break;
                if (sel == 0) {
                    if (g.vncNeedFrame.exchange(false)) {
                        if (fb.size() && g.activeTask > 0) vncPublish(fb, fw, fh, seq++);
                    }
                    continue;
                }
                uint8_t type = 0;
                if (!recvExact(s, &type, 1)) break;
                if (type == 0) {
                    uint8_t hdr[3];
                    if (!recvExact(s, hdr, 3)) break;
                    int nrects = (hdr[1] << 8) | hdr[2];
                    bool bad = false;
                    bool resized = false;
                    bool hadPixels = false;
                    for (int i = 0; i < nrects && !bad && !resized; ++i) {
                        uint8_t rh[12];
                        if (!recvExact(s, rh, 12)) { bad = true; break; }
                        int x = (rh[0] << 8) | rh[1];
                        int y = (rh[2] << 8) | rh[3];
                        int rw = (rh[4] << 8) | rh[5];
                        int rhh = (rh[6] << 8) | rh[7];
                        int enc = (int32_t)rfbBe32(rh + 8);
                        if (enc == 0) {
                            if (x < 0 || y < 0 || rw < 0 || rhh < 0 ||
                                x + rw > fw || y + rhh > fh) { bad = true; break; }
                            hadPixels = true;
                            for (int row = 0; row < rhh; ++row) {
                                uint8_t* dst = fb.data() + ((size_t)(y + row) * fw + x) * 4;
                                if (!recvExact(s, dst, (size_t)rw * 4)) { bad = true; break; }
                                for (int px = 0; px < rw; ++px) dst[px * 4 + 3] = 255;
                            }
                        } else if (enc == 1) {
                            uint8_t ch[4];
                            if (!recvExact(s, ch, 4)) { bad = true; break; }
                            int sx = (ch[0] << 8) | ch[1];
                            int sy = (ch[2] << 8) | ch[3];
                            rfbCopyRect(fb, fw, fh, sx, sy, x, y, rw, rhh);
                            hadPixels = true;
                        } else if (enc == -308) {
                            // ExtendedDesktopSize: reason, result, width, height, nScreens, screens...
                            uint8_t nsb[4];
                            if (!recvExact(s, nsb, 4)) { bad = true; break; }
                            // QEMU 11.1 writes the screen-count word byte-swapped
                            // relative to the rest of the RFB message; accept either.
                            uint32_t ns = rfbBe32(nsb);
                            if (ns > 64) ns = rfbLe32(nsb);
                            if (ns > 64) { bad = true; break; }
                            std::vector<uint8_t> screens((size_t)ns * 16);
                            if (ns && !recvExact(s, screens.data(), screens.size())) { bad = true; break; }
                            if (rw > 0 && rhh > 0 && (rw != fw || rhh != fh)) {
                                logf("[vnc] desktop resize %dx%d (was %dx%d)", rw, rhh, fw, fh);
                                resized = true;
                                break;
                            }
                        } else if (enc == -223) {
                            if (rw > 0 && rhh > 0 && (rw != fw || rhh != fh)) {
                                logf("[vnc] desktop resize %dx%d (was %dx%d)", rw, rhh, fw, fh);
                                resized = true;
                                break;
                            }
                        } else {
                            logf("[vnc] unsupported encoding %d", enc);
                            bad = true;
                            break;
                        }
                    }
                    if (resized) break;
                    if (bad) break;
                    if (hadPixels && g.activeTask > 0) vncPublish(fb, fw, fh, seq++);
                    g.vncNeedFrame.store(false);
                    if (!vncSendFbReq(s, fw, fh, true)) break;
                } else if (type == 1) {
                    uint8_t cm[5];
                    if (!recvExact(s, cm, 5)) break;
                    int n = (cm[3] << 8) | cm[4];
                    std::vector<uint8_t> tmp((size_t)n * 6);
                    if (n && !recvExact(s, tmp.data(), tmp.size())) break;
                } else if (type == 2) {
                } else if (type == 3) {
                    uint8_t ct[7];
                    if (!recvExact(s, ct, 7)) break;
                    uint32_t len = rfbBe32(ct + 3);
                    if (len > (1u << 20)) break;
                    std::vector<uint8_t> tmp(len);
                    if (len && !recvExact(s, tmp.data(), len)) break;
                } else {
                    logf("[vnc] unknown server message %d", (int)type);
                    break;
                }
            }
        }
    vnc_disc:
        closesocket(s);
        Sleep(400);
    }
}

// -----------------------------------------------------------------------------
// Direct3D 11
// -----------------------------------------------------------------------------
static const char* kShaderSrc = R"HLSL(
cbuffer UVCB : register(b0) { float4 uvRect; };
struct VSOut { float4 pos : SV_POSITION; float2 uv : TEXCOORD0; };
VSOut VSMain(uint id : SV_VertexID) {
    VSOut o;
    float2 p = float2((id << 1) & 2, id & 2);
    o.uv = uvRect.xy + p * uvRect.zw;
    o.pos = float4(p.x * 2.0 - 1.0, 1.0 - p.y * 2.0, 0.0, 1.0);
    return o;
}
Texture2D tex0 : register(t0);
SamplerState samp0 : register(s0);
float4 PSMain(VSOut i) : SV_TARGET {
    return tex0.Sample(samp0, i.uv);
}
)HLSL";

static bool initD3D() {
    UINT flags = D3D11_CREATE_DEVICE_BGRA_SUPPORT;
    D3D_FEATURE_LEVEL fl = D3D_FEATURE_LEVEL_11_0;
    HRESULT hr = D3D11CreateDevice(nullptr, D3D_DRIVER_TYPE_HARDWARE, nullptr, flags,
                                   nullptr, 0, D3D11_SDK_VERSION, &g.device, &fl, &g.ctx);
    if (FAILED(hr)) {
        hr = D3D11CreateDevice(nullptr, D3D_DRIVER_TYPE_WARP, nullptr, flags,
                               nullptr, 0, D3D11_SDK_VERSION, &g.device, &fl, &g.ctx);
    }
    if (FAILED(hr)) return false;
    ComPtr<IDXGIDevice> dxgiDev;
    if (FAILED(g.device.As(&dxgiDev))) return false;
    ComPtr<IDXGIAdapter> adapter;
    if (FAILED(dxgiDev->GetAdapter(&adapter))) return false;
    if (FAILED(adapter->GetParent(__uuidof(IDXGIFactory2), (void**)&g.factory))) return false;

    ComPtr<ID3DBlob> vsBlob, psBlob, err;
    if (FAILED(D3DCompile(kShaderSrc, strlen(kShaderSrc), nullptr, nullptr, nullptr,
                          "VSMain", "vs_5_0", 0, 0, &vsBlob, &err)))
        return false;
    if (FAILED(D3DCompile(kShaderSrc, strlen(kShaderSrc), nullptr, nullptr, nullptr,
                          "PSMain", "ps_5_0", 0, 0, &psBlob, &err)))
        return false;
    if (FAILED(g.device->CreateVertexShader(vsBlob->GetBufferPointer(), vsBlob->GetBufferSize(),
                                            nullptr, &g.vs)))
        return false;
    if (FAILED(g.device->CreatePixelShader(psBlob->GetBufferPointer(), psBlob->GetBufferSize(),
                                           nullptr, &g.ps)))
        return false;

    D3D11_SAMPLER_DESC sd{};
    sd.Filter = D3D11_FILTER_MIN_MAG_MIP_LINEAR;
    sd.AddressU = sd.AddressV = sd.AddressW = D3D11_TEXTURE_ADDRESS_CLAMP;
    sd.MaxLOD = D3D11_FLOAT32_MAX;
    if (FAILED(g.device->CreateSamplerState(&sd, &g.sampler))) return false;

    D3D11_RASTERIZER_DESC rd{};
    rd.FillMode = D3D11_FILL_SOLID;
    rd.CullMode = D3D11_CULL_NONE;
    g.device->CreateRasterizerState(&rd, &g.raster);

    D3D11_BUFFER_DESC cbd{};
    cbd.ByteWidth = 16;
    cbd.Usage = D3D11_USAGE_DYNAMIC;
    cbd.BindFlags = D3D11_BIND_CONSTANT_BUFFER;
    cbd.CPUAccessFlags = D3D11_CPU_ACCESS_WRITE;
    if (FAILED(g.device->CreateBuffer(&cbd, nullptr, &g.uvCB))) return false;
    g.d3dReady = true;
    return true;
}

static bool createSwapchain(TaskState& t) {
    logf("[d3d] createSwapchain task=%d", t.id);
    if (!g.d3dReady || !t.hwnd) return false;
    RECT rc;
    GetClientRect(t.hwnd, &rc);
    int w = rc.right - rc.left;
    int h = rc.bottom - rc.top;
    if (w <= 0) w = 1;
    if (h <= 0) h = 1;
    DXGI_SWAP_CHAIN_DESC1 desc{};
    desc.Width = (UINT)w;
    desc.Height = (UINT)h;
    desc.Format = DXGI_FORMAT_B8G8R8A8_UNORM;
    desc.Stereo = FALSE;
    desc.SampleDesc.Count = 1;
    desc.BufferUsage = DXGI_USAGE_RENDER_TARGET_OUTPUT;
    desc.BufferCount = 2;
    desc.Scaling = DXGI_SCALING_STRETCH;
    desc.SwapEffect = DXGI_SWAP_EFFECT_FLIP_DISCARD;
    desc.AlphaMode = DXGI_ALPHA_MODE_IGNORE;
    HRESULT hr = g.factory->CreateSwapChainForHwnd(g.device.Get(), t.hwnd, &desc,
                                                   nullptr, nullptr, &t.swap);
    if (FAILED(hr)) {
        desc.SwapEffect = DXGI_SWAP_EFFECT_DISCARD;
        desc.Scaling = DXGI_SCALING_STRETCH;
        hr = g.factory->CreateSwapChainForHwnd(g.device.Get(), t.hwnd, &desc,
                                               nullptr, nullptr, &t.swap);
    }
    logf("[d3d] swap hr=0x%08lx", (unsigned long)hr);
    if (FAILED(hr)) return false;
    g.factory->MakeWindowAssociation(t.hwnd, DXGI_MWA_NO_ALT_ENTER);
    ComPtr<ID3D11Texture2D> back;
    if (FAILED(t.swap->GetBuffer(0, IID_PPV_ARGS(&back)))) return false;
    t.swap->GetDesc1(&desc);
    t.width = (int)desc.Width;
    t.height = (int)desc.Height;
    return SUCCEEDED(g.device->CreateRenderTargetView(back.Get(), nullptr, &t.rtv));
}

static bool resizeSwapchain(TaskState& t, int w, int h) {
    if (!t.swap || w <= 0 || h <= 0) return false;
    t.rtv.Reset();
    HRESULT hr = t.swap->ResizeBuffers(0, (UINT)w, (UINT)h, DXGI_FORMAT_UNKNOWN, 0);
    if (FAILED(hr)) return false;
    ComPtr<ID3D11Texture2D> back;
    if (FAILED(t.swap->GetBuffer(0, IID_PPV_ARGS(&back)))) return false;
    t.width = w;
    t.height = h;
    return SUCCEEDED(g.device->CreateRenderTargetView(back.Get(), nullptr, &t.rtv));
}

static void uploadFrame(TaskState& t) {
    FrameData& f = t.frame;
    if (!g.d3dReady || !f.dirty || f.bgra.empty() || f.w <= 0 || f.h <= 0) return;
    if (!f.tex || f.texW != f.w || f.texH != f.h) {
        f.srv.Reset();
        f.tex.Reset();
        D3D11_TEXTURE2D_DESC td{};
        td.Width = (UINT)f.w;
        td.Height = (UINT)f.h;
        td.MipLevels = 1;
        td.ArraySize = 1;
        td.Format = DXGI_FORMAT_B8G8R8A8_UNORM;
        td.SampleDesc.Count = 1;
        td.Usage = D3D11_USAGE_DYNAMIC;
        td.BindFlags = D3D11_BIND_SHADER_RESOURCE;
        td.CPUAccessFlags = D3D11_CPU_ACCESS_WRITE;
        if (FAILED(g.device->CreateTexture2D(&td, nullptr, &f.tex))) return;
        D3D11_SHADER_RESOURCE_VIEW_DESC srd{};
        srd.Format = td.Format;
        srd.ViewDimension = D3D11_SRV_DIMENSION_TEXTURE2D;
        srd.Texture2D.MipLevels = 1;
        if (FAILED(g.device->CreateShaderResourceView(f.tex.Get(), &srd, &f.srv))) {
            f.tex.Reset();
            return;
        }
        f.texW = f.w;
        f.texH = f.h;
    }
    D3D11_MAPPED_SUBRESOURCE map{};
    if (FAILED(g.ctx->Map(f.tex.Get(), 0, D3D11_MAP_WRITE_DISCARD, 0, &map))) return;
    size_t rowBytes = (size_t)f.w * 4;
    for (int y = 0; y < f.h; ++y) {
        memcpy((uint8_t*)map.pData + (size_t)y * map.RowPitch,
               f.bgra.data() + (size_t)y * rowBytes, rowBytes);
    }
    g.ctx->Unmap(f.tex.Get(), 0);
    f.dirty = false;
}

static RECT fitRect(int cw, int ch, int fw, int fh) {
    if (g_scaleMode == 1) {
        return RECT{0, 0, cw, ch};
    }
    int lw = g.logicalW.load();
    int lh = g.logicalH.load();
    if (lw > 0 && lh > 0) { fw = lw; fh = lh; }
    if (fw <= 0) fw = g.devW;
    if (fh <= 0) fh = g.devH;
    double sx = (double)cw / (double)fw;
    double sy = (double)ch / (double)fh;
    double s = sx < sy ? sx : sy;
    int w = (int)(fw * s + 0.5);
    int h = (int)(fh * s + 0.5);
    if (w < 1) w = 1;
    if (h < 1) h = 1;
    int x = (cw - w) / 2;
    int y = (ch - h) / 2;
    return RECT{x, y, x + w, y + h};
}

static void computeDisplayForWindow(HWND hwnd, int& lw, int& lh, int& dens) {
    RECT rc{};
    GetClientRect(hwnd, &rc);
    int cw = rc.right - rc.left;
    int ch = rc.bottom - rc.top;
    if (cw < 320) cw = 320;
    if (ch < 240) ch = 240;
    if (cw > 2560) cw = 2560;
    if (ch > 1600) ch = 1600;
    lw = cw & ~1;
    lh = ch & ~1;
    dens = g.skinDpi > 0 ? g.skinDpi : 320;
    if (dens < 120) dens = 120;
    if (dens > 720) dens = 720;
}

static void renderTask(TaskState& t) {
    if (!t.swap || !t.rtv) return;
    float clear[4] = {0.020f, 0.024f, 0.035f, 1.0f};
    g.ctx->ClearRenderTargetView(t.rtv.Get(), clear);
    if (t.hasFrame && t.frame.srv) {
        RECT rc;
        GetClientRect(t.hwnd, &rc);
        int cw = rc.right - rc.left;
        int ch = rc.bottom - rc.top;
        // SurfaceFlinger composes the logical display into the fixed physical
        // scanout with aspect-fit letterboxing.  Crop out that letterbox and
        // map only the logical content region onto the whole client area, so
        // arbitrary window aspect ratios show the complete desktop 1:1.
        float u0 = 0.0f, v0 = 0.0f, u1 = 1.0f, v1 = 1.0f;
        int fw = t.frame.w, fh = t.frame.h;
        int lw = g.logicalW.load(), lh = g.logicalH.load();
        if (fw > 0 && fh > 0 && lw > 0 && lh > 0) {
            double logicalAspect = (double)lw / (double)lh;
            double frameAspect = (double)fw / (double)fh;
            if (logicalAspect > frameAspect) {
                double sh = (double)fw / logicalAspect;
                double y0 = ((double)fh - sh) * 0.5;
                v0 = (float)(y0 / (double)fh);
                v1 = (float)((y0 + sh) / (double)fh);
            } else if (logicalAspect < frameAspect) {
                double sw = (double)fh * logicalAspect;
                double x0 = ((double)fw - sw) * 0.5;
                u0 = (float)(x0 / (double)fw);
                u1 = (float)((x0 + sw) / (double)fw);
            }
        }
        RECT dest = fitRect(cw, ch, t.frame.w, t.frame.h);
        if (dest.right > dest.left && dest.bottom > dest.top) {
            if (g.uvCB) {
                D3D11_MAPPED_SUBRESOURCE map{};
                if (SUCCEEDED(g.ctx->Map(g.uvCB.Get(), 0, D3D11_MAP_WRITE_DISCARD, 0, &map))) {
                    float* q = (float*)map.pData;
                    q[0] = u0; q[1] = v0; q[2] = u1 - u0; q[3] = v1 - v0;
                    g.ctx->Unmap(g.uvCB.Get(), 0);
                }
            }
            D3D11_VIEWPORT vp{};
            vp.TopLeftX = (FLOAT)dest.left;
            vp.TopLeftY = (FLOAT)dest.top;
            vp.Width = (FLOAT)(dest.right - dest.left);
            vp.Height = (FLOAT)(dest.bottom - dest.top);
            vp.MinDepth = 0.0f;
            vp.MaxDepth = 1.0f;
            g.ctx->RSSetViewports(1, &vp);
            if (g.raster) g.ctx->RSSetState(g.raster.Get());
            g.ctx->OMSetRenderTargets(1, t.rtv.GetAddressOf(), nullptr);
            g.ctx->VSSetShader(g.vs.Get(), nullptr, 0);
            g.ctx->VSSetConstantBuffers(0, 1, g.uvCB.GetAddressOf());
            g.ctx->PSSetShader(g.ps.Get(), nullptr, 0);
            ID3D11ShaderResourceView* srv = t.frame.srv.Get();
            g.ctx->PSSetShaderResources(0, 1, &srv);
            ID3D11SamplerState* smp = g.sampler.Get();
            g.ctx->PSSetSamplers(0, 1, &smp);
            g.ctx->IASetInputLayout(nullptr);
            g.ctx->IASetPrimitiveTopology(D3D11_PRIMITIVE_TOPOLOGY_TRIANGLESTRIP);
            g.ctx->Draw(4, 0);
            ID3D11ShaderResourceView* nullsrv = nullptr;
            g.ctx->PSSetShaderResources(0, 1, &nullsrv);
        }
    }
    t.swap->Present(1, 0);
}

// -----------------------------------------------------------------------------
// Win32 windows and input
// -----------------------------------------------------------------------------
static void updateTitle(TaskState& t) {
    std::wstring title = widen(t.label.empty() ? t.pkg : t.label);
    if (!t.pkg.empty()) title += L" — " + widen(t.pkg);
    if (!g.instanceTitle.empty()) title += L"  ·  " + g.instanceTitle;
    SetWindowTextW(t.hwnd, title.c_str());
    t.titleDirty = false;
}

static bool mapClientToLogical(HWND hwnd, int cx, int cy, bool clampEdge, int& dx, int& dy) {
    RECT rc;
    GetClientRect(hwnd, &rc);
    int cw = rc.right - rc.left;
    int ch = rc.bottom - rc.top;
    if (cw <= 0 || ch <= 0) return false;
    int lw = g.logicalW.load();
    int lh = g.logicalH.load();
    if (lw <= 0) lw = g.devW > 0 ? g.devW : cw;
    if (lh <= 0) lh = g.devH > 0 ? g.devH : ch;
    // The host displays the logical desktop across the entire client area
    // (fill mode).  In optional letterbox mode, map within the fitted rect.
    int x0 = 0, y0 = 0, w = cw, h = ch;
    if (g_scaleMode != 1) {
        RECT dest = fitRect(cw, ch, lw, lh);
        x0 = dest.left; y0 = dest.top;
        w = std::max(1, (int)(dest.right - dest.left));
        h = std::max(1, (int)(dest.bottom - dest.top));
    }
    if (!clampEdge) {
        if (cx < x0 || cx >= x0 + w || cy < y0 || cy >= y0 + h) return false;
    }
    double fx = (double)(cx - x0) / (double)w;
    double fy = (double)(cy - y0) / (double)h;
    if (fx < 0.0) fx = 0.0;
    if (fx > 1.0) fx = 1.0;
    if (fy < 0.0) fy = 0.0;
    if (fy > 1.0) fy = 1.0;
    dx = (int)(fx * lw);
    dy = (int)(fy * lh);
    if (dx < 0) dx = 0;
    if (dy < 0) dy = 0;
    if (dx >= lw) dx = lw - 1;
    if (dy >= lh) dy = lh - 1;
    return true;
}

static bool clientToDevice(HWND hwnd, int cx, int cy, int& dx, int& dy) {
    return mapClientToLogical(hwnd, cx, cy, false, dx, dy);
}

static bool clientToDeviceClamp(HWND hwnd, int cx, int cy, int& dx, int& dy) {
    return mapClientToLogical(hwnd, cx, cy, true, dx, dy);
}

static std::string getClipboardText() {
    if (!OpenClipboard(g.controller)) return {};
    std::string out;
    HANDLE h = GetClipboardData(CF_UNICODETEXT);
    if (h) {
        const wchar_t* w = (const wchar_t*)GlobalLock(h);
        if (w) {
            out = narrow(w);
            GlobalUnlock(h);
        }
    }
    CloseClipboard();
    return out;
}

static bool setClipboardText(const std::string& text) {
    if (!OpenClipboard(g.controller)) return false;
    EmptyClipboard();
    std::wstring w = widen(text);
    size_t bytes = (w.size() + 1) * sizeof(wchar_t);
    HGLOBAL h = GlobalAlloc(GMEM_MOVEABLE, bytes);
    bool ok = false;
    if (h) {
        void* mem = GlobalLock(h);
        if (mem) {
            memcpy(mem, w.c_str(), bytes);
            GlobalUnlock(h);
            if (SetClipboardData(CF_UNICODETEXT, h)) {
                ok = true;
                h = nullptr;
            }
        }
        if (h) GlobalFree(h);
    }
    CloseClipboard();
    return ok;
}

static void focusTaskFromWindow(int taskId) {
    int active;
    {
        std::lock_guard<std::recursive_mutex> lk(g.mu);
        active = g.activeTask;
    }
    if (taskId > 0 && taskId != active) sendFocus(taskId);
}

static LRESULT CALLBACK appWndProc(HWND hwnd, UINT msg, WPARAM wParam, LPARAM lParam) {
    int taskId = (int)(intptr_t)GetWindowLongPtrW(hwnd, GWLP_USERDATA);
    switch (msg) {
        case WM_NCCREATE: {
            CREATESTRUCTW* cs = (CREATESTRUCTW*)lParam;
            int id = (int)(intptr_t)cs->lpCreateParams;
            SetWindowLongPtrW(hwnd, GWLP_USERDATA, (LONG_PTR)id);
            return TRUE;
        }
        case WM_ERASEBKGND:
            return 1;
        case WM_PAINT: {
            PAINTSTRUCT ps;
            BeginPaint(hwnd, &ps);
            {
                std::lock_guard<std::recursive_mutex> lk(g.mu);
                auto it = g.tasks.find(taskId);
                if (it != g.tasks.end() && it->second.hwnd == hwnd) renderTask(it->second);
            }
            EndPaint(hwnd, &ps);
            return 0;
        }
        case WM_GETMINMAXINFO: {
            MINMAXINFO* mmi = (MINMAXINFO*)lParam;
            if (mmi) {
                RECT r{0, 0, 320, 240};
                AdjustWindowRectEx(&r, WS_OVERLAPPEDWINDOW, FALSE, 0);
                mmi->ptMinTrackSize.x = r.right - r.left;
                mmi->ptMinTrackSize.y = r.bottom - r.top;
            }
            return 0;
        }
        case WM_SIZING:
            // Free-form resize: no aspect-ratio lock.  The guest logical
            // display follows the client size and the host maps it 1:1.
            return TRUE;
        case WM_SIZE: {
            logf("[wnd] WM_SIZE task=%d %dx%d", taskId, (int)LOWORD(lParam), (int)HIWORD(lParam));
            if (wParam != SIZE_MINIMIZED) {
                g.resizeDirtyTick = GetTickCount64();
                g.resizeTaskId = taskId;
                int w = LOWORD(lParam);
                int h = HIWORD(lParam);
                std::lock_guard<std::recursive_mutex> lk(g.mu);
                auto it = g.tasks.find(taskId);
                if (it != g.tasks.end() && it->second.hwnd == hwnd && it->second.swap) {
                    resizeSwapchain(it->second, w, h);
                }
            }
            InvalidateRect(hwnd, nullptr, FALSE);
            return 0;
        }
        case WM_ENTERSIZEMOVE:
            return 0;
        case WM_EXITSIZEMOVE: {
            g.resizeDirtyTick = GetTickCount64();
            g.resizeTaskId = taskId;
            return 0;
        }
        case WM_DPICHANGED: {
            RECT* r = (RECT*)lParam;
            if (r) SetWindowPos(hwnd, nullptr, r->left, r->top, r->right - r->left,
                                r->bottom - r->top, SWP_NOZORDER | SWP_NOACTIVATE);
            g.resizeDirtyTick = GetTickCount64();
            return 0;
        }
        case WM_MOUSEACTIVATE:
            return MA_ACTIVATE;
        case WM_ACTIVATE:
            if (LOWORD(wParam) != WA_INACTIVE) {
                focusTaskFromWindow(taskId);
                g.resizeDirtyTick = GetTickCount64();
                g.resizeTaskId = taskId;
            }
            return 0;
        case WM_LBUTTONDOWN: {
            SetForegroundWindow(hwnd);
            SetFocus(hwnd);
            focusTaskFromWindow(taskId);
            SetCapture(hwnd);
            g_downHwnd = hwnd;
            g_downPt = POINT{GET_X_LPARAM(lParam), GET_Y_LPARAM(lParam)};
            g_downTick = GetTickCount();
            int dx = 0, dy = 0;
            if (clientToDevice(hwnd, g_downPt.x, g_downPt.y, dx, dy)) {
                g_lastTouchMove = GetTickCount();
                sendTouch(0, dx, dy);
            }
            logf("[mouse] down task=%d at %ld,%ld dev=%d,%d", taskId, g_downPt.x, g_downPt.y, dx, dy);
            return 0;
        }
        case WM_MOUSEMOVE: {
            if (GetCapture() == hwnd && g_downHwnd == hwnd) {
                DWORD now = GetTickCount();
                if (now - g_lastTouchMove >= 25) {
                    g_lastTouchMove = now;
                    POINT pt{GET_X_LPARAM(lParam), GET_Y_LPARAM(lParam)};
                    int dx = 0, dy = 0;
                    if (clientToDeviceClamp(hwnd, pt.x, pt.y, dx, dy)) sendTouch(2, dx, dy);
                }
            }
            return 0;
        }
        case WM_LBUTTONUP: {
            if (GetCapture() == hwnd) ReleaseCapture();
            POINT pt{GET_X_LPARAM(lParam), GET_Y_LPARAM(lParam)};
            if (g_downHwnd == hwnd) {
                int dx = 0, dy = 0;
                bool ok = clientToDeviceClamp(hwnd, pt.x, pt.y, dx, dy);
                logf("[mouse] up task=%d at %ld,%ld dev=%d,%d ok=%d", taskId, pt.x, pt.y, dx, dy, (int)ok);
                if (ok) sendTouch(1, dx, dy);
            }
            g_downHwnd = nullptr;
            return 0;
        }
        case WM_RBUTTONUP:
            focusTaskFromWindow(taskId);
            sendKey(4);
            return 0;
        case WM_MOUSEWHEEL: {
            focusTaskFromWindow(taskId);
            int delta = GET_WHEEL_DELTA_WPARAM(wParam);
            RECT rc;
            GetClientRect(hwnd, &rc);
            int cx = (rc.right - rc.left) / 2;
            int yUp, yDown;
            int dx, dy;
            int lw = g.logicalW.load(), lh = g.logicalH.load();
            if (lw <= 0) lw = g.devW;
            if (lh <= 0) lh = g.devH;
            if (!clientToDevice(hwnd, cx, rc.bottom * 2 / 3, dx, dy)) {
                dx = lw / 2;
                dy = lh * 2 / 3;
            }
            yDown = dy;
            yUp = dy - lh / 3;
            if (yUp < 0) yUp = 0;
            if (delta > 0) sendSwipe(dx, yDown, dx, yUp, 260);
            else sendSwipe(dx, yUp, dx, yDown, 260);
            return 0;
        }
        case WM_KEYDOWN: {
            focusTaskFromWindow(taskId);
            bool ctrl = (GetKeyState(VK_CONTROL) & 0x8000) != 0;
            bool alt = (GetKeyState(VK_MENU) & 0x8000) != 0;
            if (ctrl && (wParam == 'V' || wParam == 'v')) {
                std::string txt = getClipboardText();
                if (!txt.empty()) sendPaste(txt);
                return 0;
            }
            if (ctrl && (wParam == 'C' || wParam == 'c')) { sendHotkey(31, 0x1000); return 0; }
            if (ctrl && (wParam == 'A' || wParam == 'a')) { sendHotkey(29, 0x1000); return 0; }
            if (ctrl && (wParam == 'X' || wParam == 'x')) { sendHotkey(52, 0x1000); return 0; }
            if (ctrl && (wParam == 'Z' || wParam == 'z')) { sendHotkey(54, 0x1000); return 0; }
            if (ctrl && (wParam == 'H' || wParam == 'h')) { sendKey(3); return 0; }
            if (alt && wParam == VK_LEFT) { sendKey(4); return 0; }
            switch (wParam) {
                case VK_ESCAPE: sendKey(4); return 0;
                case VK_BROWSER_BACK: sendKey(4); return 0;
                case VK_F1: sendKey(3); return 0;
                case VK_F2: sendKey(187); return 0;
                case VK_F3: sendKey(26); return 0;
                case VK_BACK: sendKey(67); return 0;
                case VK_RETURN: sendKey(66); return 0;
                case VK_TAB: sendKey(61); return 0;
                case VK_UP: sendKey(19); return 0;
                case VK_DOWN: sendKey(20); return 0;
                case VK_LEFT: sendKey(21); return 0;
                case VK_RIGHT: sendKey(22); return 0;
                case VK_DELETE: sendKey(67); return 0;
                case VK_F5: {
                    g_scaleMode = g_scaleMode ? 0 : 1;
                    std::lock_guard<std::recursive_mutex> lk(g.mu);
                    for (auto& kv : g.tasks) {
                        if (kv.second.hwnd) InvalidateRect(kv.second.hwnd, nullptr, FALSE);
                    }
                    return 0;
                }
                default: break;
            }
            return 0;
        }
        case WM_CHAR: {
            wchar_t ch = (wchar_t)wParam;
            bool ctrl = (GetKeyState(VK_CONTROL) & 0x8000) != 0;
            bool alt = (GetKeyState(VK_MENU) & 0x8000) != 0;
            if (ctrl || alt) return 0;
            if (ch == L'\b' || ch == L'\r' || ch == L'\n' || ch == L'\t' || ch < 0x20) return 0;
            std::wstring ws;
            if (ch >= 0xD800 && ch <= 0xDBFF) {
                g_highSurrogate = ch;
                return 0;
            } else if (ch >= 0xDC00 && ch <= 0xDFFF) {
                if (!g_highSurrogate) return 0;
                ws.push_back(g_highSurrogate);
                ws.push_back(ch);
                g_highSurrogate = 0;
            } else {
                g_highSurrogate = 0;
                ws.push_back(ch);
            }
            std::string utf8 = narrow(ws);
            if (!utf8.empty()) {
                focusTaskFromWindow(taskId);
                sendText(utf8);
            }
            return 0;
        }
        case WM_CLOSE: {
            int tid = taskId;
            if (tid > 0) {
                std::string pkg;
                {
                    std::lock_guard<std::recursive_mutex> lk(g.mu);
                    g.suppressedUntil[tid] = GetTickCount64() + 5000;
                    auto it = g.tasks.find(tid);
                    if (it != g.tasks.end()) pkg = it->second.pkg;
                }
                sendRemove(tid, pkg);
            }
            DestroyWindow(hwnd);
            return 0;
        }
        case WM_DESTROY: {
            std::lock_guard<std::recursive_mutex> lk(g.mu);
            auto it = g.tasks.find(taskId);
            if (it != g.tasks.end() && it->second.hwnd == hwnd) {
                it->second.swap.Reset();
                it->second.rtv.Reset();
                it->second.hwnd = nullptr;
            }
            return 0;
        }
        default:
            return DefWindowProcW(hwnd, msg, wParam, lParam);
    }
}

static void showTrayMenu(HWND hwnd) {
    HMENU menu = CreatePopupMenu();
    AppendMenuW(menu, MF_STRING, 1, L"显示“主屏幕”");
    AppendMenuW(menu, MF_STRING, 2, L"显示活动应用");
    AppendMenuW(menu, MF_SEPARATOR, 0, nullptr);
    AppendMenuW(menu, MF_STRING | (g_scaleMode == 0 ? MF_CHECKED : 0), 4, L"缩放：保持比例（适应窗口）");
    AppendMenuW(menu, MF_STRING | (g_scaleMode == 1 ? MF_CHECKED : 0), 5, L"缩放：拉伸填满窗口");
    AppendMenuW(menu, MF_SEPARATOR, 0, nullptr);
    AppendMenuW(menu, MF_STRING, 3, L"退出 WSATreble 窗口宿主");
    POINT pt;
    GetCursorPos(&pt);
    SetForegroundWindow(hwnd);
    int cmd = TrackPopupMenu(menu, TPM_RETURNCMD | TPM_RIGHTBUTTON, pt.x, pt.y, 0, hwnd, nullptr);
    DestroyMenu(menu);
    if (cmd == 4 || cmd == 5) {
        g_scaleMode = (cmd == 5) ? 1 : 0;
        std::lock_guard<std::recursive_mutex> lk(g.mu);
        for (auto& kv : g.tasks) {
            if (kv.second.hwnd) InvalidateRect(kv.second.hwnd, nullptr, FALSE);
        }
    } else if (cmd == 1) {
        sendKey(3);
    } else if (cmd == 2) {
        int active;
        {
            std::lock_guard<std::recursive_mutex> lk(g.mu);
            active = g.activeTask;
        }
        auto it = g.tasks.find(active);
        if (it != g.tasks.end() && it->second.hwnd) {
            ShowWindow(it->second.hwnd, SW_SHOW);
            SetForegroundWindow(it->second.hwnd);
        }
    } else if (cmd == 3) {
        PostQuitMessage(0);
    }
}

static void addTrayIcon() {
    g.nid.cbSize = sizeof(g.nid);
    g.nid.hWnd = g.controller;
    g.nid.uID = 1;
    g.nid.uFlags = NIF_ICON | NIF_MESSAGE | NIF_TIP;
    g.nid.uCallbackMessage = WM_APP_TRAY;
    g.nid.hIcon = (HICON)LoadImageW(GetModuleHandleW(nullptr), MAKEINTRESOURCEW(101),
                                    IMAGE_ICON, 0, 0, LR_DEFAULTSIZE);
    if (!g.nid.hIcon) g.nid.hIcon = LoadIconW(nullptr, IDI_APPLICATION);
    wcscpy_s(g.nid.szTip, (L"WSATreble " + g.instanceTitle).c_str());
    if (Shell_NotifyIconW(NIM_ADD, &g.nid)) {
        g.trayAdded = true;
        logf("[notify] tray icon added");
    } else {
        logf("[notify] tray icon add failed err=%lu", GetLastError());
    }
}

static void removeTrayIcon() {
    if (g.trayAdded) {
        Shell_NotifyIconW(NIM_DELETE, &g.nid);
        g.trayAdded = false;
    }
}

static void trayBalloon(const std::wstring& title, const std::wstring& text) {
    if (!g.trayAdded) return;
    NOTIFYICONDATAW n = g.nid;
    n.uFlags = NIF_INFO;
    wcscpy_s(n.szInfoTitle, title.c_str());
    wcscpy_s(n.szInfo, text.c_str());
    n.dwInfoFlags = NIIF_INFO;
    BOOL ok = Shell_NotifyIconW(NIM_MODIFY, &n);
    logf("[notify] balloon title=%zu body=%zu ok=%d", title.size(), text.size(), (int)ok);
}

static LRESULT CALLBACK controllerWndProc(HWND hwnd, UINT msg, WPARAM wParam, LPARAM lParam) {
    switch (msg) {
        case WM_APP_TRAY:
            if (LOWORD(lParam) == WM_RBUTTONUP || LOWORD(lParam) == WM_CONTEXTMENU) {
                showTrayMenu(hwnd);
            } else if (LOWORD(lParam) == NIN_BALLOONUSERCLICK || LOWORD(lParam) == WM_LBUTTONDBLCLK) {
                int active;
                {
                    std::lock_guard<std::recursive_mutex> lk(g.mu);
                    active = g.activeTask;
                }
                auto it = g.tasks.find(active);
                if (it != g.tasks.end() && it->second.hwnd) {
                    ShowWindow(it->second.hwnd, SW_SHOW);
                    SetForegroundWindow(it->second.hwnd);
                }
            }
            return 0;
        default:
            return DefWindowProcW(hwnd, msg, wParam, lParam);
    }
}

static RECT getPrimaryWorkArea() {
    RECT wa{0, 0, GetSystemMetrics(SM_CXSCREEN), GetSystemMetrics(SM_CYSCREEN)};
    if (!SystemParametersInfoW(SPI_GETWORKAREA, 0, &wa, 0) ||
        wa.right <= wa.left || wa.bottom <= wa.top) {
        wa = RECT{0, 0, GetSystemMetrics(SM_CXSCREEN), GetSystemMetrics(SM_CYSCREEN)};
    }
    return wa;
}

static void computeFitWindowRect(int fw, int fh, int& x, int& y, int& w, int& h, int cascadeIdx) {
    RECT wa = getPrimaryWorkArea();
    int ww = wa.right - wa.left;
    int wh = wa.bottom - wa.top;
    if (ww < 320) ww = 320;
    if (wh < 320) wh = 320;
    if (fw <= 0) fw = g.devW > 0 ? g.devW : 1080;
    if (fh <= 0) fh = g.devH > 0 ? g.devH : 2400;
    double maxW = (double)ww * 0.98;
    double maxH = (double)wh * 0.96;
    double scale = std::min(maxW / (double)fw, maxH / (double)fh);
    if (scale <= 0.0) scale = 1.0;
    int cw = std::max(320, (int)((double)fw * scale + 0.5));
    int ch = std::max(320, (int)((double)fh * scale + 0.5));
    RECT wr{0, 0, cw, ch};
    AdjustWindowRectEx(&wr, WS_OVERLAPPEDWINDOW, FALSE, 0);
    int ow = wr.right - wr.left;
    int oh = wr.bottom - wr.top;
    if (ow > ww) ow = ww;
    if (oh > wh) oh = wh;
    int px = wa.left + (ww - ow) / 2;
    int py = wa.top + (wh - oh) / 2;
    if (cascadeIdx > 0) {
        int off = 26 * (cascadeIdx % 6);
        px += off;
        py += off;
    }
    if (px < wa.left) px = wa.left;
    if (py < wa.top) py = wa.top;
    if (px + ow > wa.right) px = std::max(wa.left, wa.right - ow);
    if (py + oh > wa.bottom) py = std::max(wa.top, wa.bottom - oh);
    x = px;
    y = py;
    w = ow;
    h = oh;
}

static void syncState() {
    // Move pending frame into task state under lock.
    static int syncCount = 0;
    if (++syncCount % 50 == 0) logf("[ui] sync tick %d tasks=%zu", syncCount, g.tasks.size());
    std::vector<int> toInvalidate;
    std::vector<std::pair<std::wstring, std::wstring>> newBalloons;
    bool setClip = false;
    std::string clipText;
    int dispTask = -1, dispW = 0, dispH = 0, dispDens = 0;
    bool wantDisplay = false;
    {
        std::lock_guard<std::recursive_mutex> lk(g.mu);
        if (g.pendingValid) {
            auto it = g.tasks.find(g.pending.taskId);
            if (it != g.tasks.end()) {
                it->second.frame = std::move(g.pending.frame);
                it->second.frame.dirty = true;
                it->second.hasFrame = true;
                FrameData& f = it->second.frame;
                if (f.w > 0 && f.h > 0) {
                    g.devW = f.w;
                    g.devH = f.h;
                }
                if (it->second.hwnd && !it->second.autoSized && f.w > 0 && f.h > 0) {
                    int nx = 0, ny = 0, nw = 0, nh = 0;
                    computeFitWindowRect(f.w, f.h, nx, ny, nw, nh, it->second.cascade);
                    SetWindowPos(it->second.hwnd, nullptr, nx, ny, nw, nh,
                                 SWP_NOZORDER | SWP_NOACTIVATE);
                    it->second.autoSized = true;
                    logf("[ui] fit window task=%d -> %d,%d %dx%d frame=%dx%d",
                         it->second.id, nx, ny, nw, nh, f.w, f.h);
                } else if (it->second.hwnd && f.w > 0 && f.h > 0 &&
                           it->second.lastRect.right > 0 &&
                           (it->second.frame.w != g.devW || it->second.frame.h != g.devH)) {
                    // keep existing size; clientToDevice uses frame dimensions
                }
                toInvalidate.push_back(it->first);
            }
            g.pendingValid = false;
        }
        if (!g.pendingBalloons.empty()) newBalloons.swap(g.pendingBalloons);
        if (g.hasPendingClipboard) {
            setClip = true;
            clipText = std::move(g.pendingClipboard);
            g.hasPendingClipboard = false;
            g.pendingClipboard.clear();
        }
        // Create/destroy/update windows.
        std::vector<int> removals;
        for (auto& kv : g.tasks) {
            TaskState& t = kv.second;
            if (!t.hwnd) {
                if (!t.visible) continue;
                if (t.pkg.empty() && t.label.empty()) continue;
                auto sup = g.suppressedUntil.find(t.id);
                if (sup != g.suppressedUntil.end()) {
                    if (GetTickCount64() < sup->second) continue;
                    g.suppressedUntil.erase(sup);
                }
                int fw = (t.hasFrame && t.frame.w > 0) ? t.frame.w : g.devW;
                int fh = (t.hasFrame && t.frame.h > 0) ? t.frame.h : g.devH;
                int x = 0, y = 0, w = 0, h = 0;
                t.cascade = g.cascadeIndex % 6;
                computeFitWindowRect(fw, fh, x, y, w, h, t.cascade);
                t.autoSized = (t.hasFrame && t.frame.w > 0);
                g.cascadeIndex++;
                std::wstring title = widen(t.label.empty() ? t.pkg : t.label);
                t.hwnd = CreateWindowExW(0, kWindowClass, title.c_str(),
                                         WS_OVERLAPPEDWINDOW,
                                         x, y, w, h, nullptr, nullptr,
                                         GetModuleHandleW(nullptr), (LPVOID)(intptr_t)t.id);
                logf("[ui] CreateWindowEx -> %p", (void*)t.hwnd);
                if (!t.hwnd) continue;
                BOOL dark = TRUE;
                DwmSetWindowAttribute(t.hwnd, 20, &dark, sizeof(dark));
                createSwapchain(t);
                updateTitle(t);
                logf("[ui] showing window task=%d", t.id);
                ShowWindow(t.hwnd, SW_SHOW);
                UpdateWindow(t.hwnd);
                SetForegroundWindow(t.hwnd);
                logf("[ui] window shown task=%d", t.id);
                g.vncNeedFrame.store(true);
            } else if (t.titleDirty) {
                updateTitle(t);
            }
        }
        for (auto& kv : g.tasks) {
            TaskState& t = kv.second;
            if (t.hwnd && t.hasFrame && t.frame.dirty) {
                { static int upN = 0; if ((++upN % 120) == 1) logf("[ui] upload task=%d %dx%d (#%d)", t.id, t.frame.w, t.frame.h, upN); }
                uploadFrame(t);
                toInvalidate.push_back(t.id);
            }
        }
        // Bring the focused task window to top when active task changes.
        static int lastActive = -1;
        if (g.activeTask > 0 && g.activeTask != lastActive) {
            auto it = g.tasks.find(g.activeTask);
            if (it != g.tasks.end() && it->second.hwnd) {
                SetWindowPos(it->second.hwnd, HWND_TOP, 0, 0, 0, 0,
                             SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE);
            }
            lastActive = g.activeTask;
            g.vncNeedFrame.store(true);
            g.resizeDirtyTick = GetTickCount64();
            g.resizeTaskId = g.activeTask;
        }
        // Logical display follows the foreground Android window's client size
        // freely (no 16:9 lock).  UI density stays fixed at the physical skin
        // dpi so Android UI remains at 100% scale; larger windows reveal more
        // logical space instead of scaling the UI.
        ULONGLONG nowTick = GetTickCount64();
        if (g.resizeDirtyTick && nowTick - g.resizeDirtyTick >= 450 &&
            g.skinW > 0 && g.skinH > 0) {
            int task = -1;
            if (g.resizeTaskId > 0) {
                auto it = g.tasks.find(g.resizeTaskId);
                if (it != g.tasks.end() && it->second.hwnd && it->second.hasFrame)
                    task = g.resizeTaskId;
            }
            HWND fg = GetForegroundWindow();
            if (task < 0 && fg) {
                int id = (int)(intptr_t)GetWindowLongPtrW(fg, GWLP_USERDATA);
                auto it = g.tasks.find(id);
                if (id > 0 && it != g.tasks.end() && it->second.hwnd == fg && it->second.hasFrame)
                    task = id;
            }
            if (task < 0 && g.activeTask > 0) {
                auto it = g.tasks.find(g.activeTask);
                if (it != g.tasks.end() && it->second.hwnd && it->second.hasFrame)
                    task = g.activeTask;
            }
            if (task < 0) {
                for (auto& kv : g.tasks) {
                    if (kv.second.hwnd && kv.second.focused) {
                        task = kv.first;
                        break;
                    }
                }
            }
            if (task > 0) {
                auto it = g.tasks.find(task);
                if (it != g.tasks.end() && it->second.hwnd && it->second.hasFrame) {
                    RECT rc{};
                    if (GetClientRect(it->second.hwnd, &rc)) {
                        int cw = rc.right - rc.left;
                        int ch = rc.bottom - rc.top;
                        if (cw >= 320 && ch >= 240) {
                            int tw = cw;
                            if (tw > 2560) tw = 2560;
                            if (tw < 320) tw = 320;
                            tw &= ~1;
                            int th = ch;
                            if (th > 1600) th = 1600;
                            if (th < 240) th = 240;
                            th &= ~1;
                            int dens = g.skinDpi > 0 ? g.skinDpi : 320;
                            if (dens < 120) dens = 120;
                            if (dens > 720) dens = 720;
                            if (tw != g.lastDispW || th != g.lastDispH ||
                                dens != g.lastDispDens) {
                                wantDisplay = true;
                                dispTask = task;
                                dispW = tw;
                                dispH = th;
                                dispDens = dens;
                            }
                        }
                    }
                }
            }
        }
    }
    if (wantDisplay) {
        if (sendDisplay(dispW, dispH, dispDens)) {
            std::lock_guard<std::recursive_mutex> lk(g.mu);
            g.lastDispTask = dispTask;
            g.lastDispW = dispW;
            g.lastDispH = dispH;
            g.lastDispDens = dispDens;
            logf("[display] sync task=%d -> %dx%d dpi=%d", dispTask, dispW, dispH, dispDens);
        }
    }
    if (setClip && !clipText.empty() && getClipboardText() != clipText) {
        setClipboardText(clipText);
    }
    for (auto& b : newBalloons) {
        trayBalloon(b.first, b.second);
    }
    for (int id : toInvalidate) {
        std::lock_guard<std::recursive_mutex> lk(g.mu);
        auto it = g.tasks.find(id);
        if (it != g.tasks.end() && it->second.hwnd) {
            InvalidateRect(it->second.hwnd, nullptr, FALSE);
        }
    }
}

static int runHost(int port, const std::string& instanceName, int devW, int devH,
                   int dpi, int vncPort) {
    wchar_t logPath[1024];
    DWORD logLen = GetEnvironmentVariableW(L"TREBLE_HOST_LOG", logPath, 1024);
    if (logLen > 0 && logLen < 1024) {
        glog = _wfopen(logPath, L"w");
    }
    SetUnhandledExceptionFilter(crashFilter);
    logf("[init] runHost port=%d", port);
    g.port = port;
    g.vncPort = vncPort;
    logf("[init] vncPort=%d", vncPort);
    g.devW = devW > 0 ? devW : 1280;
    g.devH = devH > 0 ? devH : 720;
    g.skinW = g.devW;
    g.skinH = g.devH;
    g.skinDpi = dpi > 0 ? dpi : 320;
    g.logicalW.store(g.skinW);
    g.logicalH.store(g.skinH);
    g.resizeDirtyTick = GetTickCount64();
    logf("[init] skin=%dx%d dpi=%d", g.skinW, g.skinH, g.skinDpi);
    g.instanceTitle = widen(instanceName);
    std::wstring mutexName = L"Local\\WSATrebleHost_" + g.instanceTitle;
    HANDLE singleInst = CreateMutexW(nullptr, TRUE, mutexName.c_str());
    if (singleInst && GetLastError() == ERROR_ALREADY_EXISTS) {
        if (glog) logf("[init] another host instance is already running");
        return 0;
    }

    WSADATA wsa{};
    WSAStartup(MAKEWORD(2, 2), &wsa);

    HINSTANCE hi = GetModuleHandleW(nullptr);
    WNDCLASSEXW wc{};
    wc.cbSize = sizeof(wc);
    wc.style = CS_HREDRAW | CS_VREDRAW;
    wc.lpfnWndProc = appWndProc;
    wc.hInstance = hi;
    wc.hCursor = LoadCursorW(nullptr, IDC_ARROW);
    wc.hbrBackground = nullptr;
    wc.lpszClassName = kWindowClass;
    wc.hIcon = (HICON)LoadImageW(hi, MAKEINTRESOURCEW(101), IMAGE_ICON, 0, 0, LR_DEFAULTSIZE);
    if (!wc.hIcon) wc.hIcon = LoadIconW(nullptr, IDI_APPLICATION);
    wc.hIconSm = wc.hIcon;
    RegisterClassExW(&wc);

    WNDCLASSEXW cc{};
    cc.cbSize = sizeof(cc);
    cc.lpfnWndProc = controllerWndProc;
    cc.hInstance = hi;
    cc.lpszClassName = kControllerClass;
    RegisterClassExW(&cc);

    g.controller = CreateWindowExW(WS_EX_TOOLWINDOW, kControllerClass, L"", WS_POPUP,
                                   0, 0, 64, 64, nullptr, nullptr, hi, nullptr);
    if (!initD3D()) {
        MessageBoxW(nullptr, L"无法初始化 Direct3D 11。", L"WSATreble", MB_ICONERROR);
        return 2;
    }
    addTrayIcon();

    std::thread net(networkThread);
    std::thread shm(shmThread);
    std::thread vnc;
    if (vncPort > 0) vnc = std::thread(vncThread);
    SetTimer(g.controller, TIMER_SYNC, 16, nullptr);
    logf("[init] entering loop");
    MSG msg;
    while (GetMessageW(&msg, nullptr, 0, 0) > 0) {
        if (msg.message == WM_TIMER && msg.hwnd == g.controller && msg.wParam == TIMER_SYNC) {
            syncState();
            continue;
        }
        if (msg.message == WM_QUIT) break;
        TranslateMessage(&msg);
        DispatchMessageW(&msg);
    }
    g.running = false;
    removeTrayIcon();
    KillTimer(g.controller, TIMER_SYNC);
    {
        std::lock_guard<std::recursive_mutex> lk(g.sendMu);
        if (g.sock != INVALID_SOCKET) {
            shutdown(g.sock, SD_BOTH);
            closesocket(g.sock);
            g.sock = INVALID_SOCKET;
        }
    }
    if (net.joinable()) net.join();
    if (vnc.joinable()) vnc.join();
    if (shm.joinable()) shm.join();
    return 0;
}

static int wmainImpl(int argc, wchar_t** argv);
int WINAPI wWinMain(HINSTANCE, HINSTANCE, PWSTR, int) {
    int argc = 0;
    LPWSTR* argv = CommandLineToArgvW(GetCommandLineW(), &argc);
    int rc = wmainImpl(argc, argv);
    if (glog) { logf("[exit] rc=%d", rc); fclose(glog); }
    if (argv) LocalFree(argv);
    return rc;
}

static int wmainImpl(int argc, wchar_t** argv) {
    SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2);
    int port = 5600;
    int w = 1920, h = 1016, dpi = 320;
    int vncPort = 0;
    std::string name;
    for (int i = 1; i < argc; ++i) {
        std::wstring a = argv[i];
        if (a == L"--port" && i + 1 < argc) port = _wtoi(argv[++i]);
        else if (a == L"--width" && i + 1 < argc) w = _wtoi(argv[++i]);
        else if (a == L"--height" && i + 1 < argc) h = _wtoi(argv[++i]);
        else if (a == L"--dpi" && i + 1 < argc) dpi = _wtoi(argv[++i]);
        else if (a == L"--vnc-port" && i + 1 < argc) vncPort = _wtoi(argv[++i]);
        else if (a == L"--title" && i + 1 < argc) name = narrow(argv[++i]);
    }
    return runHost(port, name, w, h, dpi, vncPort);
}

