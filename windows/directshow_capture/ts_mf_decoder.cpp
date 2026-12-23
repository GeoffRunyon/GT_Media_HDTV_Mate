#include "ts_mf_decoder.h"

#include <winhttp.h>
#include <shlwapi.h>
#include <mfapi.h>
#include <mfidl.h>
#include <mfreadwrite.h>
#include <mftransform.h>
#include <mferror.h>
#include <initguid.h>
#include <algorithm>
#include <cstring>
#include <cstdio>
#include <cstdlib>
#include <set>

#pragma comment(lib, "winhttp.lib")
#pragma comment(lib, "shlwapi.lib")
#pragma comment(lib, "mfplat.lib")
#pragma comment(lib, "mfreadwrite.lib")
#pragma comment(lib, "mfuuid.lib")
#pragma comment(lib, "ole32.lib")
#pragma comment(lib, "advapi32.lib")
#pragma comment(lib, "user32.lib")
#pragma comment(lib, "gdi32.lib")

namespace {

constexpr size_t kTsPkt = 188;
constexpr size_t kMaxAudioFifoBytes = 48000 * 12 * 2; // 2s max (up to 6ch 16-bit PCM)
constexpr wchar_t kRegPath[] = L"Software\\GTMediaHDTVMate";

// Microsoft Dolby Digital Plus Decoder MFT {0C0EA61D-74FB-449B-8CA4-1DDF1BA9AA47}
DEFINE_GUID(CLSID_MSDDPlusMFT_Local, 0x0c0ea61d, 0x74fb, 0x449b, 0x8c, 0xa4, 0x1d, 0xdf, 0x1b, 0xa9, 0xaa, 0x47);
// Microsoft Video Processor MFT {88753B26-5B24-49BD-B2E7-0C445C78C982}
DEFINE_GUID(CLSID_MSVideoProcMFT_Local, 0x88753b26, 0x5b24, 0x49bd, 0xb2, 0xe7, 0x0c, 0x44, 0x5c, 0x78, 0xc9, 0x82);

std::wstring ReadRegString(HKEY root, const wchar_t* subkey, const wchar_t* name, const std::wstring& def) {
    HKEY hk = nullptr;
    if (RegOpenKeyExW(root, subkey, 0, KEY_READ, &hk) != ERROR_SUCCESS) return def;
    wchar_t buf[256] = {};
    DWORD type = 0, cb = sizeof(buf) - sizeof(wchar_t);
    std::wstring out = def;
    if (RegQueryValueExW(hk, name, nullptr, &type, reinterpret_cast<BYTE*>(buf), &cb) == ERROR_SUCCESS &&
        (type == REG_SZ || type == REG_EXPAND_SZ)) {
        out = buf;
    }
    RegCloseKey(hk);
    return out;
}

uint32_t ReadRegDword(HKEY root, const wchar_t* subkey, const wchar_t* name, uint32_t def) {
    HKEY hk = nullptr;
    if (RegOpenKeyExW(root, subkey, 0, KEY_READ, &hk) != ERROR_SUCCESS) return def;
    DWORD type = 0, val = def, cb = sizeof(val);
    if (RegQueryValueExW(hk, name, nullptr, &type, reinterpret_cast<BYTE*>(&val), &cb) == ERROR_SUCCESS && type == REG_DWORD) {
        def = val;
    }
    RegCloseKey(hk);
    return def;
}

int64_t ParsePts100ns(const uint8_t* p) {
    uint64_t pts = (uint64_t((p[0] >> 1) & 0x07) << 30) |
                   (uint64_t(p[1]) << 22) |
                   (uint64_t((p[2] >> 1) & 0x7F) << 15) |
                   (uint64_t(p[3]) << 7) |
                   uint64_t((p[4] >> 1) & 0x7F);
    // 90 kHz -> 10 MHz (100 ns units): * 1000 / 9
    return static_cast<int64_t>((pts * 1000ULL) / 9ULL);
}

uint8_t ClampU8(int v) {
    if (v < 0) return 0;
    if (v > 255) return 255;
    return static_cast<uint8_t>(v);
}

void BgrxToYuy2(const uint8_t* bgrx, uint32_t w, uint32_t h, uint8_t* yuy2) {
    for (uint32_t y = 0; y < h; ++y) {
        const uint8_t* row = bgrx + static_cast<size_t>(y) * w * 4;
        uint8_t* out = yuy2 + static_cast<size_t>(y) * w * 2;
        for (uint32_t x = 0; x + 1 < w; x += 2) {
            int b0 = row[x * 4 + 0], g0 = row[x * 4 + 1], r0 = row[x * 4 + 2];
            int b1 = row[x * 4 + 4], g1 = row[x * 4 + 5], r1 = row[x * 4 + 6];
            int y0 = ((66 * r0 + 129 * g0 + 25 * b0 + 128) >> 8) + 16;
            int y1 = ((66 * r1 + 129 * g1 + 25 * b1 + 128) >> 8) + 16;
            int r = (r0 + r1) >> 1, g = (g0 + g1) >> 1, b = (b0 + b1) >> 1;
            int u = ((-38 * r - 74 * g + 112 * b + 128) >> 8) + 128;
            int v = ((112 * r - 94 * g - 18 * b + 128) >> 8) + 128;
            out[x * 2 + 0] = ClampU8(y0);
            out[x * 2 + 1] = ClampU8(u);
            out[x * 2 + 2] = ClampU8(y1);
            out[x * 2 + 3] = ClampU8(v);
        }
    }
}

bool ParseHttpUrl(const std::wstring& url, std::wstring& host, INTERNET_PORT& port, std::wstring& base_path) {
    URL_COMPONENTSW uc = {};
    uc.dwStructSize = sizeof(uc);
    wchar_t host_buf[256] = {};
    wchar_t path_buf[256] = {};
    uc.lpszHostName = host_buf;
    uc.dwHostNameLength = 255;
    uc.lpszUrlPath = path_buf;
    uc.dwUrlPathLength = 255;
    if (!WinHttpCrackUrl(url.c_str(), static_cast<DWORD>(url.size()), 0, &uc)) return false;
    host = host_buf;
    port = uc.nPort;
    base_path = path_buf;
    while (!base_path.empty() && base_path.back() == L'/') base_path.pop_back();
    return true;
}

bool CreateSampleFromBytes(const uint8_t* data, size_t len, int64_t pts_100ns, IMFSample** out_sample) {
    IMFMediaBuffer* buf = nullptr;
    if (FAILED(MFCreateMemoryBuffer(static_cast<DWORD>(len), &buf))) return false;
    BYTE* dst = nullptr;
    if (FAILED(buf->Lock(&dst, nullptr, nullptr))) {
        buf->Release();
        return false;
    }
    memcpy(dst, data, len);
    buf->Unlock();
    buf->SetCurrentLength(static_cast<DWORD>(len));

    IMFSample* sample = nullptr;
    if (FAILED(MFCreateSample(&sample))) {
        buf->Release();
        return false;
    }
    sample->AddBuffer(buf);
    buf->Release();
    if (pts_100ns > 0) {
        sample->SetSampleTime(pts_100ns);
    }
    *out_sample = sample;
    return true;
}

bool CreateSampleWithCapacity(DWORD capacity, IMFSample** out_sample) {
    IMFMediaBuffer* buf = nullptr;
    if (FAILED(MFCreateMemoryBuffer(capacity, &buf))) return false;
    IMFSample* sample = nullptr;
    if (FAILED(MFCreateSample(&sample))) {
        buf->Release();
        return false;
    }
    sample->AddBuffer(buf);
    buf->Release();
    *out_sample = sample;
    return true;
}

bool HttpGetBytes(const std::wstring& full_url, std::vector<uint8_t>& out_body, DWORD timeout_ms = 5000) {
    out_body.clear();
    URL_COMPONENTSW uc = {};
    uc.dwStructSize = sizeof(uc);
    wchar_t host[256] = {};
    wchar_t path[1024] = {};
    uc.lpszHostName = host;
    uc.dwHostNameLength = 255;
    uc.lpszUrlPath = path;
    uc.dwUrlPathLength = 1023;
    if (!WinHttpCrackUrl(full_url.c_str(), static_cast<DWORD>(full_url.size()), 0, &uc)) return false;

    HINTERNET sess = WinHttpOpen(L"GTMediaDirectShow/1.0", WINHTTP_ACCESS_TYPE_NO_PROXY, nullptr, nullptr, 0);
    if (!sess) return false;
    WinHttpSetTimeouts(sess, 2500, 2500, timeout_ms, timeout_ms);
    HINTERNET conn = WinHttpConnect(sess, host, uc.nPort, 0);
    if (!conn) { WinHttpCloseHandle(sess); return false; }
    DWORD flags = (uc.nScheme == INTERNET_SCHEME_HTTPS) ? WINHTTP_FLAG_SECURE : 0;
    HINTERNET req = WinHttpOpenRequest(conn, L"GET", path, nullptr, WINHTTP_NO_REFERER,
                                       WINHTTP_DEFAULT_ACCEPT_TYPES, flags);
    bool ok = false;
    if (req) {
        if (WinHttpSendRequest(req, WINHTTP_NO_ADDITIONAL_HEADERS, 0, nullptr, 0, 0, 0) &&
            WinHttpReceiveResponse(req, nullptr)) {
            DWORD status = 0, cb = sizeof(status);
            WinHttpQueryHeaders(req, WINHTTP_QUERY_STATUS_CODE | WINHTTP_QUERY_FLAG_NUMBER, nullptr, &status, &cb, nullptr);
            if (status == 200) {
                uint8_t buf[16384];
                DWORD got = 0;
                while (out_body.size() < 48 * 1024 * 1024 && WinHttpReadData(req, buf, sizeof(buf), &got) && got > 0) {
                    out_body.insert(out_body.end(), buf, buf + got);
                }
                ok = !out_body.empty();
            }
        }
        WinHttpCloseHandle(req);
    }
    WinHttpCloseHandle(conn);
    WinHttpCloseHandle(sess);
    return ok;
}

std::wstring Utf8ToWideLocal(const std::string& s) {
    if (s.empty()) return L"";
    int n = MultiByteToWideChar(CP_UTF8, 0, s.c_str(), static_cast<int>(s.size()), nullptr, 0);
    if (n <= 0) return L"";
    std::wstring out(n, L'\0');
    MultiByteToWideChar(CP_UTF8, 0, s.c_str(), static_cast<int>(s.size()), out.data(), n);
    return out;
}

std::string JsonFieldStr(const std::string& obj, const char* key) {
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
        if (c == '\\' && pos < obj.size()) out.push_back(obj[pos++]);
        else if (c == '"') break;
        else out.push_back(c);
    }
    return out;
}

