#include "channel_page.h"
#include "ts_mf_decoder.h"

#include <winhttp.h>
#include <algorithm>
#include <cstdlib>
#include <cstring>

#pragma comment(lib, "winhttp.lib")
#pragma comment(lib, "user32.lib")
#pragma comment(lib, "gdi32.lib")
#pragma comment(lib, "advapi32.lib")
#pragma comment(lib, "ole32.lib")

extern std::atomic<long> g_dll_refs;
extern HINSTANCE g_hinst;

namespace {

constexpr wchar_t kRegPath[] = L"Software\\GTMediaHDTVMate";
constexpr wchar_t kPageClass[] = L"GtMediaDShowChannelPageWnd";

constexpr int IDC_LIST_CHANNELS = 1001;
constexpr int IDC_EDIT_CHANNEL = 1002;
constexpr int IDC_EDIT_URL = 1003;
constexpr int IDC_BTN_REFRESH = 1004;
constexpr int IDC_BTN_TUNE = 1005;
constexpr int IDC_LBL_STATUS = 1006;
constexpr int IDC_EDIT_LANG = 1007;
constexpr int IDC_CHK_CAPTIONS = 1008;
constexpr int IDC_CHK_CC2 = 1009;
constexpr int IDC_CHK_CENTER = 1010;

std::wstring Utf8ToWide(const std::string& s) {
    if (s.empty()) return L"";
    int n = MultiByteToWideChar(CP_UTF8, 0, s.c_str(), static_cast<int>(s.size()), nullptr, 0);
    if (n <= 0) return L"";
    std::wstring out(n, L'\0');
    MultiByteToWideChar(CP_UTF8, 0, s.c_str(), static_cast<int>(s.size()), out.data(), n);
    return out;
}

bool HttpGetUtf8(const std::wstring& base_url, const std::wstring& path, std::string& out_body) {
    out_body.clear();
    URL_COMPONENTSW uc = {};
    uc.dwStructSize = sizeof(uc);
    wchar_t host[256] = {};
    wchar_t prefix[256] = {};
    uc.lpszHostName = host;
    uc.dwHostNameLength = 255;
    uc.lpszUrlPath = prefix;
    uc.dwUrlPathLength = 255;
    if (!WinHttpCrackUrl(base_url.c_str(), static_cast<DWORD>(base_url.size()), 0, &uc)) return false;

    std::wstring full_path = prefix;
    while (!full_path.empty() && full_path.back() == L'/') full_path.pop_back();
    full_path += path;

    HINTERNET sess = WinHttpOpen(L"GTMediaChannelPicker/1.0", WINHTTP_ACCESS_TYPE_NO_PROXY, nullptr, nullptr, 0);
    if (!sess) return false;
    WinHttpSetTimeouts(sess, 1000, 1000, 1500, 2000);
    HINTERNET conn = WinHttpConnect(sess, host, uc.nPort, 0);
    if (!conn) { WinHttpCloseHandle(sess); return false; }
    HINTERNET req = WinHttpOpenRequest(conn, L"GET", full_path.c_str(), nullptr, WINHTTP_NO_REFERER,
                                       WINHTTP_DEFAULT_ACCEPT_TYPES, 0);
    bool ok = false;
    if (req) {
        if (WinHttpSendRequest(req, WINHTTP_NO_ADDITIONAL_HEADERS, 0, nullptr, 0, 0, 0) &&
            WinHttpReceiveResponse(req, nullptr)) {
            DWORD status = 0, cb = sizeof(status);
            WinHttpQueryHeaders(req, WINHTTP_QUERY_STATUS_CODE | WINHTTP_QUERY_FLAG_NUMBER, nullptr, &status, &cb, nullptr);
            if (status == 200) {
                char buf[4096];
                DWORD got = 0;
                while (out_body.size() < 512 * 1024 && WinHttpReadData(req, buf, sizeof(buf), &got) && got > 0) {
                    out_body.append(buf, got);
                }
                ok = true;
            }
        }
        WinHttpCloseHandle(req);
    }
    WinHttpCloseHandle(conn);
    WinHttpCloseHandle(sess);
    return ok;
}

// Minimal JSON string field extraction inside an object slice
std::string JsonGetString(const std::string& obj, const char* key) {
    std::string needle = std::string("\"") + key + "\"";
    size_t pos = obj.find(needle);
    if (pos == std::string::npos) return "";
    pos = obj.find(':', pos + needle.size());
    if (pos == std::string::npos) return "";
    pos = obj.find_first_not_of(" \t\r\n", pos + 1);
    if (pos == std::string::npos || obj[pos] != '"') return "";
    ++pos;
    std::string out;
    while (pos < obj.size()) {
        char c = obj[pos++];
        if (c == '\\' && pos < obj.size()) {
            char next = obj[pos++];
            if (next == '"' || next == '\\' || next == '/') out.push_back(next);
            else if (next == 'n') out.push_back(' ');
            else out.push_back(next);
        } else if (c == '"') {
            break;
        } else {
            out.push_back(c);
        }
    }
    return out;
}

std::string JsonGetToken(const std::string& obj, const char* key) {
    std::string needle = std::string("\"") + key + "\"";
    size_t pos = obj.find(needle);
    if (pos == std::string::npos) return "";
    pos = obj.find(':', pos + needle.size());
    if (pos == std::string::npos) return "";
    pos = obj.find_first_not_of(" \t\r\n", pos + 1);
    if (pos == std::string::npos) return "";
    size_t end = obj.find_first_of(",}\r\n ", pos);
    return obj.substr(pos, end == std::string::npos ? std::string::npos : end - pos);
}

std::wstring Trim(const std::wstring& s) {
    size_t a = s.find_first_not_of(L" \t\r\n");
    if (a == std::wstring::npos) return L"";
    size_t b = s.find_last_not_of(L" \t\r\n");
    return s.substr(a, b - a + 1);
}

std::wstring GetWndText(HWND hw) {
    if (!hw) return L"";
    int n = GetWindowTextLengthW(hw);
    if (n <= 0) return L"";
    std::wstring out(n + 1, L'\0');
    GetWindowTextW(hw, out.data(), n + 1);
    out.resize(n);
    return Trim(out);
}

void CopyOleStr(LPOLESTR* dst, const wchar_t* src) {
    if (!dst) return;
    size_t cb = (wcslen(src) + 1) * sizeof(wchar_t);
    *dst = static_cast<LPOLESTR>(CoTaskMemAlloc(cb));
    if (*dst) memcpy(*dst, src, cb);
}

bool g_wnd_registered = false;

} // namespace

