#pragma once

#include <windows.h>
#include <dshow.h>
#include <initguid.h>
#include <atomic>
#include <cstdint>
#include <memory>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

#include "ts_mf_decoder.h"
#include "channel_page.h"

// {B6A42D31-51E7-4A89-9D82-8A13F9C01001}
DEFINE_GUID(CLSID_GtMediaVideoCapture,
    0xb6a42d31, 0x51e7, 0x4a89, 0x9d, 0x82, 0x8a, 0x13, 0xf9, 0xc0, 0x10, 0x01);

// {B6A42D31-51E7-4A89-9D82-8A13F9C01002}
DEFINE_GUID(CLSID_GtMediaAudioCapture,
    0xb6a42d31, 0x51e7, 0x4a89, 0x9d, 0x82, 0x8a, 0x13, 0xf9, 0xc0, 0x10, 0x02);

extern std::atomic<long> g_dll_refs;
extern HINSTANCE g_hinst;

void FreeMediaTypeContents(AM_MEDIA_TYPE& mt);
HRESULT CopyMediaType(AM_MEDIA_TYPE* dst, const AM_MEDIA_TYPE* src);
AM_MEDIA_TYPE* CreateMediaTypeCopy(const AM_MEDIA_TYPE* src);

class GtMediaFilter;

class GtMediaOutputPin : public IPin,
                         public IAMStreamConfig,
                         public IKsPropertySet,
                         public IAMBufferNegotiation,
                         public IQualityControl {
public:
    GtMediaOutputPin(GtMediaFilter* parent, bool is_audio);
    virtual ~GtMediaOutputPin();

    // IUnknown
    STDMETHODIMP QueryInterface(REFIID riid, void** ppv) override;
    STDMETHODIMP_(ULONG) AddRef() override;
    STDMETHODIMP_(ULONG) Release() override;

    // IPin
    STDMETHODIMP Connect(IPin* pReceivePin, const AM_MEDIA_TYPE* pmt) override;
    STDMETHODIMP ReceiveConnection(IPin* pConnector, const AM_MEDIA_TYPE* pmt) override;
    STDMETHODIMP Disconnect() override;
    STDMETHODIMP ConnectedTo(IPin** pPin) override;
    STDMETHODIMP ConnectionMediaType(AM_MEDIA_TYPE* pmt) override;
    STDMETHODIMP QueryPinInfo(PIN_INFO* pInfo) override;
    STDMETHODIMP QueryDirection(PIN_DIRECTION* pPinDir) override;
    STDMETHODIMP QueryId(LPWSTR* Id) override;
    STDMETHODIMP QueryAccept(const AM_MEDIA_TYPE* pmt) override;
    STDMETHODIMP EnumMediaTypes(IEnumMediaTypes** ppEnum) override;
    STDMETHODIMP QueryInternalConnections(IPin** apPin, ULONG* nPin) override;
    STDMETHODIMP EndOfStream() override;
    STDMETHODIMP BeginFlush() override;
    STDMETHODIMP EndFlush() override;
    STDMETHODIMP NewSegment(REFERENCE_TIME tStart, REFERENCE_TIME tStop, double dRate) override;

    // IAMStreamConfig
    STDMETHODIMP SetFormat(AM_MEDIA_TYPE* pmt) override;
    STDMETHODIMP GetFormat(AM_MEDIA_TYPE** ppmt) override;
    STDMETHODIMP GetNumberOfCapabilities(int* piCount, int* piSize) override;
    STDMETHODIMP GetStreamCaps(int iIndex, AM_MEDIA_TYPE** ppmt, BYTE* pSCC) override;

    // IKsPropertySet
    STDMETHODIMP Set(REFGUID guidPropSet, DWORD dwPropID, LPVOID pInstanceData, DWORD cbInstanceData,
                     LPVOID pPropData, DWORD cbPropData) override;
    STDMETHODIMP Get(REFGUID guidPropSet, DWORD dwPropID, LPVOID pInstanceData, DWORD cbInstanceData,
                     LPVOID pPropData, DWORD cbPropData, DWORD* pcbReturned) override;
    STDMETHODIMP QuerySupported(REFGUID guidPropSet, DWORD dwPropID, DWORD* pTypeSupport) override;

    // IAMBufferNegotiation
    STDMETHODIMP SuggestAllocatorProperties(const ALLOCATOR_PROPERTIES* pprop) override;
    STDMETHODIMP GetAllocatorProperties(ALLOCATOR_PROPERTIES* pprop) override;

    // IQualityControl
    STDMETHODIMP Notify(IBaseFilter* pSelf, Quality q) override;
    STDMETHODIMP SetSink(IQualityControl* piqc) override;

    // Lifecycle driven by parent filter
    void StartStreaming();
    void StopStreaming();
    bool IsAudio() const { return is_audio_; }
    size_t FormatCount() const;
    bool BuildFormat(int index, AM_MEDIA_TYPE** ppmt, uint32_t* out_w = nullptr, uint32_t* out_h = nullptr, bool* out_rgb32 = nullptr) const;
    void ResetAllocatorCommit();

private:
    void PushLoopVideo();
    void PushLoopAudio();
    bool MatchesSupportedType(const AM_MEDIA_TYPE* pmt, int* out_idx = nullptr) const;
    HRESULT NegotiateAllocator(IMemInputPin* rx);
    uint32_t AudioChannelsForIndex(int idx) const { return (idx == 1) ? 6u : 2u; }

    GtMediaFilter* parent_;
    bool is_audio_;
    std::atomic<long> refs_{1};

    mutable std::mutex mu_;
    IPin* connected_ = nullptr;
    IMemInputPin* mem_input_ = nullptr;
    IMemAllocator* allocator_ = nullptr;
    AM_MEDIA_TYPE cur_mt_ = {};
    int cur_fmt_idx_ = 0;
    ALLOCATOR_PROPERTIES prop_req_ = {};
    bool has_prop_req_ = false;
    IQualityControl* sink_ = nullptr;

    std::atomic<bool> streaming_{false};
    std::thread push_thread_;
    std::unique_ptr<TsMfStreamClient> client_;
};