std::string JsonFieldTok(const std::string& obj, const char* key) {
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

std::string XmlAttr(const std::string& tag, const char* attr) {
    std::string needle = std::string(attr) + "=\"";
    size_t pos = tag.find(needle);
    if (pos == std::string::npos) return "";
    pos += needle.size();
    size_t end = tag.find('"', pos);
    if (end == std::string::npos) return "";
    return tag.substr(pos, end - pos);
}

void ReplaceAll(std::string& s, const std::string& from, const std::string& to) {
    size_t p = 0;
    while ((p = s.find(from, p)) != std::string::npos) {
        s.replace(p, from.size(), to);
        p += to.size();
    }
}

struct DashSegment {
    uint64_t key = 0;        // $Time$ or $Number$
    uint64_t duration = 0;
    std::string explicit_url; // used for <SegmentList> / <SegmentBase>
};

struct DashTrackPlan {
    std::string base_url;
    std::string init_tpl;
    std::string media_tpl;
    std::string rep_id;
    std::string lang;
    bool uses_number = false;
    uint64_t timescale = 1;
    std::vector<DashSegment> segments;
};

struct TtmlCue {
    double begin_s = 0.0;
    double end_s = 0.0;
    std::wstring text;
};

// Shared A/V sync anchor across VideoOnly and AudioOnly pins for the same ATSC 3.0 channel
std::mutex g_atsc3_sync_mu;
std::wstring g_atsc3_sync_ch;
uint64_t g_atsc3_sync_key = 0;
ULONGLONG g_atsc3_sync_tick = 0;

std::string FormatDashTemplate(const std::string& tpl, const std::string& rep_id,
                               uint64_t time_or_num, bool is_number) {
    std::string out = tpl;
    ReplaceAll(out, "$RepresentationID$", rep_id);
    if (is_number) {
        ReplaceAll(out, "$Number$", std::to_string(time_or_num));
        size_t pos = out.find("$Number%");
        if (pos != std::string::npos) {
            size_t end = out.find('$', pos + 8);
            if (end != std::string::npos) {
                std::string fmt = out.substr(pos + 7, end - (pos + 7)); // e.g. %05d
                char buf[64] = {};
                if (fmt.find('d') != std::string::npos || fmt.find('u') != std::string::npos) {
                    snprintf(buf, sizeof(buf), fmt.c_str(), static_cast<unsigned long long>(time_or_num));
                    out.replace(pos, end - pos + 1, buf);
                }
            }
        }
    } else {
        ReplaceAll(out, "$Time$", std::to_string(time_or_num));
    }
    return out;
}

std::string ResolveBaseUrl(const std::string& scope_xml, const std::string& fallback_base) {
    size_t b1 = scope_xml.find("<BaseURL>");
    size_t b2 = (b1 != std::string::npos) ? scope_xml.find("</BaseURL>", b1 + 9) : std::string::npos;
    if (b1 == std::string::npos || b2 == std::string::npos) return fallback_base;
    std::string raw = scope_xml.substr(b1 + 9, b2 - (b1 + 9));
    if (raw.find("://") != std::string::npos) return raw;
    return fallback_base + raw;
}

double ParseTtmlTimeS(const std::string& s) {
    // Supports HH:MM:SS.mmm or 12.34s
    int h = 0, m = 0;
    double sec = 0.0;
    if (sscanf_s(s.c_str(), "%d:%d:%lf", &h, &m, &sec) == 3) {
        return h * 3600.0 + m * 60.0 + sec;
    }
    if (!s.empty() && s.back() == 's') {
        return std::atof(s.c_str());
    }
    return 0.0;
}

std::vector<TtmlCue> ParseTtmlCues(const std::vector<uint8_t>& raw) {
    std::vector<TtmlCue> cues;
    if (raw.empty()) return cues;
    std::string xml(raw.begin(), raw.end());
    // If fMP4-wrapped, jump directly to "<tt" root element inside mdat
    size_t tt_pos = xml.find("<tt");
    if (tt_pos == std::string::npos) return cues;
    size_t p = tt_pos;
    while ((p = xml.find("<p ", p)) != std::string::npos) {
        size_t tag_end = xml.find('>', p);
        size_t close_p = (tag_end != std::string::npos) ? xml.find("</p>", tag_end) : std::string::npos;
        if (tag_end == std::string::npos || close_p == std::string::npos) break;
        std::string ptag = xml.substr(p, tag_end - p + 1);
        std::string body = xml.substr(tag_end + 1, close_p - (tag_end + 1));
        // Strip inline XML tags (<br/> -> space, <span> -> stripped)
        std::string plain;
        bool in_tag = false;
        for (char c : body) {
            if (c == '<') { in_tag = true; plain.push_back(' '); }
            else if (c == '>') { in_tag = false; }
            else if (!in_tag) { plain.push_back(c); }
        }
        ReplaceAll(plain, "&amp;", "&");
        ReplaceAll(plain, "&apos;", "'");
        ReplaceAll(plain, "&quot;", "\"");
        ReplaceAll(plain, "&lt;", "<");
        ReplaceAll(plain, "&gt;", ">");
        // Collapse whitespace
        std::string clean;
        bool prev_sp = true;
        for (char c : plain) {
            if (c == ' ' || c == '\t' || c == '\r' || c == '\n') {
                if (!prev_sp) clean.push_back(' ');
                prev_sp = true;
            } else {
                clean.push_back(c);
                prev_sp = false;
            }
        }
        while (!clean.empty() && clean.back() == ' ') clean.pop_back();
        if (!clean.empty()) {
            TtmlCue cue;
            cue.begin_s = ParseTtmlTimeS(XmlAttr(ptag, "begin"));
            cue.end_s = ParseTtmlTimeS(XmlAttr(ptag, "end"));
            cue.text = Utf8ToWideLocal(clean);
            cues.push_back(std::move(cue));
        }
        p = close_p + 4;
    }
    return cues;
}

bool HasAc4Decoder() {
    GUID ac4_sub = { 0x0000AC40, 0x0000, 0x0010, {0x80, 0x00, 0x00, 0xaa, 0x00, 0x38, 0x9b, 0x71} };
    MFT_REGISTER_TYPE_INFO info = { MFMediaType_Audio, ac4_sub };
    IMFActivate** acts = nullptr;
    UINT32 count = 0;
    MFTEnumEx(MFT_CATEGORY_AUDIO_DECODER, MFT_ENUM_FLAG_ALL, &info, nullptr, &acts, &count);
    for (UINT32 i = 0; i < count; ++i) acts[i]->Release();
    CoTaskMemFree(acts);
    return count > 0;
}

bool ParseDashMpd(const std::string& xml, const std::wstring& mpd_url, const char* content_type,
                  uint32_t target_h, DashTrackPlan& plan, const std::string& pref_lang = "") {
    plan = {};
    int n = WideCharToMultiByte(CP_UTF8, 0, mpd_url.c_str(), static_cast<int>(mpd_url.size()), nullptr, 0, nullptr, nullptr);
    std::string mpd_dir(n > 0 ? n : 0, '\0');
    if (n > 0) WideCharToMultiByte(CP_UTF8, 0, mpd_url.c_str(), static_cast<int>(mpd_url.size()), mpd_dir.data(), n, nullptr, nullptr);
    size_t sl = mpd_dir.rfind('/');
    if (sl != std::string::npos) mpd_dir = mpd_dir.substr(0, sl + 1);

    std::string mpd_base = ResolveBaseUrl(xml, mpd_dir);

    // Multi-Period support: take the latest <Period> element (live edge)
    std::string scope = xml;
    size_t p_last = xml.rfind("<Period");
    if (p_last != std::string::npos) {
        size_t p_end = xml.find("</Period>", p_last);
        if (p_end != std::string::npos) {
            scope = xml.substr(p_last, p_end - p_last);
            mpd_base = ResolveBaseUrl(scope, mpd_base);
        }
    }

    // Iterate all AdaptationSets matching contentType (or mimeType for text/ttml) and pick preferred language
    std::string chosen_as;
    std::string chosen_lang;
    size_t scan = 0;
    while ((scan = scope.find("<AdaptationSet", scan)) != std::string::npos) {
        size_t as_end = scope.find("</AdaptationSet>", scan);
        if (as_end == std::string::npos) break;
        std::string cand = scope.substr(scan, as_end - scan);
        size_t open_end = cand.find('>');
        std::string open_tag = (open_end != std::string::npos) ? cand.substr(0, open_end + 1) : cand;
        std::string ct = XmlAttr(open_tag, "contentType");
        std::string mime = XmlAttr(open_tag, "mimeType");
        bool type_match = (ct == content_type) ||
                          (std::string(content_type) == "text" && (mime.find("ttml") != std::string::npos || cand.find("im1t") != std::string::npos));
        if (type_match) {
            std::string lang = XmlAttr(open_tag, "lang");
            if (chosen_as.empty()) {
                chosen_as = cand;
                chosen_lang = lang;
            }
            if (!pref_lang.empty() && !lang.empty() && _stricmp(lang.c_str(), pref_lang.c_str()) == 0) {
                chosen_as = cand;
                chosen_lang = lang;
                break;
            }
        }
        scan = as_end + 16;
    }
    if (chosen_as.empty()) return false;
    const std::string& as = chosen_as;
    plan.base_url = ResolveBaseUrl(as, mpd_base);
    plan.lang = chosen_lang;

    // Pick best Representation (video: largest height <= target_h; audio/text: first available)
    std::string best_id;
    uint32_t best_h = 0;
    std::string fallback_id;
    uint32_t fallback_h = 0xFFFFFFFFu;
    size_t rpos = 0;
    while ((rpos = as.find("<Representation", rpos)) != std::string::npos) {
        size_t rend = as.find('>', rpos);
        if (rend == std::string::npos) break;
        std::string rtag = as.substr(rpos, rend - rpos + 1);
        std::string rid = XmlAttr(rtag, "id");
        uint32_t rh = static_cast<uint32_t>(std::strtoul(XmlAttr(rtag, "height").c_str(), nullptr, 10));
        if (!rid.empty()) {
            if (target_h > 0 && rh > 0 && rh <= target_h && rh >= best_h) {
                best_h = rh;
                best_id = rid;
            }
            if (fallback_id.empty() || (rh > 0 && rh < fallback_h)) {
                fallback_h = rh ? rh : fallback_h;
                fallback_id = rid;
            }
        }
        rpos = rend + 1;
    }
    plan.rep_id = !best_id.empty() ? best_id : fallback_id;
    if (plan.rep_id.empty()) return false;

    size_t st_pos = as.find("<SegmentTemplate");
    if (st_pos != std::string::npos) {
        size_t st_tag_end = as.find('>', st_pos);
        if (st_tag_end == std::string::npos) return false;
        std::string st_tag = as.substr(st_pos, st_tag_end - st_pos + 1);
        plan.init_tpl = XmlAttr(st_tag, "initialization");
        plan.media_tpl = XmlAttr(st_tag, "media");
        std::string ts_s = XmlAttr(st_tag, "timescale");
        plan.timescale = ts_s.empty() ? 1ULL : std::strtoull(ts_s.c_str(), nullptr, 10);
        if (plan.timescale == 0) plan.timescale = 1;
        if (plan.media_tpl.empty()) return false;

        // Expand SegmentTimeline <S t="..." d="..." r="..."/>
        size_t tl1 = as.find("<SegmentTimeline");
        size_t tl2 = (tl1 != std::string::npos) ? as.find("</SegmentTimeline>", tl1) : std::string::npos;
        if (tl1 != std::string::npos && tl2 != std::string::npos) {
            std::string tl = as.substr(tl1, tl2 - tl1);
            uint64_t cur_t = 0;
            size_t spos = 0;
            while ((spos = tl.find("<S ", spos)) != std::string::npos) {
                size_t send = tl.find('>', spos);
                if (send == std::string::npos) break;
                std::string stag = tl.substr(spos, send - spos + 1);
                std::string t_s = XmlAttr(stag, "t");
                std::string d_s = XmlAttr(stag, "d");
                std::string r_s = XmlAttr(stag, "r");
                if (!t_s.empty()) cur_t = std::strtoull(t_s.c_str(), nullptr, 10);
                uint64_t dur = std::strtoull(d_s.c_str(), nullptr, 10);
                int rep = r_s.empty() ? 0 : std::atoi(r_s.c_str());
                if (dur > 0 && rep >= 0 && rep < 500) {
                    for (int k = 0; k <= rep; ++k) {
                        plan.segments.push_back({cur_t, dur, ""});
                        cur_t += dur;
                    }
                }
                spos = send + 1;
            }
        } else if (plan.media_tpl.find("$Number") != std::string::npos) {
            // $Number$ template without SegmentTimeline
            plan.uses_number = true;
            std::string sn_s = XmlAttr(st_tag, "startNumber");
            std::string d_s = XmlAttr(st_tag, "duration");
            uint64_t start_num = sn_s.empty() ? 1ULL : std::strtoull(sn_s.c_str(), nullptr, 10);
            uint64_t dur = d_s.empty() ? (plan.timescale * 2) : std::strtoull(d_s.c_str(), nullptr, 10);
            for (uint64_t k = 0; k < 6; ++k) {
                plan.segments.push_back({start_num + k, dur, ""});
            }
        }
        return !plan.segments.empty();
    }

    // Fallback: <SegmentList> with <SegmentURL media="..."/>
    size_t sl_pos = as.find("<SegmentList");
    if (sl_pos != std::string::npos) {
        size_t sl_end = as.find("</SegmentList>", sl_pos);
        if (sl_end != std::string::npos) {
            std::string sll = as.substr(sl_pos, sl_end - sl_pos);
            size_t init_p = sll.find("<Initialization");
            if (init_p != std::string::npos) {
                size_t ie = sll.find('>', init_p);
                if (ie != std::string::npos) plan.init_tpl = XmlAttr(sll.substr(init_p, ie - init_p + 1), "sourceURL");
            }
            uint64_t idx = 1;
            size_t up = 0;
            while ((up = sll.find("<SegmentURL", up)) != std::string::npos) {
                size_t ue = sll.find('>', up);
                if (ue == std::string::npos) break;
                std::string m = XmlAttr(sll.substr(up, ue - up + 1), "media");
                if (!m.empty()) plan.segments.push_back({idx++, 0, m});
                up = ue + 1;
            }
            return !plan.segments.empty();
        }
    }

    // Fallback: <SegmentBase> single-file representation
    if (as.find("<SegmentBase") != std::string::npos) {
        std::string b = ResolveBaseUrl(as, "");
        if (!b.empty()) {
            plan.base_url = mpd_base;
            plan.segments.push_back({0, 0, b});
            return true;
        }
    }
    return false;
}

int16_t FloatToI16(float s) {
    if (s > 1.0f) s = 1.0f;
    if (s < -1.0f) s = -1.0f;
    return static_cast<int16_t>(s * 32767.0f);
}

} // namespace

CaptureSettings ReadCaptureSettings() {
    CaptureSettings s;
    s.base_url = ReadRegString(HKEY_CURRENT_USER, kRegPath, L"BaseUrl", s.base_url);
    s.channel = ReadRegString(HKEY_CURRENT_USER, kRegPath, L"Channel", s.channel);
    s.width = ReadRegDword(HKEY_CURRENT_USER, kRegPath, L"Width", s.width);
    s.height = ReadRegDword(HKEY_CURRENT_USER, kRegPath, L"Height", s.height);
    s.audio_lang = ReadRegString(HKEY_CURRENT_USER, kRegPath, L"AudioLang", L"");
    s.audio_pid = ReadRegDword(HKEY_CURRENT_USER, kRegPath, L"AudioPid", 0);
    s.captions = ReadRegDword(HKEY_CURRENT_USER, kRegPath, L"Captions", 0) != 0;
    s.caption_channel = (ReadRegDword(HKEY_CURRENT_USER, kRegPath, L"CaptionChannel", 1) == 2) ? 2 : 1;
    s.center_captions = ReadRegDword(HKEY_CURRENT_USER, kRegPath, L"CenterCaptions", 0) != 0;
    if (s.width < 160 || s.width > 3840) s.width = 1280;
    if (s.height < 120 || s.height > 2160) s.height = 720;
    if (s.width & 1) s.width &= ~1u;
    if (s.channel.empty()) s.channel = L"15.1";
    return s;
}

