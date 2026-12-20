#pragma once

#include <windows.h>
#include <cstdint>
#include <string>
#include <vector>
#include <deque>
#include <map>
#include <mutex>
#include <thread>
#include <atomic>
#include <condition_variable>

#include "cea608.h"

struct AudioTrackInfo {
    uint16_t pid = 0;
    uint8_t stream_type = 0x81;
    std::string lang;
    std::string role;
    std::string codec;
};

struct DecodedVideoFrame {
    std::vector<uint8_t> data; // YUY2 (w*h*2) or RGB32 (w*h*4)
    uint32_t width = 0;
    uint32_t height = 0;
    bool is_rgb32 = false;
    int64_t pts_100ns = 0;
};

struct DecodedAudioChunk {
    std::vector<uint8_t> pcm; // 48kHz, 16-bit signed LE, stereo or 5.1
    int64_t pts_100ns = 0;
};

struct CaptureSettings {
    std::wstring base_url = L"http://127.0.0.1:5004";
    std::wstring channel = L"15.1";
    uint32_t width = 1280;
    uint32_t height = 720;
    std::wstring audio_lang;
    uint32_t audio_pid = 0;
    bool captions = false;
    int caption_channel = 1;
    bool center_captions = false;
};

CaptureSettings ReadCaptureSettings();
bool EnsureDaemonRunning(const std::wstring& base_url, uint32_t wait_ms = 6000);

// Self-contained MPEG-2 TS (file or WinHTTP live stream) -> PES -> Windows MFT decoder.
// Uses:
//   - MPEG2VideoExtension MFT / inbox H.264 Video Decoder MFT -> NV12
//   - Microsoft Video Processor MFT -> deinterlaced YUY2 / RGB32 scaled to target size
//   - Microsoft Dolby Digital Plus Decoder MFT -> 48 kHz 16-bit stereo or 5.1 PCM
class TsMfStreamClient {
public:
    enum class OutputMode { VideoOnly, AudioOnly, Both };

    TsMfStreamClient(OutputMode mode, uint32_t out_width, uint32_t out_height,
                     bool out_rgb32 = false, uint32_t out_audio_ch = 2, uint32_t target_fps = 30);
    ~TsMfStreamClient();

    TsMfStreamClient(const TsMfStreamClient&) = delete;
    TsMfStreamClient& operator=(const TsMfStreamClient&) = delete;

    bool StartLive();
    bool StartFile(const std::wstring& path);
    void Stop();

    bool GetLatestVideoFrame(std::vector<uint8_t>& out, uint32_t w, uint32_t h, bool rgb32, bool& is_live);
    size_t PopAudioPcm(uint8_t* dst, size_t max_bytes);

    uint64_t VideoFramesDecoded() const { return video_frames_decoded_.load(); }
    uint64_t VideoFramesDropped() const { return video_frames_dropped_.load(); }
    uint64_t AudioChunksDecoded() const { return audio_chunks_decoded_.load(); }
    uint32_t SourceWidth() const { return src_width_.load(); }
    uint32_t SourceHeight() const { return src_height_.load(); }
    std::wstring ActiveChannel() const;
    std::wstring StatusHint() const;
    bool CaptionsVisible() const { return cea608_.HasVisibleText(); }

    static void MakeStatusFrame(std::vector<uint8_t>& out, uint32_t w, uint32_t h, bool rgb32,
                                const std::wstring& title, const std::wstring& subtitle, uint32_t tick);

private:
    struct PesState {
        std::vector<uint8_t> buf;
        int64_t pts_100ns = 0;
        bool has_pts = false;
        bool started = false;
    };

    void WorkerLoop();
    void StreamFromHttp(const CaptureSettings& cfg);
    void StreamAtsc3Dash(const CaptureSettings& cfg, const std::wstring& mpd_url);
    void StreamAtsc3DashAudio(const CaptureSettings& cfg, const std::wstring& mpd_url);
    bool ResolveAtsc3(const CaptureSettings& cfg, bool& out_is_atsc3, bool& out_protected,
                      std::wstring& out_mpd_url, int& out_plp, std::wstring& out_name);
    void StreamFromFile(const std::wstring& path);
    void SetStatusHint(const std::wstring& hint);

