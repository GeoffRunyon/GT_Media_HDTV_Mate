#include "dshow_filter.h"

#include <mmsystem.h>
#include <dvdmedia.h>
#include <ks.h>
#include <ksmedia.h>
#include <olectl.h>
#include <algorithm>
#include <cstring>
#include <cwchar>

#pragma comment(lib, "ole32.lib")
#pragma comment(lib, "oleaut32.lib")
#pragma comment(lib, "strmiids.lib")
#pragma comment(lib, "winmm.lib")
#pragma comment(lib, "advapi32.lib")

std::atomic<long> g_dll_refs{0};
HINSTANCE g_hinst = nullptr;

namespace {

constexpr wchar_t kVideoName[] = L"GTMEDIA HD TV Mate";
constexpr wchar_t kAudioName[] = L"GTMEDIA HD TV Mate Audio";
constexpr REFERENCE_TIME kFrameDur100ns = 333667; // 29.97 fps
constexpr uint32_t kAudioRate = 48000;
constexpr uint16_t kAudioChannels = 2;
constexpr uint16_t kAudioBits = 16;
constexpr uint16_t kAudioBlockAlign = (kAudioChannels * kAudioBits) / 8; // 4
constexpr uint32_t kAudioAvgBytes = kAudioRate * kAudioBlockAlign;      // 192000
constexpr uint32_t kAudioChunkMs = 40;
constexpr size_t kAudioChunkBytes = (kAudioRate * kAudioChunkMs / 1000) * kAudioBlockAlign; // 7680

struct VideoFmtSpec {
    uint32_t w;
    uint32_t h;
    bool rgb32;
    REFERENCE_TIME frame_dur_100ns;
    uint32_t target_fps;
};

constexpr VideoFmtSpec kVideoFmts[] = {
    {1280, 720, false, 333667, 30},  // Default: YUY2 720p29.97
    {1920, 1080, false, 333667, 30}, // YUY2 1080p29.97
    {3840, 2160, false, 333667, 30}, // YUY2 4K UHD 2160p29.97
    {704, 480, false, 333667, 30},   // YUY2 480p29.97
    {1280, 720, true, 333667, 30},   // RGB32 720p29.97
    {640, 480, true, 333667, 30},    // RGB32 480p29.97
    {1280, 720, false, 166833, 60},  // YUY2 720p59.94
};

class SinglePinEnum : public IEnumPins {
public:
    explicit SinglePinEnum(IPin* pin, ULONG pos = 0) : pin_(pin), pos_(pos) {
        if (pin_) pin_->AddRef();
        g_dll_refs.fetch_add(1);
    }
    ~SinglePinEnum() {
        if (pin_) pin_->Release();
        g_dll_refs.fetch_sub(1);
    }
    STDMETHODIMP QueryInterface(REFIID riid, void** ppv) override {
        if (!ppv) return E_POINTER;
        if (riid == IID_IUnknown || riid == IID_IEnumPins) {
            *ppv = static_cast<IEnumPins*>(this);
            AddRef();
            return S_OK;
        }
        *ppv = nullptr;
        return E_NOINTERFACE;
    }
    STDMETHODIMP_(ULONG) AddRef() override { return refs_.fetch_add(1) + 1; }
    STDMETHODIMP_(ULONG) Release() override {
        ULONG r = refs_.fetch_sub(1) - 1;
        if (r == 0) delete this;
        return r;
    }
    STDMETHODIMP Next(ULONG cPins, IPin** ppPins, ULONG* pcFetched) override {
        if (!ppPins) return E_POINTER;
        ULONG got = 0;
        while (got < cPins && pos_ == 0 && pin_) {
            ppPins[got] = pin_;
            pin_->AddRef();
            ++got;
            ++pos_;
        }
        if (pcFetched) *pcFetched = got;
        return (got == cPins) ? S_OK : S_FALSE;
    }
    STDMETHODIMP Skip(ULONG cPins) override {
        pos_ += cPins;
        return (pos_ <= 1) ? S_OK : S_FALSE;
    }
    STDMETHODIMP Reset() override { pos_ = 0; return S_OK; }
    STDMETHODIMP Clone(IEnumPins** ppEnum) override {
        if (!ppEnum) return E_POINTER;
        *ppEnum = new SinglePinEnum(pin_, pos_);
        return S_OK;
    }
private:
    std::atomic<long> refs_{1};
    IPin* pin_;
    ULONG pos_;
};

class FormatEnum : public IEnumMediaTypes {
public:
    FormatEnum(GtMediaOutputPin* pin, size_t pos = 0) : pin_(pin), pos_(pos) {
        if (pin_) pin_->AddRef();
        g_dll_refs.fetch_add(1);
    }
    ~FormatEnum() {
        if (pin_) pin_->Release();
        g_dll_refs.fetch_sub(1);
    }
    STDMETHODIMP QueryInterface(REFIID riid, void** ppv) override {
        if (!ppv) return E_POINTER;
        if (riid == IID_IUnknown || riid == IID_IEnumMediaTypes) {
            *ppv = static_cast<IEnumMediaTypes*>(this);
            AddRef();
            return S_OK;
        }
        *ppv = nullptr;
        return E_NOINTERFACE;
    }
    STDMETHODIMP_(ULONG) AddRef() override { return refs_.fetch_add(1) + 1; }
    STDMETHODIMP_(ULONG) Release() override {
        ULONG r = refs_.fetch_sub(1) - 1;
        if (r == 0) delete this;
        return r;
    }
    STDMETHODIMP Next(ULONG cMediaTypes, AM_MEDIA_TYPE** ppMediaTypes, ULONG* pcFetched) override {
        if (!ppMediaTypes) return E_POINTER;
        ULONG got = 0;
        size_t total = pin_->FormatCount();
        while (got < cMediaTypes && pos_ < total) {
            AM_MEDIA_TYPE* mt = nullptr;
            if (!pin_->BuildFormat(static_cast<int>(pos_), &mt)) break;
            ppMediaTypes[got++] = mt;
            ++pos_;
        }
        if (pcFetched) *pcFetched = got;
        return (got == cMediaTypes) ? S_OK : S_FALSE;
    }
    STDMETHODIMP Skip(ULONG cMediaTypes) override {
        pos_ += cMediaTypes;
        return (pos_ <= pin_->FormatCount()) ? S_OK : S_FALSE;
    }
    STDMETHODIMP Reset() override { pos_ = 0; return S_OK; }
    STDMETHODIMP Clone(IEnumMediaTypes** ppEnum) override {
        if (!ppEnum) return E_POINTER;
        *ppEnum = new FormatEnum(pin_, pos_);
        return S_OK;
    }
private:
    std::atomic<long> refs_{1};
    GtMediaOutputPin* pin_;
    size_t pos_;
};

class GtMediaClassFactory : public IClassFactory {
public:
    explicit GtMediaClassFactory(bool is_audio) : is_audio_(is_audio) { g_dll_refs.fetch_add(1); }
    ~GtMediaClassFactory() { g_dll_refs.fetch_sub(1); }
    STDMETHODIMP QueryInterface(REFIID riid, void** ppv) override {
        if (!ppv) return E_POINTER;
        if (riid == IID_IUnknown || riid == IID_IClassFactory) {
            *ppv = static_cast<IClassFactory*>(this);
            AddRef();
            return S_OK;
        }
        *ppv = nullptr;
        return E_NOINTERFACE;
    }
    STDMETHODIMP_(ULONG) AddRef() override { return refs_.fetch_add(1) + 1; }
    STDMETHODIMP_(ULONG) Release() override {
        ULONG r = refs_.fetch_sub(1) - 1;
        if (r == 0) delete this;
        return r;
    }
    STDMETHODIMP CreateInstance(IUnknown* pUnkOuter, REFIID riid, void** ppv) override {
        if (!ppv) return E_POINTER;
        if (pUnkOuter) return CLASS_E_NOAGGREGATION;
        auto* flt = new GtMediaFilter(is_audio_);
        HRESULT hr = flt->QueryInterface(riid, ppv);
        flt->Release();
        return hr;
    }
    STDMETHODIMP LockServer(BOOL fLock) override {
        if (fLock) g_dll_refs.fetch_add(1);
        else g_dll_refs.fetch_sub(1);
        return S_OK;
    }
private:
    bool is_audio_;
    std::atomic<long> refs_{1};
};

class PropertyPageClassFactory : public IClassFactory {
public:
    PropertyPageClassFactory() { g_dll_refs.fetch_add(1); }
    ~PropertyPageClassFactory() { g_dll_refs.fetch_sub(1); }
    STDMETHODIMP QueryInterface(REFIID riid, void** ppv) override {
        if (!ppv) return E_POINTER;
        if (riid == IID_IUnknown || riid == IID_IClassFactory) {
            *ppv = static_cast<IClassFactory*>(this);
            AddRef();
            return S_OK;
        }
        *ppv = nullptr;
        return E_NOINTERFACE;
    }
    STDMETHODIMP_(ULONG) AddRef() override { return refs_.fetch_add(1) + 1; }
    STDMETHODIMP_(ULONG) Release() override {
        ULONG r = refs_.fetch_sub(1) - 1;
        if (r == 0) delete this;
        return r;
    }
    STDMETHODIMP CreateInstance(IUnknown* pUnkOuter, REFIID riid, void** ppv) override {
        if (!ppv) return E_POINTER;
        if (pUnkOuter) return CLASS_E_NOAGGREGATION;
        auto* pg = new GtMediaPropertyPage();
        HRESULT hr = pg->QueryInterface(riid, ppv);
        pg->Release();
        return hr;
    }
    STDMETHODIMP LockServer(BOOL fLock) override {
        if (fLock) g_dll_refs.fetch_add(1);
        else g_dll_refs.fetch_sub(1);
        return S_OK;
    }
private:
    std::atomic<long> refs_{1};
};

std::wstring GuidToString(REFGUID g) {
    wchar_t buf[64] = {};
    StringFromGUID2(g, buf, 63);
    return buf;
}

HRESULT RegisterComClsid(REFCLSID clsid, const wchar_t* friendly, const wchar_t* dll_path) {
    std::wstring key = L"CLSID\\" + GuidToString(clsid);
    HKEY hk = nullptr;
    LONG rc = RegCreateKeyExW(HKEY_CLASSES_ROOT, key.c_str(), 0, nullptr, REG_OPTION_NON_VOLATILE, KEY_WRITE, nullptr, &hk, nullptr);
    if (rc != ERROR_SUCCESS) return HRESULT_FROM_WIN32(rc);
    RegSetValueExW(hk, nullptr, 0, REG_SZ, reinterpret_cast<const BYTE*>(friendly), static_cast<DWORD>((wcslen(friendly) + 1) * sizeof(wchar_t)));

    HKEY hk_inproc = nullptr;
    rc = RegCreateKeyExW(hk, L"InprocServer32", 0, nullptr, REG_OPTION_NON_VOLATILE, KEY_WRITE, nullptr, &hk_inproc, nullptr);
    if (rc == ERROR_SUCCESS) {
        RegSetValueExW(hk_inproc, nullptr, 0, REG_SZ, reinterpret_cast<const BYTE*>(dll_path), static_cast<DWORD>((wcslen(dll_path) + 1) * sizeof(wchar_t)));
        const wchar_t model[] = L"Both";
        RegSetValueExW(hk_inproc, L"ThreadingModel", 0, REG_SZ, reinterpret_cast<const BYTE*>(model), sizeof(model));
        RegCloseKey(hk_inproc);
    }
    RegCloseKey(hk);
    return HRESULT_FROM_WIN32(rc);
}

void UnregisterComClsid(REFCLSID clsid) {
    std::wstring key = L"CLSID\\" + GuidToString(clsid);
    RegDeleteTreeW(HKEY_CLASSES_ROOT, key.c_str());
}

} // namespace