extern HINSTANCE g_hinst;

namespace {

bool FileExistsW(const std::wstring& path) {
    DWORD a = GetFileAttributesW(path.c_str());
    return (a != INVALID_FILE_ATTRIBUTES) && ((a & FILE_ATTRIBUTE_DIRECTORY) == 0);
}

std::wstring ParentDirW(const std::wstring& path) {
    size_t sl = path.find_last_of(L"\\/");
    return (sl == std::wstring::npos) ? L"" : path.substr(0, sl);
}

bool IsValidAppRootW(const std::wstring& dir) {
    return FileExistsW(dir + L"\\daemon\\tuner_daemon.exe") ||
           FileExistsW(dir + L"\\linux\\userspace_daemon\\tuner_daemon.py");
}

std::wstring ResolveRepoRootW() {
    std::wstring override_root = ReadRegString(HKEY_CURRENT_USER, kRegPath, L"RepoRoot", L"");
    if (!override_root.empty() && IsValidAppRootW(override_root)) {
        return override_root;
    }
    wchar_t mod_path[MAX_PATH] = {};
    HMODULE hm = g_hinst ? static_cast<HMODULE>(g_hinst) : GetModuleHandleW(L"gtmedia_dshow.dll");
    if (hm && GetModuleFileNameW(hm, mod_path, MAX_PATH)) {
        // Walk up from ...\windows\directshow_capture\build\<arch>\gtmedia_dshow.dll
        std::wstring dir = ParentDirW(mod_path);
        for (int i = 0; i < 6 && !dir.empty(); ++i) {
            if (IsValidAppRootW(dir)) {
                return dir;
            }
            dir = ParentDirW(dir);
        }
    }
    return L"";
}

bool CheckDaemonHealthy(const std::wstring& base_url) {
    std::wstring url = base_url;
    while (!url.empty() && url.back() == L'/') url.pop_back();
    url += L"/status.json";
    std::vector<uint8_t> body;
    return HttpGetBytes(url, body, 600);
}

} // namespace

bool EnsureDaemonRunning(const std::wstring& base_url, uint32_t wait_ms) {
    if (CheckDaemonHealthy(base_url)) return true;

    std::wstring host, base_path;
    INTERNET_PORT port = 5004;
    if (!ParseHttpUrl(base_url, host, port, base_path)) return false;
    // Only auto-start when pointing at the local machine.
    if (_wcsicmp(host.c_str(), L"127.0.0.1") != 0 && _wcsicmp(host.c_str(), L"localhost") != 0) {
        return false;
    }

    // Cross-process mutex prevents duplicate spawns when Video & Audio pins open simultaneously.
    HANDLE mtx = CreateMutexW(nullptr, FALSE, L"Local\\GTMediaHDTVMateDaemonStartMutex");
    if (mtx) WaitForSingleObject(mtx, 8000);

    bool ok = CheckDaemonHealthy(base_url);
    if (!ok) {
        std::wstring root = ResolveRepoRootW();
        if (!root.empty()) {
            std::wstring frozen_exe = root + L"\\daemon\\tuner_daemon.exe";
            std::wstring fw = root + L"\\firmware\\dvb-usb-hdtvmate.fw";
            std::wstring lineup = root + L"\\windows\\winusb_service\\lineup.json";
            std::wstring log_dir = root + L"\\windows\\winusb_service\\logs";
            CreateDirectoryW(log_dir.c_str(), nullptr);

            SECURITY_ATTRIBUTES sa = {};
            sa.nLength = sizeof(sa);
            sa.bInheritHandle = TRUE;
            HANDLE hOut = CreateFileW((log_dir + L"\\daemon.out.log").c_str(), GENERIC_WRITE,
                                      FILE_SHARE_READ | FILE_SHARE_WRITE, &sa, CREATE_ALWAYS, FILE_ATTRIBUTE_NORMAL, nullptr);
            HANDLE hErr = CreateFileW((log_dir + L"\\daemon.err.log").c_str(), GENERIC_WRITE,
                                      FILE_SHARE_READ | FILE_SHARE_WRITE, &sa, CREATE_ALWAYS, FILE_ATTRIBUTE_NORMAL, nullptr);

            std::wstring cmd;
            if (FileExistsW(frozen_exe)) {
                cmd = L"\"" + frozen_exe + L"\" --host 127.0.0.1 --port " +
                      std::to_wstring(port) + L" --fw \"" + fw + L"\" --lineup \"" + lineup + L"\"";
            } else {
                std::wstring py = root + L"\\.venv\\Scripts\\python.exe";
                if (!FileExistsW(py)) py = L"python.exe";
                std::wstring script = root + L"\\linux\\userspace_daemon\\tuner_daemon.py";
                cmd = L"\"" + py + L"\" \"" + script + L"\" --host 127.0.0.1 --port " +
                      std::to_wstring(port) + L" --fw \"" + fw + L"\" --lineup \"" + lineup + L"\"";
            }
            std::vector<wchar_t> cmd_buf(cmd.begin(), cmd.end());
            cmd_buf.push_back(L'\0');

            STARTUPINFOW si = {};
            si.cb = sizeof(si);
            BOOL inherit = FALSE;
            if (hOut != INVALID_HANDLE_VALUE && hErr != INVALID_HANDLE_VALUE) {
                si.dwFlags = STARTF_USESTDHANDLES;
                si.hStdInput = nullptr;
                si.hStdOutput = hOut;
                si.hStdError = hErr;
                inherit = TRUE;
            }
            PROCESS_INFORMATION pi = {};
            DWORD flags = CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP;
            if (CreateProcessW(nullptr, cmd_buf.data(), nullptr, nullptr, inherit, flags, nullptr, root.c_str(), &si, &pi)) {
                // Record PID so start_daemon.ps1 -Status / -Stop recognizes auto-started daemon
                HANDLE hPid = CreateFileW((log_dir + L"\\daemon.pid").c_str(), GENERIC_WRITE,
                                          FILE_SHARE_READ, nullptr, CREATE_ALWAYS, FILE_ATTRIBUTE_NORMAL, nullptr);
                if (hPid != INVALID_HANDLE_VALUE) {
                    std::string pid_s = std::to_string(pi.dwProcessId);
                    DWORD wr = 0;
                    WriteFile(hPid, pid_s.data(), static_cast<DWORD>(pid_s.size()), &wr, nullptr);
                    CloseHandle(hPid);
                }
                CloseHandle(pi.hThread);
                CloseHandle(pi.hProcess);
            }
            if (hOut != INVALID_HANDLE_VALUE) CloseHandle(hOut);
            if (hErr != INVALID_HANDLE_VALUE) CloseHandle(hErr);

            ULONGLONG deadline = GetTickCount64() + wait_ms;
            while (GetTickCount64() < deadline) {
                if (CheckDaemonHealthy(base_url)) {
                    ok = true;
                    break;
                }
                Sleep(200);
            }
        }
    }

    if (mtx) {
        ReleaseMutex(mtx);
        CloseHandle(mtx);
    }
    return ok;
}

TsMfStreamClient::TsMfStreamClient(OutputMode mode, uint32_t out_width, uint32_t out_height,
                                   bool out_rgb32, uint32_t out_audio_ch, uint32_t target_fps)
    : mode_(mode),
      out_w_(out_width),
      out_h_(out_height),
      out_rgb32_(out_rgb32),
      out_audio_ch_(out_audio_ch == 6 ? 6u : 2u),
      target_fps_(target_fps > 40 ? 60u : 30u) {}

TsMfStreamClient::~TsMfStreamClient() {
    Stop();
}

bool TsMfStreamClient::StartLive() {
    Stop();
    stop_.store(false);
    file_mode_.store(false);
    worker_ = std::thread(&TsMfStreamClient::WorkerLoop, this);
    return true;
}

bool TsMfStreamClient::StartFile(const std::wstring& path) {
    Stop();
    stop_.store(false);
    file_mode_.store(true);
    file_path_ = path;
    worker_ = std::thread(&TsMfStreamClient::WorkerLoop, this);
    return true;
}

void TsMfStreamClient::Stop() {
    stop_.store(true);
    if (worker_.joinable()) worker_.join();
}

std::wstring TsMfStreamClient::ActiveChannel() const {
    std::lock_guard<std::mutex> lk(state_mu_);
    return active_channel_;
}

std::wstring TsMfStreamClient::StatusHint() const {
    std::lock_guard<std::mutex> lk(state_mu_);
    return status_hint_;
}

void TsMfStreamClient::SetStatusHint(const std::wstring& hint) {
    std::lock_guard<std::mutex> lk(state_mu_);
    status_hint_ = hint;
}

bool TsMfStreamClient::GetLatestVideoFrame(std::vector<uint8_t>& out, uint32_t w, uint32_t h, bool rgb32, bool& is_live) {
    out_w_.store(w);
    out_h_.store(h);
    out_rgb32_.store(rgb32);

    std::lock_guard<std::mutex> lk(state_mu_);
    // Pop oldest matching frame in FIFO order so burst-decoded GOPs play smoothly instead of overwriting.
    while (!video_queue_.empty()) {
        DecodedVideoFrame f = std::move(video_queue_.front());
        video_queue_.pop_front();
        if (f.width == w && f.height == h && f.is_rgb32 == rgb32 && !f.data.empty()) {
            const size_t max_pool = (static_cast<size_t>(w) * h * (rgb32 ? 4 : 2) > 8u * 1024u * 1024u) ? 4u : 12u;
            if (!latest_video_.data.empty() && video_free_pool_.size() < max_pool) {
                video_free_pool_.push_back(std::move(latest_video_.data));
            }
            latest_video_ = std::move(f);
            out = latest_video_.data;
            is_live = true;
            return true;
        }
        if (!f.data.empty() && video_free_pool_.size() < 4) {
            video_free_pool_.push_back(std::move(f.data));
        }
    }
    ULONGLONG age = GetTickCount64() - last_video_tick_;
    if (!latest_video_.data.empty() &&
        latest_video_.width == w &&
        latest_video_.height == h &&
        latest_video_.is_rgb32 == rgb32 &&
        last_video_tick_ > 0 && age < 15000) {
        out = latest_video_.data;
        is_live = true;
        return true;
    }
    is_live = false;
    return false;
}

size_t TsMfStreamClient::PopAudioPcm(uint8_t* dst, size_t max_bytes) {
    std::lock_guard<std::mutex> lk(state_mu_);
    size_t n = (std::min)(max_bytes, audio_fifo_.size());
    for (size_t i = 0; i < n; ++i) {
        dst[i] = audio_fifo_.front();
        audio_fifo_.pop_front();
    }
    return n;
}

