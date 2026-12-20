#pragma once

#include <windows.h>
#include <ocidl.h>
#include <olectl.h>
#include <initguid.h>
#include <atomic>
#include <string>
#include <vector>

// {B6A42D31-51E7-4A89-9D82-8A13F9C01003}
DEFINE_GUID(CLSID_GtMediaPropertyPage,
    0xb6a42d31, 0x51e7, 0x4a89, 0x9d, 0x82, 0x8a, 0x13, 0xf9, 0xc0, 0x10, 0x03);

bool WriteCaptureSettings(const std::wstring& base_url, const std::wstring& channel);

struct LineupItem {
    std::wstring guide_number;
    std::wstring guide_name;
    std::wstring url;
    bool is_atsc3 = false;
};

// Exposed for standalone verification harness
std::vector<LineupItem> FetchLineupFromDaemon(const std::wstring& base_url, std::wstring& out_status);

class GtMediaPropertyPage : public IPropertyPage {
public:
    GtMediaPropertyPage();
    virtual ~GtMediaPropertyPage();

    // IUnknown
    STDMETHODIMP QueryInterface(REFIID riid, void** ppv) override;
    STDMETHODIMP_(ULONG) AddRef() override;
    STDMETHODIMP_(ULONG) Release() override;

    // IPropertyPage
    STDMETHODIMP SetPageSite(IPropertyPageSite* pPageSite) override;
    STDMETHODIMP Activate(HWND hWndParent, LPCRECT pRect, BOOL bModal) override;
    STDMETHODIMP Deactivate() override;
    STDMETHODIMP GetPageInfo(PROPPAGEINFO* pPageInfo) override;
    STDMETHODIMP SetObjects(ULONG cObjects, IUnknown** ppUnk) override;
    STDMETHODIMP Show(UINT nCmdShow) override;
    STDMETHODIMP Move(LPCRECT pRect) override;
    STDMETHODIMP IsPageDirty() override;
    STDMETHODIMP Apply() override;
    STDMETHODIMP Help(LPCOLESTR pszHelpDir) override;
    STDMETHODIMP TranslateAccelerator(MSG* pMsg) override;

private:
    static INT_PTR CALLBACK PageProc(HWND hwnd, UINT msg, WPARAM wp, LPARAM lp);
    static void RegisterPageWindowClass();
    static LRESULT CALLBACK WindowProc(HWND hwnd, UINT msg, WPARAM wp, LPARAM lp);

    void CreateControls(HWND parent);
    void PopulateFromDaemon();
    void OnSelectionChanged();
    void SetDirty(bool dirty);
    std::wstring SelectedChannel() const;
    std::wstring EnteredBaseUrl() const;
    void ApplyCurrent(bool show_toast);

    std::atomic<long> refs_{1};
    IPropertyPageSite* site_ = nullptr;
    HWND hwnd_ = nullptr;
    HWND list_ = nullptr;
    HWND edit_channel_ = nullptr;
    HWND edit_url_ = nullptr;
    HWND edit_lang_ = nullptr;
    HWND chk_captions_ = nullptr;
    HWND chk_cc2_ = nullptr;
    HWND chk_center_ = nullptr;
    HWND btn_refresh_ = nullptr;
    HWND btn_tune_ = nullptr;
    HWND lbl_status_ = nullptr;
    HFONT font_ = nullptr;
    HFONT font_bold_ = nullptr;
    bool dirty_ = false;
    bool populating_ = false;
    std::vector<LineupItem> items_;
};