void FreeMediaTypeContents(AM_MEDIA_TYPE& mt) {
    if (mt.cbFormat && mt.pbFormat) {
        CoTaskMemFree(mt.pbFormat);
    }
    mt.cbFormat = 0;
    mt.pbFormat = nullptr;
    if (mt.pUnk) {
        mt.pUnk->Release();
        mt.pUnk = nullptr;
    }
}

HRESULT CopyMediaType(AM_MEDIA_TYPE* dst, const AM_MEDIA_TYPE* src) {
    if (!dst || !src) return E_POINTER;
    *dst = *src;
    if (src->cbFormat && src->pbFormat) {
        dst->pbFormat = static_cast<BYTE*>(CoTaskMemAlloc(src->cbFormat));
        if (!dst->pbFormat) return E_OUTOFMEMORY;
        memcpy(dst->pbFormat, src->pbFormat, src->cbFormat);
    } else {
        dst->cbFormat = 0;
        dst->pbFormat = nullptr;
    }
    if (dst->pUnk) dst->pUnk->AddRef();
    return S_OK;
}

AM_MEDIA_TYPE* CreateMediaTypeCopy(const AM_MEDIA_TYPE* src) {
    auto* dst = static_cast<AM_MEDIA_TYPE*>(CoTaskMemAlloc(sizeof(AM_MEDIA_TYPE)));
    if (!dst) return nullptr;
    ZeroMemory(dst, sizeof(AM_MEDIA_TYPE));
    if (FAILED(CopyMediaType(dst, src))) {
        CoTaskMemFree(dst);
        return nullptr;
    }
    return dst;
}

// ---------------------------------------------------------------------------
// GtMediaOutputPin
// ---------------------------------------------------------------------------

GtMediaOutputPin::GtMediaOutputPin(GtMediaFilter* parent, bool is_audio)
    : parent_(parent), is_audio_(is_audio) {
    AM_MEDIA_TYPE* mt = nullptr;
    if (BuildFormat(0, &mt) && mt) {
        CopyMediaType(&cur_mt_, mt);
        FreeMediaTypeContents(*mt);
        CoTaskMemFree(mt);
    }
}

GtMediaOutputPin::~GtMediaOutputPin() {
    StopStreaming();
    Disconnect();
    FreeMediaTypeContents(cur_mt_);
}

STDMETHODIMP GtMediaOutputPin::QueryInterface(REFIID riid, void** ppv) {
    if (!ppv) return E_POINTER;
    if (riid == IID_IUnknown || riid == IID_IPin) *ppv = static_cast<IPin*>(this);
    else if (riid == IID_IAMStreamConfig) *ppv = static_cast<IAMStreamConfig*>(this);
    else if (riid == IID_IKsPropertySet) *ppv = static_cast<IKsPropertySet*>(this);
    else if (riid == IID_IAMBufferNegotiation) *ppv = static_cast<IAMBufferNegotiation*>(this);
    else if (riid == IID_IQualityControl) *ppv = static_cast<IQualityControl*>(this);
    else { *ppv = nullptr; return E_NOINTERFACE; }
    AddRef();
    return S_OK;
}

