/*
 * wine_a11y_hook32_host.c — Lightweight 32-bit (WoW64) host process that
 * installs WH_CALLWNDPROC and WH_GETMESSAGE hooks using wine-a11y-hook32.dll
 * and exits when the parent 64-bit bridge process closes or posts WM_CLOSE.
 */

#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <wchar.h>

#define HOOK32_WND_CLASS L"WineA11yHook32HostWnd"

static LRESULT CALLBACK hook32_wnd_proc(HWND hwnd, UINT msg, WPARAM wParam, LPARAM lParam) {
    if (msg == WM_CLOSE || msg == WM_DESTROY) {
        PostQuitMessage(0);
        return 0;
    }
    return DefWindowProcW(hwnd, msg, wParam, lParam);
}

int WINAPI wWinMain(HINSTANCE hInst, HINSTANCE prev, LPWSTR cmd, int show) {
    (void)prev; (void)cmd; (void)show;

    WNDCLASSW wc;
    memset(&wc, 0, sizeof(wc));
    wc.lpfnWndProc = hook32_wnd_proc;
    wc.hInstance = hInst;
    wc.lpszClassName = HOOK32_WND_CLASS;
    RegisterClassW(&wc);
    HWND msg_wnd = CreateWindowExW(0, HOOK32_WND_CLASS, L"", 0, 0, 0, 0, 0,
                                   HWND_MESSAGE, NULL, hInst, NULL);

    HMODULE hook_dll = NULL;
    HHOOK menu_hook = NULL;
    HHOOK getmsg_hook = NULL;
    wchar_t exe_path[MAX_PATH] = L"";
    if (GetModuleFileNameW(NULL, exe_path, MAX_PATH) > 0) {
        wchar_t *slash = wcsrchr(exe_path, L'\\');
        if (slash) {
            wcscpy(slash + 1, L"wine-a11y-hook32.dll");
            hook_dll = LoadLibraryW(exe_path);
            if (hook_dll) {
                HOOKPROC hp = (HOOKPROC)GetProcAddress(hook_dll, "wine_menu_hook_proc");
                if (hp) menu_hook = SetWindowsHookExW(WH_CALLWNDPROC, hp, hook_dll, 0);
                HOOKPROC gp = (HOOKPROC)GetProcAddress(hook_dll, "wine_getmsg_hook_proc");
                if (gp) getmsg_hook = SetWindowsHookExW(WH_GETMESSAGE, gp, hook_dll, 0);
            }
        }
    }

    MSG msg;
    while (GetMessageW(&msg, NULL, 0, 0) > 0) {
        TranslateMessage(&msg);
        DispatchMessageW(&msg);
    }

    if (getmsg_hook) UnhookWindowsHookEx(getmsg_hook);
    if (menu_hook) UnhookWindowsHookEx(menu_hook);
    if (hook_dll) FreeLibrary(hook_dll);
    if (msg_wnd) DestroyWindow(msg_wnd);
    return 0;
}