bool WriteCaptureSettings(const std::wstring& base_url, const std::wstring& channel) {
    HKEY hk = nullptr;
    LONG rc = RegCreateKeyExW(HKEY_CURRENT_USER, kRegPath, 0, nullptr, REG_OPTION_NON_VOLATILE, KEY_WRITE, nullptr, &hk, nullptr);
    if (rc != ERROR_SUCCESS) return false;
    std::wstring clean_url = Trim(base_url);
    std::wstring clean_ch = Trim(channel);
    if (!clean_url.empty()) {
        RegSetValueExW(hk, L"BaseUrl", 0, REG_SZ,
                       reinterpret_cast<const BYTE*>(clean_url.c_str()),
                       static_cast<DWORD>((clean_url.size() + 1) * sizeof(wchar_t)));
    }
    if (!clean_ch.empty()) {
        RegSetValueExW(hk, L"Channel", 0, REG_SZ,
                       reinterpret_cast<const BYTE*>(clean_ch.c_str()),
                       static_cast<DWORD>((clean_ch.size() + 1) * sizeof(wchar_t)));
    }
    RegCloseKey(hk);
    return true;
}

std::vector<LineupItem> FetchLineupFromDaemon(const std::wstring& base_url, std::wstring& out_status) {
    std::vector<LineupItem> items;
    std::string body;
    if (!HttpGetUtf8(base_url, L"/lineup.json", body)) {
        out_status = L"Daemon unreachable at " + base_url + L" (start start_daemon.ps1 first)";
        return items;
    }

    size_t pos = 0;
    while (pos < body.size()) {
        size_t o1 = body.find('{', pos);
        if (o1 == std::string::npos) break;
        size_t o2 = body.find('}', o1 + 1);
        if (o2 == std::string::npos) break;
        std::string obj = body.substr(o1, o2 - o1 + 1);
        pos = o2 + 1;

        std::string gnum = JsonGetString(obj, "GuideNumber");
        if (gnum.empty()) continue;
        LineupItem it;
        it.guide_number = Utf8ToWide(gnum);
        it.guide_name = Utf8ToWide(JsonGetString(obj, "GuideName"));
        it.url = Utf8ToWide(JsonGetString(obj, "URL"));
        // Heuristic: ATSC 3.0 entries have 3-part guide numbers (10.1.3) or ATSC3/lighthouse tags in URL/name
        size_t dots = std::count(it.guide_number.begin(), it.guide_number.end(), L'.');
        std::wstring upper_name = it.guide_name;
        for (auto& ch : upper_name) ch = towupper(ch);
        it.is_atsc3 = (dots >= 2) || (upper_name.find(L"ATSC 3") != std::wstring::npos);
        items.push_back(std::move(it));
    }

    std::string st_body;
    if (HttpGetUtf8(base_url, L"/status.json", st_body)) {
        std::string locked = JsonGetToken(st_body, "locked");
        std::string snr = JsonGetToken(st_body, "snr_db");
        std::string rssi = JsonGetToken(st_body, "rssi_dbm");
        std::string active = JsonGetString(st_body, "active_label");
        if (locked == "true") {
            out_status = L"Connected (" + std::to_wstring(items.size()) + L" ch) | Locked " +
                         Utf8ToWide(active) + L" | SNR " + Utf8ToWide(snr) + L" dB | " +
                         Utf8ToWide(rssi) + L" dBm";
        } else {
            out_status = L"Connected (" + std::to_wstring(items.size()) + L" ch) | Idle / Ready";
        }
    } else {
        out_status = L"Loaded " + std::to_wstring(items.size()) + L" channels";
    }
    return items;
}