STDMETHODIMP_(ULONG) GtMediaOutputPin::AddRef() { return parent_->AddRef(); }
STDMETHODIMP_(ULONG) GtMediaOutputPin::Release() { return parent_->Release(); }

size_t GtMediaOutputPin::FormatCount() const {
    return is_audio_ ? 2 : (sizeof(kVideoFmts) / sizeof(kVideoFmts[0]));
}

bool GtMediaOutputPin::BuildFormat(int index, AM_MEDIA_TYPE** ppmt, uint32_t* out_w, uint32_t* out_h, bool* out_rgb32) const {
    if (!ppmt || index < 0 || static_cast<size_t>(index) >= FormatCount()) return false;
    auto* mt = static_cast<AM_MEDIA_TYPE*>(CoTaskMemAlloc(sizeof(AM_MEDIA_TYPE)));
    if (!mt) return false;
    ZeroMemory(mt, sizeof(AM_MEDIA_TYPE));

    if (is_audio_) {
        if (index == 0) {
            auto* wf = static_cast<WAVEFORMATEX*>(CoTaskMemAlloc(sizeof(WAVEFORMATEX)));
            if (!wf) { CoTaskMemFree(mt); return false; }
            ZeroMemory(wf, sizeof(WAVEFORMATEX));
            wf->wFormatTag = WAVE_FORMAT_PCM;
            wf->nChannels = kAudioChannels;
            wf->nSamplesPerSec = kAudioRate;
            wf->wBitsPerSample = kAudioBits;
            wf->nBlockAlign = kAudioBlockAlign;
            wf->nAvgBytesPerSec = kAudioAvgBytes;
            mt->majortype = MEDIATYPE_Audio;
            mt->subtype = MEDIASUBTYPE_PCM;
            mt->bFixedSizeSamples = TRUE;
            mt->lSampleSize = kAudioBlockAlign;
            mt->formattype = FORMAT_WaveFormatEx;
            mt->cbFormat = sizeof(WAVEFORMATEX);
            mt->pbFormat = reinterpret_cast<BYTE*>(wf);
        } else {
            auto* wfe = static_cast<WAVEFORMATEXTENSIBLE*>(CoTaskMemAlloc(sizeof(WAVEFORMATEXTENSIBLE)));
            if (!wfe) { CoTaskMemFree(mt); return false; }
            ZeroMemory(wfe, sizeof(WAVEFORMATEXTENSIBLE));
            wfe->Format.wFormatTag = WAVE_FORMAT_EXTENSIBLE;
            wfe->Format.nChannels = 6;
            wfe->Format.nSamplesPerSec = kAudioRate;
            wfe->Format.wBitsPerSample = kAudioBits;
            wfe->Format.nBlockAlign = 6 * (kAudioBits / 8); // 12
            wfe->Format.nAvgBytesPerSec = kAudioRate * wfe->Format.nBlockAlign;
            wfe->Format.cbSize = sizeof(WAVEFORMATEXTENSIBLE) - sizeof(WAVEFORMATEX);
            wfe->Samples.wValidBitsPerSample = kAudioBits;
            wfe->dwChannelMask = KSAUDIO_SPEAKER_5POINT1_SURROUND;
            wfe->SubFormat = KSDATAFORMAT_SUBTYPE_PCM;
            mt->majortype = MEDIATYPE_Audio;
            mt->subtype = MEDIASUBTYPE_PCM;
            mt->bFixedSizeSamples = TRUE;
            mt->lSampleSize = wfe->Format.nBlockAlign;
            mt->formattype = FORMAT_WaveFormatEx;
            mt->cbFormat = sizeof(WAVEFORMATEXTENSIBLE);
            mt->pbFormat = reinterpret_cast<BYTE*>(wfe);
        }
    } else {
        const auto& f = kVideoFmts[index];
        auto* vih = static_cast<VIDEOINFOHEADER*>(CoTaskMemAlloc(sizeof(VIDEOINFOHEADER)));
        if (!vih) { CoTaskMemFree(mt); return false; }
        ZeroMemory(vih, sizeof(VIDEOINFOHEADER));
        vih->rcSource = {0, 0, static_cast<LONG>(f.w), static_cast<LONG>(f.h)};
        vih->rcTarget = vih->rcSource;
        uint32_t bpp = f.rgb32 ? 32 : 16;
        uint32_t img_bytes = f.w * f.h * (bpp / 8);
        uint64_t bps = static_cast<uint64_t>(img_bytes) * static_cast<uint64_t>(f.target_fps) * 8ULL;
        vih->dwBitRate = (bps > 0xFFFFFFFFULL) ? 0xFFFFFFFFu : static_cast<DWORD>(bps);
        vih->AvgTimePerFrame = f.frame_dur_100ns;
        vih->bmiHeader.biSize = sizeof(BITMAPINFOHEADER);
        vih->bmiHeader.biWidth = static_cast<LONG>(f.w);
        vih->bmiHeader.biHeight = static_cast<LONG>(f.h);
        vih->bmiHeader.biPlanes = 1;
        vih->bmiHeader.biBitCount = static_cast<WORD>(bpp);
        vih->bmiHeader.biCompression = f.rgb32 ? BI_RGB : MAKEFOURCC('Y', 'U', 'Y', '2');
        vih->bmiHeader.biSizeImage = img_bytes;

        mt->majortype = MEDIATYPE_Video;
        mt->subtype = f.rgb32 ? MEDIASUBTYPE_RGB32 : MEDIASUBTYPE_YUY2;
        mt->bFixedSizeSamples = TRUE;
        mt->lSampleSize = img_bytes;
        // VLC 3.x dshow rejects FORMAT_VideoInfo2; emit FORMAT_VideoInfo and accept both on SetFormat.
        mt->formattype = FORMAT_VideoInfo;
        mt->cbFormat = sizeof(VIDEOINFOHEADER);
        mt->pbFormat = reinterpret_cast<BYTE*>(vih);
        if (out_w) *out_w = f.w;
        if (out_h) *out_h = f.h;
        if (out_rgb32) *out_rgb32 = f.rgb32;
    }
    *ppmt = mt;
    return true;
}

