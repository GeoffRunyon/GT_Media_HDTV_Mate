#include "cea608.h"

#include <windows.h>
#include <algorithm>
#include <cstring>

namespace {

wchar_t MapCea608Basic(uint8_t c) {
    switch (c) {
        case 0x2A: return 0x00E1; // á
        case 0x5C: return 0x00E9; // é
        case 0x5E: return 0x00ED; // í
        case 0x5F: return 0x00F3; // ó
        case 0x60: return 0x00FA; // ú
        case 0x7B: return 0x00E7; // ç
        case 0x7C: return 0x00F7; // ÷
        case 0x7D: return 0x00D1; // Ñ
        case 0x7E: return 0x00F1; // ñ
        case 0x7F: return 0x2588; // █
        default:   return static_cast<wchar_t>(c);
    }
}

wchar_t MapCea608Special(uint8_t c) {
    static const wchar_t kTbl[16] = {
        0x00AE, 0x00B0, 0x00BD, 0x00BF, 0x2122, 0x00A2, 0x00A3, 0x266A,
        0x00E0, 0x00A0, 0x00E8, 0x00E2, 0x00EA, 0x00EE, 0x00F4, 0x00FB,
    };
    return (c >= 0x30 && c <= 0x3F) ? kTbl[c - 0x30] : L' ';
}

COLORREF ColorFromCode(uint8_t code) {
    switch (code) {
        case 1: return RGB(96, 255, 96);   // Green
        case 2: return RGB(100, 175, 255); // Blue (legible on dark bar)
        case 3: return RGB(80, 255, 255);  // Cyan
        case 4: return RGB(255, 96, 96);   // Red
        case 5: return RGB(255, 240, 80);  // Yellow
        case 6: return RGB(255, 110, 255); // Magenta
        default: return RGB(255, 255, 255);// White
    }
}

int PacRowFromBytes(uint8_t b1, uint8_t b2) {
    // Normalize CC2 (0x18..0x1F) into CC1 (0x10..0x17) row range
    if (b1 >= 0x18 && b1 <= 0x1F) b1 = static_cast<uint8_t>(b1 - 0x08);
    if (b1 == 0x10) return 10;
    if (b1 == 0x11) return (b2 & 0x20) ? 1 : 0;
    if (b1 == 0x12) return (b2 & 0x20) ? 3 : 2;
    if (b1 == 0x15) return (b2 & 0x20) ? 5 : 4;
    if (b1 == 0x16) return (b2 & 0x20) ? 7 : 6;
    if (b1 == 0x17) return (b2 & 0x20) ? 9 : 8;
    if (b1 == 0x13) return (b2 & 0x20) ? 12 : 11;
    if (b1 == 0x14) return (b2 & 0x20) ? 14 : 13;
    return -1;
}

uint8_t ClampU8(int v) {
    return static_cast<uint8_t>(v < 0 ? 0 : (v > 255 ? 255 : v));
}

template <size_t N>
bool RowHasText(const std::array<Cea608Cell, N>& row) {
    for (const auto& c : row) if (c.ch != L' ') return true;
    return false;
}

struct StyledRun {
    std::wstring text;
    uint8_t color = 0;
    bool italic = false;
    bool underline = false;
};

} // namespace

Cea608Decoder::Cea608Decoder() {
    Reset();
}

void Cea608Decoder::ResetStyle() {
    cur_color_ = 0;
    cur_italic_ = false;
    cur_underline_ = false;
}

void Cea608Decoder::Reset() {
    std::lock_guard<std::mutex> lk(mu_);
    ClearBuffer(displayed_);
    ClearBuffer(non_displayed_);
    mode_ = Mode::RollUp;
    rollup_rows_ = 3;
    row_ = 14;
    col_ = 0;
    ResetStyle();
    ch2_active_ = false;
    last_c1_ = last_c2_ = 0;
    prev_was_ctrl_ = false;
    has_cur_tr_ = false;
    cur_tr_ = 0;
    cur_pic_pairs_.clear();
    gop_pics_.clear();
    ++version_;
}

void Cea608Decoder::SetTargetChannel(int ch) {
    int want = (ch == 2) ? 2 : 1;
    std::lock_guard<std::mutex> lk(mu_);
    if (target_ch_ != want) {
        target_ch_ = want;
        ClearBuffer(displayed_);
        ClearBuffer(non_displayed_);
        ResetStyle();
        ch2_active_ = false;
        ++version_;
    }
}