void TsMfStreamClient::MakeStatusFrame(std::vector<uint8_t>& out, uint32_t w, uint32_t h, bool rgb32,
                                       const std::wstring& title, const std::wstring& subtitle, uint32_t tick) {
    HDC hdc = CreateCompatibleDC(nullptr);
    BITMAPINFO bi = {};
    bi.bmiHeader.biSize = sizeof(BITMAPINFOHEADER);
    bi.bmiHeader.biWidth = static_cast<LONG>(w);
    bi.bmiHeader.biHeight = -static_cast<LONG>(h); // top-down BGRX
    bi.bmiHeader.biPlanes = 1;
    bi.bmiHeader.biBitCount = 32;
    bi.bmiHeader.biCompression = BI_RGB;
    void* bits = nullptr;
    HBITMAP bmp = CreateDIBSection(hdc, &bi, DIB_RGB_COLORS, &bits, nullptr, 0);
    if (!bmp || !bits) {
        if (bmp) DeleteObject(bmp);
        DeleteDC(hdc);
        out.assign(static_cast<size_t>(w) * h * (rgb32 ? 4 : 2), 0);
        return;
    }
    HGDIOBJ old_bmp = SelectObject(hdc, bmp);

    RECT rc = {0, 0, static_cast<LONG>(w), static_cast<LONG>(h)};
    HBRUSH bg = CreateSolidBrush(RGB(14, 24, 42));
    FillRect(hdc, &rc, bg);
    DeleteObject(bg);

    // Subtle moving signal bar
    int bar_w = static_cast<int>(w / 5);
    int bar_x = static_cast<int>((tick * 12) % (w + bar_w)) - bar_w;
    RECT bar = {bar_x, 0, bar_x + bar_w, 6};
    HBRUSH accent = CreateSolidBrush(RGB(38, 160, 218));
    FillRect(hdc, &bar, accent);
    DeleteObject(accent);

    SetBkMode(hdc, TRANSPARENT);
    HFONT f1 = CreateFontW(-static_cast<int>(h / 12), 0, 0, 0, FW_BOLD, FALSE, FALSE, FALSE,
                           DEFAULT_CHARSET, OUT_DEFAULT_PRECIS, CLIP_DEFAULT_PRECIS,
                           CLEARTYPE_QUALITY, DEFAULT_PITCH | FF_SWISS, L"Segoe UI");
    HFONT f2 = CreateFontW(-static_cast<int>(h / 24), 0, 0, 0, FW_NORMAL, FALSE, FALSE, FALSE,
                           DEFAULT_CHARSET, OUT_DEFAULT_PRECIS, CLIP_DEFAULT_PRECIS,
                           CLEARTYPE_QUALITY, DEFAULT_PITCH | FF_SWISS, L"Segoe UI");
    HGDIOBJ old_f = SelectObject(hdc, f1);
    SetTextColor(hdc, RGB(230, 240, 255));
    RECT r1 = {20, static_cast<LONG>(h / 3), static_cast<LONG>(w - 20), static_cast<LONG>(h / 2)};
    DrawTextW(hdc, title.c_str(), -1, &r1, DT_CENTER | DT_VCENTER | DT_SINGLELINE);

    SelectObject(hdc, f2);
    SetTextColor(hdc, RGB(150, 190, 225));
    RECT r2 = {20, static_cast<LONG>(h / 2 + 10), static_cast<LONG>(w - 20), static_cast<LONG>(h * 2 / 3)};
    DrawTextW(hdc, subtitle.c_str(), -1, &r2, DT_CENTER | DT_TOP | DT_WORDBREAK);

    SelectObject(hdc, old_f);
    DeleteObject(f1);
    DeleteObject(f2);
    GdiFlush();

    if (rgb32) {
        size_t sz = static_cast<size_t>(w) * h * 4;
        out.resize(sz);
        // Bottom-up DIB for standard DirectShow BI_RGB compatibility
        for (uint32_t y = 0; y < h; ++y) {
            const uint8_t* src = static_cast<const uint8_t*>(bits) + static_cast<size_t>(y) * w * 4;
            uint8_t* dst = out.data() + static_cast<size_t>(h - 1 - y) * w * 4;
            memcpy(dst, src, static_cast<size_t>(w) * 4);
        }
    } else {
        out.resize(static_cast<size_t>(w) * h * 2);
        BgrxToYuy2(static_cast<const uint8_t*>(bits), w, h, out.data());
    }

    SelectObject(hdc, old_bmp);
    DeleteObject(bmp);
    DeleteDC(hdc);
}

void TsMfStreamClient::WorkerLoop() {
    HRESULT com_hr = CoInitializeEx(nullptr, COINIT_MULTITHREADED);
    MFStartup(MF_VERSION);

    if (mode_ != OutputMode::AudioOnly) InitVideoPipeline();
    if (mode_ != OutputMode::VideoOnly) InitAudioPipeline();

    if (file_mode_.load()) {
        StreamFromFile(file_path_);
    } else {
        while (!stop_.load()) {
            CaptureSettings cfg = ReadCaptureSettings();
            captions_enabled_.store(cfg.captions);
            center_captions_.store(cfg.center_captions);
            cea608_.SetTargetChannel(cfg.caption_channel);
            pref_audio_pid_.store(cfg.audio_pid);
            {
                std::lock_guard<std::mutex> lk(state_mu_);
                pref_audio_lang_ = cfg.audio_lang;
                if (active_channel_ != cfg.channel) {
                    while (!video_queue_.empty()) {
                        if (video_free_pool_.size() < 16) {
                            video_free_pool_.push_back(std::move(video_queue_.front().data));
                        }
                        video_queue_.pop_front();
                    }
                    cea608_.Reset();
                }
                active_channel_ = cfg.channel;
            }
            if (!EnsureDaemonRunning(cfg.base_url, 6000)) {
                SetStatusHint(L"Starting daemon at " + cfg.base_url + L"...");
                for (int i = 0; i < 10 && !stop_.load(); ++i) Sleep(100);
                continue;
            }
            bool is_atsc3 = false, is_prot = false;
            int plp = 0;
            std::wstring mpd_url, svc_name;
            bool resolved = ResolveAtsc3(cfg, is_atsc3, is_prot, mpd_url, plp, svc_name);
            if (resolved && is_atsc3) {
                if (is_prot) {
                    SetStatusHint(L"ATSC 3.0 channel " + cfg.channel + L" (" + svc_name + L")\nDRM protected (Widevine)");
                    for (int i = 0; i < 4 && !stop_.load(); ++i) Sleep(125);
                    continue;
                }
                if (mpd_url.empty()) {
                    SetStatusHint(L"ATSC 3.0 channel " + cfg.channel + L" (" + svc_name + L")\nWaiting for PLP " +
                                  std::to_wstring(plp) + L" / MPD manifest...");
                    for (int i = 0; i < 4 && !stop_.load(); ++i) Sleep(125);
                    continue;
                }
                bool has_ac4 = HasAc4Decoder();
                if (mode_ == OutputMode::AudioOnly) {
                    if (!has_ac4) {
                        SetStatusHint(L"ATSC 3.0 AC-4 decoder missing (silent)");
                        for (int i = 0; i < 4 && !stop_.load(); ++i) Sleep(125);
                        continue;
                    }
                    StreamAtsc3DashAudio(cfg, mpd_url);
                } else {
                    SetStatusHint(L"ATSC 3.0 HEVC " + cfg.channel + L" (" + svc_name + L")\n" +
                                  (has_ac4 ? L"Dolby AC-4 audio active" : L"AC-4 decoder missing (silent)"));
                    StreamAtsc3Dash(cfg, mpd_url);
                }
            } else {
                SetStatusHint(L"");
                ResetDemux();
                StreamFromHttp(cfg);
            }
            if (!stop_.load()) {
                for (int i = 0; i < 10 && !stop_.load(); ++i) Sleep(50);
            }
        }
    }

    ReleaseVideoPipeline();
    ReleaseAudioPipeline();
    MFShutdown();
    if (SUCCEEDED(com_hr)) CoUninitialize();
}

void TsMfStreamClient::StreamFromFile(const std::wstring& path) {
    HANDLE fh = CreateFileW(path.c_str(), GENERIC_READ, FILE_SHARE_READ, nullptr, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, nullptr);
    if (fh == INVALID_HANDLE_VALUE) return;
    ResetDemux();
    std::vector<uint8_t> buf(kTsPkt * 64);
    DWORD rd = 0;
    while (!stop_.load() && ReadFile(fh, buf.data(), static_cast<DWORD>(buf.size()), &rd, nullptr) && rd > 0) {
        FeedTsBytes(buf.data(), rd);
    }
    CloseHandle(fh);
    // Flush trailing PES payloads
    for (auto& kv : pes_) FlushPes(kv.first, kv.second);
    DrainVideoMft();
    DrainAudioMft();
}

void TsMfStreamClient::StreamFromHttp(const CaptureSettings& cfg) {
    std::wstring host, base_path;
    INTERNET_PORT port = 5004;
    if (!ParseHttpUrl(cfg.base_url, host, port, base_path)) return;

    std::wstring req_path = base_path + L"/auto/v" + cfg.channel;
    HINTERNET hSess = WinHttpOpen(L"GTMediaDirectShow/1.0", WINHTTP_ACCESS_TYPE_NO_PROXY, nullptr, nullptr, 0);
    if (!hSess) return;
    WinHttpSetTimeouts(hSess, 2000, 2000, 3000, 4000);

    HINTERNET hConn = WinHttpConnect(hSess, host.c_str(), port, 0);
    if (!hConn) {
        WinHttpCloseHandle(hSess);
        return;
    }
    HINTERNET hReq = WinHttpOpenRequest(hConn, L"GET", req_path.c_str(), nullptr, WINHTTP_NO_REFERER,
                                        WINHTTP_DEFAULT_ACCEPT_TYPES, 0);
    if (!hReq) {
        WinHttpCloseHandle(hConn);
        WinHttpCloseHandle(hSess);
        return;
    }
    BOOL ok = WinHttpSendRequest(hReq, WINHTTP_NO_ADDITIONAL_HEADERS, 0, nullptr, 0, 0, 0) &&
              WinHttpReceiveResponse(hReq, nullptr);
    DWORD status = 0, cb = sizeof(status);
    if (ok) WinHttpQueryHeaders(hReq, WINHTTP_QUERY_STATUS_CODE | WINHTTP_QUERY_FLAG_NUMBER, nullptr, &status, &cb, nullptr);

    if (ok && status == 200) {
        std::vector<uint8_t> buf(kTsPkt * 256);
        ULONGLONG last_cfg_check = GetTickCount64();
        while (!stop_.load()) {
            DWORD avail = 0;
            if (!WinHttpQueryDataAvailable(hReq, &avail)) break;
            if (avail == 0) {
                // End of HTTP stream
                break;
            }
            DWORD to_read = (std::min)(avail, static_cast<DWORD>(buf.size()));
            DWORD got = 0;
            if (!WinHttpReadData(hReq, buf.data(), to_read, &got) || got == 0) break;
            FeedTsBytes(buf.data(), got);

            // Hot-switch channel / audio preference / captions if registry changed
            ULONGLONG now = GetTickCount64();
            if (now - last_cfg_check > 500) {
                last_cfg_check = now;
                CaptureSettings cur = ReadCaptureSettings();
                captions_enabled_.store(cur.captions);
                center_captions_.store(cur.center_captions);
                cea608_.SetTargetChannel(cur.caption_channel);
                uint32_t old_apid = pref_audio_pid_.exchange(cur.audio_pid);
                std::wstring old_lang;
                {
                    std::lock_guard<std::mutex> lk(state_mu_);
                    old_lang = pref_audio_lang_;
                    pref_audio_lang_ = cur.audio_lang;
                }
                if (cur.channel != cfg.channel || cur.base_url != cfg.base_url) {
                    break;
                }
                if (old_apid != cur.audio_pid || old_lang != cur.audio_lang) {
                    // Re-evaluate PMT audio selection on next PMT arrival
                    pmt_sec_.clear();
                    audio_pid_ = 0xFFFF;
                }
            }
        }
    }

    WinHttpCloseHandle(hReq);
    WinHttpCloseHandle(hConn);
    WinHttpCloseHandle(hSess);
}

bool TsMfStreamClient::InitVideoPipeline(uint8_t stream_type) {
    ReleaseVideoPipeline();
    const bool is_h264 = (stream_type == 0x1B);
    const GUID in_sub = is_h264 ? MFVideoFormat_H264 : MFVideoFormat_MPEG2;
    MFT_REGISTER_TYPE_INFO in_info = { MFMediaType_Video, in_sub };
    IMFActivate** acts = nullptr;
    UINT32 count = 0;
    HRESULT hr = MFTEnumEx(MFT_CATEGORY_VIDEO_DECODER,
                           MFT_ENUM_FLAG_SYNCMFT | MFT_ENUM_FLAG_LOCALMFT | MFT_ENUM_FLAG_SORTANDFILTER,
                           &in_info, nullptr, &acts, &count);
    if (FAILED(hr) || count == 0) return false;

    for (UINT32 i = 0; i < count; ++i) {
        IMFTransform* mft = nullptr;
        if (SUCCEEDED(acts[i]->ActivateObject(IID_PPV_ARGS(&mft))) && mft) {
            IMFMediaType* mt = nullptr;
            if (SUCCEEDED(MFCreateMediaType(&mt))) {
                mt->SetGUID(MF_MT_MAJOR_TYPE, MFMediaType_Video);
                mt->SetGUID(MF_MT_SUBTYPE, in_sub);
                MFSetAttributeSize(mt, MF_MT_FRAME_SIZE, 1920, 1080);
                if (SUCCEEDED(mft->SetInputType(0, mt, 0))) {
                    vdec_ = mft;
                    vdec_stream_type_ = stream_type;
                    mt->Release();
                    break;
                }
                mt->Release();
            }
            mft->Release();
        }
    }
    for (UINT32 i = 0; i < count; ++i) acts[i]->Release();
    CoTaskMemFree(acts);
    if (!vdec_) return false;

    if (!ConfigureVideoOutput(out_w_.load(), out_h_.load(), out_rgb32_.load())) {
        ReleaseVideoPipeline();
        return false;
    }
    CoCreateInstance(CLSID_MSVideoProcMFT_Local, nullptr, CLSCTX_INPROC_SERVER, IID_PPV_ARGS(&vproc_));
    vdec_->ProcessMessage(MFT_MESSAGE_NOTIFY_BEGIN_STREAMING, 0);
    vdec_->ProcessMessage(MFT_MESSAGE_NOTIFY_START_OF_STREAM, 0);
    return true;
}

bool TsMfStreamClient::ConfigureVideoOutput(uint32_t, uint32_t, bool) {
    if (!vdec_) return false;
    for (DWORD i = 0; ; ++i) {
        IMFMediaType* mt = nullptr;
        if (FAILED(vdec_->GetOutputAvailableType(0, i, &mt))) break;
        GUID sub = {};
        mt->GetGUID(MF_MT_SUBTYPE, &sub);
        if (sub == MFVideoFormat_NV12) {
            HRESULT hr = vdec_->SetOutputType(0, mt, 0);
            mt->Release();
            return SUCCEEDED(hr);
        }
        mt->Release();
    }
    return false;
}