bool GtMediaOutputPin::MatchesSupportedType(const AM_MEDIA_TYPE* pmt, int* out_idx) const {
    if (!pmt) return false;
    if (is_audio_) {
        if (pmt->majortype != MEDIATYPE_Audio) return false;
        if (pmt->subtype != MEDIASUBTYPE_PCM && pmt->subtype != GUID_NULL) return false;
        if (pmt->formattype == FORMAT_WaveFormatEx && pmt->pbFormat && pmt->cbFormat >= sizeof(WAVEFORMATEX)) {
            auto* wf = reinterpret_cast<WAVEFORMATEX*>(pmt->pbFormat);
            if (wf->nSamplesPerSec != kAudioRate || wf->wBitsPerSample != kAudioBits) return false;
            if (wf->wFormatTag == WAVE_FORMAT_PCM && wf->nChannels == kAudioChannels) {
                if (out_idx) *out_idx = 0;
                return true;
            }
            if ((wf->wFormatTag == WAVE_FORMAT_PCM || wf->wFormatTag == WAVE_FORMAT_EXTENSIBLE) && wf->nChannels == 6) {
                if (out_idx) *out_idx = 1;
                return true;
            }
            return false;
        }
        if (out_idx) *out_idx = 0;
        return true;
    }
    if (pmt->majortype != MEDIATYPE_Video) return false;
    int w = 0, h = 0;
    REFERENCE_TIME dur = 0;
    if (pmt->formattype == FORMAT_VideoInfo && pmt->pbFormat && pmt->cbFormat >= sizeof(VIDEOINFOHEADER)) {
        auto* vih = reinterpret_cast<VIDEOINFOHEADER*>(pmt->pbFormat);
        w = vih->bmiHeader.biWidth;
        h = std::abs(vih->bmiHeader.biHeight);
        dur = vih->AvgTimePerFrame;
    } else if (pmt->formattype == FORMAT_VideoInfo2 && pmt->pbFormat && pmt->cbFormat >= sizeof(VIDEOINFOHEADER2)) {
        auto* vih2 = reinterpret_cast<VIDEOINFOHEADER2*>(pmt->pbFormat);
        w = vih2->bmiHeader.biWidth;
        h = std::abs(vih2->bmiHeader.biHeight);
        dur = vih2->AvgTimePerFrame;
    } else {
        return false;
    }
    bool rgb32 = (pmt->subtype == MEDIASUBTYPE_RGB32);
    bool yuy2 = (pmt->subtype == MEDIASUBTYPE_YUY2);
    if (!rgb32 && !yuy2) return false;
    for (size_t i = 0; i < FormatCount(); ++i) {
        if (static_cast<int>(kVideoFmts[i].w) == w &&
            static_cast<int>(kVideoFmts[i].h) == h &&
            kVideoFmts[i].rgb32 == rgb32) {
            // Distinguish 720p29.97 vs 720p59.94 if AvgTimePerFrame is provided
            if (dur > 0 && kVideoFmts[i].target_fps == 60 && dur > 250000) continue;
            if (dur > 0 && kVideoFmts[i].target_fps == 30 && dur < 250000 && w == 1280 && h == 720 && !rgb32) continue;
            if (out_idx) *out_idx = static_cast<int>(i);
            return true;
        }
    }
    return false;
}

HRESULT GtMediaOutputPin::NegotiateAllocator(IMemInputPin* rx) {
    IMemAllocator* alloc = nullptr;
    HRESULT hr = rx->GetAllocator(&alloc);
    if (FAILED(hr) || !alloc) {
        hr = CoCreateInstance(CLSID_MemoryAllocator, nullptr, CLSCTX_INPROC_SERVER, IID_PPV_ARGS(&alloc));
        if (FAILED(hr) || !alloc) return hr;
    }

    ALLOCATOR_PROPERTIES req = {};
    const uint32_t ach = AudioChannelsForIndex(cur_fmt_idx_);
    const size_t aud_bytes = (kAudioRate * kAudioChunkMs / 1000) * (ach * (kAudioBits / 8));
    const long default_cb = static_cast<long>(
        is_audio_ ? aud_bytes
                  : kVideoFmts[cur_fmt_idx_].w * kVideoFmts[cur_fmt_idx_].h * (kVideoFmts[cur_fmt_idx_].rgb32 ? 4 : 2));
    // Keep DirectShow allocator memory bounded at 4K (16 MB/frame YUY2 -> 2 buffers instead of 4)
    const long default_buffers = is_audio_ ? 8L : ((default_cb > 8 * 1024 * 1024) ? 2L : 4L);
    if (has_prop_req_) {
        // DirectShow IAMBufferNegotiation uses -1 as "unspecified / use default" for any field.
        req.cBuffers = (prop_req_.cBuffers > 0) ? prop_req_.cBuffers : default_buffers;
        req.cbBuffer = (prop_req_.cbBuffer > 0) ? prop_req_.cbBuffer : default_cb;
        req.cbAlign = (prop_req_.cbAlign > 0) ? prop_req_.cbAlign : 1;
        req.cbPrefix = (prop_req_.cbPrefix >= 0) ? prop_req_.cbPrefix : 0;
    } else {
        req.cBuffers = default_buffers;
        req.cbBuffer = default_cb;
        req.cbAlign = 1;
        req.cbPrefix = 0;
    }
    if (req.cBuffers < 2) req.cBuffers = 2;
    if (req.cbBuffer < default_cb) req.cbBuffer = default_cb;
    if (req.cbAlign < 1) req.cbAlign = 1;
    if (req.cbPrefix < 0) req.cbPrefix = 0;

    ALLOCATOR_PROPERTIES actual = {};
    hr = alloc->SetProperties(&req, &actual);
    if (FAILED(hr)) {
        alloc->Release();
        return hr;
    }
    hr = rx->NotifyAllocator(alloc, FALSE);
    if (FAILED(hr)) {
        alloc->Release();
        return hr;
    }
    if (allocator_) allocator_->Release();
    allocator_ = alloc;
    return S_OK;
}

STDMETHODIMP GtMediaOutputPin::Connect(IPin* pReceivePin, const AM_MEDIA_TYPE* pmt) {
    if (!pReceivePin) return E_POINTER;
    std::lock_guard<std::mutex> lk(mu_);
    if (connected_) return VFW_E_ALREADY_CONNECTED;
    if (parent_->State() != State_Stopped) return VFW_E_NOT_STOPPED;

    int fmt_idx = cur_fmt_idx_;
    AM_MEDIA_TYPE* chosen = nullptr;
    if (pmt && pmt->majortype != GUID_NULL) {
        if (!MatchesSupportedType(pmt, &fmt_idx)) return VFW_E_TYPE_NOT_ACCEPTED;
        chosen = CreateMediaTypeCopy(pmt);
    } else {
        if (!BuildFormat(cur_fmt_idx_, &chosen)) return E_FAIL;
    }
    if (!chosen) return E_OUTOFMEMORY;

    IMemInputPin* rx = nullptr;
    HRESULT hr = pReceivePin->QueryInterface(IID_IMemInputPin, reinterpret_cast<void**>(&rx));
    if (FAILED(hr) || !rx) {
        FreeMediaTypeContents(*chosen);
        CoTaskMemFree(chosen);
        return VFW_E_NO_TRANSPORT;
    }

    hr = pReceivePin->ReceiveConnection(this, chosen);
    if (FAILED(hr) && (!pmt || pmt->majortype == GUID_NULL)) {
        // Fallback across all supported formats
        for (size_t i = 0; i < FormatCount() && FAILED(hr); ++i) {
            FreeMediaTypeContents(*chosen);
            CoTaskMemFree(chosen);
            chosen = nullptr;
            if (!BuildFormat(static_cast<int>(i), &chosen)) break;
            fmt_idx = static_cast<int>(i);
            hr = pReceivePin->ReceiveConnection(this, chosen);
        }
    }
    if (FAILED(hr)) {
        rx->Release();
        if (chosen) { FreeMediaTypeContents(*chosen); CoTaskMemFree(chosen); }
        return hr;
    }

    cur_fmt_idx_ = fmt_idx;
    FreeMediaTypeContents(cur_mt_);
    CopyMediaType(&cur_mt_, chosen);
    FreeMediaTypeContents(*chosen);
    CoTaskMemFree(chosen);

    hr = NegotiateAllocator(rx);
    if (FAILED(hr)) {
        pReceivePin->Disconnect();
        rx->Release();
        return hr;
    }

    connected_ = pReceivePin;
    connected_->AddRef();
    mem_input_ = rx;
    return S_OK;
}

