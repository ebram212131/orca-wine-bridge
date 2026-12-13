/*
 * wine_a11y_hook.c — Lock-free in-process WH_CALLWNDPROC + WH_GETMESSAGE
 * hook DLL.
 *
 * Captures WM_CHAR, WM_MENUSELECT and WM_EXITMENULOOP inside target Wine
 * processes and writes events into a shared-memory ring buffer, notifying the
 * matching wine-a11y-bridge agent via asynchronous PostMessageW (never blocks
 * or deadlocks). Menu selections carry the full wine-access payload: name,
 * keyboard shortcut, submenu/checked/disabled flags, one-based position and
 * non-separator count inside the menu, and the owner window title.
 * The 64-bit build serves 64-bit processes, the 32-bit build
 * serves WoW64 ones — a global hook of one bitness can never load into a
 * process of the other, which is exactly why both agents run side by side.
 * When the agent of this DLL's own bitness is not running, events fall back
 * to the other agent's window/ring pair (the layouts are identical).
 *
 * UIA notifications WITHOUT a DllOverride: because the global WH_GETMESSAGE
 * hook loads this DLL into every GUI process anyway, we also patch the three
 * UIA notification exports of the builtin uiautomationcore.dll IN MEMORY
 * (overwrite their prologue with a jump to our handler), and the two RPC
 * stubs Prism probes, the moment uiautomationcore.dll / rpcrt4.dll are
 * mapped. This intercepts UiaRaiseNotificationEvent / UiaRaiseAutomationEvent
 * / UiaClientsAreListening and routes them to the bridge's control ring
 * WITHOUT replacing uiautomationcore.dll and WITHOUT any DllOverride — so it
 * works in every prefix (Wine, Proton, CrossOver, Bottles, ...) regardless of
 * how the launcher manages DLL overrides. See uia_patch_apply().
 */

#define COBJMACROS
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <ole2.h>
#include <oleauto.h>
#include <rpc.h>
#include <stddef.h>
#include <stdio.h>
#include <wchar.h>
#include <uiautomationcore.h>

#include "bridge_ipc.h"

/* Hook-local log: writes to C:\hook-patch.log (root of drive_c, always
 * writable). Records every DllMain load, UIA patch attempt and result,
 * so the user can see exactly why patching works or fails on each launch. */
static void hook_log(const char *fmt, ...) {
    FILE *f = fopen("C:\\hook-patch.log", "a");
    if (!f) return;
    SYSTEMTIME st;
    GetLocalTime(&st);
    fprintf(f, "[%02d:%02d:%02d.%03d] pid=%lu ", st.wHour, st.wMinute,
            st.wSecond, st.wMilliseconds, (unsigned long)GetCurrentProcessId());
    va_list ap;
    va_start(ap, fmt);
    vfprintf(f, fmt, ap);
    va_end(ap);
    fputc('\n', f);
    fclose(f);
}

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

/* ---- UIA notification interception + Prism RPC mends (no DllOverride) ---- */

#define UIA_SystemAlertEventId        20023
#define UIA_LiveRegionChangedEventId  20024
#define UIA_NamePropertyId            30005

typedef HRESULT(WINAPI *notification_fn)(IRawElementProviderSimple *, enum NotificationKind,
                                         enum NotificationProcessing, BSTR, BSTR);
typedef HRESULT(WINAPI *automation_fn)(IRawElementProviderSimple *, int);
typedef BOOL(WINAPI *listening_fn)(void);

static CtrlRingBuffer *g_ctrl = NULL;
static HANDLE g_ctrl_map = NULL;
static volatile LONG g_rpc_fixed = 0;

static HWND bridge_wnd(void) {
    HWND w = FindWindowExW(HWND_MESSAGE, NULL, BRIDGE_WND_CLASS, NULL);
    if (w) return w;
    return FindWindowExW(HWND_MESSAGE, NULL, BRIDGE_WND_CLASS_ALT, NULL);
}

/* True while some bridge agent is alive in this prefix (the hidden "NVDA"
 * stand-in window counts; programs gate their screen-reader chatter on it). */