void Cea608Decoder::ClearBuffer(Screen& buf) {
    for (auto& r : buf) {
        for (auto& c : r) c = Cea608Cell{};
    }
}

void Cea608Decoder::FlushCurrentPic() {
    if (has_cur_tr_) {
        gop_pics_.emplace_back(cur_tr_, std::move(cur_pic_pairs_));
        cur_pic_pairs_.clear();
        has_cur_tr_ = false;
    }
}

void Cea608Decoder::FlushGop() {
    FlushCurrentPic();
    if (gop_pics_.empty()) return;
    std::stable_sort(gop_pics_.begin(), gop_pics_.end(),
                     [](const auto& a, const auto& b) { return a.first < b.first; });
    auto sorted = std::move(gop_pics_);
    gop_pics_.clear();
    for (const auto& pic : sorted) {
        for (const auto& pr : pic.second) {
            FeedPair(pr.first, pr.second);
        }
    }
}

void Cea608Decoder::CarriageReturn() {
    if (mode_ != Mode::RollUp) {
        if (row_ < kRows - 1) ++row_;
        col_ = 0;
        ResetStyle();
        return;
    }
    int top = (std::max)(0, row_ - rollup_rows_ + 1);
    for (int r = top; r < row_; ++r) {
        displayed_[r] = displayed_[r + 1];
    }
    for (auto& c : displayed_[row_]) c = Cea608Cell{};
    col_ = 0;
    ResetStyle();
    ++version_;
}

void Cea608Decoder::PutChar(wchar_t ch) {
    auto& target = (mode_ == Mode::PopOn) ? non_displayed_ : displayed_;
    if (row_ < 0 || row_ >= kRows) row_ = 14;
    if (col_ < 0) col_ = 0;
    if (col_ >= kCols) col_ = kCols - 1;
    Cea608Cell& cell = target[row_][col_];
    cell.ch = ch;
    cell.color = cur_color_;
    cell.italic = cur_italic_;
    cell.underline = cur_underline_;
    if (col_ < kCols - 1) ++col_;
    if (mode_ != Mode::PopOn) ++version_;
}

void Cea608Decoder::HandlePac(uint8_t b1, uint8_t b2) {
    int nr = PacRowFromBytes(b1, b2);
    if (nr >= 0 && nr < kRows) {
        row_ = nr;
    }
    cur_underline_ = (b2 & 0x01) != 0;
    if (b2 & 0x10) {
        // Indent PAC: resets to white non-italic
        col_ = ((b2 >> 1) & 0x07) * 4;
        cur_color_ = 0;
        cur_italic_ = false;
    } else {
        col_ = 0;
        uint8_t attr = (b2 >> 1) & 0x07;
        if (attr == 7) {
            cur_color_ = 0;
            cur_italic_ = true;
        } else {
            cur_color_ = attr;
            cur_italic_ = false;
        }
    }
}

void Cea608Decoder::HandleMidRow(uint8_t b2) {
    // Mid-row code occupies 1 space and updates style for following characters
    PutChar(L' ');
    cur_underline_ = (b2 & 0x01) != 0;
    uint8_t attr = (b2 >> 1) & 0x07;
    if (attr == 7) {
        cur_italic_ = true;
    } else {
        cur_color_ = attr;
        cur_italic_ = false;
    }
}