STDMETHODIMP GtMediaOutputPin::ReceiveConnection(IPin*, const AM_MEDIA_TYPE*) {
    return E_UNEXPECTED;
}

STDMETHODIMP GtMediaOutputPin::Disconnect() {
    StopStreaming();
    std::lock_guard<std::mutex> lk(mu_);
    if (!connected_) return S_FALSE;
    if (parent_->State() != State_Stopped) return VFW_E_NOT_STOPPED;
    if (allocator_) {
        allocator_->Decommit();
        allocator_->Release();
        allocator_ = nullptr;
    }
    if (mem_input_) { mem_input_->Release(); mem_input_ = nullptr; }
    if (connected_) { connected_->Release(); connected_ = nullptr; }
    return S_OK;
}

STDMETHODIMP GtMediaOutputPin::ConnectedTo(IPin** pPin) {
    if (!pPin) return E_POINTER;
    std::lock_guard<std::mutex> lk(mu_);
    if (!connected_) { *pPin = nullptr; return VFW_E_NOT_CONNECTED; }
    *pPin = connected_;
    connected_->AddRef();
    return S_OK;
}

STDMETHODIMP GtMediaOutputPin::ConnectionMediaType(AM_MEDIA_TYPE* pmt) {
    if (!pmt) return E_POINTER;
    std::lock_guard<std::mutex> lk(mu_);
    if (!connected_) return VFW_E_NOT_CONNECTED;
    return CopyMediaType(pmt, &cur_mt_);
}

STDMETHODIMP GtMediaOutputPin::QueryPinInfo(PIN_INFO* pInfo) {
    if (!pInfo) return E_POINTER;
    pInfo->pFilter = parent_;
    parent_->AddRef();
    pInfo->dir = PINDIR_OUTPUT;
    wcscpy_s(pInfo->achName, is_audio_ ? L"Audio Capture" : L"Capture");
    return S_OK;
}

STDMETHODIMP GtMediaOutputPin::QueryDirection(PIN_DIRECTION* pPinDir) {
    if (!pPinDir) return E_POINTER;
    *pPinDir = PINDIR_OUTPUT;
    return S_OK;
}

STDMETHODIMP GtMediaOutputPin::QueryId(LPWSTR* Id) {
    if (!Id) return E_POINTER;
    const wchar_t* s = is_audio_ ? L"AudioOut" : L"VideoOut";
    size_t cb = (wcslen(s) + 1) * sizeof(wchar_t);
    *Id = static_cast<LPWSTR>(CoTaskMemAlloc(cb));
    if (!*Id) return E_OUTOFMEMORY;
    memcpy(*Id, s, cb);
    return S_OK;
}

STDMETHODIMP GtMediaOutputPin::QueryAccept(const AM_MEDIA_TYPE* pmt) {
    return MatchesSupportedType(pmt) ? S_OK : S_FALSE;
}

STDMETHODIMP GtMediaOutputPin::EnumMediaTypes(IEnumMediaTypes** ppEnum) {
    if (!ppEnum) return E_POINTER;
    *ppEnum = new FormatEnum(this, 0);
    return S_OK;
}

STDMETHODIMP GtMediaOutputPin::QueryInternalConnections(IPin**, ULONG*) { return E_NOTIMPL; }
STDMETHODIMP GtMediaOutputPin::EndOfStream() { return E_UNEXPECTED; }
STDMETHODIMP GtMediaOutputPin::BeginFlush() { return E_UNEXPECTED; }
STDMETHODIMP GtMediaOutputPin::EndFlush() { return E_UNEXPECTED; }
STDMETHODIMP GtMediaOutputPin::NewSegment(REFERENCE_TIME, REFERENCE_TIME, double) { return S_OK; }

STDMETHODIMP GtMediaOutputPin::SetFormat(AM_MEDIA_TYPE* pmt) {
    if (!pmt) return E_POINTER;
    std::lock_guard<std::mutex> lk(mu_);
    int idx = 0;
    if (!MatchesSupportedType(pmt, &idx)) return VFW_E_TYPE_NOT_ACCEPTED;
    cur_fmt_idx_ = idx;
    FreeMediaTypeContents(cur_mt_);
    return CopyMediaType(&cur_mt_, pmt);
}

STDMETHODIMP GtMediaOutputPin::GetFormat(AM_MEDIA_TYPE** ppmt) {
    if (!ppmt) return E_POINTER;
    std::lock_guard<std::mutex> lk(mu_);
    *ppmt = CreateMediaTypeCopy(&cur_mt_);
    return *ppmt ? S_OK : E_OUTOFMEMORY;
}

STDMETHODIMP GtMediaOutputPin::GetNumberOfCapabilities(int* piCount, int* piSize) {
    if (!piCount || !piSize) return E_POINTER;
    *piCount = static_cast<int>(FormatCount());
    *piSize = is_audio_ ? sizeof(AUDIO_STREAM_CONFIG_CAPS) : sizeof(VIDEO_STREAM_CONFIG_CAPS);
    return S_OK;
}

STDMETHODIMP GtMediaOutputPin::GetStreamCaps(int iIndex, AM_MEDIA_TYPE** ppmt, BYTE* pSCC) {
    if (!ppmt || !pSCC) return E_POINTER;
    if (iIndex < 0 || static_cast<size_t>(iIndex) >= FormatCount()) return S_FALSE;
    if (!BuildFormat(iIndex, ppmt)) return E_FAIL;

    if (is_audio_) {
        auto* scc = reinterpret_cast<AUDIO_STREAM_CONFIG_CAPS*>(pSCC);
        ZeroMemory(scc, sizeof(*scc));
        scc->guid = MEDIATYPE_Audio;
        uint32_t ch = AudioChannelsForIndex(iIndex);
        scc->MinimumChannels = ch;
        scc->MaximumChannels = ch;
        scc->ChannelsGranularity = 1;
        scc->MinimumBitsPerSample = kAudioBits;
        scc->MaximumBitsPerSample = kAudioBits;
        scc->BitsPerSampleGranularity = 8;
        scc->MinimumSampleFrequency = kAudioRate;
        scc->MaximumSampleFrequency = kAudioRate;
        scc->SampleFrequencyGranularity = 1;
    } else {
        const auto& f = kVideoFmts[iIndex];
        auto* scc = reinterpret_cast<VIDEO_STREAM_CONFIG_CAPS*>(pSCC);
        ZeroMemory(scc, sizeof(*scc));
        scc->guid = FORMAT_VideoInfo;
        scc->VideoStandard = AnalogVideo_None;
        scc->InputSize = {static_cast<LONG>(f.w), static_cast<LONG>(f.h)};
        scc->MinCroppingSize = scc->InputSize;
        scc->MaxCroppingSize = scc->InputSize;
        scc->CropGranularityX = 1;
        scc->CropGranularityY = 1;
        scc->CropAlignX = 1;
        scc->CropAlignY = 1;
        scc->MinOutputSize = scc->InputSize;
        scc->MaxOutputSize = scc->InputSize;
        scc->OutputGranularityX = 1;
        scc->OutputGranularityY = 1;
        scc->MinFrameInterval = f.frame_dur_100ns;
        scc->MaxFrameInterval = f.frame_dur_100ns;
        uint64_t img = static_cast<uint64_t>(f.w) * f.h * (f.rgb32 ? 4 : 2);
        uint64_t min_bps = img * 8ULL * (f.target_fps > 40 ? 59ULL : 29ULL);
        uint64_t max_bps = img * 8ULL * static_cast<uint64_t>(f.target_fps);
        // VIDEO_STREAM_CONFIG_CAPS::{Min,Max}BitsPerSecond are signed LONG; clamp at LONG_MAX
        // to avoid wrapping negative at 4K YUY2 (3.98 Gbps).
        scc->MinBitsPerSecond = (min_bps > 0x7FFFFFFFULL) ? 0x7FFFFFFFL : static_cast<LONG>(min_bps);
        scc->MaxBitsPerSecond = (max_bps > 0x7FFFFFFFULL) ? 0x7FFFFFFFL : static_cast<LONG>(max_bps);
    }
    return S_OK;
}