void TsMfStreamClient::ReleaseVideoPipeline() {
    if (vproc_out_sample_) {
        vproc_out_sample_->Release();
        vproc_out_sample_ = nullptr;
    }
    vproc_out_bytes_ = 0;
    if (vproc_) {
        vproc_->Release();
        vproc_ = nullptr;
    }
    if (vdec_) {
        vdec_->Release();
        vdec_ = nullptr;
    }
    vproc_in_w_ = vproc_in_h_ = vproc_in_interlace_ = vproc_out_w_ = vproc_out_h_ = 0;
    vdec_stream_type_ = 0;
}

bool SelectPreferredPcmOutput(IMFTransform* adec, uint32_t want_ch, uint32_t& out_ch, uint32_t& out_rate,
                              uint32_t& out_bits, bool& out_is_float) {
    if (!adec) return false;
    const uint32_t target = (want_ch == 6) ? 6u : 2u;
    // Prefer matching channel count (16-bit PCM then Float), then stereo fallback, then any PCM/Float.
    // NEVER pick index 0 blindly: DDPlus MFT puts compressed IEC-61937 SPDIF (0x0092) at index 0!
    for (int pass = 0; pass < 5; ++pass) {
        for (DWORD i = 0; ; ++i) {
            IMFMediaType* out_mt = nullptr;
            if (FAILED(adec->GetOutputAvailableType(0, i, &out_mt))) break;
            GUID sub = {};
            UINT32 ch = 0, rate = 0, bits = 0;
            out_mt->GetGUID(MF_MT_SUBTYPE, &sub);
            out_mt->GetUINT32(MF_MT_AUDIO_NUM_CHANNELS, &ch);
            out_mt->GetUINT32(MF_MT_AUDIO_SAMPLES_PER_SECOND, &rate);
            out_mt->GetUINT32(MF_MT_AUDIO_BITS_PER_SAMPLE, &bits);
            bool ok = false;
            if (pass == 0 && sub == MFAudioFormat_PCM && ch == target && bits == 16) ok = true;
            if (pass == 1 && sub == MFAudioFormat_Float && ch == target) ok = true;
            if (pass == 2 && sub == MFAudioFormat_PCM && ch == 2 && bits == 16) ok = true;
            if (pass == 3 && sub == MFAudioFormat_Float && ch == 2) ok = true;
            if (pass == 4 && (sub == MFAudioFormat_PCM || sub == MFAudioFormat_Float)) ok = true;
            if (ok && SUCCEEDED(adec->SetOutputType(0, out_mt, 0))) {
                out_ch = ch;
                out_rate = rate ? rate : 48000;
                out_bits = bits ? bits : (sub == MFAudioFormat_Float ? 32 : 16);
                out_is_float = (sub == MFAudioFormat_Float);
                out_mt->Release();
                return true;
            }
            out_mt->Release();
        }
    }
    return false;
}

bool TsMfStreamClient::InitAudioPipeline(uint8_t stream_type) {
    ReleaseAudioPipeline();
    HRESULT hr = CoCreateInstance(CLSID_MSDDPlusMFT_Local, nullptr, CLSCTX_INPROC_SERVER, IID_PPV_ARGS(&adec_));
    if (FAILED(hr) || !adec_) return false;

    const bool is_eac3 = (stream_type == 0x87);
    const GUID in_sub = is_eac3 ? MFAudioFormat_Dolby_DDPlus : MFAudioFormat_Dolby_AC3;
    IMFMediaType* in_mt = nullptr;
    if (FAILED(MFCreateMediaType(&in_mt))) {
        ReleaseAudioPipeline();
        return false;
    }
    in_mt->SetGUID(MF_MT_MAJOR_TYPE, MFMediaType_Audio);
    in_mt->SetGUID(MF_MT_SUBTYPE, in_sub);
    in_mt->SetUINT32(MF_MT_AUDIO_NUM_CHANNELS, out_audio_ch_.load());
    in_mt->SetUINT32(MF_MT_AUDIO_SAMPLES_PER_SECOND, 48000);
    hr = adec_->SetInputType(0, in_mt, 0);
    if (FAILED(hr)) {
        // Retry stereo input hint if 6-ch hint rejected before first frame
        in_mt->SetUINT32(MF_MT_AUDIO_NUM_CHANNELS, 2);
        hr = adec_->SetInputType(0, in_mt, 0);
    }
    in_mt->Release();
    if (FAILED(hr)) {
        ReleaseAudioPipeline();
        return false;
    }

    if (!SelectPreferredPcmOutput(adec_, out_audio_ch_.load(), adec_channels_, adec_rate_, adec_bits_, adec_is_float_)) {
        ReleaseAudioPipeline();
        return false;
    }
    adec_stream_type_ = stream_type;
    adec_->ProcessMessage(MFT_MESSAGE_NOTIFY_BEGIN_STREAMING, 0);
    adec_->ProcessMessage(MFT_MESSAGE_NOTIFY_START_OF_STREAM, 0);
    return true;
}

void TsMfStreamClient::ReleaseAudioPipeline() {
    if (adec_) {
        adec_->Release();
        adec_ = nullptr;
    }
    adec_channels_ = adec_rate_ = adec_bits_ = 0;
    adec_is_float_ = false;
    adec_stream_type_ = 0;
}

void TsMfStreamClient::ResetDemux() {
    ts_carry_.clear();
    ts_synced_ = false;
    pmt_pid_ = 0xFFFF;
    video_pid_ = 0xFFFF;
    audio_pid_ = 0xFFFF;
    video_stream_type_ = 0x02;
    audio_stream_type_ = 0x81;
    pat_sec_.clear();
    pmt_sec_.clear();
    pes_.clear();
    cea608_.Reset();
}

void TsMfStreamClient::FeedTsBytes(const uint8_t* data, size_t len) {
    ts_carry_.insert(ts_carry_.end(), data, data + len);
    size_t pos = 0;
    if (!ts_synced_) {
        while (pos + kTsPkt * 2 < ts_carry_.size()) {
            if (ts_carry_[pos] == 0x47 &&
                ts_carry_[pos + kTsPkt] == 0x47 &&
                ts_carry_[pos + kTsPkt * 2] == 0x47) {
                ts_synced_ = true;
                break;
            }
            ++pos;
        }
        if (!ts_synced_) {
            if (ts_carry_.size() > kTsPkt * 3) {
                ts_carry_.erase(ts_carry_.begin(), ts_carry_.end() - kTsPkt * 3);
            }
            return;
        }
    }

    while (pos + kTsPkt <= ts_carry_.size()) {
        if (ts_carry_[pos] != 0x47) {
            ts_synced_ = false;
            break;
        }
        HandleTsPacket(&ts_carry_[pos]);
        pos += kTsPkt;
    }
    if (pos > 0) ts_carry_.erase(ts_carry_.begin(), ts_carry_.begin() + pos);
}

void TsMfStreamClient::HandleTsPacket(const uint8_t* pkt) {
    if (pkt[1] & 0x80) return; // TEI
    uint16_t pid = ((pkt[1] & 0x1F) << 8) | pkt[2];
    if (pid == 0x1FFF) return;
    bool pusi = (pkt[1] & 0x40) != 0;
    uint8_t afc = (pkt[3] >> 4) & 3;
    if ((afc & 1) == 0) return;
    size_t off = 4 + ((afc == 3) ? (1 + pkt[4]) : 0);
    if (off >= kTsPkt) return;
    const uint8_t* pay = pkt + off;
    size_t pay_len = kTsPkt - off;

    if (pid == 0x0000) {
        if (pusi) {
            size_t ptr = pay[0];
            if (1 + ptr >= pay_len) return;
            pat_sec_.assign(pay + 1 + ptr, pay + pay_len);
        } else if (!pat_sec_.empty()) {
            pat_sec_.insert(pat_sec_.end(), pay, pay + pay_len);
        }
        if (pat_sec_.size() >= 3) {
            size_t sec_len = ((pat_sec_[1] & 0x0F) << 8) | pat_sec_[2];
            if (pat_sec_.size() >= 3 + sec_len) {
                ParsePatSection(pat_sec_.data(), 3 + sec_len);
                pat_sec_.clear();
            }
        }
        return;
    }

    if (pid == pmt_pid_) {
        if (pusi) {
            size_t ptr = pay[0];
            if (1 + ptr >= pay_len) return;
            pmt_sec_.assign(pay + 1 + ptr, pay + pay_len);
        } else if (!pmt_sec_.empty()) {
            pmt_sec_.insert(pmt_sec_.end(), pay, pay + pay_len);
        }
        if (pmt_sec_.size() >= 3) {
            size_t sec_len = ((pmt_sec_[1] & 0x0F) << 8) | pmt_sec_[2];
            if (pmt_sec_.size() >= 3 + sec_len) {
                ParsePmtSection(pmt_sec_.data(), 3 + sec_len);
                pmt_sec_.clear();
            }
        }
        return;
    }

    if (pid == video_pid_ || pid == audio_pid_) {
        HandlePesPacket(pid, pay, pay_len, pusi);
    }
}

void TsMfStreamClient::ParsePatSection(const uint8_t* sec, size_t len) {
    if (len < 12 || sec[0] != 0x00) return;
    size_t end = len - 4;
    for (size_t i = 8; i + 4 <= end; i += 4) {
        uint16_t prog = (sec[i] << 8) | sec[i + 1];
        uint16_t pmt = ((sec[i + 2] & 0x1F) << 8) | sec[i + 3];
        if (prog != 0) {
            if (pmt_pid_ != pmt) {
                pmt_pid_ = pmt;
                pmt_sec_.clear();
            }
            return; // Single-program PAT from daemon (or first program on full mux)
        }
    }
}

void TsMfStreamClient::SelectAudioTrack(const std::vector<AudioTrackInfo>& tracks) {
    if (tracks.empty()) return;
    // Publish discovered tracks to registry for property page / set_channel.ps1 (only on change)
    std::string serialized;
    for (size_t i = 0; i < tracks.size(); ++i) {
        if (i) serialized.push_back(',');
        serialized += std::to_string(tracks[i].pid) + ":" + tracks[i].lang + ":" + tracks[i].role + ":" + tracks[i].codec;
    }
    if (serialized != last_tracks_reg_) {
        last_tracks_reg_ = serialized;
        std::wstring ws = Utf8ToWideLocal(serialized);
        HKEY hk = nullptr;
        if (RegCreateKeyExW(HKEY_CURRENT_USER, kRegPath, 0, nullptr, REG_OPTION_NON_VOLATILE, KEY_WRITE, nullptr, &hk, nullptr) == ERROR_SUCCESS) {
            RegSetValueExW(hk, L"AudioTracks", 0, REG_SZ,
                           reinterpret_cast<const BYTE*>(ws.c_str()),
                           static_cast<DWORD>((ws.size() + 1) * sizeof(wchar_t)));
            RegCloseKey(hk);
        }
    }

    uint32_t want_pid = pref_audio_pid_.load();
    std::string want_lang;
    {
        std::lock_guard<std::mutex> lk(state_mu_);
        for (wchar_t ch : pref_audio_lang_) {
            if (ch < 128) want_lang.push_back(static_cast<char>(tolower(ch)));
        }
    }
    const AudioTrackInfo* chosen = &tracks[0];
    if (want_pid > 0) {
        for (const auto& t : tracks) {
            if (t.pid == want_pid) { chosen = &t; break; }
        }
    } else if (!want_lang.empty()) {
        for (const auto& t : tracks) {
            if (_stricmp(t.lang.c_str(), want_lang.c_str()) == 0 ||
                _stricmp(t.role.c_str(), want_lang.c_str()) == 0) {
                chosen = &t;
                break;
            }
        }
    }
    audio_pid_ = chosen->pid;
    audio_stream_type_ = chosen->stream_type;
}

void TsMfStreamClient::ParsePmtSection(const uint8_t* sec, size_t len) {
    if (len < 16 || sec[0] != 0x02) return;
    size_t prog_info_len = ((sec[10] & 0x0F) << 8) | sec[11];
    size_t i = 12 + prog_info_len;
    size_t end = len - 4;
    uint16_t new_vid = 0xFFFF;
    uint8_t new_vid_type = 0x02;
    std::vector<AudioTrackInfo> aud_tracks;
    while (i + 5 <= end) {
        uint8_t stype = sec[i];
        uint16_t epid = ((sec[i + 1] & 0x1F) << 8) | sec[i + 2];
        size_t es_info_len = ((sec[i + 3] & 0x0F) << 8) | sec[i + 4];
        size_t d = i + 5;
        size_t dend = (std::min)(end, d + es_info_len);
        if (new_vid == 0xFFFF && (stype == 0x02 || stype == 0x01 || stype == 0x1B)) {
            new_vid = epid;
            new_vid_type = stype;
        } else if (stype == 0x81 || stype == 0x87 || stype == 0x06) {
            bool is_audio = (stype == 0x81 || stype == 0x87);
            uint8_t eff_type = stype;
            std::string lang = "und";
            std::string role = "CM";
            while (d + 2 <= dend) {
                uint8_t dtag = sec[d], dlen = sec[d + 1];
                const uint8_t* db = sec + d + 2;
                if (d + 2 + dlen > dend) break;
                if (dtag == 0x6A || dtag == 0x81) {
                    is_audio = true;
                    if (eff_type == 0x06) eff_type = 0x81;
                    if (dtag == 0x81 && dlen >= 3) {
                        static const char* kRoles[8] = {"CM", "ME", "VI", "HI", "D", "C", "E", "VO"};
                        role = kRoles[(db[2] >> 5) & 7];
                    }
                } else if (dtag == 0x7A) {
                    is_audio = true;
                    eff_type = 0x87;
                } else if (dtag == 0x0A && dlen >= 4) {
                    lang.assign(reinterpret_cast<const char*>(db), 3);
                    if (db[3] == 3) role = "VI";
                    else if (db[3] == 2) role = "HI";
                }
                d += 2 + dlen;
            }
            if (is_audio) {
                AudioTrackInfo ti;
                ti.pid = epid;
                ti.stream_type = eff_type;
                ti.lang = lang;
                ti.role = role;
                ti.codec = (eff_type == 0x87) ? "eac3" : "ac3";
                aud_tracks.push_back(std::move(ti));
            }
        }
        i += 5 + es_info_len;
    }
    if (new_vid != 0xFFFF) {
        video_pid_ = new_vid;
        video_stream_type_ = new_vid_type;
    }
    if (!aud_tracks.empty()) {
        SelectAudioTrack(aud_tracks);
    }
}