GtMediaPropertyPage::GtMediaPropertyPage() {
    g_dll_refs.fetch_add(1);
}

GtMediaPropertyPage::~GtMediaPropertyPage() {
    Deactivate();
    if (site_) { site_->Release(); site_ = nullptr; }
    g_dll_refs.fetch_sub(1);
}

STDMETHODIMP GtMediaPropertyPage::QueryInterface(REFIID riid, void** ppv) {
    if (!ppv) return E_POINTER;
    if (riid == IID_IUnknown || riid == IID_IPropertyPage) {
        *ppv = static_cast<IPropertyPage*>(this);
        AddRef();
        return S_OK;
    }
    *ppv = nullptr;
    return E_NOINTERFACE;
}

STDMETHODIMP_(ULONG) GtMediaPropertyPage::AddRef() { return refs_.fetch_add(1) + 1; }
STDMETHODIMP_(ULONG) GtMediaPropertyPage::Release() {
    ULONG r = refs_.fetch_sub(1) - 1;
    if (r == 0) delete this;
    return r;
}

STDMETHODIMP GtMediaPropertyPage::SetPageSite(IPropertyPageSite* pPageSite) {
    if (site_) site_->Release();
    site_ = pPageSite;
    if (site_) site_->AddRef();
    return S_OK;
}

STDMETHODIMP GtMediaPropertyPage::GetPageInfo(PROPPAGEINFO* pPageInfo) {
    if (!pPageInfo) return E_POINTER;
    ZeroMemory(pPageInfo, sizeof(*pPageInfo));
    pPageInfo->cb = sizeof(*pPageInfo);
    CopyOleStr(&pPageInfo->pszTitle, L"GTMEDIA Channel");
    pPageInfo->size.cx = 400;
    pPageInfo->size.cy = 376;
    CopyOleStr(&pPageInfo->pszDocString, L"Select live ATSC TV channel");
    return S_OK;
}

STDMETHODIMP GtMediaPropertyPage::SetObjects(ULONG, IUnknown**) { return S_OK; }
STDMETHODIMP GtMediaPropertyPage::Help(LPCOLESTR) { return E_NOTIMPL; }
STDMETHODIMP GtMediaPropertyPage::TranslateAccelerator(MSG*) { return S_FALSE; }

void GtMediaPropertyPage::RegisterPageWindowClass() {
    if (g_wnd_registered) return;
    WNDCLASSEXW wc = {};
    wc.cbSize = sizeof(wc);
    wc.lpfnWndProc = WindowProc;
    wc.hInstance = g_hinst;
    wc.hbrBackground = reinterpret_cast<HBRUSH>(COLOR_BTNFACE + 1);
    wc.hCursor = LoadCursorW(nullptr, IDC_ARROW);
    wc.lpszClassName = kPageClass;
    RegisterClassExW(&wc);
    g_wnd_registered = true;
}