STDMETHODIMP GtMediaOutputPin::Set(REFGUID, DWORD, LPVOID, DWORD, LPVOID, DWORD) { return E_PROP_SET_UNSUPPORTED; }

STDMETHODIMP GtMediaOutputPin::Get(REFGUID guidPropSet, DWORD dwPropID, LPVOID, DWORD,
                                   LPVOID pPropData, DWORD cbPropData, DWORD* pcbReturned) {
    if (guidPropSet != AMPROPSETID_Pin) return E_PROP_SET_UNSUPPORTED;
    if (dwPropID != AMPROPERTY_PIN_CATEGORY) return E_PROP_ID_UNSUPPORTED;
    if (pcbReturned) *pcbReturned = sizeof(GUID);
    if (!pPropData) return S_OK;
    if (cbPropData < sizeof(GUID)) return E_UNEXPECTED;
    *static_cast<GUID*>(pPropData) = PIN_CATEGORY_CAPTURE;
    return S_OK;
}

STDMETHODIMP GtMediaOutputPin::QuerySupported(REFGUID guidPropSet, DWORD dwPropID, DWORD* pTypeSupport) {
    if (guidPropSet != AMPROPSETID_Pin) return E_PROP_SET_UNSUPPORTED;
    if (dwPropID != AMPROPERTY_PIN_CATEGORY) return E_PROP_ID_UNSUPPORTED;
    if (pTypeSupport) *pTypeSupport = KSPROPERTY_SUPPORT_GET;
    return S_OK;
}

STDMETHODIMP GtMediaOutputPin::SuggestAllocatorProperties(const ALLOCATOR_PROPERTIES* pprop) {
    if (!pprop) return E_POINTER;
    std::lock_guard<std::mutex> lk(mu_);
    prop_req_ = *pprop;
    has_prop_req_ = true;
    return S_OK;
}

STDMETHODIMP GtMediaOutputPin::GetAllocatorProperties(ALLOCATOR_PROPERTIES* pprop) {
    if (!pprop) return E_POINTER;
    std::lock_guard<std::mutex> lk(mu_);
    if (allocator_) return allocator_->GetProperties(pprop);
    *pprop = prop_req_;
    return has_prop_req_ ? S_OK : E_UNEXPECTED;
}

STDMETHODIMP GtMediaOutputPin::Notify(IBaseFilter*, Quality) { return S_OK; }
STDMETHODIMP GtMediaOutputPin::SetSink(IQualityControl* piqc) {
    std::lock_guard<std::mutex> lk(mu_);
    sink_ = piqc;
    return S_OK;
}

void GtMediaOutputPin::ResetAllocatorCommit() {
    std::lock_guard<std::mutex> lk(mu_);
    if (allocator_) allocator_->Decommit();
}

void GtMediaOutputPin::StartStreaming() {
    if (streaming_.load()) return;
    {
        std::lock_guard<std::mutex> lk(mu_);
        if (!connected_ || !allocator_ || !mem_input_) return;
        allocator_->Commit();
    }
    streaming_.store(true);
    if (is_audio_) {
        uint32_t ch = AudioChannelsForIndex(cur_fmt_idx_);
        client_ = std::make_unique<TsMfStreamClient>(TsMfStreamClient::OutputMode::AudioOnly, 0, 0, false, ch, 30);
        client_->StartLive();
        push_thread_ = std::thread(&GtMediaOutputPin::PushLoopAudio, this);
    } else {
        const auto& f = kVideoFmts[cur_fmt_idx_];
        client_ = std::make_unique<TsMfStreamClient>(TsMfStreamClient::OutputMode::VideoOnly, f.w, f.h, f.rgb32, 2, f.target_fps);
        client_->StartLive();
        push_thread_ = std::thread(&GtMediaOutputPin::PushLoopVideo, this);
    }
}

void GtMediaOutputPin::StopStreaming() {
    streaming_.store(false);
    {
        std::lock_guard<std::mutex> lk(mu_);
        if (allocator_) allocator_->Decommit();
    }
    if (push_thread_.joinable()) push_thread_.join();
    if (client_) {
        client_->Stop();
        client_.reset();
    }
}

void GtMediaOutputPin::PushLoopVideo() {
    timeBeginPeriod(1);
    LARGE_INTEGER freq = {}, t0 = {}, now = {};
    QueryPerformanceFrequency(&freq);
    QueryPerformanceCounter(&t0);

    uint32_t w = 1280, h = 720;
    bool rgb32 = false;
    REFERENCE_TIME frame_dur = kFrameDur100ns;
    {
        std::lock_guard<std::mutex> lk(mu_);
        w = kVideoFmts[cur_fmt_idx_].w;
        h = kVideoFmts[cur_fmt_idx_].h;
        rgb32 = kVideoFmts[cur_fmt_idx_].rgb32;
        frame_dur = kVideoFmts[cur_fmt_idx_].frame_dur_100ns;
    }

    std::vector<uint8_t> frame_buf;
    std::vector<uint8_t> status_buf;
    uint32_t tick = 0;
    REFERENCE_TIME stream_time = 0;

    while (streaming_.load()) {
        double target_s = static_cast<double>(stream_time) / 10000000.0;
        QueryPerformanceCounter(&now);
        double elapsed_s = static_cast<double>(now.QuadPart - t0.QuadPart) / static_cast<double>(freq.QuadPart);
        if (elapsed_s < target_s) {
            DWORD wait_ms = static_cast<DWORD>((target_s - elapsed_s) * 1000.0);
            if (wait_ms > 1) Sleep(wait_ms - 1);
            continue;
        }

        IMemAllocator* alloc = nullptr;
        IMemInputPin* rx = nullptr;
        {
            std::lock_guard<std::mutex> lk(mu_);
            if (!allocator_ || !mem_input_) break;
            alloc = allocator_;
            rx = mem_input_;
            alloc->AddRef();
            rx->AddRef();
        }

        bool is_live = false;
        const std::vector<uint8_t>* src = &frame_buf;
        if (!client_ || !client_->GetLatestVideoFrame(frame_buf, w, h, rgb32, is_live)) {
            if (status_buf.empty() || (tick % 6) == 0) {
                std::wstring ch = client_ ? client_->ActiveChannel() : L"15.1";
                std::wstring hint = client_ ? client_->StatusHint() : L"";
                std::wstring sub = hint.empty()
                    ? (L"Tuning / waiting for daemon stream on channel " + ch + L"\nhttp://127.0.0.1:5004")
                    : hint;
                TsMfStreamClient::MakeStatusFrame(
                    status_buf, w, h, rgb32,
                    L"GTMEDIA HD TV Mate",
                    sub,
                    tick);
            }
            src = &status_buf;
        }

        IMediaSample* sample = nullptr;
        REFERENCE_TIME t_start = stream_time;
        REFERENCE_TIME t_stop = stream_time + frame_dur;
        if (SUCCEEDED(alloc->GetBuffer(&sample, &t_start, &t_stop, 0)) && sample) {
            BYTE* dst = nullptr;
            long cap = sample->GetSize();
            if (SUCCEEDED(sample->GetPointer(&dst)) && dst && cap >= static_cast<long>(src->size())) {
                memcpy(dst, src->data(), src->size());
                sample->SetActualDataLength(static_cast<long>(src->size()));
                sample->SetTime(&t_start, &t_stop);
                sample->SetSyncPoint(TRUE);
                sample->SetDiscontinuity(FALSE);
                rx->Receive(sample);
            }
            sample->Release();
        }

        rx->Release();
        alloc->Release();
        stream_time = t_stop;
        ++tick;
    }
    timeEndPeriod(1);
}