void TsMfStreamClient::HandlePesPacket(uint16_t pid, const uint8_t* payload, size_t len, bool pusi) {
    PesState& st = pes_[pid];
    if (pusi) {
        if (st.started && !st.buf.empty()) {
            FlushPes(pid, st);
        }
        st.buf.assign(payload, payload + len);
        st.started = true;
    } else if (st.started) {
        st.buf.insert(st.buf.end(), payload, payload + len);
        // Safety cap against malformed stream
        if (st.buf.size() > 2 * 1024 * 1024) {
            st.buf.clear();
            st.started = false;
        }
    }
}

void TsMfStreamClient::FlushPes(uint16_t pid, PesState& st) {
    const auto& b = st.buf;
    if (b.size() >= 9 && b[0] == 0x00 && b[1] == 0x00 && b[2] == 0x01) {
        uint8_t flags2 = b[7];
        size_t hdr_len = b[8];
        size_t es_off = 9 + hdr_len;
        int64_t pts = 0;
        if ((flags2 & 0x80) && b.size() >= 14) {
            pts = ParsePts100ns(&b[9]);
        }
        if (es_off < b.size()) {
            const uint8_t* es = b.data() + es_off;
            size_t es_len = b.size() - es_off;
            if (pid == video_pid_ && mode_ != OutputMode::AudioOnly) {
                DecodeVideoEs(es, es_len, pts);
            } else if (pid == audio_pid_ && mode_ != OutputMode::VideoOnly) {
                DecodeAudioEs(es, es_len, pts);
            }
        }
    }
    st.buf.clear();
    st.started = false;
}

void TsMfStreamClient::DecodeVideoEs(const uint8_t* es, size_t len, int64_t pts_100ns) {
    if (video_stream_type_ == 0x1B) cea608_.FeedH264Sei(es, len);
    else cea608_.FeedMpeg2UserData(es, len);

    if ((!vdec_ || vdec_stream_type_ != video_stream_type_) && !InitVideoPipeline(video_stream_type_)) return;
    IMFSample* sample = nullptr;
    if (!CreateSampleFromBytes(es, len, pts_100ns, &sample)) return;
    HRESULT hr = vdec_->ProcessInput(0, sample, 0);
    sample->Release();
    if (hr == MF_E_NOTACCEPTING) {
        DrainVideoMft();
        if (CreateSampleFromBytes(es, len, pts_100ns, &sample)) {
            vdec_->ProcessInput(0, sample, 0);
            sample->Release();
        }
    }
    DrainVideoMft();
}

void TsMfStreamClient::DrainVideoMft() {
    if (!vdec_) return;
    for (int iter = 0; iter < 16; ++iter) {
        MFT_OUTPUT_STREAM_INFO info = {};
        if (FAILED(vdec_->GetOutputStreamInfo(0, &info))) break;
        bool mft_provides = (info.dwFlags & (MFT_OUTPUT_STREAM_PROVIDES_SAMPLES | MFT_OUTPUT_STREAM_CAN_PROVIDE_SAMPLES)) != 0;
        MFT_OUTPUT_DATA_BUFFER odb = {};
        if (!mft_provides) {
            DWORD cap = info.cbSize ? info.cbSize : (3840 * 2160 * 2);
            if (!CreateSampleWithCapacity(cap, &odb.pSample)) break;
        }
        DWORD status = 0;
        HRESULT hr = vdec_->ProcessOutput(0, 1, &odb, &status);
        if (hr == MF_E_TRANSFORM_STREAM_CHANGE) {
            if (odb.pSample) odb.pSample->Release();
            if (odb.pEvents) odb.pEvents->Release();
            ConfigureVideoOutput(out_w_.load(), out_h_.load(), out_rgb32_.load());
            continue;
        }
        if (hr == MF_E_TRANSFORM_NEED_MORE_INPUT || FAILED(hr)) {
            if (odb.pSample) odb.pSample->Release();
            if (odb.pEvents) odb.pEvents->Release();
            break;
        }
        if (odb.pSample) {
            int64_t pts = 0;
            odb.pSample->GetSampleTime(&pts);
            ScaleAndStoreVideo(odb.pSample, pts);
            odb.pSample->Release();
        }
        if (odb.pEvents) odb.pEvents->Release();
    }
}

bool TsMfStreamClient::ResolveAtsc3(const CaptureSettings& cfg, bool& out_is_atsc3, bool& out_protected,
                                    std::wstring& out_mpd_url, int& out_plp, std::wstring& out_name) {
    out_is_atsc3 = false;
    out_protected = false;
    out_mpd_url.clear();
    out_plp = 0;
    out_name = cfg.channel;

    std::wstring url = cfg.base_url;
    while (!url.empty() && url.back() == L'/') url.pop_back();
    url += L"/atsc3/resolve?ch=" + cfg.channel;

    std::vector<uint8_t> body;
    if (!HttpGetBytes(url, body, 4000)) return false;
    std::string js(body.begin(), body.end());
    if (JsonFieldStr(js, "standard") != "atsc3") return true;
    out_is_atsc3 = true;
    out_protected = (JsonFieldTok(js, "protected") == "true");
    out_mpd_url = Utf8ToWideLocal(JsonFieldStr(js, "mpd_url"));
    out_name = Utf8ToWideLocal(JsonFieldStr(js, "name"));
    std::string plp_tok = JsonFieldTok(js, "plp");
    if (!plp_tok.empty() && plp_tok != "null") out_plp = std::atoi(plp_tok.c_str());
    return true;
}

void TsMfStreamClient::StreamAtsc3Dash(const CaptureSettings& cfg, const std::wstring& mpd_url) {
    std::vector<uint8_t> init_bytes;
    std::string init_url_loaded;
    std::set<uint64_t> seen_t;
    bool initialized_pos = false;

    while (!stop_.load()) {
        CaptureSettings cur = ReadCaptureSettings();
        if (cur.channel != cfg.channel || cur.base_url != cfg.base_url) break;

        std::vector<uint8_t> mpd_bytes;
        if (!HttpGetBytes(mpd_url, mpd_bytes, 3000)) {
            Sleep(500);
            continue;
        }
        std::string xml(mpd_bytes.begin(), mpd_bytes.end());
        DashTrackPlan plan;
        if (!ParseDashMpd(xml, mpd_url, "video", out_h_.load(), plan)) {
            Sleep(500);
            continue;
        }

        std::string init_rel = plan.init_tpl;
        ReplaceAll(init_rel, "$RepresentationID$", plan.rep_id);
        std::string init_url = plan.base_url + init_rel;
        if (init_bytes.empty() || init_url != init_url_loaded) {
            if (!HttpGetBytes(Utf8ToWideLocal(init_url), init_bytes, 5000)) {
                Sleep(500);
                continue;
            }
            init_url_loaded = init_url;
        }

        if (!initialized_pos) {
            uint64_t start_key = 0;
            bool use_anchor = false;
            ULONGLONG now_t = GetTickCount64();
            {
                std::lock_guard<std::mutex> lk(g_atsc3_sync_mu);
                if (g_atsc3_sync_ch == cfg.channel && g_atsc3_sync_key > 0 && (now_t - g_atsc3_sync_tick) < 8000) {
                    start_key = g_atsc3_sync_key;
                    use_anchor = true;
                }
            }
            if (!use_anchor && plan.segments.size() >= 6) {
                start_key = plan.segments[plan.segments.size() - 6].key;
            } else if (!use_anchor && plan.segments.size() >= 2) {
                start_key = plan.segments[plan.segments.size() - 2].key;
            } else if (!use_anchor && !plan.segments.empty()) {
                start_key = plan.segments.front().key;
            }
            if (!use_anchor && start_key > 0) {
                std::lock_guard<std::mutex> lk(g_atsc3_sync_mu);
                g_atsc3_sync_ch = cfg.channel;
                g_atsc3_sync_key = start_key;
                g_atsc3_sync_tick = now_t;
            }
            for (const auto& s : plan.segments) {
                if (s.key < start_key) seen_t.insert(s.key);
            }
            initialized_pos = true;
        }

        // Optional IMSC1 / TTML subtitle track lookup for this MPD update
        DashTrackPlan text_plan;
        bool has_text_track = captions_enabled_.load() && ParseDashMpd(xml, mpd_url, "text", 0, text_plan);

        bool fetched_any = false;
        for (const auto& seg : plan.segments) {
            if (stop_.load()) break;
            CaptureSettings c2 = ReadCaptureSettings();
            if (c2.channel != cfg.channel || c2.base_url != cfg.base_url) return;
            captions_enabled_.store(c2.captions);
            center_captions_.store(c2.center_captions);
            if (seen_t.count(seg.key)) continue;
            seen_t.insert(seg.key);
            while (seen_t.size() > 64) seen_t.erase(seen_t.begin());

            std::string seg_rel = !seg.explicit_url.empty()
                ? seg.explicit_url
                : FormatDashTemplate(plan.media_tpl, plan.rep_id, seg.key, plan.uses_number);
            std::wstring seg_url = Utf8ToWideLocal(seg_rel.find("://") != std::string::npos ? seg_rel : (plan.base_url + seg_rel));
            std::vector<uint8_t> seg_bytes;
            if (!HttpGetBytes(seg_url, seg_bytes, 5000)) continue;
            fetched_any = true;

            if (has_text_track && captions_enabled_.load()) {
                for (const auto& tseg : text_plan.segments) {
                    if (tseg.key == seg.key) {
                        std::string trel = !tseg.explicit_url.empty()
                            ? tseg.explicit_url
                            : FormatDashTemplate(text_plan.media_tpl, text_plan.rep_id, tseg.key, text_plan.uses_number);
                        std::wstring turl = Utf8ToWideLocal(trel.find("://") != std::string::npos ? trel : (text_plan.base_url + trel));
                        std::vector<uint8_t> tbytes;
                        if (HttpGetBytes(turl, tbytes, 1500)) {
                            auto cues = ParseTtmlCues(tbytes);
                            if (!cues.empty() && !cues.front().text.empty()) {
                                active_ttml_text_ = cues.front().text;
                            } else {
                                active_ttml_text_.clear();
                            }
                        }
                        break;
                    }
                }
            }

            std::vector<uint8_t> mp4;
            mp4.reserve(init_bytes.size() + seg_bytes.size());
            mp4.insert(mp4.end(), init_bytes.begin(), init_bytes.end());
            mp4.insert(mp4.end(), seg_bytes.begin(), seg_bytes.end());

            IStream* strm = SHCreateMemStream(mp4.data(), static_cast<UINT>(mp4.size()));
            if (!strm) continue;
            IMFByteStream* bs = nullptr;
            HRESULT hr = MFCreateMFByteStreamOnStream(strm, &bs);
            strm->Release();
            if (FAILED(hr) || !bs) continue;

            IMFAttributes* attr = nullptr;
            MFCreateAttributes(&attr, 2);
            attr->SetUINT32(MF_SOURCE_READER_ENABLE_VIDEO_PROCESSING, TRUE);
            attr->SetUINT32(MF_LOW_LATENCY, TRUE);

            IMFSourceReader* sr = nullptr;
            hr = MFCreateSourceReaderFromByteStream(bs, attr, &sr);
            attr->Release();
            bs->Release();
            if (FAILED(hr) || !sr) continue;

            IMFMediaType* nv12_mt = nullptr;
            MFCreateMediaType(&nv12_mt);
            nv12_mt->SetGUID(MF_MT_MAJOR_TYPE, MFMediaType_Video);
            nv12_mt->SetGUID(MF_MT_SUBTYPE, MFVideoFormat_NV12);
            hr = sr->SetCurrentMediaType(MF_SOURCE_READER_FIRST_VIDEO_STREAM, nullptr, nv12_mt);
            nv12_mt->Release();

            UINT32 sw = 0, sh = 0;
            UINT32 fps_num = 30000, fps_den = 1001;
            IMFMediaType* cur_mt = nullptr;
            if (SUCCEEDED(sr->GetCurrentMediaType(MF_SOURCE_READER_FIRST_VIDEO_STREAM, &cur_mt))) {
                MFGetAttributeSize(cur_mt, MF_MT_FRAME_SIZE, &sw, &sh);
                MFGetAttributeRatio(cur_mt, MF_MT_FRAME_RATE, &fps_num, &fps_den);
                cur_mt->Release();
            }
            const bool decimate_2x = (target_fps_.load() <= 40u) && (fps_den > 0 && (double(fps_num) / double(fps_den)) > 40.0);

            if (SUCCEEDED(hr) && sw > 0 && sh > 0) {
                uint32_t frame_idx = 0;
                while (!stop_.load()) {
                    DWORD idx = 0, flags = 0;
                    LONGLONG ts = 0;
                    IMFSample* samp = nullptr;
                    hr = sr->ReadSample(MF_SOURCE_READER_FIRST_VIDEO_STREAM, 0, &idx, &flags, &ts, &samp);
                    if (FAILED(hr) || (flags & MF_SOURCE_READERF_ENDOFSTREAM)) break;
                    if (!samp) continue;

                    // Evenly decimate 59.94 fps -> 29.97 fps to avoid uneven beat & halve scaler CPU
                    bool keep = (!decimate_2x || ((frame_idx & 1u) == 0));
                    ++frame_idx;
                    if (keep) {
                        // Queue-driven backpressure keeps ~200 ms buffered (smaller frame count at 4K to bound RAM)
                        const size_t bp_target = (static_cast<size_t>(out_w_.load()) * out_h_.load() * (out_rgb32_.load() ? 4 : 2) > 8u * 1024u * 1024u) ? 2u : 6u;
                        while (!stop_.load()) {
                            size_t qsz = 0;
                            {
                                std::lock_guard<std::mutex> lk(state_mu_);
                                qsz = video_queue_.size();
                            }
                            if (qsz < bp_target) break;
                            Sleep(8);
                            CaptureSettings c3 = ReadCaptureSettings();
                            if (c3.channel != cfg.channel || c3.base_url != cfg.base_url) {
                                samp->Release();
                                sr->Release();
                                return;
                            }
                        }
                        if (!stop_.load()) {
                            ScaleNv12Frame(samp, sw, sh, 2 /*MFVideoInterlace_Progressive*/, ts);
                        }
                    }
                    samp->Release();
                }
            }
            sr->Release();
        }

        if (!fetched_any) {
            for (int i = 0; i < 6 && !stop_.load(); ++i) Sleep(150);
        }
    }
}