LRESULT CALLBACK GtMediaPropertyPage::WindowProc(HWND hwnd, UINT msg, WPARAM wp, LPARAM lp) {
    auto* self = reinterpret_cast<GtMediaPropertyPage*>(GetWindowLongPtrW(hwnd, GWLP_USERDATA));
    if (msg == WM_NCCREATE) {
        auto* cs = reinterpret_cast<CREATESTRUCTW*>(lp);
        self = reinterpret_cast<GtMediaPropertyPage*>(cs->lpCreateParams);
        SetWindowLongPtrW(hwnd, GWLP_USERDATA, reinterpret_cast<LONG_PTR>(self));
        return DefWindowProcW(hwnd, msg, wp, lp);
    }
    if (!self) return DefWindowProcW(hwnd, msg, wp, lp);

    if (msg == WM_COMMAND) {
        int id = LOWORD(wp);
        int code = HIWORD(wp);
        if (id == IDC_LIST_CHANNELS) {
            if (code == LBN_SELCHANGE && !self->populating_) {
                self->OnSelectionChanged();
            } else if (code == LBN_DBLCLK) {
                self->OnSelectionChanged();
                self->ApplyCurrent(true);
            }
        } else if (id == IDC_EDIT_CHANNEL && code == EN_CHANGE && !self->populating_) {
            self->SetDirty(true);
        } else if (id == IDC_EDIT_URL && code == EN_CHANGE && !self->populating_) {
            self->SetDirty(true);
        } else if (id == IDC_EDIT_LANG && code == EN_CHANGE && !self->populating_) {
            self->SetDirty(true);
        } else if ((id == IDC_CHK_CAPTIONS || id == IDC_CHK_CC2 || id == IDC_CHK_CENTER) &&
                   code == BN_CLICKED && !self->populating_) {
            self->SetDirty(true);
        } else if (id == IDC_BTN_REFRESH && code == BN_CLICKED) {
            self->PopulateFromDaemon();
        } else if (id == IDC_BTN_TUNE && code == BN_CLICKED) {
            self->ApplyCurrent(true);
        }
        return 0;
    }
    return DefWindowProcW(hwnd, msg, wp, lp);
}

STDMETHODIMP GtMediaPropertyPage::Activate(HWND hWndParent, LPCRECT pRect, BOOL) {
    if (!pRect) return E_POINTER;
    RegisterPageWindowClass();
    int w = pRect->right - pRect->left;
    int h = pRect->bottom - pRect->top;
    if (w < 360) w = 400;
    if (h < 330) h = 376;

    hwnd_ = CreateWindowExW(
        0, kPageClass, L"GTMEDIA Channel Picker",
        WS_CHILD | WS_CLIPCHILDREN,
        pRect->left, pRect->top, w, h,
        hWndParent, nullptr, g_hinst, this);
    if (!hwnd_) return E_FAIL;

    CreateControls(hwnd_);
    PopulateFromDaemon();
    SetDirty(false);
    return S_OK;
}