void GtMediaOutputPin::PushLoopAudio() {
    timeBeginPeriod(1);
    LARGE_INTEGER freq = {}, t0 = {}, now = {};
    QueryPerformanceFrequency(&freq);
    QueryPerformanceCounter(&t0);

    uint32_t ch = 2;
    {
        std::lock_guard<std::mutex> lk(mu_);
        ch = AudioChannelsForIndex(cur_fmt_idx_);
    }
    const size_t chunk_bytes = (kAudioRate * kAudioChunkMs / 1000) * (ch * (kAudioBits / 8));
    std::vector<uint8_t> pcm_buf(chunk_bytes, 0);
    REFERENCE_TIME stream_time = 0;
    const REFERENCE_TIME dur = static_cast<REFERENCE_TIME>(kAudioChunkMs) * 10000LL;

    while (streaming_.load()) {
        double target_s = static_cast<double>(stream_time) / 10000000.0;
        QueryPerformanceCounter(&now);
        double elapsed_s = static_cast<double>(now.QuadPart - t0.QuadPart) / static_cast<double>(freq.QuadPart);
        if (elapsed_s < target_s) {
            DWORD wait_ms = static_cast<DWORD>((target_s - elapsed_s) * 1000.0);
            if (wait_ms > 1) Sleep(wait_ms - 1);
            continue;
        }

        IMemAllocator* alloc = nullptr;
        IMemInputPin* rx = nullptr;
        {
            std::lock_guard<std::mutex> lk(mu_);
            if (!allocator_ || !mem_input_) break;
            alloc = allocator_;
            rx = mem_input_;
            alloc->AddRef();
            rx->AddRef();
        }

        size_t got = client_ ? client_->PopAudioPcm(pcm_buf.data(), pcm_buf.size()) : 0;
        if (got < pcm_buf.size()) {
            memset(pcm_buf.data() + got, 0, pcm_buf.size() - got);
        }

        IMediaSample* sample = nullptr;
        REFERENCE_TIME t_start = stream_time;
        REFERENCE_TIME t_stop = stream_time + dur;
        if (SUCCEEDED(alloc->GetBuffer(&sample, &t_start, &t_stop, 0)) && sample) {
            BYTE* dst = nullptr;
            long cap = sample->GetSize();
            if (SUCCEEDED(sample->GetPointer(&dst)) && dst && cap >= static_cast<long>(pcm_buf.size())) {
                memcpy(dst, pcm_buf.data(), pcm_buf.size());
                sample->SetActualDataLength(static_cast<long>(pcm_buf.size()));
                sample->SetTime(&t_start, &t_stop);
                sample->SetSyncPoint(TRUE);
                rx->Receive(sample);
            }
            sample->Release();
        }

        rx->Release();
        alloc->Release();
        stream_time = t_stop;
    }
    timeEndPeriod(1);
}

// ---------------------------------------------------------------------------
// GtMediaFilter
// ---------------------------------------------------------------------------

GtMediaFilter::GtMediaFilter(bool is_audio) : is_audio_(is_audio) {
    g_dll_refs.fetch_add(1);
    pin_ = new GtMediaOutputPin(this, is_audio);
}

GtMediaFilter::~GtMediaFilter() {
    pin_->StopStreaming();
    delete pin_;
    if (clock_) clock_->Release();
    g_dll_refs.fetch_sub(1);
}

STDMETHODIMP GtMediaFilter::QueryInterface(REFIID riid, void** ppv) {
    if (!ppv) return E_POINTER;
    if (riid == IID_IUnknown || riid == IID_IPersist || riid == IID_IMediaFilter || riid == IID_IBaseFilter) {
        *ppv = static_cast<IBaseFilter*>(this);
    } else if (riid == IID_IAMFilterMiscFlags) {
        *ppv = static_cast<IAMFilterMiscFlags*>(this);
    } else if (riid == IID_ISpecifyPropertyPages) {
        *ppv = static_cast<ISpecifyPropertyPages*>(this);
    } else {
        *ppv = nullptr;
        return E_NOINTERFACE;
    }
    AddRef();
    return S_OK;
}

STDMETHODIMP_(ULONG) GtMediaFilter::AddRef() { return refs_.fetch_add(1) + 1; }
STDMETHODIMP_(ULONG) GtMediaFilter::Release() {
    ULONG r = refs_.fetch_sub(1) - 1;
    if (r == 0) delete this;
    return r;
}

STDMETHODIMP GtMediaFilter::GetClassID(CLSID* pClsID) {
    if (!pClsID) return E_POINTER;
    *pClsID = is_audio_ ? CLSID_GtMediaAudioCapture : CLSID_GtMediaVideoCapture;
    return S_OK;
}

STDMETHODIMP GtMediaFilter::Stop() {
    pin_->StopStreaming();
    pin_->ResetAllocatorCommit();
    std::lock_guard<std::mutex> lk(mu_);
    state_ = State_Stopped;
    return S_OK;
}

STDMETHODIMP GtMediaFilter::Pause() {
    {
        std::lock_guard<std::mutex> lk(mu_);
        state_ = State_Paused;
    }
    // Returning VFW_S_CANT_CUE is standard for live capture source filters
    return VFW_S_CANT_CUE;
}

STDMETHODIMP GtMediaFilter::Run(REFERENCE_TIME) {
    {
        std::lock_guard<std::mutex> lk(mu_);
        state_ = State_Running;
    }
    pin_->StartStreaming();
    return S_OK;
}

STDMETHODIMP GtMediaFilter::GetState(DWORD, FILTER_STATE* State) {
    if (!State) return E_POINTER;
    std::lock_guard<std::mutex> lk(mu_);
    *State = state_;
    return (state_ == State_Paused) ? VFW_S_CANT_CUE : S_OK;
}

STDMETHODIMP GtMediaFilter::SetSyncSource(IReferenceClock* pClock) {
    std::lock_guard<std::mutex> lk(mu_);
    if (clock_) clock_->Release();
    clock_ = pClock;
    if (clock_) clock_->AddRef();
    return S_OK;
}

STDMETHODIMP GtMediaFilter::GetSyncSource(IReferenceClock** pClock) {
    if (!pClock) return E_POINTER;
    std::lock_guard<std::mutex> lk(mu_);
    *pClock = clock_;
    if (clock_) clock_->AddRef();
    return S_OK;
}

STDMETHODIMP GtMediaFilter::EnumPins(IEnumPins** ppEnum) {
    if (!ppEnum) return E_POINTER;
    *ppEnum = new SinglePinEnum(pin_, 0);
    return S_OK;
}