void TsMfStreamClient::StreamAtsc3DashAudio(const CaptureSettings& cfg, const std::wstring& mpd_url) {
    std::vector<uint8_t> init_bytes;
    std::string init_url_loaded;
    std::set<uint64_t> seen_t;
    bool initialized_pos = false;

    while (!stop_.load()) {
        CaptureSettings cur = ReadCaptureSettings();
        if (cur.channel != cfg.channel || cur.base_url != cfg.base_url) break;

        std::vector<uint8_t> mpd_bytes;
        if (!HttpGetBytes(mpd_url, mpd_bytes, 3000)) {
            Sleep(500);
            continue;
        }
        std::string xml(mpd_bytes.begin(), mpd_bytes.end());
        std::string pref_lang;
        for (wchar_t ch : cur.audio_lang) {
            if (ch < 128) pref_lang.push_back(static_cast<char>(tolower(ch)));
        }
        DashTrackPlan plan;
        if (!ParseDashMpd(xml, mpd_url, "audio", 0, plan, pref_lang)) {
            Sleep(500);
            continue;
        }

        std::string init_rel = plan.init_tpl;
        ReplaceAll(init_rel, "$RepresentationID$", plan.rep_id);
        std::string init_url = init_rel.empty() ? "" : (init_rel.find("://") != std::string::npos ? init_rel : (plan.base_url + init_rel));
        if (!init_url.empty() && (init_bytes.empty() || init_url != init_url_loaded)) {
            if (!HttpGetBytes(Utf8ToWideLocal(init_url), init_bytes, 5000)) {
                Sleep(500);
                continue;
            }
            init_url_loaded = init_url;
        }

        if (!initialized_pos) {
            uint64_t start_key = 0;
            bool use_anchor = false;
            ULONGLONG now_t = GetTickCount64();
            {
                std::lock_guard<std::mutex> lk(g_atsc3_sync_mu);
                if (g_atsc3_sync_ch == cfg.channel && g_atsc3_sync_key > 0 && (now_t - g_atsc3_sync_tick) < 8000) {
                    start_key = g_atsc3_sync_key;
                    use_anchor = true;
                }
            }
            if (!use_anchor && plan.segments.size() >= 6) {
                start_key = plan.segments[plan.segments.size() - 6].key;
            } else if (!use_anchor && plan.segments.size() >= 2) {
                start_key = plan.segments[plan.segments.size() - 2].key;
            } else if (!use_anchor && !plan.segments.empty()) {
                start_key = plan.segments.front().key;
            }
            if (!use_anchor && start_key > 0) {
                std::lock_guard<std::mutex> lk(g_atsc3_sync_mu);
                g_atsc3_sync_ch = cfg.channel;
                g_atsc3_sync_key = start_key;
                g_atsc3_sync_tick = now_t;
            }
            for (const auto& s : plan.segments) {
                if (s.key < start_key) seen_t.insert(s.key);
            }
            initialized_pos = true;
        }

        const uint32_t want_ch = out_audio_ch_.load();
        bool fetched_any = false;
        for (const auto& seg : plan.segments) {
            if (stop_.load()) break;
            CaptureSettings c2 = ReadCaptureSettings();
            if (c2.channel != cfg.channel || c2.base_url != cfg.base_url) return;
            if (seen_t.count(seg.key)) continue;
            seen_t.insert(seg.key);
            while (seen_t.size() > 64) seen_t.erase(seen_t.begin());

            // Keep ~1s audio buffered ahead so A/V stays synchronized with Video
            while (!stop_.load()) {
                size_t qsz = 0;
                {
                    std::lock_guard<std::mutex> lk(state_mu_);
                    qsz = audio_fifo_.size();
                }
                if (qsz < 48000u * want_ch * 2u) break;
                Sleep(40);
                CaptureSettings c3 = ReadCaptureSettings();
                if (c3.channel != cfg.channel || c3.base_url != cfg.base_url) return;
            }

            std::string seg_rel = !seg.explicit_url.empty()
                ? seg.explicit_url
                : FormatDashTemplate(plan.media_tpl, plan.rep_id, seg.key, plan.uses_number);
            std::wstring seg_url = Utf8ToWideLocal(seg_rel.find("://") != std::string::npos ? seg_rel : (plan.base_url + seg_rel));
            std::vector<uint8_t> seg_bytes;
            if (!HttpGetBytes(seg_url, seg_bytes, 5000)) continue;
            fetched_any = true;

            if (stop_.load()) break;
            std::vector<uint8_t> mp4;
            mp4.reserve(init_bytes.size() + seg_bytes.size());
            mp4.insert(mp4.end(), init_bytes.begin(), init_bytes.end());
            mp4.insert(mp4.end(), seg_bytes.begin(), seg_bytes.end());

            IStream* strm = SHCreateMemStream(mp4.data(), static_cast<UINT>(mp4.size()));
            if (!strm) continue;
            IMFByteStream* bs = nullptr;
            HRESULT hr = MFCreateMFByteStreamOnStream(strm, &bs);
            strm->Release();
            if (FAILED(hr) || !bs) continue;

            IMFSourceReader* sr = nullptr;
            hr = MFCreateSourceReaderFromByteStream(bs, nullptr, &sr);
            bs->Release();
            if (FAILED(hr) || !sr) continue;

            uint32_t dec_ch = want_ch;
            IMFMediaType* pcm_mt = nullptr;
            MFCreateMediaType(&pcm_mt);
            pcm_mt->SetGUID(MF_MT_MAJOR_TYPE, MFMediaType_Audio);
            pcm_mt->SetGUID(MF_MT_SUBTYPE, MFAudioFormat_PCM);
            pcm_mt->SetUINT32(MF_MT_AUDIO_NUM_CHANNELS, dec_ch);
            pcm_mt->SetUINT32(MF_MT_AUDIO_SAMPLES_PER_SECOND, 48000);
            pcm_mt->SetUINT32(MF_MT_AUDIO_BITS_PER_SAMPLE, 16);
            hr = sr->SetCurrentMediaType(MF_SOURCE_READER_FIRST_AUDIO_STREAM, nullptr, pcm_mt);
            if (FAILED(hr) && dec_ch == 6) {
                dec_ch = 2;
                pcm_mt->SetUINT32(MF_MT_AUDIO_NUM_CHANNELS, 2);
                hr = sr->SetCurrentMediaType(MF_SOURCE_READER_FIRST_AUDIO_STREAM, nullptr, pcm_mt);
            }
            pcm_mt->Release();

            if (SUCCEEDED(hr)) {
                // Always pull at least one sample before releasing: DolbyAc4DecMft.dll v1.0.11.0
                // access-violates in Release() if zero samples were ever processed.
                bool read_once = false;
                while (!read_once || !stop_.load()) {
                    read_once = true;
                    DWORD idx = 0, flags = 0;
                    LONGLONG ts = 0;
                    IMFSample* samp = nullptr;
                    hr = sr->ReadSample(MF_SOURCE_READER_FIRST_AUDIO_STREAM, 0, &idx, &flags, &ts, &samp);
                    if (FAILED(hr) || (flags & MF_SOURCE_READERF_ENDOFSTREAM)) break;
                    if (!samp) continue;
                    IMFMediaBuffer* buf = nullptr;
                    if (SUCCEEDED(samp->ConvertToContiguousBuffer(&buf))) {
                        BYTE* ptr = nullptr;
                        DWORD cur_len = 0;
                        if (SUCCEEDED(buf->Lock(&ptr, nullptr, &cur_len)) && cur_len > 0) {
                            if (want_ch == 6 && dec_ch == 2) {
                                size_t frames = cur_len / 4;
                                std::vector<uint8_t> up(frames * 12, 0);
                                const int16_t* s16 = reinterpret_cast<const int16_t*>(ptr);
                                int16_t* d16 = reinterpret_cast<int16_t*>(up.data());
                                for (size_t fi = 0; fi < frames; ++fi) {
                                    d16[fi * 6 + 0] = s16[fi * 2 + 0];
                                    d16[fi * 6 + 1] = s16[fi * 2 + 1];
                                }
                                std::lock_guard<std::mutex> lk(state_mu_);
                                for (uint8_t b : up) audio_fifo_.push_back(b);
                                while (audio_fifo_.size() > kMaxAudioFifoBytes) audio_fifo_.pop_front();
                                audio_chunks_decoded_.fetch_add(1);
                            } else {
                                std::lock_guard<std::mutex> lk(state_mu_);
                                for (DWORD k = 0; k < cur_len; ++k) audio_fifo_.push_back(ptr[k]);
                                while (audio_fifo_.size() > kMaxAudioFifoBytes) audio_fifo_.pop_front();
                                audio_chunks_decoded_.fetch_add(1);
                            }
                            buf->Unlock();
                        }
                        buf->Release();
                    }
                    samp->Release();
                }
            }
            sr->Release();
        }

        if (!fetched_any) {
            for (int i = 0; i < 6 && !stop_.load(); ++i) Sleep(150);
        }
    }
}

void TsMfStreamClient::ScaleAndStoreVideo(IMFSample* nv12_sample, int64_t pts_100ns) {
    if (!vdec_ || !vproc_) return;
    IMFMediaType* cur_mt = nullptr;
    if (FAILED(vdec_->GetOutputCurrentType(0, &cur_mt))) return;
    UINT32 sw = 0, sh = 0;
    UINT32 ilace = MFVideoInterlace_Progressive;
    MFGetAttributeSize(cur_mt, MF_MT_FRAME_SIZE, &sw, &sh);
    cur_mt->GetUINT32(MF_MT_INTERLACE_MODE, &ilace);
    MFVideoArea aperture = {};
    UINT32 ap_bytes = 0;
    if (SUCCEEDED(cur_mt->GetBlob(MF_MT_MINIMUM_DISPLAY_APERTURE, reinterpret_cast<UINT8*>(&aperture), sizeof(aperture), &ap_bytes)) &&
        ap_bytes == sizeof(aperture) && aperture.Area.cx > 0 && aperture.Area.cy > 0) {
        src_width_.store(static_cast<uint32_t>(aperture.Area.cx));
        src_height_.store(static_cast<uint32_t>(aperture.Area.cy));
    } else {
        src_width_.store(sw);
        src_height_.store(sh == 1088 ? 1080 : sh);
    }
    cur_mt->Release();
    if (sw == 0 || sh == 0) return;
    ScaleNv12Frame(nv12_sample, sw, sh, ilace, pts_100ns);
}

