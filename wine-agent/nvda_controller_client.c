/*
 * nvda_controller_client.c — Wine-side NVDA Controller Client DLL
 * (nvdaControllerClient64.dll / nvdaControllerClient32.dll).
 *
 * Implements the official nvdaController_* ABI used by Windows audio games
 * and accessibility-aware apps, forwarding speech, cancel, braille, and SSML
 * calls lock-free via Local\WineA11yCtrlRing to wine-a11y-bridge.exe -> Linda.
 */

#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <wchar.h>

#define BRIDGE_WND_CLASS L"WineA11yBridgeMsgWnd"
#define CTRL_RING_NAME   L"Local\\WineA11yCtrlRing"
#define WM_CTRL_EVENT    (WM_USER + 201)
#define CTRL_RING_SLOTS  16
#define CTRL_TEXT_CHARS  2048

#define CTRL_SPEAK_TEXT    1
#define CTRL_CANCEL_SPEECH 2
#define CTRL_BRAILLE_MSG   3

#ifndef RPC_S_SERVER_UNAVAILABLE
#define RPC_S_SERVER_UNAVAILABLE 1722L
#endif

typedef struct {
    DWORD kind;
    DWORD pid;
    wchar_t text[CTRL_TEXT_CHARS];
} CtrlRingSlot;

typedef struct {
    volatile LONG write_idx;
    CtrlRingSlot slots[CTRL_RING_SLOTS];
} CtrlRingBuffer;

static CtrlRingBuffer *g_ctrl_ring = NULL;
static HANDLE g_ctrl_map = NULL;

static CtrlRingBuffer *get_ctrl_ring(void) {
    if (g_ctrl_ring) return g_ctrl_ring;
    HANDLE h = OpenFileMappingW(FILE_MAP_ALL_ACCESS, FALSE, CTRL_RING_NAME);
    if (!h) return NULL;
    CtrlRingBuffer *p = (CtrlRingBuffer *)MapViewOfFile(
        h, FILE_MAP_ALL_ACCESS, 0, 0, sizeof(CtrlRingBuffer));
    if (!p) {
        CloseHandle(h);
        return NULL;
    }
    g_ctrl_map = h;
    g_ctrl_ring = p;
    return g_ctrl_ring;
}

static unsigned long send_ctrl(DWORD kind, const wchar_t *text) {
    HWND bridge = FindWindowExW(HWND_MESSAGE, NULL, BRIDGE_WND_CLASS, NULL);
    if (!bridge) return (unsigned long)RPC_S_SERVER_UNAVAILABLE;
    CtrlRingBuffer *ring = get_ctrl_ring();
    if (!ring) return (unsigned long)RPC_S_SERVER_UNAVAILABLE;

    LONG idx = (InterlockedIncrement(&ring->write_idx) - 1) & (CTRL_RING_SLOTS - 1);
    ring->slots[idx].kind = kind;
    ring->slots[idx].pid = GetCurrentProcessId();
    if (text) {
        wcsncpy(ring->slots[idx].text, text, CTRL_TEXT_CHARS - 1);
        ring->slots[idx].text[CTRL_TEXT_CHARS - 1] = L'\0';
    } else {
        ring->slots[idx].text[0] = L'\0';
    }
    MemoryBarrier();
    PostMessageW(bridge, WM_CTRL_EVENT, (WPARAM)idx, 0);
    return ERROR_SUCCESS;
}

__declspec(dllexport) unsigned long __stdcall nvdaController_testIfRunning(void) {
    HWND bridge = FindWindowExW(HWND_MESSAGE, NULL, BRIDGE_WND_CLASS, NULL);
    return bridge ? ERROR_SUCCESS : (unsigned long)RPC_S_SERVER_UNAVAILABLE;
}

__declspec(dllexport) unsigned long __stdcall nvdaController_speakText(const wchar_t *text) {
    if (!text) return ERROR_SUCCESS;
    return send_ctrl(CTRL_SPEAK_TEXT, text);
}

__declspec(dllexport) unsigned long __stdcall nvdaController_cancelSpeech(void) {
    return send_ctrl(CTRL_CANCEL_SPEECH, NULL);
}

__declspec(dllexport) unsigned long __stdcall nvdaController_brailleMessage(const wchar_t *message) {
    if (!message) return ERROR_SUCCESS;
    return send_ctrl(CTRL_BRAILLE_MSG, message);
}

__declspec(dllexport) unsigned long __stdcall nvdaController_speakSsml(
    const wchar_t *ssml, const int symbolLevel, const int priority, const int asynchronous
) {
    (void)symbolLevel;
    (void)priority;
    (void)asynchronous;
    if (!ssml) return ERROR_SUCCESS;
    wchar_t plain[CTRL_TEXT_CHARS];
    size_t j = 0;
    int in_tag = 0;
    for (size_t i = 0; ssml[i] && j + 1 < CTRL_TEXT_CHARS; i++) {
        if (ssml[i] == L'<') {
            in_tag = 1;
            continue;
        }
        if (ssml[i] == L'>') {
            in_tag = 0;
            if (j > 0 && plain[j - 1] != L' ') plain[j++] = L' ';
            continue;
        }
        if (!in_tag) {
            plain[j++] = ssml[i];
        }
    }
    plain[j] = L'\0';
    return send_ctrl(CTRL_SPEAK_TEXT, plain);
}

__declspec(dllexport) unsigned long __stdcall nvdaController_onSsmlMarkReached(const wchar_t *mark) {
    (void)mark;
    return ERROR_SUCCESS;
}

__declspec(dllexport) unsigned long __stdcall nvdaController_setAppSleepMode(const int mode) {
    (void)mode;
    return ERROR_SUCCESS;
}

BOOL WINAPI DllMain(HINSTANCE hinst, DWORD reason, LPVOID reserved) {
    (void)hinst;
    (void)reserved;
    if (reason == DLL_PROCESS_DETACH) {
        if (g_ctrl_ring) UnmapViewOfFile(g_ctrl_ring);
        if (g_ctrl_map) CloseHandle(g_ctrl_map);
        g_ctrl_ring = NULL;
        g_ctrl_map = NULL;
    }
    return TRUE;
}