static BOOL bridge_present(void) {
    if (FindWindowW(L"wxWindowClassNR", L"NVDA")) return TRUE;
    if (FindWindowExW(HWND_MESSAGE, NULL, BRIDGE_WND_CLASS, NULL)) return TRUE;
    if (FindWindowExW(HWND_MESSAGE, NULL, BRIDGE_WND_CLASS_ALT, NULL)) return TRUE;
    return FALSE;
}

static CtrlRingBuffer *get_ctrl(void) {
    if (g_ctrl) return g_ctrl;
    const wchar_t *names[2] = { CTRL_RING_NAME, CTRL_RING_NAME_ALT };
    for (int i = 0; i < 2; i++) {
        HANDLE h = OpenFileMappingW(FILE_MAP_ALL_ACCESS, FALSE, names[i]);
        if (!h) continue;
        CtrlRingBuffer *p = (CtrlRingBuffer *)MapViewOfFile(h, FILE_MAP_ALL_ACCESS, 0, 0, sizeof(CtrlRingBuffer));
        if (!p) { CloseHandle(h); continue; }
        g_ctrl_map = h;
        g_ctrl = p;
        return g_ctrl;
    }
    return NULL;
}

static void push_ctrl(DWORD kind, const wchar_t *text) {
    HWND bridge = bridge_wnd();
    if (!bridge) return;
    CtrlRingBuffer *ring = get_ctrl();
    if (!ring) return;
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
}

/* Like NVDA: speak the display string, cancelling current speech first when
 * the program asked for only the most recent notification to matter. */
static void speak_notification(BSTR display, enum NotificationProcessing processing) {
    int interrupt = processing == NotificationProcessing_ImportantMostRecent ||
                    processing == NotificationProcessing_MostRecent;
    if (!display || !display[0]) {
        if (interrupt) push_ctrl(CTRL_CANCEL_SPEECH, NULL);
        return;
    }
    if (interrupt) push_ctrl(CTRL_CANCEL_SPEECH, NULL);
    push_ctrl(CTRL_SPEAK_TEXT, display);
}

/* Overwrites the start of `target` with a jump to `to`. */
static BOOL redirect(void *target, void *to) {
#ifdef _WIN64
    unsigned char code[12] = {0x48, 0xB8, 0, 0, 0, 0, 0, 0, 0, 0, 0xFF, 0xE0}; /* mov rax, to; jmp rax */
    *(void **)(code + 2) = to;
#else
    unsigned char code[5] = {0xE9}; /* jmp rel32 */
    *(LONG *)(code + 1) = (LONG)((char *)to - ((char *)target + 5));
#endif
    DWORD old;
    if (!VirtualProtect(target, sizeof code, PAGE_EXECUTE_READWRITE, &old)) return FALSE;
    memcpy(target, code, sizeof code);
    VirtualProtect(target, sizeof code, old, &old);
    FlushInstructionCache(GetCurrentProcess(), target, sizeof code);
    return TRUE;
}

static HRESULT WINAPI hook_uia_notification(IRawElementProviderSimple *provider, enum NotificationKind kind,
                                            enum NotificationProcessing processing, BSTR display, BSTR activity) {
    (void)provider; (void)kind; (void)activity;
    speak_notification(display, processing);
    return S_OK;
}

/* Live regions and system alerts carry their text in the element's name. */
static HRESULT WINAPI hook_uia_automation(IRawElementProviderSimple *provider, int id) {
    if (provider && (id == UIA_LiveRegionChangedEventId || id == UIA_SystemAlertEventId)) {
        VARIANT v;
        VariantInit(&v);
        if (SUCCEEDED(IRawElementProviderSimple_GetPropertyValue(provider, UIA_NamePropertyId, &v)) &&
            V_VT(&v) == VT_BSTR && V_BSTR(&v) && V_BSTR(&v)[0])
            push_ctrl(CTRL_SPEAK_TEXT, V_BSTR(&v));
        VariantClear(&v);
    }
    return S_OK;
}