void GtMediaPropertyPage::CreateControls(HWND parent) {
    populating_ = true;
    font_ = CreateFontW(-13, 0, 0, 0, FW_NORMAL, FALSE, FALSE, FALSE,
                        DEFAULT_CHARSET, OUT_DEFAULT_PRECIS, CLIP_DEFAULT_PRECIS,
                        CLEARTYPE_QUALITY, DEFAULT_PITCH | FF_SWISS, L"Segoe UI");
    font_bold_ = CreateFontW(-13, 0, 0, 0, FW_SEMIBOLD, FALSE, FALSE, FALSE,
                             DEFAULT_CHARSET, OUT_DEFAULT_PRECIS, CLIP_DEFAULT_PRECIS,
                             CLEARTYPE_QUALITY, DEFAULT_PITCH | FF_SWISS, L"Segoe UI");

    auto add_ctrl = [&](const wchar_t* cls, const wchar_t* txt, DWORD style, DWORD ex,
                        int x, int y, int w, int h, int id, bool bold = false) -> HWND {
        HWND c = CreateWindowExW(ex, cls, txt, WS_CHILD | WS_VISIBLE | style,
                                 x, y, w, h, parent, reinterpret_cast<HMENU>(static_cast<INT_PTR>(id)), g_hinst, nullptr);
        if (c) SendMessageW(c, WM_SETFONT, reinterpret_cast<WPARAM>(bold ? font_bold_ : font_), TRUE);
        return c;
    };

    CaptureSettings cfg = ReadCaptureSettings();

    add_ctrl(L"STATIC", L"Channels (double-click to tune immediately):", 0, 0, 12, 10, 300, 18, 0, true);
    btn_refresh_ = add_ctrl(L"BUTTON", L"Refresh", BS_PUSHBUTTON, 0, 314, 7, 74, 24, IDC_BTN_REFRESH);

    list_ = add_ctrl(L"LISTBOX", L"", LBS_NOTIFY | LBS_NOINTEGRALHEIGHT | WS_VSCROLL | WS_TABSTOP,
                     WS_EX_CLIENTEDGE, 12, 34, 376, 198, IDC_LIST_CHANNELS);

    add_ctrl(L"STATIC", L"Channel:", 0, 0, 12, 244, 62, 20, 0);
    edit_channel_ = add_ctrl(L"EDIT", cfg.channel.c_str(), ES_AUTOHSCROLL | WS_TABSTOP,
                             WS_EX_CLIENTEDGE, 78, 241, 90, 23, IDC_EDIT_CHANNEL);
    btn_tune_ = add_ctrl(L"BUTTON", L"Tune Now", BS_DEFPUSHBUTTON | WS_TABSTOP, 0, 178, 240, 100, 25, IDC_BTN_TUNE, true);

    add_ctrl(L"STATIC", L"Daemon URL:", 0, 0, 12, 276, 78, 20, 0);
    edit_url_ = add_ctrl(L"EDIT", cfg.base_url.c_str(), ES_AUTOHSCROLL | WS_TABSTOP,
                         WS_EX_CLIENTEDGE, 94, 273, 294, 23, IDC_EDIT_URL);

    add_ctrl(L"STATIC", L"Audio Lang:", 0, 0, 12, 308, 72, 20, 0);
    edit_lang_ = add_ctrl(L"EDIT", cfg.audio_lang.c_str(), ES_AUTOHSCROLL | WS_TABSTOP,
                          WS_EX_CLIENTEDGE, 88, 305, 62, 23, IDC_EDIT_LANG);
    chk_captions_ = add_ctrl(L"BUTTON", L"CC", BS_AUTOCHECKBOX | WS_TABSTOP,
                             0, 162, 306, 46, 22, IDC_CHK_CAPTIONS);
    SendMessageW(chk_captions_, BM_SETCHECK, cfg.captions ? BST_CHECKED : BST_UNCHECKED, 0);
    chk_cc2_ = add_ctrl(L"BUTTON", L"CC2", BS_AUTOCHECKBOX | WS_TABSTOP,
                        0, 214, 306, 52, 22, IDC_CHK_CC2);
    SendMessageW(chk_cc2_, BM_SETCHECK, (cfg.caption_channel == 2) ? BST_CHECKED : BST_UNCHECKED, 0);
    chk_center_ = add_ctrl(L"BUTTON", L"Center CC", BS_AUTOCHECKBOX | WS_TABSTOP,
                           0, 272, 306, 114, 22, IDC_CHK_CENTER);
    SendMessageW(chk_center_, BM_SETCHECK, cfg.center_captions ? BST_CHECKED : BST_UNCHECKED, 0);

    lbl_status_ = add_ctrl(L"STATIC", L"Loading lineup...", SS_LEFT | SS_NOPREFIX, 0, 12, 338, 376, 28, IDC_LBL_STATUS);
    populating_ = false;
}

void GtMediaPropertyPage::PopulateFromDaemon() {
    if (!list_) return;
    populating_ = true;
    std::wstring base_url = EnteredBaseUrl();
    if (base_url.empty()) base_url = ReadCaptureSettings().base_url;
    std::wstring current = SelectedChannel();
    if (current.empty()) current = ReadCaptureSettings().channel;

    std::wstring status;
    EnsureDaemonRunning(base_url, 6000);
    items_ = FetchLineupFromDaemon(base_url, status);

    SendMessageW(list_, LB_RESETCONTENT, 0, 0);
    int select_idx = -1;
    for (size_t i = 0; i < items_.size(); ++i) {
        const auto& it = items_[i];
        std::wstring label = it.guide_number + L"   " + it.guide_name;
        if (it.is_atsc3) label += L"  [ATSC 3.0]";
        int idx = static_cast<int>(SendMessageW(list_, LB_ADDSTRING, 0, reinterpret_cast<LPARAM>(label.c_str())));
        if (it.guide_number == current) select_idx = idx;
    }
    if (select_idx >= 0) {
        SendMessageW(list_, LB_SETCURSEL, select_idx, 0);
        SendMessageW(list_, LB_SETTOPINDEX, select_idx > 3 ? select_idx - 3 : 0, 0);
    }
    SetWindowTextW(lbl_status_, status.c_str());
    populating_ = false;
}

