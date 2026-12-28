// 游戏汉化专用启动器（原生 C，单文件，不改动原版 RenpyThief.exe）
// 用法：GameLauncher.exe "<游戏EXE完整路径>"（由桌面 .lnk 或游戏目录下 缓存版一键汉化.lnk 调用）
// 行为：
// 1. 启动或复用 翻译缓存助手（位于上级 翻译缓存助手\app\翻译缓存助手.exe）
// 2. 若 RenpyThief.exe 未运行：以纯游戏 EXE 路径作为参数启动它（自动送入注入流程，无需手动拖入）
//    若 RenpyThief.exe 已在运行：不重复拉起主程序（避免工具单实例冲突）
#include <winsock2.h>
#include <windows.h>
#include <tlhelp32.h>
#include <stdio.h>

BOOL IsProcessRunning(const wchar_t* exeName) {
    HANDLE snap = CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0);
    if (snap == INVALID_HANDLE_VALUE) return FALSE;
    PROCESSENTRY32W pe;
    pe.dwSize = sizeof(pe);
    BOOL found = FALSE;
    if (Process32FirstW(snap, &pe)) {
        do {
            if (_wcsicmp(pe.szExeFile, exeName) == 0) { found = TRUE; break; }
        } while (Process32NextW(snap, &pe));
    }
    CloseHandle(snap);
    return found;
}

BOOL IsHelperHealthy(void) {
    BOOL ok = FALSE;
    WSADATA wsa;
    if (WSAStartup(MAKEWORD(2,2), &wsa) == 0) {
        SOCKET s = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
        if (s != INVALID_SOCKET) {
            DWORD tv = 1500;
            setsockopt(s, SOL_SOCKET, SO_RCVTIMEO, (const char*)&tv, sizeof(tv));
            setsockopt(s, SOL_SOCKET, SO_SNDTIMEO, (const char*)&tv, sizeof(tv));
            struct sockaddr_in a;
            a.sin_family = AF_INET;
            a.sin_port = htons(18991);
            a.sin_addr.s_addr = htonl(0x0100007F);
            if (connect(s, (struct sockaddr*)&a, sizeof(a)) == 0) {
                const char* req = "GET /status HTTP/1.0\r\nHost: 127.0.0.1\r\n\r\n";
                if (send(s, req, (int)strlen(req), 0) > 0) {
                    char b[256];
                    int n = recv(s, b, 255, 0);
                    if (n > 0) { b[n] = 0; if (strstr(b, "200 OK")) ok = TRUE; }
                }
            }
            closesocket(s);
        }
        WSACleanup();
    }
    return ok;
}

void KillZombieHelper(void) {
    HANDLE snap = CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0);
    if (snap == INVALID_HANDLE_VALUE) return;
    PROCESSENTRY32W pe;
    pe.dwSize = sizeof(pe);
    if (Process32FirstW(snap, &pe)) {
        do {
            if (_wcsicmp(pe.szExeFile, L"翻译缓存助手.exe") == 0) {
                HANDLE h = OpenProcess(PROCESS_TERMINATE, FALSE, pe.th32ProcessID);
                if (h) { TerminateProcess(h, 1); CloseHandle(h); }
            }
        } while (Process32NextW(snap, &pe));
    }
    CloseHandle(snap);
    Sleep(400);
}

// 找到与 GameLauncher.exe 同目录的 RenpyThief.exe
void FindRenpyThief(wchar_t* outPath, wchar_t* outDir) {
    GetModuleFileNameW(NULL, outPath, MAX_PATH);
    wchar_t* sl = wcsrchr(outPath, L'\\');
    if (sl) *sl = L'\0';
    wcscpy_s(outDir, MAX_PATH, outPath);

    // 检查当前目录是否直接有 RenpyThief.exe；没有则往上一级找（兼容放在“翻译缓存助手”子目录内的情况）
    wchar_t testPath[MAX_PATH];
    _snwprintf_s(testPath, MAX_PATH, _TRUNCATE, L"%s\\RenpyThief.exe", outDir);
    if (GetFileAttributesW(testPath) == INVALID_FILE_ATTRIBUTES) {
        wchar_t* sl2 = wcsrchr(outDir, L'\\');
        if (sl2) *sl2 = L'\0';
    }
    _snwprintf_s(outPath, MAX_PATH, _TRUNCATE, L"%s\\RenpyThief.exe", outDir);
}

