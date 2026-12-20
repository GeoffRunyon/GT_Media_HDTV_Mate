#include <windows.h>
#include <cstdio>
#include <cstdlib>
#include <string>

#define IDR_PAYLOAD_ZIP 101

static bool WriteResourceToFile(int res_id, const std::wstring& out_path) {
    HRSRC hr = FindResourceW(nullptr, MAKEINTRESOURCEW(res_id), RT_RCDATA);
    if (!hr) return false;
    DWORD sz = SizeofResource(nullptr, hr);
    HGLOBAL hg = LoadResource(nullptr, hr);
    if (!hg || sz == 0) return false;
    const void* ptr = LockResource(hg);
    if (!ptr) return false;

    HANDLE fh = CreateFileW(out_path.c_str(), GENERIC_WRITE, 0, nullptr, CREATE_ALWAYS, FILE_ATTRIBUTE_NORMAL, nullptr);
    if (fh == INVALID_HANDLE_VALUE) return false;
    DWORD wr = 0;
    BOOL ok = WriteFile(fh, ptr, sz, &wr, nullptr) && (wr == sz);
    CloseHandle(fh);
    return ok != FALSE;
}

static void RemoveTreeW(const std::wstring& dir) {
    std::wstring cmd = L"cmd.exe /c rmdir /s /q \"" + dir + L"\"";
    STARTUPINFOW si = {};
    si.cb = sizeof(si);
    si.dwFlags = STARTF_USESHOWWINDOW;
    si.wShowWindow = SW_HIDE;
    PROCESS_INFORMATION pi = {};
    if (CreateProcessW(nullptr, cmd.data(), nullptr, nullptr, FALSE, CREATE_NO_WINDOW, nullptr, nullptr, &si, &pi)) {
        WaitForSingleObject(pi.hProcess, 15000);
        CloseHandle(pi.hThread);
        CloseHandle(pi.hProcess);
    }
}

int WINAPI wWinMain(HINSTANCE, HINSTANCE, LPWSTR, int) {
    if (MessageBoxW(nullptr,
                    L"Install GTMEDIA HD TV Mate user-space daemon and x64/x86 DirectShow capture devices?\n\n"
                    L"This will extract files to %ProgramFiles%\\GTMEDIA HD TV Mate, set up Python venv (if Python is installed), "
                    L"and register the DirectShow capture devices.",
                    L"GTMEDIA HD TV Mate Setup",
                    MB_OKCANCEL | MB_ICONINFORMATION) != IDOK) {
        return 0;
    }

    wchar_t temp_root[MAX_PATH] = {};
    if (!GetTempPathW(MAX_PATH, temp_root)) return 1;
    std::wstring ext = std::wstring(temp_root) + L"GTMediaHDTVMate_Setup_" + std::to_wstring(GetTickCount64());
    CreateDirectoryW(ext.c_str(), nullptr);
    std::wstring zip_path = ext + L"\\payload.zip";

    if (!WriteResourceToFile(IDR_PAYLOAD_ZIP, zip_path)) {
        MessageBoxW(nullptr, L"Failed to extract embedded installer payload.", L"GTMEDIA Setup Error", MB_ICONERROR);
        RemoveTreeW(ext);
        return 2;
    }

    std::wstring ps_cmd =
        L"powershell.exe -NoProfile -ExecutionPolicy Bypass -Command \""
        L"Expand-Archive -LiteralPath '" + zip_path + L"' -DestinationPath '" + ext + L"' -Force; "
        L"& '" + ext + L"\\gtmedia_install.ps1'\"";

    STARTUPINFOW si = {};
    si.cb = sizeof(si);
    PROCESS_INFORMATION pi = {};
    DWORD exit_code = 1;
    if (CreateProcessW(nullptr, ps_cmd.data(), nullptr, nullptr, FALSE, 0, nullptr, nullptr, &si, &pi)) {
        WaitForSingleObject(pi.hProcess, INFINITE);
        GetExitCodeProcess(pi.hProcess, &exit_code);
        CloseHandle(pi.hThread);
        CloseHandle(pi.hProcess);
    }

    RemoveTreeW(ext);
    if (exit_code == 0) {
        MessageBoxW(nullptr,
                    L"GTMEDIA HD TV Mate installation completed!\n\n"
                    L"Open VLC -> Media -> Open Capture Device -> DirectShow -> 'GTMEDIA HD TV Mate'.\n"
                    L"Make sure WinUSB is bound for 23E2:2B02 and dvb-usb-hdtvmate.fw is placed in firmware\\.",
                    L"GTMEDIA HD TV Mate Setup",
                    MB_OK | MB_ICONINFORMATION);
    } else {
        wchar_t msg[160] = {};
        swprintf_s(msg, L"Installer exited with code %lu. Check PowerShell output or run windows\\setup_check.ps1.", exit_code);
        MessageBoxW(nullptr, msg, L"GTMEDIA Setup", MB_ICONWARNING);
    }
    return static_cast<int>(exit_code);
}