void Cea608Decoder::HandleControl(uint8_t b1, uint8_t b2) {
    bool is_ch2 = (b1 >= 0x18 && b1 <= 0x1F);
    ch2_active_ = is_ch2;
    if ((target_ch_ == 2) != is_ch2) return;

    // Normalize CC2 control bytes (0x18..0x1F) into CC1 range (0x10..0x17)
    uint8_t nb1 = is_ch2 ? static_cast<uint8_t>(b1 - 0x08) : b1;

    if (nb1 == 0x14 && b2 >= 0x20 && b2 <= 0x2F) {
        switch (b2) {
            case 0x20: // RCL - Resume Caption Loading (Pop-On)
                mode_ = Mode::PopOn;
                return;
            case 0x21: // BS - Backspace
                if (col_ > 0) {
                    --col_;
                    auto& t = (mode_ == Mode::PopOn) ? non_displayed_ : displayed_;
                    t[row_][col_] = Cea608Cell{};
                    if (mode_ != Mode::PopOn) ++version_;
                }
                return;
            case 0x24: // DER - Delete to End of Row
                {
                    auto& t = (mode_ == Mode::PopOn) ? non_displayed_ : displayed_;
                    for (int c = col_; c < kCols; ++c) t[row_][c] = Cea608Cell{};
                    if (mode_ != Mode::PopOn) ++version_;
                }
                return;
            case 0x25: case 0x26: case 0x27: // RU2/RU3/RU4
                mode_ = Mode::RollUp;
                rollup_rows_ = (b2 - 0x25) + 2;
                if (row_ < rollup_rows_ - 1) row_ = 14;
                col_ = 0;
                ResetStyle();
                return;
            case 0x29: // RDC - Resume Direct Captioning (Paint-On)
                mode_ = Mode::PaintOn;
                return;
            case 0x2C: // EDM - Erase Displayed Memory
                ClearBuffer(displayed_);
                ++version_;
                return;
            case 0x2D: // CR - Carriage Return
                CarriageReturn();
                return;
            case 0x2E: // ENM - Erase Non-Displayed Memory
                ClearBuffer(non_displayed_);
                return;
            case 0x2F: // EOC - End of Caption (flip Pop-On buffers)
                displayed_.swap(non_displayed_);
                mode_ = Mode::PopOn;
                ResetStyle();
                ++version_;
                return;
            default:
                return;
        }
    }
    if (nb1 == 0x17 && b2 >= 0x21 && b2 <= 0x23) {
        col_ = (std::min)(kCols - 1, col_ + static_cast<int>(b2 - 0x20));
        return;
    }
    if (nb1 == 0x11 && b2 >= 0x30 && b2 <= 0x3F) {
        PutChar(MapCea608Special(b2));
        return;
    }
    if (nb1 == 0x11 && b2 >= 0x20 && b2 <= 0x2F) {
        HandleMidRow(b2);
        return;
    }
    if (nb1 >= 0x10 && nb1 <= 0x17 && b2 >= 0x40 && b2 <= 0x7F) {
        HandlePac(b1, b2);
        return;
    }
}

void Cea608Decoder::FeedPair(uint8_t raw1, uint8_t raw2) {
    uint8_t b1 = raw1 & 0x7F;
    uint8_t b2 = raw2 & 0x7F;
    if (b1 == 0 && b2 == 0) return;

    std::lock_guard<std::mutex> lk(mu_);
    if (b1 >= 0x10 && b1 <= 0x1F) {
        if (prev_was_ctrl_ && b1 == last_c1_ && b2 == last_c2_) {
            prev_was_ctrl_ = false;
            return;
        }
        prev_was_ctrl_ = true;
        last_c1_ = b1;
        last_c2_ = b2;
        HandleControl(b1, b2);
        return;
    }
    prev_was_ctrl_ = false;
    if ((target_ch_ == 2) != ch2_active_) return;
    if (b1 >= 0x20) PutChar(MapCea608Basic(b1));
    if (b2 >= 0x20) PutChar(MapCea608Basic(b2));
}

void Cea608Decoder::ParseGa94Payload(const uint8_t* p, size_t len,
                                     std::vector<std::pair<uint8_t, uint8_t>>* out_pairs) {
    if (len < 7) return;
    if (p[0] != 'G' || p[1] != 'A' || p[2] != '9' || p[3] != '4') return;
    if (p[4] != 0x03) return;
    uint8_t flags = p[5];
    if ((flags & 0x40) == 0) return;
    size_t cc_count = flags & 0x1F;
    size_t off = 7;
    for (size_t i = 0; i < cc_count && off + 3 <= len; ++i, off += 3) {
        uint8_t cf = p[off];
        bool valid = (cf & 0x04) != 0;
        uint8_t cc_type = cf & 0x03;
        if (valid && cc_type == 0) {
            if (out_pairs) {
                out_pairs->emplace_back(p[off + 1], p[off + 2]);
            } else {
                FeedPair(p[off + 1], p[off + 2]);
            }
        }
    }
}