void TsMfStreamClient::ScaleNv12Frame(IMFSample* nv12_sample, uint32_t sw, uint32_t sh,
                                      uint32_t interlace_mode, int64_t pts_100ns) {
    if (!vproc_ || sw == 0 || sh == 0) return;
    src_width_.store(sw);
    src_height_.store(sh == 1088 ? 1080 : sh);

    uint32_t tw = out_w_.load();
    uint32_t th = out_h_.load();
    bool rgb32 = out_rgb32_.load();

    if (sw != vproc_in_w_ || sh != vproc_in_h_ || interlace_mode != vproc_in_interlace_ ||
        tw != vproc_out_w_ || th != vproc_out_h_ || rgb32 != vproc_out_rgb32_) {
        IMFMediaType* in_mt = nullptr;
        IMFMediaType* out_mt = nullptr;
        MFCreateMediaType(&in_mt);
        MFCreateMediaType(&out_mt);
        in_mt->SetGUID(MF_MT_MAJOR_TYPE, MFMediaType_Video);
        in_mt->SetGUID(MF_MT_SUBTYPE, MFVideoFormat_NV12);
        MFSetAttributeSize(in_mt, MF_MT_FRAME_SIZE, sw, sh);
        // Pass actual interlace mode so Microsoft Video Processor MFT deinterlaces 1080i/480i.
        in_mt->SetUINT32(MF_MT_INTERLACE_MODE, interlace_mode ? interlace_mode : MFVideoInterlace_Progressive);
        // Crop MPEG-2 1088 coded height down to visible 1080 lines (or stream aperture)
        if (sh == 1088) {
            MFVideoArea crop = {};
            crop.Area.cx = static_cast<LONG>(sw);
            crop.Area.cy = 1080;
            in_mt->SetBlob(MF_MT_MINIMUM_DISPLAY_APERTURE, reinterpret_cast<const UINT8*>(&crop), sizeof(crop));
        }
        out_mt->SetGUID(MF_MT_MAJOR_TYPE, MFMediaType_Video);
        out_mt->SetGUID(MF_MT_SUBTYPE, rgb32 ? MFVideoFormat_RGB32 : MFVideoFormat_YUY2);
        MFSetAttributeSize(out_mt, MF_MT_FRAME_SIZE, tw, th);
        out_mt->SetUINT32(MF_MT_INTERLACE_MODE, MFVideoInterlace_Progressive);

        HRESULT h1 = vproc_->SetInputType(0, in_mt, 0);
        if (FAILED(h1) && interlace_mode != MFVideoInterlace_Progressive) {
            in_mt->SetUINT32(MF_MT_INTERLACE_MODE, MFVideoInterlace_MixedInterlaceOrProgressive);
            h1 = vproc_->SetInputType(0, in_mt, 0);
        }
        HRESULT h2 = vproc_->SetOutputType(0, out_mt, 0);
        in_mt->Release();
        out_mt->Release();
        if (FAILED(h1) || FAILED(h2)) return;
        vproc_in_w_ = sw;
        vproc_in_h_ = sh;
        vproc_in_interlace_ = interlace_mode;
        vproc_out_w_ = tw;
        vproc_out_h_ = th;
        vproc_out_rgb32_ = rgb32;
        vproc_->ProcessMessage(MFT_MESSAGE_NOTIFY_BEGIN_STREAMING, 0);
        vproc_->ProcessMessage(MFT_MESSAGE_NOTIFY_START_OF_STREAM, 0);
    }

    if (FAILED(vproc_->ProcessInput(0, nv12_sample, 0))) return;

    DWORD out_bytes = static_cast<DWORD>(static_cast<size_t>(tw) * th * (rgb32 ? 4 : 2));
    if (!vproc_out_sample_ || vproc_out_bytes_ != out_bytes) {
        if (vproc_out_sample_) {
            vproc_out_sample_->Release();
            vproc_out_sample_ = nullptr;
        }
        if (!CreateSampleWithCapacity(out_bytes, &vproc_out_sample_)) return;
        vproc_out_bytes_ = out_bytes;
    }

    MFT_OUTPUT_DATA_BUFFER odb = {};
    odb.pSample = vproc_out_sample_;
    DWORD status = 0;
    HRESULT hr = vproc_->ProcessOutput(0, 1, &odb, &status);
    if (SUCCEEDED(hr)) {
        IMFMediaBuffer* buf = nullptr;
        if (SUCCEEDED(vproc_out_sample_->ConvertToContiguousBuffer(&buf))) {
            BYTE* ptr = nullptr;
            DWORD cur_len = 0;
            if (SUCCEEDED(buf->Lock(&ptr, nullptr, &cur_len)) && cur_len >= out_bytes) {
                std::vector<uint8_t> frame_data;
                {
                    std::lock_guard<std::mutex> lk(state_mu_);
                    if (!video_free_pool_.empty()) {
                        frame_data = std::move(video_free_pool_.front());
                        video_free_pool_.pop_front();
                    }
                }
                frame_data.resize(out_bytes);
                // Microsoft Video Processor MFT already emits bottom-up RGB32 (and top-down YUY2).
                memcpy(frame_data.data(), ptr, out_bytes);
                buf->Unlock();

                if (captions_enabled_.load()) {
                    if (cea608_.HasVisibleText()) {
                        cea608_.RenderOverlay(frame_data.data(), tw, th, rgb32, center_captions_.load());
                    } else if (!active_ttml_text_.empty()) {
                        Cea608Decoder ttmp;
                        ttmp.FeedPair(0x14, 0x29);
                        ttmp.FeedPair(0x14, 0x70);
                        std::string ascii;
                        for (wchar_t ch : active_ttml_text_) {
                            if (ascii.size() >= 60) break;
                            ascii.push_back((ch >= 0x20 && ch < 0x7F) ? static_cast<char>(ch) : ' ');
                        }
                        if (ascii.size() > 30) {
                            ttmp.FeedPair(0x14, 0x50);
                            for (size_t k = 0; k < 30; k += 2) {
                                ttmp.FeedPair(static_cast<uint8_t>(ascii[k]), static_cast<uint8_t>(ascii[k + 1]));
                            }
                            ttmp.FeedPair(0x14, 0x70);
                            for (size_t k = 30; k < ascii.size(); k += 2) {
                                uint8_t c2 = (k + 1 < ascii.size()) ? static_cast<uint8_t>(ascii[k + 1]) : 0;
                                ttmp.FeedPair(static_cast<uint8_t>(ascii[k]), c2);
                            }
                        } else {
                            for (size_t k = 0; k < ascii.size(); k += 2) {
                                uint8_t c2 = (k + 1 < ascii.size()) ? static_cast<uint8_t>(ascii[k + 1]) : 0;
                                ttmp.FeedPair(static_cast<uint8_t>(ascii[k]), c2);
                            }
                        }
                        ttmp.RenderOverlay(frame_data.data(), tw, th, rgb32, true);
                    }
                }

                std::lock_guard<std::mutex> lk(state_mu_);
                DecodedVideoFrame f;
                f.data = std::move(frame_data);
                f.width = tw;
                f.height = th;
                f.is_rgb32 = rgb32;
                f.pts_100ns = pts_100ns;
                video_queue_.push_back(std::move(f));
                // Byte-budgeted queue depth (~64 MB cap): 12 frames at 720p/1080p YUY2, 4 frames at 4K YUY2.
                constexpr size_t kMaxQueueBytes = 64u * 1024u * 1024u;
                const size_t max_q = (std::max<size_t>)(3u, (std::min<size_t>)(12u, kMaxQueueBytes / out_bytes));
                while (video_queue_.size() > max_q) {
                    if (video_free_pool_.size() < max_q) {
                        video_free_pool_.push_back(std::move(video_queue_.front().data));
                    }
                    video_queue_.pop_front();
                    video_frames_dropped_.fetch_add(1);
                }
                last_video_tick_ = GetTickCount64();
                video_frames_decoded_.fetch_add(1);
            } else {
                buf->Unlock();
            }
            buf->Release();
        }
    }
    if (odb.pEvents) odb.pEvents->Release();
}

void TsMfStreamClient::DecodeAudioEs(const uint8_t* es, size_t len, int64_t pts_100ns) {
    if ((!adec_ || adec_stream_type_ != audio_stream_type_) && !InitAudioPipeline(audio_stream_type_)) return;
    IMFSample* sample = nullptr;
    if (!CreateSampleFromBytes(es, len, pts_100ns, &sample)) return;
    HRESULT hr = adec_->ProcessInput(0, sample, 0);
    sample->Release();
    if (hr == MF_E_NOTACCEPTING) {
        DrainAudioMft();
        if (CreateSampleFromBytes(es, len, pts_100ns, &sample)) {
            adec_->ProcessInput(0, sample, 0);
            sample->Release();
        }
    }
    DrainAudioMft();
}

void TsMfStreamClient::DrainAudioMft() {
    if (!adec_) return;
    for (int iter = 0; iter < 32; ++iter) {
        MFT_OUTPUT_STREAM_INFO info = {};
        if (FAILED(adec_->GetOutputStreamInfo(0, &info))) break;
        bool mft_provides = (info.dwFlags & (MFT_OUTPUT_STREAM_PROVIDES_SAMPLES | MFT_OUTPUT_STREAM_CAN_PROVIDE_SAMPLES)) != 0;
        MFT_OUTPUT_DATA_BUFFER odb = {};
        if (!mft_provides) {
            DWORD cap = info.cbSize ? info.cbSize : 65536;
            if (!CreateSampleWithCapacity(cap, &odb.pSample)) break;
        }
        DWORD status = 0;
        HRESULT hr = adec_->ProcessOutput(0, 1, &odb, &status);
        if (hr == MF_E_TRANSFORM_STREAM_CHANGE) {
            if (odb.pSample) odb.pSample->Release();
            if (odb.pEvents) odb.pEvents->Release();
            SelectPreferredPcmOutput(adec_, out_audio_ch_.load(), adec_channels_, adec_rate_, adec_bits_, adec_is_float_);
            continue;
        }
        if (hr == MF_E_TRANSFORM_NEED_MORE_INPUT || FAILED(hr)) {
            if (odb.pSample) odb.pSample->Release();
            if (odb.pEvents) odb.pEvents->Release();
            break;
        }
        if (odb.pSample) {
            StoreAudioSample(odb.pSample);
            odb.pSample->Release();
        }
        if (odb.pEvents) odb.pEvents->Release();
    }
}

void TsMfStreamClient::StoreAudioSample(IMFSample* pcm_sample) {
    IMFMediaBuffer* buf = nullptr;
    if (FAILED(pcm_sample->ConvertToContiguousBuffer(&buf))) return;
    BYTE* ptr = nullptr;
    DWORD cur_len = 0;
    const uint32_t want_ch = out_audio_ch_.load();
    if (SUCCEEDED(buf->Lock(&ptr, nullptr, &cur_len)) && cur_len > 0 && adec_channels_ > 0) {
        std::vector<uint8_t> out_pcm;
        if (!adec_is_float_ && adec_bits_ == 16 && adec_channels_ == want_ch) {
            out_pcm.assign(ptr, ptr + cur_len);
        } else if (want_ch == 6) {
            size_t frames = adec_is_float_
                ? (cur_len / (sizeof(float) * adec_channels_))
                : (cur_len / (sizeof(int16_t) * adec_channels_));
            out_pcm.assign(frames * 12, 0);
            int16_t* dst = reinterpret_cast<int16_t*>(out_pcm.data());
            for (size_t i = 0; i < frames; ++i) {
                for (uint32_t c = 0; c < 6; ++c) {
                    if (c < adec_channels_) {
                        dst[i * 6 + c] = adec_is_float_
                            ? FloatToI16(reinterpret_cast<const float*>(ptr)[i * adec_channels_ + c])
                            : reinterpret_cast<const int16_t*>(ptr)[i * adec_channels_ + c];
                    }
                }
            }
        } else if (adec_is_float_) {
            size_t frames = cur_len / (sizeof(float) * adec_channels_);
            out_pcm.resize(frames * 4);
            const float* src = reinterpret_cast<const float*>(ptr);
            int16_t* dst = reinterpret_cast<int16_t*>(out_pcm.data());
            for (size_t i = 0; i < frames; ++i) {
                float l = src[i * adec_channels_ + 0];
                float r = (adec_channels_ > 1) ? src[i * adec_channels_ + 1] : l;
                if (adec_channels_ >= 6) {
                    float c = src[i * adec_channels_ + 2] * 0.707f;
                    l = (l + c + src[i * adec_channels_ + 4] * 0.5f) * 0.55f;
                    r = (r + c + src[i * adec_channels_ + 5] * 0.5f) * 0.55f;
                }
                dst[i * 2 + 0] = FloatToI16(l);
                dst[i * 2 + 1] = FloatToI16(r);
            }
        } else if (!adec_is_float_ && adec_bits_ == 16) {
            size_t frames = cur_len / (sizeof(int16_t) * adec_channels_);
            out_pcm.resize(frames * 4);
            const int16_t* src = reinterpret_cast<const int16_t*>(ptr);
            int16_t* dst = reinterpret_cast<int16_t*>(out_pcm.data());
            for (size_t i = 0; i < frames; ++i) {
                dst[i * 2 + 0] = src[i * adec_channels_ + 0];
                dst[i * 2 + 1] = (adec_channels_ > 1) ? src[i * adec_channels_ + 1] : src[i * adec_channels_ + 0];
            }
        }
        buf->Unlock();

        if (!out_pcm.empty()) {
            std::lock_guard<std::mutex> lk(state_mu_);
            for (uint8_t b : out_pcm) audio_fifo_.push_back(b);
            while (audio_fifo_.size() > kMaxAudioFifoBytes) audio_fifo_.pop_front();
            audio_chunks_decoded_.fetch_add(1);
        }
    }
    buf->Release();
}
