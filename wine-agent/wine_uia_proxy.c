/* wine_uia_proxy.c — in-process uiautomationcore.dll proxy: the UIA
 * notification backend for Prism and every other UIA-speaking program.
 *
 * Port of the BlindGameTalk UIA proxy onto this bridge's IPC. Wine's
 * UiaRaiseNotificationEvent is a stub that accepts the event and drops it,
 * and Wine has no UIA event path between processes, so no outside observer
 * can ever hear what a program announces. Installed as a native override in
 * the bottle, this DLL sits in the program's own process instead, where the
 * events are raised, and hands their text to the bridge's control ring —
 * the same path the NVDA Controller RPC uses — so Orca speaks it.
 *
 *   UiaRaiseNotificationEvent  notification text (Prism's UIA backend and
 *                              friends); "most recent" processing cancels
 *                              current speech first, and an empty string
 *                              with such processing is how clients say
 *                              "stop".
 *   UiaRaiseAutomationEvent    live-region changes and system alerts carry
 *                              their text in the element's name.
 *   UiaClientsAreListening     reports true while the bridge is running, so
 *                              programs that only raise events for a
 *                              listening UIA client raise them.
 *
 * All other exports forward to Wine's real implementation, installed beside
 * this proxy as wine_bridge_realuia.dll (see wine_uia_proxy.def).
 *
 * Being loaded by every program that imports uiautomationcore.dll — Prism
 * among them — it also mends the two RPC stubs that keep Prism from ever
 * using NVDA under Wine (see prism_rpc_fixes): Wine's RpcMgmtInqIfIds is a
 * FIXME stub returning RPC_S_INVALID_BINDING, so a client never learns the
 * NVDA controller interfaces exist; Prism (0.18.2 onward) checks exactly
 * that way before enabling its NVDA backend, which would otherwise stay
 * silent no matter how well the RPC server answers. */

#define COBJMACROS
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <ole2.h>
#include <rpc.h>
#include <stddef.h>
#include <uiautomationcore.h>
#include <stdio.h>
#include <wchar.h>

#include "bridge_ipc.h"

#define UIA_SystemAlertEventId 20023
#define UIA_LiveRegionChangedEventId 20024
#define UIA_NamePropertyId 30005

typedef HRESULT(WINAPI *notification_fn)(IRawElementProviderSimple *, enum NotificationKind,
                                         enum NotificationProcessing, BSTR, BSTR);
typedef HRESULT(WINAPI *automation_fn)(IRawElementProviderSimple *, int);
typedef BOOL(WINAPI *listening_fn)(void);

static INIT_ONCE once = INIT_ONCE_STATIC_INIT;
static notification_fn real_notification;
static automation_fn real_automation;
static listening_fn real_listening;

/* ---- bridge control ring (same layout the hook DLL and the RPC server use) */

static CtrlRingBuffer *g_ring = NULL;
static HANDLE g_ring_map = NULL;
static const wchar_t *g_ring_name = NULL;

/* The agent window of this DLL's bitness first, the other bitness's agent
 * second; the ring opened afterwards follows whichever agent answered so a
 * slot index always lands in the ring that agent actually reads. */
static HWND bridge_wnd(void) {
    HWND w = FindWindowExW(HWND_MESSAGE, NULL, BRIDGE_WND_CLASS, NULL);
    if (w) {
        g_ring_name = CTRL_RING_NAME;
        return w;
    }
    w = FindWindowExW(HWND_MESSAGE, NULL, BRIDGE_WND_CLASS_ALT, NULL);
    if (w) g_ring_name = CTRL_RING_NAME_ALT;
    return w;
}

/* True while some bridge agent is alive in this prefix. The hidden "NVDA"
 * window (the BlindGameTalk stand-in) counts: programs gate their screen
 * reader chatter on it, and both the 64-bit and the 32-bit agent keep one. */
static BOOL bridge_present(void) {
    if (FindWindowW(L"wxWindowClassNR", L"NVDA")) return TRUE;
    if (FindWindowExW(HWND_MESSAGE, NULL, BRIDGE_WND_CLASS, NULL)) return TRUE;
    if (FindWindowExW(HWND_MESSAGE, NULL, BRIDGE_WND_CLASS_ALT, NULL)) return TRUE;
    return FALSE;
}

static CtrlRingBuffer *get_ring(void) {
    if (g_ring) return g_ring;
    if (!g_ring_name) g_ring_name = CTRL_RING_NAME;
    HANDLE h = OpenFileMappingW(FILE_MAP_ALL_ACCESS, FALSE, g_ring_name);
    if (!h) return NULL;
    CtrlRingBuffer *p = (CtrlRingBuffer *)MapViewOfFile(h, FILE_MAP_ALL_ACCESS, 0, 0, sizeof(CtrlRingBuffer));
    if (!p) {
        CloseHandle(h);
        return NULL;
    }
    g_ring_map = h;
    g_ring = p;
    return g_ring;
}