STDMETHODIMP GtMediaFilter::FindPin(LPCWSTR Id, IPin** ppPin) {
    if (!Id || !ppPin) return E_POINTER;
    const wchar_t* expect = is_audio_ ? L"AudioOut" : L"VideoOut";
    if (wcscmp(Id, expect) == 0) {
        *ppPin = pin_;
        pin_->AddRef();
        return S_OK;
    }
    *ppPin = nullptr;
    return VFW_E_NOT_FOUND;
}

STDMETHODIMP GtMediaFilter::QueryFilterInfo(FILTER_INFO* pInfo) {
    if (!pInfo) return E_POINTER;
    wcscpy_s(pInfo->achName, name_.empty() ? (is_audio_ ? kAudioName : kVideoName) : name_.c_str());
    pInfo->pGraph = graph_;
    if (graph_) graph_->AddRef();
    return S_OK;
}

STDMETHODIMP GtMediaFilter::JoinFilterGraph(IFilterGraph* pGraph, LPCWSTR pName) {
    std::lock_guard<std::mutex> lk(mu_);
    graph_ = pGraph; // Weak reference per DirectShow contract
    name_ = pName ? pName : L"";
    return S_OK;
}

STDMETHODIMP GtMediaFilter::QueryVendorInfo(LPWSTR* pVendorInfo) {
    if (!pVendorInfo) return E_POINTER;
    const wchar_t s[] = L"GTMEDIA Open Driver";
    *pVendorInfo = static_cast<LPWSTR>(CoTaskMemAlloc(sizeof(s)));
    if (!*pVendorInfo) return E_OUTOFMEMORY;
    memcpy(*pVendorInfo, s, sizeof(s));
    return S_OK;
}

STDMETHODIMP_(ULONG) GtMediaFilter::GetMiscFlags() {
    return AM_FILTER_MISC_FLAGS_IS_SOURCE;
}

STDMETHODIMP GtMediaFilter::GetPages(CAUUID* pPages) {
    if (!pPages) return E_POINTER;
    pPages->cElems = 1;
    pPages->pElems = static_cast<GUID*>(CoTaskMemAlloc(sizeof(GUID)));
    if (!pPages->pElems) return E_OUTOFMEMORY;
    pPages->pElems[0] = CLSID_GtMediaPropertyPage;
    return S_OK;
}

// ---------------------------------------------------------------------------
// DLL Exports & Registration
// ---------------------------------------------------------------------------

BOOL WINAPI DllMain(HINSTANCE hinst, DWORD reason, LPVOID) {
    if (reason == DLL_PROCESS_ATTACH) {
        g_hinst = hinst;
        DisableThreadLibraryCalls(hinst);
    }
    return TRUE;
}

STDAPI DllCanUnloadNow() {
    return (g_dll_refs.load() == 0) ? S_OK : S_FALSE;
}

STDAPI DllGetClassObject(REFCLSID rclsid, REFIID riid, void** ppv) {
    if (!ppv) return E_POINTER;
    if (rclsid == CLSID_GtMediaPropertyPage) {
        auto* fac = new PropertyPageClassFactory();
        HRESULT hr = fac->QueryInterface(riid, ppv);
        fac->Release();
        return hr;
    }
    bool is_audio = false;
    if (rclsid == CLSID_GtMediaVideoCapture) is_audio = false;
    else if (rclsid == CLSID_GtMediaAudioCapture) is_audio = true;
    else return CLASS_E_CLASSNOTAVAILABLE;

    auto* fac = new GtMediaClassFactory(is_audio);
    HRESULT hr = fac->QueryInterface(riid, ppv);
    fac->Release();
    return hr;
}

STDAPI DllRegisterServer() {
    wchar_t path[MAX_PATH] = {};
    if (!GetModuleFileNameW(g_hinst, path, MAX_PATH)) return HRESULT_FROM_WIN32(GetLastError());

    HRESULT hr = RegisterComClsid(CLSID_GtMediaVideoCapture, kVideoName, path);
    if (FAILED(hr)) return hr;
    hr = RegisterComClsid(CLSID_GtMediaAudioCapture, kAudioName, path);
    if (FAILED(hr)) return hr;
    hr = RegisterComClsid(CLSID_GtMediaPropertyPage, L"GTMEDIA Channel Picker Page", path);
    if (FAILED(hr)) return hr;

    HRESULT com_hr = CoInitialize(nullptr);
    IFilterMapper2* mapper = nullptr;
    hr = CoCreateInstance(CLSID_FilterMapper2, nullptr, CLSCTX_INPROC_SERVER, IID_PPV_ARGS(&mapper));
    if (SUCCEEDED(hr) && mapper) {
        // Video capture pin types
        REGPINTYPES vtypes[2] = {
            {&MEDIATYPE_Video, &MEDIASUBTYPE_YUY2},
            {&MEDIATYPE_Video, &MEDIASUBTYPE_RGB32},
        };
        REGFILTERPINS2 vpin = {};
        vpin.dwFlags = REG_PINFLAG_B_OUTPUT;
        vpin.cInstances = 1;
        vpin.nMediaTypes = 2;
        vpin.lpMediaType = vtypes;
        vpin.clsPinCategory = &PIN_CATEGORY_CAPTURE;

        REGFILTER2 vrf = {};
        vrf.dwVersion = 2;
        vrf.dwMerit = MERIT_DO_NOT_USE;
        vrf.cPins2 = 1;
        vrf.rgPins2 = &vpin;
        hr = mapper->RegisterFilter(CLSID_GtMediaVideoCapture, kVideoName, nullptr, &CLSID_VideoInputDeviceCategory, nullptr, &vrf);

        if (SUCCEEDED(hr)) {
            REGPINTYPES atypes[1] = {{&MEDIATYPE_Audio, &MEDIASUBTYPE_PCM}};
            REGFILTERPINS2 apin = {};
            apin.dwFlags = REG_PINFLAG_B_OUTPUT;
            apin.cInstances = 1;
            apin.nMediaTypes = 1;
            apin.lpMediaType = atypes;
            apin.clsPinCategory = &PIN_CATEGORY_CAPTURE;

            REGFILTER2 arf = {};
            arf.dwVersion = 2;
            arf.dwMerit = MERIT_DO_NOT_USE;
            arf.cPins2 = 1;
            arf.rgPins2 = &apin;
            hr = mapper->RegisterFilter(CLSID_GtMediaAudioCapture, kAudioName, nullptr, &CLSID_AudioInputDeviceCategory, nullptr, &arf);
        }
        mapper->Release();
    }
    if (SUCCEEDED(com_hr)) CoUninitialize();
    return hr;
}

STDAPI DllUnregisterServer() {
    HRESULT com_hr = CoInitialize(nullptr);
    IFilterMapper2* mapper = nullptr;
    if (SUCCEEDED(CoCreateInstance(CLSID_FilterMapper2, nullptr, CLSCTX_INPROC_SERVER, IID_PPV_ARGS(&mapper))) && mapper) {
        mapper->UnregisterFilter(&CLSID_VideoInputDeviceCategory, nullptr, CLSID_GtMediaVideoCapture);
        mapper->UnregisterFilter(&CLSID_AudioInputDeviceCategory, nullptr, CLSID_GtMediaAudioCapture);
        mapper->Release();
    }
    if (SUCCEEDED(com_hr)) CoUninitialize();
    UnregisterComClsid(CLSID_GtMediaVideoCapture);
    UnregisterComClsid(CLSID_GtMediaAudioCapture);
    UnregisterComClsid(CLSID_GtMediaPropertyPage);
    return S_OK;
}
