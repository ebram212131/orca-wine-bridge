/*
 * wine_a11y_hook.c — Lock-free in-process WH_CALLWNDPROC + WH_GETMESSAGE hook DLL.
 *
 * Captures WM_CHAR and WM_MENUSELECT inside target Wine processes and writes
 * events into a shared-memory ring buffer, notifying the matching
 * wine-a11y-bridge agent via asynchronous PostMessageW (never blocks or
 * deadlocks). The 64-bit build serves 64-bit processes, the 32-bit build
 * serves WoW64 ones — a global hook of one bitness can never load into a
 * process of the other, which is exactly why both agents run side by side.
 * When the agent of this DLL's own bitness is not running, events fall back
 * to the other agent's window/ring pair (the layouts are identical).
 */

#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <wchar.h>

#include "bridge_ipc.h"

static HookRingBuffer *g_ring = NULL;
static HANDLE g_map = NULL;

static HookRingBuffer *get_ring(void) {
    if (g_ring) return g_ring;
    /* Open the ring that belongs to the agent we found: same bitness first,
     * the other agent's names second. */
    const wchar_t *names[2] = { RING_NAME, RING_NAME_ALT };
    for (int i = 0; i < 2; i++) {
        HANDLE h = OpenFileMappingW(FILE_MAP_ALL_ACCESS, FALSE, names[i]);
        if (!h) continue;
        HookRingBuffer *p = (HookRingBuffer *)MapViewOfFile(h, FILE_MAP_ALL_ACCESS, 0, 0, sizeof(HookRingBuffer));
        if (!p) {
            CloseHandle(h);
            continue;
        }
        g_map = h;
        g_ring = p;
        return g_ring;
    }
    return NULL;
}

static void push_ring_event(const HookRingSlot *src) {
    /* The agent window of this DLL's bitness first, the other bitness's
     * agent second; the ring opened in get_ring() follows whichever agent
     * actually answered. */
    HWND bridge = FindWindowExW(HWND_MESSAGE, NULL, BRIDGE_WND_CLASS, NULL);
    if (!bridge) bridge = FindWindowExW(HWND_MESSAGE, NULL, BRIDGE_WND_CLASS_ALT, NULL);
    if (!bridge) return;
    HookRingBuffer *ring = get_ring();
    if (!ring) return;
    LONG idx = (InterlockedIncrement(&ring->write_idx) - 1) & (RING_SLOTS - 1);
    ring->slots[idx] = *src;
    MemoryBarrier();
    PostMessageW(bridge, WM_HOOK_EVENT, (WPARAM)idx, 0);
}

static void clean_menu_text(const wchar_t *src, wchar_t *dst, size_t dst_sz) {
    size_t j = 0;
    for (size_t i = 0; src[i] && j + 1 < dst_sz; i++) {
        if (src[i] == L'&') {
            if (src[i + 1] == L'&') {
                dst[j++] = L'&';
                i++;
            }
            continue;
        }
        if (src[i] == L'\t') {
            dst[j++] = L' ';
            continue;
        }
        dst[j++] = src[i];
    }
    dst[j] = L'\0';
}

__declspec(dllexport) LRESULT CALLBACK wine_getmsg_hook_proc(int code, WPARAM wParam, LPARAM lParam) {
    if (code == HC_ACTION && wParam == PM_REMOVE && lParam) {
        MSG *m = (MSG *)lParam;
        if (m->message == WM_CHAR) {
            wchar_t ch = (wchar_t)m->wParam;
            if (ch >= 0x20 || ch == L'\b' || ch == L'\r' || ch == L'\t') {
                HookRingSlot slot;
                memset(&slot, 0, sizeof(slot));
                slot.kind = EVT_TYPED_CHAR;
                slot.pid = GetCurrentProcessId();
                slot.hwnd_val = (ULONGLONG)(ULONG_PTR)m->hwnd;
                slot.text[0] = ch;
                push_ring_event(&slot);
            }
        } else if (m->message == WM_KEYDOWN) {
            WPARAM vk = m->wParam;
            if (vk == VK_UP || vk == VK_DOWN || vk == VK_LEFT || vk == VK_RIGHT ||
                vk == VK_HOME || vk == VK_END || vk == VK_PRIOR || vk == VK_NEXT ||
                vk == VK_SPACE || vk == VK_TAB || vk == VK_RETURN ||
                ((GetKeyState(VK_CONTROL) & 0x8000) && (vk == 'A' || vk == 'X' || vk == 'V' || vk == 'Z'))) {
                HookRingSlot slot;
                memset(&slot, 0, sizeof(slot));
                slot.kind = EVT_NAV_HINT;
                slot.pid = GetCurrentProcessId();
                slot.hwnd_val = (ULONGLONG)(ULONG_PTR)m->hwnd;
                slot.item = (UINT)vk;
                push_ring_event(&slot);
            }
        } else if (m->message == WM_LBUTTONUP) {
            HookRingSlot slot;
            memset(&slot, 0, sizeof(slot));
            slot.kind = EVT_NAV_HINT;
            slot.pid = GetCurrentProcessId();
            slot.hwnd_val = (ULONGLONG)(ULONG_PTR)m->hwnd;
            push_ring_event(&slot);
        }
    }
    return CallNextHookEx(NULL, code, wParam, lParam);
}

__declspec(dllexport) LRESULT CALLBACK wine_menu_hook_proc(int code, WPARAM wParam, LPARAM lParam) {
    if (code >= 0 && lParam) {
        CWPSTRUCT *cwp = (CWPSTRUCT *)lParam;
        if (cwp->message == WM_MENUSELECT) {
            HookRingSlot slot;
            memset(&slot, 0, sizeof(slot));
            slot.pid = GetCurrentProcessId();
            slot.hwnd_val = (ULONGLONG)(ULONG_PTR)cwp->hwnd;
            slot.item = LOWORD(cwp->wParam);
            slot.flags = HIWORD(cwp->wParam);
            HMENU hMenu = (HMENU)cwp->lParam;

            if (slot.flags == 0xFFFF && hMenu == NULL) {
                slot.kind = EVT_MENU_CLOSE;
                push_ring_event(&slot);
            } else if (hMenu) {
                wchar_t raw[256] = L"";
                UINT byPos = (slot.flags & MF_POPUP) ? MF_BYPOSITION : MF_BYCOMMAND;
                if (GetMenuStringW(hMenu, slot.item, raw, 256, byPos) > 0) {
                    slot.kind = EVT_MENU_SELECT;
                    clean_menu_text(raw, slot.text, 256);
                    if (slot.text[0] != L'\0') {
                        push_ring_event(&slot);
                    }
                }
            }
        }
    }
    return CallNextHookEx(NULL, code, wParam, lParam);
}
