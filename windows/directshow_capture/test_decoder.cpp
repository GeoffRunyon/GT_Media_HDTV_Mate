#include "ts_mf_decoder.h"
#include <cstdio>
#include <vector>

HINSTANCE g_hinst = nullptr;

static void SaveBmp(const char* path, const std::vector<uint8_t>& bottom_up_bgra, uint32_t w, uint32_t h) {
    FILE* f = nullptr;
    if (fopen_s(&f, path, "wb") != 0 || !f) return;
    BITMAPFILEHEADER fh = {};
    BITMAPINFOHEADER ih = {};
    ih.biSize = sizeof(ih);
    ih.biWidth = static_cast<LONG>(w);
    ih.biHeight = static_cast<LONG>(h); // bottom-up
    ih.biPlanes = 1;
    ih.biBitCount = 32;
    ih.biCompression = BI_RGB;
    ih.biSizeImage = static_cast<DWORD>(bottom_up_bgra.size());
    fh.bfType = 0x4D42;
    fh.bfOffBits = sizeof(fh) + sizeof(ih);
    fh.bfSize = fh.bfOffBits + ih.biSizeImage;
    fwrite(&fh, sizeof(fh), 1, f);
    fwrite(&ih, sizeof(ih), 1, f);
    fwrite(bottom_up_bgra.data(), 1, bottom_up_bgra.size(), f);
    fclose(f);
}

int wmain(int argc, wchar_t** argv) {
    if (argc < 2) {
        printf("Usage: test_decoder <file.ts> [out.bmp]\n");
        return 2;
    }
    const uint32_t tw = 1280, th = 720;
    TsMfStreamClient cli(TsMfStreamClient::OutputMode::Both, tw, th, true);
    cli.StartFile(argv[1]);
    for (int i = 0; i < 60; ++i) {
        Sleep(100);
        if (cli.VideoFramesDecoded() >= 30 && cli.AudioChunksDecoded() >= 30) break;
    }
    Sleep(500);
    std::vector<uint8_t> frame;
    bool is_live = false;
    bool got_v = cli.GetLatestVideoFrame(frame, tw, th, true, is_live);
    std::vector<uint8_t> pcm(48000 * 4);
    size_t got_a = cli.PopAudioPcm(pcm.data(), pcm.size());
    int16_t peak = 0;
    for (size_t i = 0; i + 1 < got_a; i += 2) {
        int16_t s = *reinterpret_cast<int16_t*>(&pcm[i]);
        int a = s < 0 ? -s : s;
        if (a > peak) peak = static_cast<int16_t>(a);
    }
    cli.Stop();
    printf("Arch=%zu src=%ux%u video_frames=%llu audio_chunks=%llu got_v=%d is_live=%d pcm_bytes=%zu audio_peak=%d\n",
           sizeof(void*), cli.SourceWidth(), cli.SourceHeight(),
           static_cast<unsigned long long>(cli.VideoFramesDecoded()),
           static_cast<unsigned long long>(cli.AudioChunksDecoded()),
           got_v ? 1 : 0, is_live ? 1 : 0, got_a, static_cast<int>(peak));
    if (got_v && argc >= 3) {
        char path[512] = {};
        WideCharToMultiByte(CP_ACP, 0, argv[2], -1, path, 511, nullptr, nullptr);
        SaveBmp(path, frame, tw, th);
        printf("Saved BMP: %s\n", path);
    }
    return (cli.VideoFramesDecoded() > 0 && cli.AudioChunksDecoded() > 0) ? 0 : 1;
}