/* Programs often raise nothing unless a UIA client is listening. */
static BOOL WINAPI hook_uia_listening(void) {
    return bridge_present();
}

static void uia_patch_apply(void) {
    HMODULE uia = GetModuleHandleW(L"uiautomationcore.dll");
    if (!uia) {
        return;  /* not loaded yet; retried lazily from the hook proc */
    }
    notification_fn nf = (notification_fn)(void *)GetProcAddress(uia, "UiaRaiseNotificationEvent");
    automation_fn  af = (automation_fn)(void *)GetProcAddress(uia, "UiaRaiseAutomationEvent");
    listening_fn   lf = (listening_fn)(void *)GetProcAddress(uia, "UiaClientsAreListening");
    /* Always patch — even if already patched. The redirect() is idempotent
     * (writes the same jump bytes), and GetProcAddress always returns the
     * current address, so re-patching after a DLL reload at a different
     * base is safe. This ensures UIA is intercepted every time the service
     * starts, in every process the hook loads into. */
    int ok_n = 0, ok_a = 0, ok_l = 0;
    if (nf) ok_n = redirect((void *)nf, (void *)hook_uia_notification);
    if (af) ok_a = redirect((void *)af, (void *)hook_uia_automation);
    if (lf) ok_l = redirect((void *)lf, (void *)hook_uia_listening);
    hook_log("uia_patch: nf=%p(%d) af=%p(%d) lf=%p(%d)",
             nf, ok_n, af, ok_a, lf, ok_l);
}

/* ---- Prism RPC mends (copied from wine_uia_proxy.c so the hook alone is enough) ---- */

static const RPC_IF_ID prism_nvda_interfaces[] = {
    {{0xDFF50B99, 0xF7FD, 0x4ca7, {0xA8, 0x2C, 0xDA, 0xEB, 0x3E, 0x02, 0x52, 0x95}}, 1, 0},
    {{0x3D168D45, 0xCB58, 0x4270, {0x82, 0x57, 0x4E, 0x0B, 0xE5, 0x15, 0xD5, 0x57}}, 1, 0},
    {{0x019e4216, 0xa9a1, 0x7540, {0xa2, 0x17, 0xe1, 0xa2, 0xd2, 0x79, 0x30, 0x25}}, 1, 0},
};

static BOOL is_nvda_binding(RPC_BINDING_HANDLE binding) {
    RPC_WSTR str = NULL, protseq = NULL, endpoint = NULL;
    BOOL yes = FALSE;
    if (RpcBindingToStringBindingW(binding, &str) != RPC_S_OK) return FALSE;
    if (RpcStringBindingParseW(str, NULL, &protseq, NULL, &endpoint, NULL) == RPC_S_OK)
        yes = protseq && endpoint && !_wcsicmp((wchar_t *)protseq, L"ncalrpc") &&
              !_wcsnicmp((wchar_t *)endpoint, L"NvdaCtlr", 8);
    RpcStringFreeW(&str);
    if (protseq) RpcStringFreeW(&protseq);
    if (endpoint) RpcStringFreeW(&endpoint);
    return yes && bridge_present();
}

static RPC_STATUS WINAPI inq_if_ids(RPC_BINDING_HANDLE binding, RPC_IF_ID_VECTOR **out) {
    const unsigned n = ARRAYSIZE(prism_nvda_interfaces);
    const size_t slots_at = offsetof(RPC_IF_ID_VECTOR, IfId);
    const size_t ids_at = (slots_at + n * sizeof(RPC_IF_ID *) + 7) & ~(size_t)7;
    char *block;
    RPC_IF_ID **slots;
    RPC_IF_ID *ids;
    unsigned i;

    if (!out) return RPC_S_INVALID_ARG;
    *out = NULL;
    if (!binding || !is_nvda_binding(binding)) return RPC_S_INVALID_BINDING;
    block = (char *)HeapAlloc(GetProcessHeap(), HEAP_ZERO_MEMORY, ids_at + n * sizeof(RPC_IF_ID));
    if (!block) return RPC_S_OUT_OF_MEMORY;
    slots = (RPC_IF_ID **)(block + slots_at);
    ids = (RPC_IF_ID *)(block + ids_at);
    for (i = 0; i < n; i++) {
        ids[i] = prism_nvda_interfaces[i];
        slots[i] = &ids[i];
    }
    ((RPC_IF_ID_VECTOR *)block)->Count = n;
    *out = (RPC_IF_ID_VECTOR *)block;
    return RPC_S_OK;
}