static void push_ctrl(DWORD kind, const wchar_t *text) {
    HWND bridge = bridge_wnd();
    if (!bridge) return;
    CtrlRingBuffer *ring = get_ring();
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

/* ---- Prism RPC mends ------------------------------------------------------ */

static const RPC_IF_ID prism_nvda_interfaces[] = {
        /* NvdaController, NvdaController2, NvdaController3 (nvdaController.idl) */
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

/* The vector, its pointer array and the ids live in one block, freed as one. */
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

static volatile LONG g_rpc_fixed = 0; /* set once the RpcMgmtInqIfIds patch sticks */

static void prism_rpc_fixes_apply(void) {
    HMODULE ntdll = GetModuleHandleW(L"ntdll.dll");
    HMODULE rpcrt4 = GetModuleHandleW(L"rpcrt4.dll");
    void *inq, *vfree;
    /* Only Wine's rpcrt4 has these as stubs; never touch a real Windows one. */
    if (!rpcrt4 || !ntdll || !GetProcAddress(ntdll, "wine_get_version")) return;
    inq = (void *)GetProcAddress(rpcrt4, "RpcMgmtInqIfIds");
    vfree = (void *)GetProcAddress(rpcrt4, "RpcIfIdVectorFree");
    if (!inq || !vfree) return;
    if (redirect(inq, (void *)inq_if_ids)) g_rpc_fixed = 1;
    redirect(vfree, (void *)if_id_vector_free);
}

/* ---- bringing the stand-in up --------------------------------------------- */

static BOOL CALLBACK init(PINIT_ONCE o, PVOID param, PVOID *ctx) {
    HMODULE real = LoadLibraryW(L"wine_bridge_realuia.dll");
    (void)o; (void)param; (void)ctx;

    if (real) {
        real_notification = (notification_fn)(void *)GetProcAddress(real, "UiaRaiseNotificationEvent");
        real_automation = (automation_fn)(void *)GetProcAddress(real, "UiaRaiseAutomationEvent");
        real_listening = (listening_fn)(void *)GetProcAddress(real, "UiaClientsAreListening");
    }
    /* DllMain may have run before rpcrt4 was even mapped into the process
     * (Prism loads its plugins early); retry once the first UIA call comes
     * through, when every import is definitely in place. */
    if (!g_rpc_fixed) prism_rpc_fixes_apply();
    return TRUE;
}

static void ensure_init(void) { InitOnceExecuteOnce(&once, init, NULL, NULL); }

/* Runs before the code of any DLL that imports this one, Prism included. */
BOOL WINAPI DllMain(HINSTANCE inst, DWORD reason, LPVOID reserved) {
    (void)reserved;
    if (reason == DLL_PROCESS_ATTACH) {
        DisableThreadLibraryCalls(inst);
        prism_rpc_fixes_apply();
    }
    return TRUE;
}

HRESULT WINAPI UiaRaiseNotificationEvent(IRawElementProviderSimple *provider, enum NotificationKind kind,
                                         enum NotificationProcessing processing, BSTR display, BSTR activity) {
    ensure_init();
    speak_notification(display, processing);
    if (real_notification) return real_notification(provider, kind, processing, display, activity);
    return S_OK;
}

/* Live regions and system alerts carry their text in the element's name. */
HRESULT WINAPI UiaRaiseAutomationEvent(IRawElementProviderSimple *provider, int id) {
    ensure_init();
    if (provider && (id == UIA_LiveRegionChangedEventId || id == UIA_SystemAlertEventId)) {
        VARIANT v;
        VariantInit(&v);
        if (SUCCEEDED(IRawElementProviderSimple_GetPropertyValue(provider, UIA_NamePropertyId, &v)) &&
            V_VT(&v) == VT_BSTR && V_BSTR(&v) && V_BSTR(&v)[0])
            push_ctrl(CTRL_SPEAK_TEXT, V_BSTR(&v));
        VariantClear(&v);
    }
    if (real_automation) return real_automation(provider, id);
    return S_OK;
}

/* Programs often raise nothing unless a UIA client is listening. With the
 * bridge running, one effectively is. */
BOOL WINAPI UiaClientsAreListening(void) {
    ensure_init();
    if (bridge_present()) return TRUE;
    return real_listening ? real_listening() : FALSE;
}