void GtMediaPropertyPage::OnSelectionChanged() {
    int sel = static_cast<int>(SendMessageW(list_, LB_GETCURSEL, 0, 0));
    if (sel < 0 || static_cast<size_t>(sel) >= items_.size()) return;
    populating_ = true;
    SetWindowTextW(edit_channel_, items_[sel].guide_number.c_str());
    populating_ = false;
    SetDirty(true);
}

void GtMediaPropertyPage::SetDirty(bool dirty) {
    dirty_ = dirty;
    if (site_) {
        site_->OnStatusChange(dirty ? (PROPPAGESTATUS_DIRTY | PROPPAGESTATUS_VALIDATE) : 0);
    }
}

std::wstring GtMediaPropertyPage::SelectedChannel() const {
    return GetWndText(edit_channel_);
}

std::wstring GtMediaPropertyPage::EnteredBaseUrl() const {
    return GetWndText(edit_url_);
}

void GtMediaPropertyPage::ApplyCurrent(bool show_toast) {
    std::wstring ch = SelectedChannel();
    std::wstring url = EnteredBaseUrl();
    if (url.empty()) url = L"http://127.0.0.1:5004";
    if (ch.empty()) return;

    if (WriteCaptureSettings(url, ch)) {
        HKEY hk = nullptr;
        if (RegCreateKeyExW(HKEY_CURRENT_USER, kRegPath, 0, nullptr, REG_OPTION_NON_VOLATILE, KEY_WRITE, nullptr, &hk, nullptr) == ERROR_SUCCESS) {
            std::wstring lang = GetWndText(edit_lang_);
            RegSetValueExW(hk, L"AudioLang", 0, REG_SZ,
                           reinterpret_cast<const BYTE*>(lang.c_str()),
                           static_cast<DWORD>((lang.size() + 1) * sizeof(wchar_t)));
            DWORD cc = (chk_captions_ && SendMessageW(chk_captions_, BM_GETCHECK, 0, 0) == BST_CHECKED) ? 1 : 0;
            RegSetValueExW(hk, L"Captions", 0, REG_DWORD, reinterpret_cast<const BYTE*>(&cc), sizeof(cc));
            DWORD cc_ch = (chk_cc2_ && SendMessageW(chk_cc2_, BM_GETCHECK, 0, 0) == BST_CHECKED) ? 2 : 1;
            RegSetValueExW(hk, L"CaptionChannel", 0, REG_DWORD, reinterpret_cast<const BYTE*>(&cc_ch), sizeof(cc_ch));
            DWORD cc_ctr = (chk_center_ && SendMessageW(chk_center_, BM_GETCHECK, 0, 0) == BST_CHECKED) ? 1 : 0;
            RegSetValueExW(hk, L"CenterCaptions", 0, REG_DWORD, reinterpret_cast<const BYTE*>(&cc_ctr), sizeof(cc_ctr));
            RegCloseKey(hk);
        }
        SetDirty(false);
        if (show_toast && lbl_status_) {
            std::wstring msg = L"Switched to channel " + ch + L" (video & audio switch within ~0.5 s)";
            SetWindowTextW(lbl_status_, msg.c_str());
        }
    }
}

STDMETHODIMP GtMediaPropertyPage::Deactivate() {
    if (hwnd_) {
        DestroyWindow(hwnd_);
        hwnd_ = nullptr;
    }
    list_ = edit_channel_ = edit_url_ = edit_lang_ = chk_captions_ = chk_cc2_ = chk_center_ = btn_refresh_ = btn_tune_ = lbl_status_ = nullptr;
    if (font_) { DeleteObject(font_); font_ = nullptr; }
    if (font_bold_) { DeleteObject(font_bold_); font_bold_ = nullptr; }
    return S_OK;
}

STDMETHODIMP GtMediaPropertyPage::Show(UINT nCmdShow) {
    if (!hwnd_) return E_UNEXPECTED;
    ShowWindow(hwnd_, nCmdShow);
    return S_OK;
}

STDMETHODIMP GtMediaPropertyPage::Move(LPCRECT pRect) {
    if (!hwnd_ || !pRect) return E_POINTER;
    MoveWindow(hwnd_, pRect->left, pRect->top, pRect->right - pRect->left, pRect->bottom - pRect->top, TRUE);
    return S_OK;
}

STDMETHODIMP GtMediaPropertyPage::IsPageDirty() {
    return dirty_ ? S_OK : S_FALSE;
}

STDMETHODIMP GtMediaPropertyPage::Apply() {
    ApplyCurrent(true);
    return S_OK;
}