static RPC_STATUS WINAPI if_id_vector_free(RPC_IF_ID_VECTOR **vec) {
    if (!vec) return RPC_S_INVALID_ARG;
    if (*vec) HeapFree(GetProcessHeap(), 0, *vec);
    *vec = NULL;
    return RPC_S_OK;
}

static void prism_rpc_fixes_apply(void) {
    if (g_rpc_fixed) return;
    HMODULE ntdll = GetModuleHandleW(L"ntdll.dll");
    HMODULE rpcrt4 = GetModuleHandleW(L"rpcrt4.dll");
    void *inq, *vfree;
    /* Only Wine's rpcrt4 has these as stubs; never touch a real Windows one. */
    if (!rpcrt4 || !ntdll || !GetProcAddress(ntdll, "wine_get_version")) return;
    inq = (void *)GetProcAddress(rpcrt4, "RpcMgmtInqIfIds");
    vfree = (void *)GetProcAddress(rpcrt4, "RpcIfIdVectorFree");
    if (!inq || !vfree) return;
    if (redirect(inq, (void *)inq_if_ids)) InterlockedExchange(&g_rpc_fixed, 1);
    redirect(vfree, (void *)if_id_vector_free);
}

/* ---- DllMain: patch immediately on load, then retry from hook proc ---- */

BOOL WINAPI DllMain(HINSTANCE inst, DWORD reason, LPVOID reserved) {
    (void)reserved;
    if (reason == DLL_PROCESS_ATTACH) {
        DisableThreadLibraryCalls(inst);
        hook_log("DllMain: DLL_PROCESS_ATTACH — patching UIA + RPC immediately");
        uia_patch_apply();
        prism_rpc_fixes_apply();
        /* If uiautomationcore.dll isn't loaded yet, the hook proc will
         * retry on every message. But try once here in case it IS loaded
         * (the game may have imported it before the hook was installed). */
        uia_patch_apply();
    }
    return TRUE;
}

/* ---- hook procs ---- */