void Cea608Decoder::FeedMpeg2UserData(const uint8_t* es, size_t len) {
    if (!es || len < 6) return;
    size_t i = 0;
    while (i + 4 <= len) {
        if (es[i] == 0x00 && es[i + 1] == 0x00 && es[i + 2] == 0x01) {
            uint8_t sc = es[i + 3];
            if (sc == 0xB8) {
                FlushGop();
                i += 4;
                continue;
            }
            if (sc == 0x00 && i + 6 <= len) {
                FlushCurrentPic();
                if (gop_pics_.size() >= 64) FlushGop();
                cur_tr_ = static_cast<uint16_t>((es[i + 4] << 2) | (es[i + 5] >> 6));
                has_cur_tr_ = true;
                i += 6;
                continue;
            }
            if (sc == 0xB2) {
                size_t start = i + 4;
                size_t end = start;
                bool found_next = false;
                while (end + 3 <= len) {
                    if (es[end] == 0x00 && es[end + 1] == 0x00 && es[end + 2] == 0x01) {
                        found_next = true;
                        break;
                    }
                    ++end;
                }
                if (!found_next) end = len;
                if (end > start) {
                    ParseGa94Payload(es + start, end - start, has_cur_tr_ ? &cur_pic_pairs_ : nullptr);
                }
                i = end;
                continue;
            }
            i += 4;
        } else {
            ++i;
        }
    }
}

void Cea608Decoder::FeedH264Sei(const uint8_t* es, size_t len) {
    if (!es || len < 14) return;
    size_t i = 0;
    while (i + 4 < len) {
        size_t sc = 0;
        if (es[i] == 0 && es[i + 1] == 0 && es[i + 2] == 1) sc = 3;
        else if (i + 4 < len && es[i] == 0 && es[i + 1] == 0 && es[i + 2] == 0 && es[i + 3] == 1) sc = 4;
        if (!sc) { ++i; continue; }
        size_t nstart = i + sc;
        size_t nend = nstart;
        bool found_next = false;
        while (nend + 3 <= len) {
            if (es[nend] == 0 && es[nend + 1] == 0 &&
                (es[nend + 2] == 1 || (nend + 3 < len && es[nend + 2] == 0 && es[nend + 3] == 1))) {
                found_next = true;
                break;
            }
            ++nend;
        }
        if (!found_next) nend = len;
        if (nstart < nend && (es[nstart] & 0x1F) == 6) {
            std::vector<uint8_t> rbsp;
            rbsp.reserve(nend - nstart);
            for (size_t k = nstart + 1; k < nend; ++k) {
                if (k + 2 < nend && es[k] == 0 && es[k + 1] == 0 && es[k + 2] == 3) {
                    rbsp.push_back(0);
                    rbsp.push_back(0);
                    k += 2;
                } else {
                    rbsp.push_back(es[k]);
                }
            }
            size_t p = 0;
            while (p + 2 < rbsp.size()) {
                uint32_t ptype = 0, psize = 0;
                while (p < rbsp.size() && rbsp[p] == 0xFF) { ptype += 255; ++p; }
                if (p >= rbsp.size()) break;
                ptype += rbsp[p++];
                while (p < rbsp.size() && rbsp[p] == 0xFF) { psize += 255; ++p; }
                if (p >= rbsp.size()) break;
                psize += rbsp[p++];
                if (p + psize > rbsp.size()) break;
                if (ptype == 4 && psize >= 10 && rbsp[p] == 0xB5 && rbsp[p + 1] == 0x00 && rbsp[p + 2] == 0x31) {
                    ParseGa94Payload(&rbsp[p + 3], psize - 3, nullptr);
                }
                p += psize;
            }
        }
        i = nend;
    }
}

bool Cea608Decoder::HasVisibleText() const {
    std::lock_guard<std::mutex> lk(mu_);
    for (const auto& r : displayed_) {
        if (RowHasText(r)) return true;
    }
    return false;
}

std::array<std::wstring, Cea608Decoder::kRows> Cea608Decoder::GetDisplayedRows() const {
    std::lock_guard<std::mutex> lk(mu_);
    std::array<std::wstring, kRows> out;
    for (int r = 0; r < kRows; ++r) {
        out[r].resize(kCols);
        for (int c = 0; c < kCols; ++c) out[r][c] = displayed_[r][c].ch;
    }
    return out;
}

uint64_t Cea608Decoder::Version() const {
    std::lock_guard<std::mutex> lk(mu_);
    return version_;
}