    bool InitVideoPipeline(uint8_t stream_type = 0x02);
    void ReleaseVideoPipeline();
    bool InitAudioPipeline(uint8_t stream_type = 0x81);
    void ReleaseAudioPipeline();
    bool ConfigureVideoOutput(uint32_t target_w, uint32_t target_h, bool rgb32);

    void ResetDemux();
    void FeedTsBytes(const uint8_t* data, size_t len);
    void HandleTsPacket(const uint8_t* pkt);
    void ParsePatSection(const uint8_t* sec, size_t len);
    void ParsePmtSection(const uint8_t* sec, size_t len);
    void SelectAudioTrack(const std::vector<AudioTrackInfo>& tracks);
    void HandlePesPacket(uint16_t pid, const uint8_t* payload, size_t len, bool pusi);
    void FlushPes(uint16_t pid, PesState& st);

    void DecodeVideoEs(const uint8_t* es, size_t len, int64_t pts_100ns);
    void DrainVideoMft();
    void ScaleAndStoreVideo(struct IMFSample* nv12_sample, int64_t pts_100ns);
    void ScaleNv12Frame(struct IMFSample* nv12_sample, uint32_t sw, uint32_t sh,
                        uint32_t interlace_mode, int64_t pts_100ns);

    void DecodeAudioEs(const uint8_t* es, size_t len, int64_t pts_100ns);
    void DrainAudioMft();
    void StoreAudioSample(struct IMFSample* pcm_sample);

    OutputMode mode_;
    std::atomic<uint32_t> out_w_;
    std::atomic<uint32_t> out_h_;
    std::atomic<bool> out_rgb32_;
    std::atomic<uint32_t> out_audio_ch_;
    std::atomic<uint32_t> target_fps_;
    std::atomic<bool> captions_enabled_{false};
    std::atomic<bool> center_captions_{false};
    std::atomic<uint32_t> pref_audio_pid_{0};
    std::wstring pref_audio_lang_;
    std::string last_tracks_reg_;
    std::atomic<bool> stop_{false};
    std::atomic<bool> file_mode_{false};
    std::wstring file_path_;
    std::thread worker_;

    // Demux state (worker thread only)
    std::vector<uint8_t> ts_carry_;
    bool ts_synced_ = false;
    uint16_t pmt_pid_ = 0xFFFF;
    uint16_t video_pid_ = 0xFFFF;
    uint16_t audio_pid_ = 0xFFFF;
    uint8_t video_stream_type_ = 0x02;
    uint8_t audio_stream_type_ = 0x81;
    uint8_t vdec_stream_type_ = 0;
    uint8_t adec_stream_type_ = 0;
    std::vector<uint8_t> pat_sec_;
    std::vector<uint8_t> pmt_sec_;
    std::map<uint16_t, PesState> pes_;
    Cea608Decoder cea608_;
    std::wstring active_ttml_text_;

    // MF objects (worker thread only, opaque void* to keep header light)
    struct IMFTransform* vdec_ = nullptr;
    struct IMFTransform* vproc_ = nullptr;
    struct IMFTransform* adec_ = nullptr;
    struct IMFSample* vproc_out_sample_ = nullptr;
    DWORD vproc_out_bytes_ = 0;
    uint32_t vproc_in_w_ = 0;
    uint32_t vproc_in_h_ = 0;
    uint32_t vproc_in_interlace_ = 0;
    uint32_t vproc_out_w_ = 0;
    uint32_t vproc_out_h_ = 0;
    bool vproc_out_rgb32_ = false;
    uint32_t adec_channels_ = 0;
    uint32_t adec_rate_ = 0;
    uint32_t adec_bits_ = 0;
    bool adec_is_float_ = false;

    // Shared output buffers
    mutable std::mutex state_mu_;
    std::wstring active_channel_ = L"15.1";
    std::wstring status_hint_;
    std::deque<DecodedVideoFrame> video_queue_;
    std::deque<std::vector<uint8_t>> video_free_pool_;
    DecodedVideoFrame latest_video_;
    ULONGLONG last_video_tick_ = 0;
    std::deque<uint8_t> audio_fifo_;

    std::atomic<uint64_t> video_frames_decoded_{0};
    std::atomic<uint64_t> video_frames_dropped_{0};
    std::atomic<uint64_t> audio_chunks_decoded_{0};
    std::atomic<uint32_t> src_width_{0};
    std::atomic<uint32_t> src_height_{0};
};