int WINAPI wWinMain(HINSTANCE hInst, HINSTANCE hPrev, PWSTR lpCmdLine, int nShowCmd) {
    if (!lpCmdLine || !*lpCmdLine) {
        MessageBoxW(NULL, L"启动器参数缺失：未指定要注入的游戏路径。", L"游戏汉化启动器", MB_OK | MB_ICONWARNING);
        return 1;
    }
    // lpCmdLine 可能自带引号，去掉首尾引号
    wchar_t gameExe[MAX_PATH];
    wcscpy_s(gameExe, MAX_PATH, lpCmdLine);
    size_t glen = wcslen(gameExe);
    while (glen > 0 && gameExe[glen-1] == L' ') gameExe[--glen] = L'\0';
    if (glen >= 2 && gameExe[0] == L'"' && gameExe[glen-1] == L'"') {
        gameExe[glen-1] = L'\0';
        memmove(gameExe, gameExe+1, (glen-1)*sizeof(wchar_t));
    }

    if (GetFileAttributesW(gameExe) == INVALID_FILE_ATTRIBUTES) {
        MessageBoxW(NULL, gameExe, L"未找到游戏程序（请检查路径是否存在）", MB_OK | MB_ICONERROR);
        return 1;
    }

    wchar_t renpyExe[MAX_PATH], toolDir[MAX_PATH];
    FindRenpyThief(renpyExe, toolDir);
    if (GetFileAttributesW(renpyExe) == INVALID_FILE_ATTRIBUTES) {
        MessageBoxW(NULL, L"同级目录下未找到 RenpyThief.exe（请把本启动器放在汉化工具根目录）", L"游戏汉化启动器", MB_OK | MB_ICONERROR);
        return 1;
    }

    // 1. 确保缓存助手在运行且健康
    if (!IsHelperHealthy()) {
        KillZombieHelper();
        wchar_t mgrExe[MAX_PATH];
        // 缓存助手目录：若 toolDir 本身就是“翻译缓存助手”文件夹，直接用 toolDir\app；否则用 toolDir\翻译缓存助手\app
        wchar_t cand1[MAX_PATH], cand2[MAX_PATH];
        _snwprintf_s(cand1, MAX_PATH, _TRUNCATE, L"%s\\app\\翻译缓存助手.exe", toolDir);
        _snwprintf_s(cand2, MAX_PATH, _TRUNCATE, L"%s\\翻译缓存助手\\app\\翻译缓存助手.exe", toolDir);
        wchar_t workDir[MAX_PATH];
        if (GetFileAttributesW(cand1) != INVALID_FILE_ATTRIBUTES) {
            wcscpy_s(mgrExe, MAX_PATH, cand1);
            _snwprintf_s(workDir, MAX_PATH, _TRUNCATE, L"%s\\app", toolDir);
        } else {
            wcscpy_s(mgrExe, MAX_PATH, cand2);
            _snwprintf_s(workDir, MAX_PATH, _TRUNCATE, L"%s\\翻译缓存助手\\app", toolDir);
        }
        if (GetFileAttributesW(mgrExe) != INVALID_FILE_ATTRIBUTES) {
            wchar_t cmd[MAX_PATH*2];
            _snwprintf_s(cmd, MAX_PATH*2, _TRUNCATE, L"\"%s\"", mgrExe);
            STARTUPINFOW si; PROCESS_INFORMATION pi;
            ZeroMemory(&si, sizeof(si)); si.cb = sizeof(si); ZeroMemory(&pi, sizeof(pi));
            if (CreateProcessW(NULL, cmd, NULL, NULL, FALSE, 0, NULL, workDir, &si, &pi)) {
                CloseHandle(pi.hProcess); CloseHandle(pi.hThread);
            }
        }
    }

    // 2. 启动汉化工具并自动送入游戏
    if (!IsProcessRunning(L"RenpyThief.exe")) {
        wchar_t args[MAX_PATH + 16];
        _snwprintf_s(args, MAX_PATH+16, _TRUNCATE, L"\"%s\" \"%s\"", renpyExe, gameExe);
        STARTUPINFOW si; PROCESS_INFORMATION pi;
        ZeroMemory(&si, sizeof(si)); si.cb = sizeof(si); ZeroMemory(&pi, sizeof(pi));
        if (CreateProcessW(NULL, args, NULL, NULL, FALSE, 0, NULL, toolDir, &si, &pi)) {
            CloseHandle(pi.hProcess); CloseHandle(pi.hThread);
        }
    }
    // 工具已在运行时不再重复启动，避免多实例冲突
    return 0;
}