void Cea608Decoder::RenderOverlay(uint8_t* frame, uint32_t w, uint32_t h, bool is_rgb32,
                                  bool center_align) const {
    if (!frame || w < 160 || h < 120) return;
    Screen snap;
    bool any = false;
    {
        std::lock_guard<std::mutex> lk(mu_);
        snap = displayed_;
        for (const auto& r : snap) {
            if (RowHasText(r)) { any = true; break; }
        }
    }
    if (!any) return;

    int row_h = (std::max)(18, static_cast<int>(h / 20));
    int font_h = (row_h * 74) / 100;
    int top_margin = static_cast<int>(h / 12);
    int left_margin = static_cast<int>(w / 10);

    HDC hdc = CreateCompatibleDC(nullptr);
    HFONT fonts[4] = {}; // bit 0 = italic, bit 1 = underline
    for (int m = 0; m < 4; ++m) {
        fonts[m] = CreateFontW(-font_h, 0, 0, 0, FW_BOLD,
                               (m & 1) ? TRUE : FALSE, (m & 2) ? TRUE : FALSE, FALSE,
                               DEFAULT_CHARSET, OUT_DEFAULT_PRECIS, CLIP_DEFAULT_PRECIS,
                               ANTIALIASED_QUALITY, FIXED_PITCH | FF_MODERN, L"Consolas");
    }
    HGDIOBJ old_f = SelectObject(hdc, fonts[0]);

    for (int r = 0; r < kRows; ++r) {
        if (!RowHasText(snap[r])) continue;
        int a = 0, b = kCols - 1;
        while (a < kCols && snap[r][a].ch == L' ') ++a;
        while (b > a && snap[r][b].ch == L' ') --b;
        if (b < a) continue;

        // Group contiguous cells with identical style (color/italic/underline)
        std::vector<StyledRun> runs;
        for (int c = a; c <= b; ++c) {
            const auto& cell = snap[r][c];
            if (!runs.empty() && runs.back().color == cell.color &&
                runs.back().italic == cell.italic && runs.back().underline == cell.underline) {
                runs.back().text.push_back(cell.ch);
            } else {
                StyledRun sr;
                sr.text.push_back(cell.ch);
                sr.color = cell.color;
                sr.italic = cell.italic;
                sr.underline = cell.underline;
                runs.push_back(std::move(sr));
            }
        }

        int total_tw = 0;
        std::vector<int> run_ws;
        run_ws.reserve(runs.size());
        for (const auto& sr : runs) {
            int fidx = (sr.italic ? 1 : 0) | (sr.underline ? 2 : 0);
            SelectObject(hdc, fonts[fidx]);
            SIZE sz = {};
            GetTextExtentPoint32W(hdc, sr.text.c_str(), static_cast<int>(sr.text.size()), &sz);
            run_ws.push_back(sz.cx);
            total_tw += sz.cx;
        }

        int pad_x = 12;
        int bw = (std::min)(static_cast<int>(w) - 16, total_tw + pad_x * 2);
        int bh = (std::min)(static_cast<int>(h) - 8, row_h);
        if (bw <= 4 || bh <= 4) continue;

        int dst_x = 8;
        if (center_align) {
            dst_x = (static_cast<int>(w) - bw) / 2;
        } else {
            int char_w = static_cast<int>((w - 2 * left_margin) / kCols);
            dst_x = (std::min)(static_cast<int>(w) - bw - 8, left_margin + a * char_w);
            if (dst_x < 8) dst_x = 8;
        }
        int dst_y = top_margin + r * row_h;
        if (dst_y + bh > static_cast<int>(h) - 8) dst_y = static_cast<int>(h) - bh - 8;

        BITMAPINFO bi = {};
        bi.bmiHeader.biSize = sizeof(BITMAPINFOHEADER);
        bi.bmiHeader.biWidth = bw;
        bi.bmiHeader.biHeight = -bh;
        bi.bmiHeader.biPlanes = 1;
        bi.bmiHeader.biBitCount = 32;
        bi.bmiHeader.biCompression = BI_RGB;
        void* bits = nullptr;
        HBITMAP bmp = CreateDIBSection(hdc, &bi, DIB_RGB_COLORS, &bits, nullptr, 0);
        if (!bmp || !bits) {
            if (bmp) DeleteObject(bmp);
            continue;
        }
        HGDIOBJ old_b = SelectObject(hdc, bmp);
        RECT rc = {0, 0, bw, bh};
        HBRUSH black = CreateSolidBrush(RGB(0, 0, 0));
        FillRect(hdc, &rc, black);
        DeleteObject(black);
        SetBkMode(hdc, TRANSPARENT);

        int pen_x = (bw - total_tw) / 2;
        if (pen_x < 2) pen_x = 2;
        for (size_t ri = 0; ri < runs.size(); ++ri) {
            const auto& sr = runs[ri];
            int fidx = (sr.italic ? 1 : 0) | (sr.underline ? 2 : 0);
            SelectObject(hdc, fonts[fidx]);
            SetTextColor(hdc, ColorFromCode(sr.color));
            RECT tr = {pen_x, 0, pen_x + run_ws[ri] + 6, bh};
            DrawTextW(hdc, sr.text.c_str(), static_cast<int>(sr.text.size()), &tr,
                      DT_LEFT | DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX);
            pen_x += run_ws[ri];
        }
        GdiFlush();

        const uint8_t* src_bits = static_cast<const uint8_t*>(bits);
        if (is_rgb32) {
            for (int y = 0; y < bh; ++y) {
                int fy = static_cast<int>(h) - 1 - (dst_y + y);
                if (fy < 0 || fy >= static_cast<int>(h)) continue;
                uint8_t* dst = frame + static_cast<size_t>(fy) * w * 4 + static_cast<size_t>(dst_x) * 4;
                const uint8_t* src = src_bits + static_cast<size_t>(y) * bw * 4;
                for (int x = 0; x < bw; ++x) {
                    int b0 = src[x * 4 + 0], g0 = src[x * 4 + 1], r0 = src[x * 4 + 2];
                    if (r0 > 24 || g0 > 24 || b0 > 24) {
                        dst[x * 4 + 0] = static_cast<uint8_t>(b0);
                        dst[x * 4 + 1] = static_cast<uint8_t>(g0);
                        dst[x * 4 + 2] = static_cast<uint8_t>(r0);
                    } else {
                        dst[x * 4 + 0] = static_cast<uint8_t>(dst[x * 4 + 0] / 3);
                        dst[x * 4 + 1] = static_cast<uint8_t>(dst[x * 4 + 1] / 3);
                        dst[x * 4 + 2] = static_cast<uint8_t>(dst[x * 4 + 2] / 3);
                    }
                }
            }
        } else {
            int x0 = dst_x & ~1;
            int pw = bw & ~1;
            for (int y = 0; y < bh; ++y) {
                int fy = dst_y + y;
                if (fy < 0 || fy >= static_cast<int>(h)) continue;
                uint8_t* dst = frame + static_cast<size_t>(fy) * w * 2 + static_cast<size_t>(x0) * 2;
                const uint8_t* src = src_bits + static_cast<size_t>(y) * bw * 4;
                for (int x = 0; x + 1 < pw; x += 2) {
                    int b0 = src[x * 4 + 0], g0 = src[x * 4 + 1], r0 = src[x * 4 + 2];
                    int b1 = src[x * 4 + 4], g1 = src[x * 4 + 5], r1 = src[x * 4 + 6];
                    bool lit0 = (r0 > 24 || g0 > 24 || b0 > 24);
                    bool lit1 = (r1 > 24 || g1 > 24 || b1 > 24);
                    if (lit0) dst[x * 2 + 0] = ClampU8(((66 * r0 + 129 * g0 + 25 * b0 + 128) >> 8) + 16);
                    else dst[x * 2 + 0] = ClampU8(dst[x * 2 + 0] / 3 + 11);
                    if (lit1) dst[x * 2 + 2] = ClampU8(((66 * r1 + 129 * g1 + 25 * b1 + 128) >> 8) + 16);
                    else dst[x * 2 + 2] = ClampU8(dst[x * 2 + 2] / 3 + 11);
                    if (lit0 || lit1) {
                        int ar = lit0 && lit1 ? ((r0 + r1) >> 1) : (lit0 ? r0 : r1);
                        int ag = lit0 && lit1 ? ((g0 + g1) >> 1) : (lit0 ? g0 : g1);
                        int ab = lit0 && lit1 ? ((b0 + b1) >> 1) : (lit0 ? b0 : b1);
                        dst[x * 2 + 1] = ClampU8(((-38 * ar - 74 * ag + 112 * ab + 128) >> 8) + 128);
                        dst[x * 2 + 3] = ClampU8(((112 * ar - 94 * ag - 18 * ab + 128) >> 8) + 128);
                    }
                }
            }
        }
        SelectObject(hdc, old_b);
        DeleteObject(bmp);
    }

    SelectObject(hdc, old_f);
    for (int m = 0; m < 4; ++m) DeleteObject(fonts[m]);
    DeleteDC(hdc);
}
