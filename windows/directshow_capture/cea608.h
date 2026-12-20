#pragma once

#include <array>
#include <cstdint>
#include <mutex>
#include <string>
#include <utility>
#include <vector>

struct Cea608Cell {
    wchar_t ch = L' ';
    uint8_t color = 0;   // 0=White, 1=Green, 2=Blue, 3=Cyan, 4=Red, 5=Yellow, 6=Magenta
    bool italic = false;
    bool underline = false;
};

class Cea608Decoder {
public:
    static constexpr int kRows = 15;
    static constexpr int kCols = 32;

    Cea608Decoder();

    void Reset();
    void SetTargetChannel(int ch); // 1 = CC1 (default), 2 = CC2
    int TargetChannel() const { return target_ch_; }

    void FeedPair(uint8_t raw1, uint8_t raw2);
    void FeedMpeg2UserData(const uint8_t* es, size_t len);
    void FeedH264Sei(const uint8_t* es, size_t len);

    bool HasVisibleText() const;
    std::array<std::wstring, kRows> GetDisplayedRows() const;
    uint64_t Version() const;

    // Burns visible CEA-608 rows onto a bottom-up RGB32 or top-down YUY2 frame
    // with per-cell colors, italics, underline, and optional horizontal centering.
    void RenderOverlay(uint8_t* frame, uint32_t w, uint32_t h, bool is_rgb32,
                       bool center_align = false) const;

private:
    enum class Mode { PopOn, RollUp, PaintOn };
    using Screen = std::array<std::array<Cea608Cell, kCols>, kRows>;

    void ParseGa94Payload(const uint8_t* p, size_t len, std::vector<std::pair<uint8_t, uint8_t>>* out_pairs);
    void FlushCurrentPic();
    void FlushGop();
    void PutChar(wchar_t ch);
    void HandleControl(uint8_t b1, uint8_t b2);
    void HandlePac(uint8_t b1, uint8_t b2);
    void HandleMidRow(uint8_t b2);
    void CarriageReturn();
    void ClearBuffer(Screen& buf);
    void ResetStyle();

    mutable std::mutex mu_;
    Screen displayed_{};
    Screen non_displayed_{};
    Mode mode_ = Mode::RollUp;
    int target_ch_ = 1;
    int rollup_rows_ = 3;
    int row_ = 14;
    int col_ = 0;
    uint8_t cur_color_ = 0;
    bool cur_italic_ = false;
    bool cur_underline_ = false;
    bool ch2_active_ = false;
    uint8_t last_c1_ = 0;
    uint8_t last_c2_ = 0;
    bool prev_was_ctrl_ = false;
    uint64_t version_ = 0;

    // Cross-PES MPEG-2 GOP reordering state (decode order -> display order via temporal_reference)
    bool has_cur_tr_ = false;
    uint16_t cur_tr_ = 0;
    std::vector<std::pair<uint8_t, uint8_t>> cur_pic_pairs_;
    std::vector<std::pair<uint16_t, std::vector<std::pair<uint8_t, uint8_t>>>> gop_pics_;
};