__declspec(dllexport) LRESULT CALLBACK wine_getmsg_hook_proc(int code, WPARAM wParam, LPARAM lParam) {
    /* Lazy UIA + RPC patch: uiautomationcore.dll / rpcrt4.dll may map after
     * DllMain ran, so retry on every message until both patches stick. */
    /* Always patch UIA — idempotent, handles DLL load/reload. */
    uia_patch_apply();
    if (!g_rpc_fixed) prism_rpc_fixes_apply();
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
                ((GetKeyState(VK_CONTROL) & 0x8000) && (vk == 'A' || vk == 'X' || vk == 'P' || vk == 'Z'))) {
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

/* ---- full menu reading, ported from wine-access menu_hook.c
 * (https://git.stormux.org/storm/wine-access, LGPL-2.1-or-later) ----
 *
 * WM_MENUSELECT identifies commands by ID and popups by position. The old
 * reader only sent the item name; the wine-access reader also sends the
 * shortcut, the submenu/checked/disabled flags, the one-based position and
 * non-separator count inside the current menu, and the owner window title —
 * everything a screen reader needs to present menubars and their submenus
 * like native ones. Separators are skipped, disabled items included. */

/* WM_MENUSELECT identifies commands by ID and popups by position. Count only
 * non-separator items, including disabled entries, as native readers do. */
static void menu_position_of(HMENU menu, UINT selected, BOOL popup,
                             UINT *position, UINT *count) {
    *position = 0;
    *count = 0;
    int itemCount = GetMenuItemCount(menu);
    /* Bound work inside the application's menu callback. */
    if (itemCount <= 0 || itemCount > 4096) return;
    UINT pos = 0, total = 0;
    for (int index = 0; index < itemCount; ++index) {
        MENUITEMINFOW info;
        memset(&info, 0, sizeof(info));
        info.cbSize = sizeof(info);
        info.fMask = MIIM_FTYPE | MIIM_ID;
        if (!GetMenuItemInfoW(menu, (UINT)index, TRUE, &info)) return;
        if (info.fType & MFT_SEPARATOR) continue;
        ++total;
        if ((popup && (UINT)index == selected) ||
            (!popup && info.wID == selected && !pos))
            pos = total;
    }
    *position = pos;
    *count = total;
}

/* Runs inside the application's process: Wine does not expose another
 * process's HMENU contents to the agent, so the hook reads the item here. */
static void handle_menu_message(const CWPSTRUCT *cwp) {
    BOOL closed = cwp->message == WM_EXITMENULOOP ||
                  (!cwp->lParam && HIWORD(cwp->wParam) == 0xFFFF);
    UINT flags = HIWORD(cwp->wParam);
    HMENU menu = (HMENU)cwp->lParam;
    HWND owner = GetAncestor(cwp->hwnd, GA_ROOT);

    /* Only the foreground application's menus are announced: a background
     * window's WM_MENUSELECT must never steal the speech. Menu-close events
     * always pass so a stale selection never sticks. */
    if (!closed) {
        HWND fg = GetForegroundWindow();
        if (!fg || owner != GetAncestor(fg, GA_ROOT)) return;
    }

    HookRingSlot slot;
    memset(&slot, 0, sizeof(slot));
    slot.kind = closed ? EVT_MENU_CLOSE : EVT_MENU_SELECT;
    slot.pid = GetCurrentProcessId();
    slot.hwnd_val = (ULONGLONG)(ULONG_PTR)owner;
    slot.item = LOWORD(cwp->wParam);
    slot.flags = flags;
    slot.mflags = closed ? EVT_MENU_FLAG_CLOSED : 0;

    if (!closed) {
        wchar_t raw[512] = L"";
        MENUITEMINFOW info;
        memset(&info, 0, sizeof(info));
        info.cbSize = sizeof(info);
        info.fMask = MIIM_STRING | MIIM_STATE | MIIM_FTYPE | MIIM_SUBMENU;
        info.dwTypeData = raw;
        info.cch = 512;
        BOOL byPos = (flags & MF_POPUP) ? TRUE : FALSE;
        if (!GetMenuItemInfoW(menu, slot.item, byPos, &info)) return;
        if (info.fType & MFT_SEPARATOR) return;
        /* The keyboard shortcut follows the tab ("New\tCtrl+N"): the name is
         * everything before it, the shortcut everything after — the reader
         * announces the shortcut separately, like native menus. */
        wchar_t *tab = wcschr(raw, L'\t');
        if (tab) *tab = L'\0';
        clean_menu_text(raw, slot.text, 256);
        if (!slot.text[0]) return;
        if (tab) clean_menu_text(tab + 1, slot.shortcut, 64);
        if (info.hSubMenu) slot.mflags |= EVT_MENU_FLAG_SUBMENU;
        if (info.fState & MFS_CHECKED) slot.mflags |= EVT_MENU_FLAG_CHECKED;
        if (info.fState & MFS_DISABLED) slot.mflags |= EVT_MENU_FLAG_DISABLED;
        menu_position_of(menu, slot.item, byPos, &slot.position, &slot.count);
        GetWindowTextW(owner, slot.title, 128);
    }
    push_ring_event(&slot);
}

__declspec(dllexport) LRESULT CALLBACK wine_menu_hook_proc(int code, WPARAM wParam, LPARAM lParam) {
    if (code >= 0 && lParam) {
        CWPSTRUCT *cwp = (CWPSTRUCT *)lParam;
        if (cwp->message == WM_MENUSELECT || cwp->message == WM_EXITMENULOOP)
            handle_menu_message(cwp);
    }
    return CallNextHookEx(NULL, code, wParam, lParam);
}