class GtMediaFilter : public IBaseFilter,
                      public IAMFilterMiscFlags,
                      public ISpecifyPropertyPages {
public:
    explicit GtMediaFilter(bool is_audio);
    virtual ~GtMediaFilter();

    // IUnknown
    STDMETHODIMP QueryInterface(REFIID riid, void** ppv) override;
    STDMETHODIMP_(ULONG) AddRef() override;
    STDMETHODIMP_(ULONG) Release() override;

    // IPersist
    STDMETHODIMP GetClassID(CLSID* pClsID) override;

    // IMediaFilter
    STDMETHODIMP Stop() override;
    STDMETHODIMP Pause() override;
    STDMETHODIMP Run(REFERENCE_TIME tStart) override;
    STDMETHODIMP GetState(DWORD dwMilliSecsTimeout, FILTER_STATE* State) override;
    STDMETHODIMP SetSyncSource(IReferenceClock* pClock) override;
    STDMETHODIMP GetSyncSource(IReferenceClock** pClock) override;

    // IBaseFilter
    STDMETHODIMP EnumPins(IEnumPins** ppEnum) override;
    STDMETHODIMP FindPin(LPCWSTR Id, IPin** ppPin) override;
    STDMETHODIMP QueryFilterInfo(FILTER_INFO* pInfo) override;
    STDMETHODIMP JoinFilterGraph(IFilterGraph* pGraph, LPCWSTR pName) override;
    STDMETHODIMP QueryVendorInfo(LPWSTR* pVendorInfo) override;

    // IAMFilterMiscFlags
    STDMETHODIMP_(ULONG) GetMiscFlags() override;

    // ISpecifyPropertyPages
    STDMETHODIMP GetPages(CAUUID* pPages) override;

    bool IsAudio() const { return is_audio_; }
    FILTER_STATE State() const { std::lock_guard<std::mutex> lk(mu_); return state_; }
    GtMediaOutputPin* Pin() const { return pin_; }

private:
    bool is_audio_;
    std::atomic<long> refs_{1};
    mutable std::mutex mu_;
    FILTER_STATE state_ = State_Stopped;
    IReferenceClock* clock_ = nullptr;
    IFilterGraph* graph_ = nullptr;
    std::wstring name_;
    GtMediaOutputPin* pin_ = nullptr;
};
